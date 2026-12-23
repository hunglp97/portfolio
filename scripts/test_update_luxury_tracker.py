"""Offline tests for update_luxury_tracker.py: python3 -m unittest scripts/test_update_luxury_tracker.py"""
import gzip
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import update_luxury_tracker as t  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
FEED = "feedX"


def row(pid, sku, brand="Prada", full=1000, price=1000, stock="1", qty="3", cat="Women", title="Bag"):
    cells = [""] * 54
    for i, v in zip(t.DELIVERY_COLS, (pid, sku, brand, title, stock, qty, cat, f"{full:.2f}", f"{price:.2f}")):
        cells[i] = v
    cells[0] = "prd"
    return cells


def write_delivery(d, date, rows):
    p = d / f"del-{FEED}-{date}-abc-att1_data_file.txt"
    p.write_text("\n".join(";".join(r) for r in rows) + "\n", encoding="utf-8")
    return p


def write_archive(d, date, rows, job="job-1"):
    """Same rows as the crawl archive stores them: BOM, header line, one column fewer in front."""
    names = [f"c{i}" for i in range(54)]
    for i, n in zip(t.DELIVERY_COLS, t.HEADER_NAMES):
        names[i] = n
    (d / date).mkdir(parents=True, exist_ok=True)
    p = d / date / f"{job}.E0005.csv"
    p.write_text("\ufeff" + "\n".join(";".join(r[1:]) for r in [names] + rows) + "\n", encoding="utf-8")
    return p


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.staging, self.archive, self.cache = (Path(tmp.name) / n for n in ("staging", "archive", "cache"))
        self.staging.mkdir()
        self.archive.mkdir()

    def days(self):
        return t.collect_days(t.find_daily_files(self.staging, FEED), t.find_archive_files(self.archive), self.cache,
                              workers=1)


class Sources(Base):
    def test_header_and_headerless_files_parse_to_the_same_day(self):
        rows = [row("p1", "s1", price=600), row("p1", "s2", stock="0", qty="0")]
        a = write_delivery(self.staging, "2026-12-01", rows)
        b = write_archive(self.archive, "2026-12-01", rows)
        self.assertEqual(t.parse_day(str(a)), t.parse_day(str(b)))

    def test_a_packed_archive_day_reads_like_the_plain_file(self):
        plain = write_archive(self.archive, "2026-12-01", [row("p1", "s1", price=600)])
        want = t.parse_day(str(plain))
        packed = Path(str(plain) + ".gz")
        packed.write_bytes(gzip.compress(plain.read_bytes()))
        plain.unlink()
        self.assertEqual(t.find_archive_files(self.archive), {"2026-12-01": str(packed)})
        self.assertEqual(t.parse_day(str(packed)), want)

    def test_a_day_survives_after_its_file_is_purged(self):
        old = write_delivery(self.staging, "2026-12-01", [row("p1", "s1")])
        write_delivery(self.staging, "2026-12-02", [row("p1", "s1")])
        self.assertEqual([d for d, _ in self.days()], ["2026-12-01", "2026-12-02"])
        old.unlink()
        self.assertEqual([d for d, _ in self.days()], ["2026-12-01", "2026-12-02"])

    def test_archive_fills_old_days_but_never_one_newer_than_the_last_delivery(self):
        write_archive(self.archive, "2026-12-01", [row("p1", "s1")])
        write_delivery(self.staging, "2026-12-02", [row("p1", "s1")])
        write_archive(self.archive, "2026-12-03", [row("p1", "s1")])
        self.assertEqual([d for d, _ in self.days()], ["2026-12-01", "2026-12-02"])

    def test_the_delivered_file_wins_and_a_redelivery_is_parsed_again(self):
        write_archive(self.archive, "2026-12-01", [row("p1", "s1", price=900)])
        p = write_delivery(self.staging, "2026-12-01", [row("p1", "s1", price=800)])
        self.assertEqual(t.load_day(dict(self.days())["2026-12-01"])[0]["p1"][4], 800)
        p.write_text(";".join(row("p1", "s1", price=700)) + "\n", encoding="utf-8")
        os.utime(p, (p.stat().st_mtime + 10,) * 2)
        self.assertEqual(t.load_day(dict(self.days())["2026-12-01"])[0]["p1"][4], 700)

    def test_an_empty_day_is_not_cached(self):
        write_archive(self.archive, "2026-12-01", [])
        write_delivery(self.staging, "2026-12-02", [row("p1", "s1")])
        self.assertEqual([d for d, _ in self.days()], ["2026-12-02"])


class Analytics(Base):
    def payload(self):
        base = [row(f"p{i}", f"s{i}", price=1000) for i in range(100)]
        cut = [row(f"p{i}", f"s{i}", price=600 if i < 30 else 1000) for i in range(100)]
        # The crawl starts to see 400 more products, none on markdown.
        wide = cut + [row(f"w{i}", f"ws{i}") for i in range(400)]
        wide_next = wide + [row("n1", "ns1")]
        for d, rows in (("2026-11-10", base), ("2026-11-11", cut), ("2026-12-12", wide), ("2026-12-13", wide_next)):
            write_delivery(self.staging, d, rows)
        return t.compute_analytics(self.days())

    def test_wider_coverage_does_not_pass_for_less_markdown(self):
        p = self.payload()
        s = p["summary"]
        self.assertEqual(s["ref_30d_date"], "2026-11-11")
        self.assertAlmostEqual(s["latest_markdown_pct"], 100 * 30 / 501, places=1)
        self.assertEqual((s["markdown_delta_30d_pp"], s["markdown_delta_30d_matched_products"]), (0.0, 100))
        self.assertEqual(p["brands"][0]["markdown_delta_30d_pp"], 0.0)
        self.assertEqual([c["date"] for c in s["coverage_changes"]], ["2026-12-12"])

    def test_new_products_skip_the_day_coverage_changed(self):
        p = self.payload()
        self.assertEqual([d["new_products"] for d in p["daily_series"]], [None, 0, None, 1])
        self.assertEqual(p["summary"]["new_products_7d"], 1)
        self.assertEqual(p["brands"][0]["new_products_30d"], 1)

    def test_same_product_line_ignores_new_products_and_breaks_at_a_coverage_change(self):
        day = lambda marked, extra=0: {**{f"p{i}": i < marked for i in range(10)}, **{f"x{i}": True for i in range(extra)}}
        marks = [(f"2026-11-{d:02d}", day(2 if d < 5 else 4, extra=d)) for d in range(1, 9)]
        marks[0][1].pop("x0")
        marks += [(f"2026-11-{d:02d}", day(1)) for d in range(9, 12)]
        segs = t.same_product_segments(marks, {"2026-11-09"})
        self.assertEqual([(g["start"], g["end"], g["products"]) for g in segs], [("2026-11-01", "2026-11-08", 10)])
        self.assertEqual([p["markdown_pct"] for p in segs[0]["points"]], [20.0] * 4 + [40.0] * 4)

    def test_sellout_counts_only_sizes_in_stock_then_and_still_listed(self):
        old = {"a": (True, "X", ""), "b": (True, "X", ""), "gone": (True, "X", ""), "out": (False, "X", "")}
        new = {"a": (False, "X", ""), "b": (True, "X", ""), "out": (False, "X", ""), "new": (False, "X", "")}
        self.assertEqual(t.sellout_rates(old, new), {None: (2, 50.0), "X": (2, 50.0)})

    def test_no_sellout_rate_across_a_coverage_change(self):
        for n in range(1, 9):
            rows = [row(f"p{i}", f"s{i}", stock="0" if n == 8 and i < 25 else "1") for i in range(100 if n < 4 else 200)]
            write_delivery(self.staging, f"2026-12-{n:02d}", rows)
        self.assertIsNone(t.compute_analytics(self.days())["summary"]["sellout_rate_7d_pct"])
        write_delivery(self.staging, "2026-12-11", [row(f"p{i}", f"s{i}", stock="0" if i < 50 else "1") for i in range(200)])
        s = t.compute_analytics(self.days())["summary"]
        self.assertEqual((s["sellout_rate_7d_pct"], s["sellout_sizes_compared"]), (25.0, 200))

    def test_bands(self):
        rows = t.banded(((0, 10, "low"), (10, None, "high")), [5, 10, 20], [True, False, True])
        self.assertEqual([(r["products"], r["share_pct"]) for r in rows], [(1, 100.0), (2, 50.0)])

    def test_missing_days_are_listed(self):
        self.assertEqual(t.missing_dates(["2026-12-01", "2026-12-03"]), ["2026-12-02"])
        self.assertEqual(t.missing_dates(["2026-12-01", "2026-12-02"]), [])


class Page(unittest.TestCase):
    def setUp(self):
        self.page = (ROOT / "luxury-tracker.html").read_text(encoding="utf-8")
        self.payload = json.loads((ROOT / "api" / "luxury-tracker.json").read_text(encoding="utf-8"))
        s = self.payload["summary"]
        s.setdefault("missing_dates", [])
        s["latest_products"] = 987654
        self.payload["recent_price_cuts"][0].update(title='A <b>&"x"', brand="Dolce & Gabbana")

    def test_every_figure_is_replaced_and_text_is_escaped(self):
        out = t.render_page(self.page, self.payload)
        self.assertEqual(out.count("987,654"), 2)
        self.assertIn("Dolce &amp; Gabbana", out)
        self.assertNotIn("<b>&", out)
        self.assertIn(self.payload["summary"]["latest_date"], out)
        for key in ("latest-date", "total-obs", "qty-filled"):
            self.assertIn(f'data-lt="{key}"', out)

    def test_rendering_twice_changes_nothing(self):
        once = t.render_page(self.page, self.payload)
        self.assertEqual(t.render_page(once, self.payload), once)

    def test_home_page_renders_every_block_and_is_stable(self):
        home = (ROOT / "index.html").read_text(encoding="utf-8")
        once = t.render_home(home, self.payload)
        self.assertEqual(t.render_home(once, self.payload), once)
        self.assertIn("987,654", once)
        for name in ("chart", "sellout-top", "week"):
            self.assertNotIn(f"<!-- tracker:{name}:start --><!--", once)
        with self.assertRaises(RuntimeError):
            t.render_home("<p>no blocks</p>", self.payload)

    def test_pages_render_when_no_sellout_rate_exists(self):
        self.payload["summary"].update(sellout_rate_7d_pct=None, sellout_sizes_compared=0)
        self.payload["sellout_leaders_7d"] = []
        for b in self.payload["brands"]:
            b["sellout_rate_7d_pct"] = None
        self.assertIn("Coverage changed inside the last seven days", t.render_page(self.page, self.payload))

    def test_a_missing_target_stops_the_run(self):
        with self.assertRaises(RuntimeError):
            t.render_page(self.page.replace('id="dept-tbody"', 'id="x"'), self.payload)


if __name__ == "__main__":
    unittest.main()
