import sqlite3
import tempfile
import unittest
from pathlib import Path

from portfolio_system import analytics
from portfolio_system.migrations import ensure_schema
from portfolio_system.v2_domain import (
    get_v2_instrument,
    list_v2_instruments,
    v2_universe_summary,
    volatility_tier,
)


class V2DomainTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "v2.db"
        conn = sqlite3.connect(self.db)
        conn.executescript(analytics.METRICS_SCHEMA)
        ensure_schema(conn)
        now = "2026-12-16T08:00:00+08:00"
        instrument_rows = [
            (
                "PF000001", "private", "private_fund_analysis", "PF000001",
                "量化稳健一号", "量化股多", "股票策略", "量化多头",
                "测试私募", "张经理", "运行中", "测试家族", now,
            ),
            (
                "OF000002", "public", "public_fund_real", "000002",
                "测试债券A", "债券型-长债", "公募基金", "债券型-长债",
                "测试公募", "李经理", "active", "测试债券", now,
            ),
            (
                "OF:510300", "public", "public_fund_real", "510300",
                "沪深300ETF", "指数型-股票", "公募基金", "指数型-股票",
                "测试公募", None, "active", "沪深300ETF", now,
            ),
        ]
        conn.executemany(
            """
            INSERT INTO instrument_catalog(
              global_id,asset_class,source_key,source_id,display_name,
              strategy,strategy_l1,strategy_l2,company,manager,status,
              fund_family,updated_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            instrument_rows,
        )
        metric_rows = [
            ("PF000001", "private", "量化稳健一号", 0.09, 0.07, 1.1,
             -0.05, 0.02, 0.03, "A", 208),
            ("OF000002", "public", "测试债券A", 0.05, 0.03, 1.2,
             -0.02, 0.01, 0.015, "A", 156),
            ("OF:510300", "public", "沪深300ETF", 0.10, 0.20, 0.5,
             -0.30, 0.06, 0.10, "B", 1000),
        ]
        conn.executemany(
            """
            INSERT INTO instrument_metric_snapshot(
              global_id,asset_class,display_name,annual_return,annual_vol,
              sharpe,max_drawdown,es95_loss,es99_loss,data_quality_grade,
              analysis_obs,start_date,end_date,metric_version,computed_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            [
                (*row[:11], "2022-01-07", "2026-12-11", "v2-test", now)
                for row in metric_rows
            ],
        )
        conn.execute(
            """
            INSERT INTO etf_catalog(
              global_id,fund_code,exchange_code,exchange,display_name,
              full_name,company,fund_family,setup_date,list_date,fund_status,
              is_etf,is_etf_connect,is_lof,underlying_asset,strategy_l1,
              strategy_l2,tracking_index_name,tracking_index_id,
              eligible_for_etf_portfolio,source_key,quality_reasons_json,
              updated_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                "OF:510300", "510300", "510300", "SH", "沪深300ETF",
                "沪深300交易型开放式指数基金", "测试公募", "沪深300ETF",
                "2012-05-01", "2012-05-28", "active", 1, 0, 0,
                "股票", "股票型", "指数型-股票", "沪深300指数", "IDX000300",
                1, "fund_real_etf", "[]", now,
            ),
        )
        conn.execute(
            """
            INSERT INTO etf_metric_snapshot(
              global_id,metric_version,start_date,end_date,observations,
              annual_return,annual_vol,sharpe,max_drawdown,es95_loss,
              es99_loss,data_quality_grade,metrics_json,computed_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                "OF:510300", "etf-test", "2022-01-01", "2026-12-11", 1200,
                0.08, 0.20, 0.4, -0.35, 0.07, 0.12, "B", "{}", now,
            ),
        )
        conn.execute(
            """
            INSERT INTO etf_price_daily(
              global_id,trade_date,nav,acc_nav,adj_nav,return_value,
              price_basis,quality,source,observed_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?)
            """,
            (
                "OF:510300", "2026-12-11", 4.2, 4.2, 4.2, 0.001,
                "adjusted_nav_proxy", "source", "test", now,
            ),
        )
        conn.execute(
            """
            INSERT INTO etf_liquidity_snapshot(
              global_id,as_of_date,aum_yi,shares_yi,latest_amount_wan,
              lookahead_safe,source,fetched_at
            ) VALUES(?,?,?,?,?,?,?,?)
            """,
            ("OF:510300", "2026-12-11", 100.0, 10.0, 5000.0, 0, "test", now),
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        self.tmp.cleanup()

    def test_unified_contract_keeps_dimensions_independent(self):
        payload = list_v2_instruments(db=self.db, size=10)
        self.assertEqual(payload["total"], 3)
        rows = {row["instrument_id"]: row for row in payload["rows"]}
        private = rows["PF000001"]
        self.assertEqual(private["source_domain"], "private_fund")
        self.assertEqual(private["instrument_type"], "private_fund")
        self.assertEqual(private["asset_class"], "股票")
        self.assertEqual(private["volatility_tier"], "low")
        self.assertEqual(private["research_permission"], "NAV_RESEARCH")
        self.assertFalse(private["lookahead_safe"])
        self.assertEqual(
            private["lookahead_safe_fields"],
            ["availability_policy:observation_date"],
        )

        bond = rows["OF000002"]
        self.assertEqual(bond["source_domain"], "public_fund")
        self.assertEqual(bond["instrument_type"], "off_exchange_fund")
        self.assertEqual(bond["asset_class"], "债券")

        etf = rows["OF:510300"]
        self.assertEqual(etf["source_domain"], "public_fund")
        self.assertEqual(etf["instrument_type"], "exchange_etf")
        self.assertEqual(etf["asset_class"], "股票")
        self.assertEqual(etf["price_basis"], "adjusted_nav_proxy")
        self.assertEqual(
            etf["research_permission"],
            "RESEARCH_ONLY_NAV_PROXY",
        )
        self.assertFalse(etf["lookahead_safe"])
        self.assertEqual(
            etf["lookahead_safe_fields"],
            ["liquidity_snapshot"],
        )
        self.assertEqual(etf["portfolio_role_tags"], [])
        self.assertEqual(payload["counts"]["instrument_type"]["exchange_etf"], 1)

    def test_filters_detail_and_summary(self):
        etf_only = list_v2_instruments(
            db=self.db,
            instrument_type="exchange_etf",
        )
        self.assertEqual(etf_only["total"], 1)
        self.assertEqual(etf_only["rows"][0]["instrument_id"], "OF:510300")
        detail = get_v2_instrument("OF:510300", self.db)["instrument"]
        self.assertEqual(detail["tracking_index_id"], "IDX000300")
        summary = v2_universe_summary(self.db)
        self.assertEqual(summary["total"], 3)
        self.assertEqual(volatility_tier(0.08), "low")
        self.assertEqual(volatility_tier(0.150001), "high")
        self.assertEqual(volatility_tier(None), "pending")
        with self.assertRaises(KeyError):
            get_v2_instrument("missing", self.db)


if __name__ == "__main__":
    unittest.main()
