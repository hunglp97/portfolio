"""python3 -m unittest scripts/test_update_store_comparison.py"""
import copy
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import update_store_comparison as t  # noqa: E402

P = lambda n, cut, g="Clothing": [(50.0 if i < cut else 100.0, 100.0, g) for i in range(n)]


def summaries(day_flags=(), products=50000):
    one = lambda i: {"prev_date": f"2026-12-{i - 1:02d}", "flags": list(day_flags) if i == 9 else [], "products": products, "sizes": 100,
                     "sizes_in_stock": 60, "brands": 5, "markdown_pct": 10.0,
                     "events": {"price_cut": 2, "sold_out": 3, "size_removed": 1, "restocked": 4}}
    return {f"2026-12-{i:02d}": one(i) for i in range(2, 10)}


class Figures(unittest.TestCase):
    def test_rates_use_the_first_stores_category_mix(self):
        a = {"x": ("X", P(30, 0) + P(10, 10, "Shoes"))}
        b = {"x": ("X", P(10, 0) + P(90, 90, "Shoes"))}
        self.assertEqual([(r["a_pct"], r["b_pct"]) for r in t.compare(a, b)], [(25.0, 25.0)])

    def test_brands_that_cannot_be_compared_are_left_out(self):
        ok = P(30, 3)
        a = {"small": ("S", P(19, 1)), "mix": ("M", P(30, 0, "Accessories")), "noprice": ("N", ok), "ok": ("O", ok)}
        b = {"small": ("S", ok), "mix": ("M", P(10, 0, "Accessories") + P(40, 0)), "noprice": ("N", P(30, 3) + [(None, None, "Clothing")] * 3), "ok": ("O", ok)}
        self.assertEqual([r["brand"] for r in t.compare(a, b)], ["O"])

    def test_seven_day_counts_need_seven_days_and_a_sound_currency(self):
        s = t.store_line("24s", "2026-12-09", summaries())
        self.assertEqual((s["price_cuts_7d"], s["sizes_gone_7d"], s["sizes_back_7d"]), (14, 28, 28))
        short = {k: v for k, v in summaries().items() if k > "2026-12-05"}
        self.assertIsNone(t.store_line("24s", "2026-12-09", short)["sizes_gone_7d"])
        self.assertIsNone(t.store_line("24s", "2026-12-09", summaries(["price_scale: x90"]))["price_cuts_7d"])

    def test_problems_stop_a_bad_day(self):
        good = {s: summaries() for s, _ in t.STORES}
        self.assertEqual(t.problems(good, "2026-12-09", "2026-12-10"), [])
        self.assertTrue(t.problems(good, "2026-12-09", "2026-12-20"))
        self.assertTrue(t.problems({**good, "24s": summaries(products=100)}, "2026-12-09", "2026-12-09"))
        self.assertTrue(t.problems({**good, "shopbop": summaries(["price_scale: x90"])}, "2026-12-09", "2026-12-09"))


class Page(unittest.TestCase):
    def setUp(self):
        self.page = (ROOT / "luxury-tracker.html").read_text(encoding="utf-8")
        self.data = json.loads((ROOT / "api" / "luxury-stores.json").read_text(encoding="utf-8"))

    def test_render_is_stable_and_escapes(self):
        self.data["pairs"]["24s"]["rows"][0]["brand"] = "A <b>"
        once = t.render(self.page, self.data)
        self.assertIn("A &lt;b&gt;", once)
        self.assertEqual(t.render(once, self.data), once)

    def test_a_missing_block_stops_the_run(self):
        with self.assertRaises(RuntimeError):
            t.render(self.page.replace("stores:calendar:start", "x"), self.data)

    def test_sentences_follow_the_figures(self):
        d = copy.deepcopy(self.data)
        d["pairs"]["24s"].update(brands=20, b_higher=2, a_higher=9)
        self.assertTrue(t.pair_text(d, "24s").startswith("9 of 20 shared brands have a markdown share more than 10 points higher at Bergdorf"))
        d["pairs"]["24s"].update(b_higher=0, a_higher=0)
        self.assertIn("within 10 points", t.pair_text(d, "24s"))
        for x in d["price_cut_calendar"]:
            x["shopbop"] = None
        self.assertIn("Shopbop had no day", t.calendar_text(d))

    def test_no_private_paths_or_ids_in_the_public_json(self):
        text = json.dumps(self.data)
        for bad in ("/home/", "job-", "Githubs", "databoutique"):
            self.assertNotIn(bad, text)


if __name__ == "__main__":
    unittest.main()
