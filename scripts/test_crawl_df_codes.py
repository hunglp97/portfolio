#!/usr/bin/env python3
"""Unit tests for Delta Force code crawler (scripts/crawl_df_codes.py)."""

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import crawl_df_codes as crawler  # noqa: E402


class TestNormalizeCode(unittest.TestCase):
    def test_valid_codes(self):
        for code in ("DELTAFORCE2026", "PTR-32", "dJ8qArxYTQDbjzVc2WQw", "ga_aurora", "DF0922"):
            self.assertEqual(crawler.normalize_code(code), code)

    def test_strips_wrapping_punctuation(self):
        self.assertEqual(crawler.normalize_code("  `DFTEATOP` "), "DFTEATOP")

    def test_rejects_noise_and_loadouts(self):
        for bad in (
            "",
            "Copy",
            "ACTIVE",
            "Expired",
            "123456",
            "~30× DF<creator>XMAS",
            "M4A1-Warfare-6F0A1B2C3D4E5F6G7H8I9J0",
            "A-B-C-D",
            "裂变S10",
            "has space",
            "abc",
        ):
            self.assertIsNone(crawler.normalize_code(bad), f"Expected None for {bad!r}")


class TestHtmlExtraction(unittest.TestCase):
    def test_codemoi_extracts_code_tags(self):
        html = """
        <div class="card"><code>DFTEATOP</code><button>Copy</button></div>
        <div class="card"><code>dJ8qArxYTQDbjzVc2WQw</code></div>
        <div class="card"><code>Copy</code></div>
        """
        got = crawler.extract_codes_from_html("https://codemoi.net/games/delta-force/", html)
        self.assertEqual(got, ["DFTEATOP", "dJ8qArxYTQDbjzVc2WQw"])

    def test_thegoop_extracts_data_code(self):
        html = """
        <div class="goop-code-chip">
          <button data-code="DELTAFORCE2026"><span class="goop-code-value">DELTAFORCE2026</span></button>
          <button data-code="PTR-32"></button>
        </div>
        """
        got = crawler.extract_codes_from_html("https://thegoop.io/game/delta-force", html)
        self.assertEqual(got, ["DELTAFORCE2026", "PTR-32"])

    def test_vietnamese_table_respects_column_order_and_expired_status(self):
        html = """
        <table>
          <tr><th>Thời hạn</th><th>Giftcode</th><th>Quà tặng</th><th>Trạng thái</th></tr>
          <tr><td>Mới</td><td>DFVNA4T8Z6P3</td><td>Quà</td><td>Còn hiệu lực</td></tr>
          <tr><td>Cũ</td><td>OLDEXPIRED1</td><td>Quà</td><td>Đã hết hạn</td></tr>
          <tr><td>Cũ</td><td>EXPIRED2025</td><td>Quà</td><td>Expired</td></tr>
        </table>
        """
        got = crawler.extract_codes_from_html("https://cellphones.com.vn/sforum/code-delta-force-garena", html)
        self.assertEqual(got, ["DFVNA4T8Z6P3"])

    def test_ign_expired_yes_column(self):
        html = """
        <table>
          <tr><th>Code</th><th>Rewards</th><th>Expired</th></tr>
          <tr><td>DFHAWK</td><td>Crate</td><td>No</td></tr>
          <tr><td>DF0922</td><td>Resources</td><td>Yes</td></tr>
        </table>
        """
        got = crawler.extract_codes_from_html("https://www.ign.com/wikis/delta-force/Delta_Force_Codes", html)
        self.assertEqual(got, ["DFHAWK"])


class TestDiscoveryAndMerge(unittest.TestCase):
    def test_discover_urls_filters_domains_and_loadouts(self):
        ddg_html = """
        <a class="result__a" href="https://duckduckgo.com/l/?uddg=https%3A%2F%2Fmaytinhdaiviet.com%2Fcode-delta-force-2026%2F">Code Delta Force 2026</a>
        <a class="result__a" href="https://duckduckgo.com/l/?uddg=https%3A%2F%2Ffptshop.com.vn%2Fcode-sung-delta-force-loadout">Code thiet lap sung Delta Force</a>
        <a class="result__a" href="https://duckduckgo.com/l/?uddg=https%3A%2F%2Funknown-spam.xyz%2Fdelta-force-codes">Delta Force Codes</a>
        """
        got = crawler.discover_urls(lambda _u: ddg_html, existing_urls=set(), limit=5)
        self.assertEqual(got, ["https://maytinhdaiviet.com/code-delta-force-2026/"])

    def test_merge_and_save_codes_dedupes_case_insensitively(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "df-codes.json"
            p.write_text(
                json.dumps({"version": "1.0.2", "last_updated": "2026-10-27 06:28:06", "count": 1, "codes": ["DFHAWK"]}),
                encoding="utf-8",
            )
            now = datetime(2026, 11, 26, 16, 5, 0, tzinfo=timezone(timedelta(hours=7)))
            added, total = crawler.merge_and_save_codes(
                p, ["dfhawk", "DELTAFORCE2026", "deltaforce2026", "PTR-32"], now=now, apply=True
            )
            self.assertEqual(added, ["DELTAFORCE2026", "PTR-32"])
            self.assertEqual(total, 3)
            saved = json.loads(p.read_text(encoding="utf-8"))
            self.assertEqual(saved["count"], 3)
            self.assertEqual(saved["last_updated"], "2026-11-26 16:05:00")
            self.assertEqual(saved["codes"], ["DFHAWK", "DELTAFORCE2026", "PTR-32"])


if __name__ == "__main__":
    unittest.main()
