#!/usr/bin/env python3
"""Three-store part of luxury-tracker.html: Bergdorf Goodman, 24S and Shopbop side by side.

Runs on ubuntu-server after the nightly change table (databoutique-pilot scripts/brand_analytics/store_changes_daily.py),
whose loader and output it reads. Writes api/luxury-stores.json (totals only, no catalog rows) and the
`<!-- stores:NAME:start -->` blocks of the page, so the page reads the same without JavaScript.

    python3 scripts/update_store_comparison.py --pipeline ~/Githubs/databoutique-pilot --commit-push
    python3 scripts/update_store_comparison.py --render-only      # write the page again from the JSON

Exit 1 and no change when a store's newest file looks wrong (few products, prices missing, currency flag, old data).
"""
import argparse
import csv
import datetime as dt
import gzip
import html as html_lib
import json
import re
import subprocess
import sys
import unicodedata
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STORES = (("bergdorf", "Bergdorf Goodman"), ("24s", "24S"), ("shopbop", "Shopbop"))
NAME = dict(STORES)
FLOOR = {"bergdorf": 40000, "24s": 5500, "shopbop": 3500}     # fewer product colours than this is a broken crawl
WINDOW, CALENDAR = 7, 21
MIN_BRAND, MIN_GROUP, MIN_COVER, ROWS = 20, 8, 0.6, 12
MAX_AGE_DAYS = 3
SHOW = {"LOEWE": "Loewe", "Chloe": "Chloé", "CELINE": "Celine", "Courreges": "Courrèges"}
NOT_FASHION = {"Men", "Kids", "Home", "Home & Gifts", "Beauty", ""}
GROUPS = (("shoe", "Shoes"), ("handbag", "Bags"), ("bags", "Bags"), ("jewel", "Accessories"), ("accessor", "Accessories"),
          ("ready-to-wear", "Clothing"), ("cloth", "Clothing"))


# --------------------------------------------------------------------------- figures

def brand_key(name):
    return re.sub(r"[^a-z0-9]", "", unicodedata.normalize("NFKD", name.casefold()).encode("ascii", "ignore").decode())


def is_womens_fashion(store, category):
    c = category.split(" > ")
    return c[0] not in NOT_FASHION and not (store == "24s" and c[1:2] == ["Beauty"])


def group(category):
    low = category.lower()
    return next((g for k, g in GROUPS if k in low), "Other")


def markdown_share(products):
    """Share on markdown among (price, full price, group) rows that have both prices; None without any."""
    ok = [p for p in products if p[0] and p[1]]
    return sum(p[0] < p[1] for p in ok) / len(ok) if ok else None


def compare(a, b):
    """Brands two stores share, each rate weighted to store a's mix of clothing, shoes, bags and accessories.

    Left out: brands with under 20 product colours or over 5% missing prices at either store, and brands whose shared
    categories hold under 60% of the range at either store (Bergdorf lists mainly eyewear for Celine and Dior)."""
    out = []
    for k in a.keys() & b.keys():
        sides = (a[k][1], b[k][1])
        if any(len(s) < MIN_BRAND or sum(not (p[0] and p[1]) for p in s) > 0.05 * len(s) for s in sides):
            continue
        ga, gb = defaultdict(list), defaultdict(list)
        for s, g in zip(sides, (ga, gb)):
            for p in s:
                g[p[2]].append(p)
        shared = [g for g in ga if len(ga[g]) >= MIN_GROUP and len(gb[g]) >= MIN_GROUP]
        if not shared or min(sum(len(g[c]) for c in shared) / len(s) for s, g in zip(sides, (ga, gb))) < MIN_COVER:
            continue
        w = sum(len(ga[g]) for g in shared)
        rate = [sum(len(ga[g]) * (markdown_share(z[g]) or 0) for g in shared) / w for z in (ga, gb)]
        out.append({"key": k, "brand": SHOW.get(a[k][0], a[k][0]), "a_pct": round(100 * rate[0], 1), "b_pct": round(100 * rate[1], 1),
                    "a_products": len(sides[0]), "b_products": len(sides[1])})
    return sorted(out, key=lambda r: (r["a_pct"] - r["b_pct"], r["brand"]))


def pair_summary(rows):
    gap = [r["b_pct"] - r["a_pct"] for r in rows]
    return {"brands": len(rows), "b_higher": sum(g > 10 for g in gap), "a_higher": sum(g < -10 for g in gap),
            "close": sum(abs(g) <= 10 for g in gap)}


def store_line(store, day, summaries):
    """One table row: totals of the newest file, and what happened in the last seven days when that many are on file."""
    dates = sorted(summaries)
    window = [d for d in dates if d > (dt.date.fromisoformat(day) - dt.timedelta(WINDOW)).isoformat() and d <= day]
    full = len(window) == WINDOW and all(summaries[d]["prev_date"] for d in window)
    ev = lambda *names: sum(summaries[d]["events"].get(n, 0) for d in window for n in names) if full else None
    prices_ok = full and not any(f.startswith("price_scale") for d in window for f in summaries[d]["flags"])
    s = summaries[day]
    return {"store": store, "name": NAME[store], "date": day, "first_date": dates[0], "days": len(dates), "products": s["products"],
            "sizes": s["sizes"], "brands": s["brands"], "markdown_pct": s["markdown_pct"],
            "in_stock_pct": round(100 * s["sizes_in_stock"] / s["sizes"], 1),
            "price_cuts_7d": ev("price_cut") if prices_ok else None, "sizes_gone_7d": ev("sold_out", "size_removed"),
            "sizes_back_7d": ev("restocked", "size_added")}


def calendar(day, summaries, changes, keys):
    """Price cuts on each of the last 21 days at Bergdorf and Shopbop, on the brands compared. None = no comparable day before."""
    out = []
    for i in range(CALENDAR - 1, -1, -1):
        d = (dt.date.fromisoformat(day) - dt.timedelta(i)).isoformat()
        row = {"date": d}
        for store in ("bergdorf", "shopbop"):
            s = summaries[store].get(d)
            if not s or not s["prev_date"] or any(f.startswith("price_scale") for f in s["flags"]):
                row[store] = None
                continue
            with gzip.open(changes / store / f"{d}.changes.csv.gz", "rt", encoding="utf-8", newline="") as fh:
                row[store] = sum(r["event"] == "price_cut" and brand_key(r["brand"]) in keys
                                 and is_womens_fashion(store, r["category"]) for r in csv.DictReader(fh))
        out.append(row)
    return out


def problems(summaries, day, today):
    out = []
    if (dt.date.fromisoformat(today) - dt.date.fromisoformat(day)).days > MAX_AGE_DAYS:
        out.append(f"newest day all stores have is {day}")
    for store, _ in STORES:
        s = summaries[store][day]
        if s["products"] < FLOOR[store]:
            out.append(f"{store}: {s['products']} products on {day}, expected {FLOOR[store]} or more")
        out += [f"{store}: {f}" for f in s["flags"] if f.startswith("price_scale")]
    return out


def _load(job):
    pipeline, store, day = job
    sys.path.insert(0, str(pipeline))
    from scripts.brand_analytics import store_changes_daily as pipe
    d = pipe.load(store, dict(pipe.input_files(store))[day])
    rows = {}
    for p in d.products.values():
        if is_womens_fashion(store, p.category):
            rows.setdefault(brand_key(p.brand), (p.brand, []))[1].append((p.price, p.full, group(p.category)))
    return store, rows, sum(not (p.price and p.full) for p in d.products.values()) / len(d.products)


def build(pipeline, changes, today):
    summaries = {s: {f.name[:10]: json.loads(f.read_text()) for f in (changes / s).glob("*.summary.json")} for s, _ in STORES}
    day = max(set.intersection(*(set(v) for v in summaries.values())))
    bad = problems(summaries, day, today)
    with ProcessPoolExecutor(3) as ex:
        loaded = {s: (rows, missing) for s, rows, missing in ex.map(_load, [(pipeline, s, day) for s, _ in STORES])}
    bad += [f"{s}: {100 * m:.0f}% of products have no price" for s, (_, m) in loaded.items() if m > 0.1]
    pairs = {s: compare(loaded["bergdorf"][0], loaded[s][0]) for s in ("24s", "shopbop")}
    bad += [f"{s}: only {len(p)} brands comparable with Bergdorf" for s, p in pairs.items() if len(p) < 10]
    if bad:
        raise SystemExit("store comparison not updated: " + "; ".join(bad))
    return {"date": day, "currency": "USD", "stores": [store_line(s, day, summaries[s]) for s, _ in STORES],
            "pairs": {s: {**pair_summary(p), "rows": p} for s, p in pairs.items()}, "price_cut_calendar": calendar(day, summaries, changes, {r["key"] for r in pairs["shopbop"]})}


# --------------------------------------------------------------------------- page

esc = html_lib.escape
num = lambda n: "–" if n is None else f"{n:,}"


def nice(iso, year=False):
    d = dt.date.fromisoformat(iso)
    return f"{d.day} {d:%b %Y}" if year else f"{d.day} {d:%b}"


def names(v):
    return v[0] if len(v) == 1 else ", ".join(v[:-1]) + " and " + v[-1]


def store_rows(data):
    td = lambda v, cls="num": f'<td class="{cls}">{esc(v)}</td>'
    return "".join("<tr>" + td(s["name"], "lt-strong") + td(num(s["products"])) + td(num(s["sizes"])) + td(num(s["brands"]))
                   + td(f"{s['markdown_pct']:.1f}%") + td(num(s["price_cuts_7d"])) + td(num(s["sizes_gone_7d"]))
                   + td(num(s["sizes_back_7d"])) + td(nice(s["first_date"], True)) + "</tr>" for s in data["stores"])


def store_note(data):
    late = [s for s in data["stores"] if s["sizes_gone_7d"] is None]
    wait = "".join(f" {s['name']} has {s['days']} days on file, so its seven-day counts are not shown yet." for s in late)
    return ("Products count one per colour. Shopbop covers the "
            f"{next(s['brands'] for s in data['stores'] if s['store'] == 'shopbop')} brands we follow there, not the whole store, "
            "so compare stores by brand below, not by these totals. A size is gone when it is sold out or no longer listed." + wait)


def pair_text(data, store):
    p = data["pairs"][store]
    hi, lo, x, y = p["b_higher"], p["a_higher"], NAME[store], NAME["bergdorf"]
    if lo > hi:
        hi, lo, x, y = lo, hi, y, x
    if not hi:
        return f"All {p['brands']} shared brands are within 10 points of each other."
    if hi == lo:
        return (f"Of {p['brands']} shared brands, {hi} {'is' if hi == 1 else 'are'} marked down more widely at {x} and {lo} at {y}, "
                "by more than 10 points.")
    return (f"{hi} of {p['brands']} shared brands {'has' if hi == 1 else 'have'} a markdown share more than 10 points higher at {x}; "
            f"{lo or 'none'} at {y}.")


def widest(rows):
    """The 12 rows with the largest gap, kept in order from 'higher at the other store' to 'higher at Bergdorf'."""
    top = sorted(rows, key=lambda r: -abs(r["a_pct"] - r["b_pct"]))[:ROWS]
    return [r for r in rows if r in top]


def pair_rows(data, store):
    out = []
    for r in widest(data["pairs"][store]["rows"]):
        a, b = r["a_pct"], r["b_pct"]
        out.append(f'<li><span class="label">{esc(r["brand"])}</span><span class="gap-track" aria-hidden="true" style="--a: {a:.1f}%; '
                   f'--b: {b:.1f}%; --lo: {min(a, b):.1f}%; --w: {abs(a - b):.1f}%"><i class="gap-line"></i><i class="gap-b"></i>'
                   f'<i class="gap-a"></i></span><span class="value"><span class="visually-hidden">Bergdorf Goodman </span>{a:.0f}%</span>'
                   f'<span class="value"><span class="visually-hidden">{NAME[store]} </span>{b:.0f}%</span></li>')
    return "".join(out)


CAL_STORES = tuple((s, n) for s, n in STORES if s != "24s")


def calendar_svg(data, width=960, row_h=112):
    days = data["price_cut_calendar"]
    left, right, top = 8, 8, 6
    step = (width - left - right) / len(days)
    peak = max([d[s] or 0 for d in days for s, _ in CAL_STORES] + [20])
    height = top + row_h * len(CAL_STORES) + 22
    o = [f'<svg class="lt-svg" viewBox="0 0 {width} {height}" role="img" aria-label="{esc(calendar_text(data))}">']
    for i, (s, name) in enumerate(CAL_STORES):
        base = top + row_h * (i + 1) - 8
        o.append(f'<text class="lt-value" x="{width - right}" y="{base - row_h + 22}" text-anchor="end">{name}</text>'
                 f'<line class="lt-grid" x1="{left}" x2="{width - right}" y1="{base}" y2="{base}"/>')
        for j, d in enumerate(days):
            v, x = d[s], left + j * step
            if not v:
                continue
            h = max(v / peak * (row_h - 46), 1)
            o.append(f'<rect class="lt-bar is-{s}" x="{x + step * .18:.1f}" y="{base - h:.1f}" width="{step * .64:.1f}" '
                     f'height="{h:.1f}"><title>{name}, {nice(d["date"])}: {v:,} price cuts</title></rect>')
            if v >= 50:
                o.append(f'<text class="lt-value" x="{x + step / 2:.1f}" y="{base - h - 5:.1f}" text-anchor="middle">{v:,}</text>')
    for j, d in enumerate(days):
        if (len(days) - 1 - j) % 4 == 0:
            o.append(f'<text class="lt-axis" x="{left + (j + .5) * step:.1f}" y="{height - 4}" text-anchor="middle">{nice(d["date"])}</text>')
    return "".join(o) + "</svg>"


def calendar_text(data):
    out = []
    for s, name in CAL_STORES:
        v = max(((d[s], d["date"]) for d in data["price_cut_calendar"] if d[s]), default=(0, ""))
        out.append(f"{name}'s busiest day was {nice(v[1])}, with {v[0]:,} price cuts." if v[0] >= 20
                   else f"{name} had no day with 20 or more price cuts.")
    return " ".join(out)


def blocks(data):
    first = next(s["first_date"] for s in data["stores"] if s["store"] == "shopbop")
    late = f" Shopbop is on file from {nice(first)}." if first > data["price_cut_calendar"][0]["date"] else ""
    return {"date": nice(data["date"], True), "table": store_rows(data), "note": esc(store_note(data)),
            "products": num(sum(s["products"] for s in data["stores"])), "sizes": num(sum(s["sizes"] for s in data["stores"])),
            "pair-24s-text": esc(pair_text(data, "24s")), "pair-24s": pair_rows(data, "24s"),
            "pair-shopbop-text": esc(pair_text(data, "shopbop")), "pair-shopbop": pair_rows(data, "shopbop"),
            "calendar": calendar_svg(data), "calendar-text": esc(calendar_text(data)),
            "calendar-note": esc(f"Women's product colours with a lower price than the day before, on the {data['pairs']['shopbop']['brands']} "
                                 f"brands compared at both stores. Last {CALENDAR} days.{late}")}


def render(page, data):
    text, seen = blocks(data), set()

    def put(m):
        seen.add(m.group(2))
        return m.group(1) + text[m.group(2)] + m.group(3)

    page = re.sub(r"(<!-- stores:([a-z0-9-]+):start -->).*?(<!-- stores:\2:end -->)", put, page, flags=re.S)
    if seen != set(text):
        raise RuntimeError(f"luxury-tracker.html: blocks missing {sorted(set(text) - seen)}")
    return page


def git(*args, **kw):
    return subprocess.run(["git", "-C", str(ROOT), *args], check=True, **kw)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--pipeline", type=Path, default=Path.home() / "Githubs" / "databoutique-pilot")
    ap.add_argument("--changes", type=Path, default=Path.home() / "data-lake" / "_changes")
    ap.add_argument("--json-only", type=Path, help="write the figures here and touch nothing else")
    ap.add_argument("--render-only", action="store_true")
    ap.add_argument("--commit-push", action="store_true")
    args = ap.parse_args(argv)
    out, page = ROOT / "api" / "luxury-stores.json", ROOT / "luxury-tracker.html"
    if args.commit_push:
        git("pull", "--rebase", "--autostash", "origin", "main")
    data = json.loads(out.read_text()) if args.render_only else build(args.pipeline, args.changes, dt.date.today().isoformat())
    if args.json_only:
        args.json_only.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        return 0
    html = render(page.read_text(encoding="utf-8"), data)      # before writing the JSON: a broken page stops the run
    out.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    page.write_text(html, encoding="utf-8")
    print(f"store comparison: {data['date']}, {data['pairs']['24s']['brands']} and {data['pairs']['shopbop']['brands']} shared brands")
    if args.commit_push:
        git("add", "api/luxury-stores.json", "luxury-tracker.html")
        if subprocess.run(["git", "-C", str(ROOT), "diff", "--cached", "--quiet"]).returncode:
            git("commit", "-m", f"Update three-store comparison ({data['date']})")
            git("push", "origin", "HEAD:main")
            print("store comparison: committed and pushed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
