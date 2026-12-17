import sqlite3
import tempfile
import unittest
from pathlib import Path

import pandas as pd

from portfolio_system import analytics
from portfolio_system.factor_series import (
    build_core_factor_series,
    load_factor_returns,
)
from portfolio_system.migrations import ensure_schema


SERIES_SPECS = {
    "WIND::H00985.CSI": {
        "code": "H00985.CSI",
        "name": "中证全指全收益",
        "publish_date": "2011-08-02",
        "first_available_date": "2004-12-31",
        "weekly_growth": 0.005,
        "return_type": "TR",
    },
    "NEODATA::CBA00201.CS": {
        "code": "CBA00201.CS",
        "name": "中债-综合指数",
        "publish_date": "2007-11-26",
        "first_available_date": "2001-12-31",
        "weekly_growth": 0.001,
        "return_type": "TR",
    },
    "WIND::H00852.SH": {
        "code": "H00852.SH",
        "name": "中证1000全收益",
        "publish_date": "2014-10-17",
        "first_available_date": "2005-01-04",
        "weekly_growth": 0.010,
        "return_type": "TR",
    },
    "WIND::8841431.WI": {
        "code": "8841431.WI",
        "name": "万得微盘股日频等权指数",
        "publish_date": "2021-03-08",
        "first_available_date": "2010-01-04",
        "weekly_growth": 0.015,
        "return_type": "TR_WIND_EQUAL",
    },
    "WIND::H20955.CSI": {
        "code": "H20955.CSI",
        "name": "中证红利低波动100全收益",
        "publish_date": "2017-05-26",
        "first_available_date": "2005-12-30",
        "weekly_growth": 0.003,
        "return_type": "TR",
    },
}


def create_database(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(analytics.METRICS_SCHEMA)
    ensure_schema(conn)
    conn.commit()
    conn.close()


def insert_market_data(
    conn: sqlite3.Connection,
    dates: list[pd.Timestamp],
    full_dates: list[pd.Timestamp],
) -> None:
    date_position = {date.normalize(): index for index, date in enumerate(full_dates)}
    for series_id, spec in SERIES_SPECS.items():
        conn.execute(
            """
            INSERT OR IGNORE INTO market_series_catalog(
              series_id,source,code,name,asset_class,market_role,return_type,
              currency,publish_date,first_available_date,eligible_for_optimizer,
              comparable_to_standard_tr,quality_flag,notes,imported_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                series_id,
                "TEST",
                spec["code"],
                spec["name"],
                "A股",
                "test",
                spec["return_type"],
                "CNY",
                spec["publish_date"],
                spec["first_available_date"],
                0,
                1,
                "ok",
                "test series",
                "2026-12-17T00:00:00+08:00",
            ),
        )
        for date in dates:
            position = date_position[date.normalize()]
            close = 100.0 * (1.0 + spec["weekly_growth"]) ** position
            conn.execute(
                """
                INSERT OR REPLACE INTO market_series(
                  series_id,trade_date,return_value,close_value,source,
                  frequency,metadata_json
                ) VALUES(?,?,?,?,?,?,?)
                """,
                (
                    series_id,
                    date.date().isoformat(),
                    None,
                    close,
                    "TEST",
                    "weekly",
                    "{}",
                ),
            )
    conn.commit()


class FactorSeriesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "factor_series.db"
        create_database(self.db)
        self.dates = list(pd.date_range("2021-06-04", periods=52, freq="W-FRI"))
        conn = sqlite3.connect(self.db)
        insert_market_data(conn, self.dates, self.dates)
        conn.close()

    def tearDown(self):
        self.tmp.cleanup()

    def test_build_core_factor_series_and_expected_returns(self):
        result = build_core_factor_series(db=self.db)
        self.assertEqual(result["series_count"], 5)
        self.assertEqual(result["rows_written"], 5 * (len(self.dates) - 1))
        self.assertIsNotNone(result["run_id"])
        self.assertEqual(result["source_id"], "portfolio_system.market_series")

        frame = load_factor_returns(db=self.db)
        self.assertEqual(len(frame), 5 * (len(self.dates) - 1))
        self.assertEqual(
            set(frame["factor_code"]),
            {"MARKET", "BOND", "SIZE", "MICROCAP", "LOW_VOL"},
        )
        expected = {
            "MARKET": 0.005,
            "BOND": 0.001,
            "SIZE": 0.010 - 0.005,
            "MICROCAP": 0.015 - 0.005,
            "LOW_VOL": 0.003 - 0.005,
        }
        for factor_code, value in expected.items():
            rows = frame.loc[frame["factor_code"] == factor_code]
            self.assertTrue(
                all(
                    abs(actual - value) < 1e-10
                    for actual in rows["return_value"]
                )
            )
            self.assertTrue(
                (rows["available_at"] == rows["period_end"]).all()
            )

        conn = sqlite3.connect(self.db)
        statuses = {
            row[0]: (row[1], row[2])
            for row in conn.execute(
                """
                SELECT factor_code,series_status,quality_status
                FROM factor_catalog
                WHERE series_status='GENERATED'
                """
            )
        }
        run = conn.execute(
            "SELECT source_id,series_count,rows_written,status "
            "FROM factor_data_runs"
        ).fetchone()
        conn.close()
        self.assertEqual(
            set(statuses),
            {"MARKET", "BOND", "SIZE", "MICROCAP", "LOW_VOL"},
        )
        self.assertTrue(
            all(quality == "UNASSESSED" for _series, quality in statuses.values())
        )
        self.assertEqual(
            tuple(run),
            (
                "portfolio_system.market_series",
                5,
                5 * (len(self.dates) - 1),
                "success",
            ),
        )

    def test_as_of_and_future_data_perturbation(self):
        cutoff = self.dates[39]
        initial_dates = self.dates[:40]
        conn = sqlite3.connect(self.db)
        conn.execute("DELETE FROM market_series")
        insert_market_data(conn, initial_dates, self.dates)
        conn.commit()
        conn.close()
        first_result = build_core_factor_series(db=self.db)
        self.assertEqual(first_result["series_count"], 5)
        before = load_factor_returns(db=self.db, as_of_date=cutoff)

        conn = sqlite3.connect(self.db)
        insert_market_data(conn, self.dates, self.dates)
        conn.close()
        second_result = build_core_factor_series(db=self.db)
        self.assertEqual(second_result["series_count"], 5)
        after = load_factor_returns(db=self.db, as_of_date=cutoff)

        comparison_columns = [
            "factor_code",
            "observation_date",
            "period_start",
            "period_end",
            "available_at",
            "return_value",
            "return_type",
            "source_series_id",
            "construction_version",
        ]
        pd.testing.assert_frame_equal(
            before[comparison_columns].reset_index(drop=True),
            after[comparison_columns].reset_index(drop=True),
            check_dtype=False,
        )
        self.assertTrue(
            (before["observation_date"] <= pd.Timestamp(cutoff)).all()
        )
        self.assertTrue(
            (before["available_at"] <= pd.Timestamp(cutoff)).all()
        )


if __name__ == "__main__":
    unittest.main()
