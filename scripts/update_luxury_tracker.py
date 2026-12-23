#!/usr/bin/env python3
"""Aggregate daily Bergdorf Goodman snapshots into public time-series JSON.

Reads consecutive daily semicolon-delimited snapshot files and emits a compact, aggregated
JSON file (`api/luxury-tracker.json`), then writes the same figures into the static HTML of
`luxury-tracker.html` and the tracker blocks of `index.html`, which is what search engines and
readers without JavaScript see.
No raw catalog rows are exported.

Delivered files are deleted from the staging directory after a few weeks, so every parsed day
is kept in --cache-dir and the series never shrinks. Days that left staging before they were
cached come from --archive-dir (`<date>/job-*.E0005.csv` or `.csv.gz`, same rows with a header line).

Usage on ubuntu-server:
    LUXURY_TRACKER_FEED_ID=<feed id> python3 scripts/update_luxury_tracker.py \
        --source-dir <staging dir> --archive-dir <crawl archive> --cache-dir <cache> \
        --out api/luxury-tracker.json

The feed id is private: pass it through the environment or --feed-id, never commit it.
"""
import argparse
import csv
import datetime as dt
import glob
import gzip
import html as html_lib
import json
import os
import pickle
import re
import statistics
import subprocess
import sys
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

DATE_RE = re.compile(r"-(\d{4}-\d{2}-\d{2})-")

# Verified column indices of the size-level snapshot schema
COL_PRODUCT = 15
COL_SKU = 18
COL_BRAND = 23
COL_TITLE = 28
COL_IN_STOCK = 31
COL_QTY = 32
COL_CAT1 = 33
COL_FULL_PRICE = 43
COL_PRICE = 44
DELIVERY_COLS = (COL_PRODUCT, COL_SKU, COL_BRAND, COL_TITLE, COL_IN_STOCK, COL_QTY, COL_CAT1,
                 COL_FULL_PRICE, COL_PRICE)
HEADER_NAMES = ("product_code", "additional_code_2", "brand", "product_title", "in_stock", "quantity",
                "category1", "full_price", "price")

CACHE_VERSION = 1
# More products than this share of the previous day appearing or disappearing at once means the crawl's
# product list changed, not the store's assortment. Such a day gets no new/removed product counts.
COVERAGE_STEP_SHARE = 0.05
# A brand or department needs this many products on sale on both days for a 30-day shift.
MIN_MATCHED = 20
# A stretch of days with unchanged coverage must be this long to get a same-product markdown line.
MIN_SEGMENT_DAYS = 7
# A brand needs this many comparable sizes to be ranked by sell-out rate.
MIN_SELLOUT_SIZES = 300
SELLOUT_DAYS = 7
PRICE_BANDS = ((0, 250, "Under $250"), (250, 500, "$250 to $499"), (500, 1000, "$500 to $999"),
               (1000, 2500, "$1,000 to $2,499"), (2500, 5000, "$2,500 to $4,999"), (5000, None, "$5,000 and up"))
DEPTH_BANDS = ((0, 20, "Under 20% off"), (20, 30, "20 to 29% off"), (30, 40, "30 to 39% off"),
               (40, 50, "40 to 49% off"), (50, 60, "50 to 59% off"), (60, None, "60% off or more"))


def find_daily_files(source_dir: Path, feed_id: str):
    """Return one latest file per competence date, sorted ascending."""
    by_date = {}
    for p in sorted(glob.glob(str(source_dir / f"del-{feed_id}-*_data_file.txt"))):
        m = DATE_RE.search(os.path.basename(p)[len(f"del-{feed_id}"):])
        if not m:
            continue
        d = m.group(1)
        # Keep the latest attempt / newest mtime if multiple files share a date
        if d not in by_date or os.path.getmtime(p) > os.path.getmtime(by_date[d]):
            by_date[d] = p
    return sorted(by_date.items())


def parse_float(val: str) -> float:
    try:
        return float(val)
    except (TypeError, ValueError):
        return 0.0


def find_archive_files(archive_dir: Path):
    """{date: largest job file} of the crawl archive: a day can hold an earlier, partial attempt."""
    out = {}
    for day_dir in sorted(archive_dir.glob("20??-??-??")):
        files = [p for ext in ("csv", "csv.gz") for p in day_dir.glob(f"job-*.E0005.{ext}")]
        jobs = sorted(files, key=lambda p: (p.stat().st_mtime, p.name))
        if jobs:
            out[day_dir.name] = str(jobs[-1])
    return out


def _row_columns(first_row):
    """Column positions: by name when the file starts with a header line, else the delivery layout."""
    names = [c.strip().lstrip("\ufeff") for c in first_row]
    if "product_code" in names and "full_price" in names:
        return tuple(names.index(n) for n in HEADER_NAMES), True
    return DELIVERY_COLS, False


def parse_day(path: str):
    """Stream one daily file into compact product-level & SKU-stock dictionaries."""
    # products[pid] = (brand, cat1, title, full_price, price)
    products = {}
    # sku_stock[sku_id] = (in_stock_bool, brand, cat1)
    sku_stock = {}
    total_skus = 0
    in_stock_skus = 0
    qty_filled = 0
    cols = None

    opener = gzip.open if path.endswith(".gz") else open
    with opener(path, "rt", encoding="utf-8", errors="replace", newline="") as f:
        for row in csv.reader(f, delimiter=";"):
            if cols is None:
                cols, is_header = _row_columns(row)
                if is_header:
                    continue
            if len(row) <= cols[-1]:
                continue
            pid, sku, brand, title, in_raw, qty_raw, cat1, fp_raw, sp_raw = (row[i].strip() for i in cols)
            if not pid:
                continue
            sku = sku or pid
            brand = sys.intern(brand)
            in_st = in_raw == "1"
            cat1 = sys.intern(cat1 or "Other")
            fp = parse_float(fp_raw)
            sp = parse_float(sp_raw)
            if sp <= 0:
                continue
            if fp < sp:
                fp = sp

            total_skus += 1
            if in_st:
                in_stock_skus += 1
            if qty_raw.isdigit():
                qty_filled += 1

            sku_stock[sku] = (in_st, brand, cat1)
            prev = products.get(pid)
            if prev is None:
                products[pid] = (brand, cat1, title, fp, sp)
            elif sp < prev[4]:
                # Keep lowest active price across variants for consistent product price
                products[pid] = (brand, cat1, title, max(fp, prev[3]), sp)

    return products, sku_stock, total_skus, in_stock_skus, qty_filled


def cache_path(cache_dir: Path, date_str: str) -> Path:
    return cache_dir / f"{date_str}.v{CACHE_VERSION}.pickle.gz"


def build_cache(job):
    """Parse one source file into the cache (runs in a worker process). Returns (date, products)."""
    date_str, source, target = job
    parsed = parse_day(source)
    if not parsed[0]:
        return date_str, 0
    tmp = f"{target}.tmp"
    with gzip.open(tmp, "wb", compresslevel=3) as f:
        pickle.dump(parsed, f, protocol=pickle.HIGHEST_PROTOCOL)
    os.replace(tmp, target)
    return date_str, len(parsed[0])


def load_day(path: str):
    """One parsed day, from our own cache file or straight from a source file."""
    if str(path).endswith(".pickle.gz"):
        with gzip.open(path, "rb") as f:
            return pickle.load(f)
    return parse_day(path)


def collect_days(staging, archive, cache_dir: Path, workers: int = 3):
    """
    [(date, cache file)] for every known day. Sources: `staging` (what was delivered) first, then `archive`
    for days already purged from staging. The archive never supplies a day newer than the newest delivered
    one: that crawl has not passed its checks yet. A day is parsed again only when its source is newer than
    the cached copy.
    """
    cache_dir.mkdir(parents=True, exist_ok=True)
    staged = dict(staging)
    newest = max(staged) if staged else ""
    sources = {d: p for d, p in archive.items() if d < newest}
    sources.update(staged)
    todo = []
    for d, src in sorted(sources.items()):
        target = cache_path(cache_dir, d)
        # An archive file never replaces a cached day: the cached copy may come from the delivered file.
        if target.exists() and (d not in staged or target.stat().st_mtime >= os.path.getmtime(src)):
            continue
        todo.append((d, src, str(target)))
    if len(todo) > 2 and workers > 1:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            done = list(pool.map(build_cache, todo))
    else:
        done = [build_cache(j) for j in todo]
    for d, n in done:
        print(f"luxury-tracker: cached {d} ({n:,} products)" if n else f"luxury-tracker: {d} has no usable rows, skipped")
    suffix = f".v{CACHE_VERSION}.pickle.gz"
    return sorted((p.name[:-len(suffix)], str(p)) for p in cache_dir.glob(f"*{suffix}"))


def missing_dates(dates):
    """Calendar days between the first and last file that have no file."""
    have = set(dates)
    day, last = dt.date.fromisoformat(dates[0]), dt.date.fromisoformat(dates[-1])
    out = []
    while day < last:
        if day.isoformat() not in have:
            out.append(day.isoformat())
        day += dt.timedelta(days=1)
    return out


def matched_shift(old_products, new_products, group):
    """
    {group: (matched products, change in markdown share in pp)} over products on sale on both days, so a
    wider crawl or new arrivals cannot pass for a change in discounting. Key None = the whole catalog.
    """
    acc = defaultdict(lambda: [0, 0, 0])
    for pid, new in new_products.items():
        old = old_products.get(pid)
        if old is None:
            continue
        was, now = old[4] < old[3] * 0.995, new[4] < new[3] * 0.995
        for key in (None, group(new)):
            a = acc[key]
            a[0] += 1
            a[1] += was
            a[2] += now
    return {k: (n, round(100.0 * (now - was) / n, 2)) for k, (n, was, now) in acc.items()}


def is_marked_down(full_price, price):
    return full_price > 0 and price < full_price * 0.995


def same_product_segments(marks, change_dates):
    """
    Markdown share over a fixed set of products, one line per stretch of days between coverage changes.
    `marks` = [(date, {product: on markdown})]. A product counts only when it was listed on every day of
    its stretch, so neither new arrivals nor a wider crawl can move the line.
    """
    stretches = []
    for date_str, day in marks:
        if not stretches or date_str in change_dates:
            stretches.append([])
        stretches[-1].append((date_str, day))
    out = []
    for days in stretches:
        if len(days) < MIN_SEGMENT_DAYS:
            continue
        fixed = set(days[0][1])
        for _, day in days[1:]:
            fixed &= day.keys()
        if not fixed:
            continue
        out.append({
            "start": days[0][0],
            "end": days[-1][0],
            "products": len(fixed),
            "points": [{"date": d, "markdown_pct": round(100.0 * sum(day[p] for p in fixed) / len(fixed), 2)}
                       for d, day in days],
        })
    return out


def sellout_rates(old_skus, new_skus):
    """{brand: (sizes in stock then and still listed now, share of them now out of stock)}; None = all."""
    acc = defaultdict(lambda: [0, 0])
    for sku, (was_in, _, _) in old_skus.items():
        now = new_skus.get(sku)
        if not was_in or now is None:
            continue
        for key in {None, now[1]}:
            acc[key][0] += 1
            acc[key][1] += not now[0]
    return {k: (n, round(100.0 * gone / n, 1)) for k, (n, gone) in acc.items()}


def banded(bands, values, flags=None):
    """Rows of {label, products, share_pct}: share of all values, or share flagged inside each band."""
    out = []
    for lo, hi, label in bands:
        idx = [i for i, v in enumerate(values) if v >= lo and (hi is None or v < hi)]
        if flags is None:
            share = 100.0 * len(idx) / len(values) if values else 0.0
        else:
            share = 100.0 * sum(flags[i] for i in idx) / len(idx) if idx else 0.0
        out.append({"label": label, "products": len(idx), "share_pct": round(share, 1)})
    return out


def compute_analytics(daily_files):
    if len(daily_files) < 2:
        raise RuntimeError(f"Need at least 2 daily files, found {len(daily_files)}")

    dates = [d for d, _ in daily_files]
    latest_date = dates[-1]
    latest_dt = dt.date.fromisoformat(latest_date)
    cutoff_7d = (latest_dt - dt.timedelta(days=7)).isoformat()
    cutoff_30d = (latest_dt - dt.timedelta(days=30)).isoformat()

    # Find reference date ~30d ago (closest date <= cutoff_30d, else earliest date)
    ref_30d_date = dates[0]
    for d in dates:
        if d <= cutoff_30d:
            ref_30d_date = d

    series = []
    total_sku_observations = 0

    prev_products = None
    prev_skus = None

    # Rolling trackers
    brand_stockouts_7d = Counter()
    brand_restocks_7d = Counter()
    brand_new_30d = Counter()
    brand_price_cuts_30d = Counter()
    brand_price_cuts_7d = Counter()
    marks = []
    sellout_ref_date = (latest_dt - dt.timedelta(days=SELLOUT_DAYS)).isoformat()
    sellout_ref_skus = None
    ref_products = None
    coverage_changes = []

    recent_cuts = []
    recent_hikes = []

    latest_products = None
    latest_skus = None
    latest_qty_filled_pct = 0.0

    for idx, (date_str, filepath) in enumerate(daily_files):
        products, sku_stock, total_skus, in_stock_skus, qty_filled = load_day(filepath)
        total_sku_observations += total_skus

        n_prods = len(products)
        disc_pcts = []
        for _, _, _, fp, sp in products.values():
            if fp > 0 and sp < fp * 0.995:
                disc_pcts.append((1.0 - sp / fp) * 100.0)

        n_disc = len(disc_pcts)
        md_pct = round(100.0 * n_disc / n_prods, 2) if n_prods else 0.0
        avg_disc = round(sum(disc_pcts) / n_disc, 1) if n_disc else 0.0
        in_stock_pct = round(100.0 * in_stock_skus / total_skus, 2) if total_skus else 0.0

        if date_str == ref_30d_date:
            ref_products = products
        if date_str == sellout_ref_date:
            sellout_ref_skus = sku_stock
        marks.append((date_str, {pid: is_marked_down(v[3], v[4]) for pid, v in products.items()}))

        day_entry = {
            "date": date_str,
            "products": n_prods,
            "skus": total_skus,
            "markdown_products": n_disc,
            "markdown_pct": md_pct,
            "avg_discount_pct": avg_disc,
            "in_stock_pct": in_stock_pct,
            "new_products": None,
            "removed_products": None,
            "price_cuts": None,
            "price_hikes": None,
            "stockouts": None,
            "restocks": None,
        }

        if prev_products is not None:
            curr_pids = set(products.keys())
            prev_pids = set(prev_products.keys())
            added = curr_pids - prev_pids
            removed = prev_pids - curr_pids
            coverage_step = max(len(added), len(removed)) > COVERAGE_STEP_SHARE * len(prev_pids)
            if coverage_step:
                coverage_changes.append({"date": date_str, "products_before": len(prev_pids),
                                         "products_after": len(curr_pids)})

            cuts = 0
            hikes = 0
            for pid in curr_pids & prev_pids:
                brand, cat1, title, fp, sp = products[pid]
                _, _, _, _, prev_sp = prev_products[pid]
                if prev_sp <= 0:
                    continue
                ratio = (sp - prev_sp) / prev_sp
                if ratio <= -0.02:
                    cuts += 1
                    if date_str > cutoff_30d and brand:
                        brand_price_cuts_30d[brand] += 1
                    if date_str > cutoff_7d and brand:
                        brand_price_cuts_7d[brand] += 1
                    if date_str > cutoff_7d and brand and title:
                        recent_cuts.append({
                            "date": date_str,
                            "brand": brand,
                            "title": title[:90],
                            "category": cat1,
                            "old_price": round(prev_sp, 2),
                            "new_price": round(sp, 2),
                            "change_pct": round(ratio * 100.0, 1),
                        })
                elif ratio >= 0.02:
                    hikes += 1
                    if date_str > cutoff_7d and brand and title:
                        recent_hikes.append({
                            "date": date_str,
                            "brand": brand,
                            "title": title[:90],
                            "category": cat1,
                            "old_price": round(prev_sp, 2),
                            "new_price": round(sp, 2),
                            "change_pct": round(ratio * 100.0, 1),
                        })

            if date_str > cutoff_30d and not coverage_step:
                for pid in added:
                    b = products[pid][0]
                    if b:
                        brand_new_30d[b] += 1

            stockouts = 0
            restocks = 0
            for sku, (in_st, brand, cat1) in sku_stock.items():
                prev_state = prev_skus.get(sku)
                if prev_state is None:
                    continue
                was_in = prev_state[0]
                if was_in and not in_st:
                    stockouts += 1
                    if date_str > cutoff_7d and brand:
                        brand_stockouts_7d[brand] += 1
                elif (not was_in) and in_st:
                    restocks += 1
                    if date_str > cutoff_7d and brand:
                        brand_restocks_7d[brand] += 1

            day_entry.update(
                new_products=None if coverage_step else len(added),
                removed_products=None if coverage_step else len(removed),
                price_cuts=cuts,
                price_hikes=hikes,
                stockouts=stockouts,
                restocks=restocks,
            )

        series.append(day_entry)
        prev_products = products
        prev_skus = sku_stock

        if idx == len(daily_files) - 1:
            latest_products = products
            latest_skus = sku_stock
            latest_qty_filled_pct = round(100.0 * qty_filled / total_skus, 1) if total_skus else 0.0

    brand_shift = matched_shift(ref_products, latest_products, lambda p: p[0])
    dept_shift = matched_shift(ref_products, latest_products, lambda p: p[1])
    matched_30d, delta_30d = brand_shift.get(None, (0, None))

    def shift_pp(table, name):
        n, delta = table.get(name, (0, None))
        return round(delta, 1) if n >= MIN_MATCHED else None

    change_dates = {c["date"] for c in coverage_changes}
    segments = same_product_segments(marks, change_dates)
    # A coverage change inside the window would mix a changed product list into the rate.
    comparable = sellout_ref_skus is not None and not any(d > sellout_ref_date for d in change_dates)
    sellout = sellout_rates(sellout_ref_skus, latest_skus) if comparable else {}
    sellout_all = sellout.get(None, (0, None))

    # Aggregate latest-day Brand & Department metrics
    brand_rows = defaultdict(lambda: {"prods": 0, "disc": 0, "disc_sum": 0.0, "prices": [], "skus": 0, "in_stock": 0})
    dept_rows = defaultdict(lambda: {"prods": 0, "disc": 0, "disc_sum": 0.0, "prices": [], "skus": 0, "in_stock": 0})

    for pid, (brand, cat1, title, fp, sp) in latest_products.items():
        is_disc = fp > 0 and sp < fp * 0.995
        disc_val = (1.0 - sp / fp) * 100.0 if is_disc else 0.0
        if brand:
            b = brand_rows[brand]
            b["prods"] += 1
            b["prices"].append(sp)
            if is_disc:
                b["disc"] += 1
                b["disc_sum"] += disc_val
        d = dept_rows[cat1]
        d["prods"] += 1
        d["prices"].append(sp)
        if is_disc:
            d["disc"] += 1
            d["disc_sum"] += disc_val

    for sku, (in_st, brand, cat1) in latest_skus.items():
        if brand and brand in brand_rows:
            brand_rows[brand]["skus"] += 1
            if in_st:
                brand_rows[brand]["in_stock"] += 1
        if cat1 in dept_rows:
            dept_rows[cat1]["skus"] += 1
            if in_st:
                dept_rows[cat1]["in_stock"] += 1

    # Top 25 brands by product count (minimum 80 products for statistical stability)
    brands_out = []
    for brand, b in sorted(brand_rows.items(), key=lambda kv: kv[1]["prods"], reverse=True):
        if b["prods"] < 80:
            continue
        md_pct = round(100.0 * b["disc"] / b["prods"], 1)
        delta_pp = shift_pp(brand_shift, brand)
        avg_disc = round(b["disc_sum"] / b["disc"], 1) if b["disc"] else 0.0
        in_st_pct = round(100.0 * b["in_stock"] / b["skus"], 1) if b["skus"] else 0.0
        brands_out.append({
            "brand": brand,
            "products": b["prods"],
            "skus": b["skus"],
            "markdown_pct": md_pct,
            "markdown_delta_30d_pp": delta_pp,
            "avg_discount_pct": avg_disc,
            "median_price_usd": round(statistics.median(b["prices"])),
            "in_stock_pct": in_st_pct,
            "sellout_rate_7d_pct": sellout[brand][1] if sellout.get(brand, (0,))[0] >= MIN_MATCHED else None,
            "stockouts_7d": brand_stockouts_7d.get(brand, 0),
            "restocks_7d": brand_restocks_7d.get(brand, 0),
            "new_products_30d": brand_new_30d.get(brand, 0),
            "price_cuts_30d": brand_price_cuts_30d.get(brand, 0),
        })
        if len(brands_out) >= 25:
            break

    depts_out = []
    for cat1, d in sorted(dept_rows.items(), key=lambda kv: kv[1]["prods"], reverse=True):
        if d["prods"] < 50:
            continue
        md_pct = round(100.0 * d["disc"] / d["prods"], 1)
        depts_out.append({
            "department": cat1,
            "products": d["prods"],
            "skus": d["skus"],
            "markdown_pct": md_pct,
            "markdown_delta_30d_pp": shift_pp(dept_shift, cat1),
            "avg_discount_pct": round(d["disc_sum"] / d["disc"], 1) if d["disc"] else 0.0,
            "median_price_usd": round(statistics.median(d["prices"])),
            "in_stock_pct": round(100.0 * d["in_stock"] / d["skus"], 1) if d["skus"] else 0.0,
        })

    # Deduplicate & rank notable recent price moves (prefer well-known high-value luxury pieces)
    def top_moves(items, limit, reverse_sort=False):
        seen = set()
        # Sort by date desc, then absolute dollar move desc
        ordered = sorted(
            items,
            key=lambda x: (x["date"], abs(x["new_price"] - x["old_price"])),
            reverse=True,
        )
        out = []
        brand_cap = Counter()
        for it in ordered:
            key = (it["brand"], it["title"])
            if key in seen or brand_cap[it["brand"]] >= 2:
                continue
            if it["old_price"] < 250:
                continue
            seen.add(key)
            brand_cap[it["brand"]] += 1
            out.append(it)
            if len(out) >= limit:
                break
        return out

    prices = [(v[3], v[4]) for v in latest_products.values()]
    cuts_depth = [(1.0 - sp / fp) * 100.0 for fp, sp in prices if is_marked_down(fp, sp)]
    sellout_leaders = sorted(
        ({"brand": b, "sizes": n, "sellout_rate_pct": rate} for b, (n, rate) in sellout.items()
         if b and n >= MIN_SELLOUT_SIZES), key=lambda x: (-x["sellout_rate_pct"], x["brand"]))[:8]
    cut_leaders = [{"brand": b, "products_cut": n} for b, n in
                   sorted(brand_price_cuts_7d.items(), key=lambda kv: (-kv[1], kv[0]))[:8]]

    last = series[-1]
    first = series[0]
    last_7 = [s for s in series if s["date"] > cutoff_7d and s["stockouts"] is not None]

    summary = {
        "retailer": "Bergdorf Goodman",
        "domain": "bergdorfgoodman.com",
        "schema": "size-level",
        "currency": "USD",
        "first_date": first["date"],
        "latest_date": last["date"],
        "ref_30d_date": ref_30d_date,
        "days_tracked": len(series),
        "total_sku_observations": total_sku_observations,
        "latest_products": last["products"],
        "latest_skus": last["skus"],
        "latest_markdown_products": last["markdown_products"],
        "latest_markdown_pct": last["markdown_pct"],
        "markdown_delta_30d_pp": delta_30d,
        "markdown_delta_30d_matched_products": matched_30d,
        "latest_avg_discount_pct": last["avg_discount_pct"],
        "latest_in_stock_pct": last["in_stock_pct"],
        "qty_filled_pct": latest_qty_filled_pct,
        "price_cuts_7d": sum(s["price_cuts"] or 0 for s in last_7),
        "price_hikes_7d": sum(s["price_hikes"] or 0 for s in last_7),
        "stockouts_7d": sum(s["stockouts"] or 0 for s in last_7),
        "restocks_7d": sum(s["restocks"] or 0 for s in last_7),
        "sellout_rate_7d_pct": sellout_all[1],
        "sellout_sizes_compared": sellout_all[0],
        "new_products_7d": sum(s["new_products"] or 0 for s in last_7),
        "brands_tracked": len(brand_rows),
        "missing_dates": missing_dates(dates),
        "coverage_changes": coverage_changes,
        "generated_at_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }

    return {
        "summary": summary,
        "same_product_markdown": segments,
        "price_bands": banded(PRICE_BANDS, [fp for fp, _ in prices], [is_marked_down(*x) for x in prices]),
        "discount_depth": banded(DEPTH_BANDS, cuts_depth),
        "sellout_leaders_7d": sellout_leaders,
        "price_cut_leaders_7d": cut_leaders,
        "daily_series": series,
        "departments": depts_out,
        "brands": brands_out,
        "recent_price_cuts": top_moves(recent_cuts, 12),
        "recent_price_hikes": top_moves(recent_hikes, 8),
    }


# --------------------------------------------------------------------------- static page
# The same text assets/luxury-tracker.js writes, so the page reads the same with and without JavaScript.

def _int(n):
    return "–" if n is None else f"{n:,}"


def _usd(n):
    return f"${round(n):,}" if n >= 100 else f"${n:.2f}"


def _pp(n):
    return "–" if n is None else f"{n:+.1f} pp" if round(n, 1) else "0.0 pp"


def _shift_class(n, up=0.0):
    return "num lt-up" if n is not None and n > up else "num lt-down" if n is not None and n < 0 else "num muted"


def _pct(n):
    return "–" if n is None else f"{n:.1f}%"


def _nice_date(iso):
    d = dt.date.fromisoformat(iso)
    return f"{d.day} {d:%b}"


def segment_text(seg):
    a, b = seg["points"][0], seg["points"][-1]
    move = "rose" if b["markdown_pct"] > a["markdown_pct"] else "fell" if b["markdown_pct"] < a["markdown_pct"] else "held"
    return (f"{_nice_date(seg['start'])} to {_nice_date(seg['end'])}: across the same {_int(seg['products'])} products, the "
            + (f"share on markdown {move} from {a['markdown_pct']:.1f}% to {b['markdown_pct']:.1f}%." if move != "held"
               else f"share on markdown held at {b['markdown_pct']:.1f}%."))


def week_points(payload):
    """Plain sentences for the last seven days, each one read straight from the payload."""
    s, out = payload["summary"], []
    cuts = [b for b in payload["price_cut_leaders_7d"] if b["products_cut"]][:3]
    if cuts:
        names = ", ".join(f"{b['brand']} ({_int(b['products_cut'])})" for b in cuts)
        out.append(("Price cuts", f"{_int(s['price_cuts_7d'])} price cuts of 2% or more in seven days, against "
                                  f"{_int(s['price_hikes_7d'])} increases. Most cuts: {names}."))
    sell = payload["sellout_leaders_7d"][:3]
    if sell:
        names = ", ".join(f"{b['brand']} ({b['sellout_rate_pct']:.1f}%)" for b in sell)
        out.append(("Sell-out", f"{s['sellout_rate_7d_pct']:.1f}% of sizes in stock a week ago are now out of stock. "
                                f"Fastest: {names}."))
    segs = payload["same_product_markdown"]
    if segs:
        out.append(("Markdown trend", segment_text(segs[-1])))
    bands = [b for b in payload["price_bands"] if b["products"] >= 100]
    if bands:
        hi, lo = max(bands, key=lambda b: b["share_pct"]), min(bands, key=lambda b: b["share_pct"])
        out.append(("Price position", f"Products listed at {_lower_label(hi['label'])} are discounted most often "
                                      f"({hi['share_pct']:.1f}%); {_lower_label(lo['label'])} least often "
                                      f"({lo['share_pct']:.1f}%)."))
    return out


def _lower_label(label):
    return label[0].lower() + label[1:]


def same_product_svg(payload, width, height):
    """The same-product markdown lines as a static SVG. Colours come from style.css classes."""
    segs = payload["same_product_markdown"]
    if not segs:
        return '<p class="sample-status">Not enough comparable days yet.</p>'
    day = dt.date.fromisoformat
    first, last = day(segs[0]["start"]), day(segs[-1]["end"])
    span = max(1, (last - first).days)
    values = [p["markdown_pct"] for g in segs for p in g["points"]]
    top = max(10, -(-int(max(values) + 1) // 10) * 10)
    left, right, up, down = 44, 56, 14, 30
    x = lambda d: left + (day(d) - first).days / span * (width - left - right)
    y = lambda v: up + (1 - v / top) * (height - up - down)
    label = " ".join(segment_text(g) for g in segs)
    o = [f'<svg class="lt-svg" viewBox="0 0 {width} {height}" role="img" aria-label="{html_lib.escape(label)}">']
    for t in range(0, top + 1, 10):
        o.append(f'<line class="lt-grid" x1="{left}" x2="{width - right}" y1="{y(t):.1f}" y2="{y(t):.1f}"/>'
                 f'<text class="lt-axis" x="{left - 8}" y="{y(t) + 4:.1f}" text-anchor="end">{t}%</text>')
    for g in segs:
        pts = [f"{x(p['date']):.1f},{y(p['markdown_pct']):.1f}" for p in g["points"]]
        end = g["points"][-1]
        o.append(f'<path class="lt-line" d="M {" L ".join(pts)}"/>'
                 f'<circle class="lt-dot is-last" cx="{x(end["date"]):.1f}" cy="{y(end["markdown_pct"]):.1f}" r="4.5"/>'
                 f'<text class="lt-value" x="{x(end["date"]) + (9 if g is segs[-1] else 0):.1f}" '
                 f'y="{y(end["markdown_pct"]) + (4 if g is segs[-1] else -11):.1f}" '
                 f'text-anchor="{"start" if g is segs[-1] else "middle"}">{end["markdown_pct"]:.1f}%</text>')
    ticks = [segs[0]["start"], *(g["start"] for g in segs[1:]), segs[-1]["end"]]
    for i, d in enumerate(ticks):
        anchor = "start" if i == 0 else "end" if i == len(ticks) - 1 else "middle"
        if 0 < i < len(ticks) - 1 and x(ticks[-1]) - x(d) < 90:
            continue
        o.append(f'<text class="lt-axis" x="{x(d):.1f}" y="{height - 8}" text-anchor="{anchor}">{_nice_date(d)}</text>')
    step = (width - left - right) / span
    for g in segs:
        for p in g["points"]:
            o.append(f'<rect class="lt-hit" x="{x(p["date"]) - step / 2:.1f}" y="{up}" width="{step:.1f}" '
                     f'height="{height - up - down}"><title>{p["date"]}: {p["markdown_pct"]:.1f}% of the same '
                     f'{_int(g["products"])} products on markdown</title></rect>')
    o.append("</svg>")
    return "".join(o)


def bar_rows(rows, scale=100.0):
    esc = html_lib.escape
    return "".join(
        f'<li><span class="label">{esc(n)}</span><span class="track"><span style="--pct: '
        f'{min(100.0, 100.0 * v / scale if scale else 0):.1f}%"></span></span><span class="value">{v:.1f}%</span></li>'
        for n, v in rows)


def shared_blocks(payload, svg_size):
    """HTML between `<!-- tracker:NAME:start -->` marks, on either page."""
    esc = html_lib.escape
    sell = payload["sellout_leaders_7d"]
    top = max([b["sellout_rate_pct"] for b in sell], default=0)
    return {
        "chart": same_product_svg(payload, *svg_size),
        "week": "".join(f"<div><dt>{esc(k)}</dt><dd>{esc(v)}</dd></div>" for k, v in week_points(payload)),
        "sellout": bar_rows([(b["brand"], b["sellout_rate_pct"]) for b in sell], top)
                   or '<li>Coverage changed inside the last seven days, so no rate is shown.</li>',
        "sellout-top": bar_rows([(b["brand"], b["sellout_rate_pct"]) for b in sell[:4]], top)
                       or '<li>Coverage changed this week, so no rate is shown.</li>',
        "price-bands": bar_rows([(b["label"], b["share_pct"]) for b in payload["price_bands"]],
                                max(b["share_pct"] for b in payload["price_bands"])),
        "depth": bar_rows([(b["label"], b["share_pct"]) for b in payload["discount_depth"]],
                          max(b["share_pct"] for b in payload["discount_depth"])),
    }


def fill_blocks(page, blocks, name):
    """Replace every tracker block the page declares. A page without any block is a mistake."""
    seen = 0

    def put(m):
        nonlocal seen
        seen += 1
        return m.group(1) + blocks[m.group(2)] + m.group(3)

    page = re.sub(r"(<!-- tracker:([a-z-]+):start -->).*?(<!-- tracker:\2:end -->)", put, page, flags=re.S)
    if not seen:
        raise RuntimeError(f"{name}: no tracker block found")
    return page


def render_home(page: str, payload) -> str:
    """index.html with its tracker figures and blocks taken from `payload`."""
    page = fill_blocks(page, shared_blocks(payload, (470, 230)), "index.html")
    for key, text in summary_texts(payload["summary"]).items():
        page = re.sub(rf'(data-lt="{key}">)[^<]*(<)', lambda m: m.group(1) + html_lib.escape(text) + m.group(2), page)
    return page


def days_phrase(s):
    return f"{s['days_tracked']} {'daily files' if s['missing_dates'] else 'consecutive days'}"


def summary_texts(s):
    return {
        "latest-date": s["latest_date"],
        "date-range": f"{s['first_date']} to {s['latest_date']} ({days_phrase(s)})",
        "total-obs": f"{s['total_sku_observations'] / 1e6:.2f}M",
        "latest-products": _int(s["latest_products"]),
        "latest-skus": _int(s["latest_skus"]),
        "md-pct": f"{s['latest_markdown_pct']:.1f}%",
        "md-sub": f"{_pp(s['markdown_delta_30d_pp'])} in 30 days, same products · "
                  f"{_int(s['latest_markdown_products'])} products",
        "avg-disc": f"{s['latest_avg_discount_pct']:.1f}%",
        "stockouts-7d": _int(s["stockouts_7d"]),
        "stockouts-sub": f"vs {_int(s['restocks_7d'])} restocks · {_int(s['price_cuts_7d'])} price cuts",
        "brands-tracked": _int(s["brands_tracked"]),
        "qty-filled": f"{s['qty_filled_pct']:.1f}%",
        "sellout-7d": _pct(s["sellout_rate_7d_pct"]),
        "sellout-sub": (f"of {_int(s['sellout_sizes_compared'])} sizes in stock a week earlier"
                        if s["sellout_rate_7d_pct"] is not None else "Not comparable this week: coverage changed"),
        "days-tracked": str(s["days_tracked"]),
    }


def render_page(page: str, payload) -> str:
    """luxury-tracker.html with every figure taken from `payload`. Raises when a target is missing."""
    s = payload["summary"]
    esc = html_lib.escape

    def sub(pattern, text):
        nonlocal page
        page, n = re.subn(pattern, lambda m: m.group(1) + text + m.group(2), page, flags=re.S)
        if not n:
            raise RuntimeError(f"luxury-tracker.html: nothing matches {pattern!r}")

    page = fill_blocks(page, shared_blocks(payload, (960, 310)), "luxury-tracker.html")
    for key, text in summary_texts(s).items():
        sub(rf'(data-lt="{key}">)[^<]*(<)', esc(text))
    sub(r'(<meta name="description" content=")[^"]*(")',
        f"Daily price, markdown and size-level stockout tracking across {_int(s['latest_products'])} luxury products "
        f"and {_int(s['latest_skus'])} SKUs at Bergdorf Goodman. Updated daily from our own feed.")
    sub(r'(<meta property="og:description" content=")[^"]*(")',
        f"{s['days_tracked']}-day daily price, markdown and stockout intelligence across "
        f"{_int(s['brands_tracked'])} luxury brands at Bergdorf Goodman.")
    sub(r'(id="trend-readout"[^>]*>)[^<]*(<)', " ".join(
        f"{_nice_date(g['start'])} to {_nice_date(g['end'])}: {g['points'][0]['markdown_pct']:.1f}% to "
        f"{g['points'][-1]['markdown_pct']:.1f}% of the same {_int(g['products'])} products on markdown."
        for g in payload["same_product_markdown"]))

    depts = payload["departments"]
    ranked = sorted((d for d in depts if d["products"] >= 500), key=lambda d: -d["markdown_pct"])
    if len(ranked) >= 4:
        hi, lo = ranked[:2], ranked[-2:][::-1]
        sub(r'(id="dept-title">[^<]*</h2>\s*<p class="block-desc">)[^<]*(<)', esc(
            f"Markdown share is highest in {hi[0]['department']} ({hi[0]['markdown_pct']:.1f}%) and "
            f"{hi[1]['department']} ({hi[1]['markdown_pct']:.1f}%), lowest in {lo[0]['department']} "
            f"({lo[0]['markdown_pct']:.1f}%) and {lo[1]['department']} ({lo[1]['markdown_pct']:.1f}%)."))

    def body(tbody_id, rows):
        sub(rf'(<tbody id="{tbody_id}">).*?(</tbody>)',
            "\n" + "".join(f"              <tr>{r}</tr>\n" for r in rows) + "            ")

    def td(text, cls=""):
        return f'<td class="{cls}">{esc(str(text))}</td>' if cls else f"<td>{esc(str(text))}</td>"

    def cut(x):
        return f"{x:.1f}%" if x > 0 else "–"

    body("dept-tbody", [
        td(d["department"], "lt-strong") + td(_int(d["products"]), "num") + td(f"{d['markdown_pct']:.1f}%")
        + td(_pp(d["markdown_delta_30d_pp"]), _shift_class(d["markdown_delta_30d_pp"]))
        + td(cut(d["avg_discount_pct"]), "num") + td(_usd(d["median_price_usd"]), "num")
        + td(f"{d['in_stock_pct']:.1f}%", "num") for d in depts])
    body("brands-tbody", [
        td(b["brand"], "lt-strong") + td(_int(b["products"]), "num") + td(f"{b['markdown_pct']:.1f}%")
        + td(_pp(b["markdown_delta_30d_pp"]), _shift_class(b["markdown_delta_30d_pp"], 5))
        + td(cut(b["avg_discount_pct"]), "num") + td(_pct(b["sellout_rate_7d_pct"]), "num")
        + td(_int(b["new_products_30d"]), "num") + td(_usd(b["median_price_usd"]), "num")
        for b in sorted(payload["brands"], key=lambda b: (-b["markdown_pct"], -b["products"]))])
    body("moves-tbody", [
        td(m["date"], "num muted") + td(m["brand"], "lt-strong") + td(m["title"], "clip") + td(m["category"], "muted")
        + td(_usd(m["old_price"]), "num muted") + td(_usd(m["new_price"]), "num")
        + td(f"{m['change_pct']:+.1f}%", "num lt-down" if m["change_pct"] < 0 else "num lt-up")
        for m in payload["recent_price_cuts"]])
    return page


def main() -> int:
    ap = argparse.ArgumentParser(description="Build aggregated Bergdorf luxury tracker JSON.")
    ap.add_argument(
        "--source-dir",
        required=True,
        help="Directory holding del-<feed id>-*_data_file.txt daily snapshots",
    )
    ap.add_argument(
        "--feed-id",
        default=os.environ.get("LUXURY_TRACKER_FEED_ID", ""),
        help="Private feed id in the snapshot file names (default: env LUXURY_TRACKER_FEED_ID)",
    )
    ap.add_argument("--archive-dir", help="Crawl archive (<date>/job-*.E0005.csv) for days no longer in staging")
    ap.add_argument("--cache-dir", default="~/.cache/luxury-tracker", help="Where parsed days are kept for good")
    ap.add_argument(
        "--out",
        default=str(Path(__file__).resolve().parent.parent / "api" / "luxury-tracker.json"),
        help="Output JSON path",
    )
    ap.add_argument("--commit-push", action="store_true", help="Commit and push the JSON and the page if changed")
    args = ap.parse_args()
    if not args.feed_id:
        ap.error("--feed-id or env LUXURY_TRACKER_FEED_ID is required")

    staging = find_daily_files(Path(args.source_dir).expanduser(), args.feed_id)
    if not staging:
        print("luxury-tracker: no delivered file in --source-dir", file=sys.stderr)
        return 1
    archive = find_archive_files(Path(args.archive_dir).expanduser()) if args.archive_dir else {}
    files = collect_days(staging, archive, Path(args.cache_dir).expanduser())
    payload = compute_analytics(files)

    out_path = Path(args.out).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    rendered = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"

    # Skip write if only generated_at_utc changed. Still fall through to the commit step: a file
    # written by an earlier run whose push failed is "unchanged" on disk but not yet committed.
    unchanged = False
    if out_path.exists():
        try:
            old = json.loads(out_path.read_text(encoding="utf-8"))
            old_cmp = dict(old, summary={k: v for k, v in old.get("summary", {}).items() if k != "generated_at_utc"})
            new_cmp = dict(payload, summary={k: v for k, v in payload["summary"].items() if k != "generated_at_utc"})
            unchanged = old_cmp == new_cmp
        except Exception:
            pass

    s = payload["summary"]
    if unchanged:
        print(f"luxury-tracker: unchanged ({s['latest_date']}, {s['days_tracked']} days)")
    else:
        out_path.write_text(rendered, encoding="utf-8")
        print(
            f"luxury-tracker: wrote {out_path} ({len(rendered):,} bytes) | "
            f"{s['first_date']}..{s['latest_date']} ({s['days_tracked']}d) | "
            f"prods={s['latest_products']:,} md={s['latest_markdown_pct']}% ({_pp(s['markdown_delta_30d_pp'])} 30d) | "
            f"7d cuts={s['price_cuts_7d']:,} stockouts={s['stockouts_7d']:,}"
        )

    pages = [(out_path.parent.parent / "luxury-tracker.html", render_page),
             (out_path.parent.parent / "index.html", render_home)]
    for page_path, render in pages:
        if page_path.exists():
            page = page_path.read_text(encoding="utf-8")
            new_page = render(page, payload)
            if new_page != page:
                page_path.write_text(new_page, encoding="utf-8")
                print(f"luxury-tracker: wrote {page_path.name}")

    if args.commit_push:
        repo = out_path.parent.parent
        # The JSON may be uncommitted, so the tree can be dirty: stash it around the rebase.
        subprocess.run(["git", "-C", str(repo), "pull", "--rebase", "--autostash", "origin", "main"], check=True)
        tracked = [str(p.relative_to(repo)) for p in (out_path, *(x for x, _ in pages)) if p.exists()]
        subprocess.run(["git", "-C", str(repo), "add", *tracked], check=True)
        diff = subprocess.run(["git", "-C", str(repo), "diff", "--cached", "--quiet"])
        if diff.returncode != 0:
            msg = f"Update Bergdorf luxury tracker ({s['latest_date']}, {s['days_tracked']}d)"
            subprocess.run(["git", "-C", str(repo), "commit", "-m", msg], check=True)
            subprocess.run(["git", "-C", str(repo), "push", "origin", "main"], check=True)
            print("luxury-tracker: committed and pushed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
