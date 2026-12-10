from __future__ import annotations

import sqlite3
import json
import tempfile
import unittest
from pathlib import Path

import browser_crawl
from glyph_decoder import decode_glyph_images
from performance_history import normalize_api_payload
from nuxt_payload import (
    extract_categories,
    extract_funds,
    extract_paging,
    parse_html,
)

ROOT = Path(__file__).resolve().parents[1]


class NuxtPayloadTests(unittest.TestCase):
    def test_private_ranking_fixture(self):
        html = (ROOT / "_probe" / "p1.html").read_text(encoding="utf-8")
        root = parse_html(html)
        funds = extract_funds(root)
        paging = extract_paging(root)

        self.assertEqual(50, len(funds))
        self.assertTrue(all(str(row["fund_id"]).startswith("HF") for row in funds))
        self.assertEqual(886, paging["total"])
        self.assertEqual(18, paging["pages"])

    def test_public_ranking_fixture_has_categories(self):
        html = (ROOT / "_probe" / "p2.html").read_text(encoding="utf-8")
        root = parse_html(html)
        funds = extract_funds(root)
        categories = extract_categories(root)

        self.assertEqual(30, len(funds))
        self.assertTrue(any(row["fund_id"] == "MF00003RV0" for row in funds))
        self.assertGreaterEqual(len(categories), 10)


class BrowserStorageTests(unittest.TestCase):
    def test_restricted_nav_is_not_a_number_and_numeric_nav_upgrades(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = browser_crawl.ensure_db(Path(tmp) / "funds.db")
            restricted = {
                "fund_id": "HF00000001",
                "fund_name": "测试私募",
                "first_strategy": "股票策略",
                "price_date": "认证可见",
                "nav": "认证可见",
                "list": [],
            }
            rows, public, unavailable = browser_crawl.save_page(
                conn,
                {"list": [restricted]},
                1,
                "https://example.test/smph",
                "2026-12-06T00:00:00+08:00",
            )
            self.assertEqual((1, 0, 1), (rows, public, unavailable))

            numeric = {
                "fund_id": "HF00000001",
                "fund_name": "测试私募",
                "first_strategy": "股票策略",
                "price_date": "2026-12-04",
                "nav": "1.2345",
                "cumulative_nav": "1.2345",
            }
            browser_crawl.save_page(
                conn,
                {"list": [numeric]},
                2,
                "https://example.test/smph",
                "2026-12-06T01:00:00+08:00",
            )
            stored = conn.execute(
                "SELECT nav, nav_is_public FROM nav_snapshot "
                "WHERE fund_id=? AND price_date=?",
                ("HF00000001", "2026-12-04"),
            ).fetchone()
            self.assertEqual(("1.2345", 1), stored)
            conn.close()

    def test_non_private_records_are_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = browser_crawl.ensure_db(Path(tmp) / "funds.db")
            rows, public, unavailable = browser_crawl.save_page(
                conn,
                {"list": [{"fund_id": "MF00000001", "nav": "1.0"}]},
                1,
                "https://example.test/smph",
                "2026-12-06T00:00:00+08:00",
            )
            self.assertEqual((0, 0, 0), (rows, public, unavailable))
            self.assertEqual(
                0, conn.execute("SELECT COUNT(*) FROM funds").fetchone()[0]
            )
            conn.close()


class GlyphDecoderTests(unittest.TestCase):
    def test_visible_nav_glyphs_match_rendered_values(self):
        rows = json.loads(
            (ROOT / "_probe" / "glyph_samples.json").read_text(encoding="utf-8")
        )
        expected = {
            "HF00006B9H": "1.2659",
            "HF0000DPD6": "1.1842",
        }
        for row in rows:
            fund_id = row["fundId"]
            if fund_id not in expected:
                continue
            images = [
                item["src"]
                for item in row["images"]
                if float(item["width"].removesuffix("px")) >= 4
                and item["visibility"] == "visible"
            ]
            decoded = decode_glyph_images(images)
            self.assertIsNotNone(decoded)
            self.assertEqual(expected[fund_id], decoded[0])


class PerformanceHistoryTests(unittest.TestCase):
    def test_cumulative_return_curve_becomes_rebased_nav(self):
        payload = {
            "categories": ["2026-11-27", "2026-11-30", "2026-12-01"],
            "default_benchmark": {"id": "IN00000008", "name": "沪深300"},
            "data": {
                "HF00000000": {
                    "ret": [10.0, 20.0, 25.0],
                    "bonus": [None, 0.10, None],
                    "split": [],
                    "reward": [],
                },
                "IN00000008": [1.0, 2.0, 3.0],
                "compare": [8.0, 15.0, 20.0],
            },
        }
        rows = normalize_api_payload(
            payload, "HF00000000", "https://example.test"
        )
        self.assertEqual(3, len(rows))
        self.assertEqual("2026-12-01", rows[-1]["data_date"])
        self.assertAlmostEqual(1.25, rows[-1]["nav_index_rebased"])
        self.assertEqual("沪深300", rows[-1]["benchmark_name"])
        self.assertEqual("0.1", rows[1]["dividend_raw"])


if __name__ == "__main__":
    unittest.main()
