import sqlite3
import tempfile
import unittest
from pathlib import Path

from portfolio_system import analytics
from portfolio_system.candidate_pool import (
    build_candidate_pool,
    diff_candidate_pools,
    get_candidate_pool_run,
    normalize_parameters,
    query_candidate_pool_items,
)
from portfolio_system.migrations import CURRENT_SCHEMA_VERSION, ensure_schema


class CandidatePoolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "candidate.db"
        conn = sqlite3.connect(self.db)
        conn.executescript(analytics.METRICS_SCHEMA)
        ensure_schema(conn)
        self._insert_instrument(
            conn,
            "PF000001",
            "稳健策略A类份额",
            "股票策略",
            "管理人家族",
            {
                "annual_return": 0.10,
                "annual_vol": 0.07,
                "sharpe": 1.30,
                "max_drawdown": -0.08,
                "es95_loss": 0.02,
            },
        )
        self._insert_instrument(
            conn,
            "PF000002",
            "稳健策略B类份额",
            "股票策略",
            "管理人家族",
            {
                "annual_return": 0.11,
                "annual_vol": 0.078,
                "sharpe": 1.10,
                "max_drawdown": -0.09,
                "es95_loss": 0.025,
            },
        )
        self._insert_instrument(
            conn,
            "PF000003",
            "被支配产品",
            "股票策略",
            "其他家族",
            {
                "annual_return": 0.06,
                "annual_vol": 0.075,
                "sharpe": 0.70,
                "max_drawdown": -0.15,
                "es95_loss": 0.04,
            },
        )
        self._insert_instrument(
            conn,
            "PF000004",
            "CTA趋势一号",
            "CTA",
            "CTA家族",
            {
                "annual_return": 0.12,
                "annual_vol": 0.12,
                "sharpe": 1.00,
                "max_drawdown": -0.10,
                "es95_loss": 0.03,
            },
        )
        self._insert_instrument(
            conn,
            "PF000005",
            "质量不达标",
            "股票策略",
            "风险家族",
            {
                "annual_return": 0.20,
                "annual_vol": 0.06,
                "sharpe": 2.00,
                "max_drawdown": -0.04,
                "es95_loss": 0.01,
                "data_quality_grade": "C",
            },
        )
        self._insert_instrument(
            conn,
            "PF000006",
            "历史不足",
            "债券",
            "短历史家族",
            {
                "annual_return": 0.08,
                "annual_vol": 0.03,
                "sharpe": 1.50,
                "max_drawdown": -0.02,
                "es95_loss": 0.005,
                "years": 1.0,
                "weekly_obs": 52,
                "analysis_obs": 52,
            },
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        self.tmp.cleanup()

    def _insert_instrument(
        self,
        conn: sqlite3.Connection,
        global_id: str,
        display_name: str,
        strategy: str,
        family: str,
        metrics: dict,
        asset_class: str = "private",
    ) -> None:
        conn.execute(
            """
            INSERT INTO instrument_catalog(
              global_id,asset_class,source_key,source_id,display_name,full_name,
              strategy,strategy_l1,strategy_l2,company,manager,fund_family,
              nav_count,first_date,last_date,updated_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                global_id,
                asset_class,
                asset_class,
                global_id,
                display_name,
                display_name,
                strategy,
                strategy,
                strategy,
                family,
                "测试经理",
                family,
                200,
                "2020-01-01",
                "2026-11-30",
                "2026-12-12T08:00:00+08:00",
            ),
        )
        values = {
            "annual_return": 0.08,
            "annual_vol": 0.08,
            "sharpe": 1.0,
            "max_drawdown": -0.10,
            "es95_loss": 0.02,
            "years": 4.0,
            "weekly_obs": 208,
            "analysis_obs": 208,
            "data_quality_grade": "A",
            "zero_return_rate": 0.05,
            "long_gap_rate": 0.0,
            "smoothing_flag": 0,
            "concentration_flag": 0,
            **metrics,
        }
        conn.execute(
            """
            INSERT INTO instrument_metric_snapshot(
              global_id,asset_class,display_name,strategy,company,manager,
              primary_source,primary_quality,nav_count,weekly_obs,analysis_obs,
              start_date,end_date,years,annual_return,annual_vol,sharpe,
              max_drawdown,es95_loss,es99_loss,zero_return_rate,long_gap_rate,
              smoothing_flag,concentration_flag,data_quality_grade,
              metric_version,computed_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                global_id,
                asset_class,
                display_name,
                strategy,
                family,
                "测试经理",
                asset_class,
                "adjusted",
                values["weekly_obs"],
                values["weekly_obs"],
                values["analysis_obs"],
                "2022-01-01",
                "2026-11-30",
                values["years"],
                values["annual_return"],
                values["annual_vol"],
                values["sharpe"],
                values["max_drawdown"],
                values["es95_loss"],
                values["es95_loss"] * 1.5,
                values["zero_return_rate"],
                values["long_gap_rate"],
                values["smoothing_flag"],
                values["concentration_flag"],
                values["data_quality_grade"],
                "test-metric-v1",
                "2026-12-12T08:30:00+08:00",
            ),
        )

    def test_build_is_versioned_and_auditable(self):
        result = build_candidate_pool(
            name="测试候选池",
            universe_scope="private",
            parameters={
                "allowed_quality_grades": ["A", "B"],
                "min_years": 2,
                "min_weekly_obs": 104,
                "min_analysis_obs": 24,
                "max_per_group_layer": 10,
                "max_total_candidates": 10,
                "max_per_family": 1,
                "max_strategy_share": 0.8,
            },
            db=self.db,
        )
        self.assertEqual(result["schema_version"], CURRENT_SCHEMA_VERSION)
        self.assertEqual(result["data_cutoff"], "2026-11-30")
        self.assertEqual(result["evaluated_count"], 6)
        self.assertGreaterEqual(result["selected_count"], 2)
        self.assertGreater(result["quality_passed_count"], result["selected_count"])
        self.assertTrue(result["data_fingerprint"])
        self.assertTrue(result["groups"])
        self.assertTrue(
            any(
                group["comparable_group"] == "private|股票策略"
                for group in result["groups"]
            )
        )

        items = query_candidate_pool_items(
            result["run_id"],
            decision="",
            size=100,
            db=self.db,
        )
        by_id = {row["global_id"]: row for row in items["rows"]}
        self.assertEqual(by_id["PF000005"]["decision_stage"], "quality")
        self.assertIn("PF000006", by_id)
        self.assertEqual(
            len(
                [
                    row
                    for row in items["rows"]
                    if row["global_id"] in {"PF000001", "PF000002"}
                    and row["decision"] == "selected"
                ]
            ),
            1,
        )
        stages = {row["decision_stage"] for row in items["rows"]}
        self.assertIn("duplicate", stages)
        self.assertIn("pareto", stages)
        selected = [row for row in items["rows"] if row["decision"] == "selected"]
        self.assertTrue(all(row["rank"] is not None for row in selected))

    def test_parameter_validation_and_missing_run(self):
        with self.assertRaises(ValueError):
            normalize_parameters(
                {
                    "vol_low_max": 0.20,
                    "vol_mid_max": 0.10,
                    "vol_high_max": 0.30,
                }
            )
        with self.assertRaises(KeyError):
            get_candidate_pool_run(999, self.db)

    def test_all_universe_preserves_public_and_private_members(self):
        conn = sqlite3.connect(self.db)
        self._insert_instrument(
            conn,
            "OF000001",
            "公募稳健一号",
            "公募股票型",
            "公募家族",
            {
                "annual_return": 0.09,
                "annual_vol": 0.065,
                "sharpe": 1.35,
                "max_drawdown": -0.07,
                "es95_loss": 0.015,
            },
            asset_class="public",
        )
        conn.commit()
        conn.close()
        result = build_candidate_pool(
            name="公私募混合候选池",
            universe_scope="all",
            parameters={
                "min_years": 2,
                "min_weekly_obs": 104,
                "min_analysis_obs": 24,
                "max_total_candidates": 4,
                "max_per_family": 2,
                "max_strategy_share": 0.8,
            },
            db=self.db,
        )
        domains = set(result["summary"]["selected_by_domain"])
        self.assertEqual(domains, {"public", "private"})

    def test_candidate_pool_version_diff_and_attribution(self):
        common = {
            "allowed_quality_grades": ["A", "B"],
            "min_years": 2,
            "min_weekly_obs": 104,
            "min_analysis_obs": 24,
            "max_per_group_layer": 10,
            "max_total_candidates": 10,
            "max_per_family": 1,
            "max_strategy_share": 0.8,
        }
        base = build_candidate_pool(
            name="基准池",
            universe_scope="private",
            parameters=common,
            db=self.db,
        )
        compare = build_candidate_pool(
            name="收紧高波阈值池",
            universe_scope="private",
            parameters={
                **common,
                "vol_low_max": 0.07,
                "vol_mid_max": 0.10,
                "vol_high_max": 0.11,
            },
            db=self.db,
        )
        diff = diff_candidate_pools(
            base["run_id"],
            compare["run_id"],
            db=self.db,
        )
        self.assertEqual(diff["base_run"]["run_id"], base["run_id"])
        self.assertEqual(diff["compare_run"]["run_id"], compare["run_id"])
        self.assertIn(
            "PF000004",
            {item["global_id"] for item in diff["removed"]},
        )
        self.assertTrue(
            any("筛选参数" in reason for reason in diff["attribution"])
        )
        self.assertEqual(
            diff["summary"]["removed_count"],
            len(diff["removed"]),
        )


if __name__ == "__main__":
    unittest.main()
