#!/usr/bin/env python3
"""Aggregate daily Bergdorf Goodman snapshots into public time-series JSON.

Reads consecutive daily semicolon-delimited snapshot files from the crawler's
staging directory and emits a compact, aggregated JSON file (`api/luxury-tracker.json`)
for hlpdata.com/luxury-tracker.html. No raw catalog rows are exported.

Usage on ubuntu-server:
    LUXURY_TRACKER_FEED_ID=<feed id> python3 scripts/update_luxury_tracker.py \
        --source-dir <staging dir> --out api/luxury-tracker.json

The feed id is private: pass it through the environment or --feed-id, never commit it.
"""
import argparse
import csv
import datetime as dt
import glob
import json
import os
import re
import statistics
import subprocess
import sys
from collections import Counter, defaultdict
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


def parse_day(path: str):
    """Stream one daily file into compact product-level & SKU-stock dictionaries."""
    # products[pid] = (brand, cat1, title, full_price, price)
    products = {}
    # sku_stock[sku_id] = (in_stock_bool, brand, cat1)
    sku_stock = {}
    total_skus = 0
    in_stock_skus = 0
    qty_filled = 0

    with open(path, encoding="utf-8", errors="replace", newline="") as f:
        for row in csv.reader(f, delimiter=";"):
            if len(row) <= COL_PRICE:
                continue
            pid = row[COL_PRODUCT].strip()
            if not pid:
                continue
            sku = row[COL_SKU].strip() or pid
            brand = row[COL_BRAND].strip()
            title = row[COL_TITLE].strip()
            in_st = row[COL_IN_STOCK].strip() == "1"
            qty_raw = row[COL_QTY].strip()
            cat1 = row[COL_CAT1].strip() or "Other"
            fp = parse_float(row[COL_FULL_PRICE])
            sp = parse_float(row[COL_PRICE])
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
    brand_30d_snapshot = {}
    dept_30d_snapshot = {}

    recent_cuts = []
    recent_hikes = []

    latest_products = None
    latest_skus = None
    latest_qty_filled_pct = 0.0

    for idx, (date_str, filepath) in enumerate(daily_files):
        products, sku_stock, total_skus, in_stock_skus, qty_filled = parse_day(filepath)
        total_sku_observations += total_skus

        n_prods = len(products)
        disc_pcts = []
        brand_prods = Counter()
        brand_disc = Counter()
        dept_prods = Counter()
        dept_disc = Counter()

        for pid, (brand, cat1, title, fp, sp) in products.items():
            if brand:
                brand_prods[brand] += 1
            dept_prods[cat1] += 1
            if fp > 0 and sp < fp * 0.995:
                pct = (1.0 - sp / fp) * 100.0
                disc_pcts.append(pct)
                if brand:
                    brand_disc[brand] += 1
                dept_disc[cat1] += 1

        n_disc = len(disc_pcts)
        md_pct = round(100.0 * n_disc / n_prods, 2) if n_prods else 0.0
        avg_disc = round(sum(disc_pcts) / n_disc, 1) if n_disc else 0.0
        in_stock_pct = round(100.0 * in_stock_skus / total_skus, 2) if total_skus else 0.0

        if date_str == ref_30d_date:
            for b, cnt in brand_prods.items():
                brand_30d_snapshot[b] = round(100.0 * brand_disc[b] / cnt, 2) if cnt else 0.0
            for c, cnt in dept_prods.items():
                dept_30d_snapshot[c] = round(100.0 * dept_disc[c] / cnt, 2) if cnt else 0.0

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

            if date_str > cutoff_30d:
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
                new_products=len(added),
                removed_products=len(removed),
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
        prev_md = brand_30d_snapshot.get(brand)
        delta_pp = round(md_pct - prev_md, 1) if prev_md is not None else None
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
        prev_md = dept_30d_snapshot.get(cat1)
        depts_out.append({
            "department": cat1,
            "products": d["prods"],
            "skus": d["skus"],
            "markdown_pct": md_pct,
            "markdown_delta_30d_pp": round(md_pct - prev_md, 1) if prev_md is not None else None,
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

    last = series[-1]
    first = series[0]
    ref_entry = next((s for s in series if s["date"] == ref_30d_date), first)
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
        "markdown_delta_30d_pp": round(last["markdown_pct"] - ref_entry["markdown_pct"], 2),
        "markdown_delta_full_pp": round(last["markdown_pct"] - first["markdown_pct"], 2),
        "latest_avg_discount_pct": last["avg_discount_pct"],
        "latest_in_stock_pct": last["in_stock_pct"],
        "qty_filled_pct": latest_qty_filled_pct,
        "price_cuts_7d": sum(s["price_cuts"] or 0 for s in last_7),
        "price_hikes_7d": sum(s["price_hikes"] or 0 for s in last_7),
        "stockouts_7d": sum(s["stockouts"] or 0 for s in last_7),
        "restocks_7d": sum(s["restocks"] or 0 for s in last_7),
        "new_products_7d": sum(s["new_products"] or 0 for s in last_7),
        "brands_tracked": len(brand_rows),
        "generated_at_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }

    return {
        "summary": summary,
        "daily_series": series,
        "departments": depts_out,
        "brands": brands_out,
        "recent_price_cuts": top_moves(recent_cuts, 12),
        "recent_price_hikes": top_moves(recent_hikes, 8),
    }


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
    ap.add_argument(
        "--out",
        default=str(Path(__file__).resolve().parent.parent / "api" / "luxury-tracker.json"),
        help="Output JSON path",
    )
    ap.add_argument("--commit-push", action="store_true", help="Commit and push api/luxury-tracker.json if changed")
    args = ap.parse_args()
    if not args.feed_id:
        ap.error("--feed-id or env LUXURY_TRACKER_FEED_ID is required")

    files = find_daily_files(Path(args.source_dir).expanduser(), args.feed_id)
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
            f"prods={s['latest_products']:,} md={s['latest_markdown_pct']}% ({s['markdown_delta_30d_pp']:+.1f}pp 30d) | "
            f"7d cuts={s['price_cuts_7d']:,} stockouts={s['stockouts_7d']:,}"
        )

    if args.commit_push:
        repo = out_path.parent.parent
        # The JSON may be uncommitted, so the tree can be dirty: stash it around the rebase.
        subprocess.run(["git", "-C", str(repo), "pull", "--rebase", "--autostash", "origin", "main"], check=True)
        subprocess.run(["git", "-C", str(repo), "add", str(out_path.relative_to(repo))], check=True)
        diff = subprocess.run(["git", "-C", str(repo), "diff", "--cached", "--quiet"])
        if diff.returncode != 0:
            msg = f"Update Bergdorf luxury tracker ({s['latest_date']}, {s['days_tracked']}d)"
            subprocess.run(["git", "-C", str(repo), "commit", "-m", msg], check=True)
            subprocess.run(["git", "-C", str(repo), "push", "origin", "main"], check=True)
            print("luxury-tracker: committed and pushed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
