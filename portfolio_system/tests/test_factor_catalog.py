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
)
from portfolio_system.factor_sources import (
    FACTOR_SOURCES,
    list_factor_sources,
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

    def test_schema_v18_factor_status_dimensions(self):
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
        legacy = {
            row[0]: row[1]
            for row in conn.execute(
                "SELECT availability_status, COUNT(*) FROM factor_catalog "
                "GROUP BY availability_status"
            )
        }
        dimensions = {}
        for column in (
            "factor_type",
            "definition_status",
            "series_status",
            "quality_status",
        ):
            dimensions[column] = {
                row[0]: row[1]
                for row in conn.execute(
                    f"SELECT {column}, COUNT(*) FROM factor_catalog "
                    f"GROUP BY {column}"
                )
            }
        market = conn.execute(
            """
            SELECT factor_type,definition_status,series_status,quality_status
            FROM factor_catalog WHERE factor_code='MARKET'
            """
        ).fetchone()
        source_json = conn.execute(
            "SELECT source_series_json, evidence_json "
            "FROM factor_catalog WHERE factor_code='MARKET'"
        ).fetchone()
        sources = conn.execute(
            "SELECT COUNT(*) FROM factor_data_sources"
        ).fetchone()[0]
        conn.close()

        self.assertEqual(schema, CURRENT_SCHEMA_VERSION)
        self.assertEqual(CURRENT_SCHEMA_VERSION, 18)
        self.assertEqual(len(FACTOR_DEFINITIONS), 13)
        self.assertEqual(count, 13)
        self.assertEqual(series_count, 0)
        self.assertEqual(
            legacy,
            {
                "AVAILABLE": 2,
                "PROXY_ONLY": 3,
                "CANDIDATE": 2,
                "NOT_AVAILABLE": 6,
            },
        )
        self.assertEqual(
            dimensions["factor_type"],
            {"STANDARD": 8, "PROXY": 4, "DERIVED": 1},
        )
        self.assertEqual(
            dimensions["definition_status"],
            {"CONFIRMED": 5, "CANDIDATE": 2, "NOT_DEFINED": 6},
        )
        self.assertEqual(
            dimensions["series_status"],
            {"NOT_GENERATED": 5, "NOT_AVAILABLE": 8},
        )
        self.assertEqual(dimensions["quality_status"], {"UNASSESSED": 13})
        self.assertEqual(
            tuple(market),
            ("STANDARD", "CONFIRMED", "NOT_GENERATED", "UNASSESSED"),
        )
        self.assertIsInstance(json.loads(source_json[0]), list)
        self.assertIsInstance(json.loads(source_json[1]), dict)
        self.assertEqual(sources, len(FACTOR_SOURCES))

    def test_filters_do_not_use_legacy_status_as_primary(self):
        all_rows = list_factor_catalog(db=self.db)
        self.assertEqual(
            all_rows["catalog_version"], FACTOR_CATALOG_VERSION
        )
        self.assertEqual(all_rows["total"], 13)
        self.assertEqual(
            all_rows["counts_by_factor_type"]["PROXY"], 4
        )
        self.assertIn("RISK_FREE_RETURN", {
            item["requirement_code"]
            for item in all_rows["data_requirements"]
        })
        self.assertIn(
            "factor_type", all_rows["status_semantics"]
        )
        market = next(
            row for row in all_rows["rows"]
            if row["factor_code"] == "MARKET"
        )
        self.assertEqual(market["series_status"], "NOT_GENERATED")
        self.assertEqual(market["definition_status"], "CONFIRMED")
        self.assertIn("legacy_availability_status", market)
        self.assertNotIn("availability_status", market)

        proxies = list_factor_catalog(factor_type="PROXY", db=self.db)
        self.assertEqual(
            {row["factor_code"] for row in proxies["rows"]},
            {"SIZE", "MICROCAP", "LOW_VOL", "VALUE"},
        )
        confirmed = list_factor_catalog(
            definition_status="CONFIRMED", db=self.db
        )
        self.assertEqual(
            {row["factor_code"] for row in confirmed["rows"]},
            {"MARKET", "BOND", "SIZE", "MICROCAP", "LOW_VOL"},
        )
        not_generated = list_factor_catalog(
            series_status="NOT_GENERATED", db=self.db
        )
        self.assertEqual(
            {row["factor_code"] for row in not_generated["rows"]},
            {"MARKET", "BOND", "SIZE", "MICROCAP", "LOW_VOL"},
        )
        unassessed = list_factor_catalog(
            quality_status="UNASSESSED", db=self.db
        )
        self.assertEqual(unassessed["total"], 13)
        with self.assertRaises(ValueError):
            list_factor_catalog(factor_type="BOGUS", db=self.db)
        with self.assertRaises(ValueError):
            list_factor_catalog(definition_status="BOGUS", db=self.db)
        with self.assertRaises(ValueError):
            list_factor_catalog(series_status="BOGUS", db=self.db)
        with self.assertRaises(ValueError):
            list_factor_catalog(quality_status="BOGUS", db=self.db)

    def test_source_registry_governance(self):
        payload = list_factor_sources(db=self.db)
        self.assertEqual(payload["total"], len(FACTOR_SOURCES))
        by_id = {row["source_id"]: row for row in payload["rows"]}
        self.assertEqual(
            by_id["portfolio_system.market_series"]["status"],
            "GOVERNED",
        )
        self.assertTrue(
            by_id["portfolio_system.market_series"]["allowed_for_formal"]
        )
        self.assertEqual(
            by_id["qeei_cache"]["status"], "REFERENCE_ONLY"
        )
        self.assertFalse(by_id["qeei_cache"]["allowed_for_formal"])
        self.assertEqual(
            by_id["cfets_dr007_weighted_history"]["status"],
            "NOT_AVAILABLE",
        )
        only_governed = list_factor_sources(
            status="GOVERNED", db=self.db
        )
        self.assertEqual(
            [row["source_id"] for row in only_governed["rows"]],
            ["portfolio_system.market_series"],
        )
        with self.assertRaises(ValueError):
            list_factor_sources(status="BOGUS", db=self.db)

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
            self.assertIn("factor_data_sources", copied)
            self.assertIn("factor_data_runs", copied)
            for table in (
                "factor_quality_runs",
                "factor_quality_checks",
                "factor_quality_snapshots",
                "factor_quality_anomaly_reviews",
            ):
                self.assertIn(table, copied)
            self.assertEqual(
                dst.execute(
                    "SELECT COUNT(*) FROM factor_catalog"
                ).fetchone()[0],
                13,
            )
            self.assertEqual(
                dst.execute(
                    "SELECT COUNT(*) FROM factor_data_sources"
                ).fetchone()[0],
                len(FACTOR_SOURCES),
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
