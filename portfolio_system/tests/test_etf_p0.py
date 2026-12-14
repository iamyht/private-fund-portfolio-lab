import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from portfolio_system.etf_data import import_etf_data


class ETFDataFoundationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.source = root / "source.db"
        self.target = root / "target.db"
        source = sqlite3.connect(self.source)
        source.executescript(
            """
            CREATE TABLE fd_etf(
              fund_code TEXT PRIMARY KEY,name TEXT,fullname TEXT,track_index TEXT,
              company TEXT,setup_date TEXT,link_code TEXT,scale REAL,shares REAL,
              scale_7 REAL,scale_30 REAL,nav_date TEXT,nav REAL,price REAL,
              chg_pct REAL,amount REAL,premium REAL,sg_status TEXT,sh_status TEXT,
              updated_at TEXT
            );
            CREATE TABLE fund(
              fund_id TEXT,fund_code TEXT,fund_name TEXT,manager TEXT,
              fund_company TEXT,inception_date TEXT,fund_type TEXT,
              strategy_type TEXT,benchmark TEXT,currency TEXT,status TEXT,
              end_date TEXT,management_fee REAL,custody_fee REAL,sales_fee REAL,
              aum_billion REAL
            );
            CREATE TABLE fd_fund_extra(
              fund_code TEXT,name_fd TEXT,latest_aum REAL,merged_aum REAL,
              risk_level TEXT,index_type TEXT,trade_limit TEXT,mgr_name TEXT,
              mgr_level TEXT,updated_at TEXT
            );
            CREATE TABLE fund_nav(
              fund_id TEXT,date TEXT,nav REAL,acc_nav REAL,adj_nav REAL,
              daily_return REAL,information_date TEXT,source TEXT
            );
            """
        )
        source.execute(
            "INSERT INTO fd_etf VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "510300", "沪深300ETF", "华泰柏瑞沪深300交易型开放式指数证券投资基金",
                "沪深300", "华泰柏瑞基金", "2012-05-04", "110020", 900.0, 200.0,
                890.0, 880.0, "2026-10-20", 3.95, 3.952, -0.4, 12000.0,
                0.02, "开放申购", "开放赎回", "2026-10-21 10:00:00",
            ),
        )
        source.execute(
            "INSERT INTO fd_etf VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "110020", "沪深300ETF联接A", "华泰柏瑞沪深300ETF联接基金",
                None, "华泰柏瑞基金", "2012-05-04", None, 20.0, 10.0,
                20.0, 20.0, "2026-10-20", 1.5, 0.0, 0.0, 0.0,
                None, "开放申购", "开放赎回", "2026-10-21 10:00:00",
            ),
        )
        source.executemany(
            "INSERT INTO fund VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    "510300", "510300", "沪深300ETF", "张三", "华泰柏瑞基金",
                    "2012-05-04", "指数型-股票", "股票", "沪深300指数", "CNY",
                    "active", None, 0.005, 0.001, 0.0, 900.0,
                ),
                (
                    "110020", "110020", "沪深300ETF联接A", "张三", "华泰柏瑞基金",
                    "2012-05-04", "指数型-股票", "股票", "沪深300指数", "CNY",
                    "active", None, 0.005, 0.001, 0.0, 20.0,
                ),
            ],
        )
        source.executemany(
            "INSERT INTO fd_fund_extra VALUES(?,?,?,?,?,?,?,?,?,?)",
            [
                ("510300", "沪深300ETF", 900, 900, "R3", "股票", None, "张三", 3, "2026-10-21"),
                ("110020", "沪深300ETF联接A", 20, 20, "R3", "股票", None, "张三", 3, "2026-10-21"),
            ],
        )
        nav_rows = []
        for index in range(60):
            value = 1 + index / 1000
            nav_rows.append((
                "510300", f"2026-01-{index + 1:02d}" if index < 31 else f"2026-02-{index - 30:02d}",
                value, value, value, 0.001 if index else None, "2026-03-01", "test",
            ))
        source.executemany("INSERT INTO fund_nav VALUES(?,?,?,?,?,?,?,?)", nav_rows)
        source.commit()
        source.close()

        target = sqlite3.connect(self.target)
        target.execute("CREATE TABLE product_metrics(canonical_id TEXT PRIMARY KEY)")
        target.commit()
        target.close()

    def tearDown(self):
        self.tmp.cleanup()

    def test_import_separates_etf_and_connect_fund(self):
        result = import_etf_data(self.source, self.target)
        self.assertEqual(result["catalog_rows"], 2)
        self.assertEqual(result["etf_rows"], 1)
        conn = sqlite3.connect(self.target)
        rows = conn.execute(
            """
            SELECT fund_code,is_etf,is_etf_connect,underlying_asset,
                   tracking_index_id,eligible_for_etf_portfolio
            FROM etf_catalog ORDER BY fund_code
            """
        ).fetchall()
        price_rows = conn.execute(
            "SELECT COUNT(*) FROM etf_price_daily"
        ).fetchone()[0]
        conn.close()
        connect = next(row for row in rows if row[0] == "110020")
        etf = next(row for row in rows if row[0] == "510300")
        self.assertEqual(connect[1:3], (0, 1))
        self.assertEqual(etf[1:3], (1, 0))
        self.assertEqual(etf[3], "equity")
        self.assertTrue(etf[4].startswith("TRK:"))
        self.assertEqual(etf[5], 1)
        self.assertEqual(price_rows, 60)

    def test_import_is_idempotent(self):
        import_etf_data(self.source, self.target)
        import_etf_data(self.source, self.target)
        conn = sqlite3.connect(self.target)
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM etf_catalog").fetchone()[0],
            2,
        )
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM etf_price_daily").fetchone()[0],
            60,
        )
        conn.close()


if __name__ == "__main__":
    unittest.main()
