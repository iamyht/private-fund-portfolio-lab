import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from portfolio_system import analytics
from portfolio_system.factor_catalog import list_factor_catalog
from portfolio_system.factor_definitions import (
    FACTOR_CATALOG_VERSION,
    FACTOR_DEFINITIONS,
    FACTOR_STATUSES,
)
from portfolio_system.integrate import preserve_extension_tables
from portfolio_system.migrations import CURRENT_SCHEMA_VERSION, ensure_schema


def create_database(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(analytics.METRICS_SCHEMA)
    ensure_schema(conn)
    conn.commit()
    conn.close()


class FactorCatalogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "factor.db"
        create_database(self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def test_schema_v14_factor_catalog_seed(self):
        conn = sqlite3.connect(self.db)
        schema = conn.execute(
            "SELECT MAX(version) FROM schema_version"
        ).fetchone()[0]
        count = conn.execute(
            "SELECT COUNT(*) FROM factor_catalog"
        ).fetchone()[0]
        series_count = conn.execute(
            "SELECT COUNT(*) FROM factor_return_series"
        ).fetchone()[0]
        statuses = {
            row[0]: row[1]
            for row in conn.execute(
                """
                SELECT availability_status, COUNT(*)
                FROM factor_catalog GROUP BY availability_status
                """
            )
        }
        source_json = conn.execute(
            "SELECT source_series_json, evidence_json "
            "FROM factor_catalog WHERE factor_code='MARKET'"
        ).fetchone()
        conn.close()

        self.assertEqual(schema, CURRENT_SCHEMA_VERSION)
        self.assertEqual(CURRENT_SCHEMA_VERSION, 14)
        self.assertEqual(len(FACTOR_DEFINITIONS), 13)
        self.assertEqual(count, 13)
        self.assertEqual(series_count, 0)
        self.assertEqual(
            set(statuses),
            set(FACTOR_STATUSES),
        )
        self.assertEqual(statuses["AVAILABLE"], 2)
        self.assertEqual(statuses["PROXY_ONLY"], 3)
        self.assertEqual(statuses["CANDIDATE"], 2)
        self.assertEqual(statuses["NOT_AVAILABLE"], 6)
        self.assertIsInstance(json.loads(source_json[0]), list)
        self.assertIsInstance(json.loads(source_json[1]), dict)

    def test_filters_and_proxy_guardrails(self):
        all_rows = list_factor_catalog(db=self.db)
        self.assertEqual(
            all_rows["catalog_version"], FACTOR_CATALOG_VERSION
        )
        self.assertEqual(all_rows["total"], 13)
        self.assertIn("RISK_FREE_RETURN", {
            item["requirement_code"]
            for item in all_rows["data_requirements"]
        })
        self.assertTrue(
            any("CANDIDATE" in note for note in all_rows["notes"])
        )

        available = list_factor_catalog(status="available", db=self.db)
        self.assertEqual(
            {row["factor_code"] for row in available["rows"]},
            {"MARKET", "BOND"},
        )
        proxies = list_factor_catalog(status="PROXY_ONLY", db=self.db)
        self.assertEqual(
            {row["factor_code"] for row in proxies["rows"]},
            {"SIZE", "MICROCAP", "LOW_VOL"},
        )
        self.assertTrue(
            all(not row["walk_forward_eligible"] for row in proxies["rows"])
        )
        candidates = list_factor_catalog(status="CANDIDATE", db=self.db)
        self.assertEqual(
            {row["factor_code"] for row in candidates["rows"]},
            {"VALUE", "INDUSTRY"},
        )
        style_rows = list_factor_catalog(
            factor_group="STYLE", db=self.db
        )
        self.assertTrue(all(row["factor_group"] == "STYLE" for row in style_rows["rows"]))
        with self.assertRaises(ValueError):
            list_factor_catalog(status="BOGUS", db=self.db)
        with self.assertRaises(ValueError):
            list_factor_catalog(factor_group="BOGUS", db=self.db)

    def test_factor_return_series_contract(self):
        conn = sqlite3.connect(self.db)
        columns = {
            row[1] for row in conn.execute("PRAGMA table_info(factor_return_series)")
        }
        required = {
            "factor_code",
            "observation_date",
            "available_at",
            "return_value",
            "construction_version",
            "source_series_id",
            "quality_flag",
        }
        self.assertTrue(required.issubset(columns))
        insert = """
        INSERT INTO factor_return_series(
          factor_code,observation_date,period_start,period_end,available_at,
          return_value,return_type,frequency,source,source_series_id,
          source_version,factor_version,construction_version,quality_flag,
          confidence,is_primary,created_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """
        params = (
            "MARKET", "2026-12-11", "2026-12-07", "2026-12-11",
            "2026-12-11T16:00:00+08:00", 0.012, "TOTAL_RETURN_INDEX",
            "weekly", "WIND", "WIND::H00985.CSI", "v1", "v1",
            "contract-test-1", "OK", "HIGH", 1,
            "2026-12-17T00:00:00+08:00",
        )
        conn.execute(insert, params)
        conn.commit()
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute(insert, params)
        conn.execute(
            insert,
            params[:12] + ("contract-test-2",) + params[13:],
        )
        conn.commit()
        count = conn.execute(
            "SELECT COUNT(*) FROM factor_return_series"
        ).fetchone()[0]
        conn.close()
        self.assertEqual(count, 2)

    def test_factor_tables_survive_extension_preservation(self):
        target = Path(self.tmp.name) / "preserved.db"
        dst = sqlite3.connect(target)
        try:
            copied = preserve_extension_tables(dst, self.db)
            self.assertIn("factor_catalog", copied)
            self.assertIn("factor_return_series", copied)
            self.assertEqual(
                dst.execute(
                    "SELECT COUNT(*) FROM factor_catalog"
                ).fetchone()[0],
                13,
            )
            self.assertIsNotNone(
                dst.execute(
                    """
                    SELECT 1 FROM sqlite_master
                    WHERE type='index' AND name='idx_factor_catalog_status'
                    """
                ).fetchone()
            )
        finally:
            dst.close()


if __name__ == "__main__":
    unittest.main()
