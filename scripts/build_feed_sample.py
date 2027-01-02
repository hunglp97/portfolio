#!/usr/bin/env python3
"""Free sample of the US luxury feed for developers: samples/luxury-feed/. Same file names, columns and index.json as a paid link.

  python3 scripts/build_feed_sample.py | tar -x -C samples/luxury-feed        (runs on ubuntu-server, where the feed files are)

Two fixed days and five brands, whole products only, at most 300 rows per brand and store: enough to test code, not the product."""
import csv, gzip, hashlib, io, json, sys, tarfile, unicodedata, re
from pathlib import Path
ROOT = Path.home() / "data-lake/_feed/us-luxury-daily"
DAYS = ("2026-12-23", "2026-12-24")
BRANDS = ("The Row", "Khaite", "Chloe", "Victoria Beckham", "Simkhai")
STORES = {"bergdorf": "Bergdorf Goodman", "shopbop": "Shopbop", "24s": "24S"}
CAP = 300
norm = lambda s: re.sub(r"[^a-z0-9]", "", unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower())
WANT = {norm(b) for b in BRANDS}

def rows(store, day):
    with gzip.open(ROOT / day / f"{store}_{day}.csv.gz", "rt", encoding="utf-8-sig", newline="") as fh:
        r = csv.DictReader(fh); return r.fieldnames, [x for x in r if norm(x["brand"]) in WANT]

def add(tar, name, data):
    t = tarfile.TarInfo(name); t.size = len(data); t.mode = 0o644; tar.addfile(t, io.BytesIO(data))

def main():
    tar = tarfile.open(fileobj=sys.stdout.buffer, mode="w|"); days = []
    for store, retailer in STORES.items():
        data = {d: rows(store, d) for d in DAYS}
        first = {}
        for x in data[DAYS[0]][1]: first.setdefault((norm(x["brand"]), x["product_code"]), []).append(x)
        both = {x["product_code"] for x in data[DAYS[1]][1]}
        keep, used = set(), {}
        for (b, p), xs in sorted(first.items()):
            if p in both and used.get(b, 0) + len(xs) <= CAP: keep.add(p); used[b] = used.get(b, 0) + len(xs)
        for d in DAYS:
            cols, xs = data[d]; xs = [x for x in xs if x["product_code"] in keep]
            buf = io.StringIO(newline=""); w = csv.DictWriter(buf, cols, lineterminator="\n"); w.writeheader(); w.writerows(xs)
            blob = gzip.compress(buf.getvalue().encode("utf-8"), mtime=0); name = f"{store}_{d}.csv.gz"
            add(tar, name, blob)
            if d == DAYS[-1]: add(tar, f"{store}_latest.csv.gz", blob)
            days.append({"store": store, "retailer": retailer, "date": d, "rows": len(xs), "products": len({(x["product_code"], x["color_info"]) for x in xs}),
                         "brands": len({x["brand"] for x in xs}), "notes": [], "files": {name: {"bytes": len(blob), "sha256": hashlib.sha256(blob).hexdigest()}}})
            print(store, d, len(xs), "rows", file=sys.stderr)
    days.sort(key=lambda m: m["date"], reverse=True)
    add(tar, "index.json", json.dumps({"feed": "US luxury daily tracker", "company": "Free sample: five brands, two days", "first_date": DAYS[0], "last_date": DAYS[-1],
        "days": days}, ensure_ascii=False, indent=1).encode())
    tar.close()
if __name__ == "__main__": main()
