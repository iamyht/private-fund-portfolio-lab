import json
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd

from portfolio_system import analytics
from portfolio_system import server
from portfolio_system.factor_catalog import list_factor_catalog
from portfolio_system.factor_sources import list_factor_sources
from portfolio_system.integrate import preserve_extension_tables
from portfolio_system.market_data_engine import (
    market_weekly_frame,
    refresh_independent_market_regimes,
)
from portfolio_system.migrations import CURRENT_SCHEMA_VERSION, ensure_schema
from portfolio_system.strategy_classification import (
    classify_source_labels,
    get_classification_history,
    get_current_classification,
    list_strategy_classifications,
    list_taxonomy,
    seed_strategy_classifications,
    update_strategy_classification,
)
from portfolio_system.strategy_profile import (
    build_strategy_profile,
    get_latest_profile_snapshot,
    run_strategy_profiles,
)
from portfolio_system.strategy_taxonomy import STRATEGY_TYPE_CODES, TAXONOMY_VERSION


def create_database(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(analytics.METRICS_SCHEMA)
    ensure_schema(conn)
    conn.commit()
    conn.close()


def insert_instrument(
    conn: sqlite3.Connection,
    global_id: str,
    asset_class: str,
    strategy: str,
    strategy_l1: str,
    strategy_l2: str,
    source_key: str,
    source_id: str | None = None,
) -> None:
    conn.execute(
        """
        INSERT INTO instrument_catalog(
          global_id,asset_class,source_key,source_id,display_name,full_name,
          strategy,strategy_l1,strategy_l2,company,manager,status,
          fund_family,source_quality,nav_count,first_date,last_date,
          updated_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            global_id,
            asset_class,
            source_key,
            source_id or global_id,
            f"测试产品 {global_id}",
            f"测试产品 {global_id}",
            strategy,
            strategy_l1,
            strategy_l2,
            "测试公司",
            "测试经理",
            "active",
            f"测试家族 {global_id}",
            "adjusted",
            100,
            "2024-01-01",
            "2026-12-11",
            "2026-12-17T00:00:00+08:00",
        ),
    )


class StrategyClassificationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "classification.db"
        create_database(self.db)
        conn = sqlite3.connect(self.db)
        insert_instrument(
            conn, "PF1", "private", "量化股多", "2020200", "量化多头",
            "test_private", "PF1",
        )
        insert_instrument(
            conn, "PF2", "private", "主观股多", "股票策略", "主观多头",
            "test_private", "PF2",
        )
        insert_instrument(
            conn, "PF3", "private", "CTA", "期货及衍生品策略", "量化CTA",
            "test_private", "PF3",
        )
        insert_instrument(
            conn, "PF4", "private", "股票对冲", "股票策略", "股票市场中性",
            "test_private", "PF4",
        )
        insert_instrument(
            conn, "OF1", "public", "指数型-股票", "公募基金", "指数型-股票",
            "test_public", "000001",
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        self.tmp.cleanup()

    def test_schema_taxonomy_and_source_mapping(self):
        conn = sqlite3.connect(self.db)
        schema = conn.execute(
            "SELECT MAX(version) FROM schema_version"
        ).fetchone()[0]
        taxonomy = list_taxonomy(self.db)
        conn.close()
        self.assertEqual(schema, CURRENT_SCHEMA_VERSION)
        self.assertEqual(taxonomy["taxonomy_version"], TAXONOMY_VERSION)
        self.assertEqual(len(taxonomy["taxonomy"]), 10)
        self.assertEqual(
            {row["code"] for row in taxonomy["taxonomy"]},
            set(STRATEGY_TYPE_CODES),
        )
        self.assertEqual(
            classify_source_labels("量化股多", "2020200", "量化多头")[
                "strategy_type"
            ],
            "QUANT_LONG",
        )
        self.assertEqual(
            classify_source_labels("主观股多", "股票策略", "主观多头")[
                "strategy_type"
            ],
            "UNKNOWN",
        )
        self.assertEqual(
            classify_source_labels("CTA", "期货及衍生品策略", "量化CTA")[
                "strategy_type"
            ],
            "CTA_MULTI",
        )
        self.assertEqual(
            classify_source_labels("股票对冲", "股票策略", "股票市场中性")[
                "strategy_type"
            ],
            "MARKET_NEUTRAL",
        )
        self.assertEqual(
            classify_source_labels("指数型-股票", "公募基金", "指数型-股票")[
                "strategy_type"
            ],
            "UNKNOWN",
        )

    def test_seed_is_idempotent_and_does_not_change_source_fields(self):
        first = seed_strategy_classifications(
            classification_as_of="2025-01-01",
            db=self.db,
        )
        self.assertEqual(first["created"], 5)
        self.assertEqual(first["by_strategy_type"]["UNKNOWN"], 2)
        second = seed_strategy_classifications(
            classification_as_of="2025-01-01",
            db=self.db,
        )
        self.assertEqual(second["created"], 0)
        self.assertEqual(second["skipped_existing"], 5)
        conn = sqlite3.connect(self.db)
        source_labels = {
            row[0]: (row[1], row[2])
            for row in conn.execute(
                "SELECT global_id,strategy,strategy_l2 FROM instrument_catalog"
            )
        }
        conn.close()
        self.assertEqual(source_labels["PF1"], ("量化股多", "量化多头"))
        self.assertEqual(source_labels["PF2"], ("主观股多", "主观多头"))
        current = get_current_classification(
            "PF1", as_of_date="2025-01-01", db=self.db
        )
        self.assertEqual(current["strategy_type"], "QUANT_LONG")
        self.assertEqual(current["classification_confidence"], "MEDIUM")
        self.assertEqual(current["review_status"], "PENDING_REVIEW")
        self.assertTrue(current["has_record"])

    def test_manual_review_history_and_as_of_visibility(self):
        seed_strategy_classifications(
            classification_as_of="2025-01-01",
            db=self.db,
        )
        with self.assertRaises(ValueError):
            update_strategy_classification(
                "PF2",
                "QUANT_LONG",
                review_note="",
                classification_as_of="2025-02-01",
                db=self.db,
            )
        updated = update_strategy_classification(
            "PF2",
            "QUANT_LONG",
            strategy_subtype="量化选股",
            classification_confidence="HIGH",
            reviewed_by="reviewer-1",
            review_note="管理人资料确认",
            classification_as_of="2025-02-01",
            db=self.db,
        )
        classification = updated["classification"]
        self.assertEqual(classification["version"], 2)
        self.assertEqual(classification["strategy_type"], "QUANT_LONG")
        self.assertEqual(
            classification["classification_source"], "MANUAL"
        )
        self.assertEqual(classification["review_status"], "CONFIRMED")
        self.assertEqual(classification["reviewed_by"], "reviewer-1")
        history = get_classification_history("PF2", db=self.db)
        self.assertEqual(len(history["history"]), 2)
        self.assertEqual(
            [item["version"] for item in history["history"]], [2, 1]
        )
        self.assertEqual(
            get_current_classification(
                "PF2", as_of_date="2025-01-15", db=self.db
            )["strategy_type"],
            "UNKNOWN",
        )
        self.assertEqual(
            get_current_classification(
                "PF2", as_of_date="2025-02-15", db=self.db
            )["strategy_type"],
            "QUANT_LONG",
        )
        self.assertEqual(
            get_current_classification(
                "PF2", as_of_date="2024-12-31", db=self.db
            )["has_record"],
            False,
        )

    def test_classification_list_filters_and_implicit_unknown(self):
        seed_strategy_classifications(
            classification_as_of="2025-01-01",
            db=self.db,
        )
        all_rows = list_strategy_classifications(
            include_unknown=True,
            page=1,
            size=50,
            db=self.db,
        )
        self.assertEqual(all_rows["total"], 5)
        known_rows = list_strategy_classifications(
            include_unknown=False,
            page=1,
            size=50,
            db=self.db,
        )
        self.assertEqual(known_rows["total"], 3)
        public_rows = list_strategy_classifications(
            asset_class="public",
            include_unknown=True,
            page=1,
            size=50,
            db=self.db,
        )
        self.assertEqual(public_rows["total"], 1)
        self.assertEqual(
            public_rows["rows"][0]["classification"]["strategy_type"],
            "UNKNOWN",
        )
        manual_rows = list_strategy_classifications(
            review_status="PENDING_REVIEW",
            include_unknown=True,
            page=1,
            size=50,
            db=self.db,
        )
        self.assertEqual(manual_rows["total"], 5)
        historical = list_strategy_classifications(
            include_unknown=True,
            as_of_date="2024-12-31",
            page=1,
            size=50,
            db=self.db,
        )
        self.assertTrue(
            all(
                row["classification"]["has_record"] is False
                for row in historical["rows"]
            )
        )


class StrategyProfileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "profile.db"
        create_database(self.db)
        conn = sqlite3.connect(self.db)
        insert_instrument(
            conn, "PF1", "private", "量化股多", "2020200", "量化多头",
            "test_private", "PF1",
        )
        conn.execute(
            """
            INSERT INTO instrument_metric_snapshot(
              global_id,asset_class,display_name,strategy,company,manager,
              nav_count,weekly_obs,analysis_obs,start_date,end_date,years,
              annual_return,annual_vol,sharpe,max_drawdown,es95_loss,
              es99_loss,skew,excess_kurtosis,data_quality_grade,
              data_quality_reasons_json,metric_version,computed_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                "PF1", "private", "测试产品 PF1", "量化股多", "测试公司",
                "测试经理", 120, 120, 120, "2024-01-01", "2026-12-11",
                3.0, 0.123456, 0.09, 1.3, -0.08, 0.02, 0.03, 0.4, 2.5,
                "A", "[]", "1.5.0", "2026-12-17T00:00:00+08:00",
            ),
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        self.tmp.cleanup()

    def test_profile_default_uses_frozen_metric_snapshot(self):
        profile = build_strategy_profile("PF1", db=self.db)
        self.assertEqual(profile["profile_mode"], "latest_snapshot")
        self.assertEqual(
            profile["metric_source"], "instrument_metric_snapshot"
        )
        self.assertIsNone(profile["as_of_date"])
        self.assertEqual(profile["data_cutoff"], "2026-12-11")
        self.assertAlmostEqual(
            profile["base_metrics"]["annual_return"], 0.123456
        )
        self.assertEqual(profile["classification"]["strategy_type"], "UNKNOWN")
        self.assertEqual(profile["profile_status"], "WARNING")
        self.assertNotIn("综合评分", [w.get("code") for w in profile["warnings"]])

    def test_profile_insufficient_data_is_explicit(self):
        conn = sqlite3.connect(self.db)
        insert_instrument(
            conn, "PF2", "private", "未知来源", "未分类", "未分类",
            "test_private", "PF2",
        )
        conn.commit()
        conn.close()
        profile = build_strategy_profile("PF2", db=self.db)
        self.assertEqual(profile["profile_status"], "INSUFFICIENT_DATA")
        self.assertEqual(profile["metric_source"], "unavailable")
        self.assertIn(
            "METRIC_DATA_MISSING",
            [w["code"] for w in profile["warnings"]],
        )

    def test_profile_run_persists_and_reads_snapshot(self):
        result = run_strategy_profiles(["PF1"], db=self.db)
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["instrument_count"], 1)
        self.assertGreater(result["run_id"], 0)
        snapshot = get_latest_profile_snapshot("PF1", db=self.db)
        self.assertIsNotNone(snapshot)
        self.assertEqual(snapshot["instrument_id"], "PF1")
        self.assertEqual(
            snapshot["profile"]["metric_source"],
            "instrument_metric_snapshot",
        )
        self.assertEqual(snapshot["profile"]["profile_status"], "WARNING")
        conn = sqlite3.connect(self.db)
        run_count = conn.execute(
            "SELECT COUNT(*) FROM strategy_profile_runs"
        ).fetchone()[0]
        snapshot_count = conn.execute(
            "SELECT COUNT(*) FROM strategy_profile_snapshot"
        ).fetchone()[0]
        conn.close()
        self.assertEqual(run_count, 1)
        self.assertEqual(snapshot_count, 1)

    def test_strategy_tables_survive_extension_preservation(self):
        seed_strategy_classifications(db=self.db)
        run_strategy_profiles(["PF1"], db=self.db)
        target = Path(self.tmp.name) / "preserved.db"
        dst = sqlite3.connect(target)
        try:
            copied = preserve_extension_tables(dst, self.db)
            self.assertIn("strategy_taxonomy", copied)
            self.assertIn("strategy_classification_history", copied)
            self.assertIn("strategy_profile_runs", copied)
            self.assertIn("strategy_profile_snapshot", copied)
            self.assertEqual(
                dst.execute(
                    "SELECT COUNT(*) FROM strategy_taxonomy"
                ).fetchone()[0],
                10,
            )
            self.assertGreaterEqual(
                dst.execute(
                    "SELECT COUNT(*) FROM strategy_classification_history"
                ).fetchone()[0],
                1,
            )
            self.assertEqual(
                dst.execute(
                    "SELECT COUNT(*) FROM strategy_profile_runs"
                ).fetchone()[0],
                1,
            )
            self.assertEqual(
                dst.execute(
                    "SELECT COUNT(*) FROM strategy_profile_snapshot"
                ).fetchone()[0],
                1,
            )
            self.assertIsNotNone(
                dst.execute(
                    """
                    SELECT 1 FROM sqlite_master
                    WHERE type='index'
                      AND name='idx_strategy_profile_snapshot_instrument'
                    """
                ).fetchone()
            )
        finally:
            dst.close()


class StrategyProfileAsOfTests(unittest.TestCase):
    def _write_public_source(self, path: Path, dates, values) -> None:
        conn = sqlite3.connect(path)
        conn.execute(
            """
            CREATE TABLE fund_nav(
              fund_id TEXT,date TEXT,nav REAL,acc_nav REAL,adj_nav REAL,
              information_date TEXT,PRIMARY KEY(fund_id,date)
            )
            """
        )
        conn.executemany(
            "INSERT INTO fund_nav VALUES(?,?,?,?,?,?)",
            [
                (
                    "000001",
                    date.strftime("%Y-%m-%d"),
                    float(value),
                    float(value),
                    float(value),
                    (date + pd.Timedelta(days=1)).strftime("%Y-%m-%d"),
                )
                for date, value in zip(dates, values)
            ],
        )
        conn.commit()
        conn.close()

    def _append_public_source(self, path: Path, dates, values) -> None:
        conn = sqlite3.connect(path)
        conn.executemany(
            "INSERT INTO fund_nav VALUES(?,?,?,?,?,?)",
            [
                (
                    "000001",
                    date.strftime("%Y-%m-%d"),
                    float(value),
                    float(value),
                    float(value),
                    (date + pd.Timedelta(days=1)).strftime("%Y-%m-%d"),
                )
                for date, value in zip(dates, values)
            ],
        )
        conn.commit()
        conn.close()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = self.root / "main.db"
        self.public_db = self.root / "public.db"
        self.cutoff = "2025-03-21"
        self.dates = pd.date_range(
            "2024-01-05", self.cutoff, freq="W-FRI"
        )
        returns = np.tile([0.004, -0.002, 0.001], len(self.dates) // 3 + 1)
        values = 100 * np.cumprod(1 + returns[: len(self.dates)])
        self._write_public_source(self.public_db, self.dates, values)
        create_database(self.db)
        conn = sqlite3.connect(self.db)
        insert_instrument(
            conn, "OF:000001", "public", "指数型-股票", "公募基金",
            "指数型-股票", "public_fund_real", "000001",
        )
        conn.execute(
            """
            INSERT INTO unified_source_registry(
              source_key,asset_class,db_path,access_mode,enabled,
              schema_version,data_cutoff,notes,updated_at
            ) VALUES(?,?,?,?,?,?,?,?,?)
            """,
            (
                "public_fund_real", "public", str(self.public_db),
                "immutable_readonly", 1, 13, self.cutoff, "test",
                "2026-12-17T00:00:00+08:00",
            ),
        )
        conn.commit()
        conn.close()
        update_strategy_classification(
            "OF:000001",
            "QUANT_LONG",
            classification_confidence="HIGH",
            review_status="CONFIRMED",
            reviewed_by="reviewer-1",
            review_note="测试用历史分类",
            classification_as_of="2024-12-01",
            db=self.db,
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_profile_as_of_ignores_future_data_and_classification(self):
        before = build_strategy_profile(
            "OF:000001",
            as_of_date=self.cutoff,
            db=self.db,
        )
        self.assertEqual(before["profile_mode"], "as_of")
        self.assertEqual(before["metric_source"], "as_of_series_recomputed")
        self.assertEqual(
            before["classification"]["strategy_type"], "QUANT_LONG"
        )
        self.assertEqual(before["classification"]["version"], 1)
        self.assertLessEqual(
            before["data_cutoff"], self.cutoff
        )

        future_dates = pd.date_range(
            "2025-03-28", periods=4, freq="W-FRI"
        )
        future_values = float(self._last_value()) * np.cumprod(
            np.repeat(1.01, len(future_dates))
        )
        self._append_public_source(
            self.public_db, future_dates, future_values
        )
        update_strategy_classification(
            "OF:000001",
            "MARKET_NEUTRAL",
            classification_confidence="HIGH",
            review_status="CONFIRMED",
            reviewed_by="reviewer-2",
            review_note="未来分类变更",
            classification_as_of="2025-04-01",
            db=self.db,
        )
        conn = sqlite3.connect(self.db)
        conn.execute(
            """
            UPDATE instrument_catalog
            SET strategy='已变更的未来分类', nav_count=999,
                last_date='2030-01-01'
            WHERE global_id=?
            """,
            ("OF:000001",),
        )
        conn.commit()
        conn.close()

        after = build_strategy_profile(
            "OF:000001",
            as_of_date=self.cutoff,
            db=self.db,
        )
        self.assertEqual(before, after)
        self.assertEqual(
            get_current_classification(
                "OF:000001", as_of_date=self.cutoff, db=self.db
            )["strategy_type"],
            "QUANT_LONG",
        )

    def _last_value(self) -> float:
        conn = sqlite3.connect(self.public_db)
        value = conn.execute(
            "SELECT adj_nav FROM fund_nav ORDER BY date DESC LIMIT 1"
        ).fetchone()[0]
        conn.close()
        return float(value)

    def test_market_index_and_state_future_perturbation(self):
        series_id = "TEST::PROFILE"
        conn = sqlite3.connect(self.db)
        conn.execute(
            """
            INSERT INTO market_series_catalog(
              series_id,source,code,name,asset_class,market_role,return_type,
              currency,publish_date,base_date,first_available_date,
              eligible_for_optimizer,comparable_to_standard_tr,quality_flag,
              notes,imported_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                series_id, "TEST", "TEST", "测试市场指数", "股票",
                "all_share", "TR", "CNY", "2020-01-01", "2019-12-31",
                "2020-01-01", 1, 1, None, "test", "2026-12-17T00:00:00+08:00",
            ),
        )
        market_dates = pd.bdate_range("2024-01-02", self.cutoff)
        market_values = 1000 * np.cumprod(
            np.repeat(1.0003, len(market_dates))
        )
        conn.executemany(
            """
            INSERT INTO market_series(
              series_id,trade_date,return_value,close_value,source,
              frequency,metadata_json
            ) VALUES(?,?,?,?,?,?,?)
            """,
            [
                (
                    series_id, date.strftime("%Y-%m-%d"), None,
                    float(value), "TEST", "daily", "{}",
                )
                for date, value in zip(market_dates, market_values)
            ],
        )
        conn.commit()
        before_weekly = market_weekly_frame(
            self.db, [series_id], as_of_date=self.cutoff
        )
        before_regime = refresh_independent_market_regimes(
            conn,
            series_id=series_id,
            method="test_profile_method",
            as_of_date=self.cutoff,
        )
        conn.close()
        self.assertFalse(before_weekly.empty)
        self.assertGreater(before_regime["rows"], 0)

        future = pd.bdate_range("2025-03-24", "2025-04-30")
        conn = sqlite3.connect(self.db)
        conn.executemany(
            """
            INSERT INTO market_series(
              series_id,trade_date,return_value,close_value,source,
              frequency,metadata_json
            ) VALUES(?,?,?,?,?,?,?)
            """,
            [
                (
                    series_id, date.strftime("%Y-%m-%d"), None,
                    float(market_values[-1] * (1.001 ** index)),
                    "TEST", "daily", "{}",
                )
                for index, date in enumerate(future, 1)
            ],
        )
        conn.commit()
        after_weekly = market_weekly_frame(
            self.db, [series_id], as_of_date=self.cutoff
        )
        after_regime = refresh_independent_market_regimes(
            conn,
            series_id=series_id,
            method="test_profile_method",
            as_of_date=self.cutoff,
        )
        conn.close()
        pd.testing.assert_frame_equal(before_weekly, after_weekly)
        self.assertEqual(
            before_regime["rows"], after_regime["rows"]
        )
        self.assertEqual(
            before_regime["first_date"], after_regime["first_date"]
        )
        self.assertEqual(
            before_regime["last_date"], after_regime["last_date"]
        )
        self.assertEqual(
            before_regime["availability"], after_regime["availability"]
        )


class StrategyApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "api.db"
        create_database(self.db)
        conn = sqlite3.connect(self.db)
        insert_instrument(
            conn, "PF1", "private", "量化股多", "2020200", "量化多头",
            "test_private", "PF1",
        )
        conn.execute(
            """
            INSERT INTO instrument_metric_snapshot(
              global_id,asset_class,annual_return,annual_vol,sharpe,
              max_drawdown,es95_loss,es99_loss,data_quality_grade,
              metric_version,computed_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                "PF1", "private", 0.09, 0.10, 0.9, -0.12, 0.03, 0.05,
                "A", "1.5.0", "2026-12-17T00:00:00+08:00",
            ),
        )
        conn.commit()
        conn.close()
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(
            patch.object(
                server,
                "list_taxonomy",
                lambda: list_taxonomy(db=self.db),
            )
        )
        self.stack.enter_context(
            patch.object(
                server,
                "list_strategy_classifications",
                lambda **kwargs: list_strategy_classifications(
                    db=self.db, **kwargs
                ),
            )
        )
        self.stack.enter_context(
            patch.object(
                server,
                "get_classification_history",
                lambda instrument_id: get_classification_history(
                    instrument_id, db=self.db
                ),
            )
        )
        self.stack.enter_context(
            patch.object(
                server,
                "update_strategy_classification",
                lambda instrument_id, strategy_type, **kwargs: (
                    update_strategy_classification(
                        instrument_id,
                        strategy_type,
                        db=self.db,
                        **kwargs,
                    )
                ),
            )
        )
        self.stack.enter_context(
            patch.object(
                server,
                "seed_strategy_classifications",
                lambda instrument_ids=None: seed_strategy_classifications(
                    instrument_ids=instrument_ids,
                    db=self.db,
                ),
            )
        )
        self.stack.enter_context(
            patch.object(
                server,
                "build_strategy_profile",
                lambda instrument_id, as_of_date=None: build_strategy_profile(
                    instrument_id, as_of_date=as_of_date, db=self.db
                ),
            )
        )
        self.stack.enter_context(
            patch.object(
                server,
                "get_latest_profile_snapshot",
                lambda instrument_id, as_of_date=None: (
                    get_latest_profile_snapshot(
                        instrument_id, as_of_date=as_of_date, db=self.db
                    )
                ),
            )
        )
        self.stack.enter_context(
            patch.object(
                server,
                "run_strategy_profiles",
                lambda instrument_ids, as_of_date=None: (
                    run_strategy_profiles(
                        instrument_ids, as_of_date=as_of_date, db=self.db
                    )
                ),
            )
        )
        self.stack.enter_context(
            patch.object(
                server,
                "list_factor_catalog",
                lambda factor_type=None, definition_status=None, series_status=None, quality_status=None, factor_group=None: list_factor_catalog(
                    factor_type=factor_type,
                    definition_status=definition_status,
                    series_status=series_status,
                    quality_status=quality_status,
                    factor_group=factor_group,
                    db=self.db,
                ),
            )
        )
        self.stack.enter_context(
            patch.object(
                server,
                "list_factor_sources",
                lambda status=None, source_kind=None: list_factor_sources(
                    status=status,
                    source_kind=source_kind,
                    db=self.db,
                ),
            )
        )

        class QuietHandler(server.Handler):
            def log_message(self, fmt, *args):
                return

        self.httpd = server.ThreadingHTTPServer(
            ("127.0.0.1", 0), QuietHandler
        )
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, daemon=True
        )
        self.thread.start()
        self.base_url = (
            f"http://127.0.0.1:{self.httpd.server_address[1]}"
        )

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        self.tmp.cleanup()

    def _request(self, method: str, path: str, body=None):
        payload = (
            json.dumps(body).encode("utf-8")
            if body is not None
            else None
        )
        request = urllib.request.Request(
            self.base_url + path,
            data=payload,
            method=method,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read().decode("utf-8"))

    def test_v5_strategy_routes(self):
        status, taxonomy = self._request(
            "GET", "/api/v5/strategies/taxonomy"
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(taxonomy["taxonomy"]), 10)

        status, listing = self._request(
            "GET",
            "/api/v5/strategies/classifications?include_unknown=1",
        )
        self.assertEqual(status, 200)
        self.assertEqual(listing["total"], 1)
        self.assertFalse(
            listing["rows"][0]["classification"]["has_record"]
        )

        status, seeded = self._request(
            "POST", "/api/v5/strategies/classifications/run", {}
        )
        self.assertEqual(status, 200)
        self.assertEqual(seeded["created"], 1)

        status, updated = self._request(
            "PUT",
            "/api/v5/strategies/PF1/classification",
            {
                "strategy_type": "QUANT_LONG",
                "strategy_subtype": "量化选股",
                "classification_confidence": "HIGH",
                "reviewed_by": "api-test",
                "review_note": "接口测试确认",
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(updated["classification"]["version"], 2)
        self.assertEqual(
            updated["classification"]["review_status"], "CONFIRMED"
        )

        status, history = self._request(
            "GET",
            "/api/v5/strategies/PF1/classification/history",
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(history["history"]), 2)

        status, profile = self._request(
            "GET", "/api/v5/strategies/PF1/profile"
        )
        self.assertEqual(status, 200)
        self.assertEqual(
            profile["profile"]["metric_source"],
            "instrument_metric_snapshot",
        )

        status, run = self._request(
            "POST",
            "/api/v5/strategies/profiles/run",
            {"instrument_id": "PF1"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(run["status"], "success")
        status, snapshot = self._request(
            "GET",
            "/api/v5/strategies/PF1/profile?source=snapshot",
        )
        self.assertEqual(status, 200)
        self.assertEqual(
            snapshot["snapshot"]["instrument_id"], "PF1"
        )

    def test_v5_factor_catalog_route(self):
        status, catalog = self._request(
            "GET",
            "/api/v5/factors/catalog?definition_status=CONFIRMED",
        )
        self.assertEqual(status, 200)
        self.assertEqual(catalog["total"], 5)
        self.assertEqual(
            {row["factor_code"] for row in catalog["rows"]},
            {"MARKET", "BOND", "SIZE", "MICROCAP", "LOW_VOL"},
        )
        self.assertEqual(catalog["api_version"], "v5")
        self.assertTrue(catalog["data_requirements"])
        self.assertIn("series_status", catalog["status_semantics"])

        try:
            self._request(
                "GET", "/api/v5/factors/catalog?factor_type=BOGUS"
            )
        except urllib.error.HTTPError as exc:
            self.assertEqual(exc.code, 400)
            exc.close()
        else:
            self.fail("无效因子状态应返回 HTTP 400")

        status, sources = self._request(
            "GET", "/api/v5/factors/sources?status=GOVERNED"
        )
        self.assertEqual(status, 200)
        self.assertEqual(sources["total"], 1)
        self.assertEqual(
            sources["rows"][0]["source_id"],
            "portfolio_system.market_series",
        )


if __name__ == "__main__":
    unittest.main()
