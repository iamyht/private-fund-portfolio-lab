import sqlite3
import tempfile
import unittest
from pathlib import Path

from portfolio_system.analytics import METRICS_SCHEMA
from portfolio_system.migrations import ensure_schema
from portfolio_system.integrate import preserve_extension_tables
from portfolio_system.screening_engine import (
    classify_volatility,
    delete_custom_preset,
    get_screening_run,
    list_presets,
    run_all_system_presets,
    run_screening,
    save_custom_preset,
)


class MultiVolatilityScreeningTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "analysis.db"
        conn = sqlite3.connect(self.db)
        conn.executescript(METRICS_SCHEMA)
        ensure_schema(conn)
        rows = [
            ("LOW8", "边界低波", 0.08, -0.05, 0.10, 1.0, 0.01, "A"),
            ("LOWBAD", "低波回撤超标", 0.04, -0.20, 0.10, 1.0, 0.01, "A"),
            ("MID801", "刚超八成波", 0.0801, -0.10, 0.10, 1.0, 0.03, "A"),
            ("MID15", "边界中波", 0.15, -0.10, 0.10, 1.0, 0.03, "B"),
            ("HIGH151", "刚超十五波", 0.1501, -0.18, 0.12, 1.0, 0.05, "A"),
            ("HIGH25", "边界高波", 0.25, -0.20, 0.12, 1.0, 0.06, "B"),
            ("OUT", "超范围", 0.2501, -0.20, 0.12, 1.0, 0.06, "A"),
            ("PENDING", "无波动", None, -0.10, 0.10, 1.0, 0.03, "A"),
        ]
        conn.executemany(
            """
            INSERT INTO product_metrics(
              canonical_id,display_name,strategy,company,manager,
              primary_source,primary_quality,nav_count,weekly_obs,
              analysis_obs,start_date,end_date,years,total_return,
              annual_return,annual_arithmetic_return,annual_vol,sharpe,
              max_drawdown,es95_loss,es99_loss,data_quality_grade,
              concentration_flag,skew,excess_kurtosis,calmar,
              cagr_ex_best_1,metric_version,computed_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            [
                (
                    canonical_id, name, "测试策略", "测试公司", "", "test",
                    "A", 300, 200, 200, "2018-01-01", "2026-01-01", 8.0,
                    0.5, annual_return, annual_return, annual_vol, sharpe,
                    mdd, es95, es95 * 2, quality, 0, -0.1, 1.0,
                    annual_return / abs(mdd), annual_return * 0.8,
                    "1.5.0", "2026-12-11T00:00:00+08:00",
                )
                for (
                    canonical_id, name, annual_vol, mdd, annual_return,
                    sharpe, es95, quality,
                ) in rows
            ],
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        self.tmp.cleanup()

    def test_volatility_boundaries_are_unique(self):
        cases = {
            0.08: "low",
            0.0800001: "mid",
            0.15: "mid",
            0.1500001: "high",
            0.25: "high",
            0.2500001: "out_of_range",
            None: "pending",
        }
        for value, expected in cases.items():
            self.assertEqual(classify_volatility(value), expected)

    def test_system_presets_create_independent_groups_and_reasons(self):
        result = run_all_system_presets(self.db)
        by_type = {run["group_type"]: run for run in result["runs"]}
        self.assertEqual(by_type["low"]["product_count"], 2)
        self.assertEqual(by_type["mid"]["product_count"], 2)
        self.assertEqual(by_type["high"]["product_count"], 2)
        self.assertEqual(
            by_type["low"]["summary"]["assignments"],
            {"low": 2, "mid": 2, "high": 2, "out_of_range": 1, "pending": 1},
        )
        rejected = [
            item for item in by_type["low"]["results"]
            if item["canonical_id"] == "LOWBAD"
        ][0]
        self.assertEqual(rejected["status"], "rejected")
        self.assertIn("最大回撤超过预设上限", rejected["failure_reasons"])

    def test_same_data_and_parameters_return_same_run(self):
        first = run_screening("system_mid_vol", db=self.db)
        second = run_screening("system_mid_vol", db=self.db)
        self.assertEqual(first["run_id"], second["run_id"])
        self.assertEqual(
            first["data_fingerprint"],
            second["data_fingerprint"],
        )

    def test_custom_preset_crud_and_system_protection(self):
        presets = list_presets(self.db)
        system = next(item for item in presets if item["preset_id"] == "system_low_vol")
        custom = save_custom_preset(
            "自定义低波",
            "low",
            {**system["parameters"], "min_sharpe": 0.9},
            db=self.db,
        )
        self.assertEqual(custom["name"], "自定义低波")
        self.assertEqual(custom["parameters"]["min_sharpe"], 0.9)
        self.assertTrue(delete_custom_preset(custom["preset_id"], self.db))
        with self.assertRaises(ValueError):
            delete_custom_preset("system_low_vol", self.db)

    def test_result_run_can_be_read_back(self):
        run = run_screening("system_high_vol", db=self.db)
        loaded = get_screening_run(run["run_id"], self.db)
        self.assertEqual(loaded["group_type"], "high")
        self.assertEqual(loaded["product_count"], 2)
        self.assertEqual(len(loaded["results"]), 2)

    def test_full_rebuild_preserves_extension_tables(self):
        source = Path(self.tmp.name) / "source.db"
        target = Path(self.tmp.name) / "target.db"
        src = sqlite3.connect(source)
        src.execute(
            """
            CREATE TABLE screening_presets(
              preset_id TEXT PRIMARY KEY,name TEXT,group_type TEXT,
              is_system INTEGER,enabled INTEGER,parameter_version TEXT,
              parameters_json TEXT,created_at TEXT,updated_at TEXT
            )
            """
        )
        src.execute(
            "INSERT INTO screening_presets VALUES(?,?,?,?,?,?,?,?,?)",
            ("custom_x", "保留预设", "mid", 0, 1, "1", "{}", "a", "a"),
        )
        src.execute("CREATE TABLE instrument_catalog(global_id TEXT PRIMARY KEY)")
        src.execute("INSERT INTO instrument_catalog VALUES('PFKEEP01')")
        src.execute(
            "CREATE TABLE candidate_pool_items("
            "run_id INTEGER,global_id TEXT,PRIMARY KEY(run_id,global_id))"
        )
        src.execute("INSERT INTO candidate_pool_items VALUES(7,'PFKEEP01')")
        src.execute(
            "CREATE TABLE equal_weight_searches("
            "search_id INTEGER PRIMARY KEY,pool_run_id INTEGER)"
        )
        src.execute("INSERT INTO equal_weight_searches VALUES(3,7)")
        src.execute(
            "CREATE TABLE etf_price_daily("
            "global_id TEXT,trade_date TEXT,price_basis TEXT,"
            "PRIMARY KEY(global_id,trade_date))"
        )
        src.execute(
            "INSERT INTO etf_price_daily VALUES('OF510300','2026-01-01',"
            "'adjusted_nav_proxy')"
        )
        src.commit()
        src.close()
        dst = sqlite3.connect(target)
        copied = preserve_extension_tables(dst, source)
        count = dst.execute("SELECT COUNT(*) FROM screening_presets").fetchone()[0]
        unified_count = dst.execute(
            "SELECT COUNT(*) FROM instrument_catalog"
        ).fetchone()[0]
        pool_count = dst.execute(
            "SELECT COUNT(*) FROM candidate_pool_items"
        ).fetchone()[0]
        search_count = dst.execute(
            "SELECT COUNT(*) FROM equal_weight_searches"
        ).fetchone()[0]
        etf_count = dst.execute(
            "SELECT COUNT(*) FROM etf_price_daily"
        ).fetchone()[0]
        dst.close()
        self.assertIn("screening_presets", copied)
        self.assertIn("instrument_catalog", copied)
        self.assertIn("candidate_pool_items", copied)
        self.assertIn("equal_weight_searches", copied)
        self.assertIn("etf_price_daily", copied)
        self.assertEqual(count, 1)
        self.assertEqual(unified_count, 1)
        self.assertEqual(pool_count, 1)
        self.assertEqual(search_count, 1)
        self.assertEqual(etf_count, 1)


if __name__ == "__main__":
    unittest.main()
