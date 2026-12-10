"""Versioned, additive database migrations for the V1.1 upgrade."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone


CURRENT_SCHEMA_VERSION = 6


EXTRA_PRODUCT_METRIC_COLUMNS = {
    "annual_arithmetic_return": "REAL",
    "sharpe_cagr_legacy": "REAL",
    "var95_loss": "REAL",
    "var99_loss": "REAL",
    "es95_loss": "REAL",
    "es99_loss": "REAL",
    "tail_count95": "INTEGER",
    "tail_count99": "INTEGER",
    "quantile_method": "TEXT",
    "frequency_days": "REAL",
    "frequency_class": "TEXT",
    "annualization_factor": "REAL",
    "mdd_recovery_date": "TEXT",
    "mdd_duration_weeks": "REAL",
    "mdd_recovery_weeks": "REAL",
    "is_unrecovered": "INTEGER",
    "worst_4w": "REAL",
    "worst_12w": "REAL",
    "worst_26w": "REAL",
    "analysis_obs": "INTEGER",
    "best_1w_share": "REAL",
    "best_4w_share": "REAL",
    "best_8w_share": "REAL",
    "cagr_ex_best_1": "REAL",
    "cagr_ex_best_4": "REAL",
    "cagr_ex_best_8": "REAL",
    "concentration_flag": "INTEGER",
    "max_gap_days": "REAL",
    "gap_p95_days": "REAL",
    "long_gap_rate": "REAL",
    "data_quality_grade": "TEXT",
    "data_quality_reasons_json": "TEXT",
    "volatility_autocorr": "REAL",
    "volatility_regime_ratio": "REAL",
    "rolling_vol_13w": "REAL",
    "rolling_vol_52w": "REAL",
    "rolling_sharpe_26w": "REAL",
    "rolling_sharpe_52w": "REAL",
    "cagr_12w": "REAL",
    "cagr_26w": "REAL",
    "cagr_52w": "REAL",
    "cagr_156w": "REAL",
    "metric_version": "TEXT",
    "sample_policy": "TEXT",
    "warnings_json": "TEXT",
}


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}


def ensure_schema(conn: sqlite3.Connection) -> int:
    """Apply additive V1.1 schema changes and record each version."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_version(
          version INTEGER PRIMARY KEY,
          applied_at TEXT NOT NULL,
          description TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS migration_log(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          version INTEGER NOT NULL,
          status TEXT NOT NULL,
          details TEXT,
          logged_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "INSERT OR IGNORE INTO schema_version VALUES(1,?,?)",
        (_now(), "V1.0 baseline schema"),
    )

    existing = _columns(conn, "product_metrics")
    for column, sql_type in EXTRA_PRODUCT_METRIC_COLUMNS.items():
        if column not in existing:
            conn.execute(
                f'ALTER TABLE product_metrics ADD COLUMN "{column}" {sql_type}'
            )

    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS metric_runs(
          run_id INTEGER PRIMARY KEY AUTOINCREMENT,
          metric_version TEXT NOT NULL,
          config_json TEXT NOT NULL,
          status TEXT NOT NULL,
          data_snapshot_id TEXT,
          started_at TEXT NOT NULL,
          finished_at TEXT,
          products INTEGER,
          observations INTEGER,
          message TEXT
        );

        CREATE TABLE IF NOT EXISTS data_quality_events(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          canonical_id TEXT,
          source TEXT,
          source_id TEXT,
          event_date TEXT,
          event_type TEXT NOT NULL,
          severity TEXT NOT NULL,
          details_json TEXT,
          metric_run_id INTEGER,
          created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS market_series(
          series_id TEXT NOT NULL,
          trade_date TEXT NOT NULL,
          return_value REAL,
          close_value REAL,
          source TEXT NOT NULL,
          frequency TEXT,
          metadata_json TEXT,
          PRIMARY KEY(series_id, trade_date)
        );

        CREATE TABLE IF NOT EXISTS market_series_catalog(
          series_id TEXT PRIMARY KEY,
          source TEXT NOT NULL,
          code TEXT NOT NULL,
          name TEXT NOT NULL,
          asset_class TEXT,
          market_role TEXT,
          return_type TEXT,
          currency TEXT,
          publish_date TEXT,
          base_date TEXT,
          first_available_date TEXT,
          eligible_for_optimizer INTEGER,
          comparable_to_standard_tr INTEGER,
          quality_flag TEXT,
          notes TEXT,
          imported_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS market_import_runs(
          run_id INTEGER PRIMARY KEY AUTOINCREMENT,
          source_db TEXT NOT NULL,
          series_id TEXT,
          status TEXT NOT NULL,
          row_count INTEGER,
          first_date TEXT,
          last_date TEXT,
          message TEXT,
          imported_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS screening_presets(
          preset_id TEXT PRIMARY KEY,
          name TEXT NOT NULL,
          group_type TEXT NOT NULL,
          is_system INTEGER NOT NULL,
          enabled INTEGER NOT NULL,
          parameter_version TEXT NOT NULL,
          parameters_json TEXT NOT NULL,
          created_at TEXT NOT NULL,
          updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS screening_runs(
          run_id TEXT PRIMARY KEY,
          preset_id TEXT NOT NULL,
          preset_name TEXT NOT NULL,
          group_type TEXT NOT NULL,
          parameters_json TEXT NOT NULL,
          parameter_hash TEXT NOT NULL,
          metric_version TEXT NOT NULL,
          schema_version INTEGER NOT NULL,
          data_cutoff TEXT,
          data_fingerprint TEXT NOT NULL,
          sample_start TEXT,
          sample_end TEXT,
          product_count INTEGER NOT NULL,
          passed_count INTEGER NOT NULL,
          rejected_count INTEGER NOT NULL,
          pending_count INTEGER NOT NULL,
          summary_json TEXT NOT NULL,
          created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS screening_results(
          run_id TEXT NOT NULL,
          canonical_id TEXT NOT NULL,
          group_type TEXT NOT NULL,
          status TEXT NOT NULL,
          rank INTEGER,
          metrics_json TEXT NOT NULL,
          checks_json TEXT NOT NULL,
          failure_reasons_json TEXT NOT NULL,
          created_at TEXT NOT NULL,
          PRIMARY KEY(run_id, canonical_id)
        );

        CREATE TABLE IF NOT EXISTS screening_groups(
          run_id TEXT NOT NULL,
          canonical_id TEXT NOT NULL,
          assigned_group TEXT NOT NULL,
          status TEXT NOT NULL,
          primary_reason TEXT,
          metrics_json TEXT NOT NULL,
          PRIMARY KEY(run_id, canonical_id)
        );

        CREATE TABLE IF NOT EXISTS portfolio_group_links(
          portfolio_run_id INTEGER NOT NULL,
          screening_run_id TEXT NOT NULL,
          canonical_id TEXT NOT NULL,
          group_type TEXT NOT NULL,
          created_at TEXT NOT NULL,
          PRIMARY KEY(portfolio_run_id, canonical_id)
        );

        CREATE TABLE IF NOT EXISTS market_regimes(
          trade_date TEXT NOT NULL,
          method TEXT NOT NULL,
          regime TEXT NOT NULL,
          is_proxy INTEGER NOT NULL,
          source_series TEXT,
          metric_version TEXT,
          details_json TEXT,
          PRIMARY KEY(trade_date, method)
        );

        CREATE TABLE IF NOT EXISTS portfolio_runs(
          run_id INTEGER PRIMARY KEY AUTOINCREMENT,
          run_type TEXT NOT NULL,
          status TEXT NOT NULL,
          metric_version TEXT,
          config_json TEXT,
          result_json TEXT,
          sample_start TEXT,
          sample_end TEXT,
          observations INTEGER,
          warnings_json TEXT,
          created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS portfolio_weights(
          run_id INTEGER NOT NULL,
          solution_index INTEGER NOT NULL,
          canonical_id TEXT NOT NULL,
          weight REAL NOT NULL,
          PRIMARY KEY(run_id, solution_index, canonical_id)
        );

        CREATE TABLE IF NOT EXISTS walk_forward_runs(
          run_id INTEGER PRIMARY KEY AUTOINCREMENT,
          status TEXT NOT NULL,
          config_json TEXT,
          result_json TEXT,
          created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS walk_forward_folds(
          run_id INTEGER NOT NULL,
          fold INTEGER NOT NULL,
          train_start TEXT,
          train_end TEXT,
          test_start TEXT,
          test_end TEXT,
          result_json TEXT,
          PRIMARY KEY(run_id, fold)
        );
        """
    )
    already = conn.execute(
        "SELECT 1 FROM schema_version WHERE version=2"
    ).fetchone()
    if not already:
        conn.execute(
            "INSERT INTO schema_version VALUES(2,?,?)",
            (_now(), "V1.1 additive metrics and audit schema"),
        )
        conn.execute(
            "INSERT INTO migration_log(version,status,details,logged_at) VALUES(2,'success',?,?)",
            ("Added V1.1 audit tables and additive metric columns", _now()),
        )
    already = conn.execute(
        "SELECT 1 FROM schema_version WHERE version=3"
    ).fetchone()
    if not already:
        conn.execute(
            "INSERT INTO schema_version VALUES(3,?,?)",
            (_now(), "V1.1.1 return concentration metrics"),
        )
        conn.execute(
            "INSERT INTO migration_log(version,status,details,logged_at) VALUES(3,'success',?,?)",
            ("Added return concentration and counterfactual CAGR columns", _now()),
        )
    already = conn.execute(
        "SELECT 1 FROM schema_version WHERE version=4"
    ).fetchone()
    if not already:
        conn.execute(
            "INSERT INTO schema_version VALUES(4,?,?)",
            (_now(), "V1.1.2 explainable data quality grades"),
        )
        conn.execute(
            "INSERT INTO migration_log(version,status,details,logged_at) VALUES(4,'success',?,?)",
            ("Added explainable A/B/C/D data quality metrics", _now()),
        )
    already = conn.execute(
        "SELECT 1 FROM schema_version WHERE version=5"
    ).fetchone()
    if not already:
        conn.execute(
            "INSERT INTO schema_version VALUES(5,?,?)",
            (_now(), "V1.1.3 independent market series catalog"),
        )
        conn.execute(
            "INSERT INTO migration_log(version,status,details,logged_at) VALUES(5,'success',?,?)",
            ("Added independent market series catalog and import runs", _now()),
        )
    already = conn.execute(
        "SELECT 1 FROM schema_version WHERE version=6"
    ).fetchone()
    if not already:
        conn.execute(
            "INSERT INTO schema_version VALUES(6,?,?)",
            (_now(), "V1.1.1 multi-volatility screening and group portfolios"),
        )
        conn.execute(
            "INSERT INTO migration_log(version,status,details,logged_at) VALUES(6,'success',?,?)",
            ("Added screening presets, runs, results and group links", _now()),
        )
    conn.execute(f"PRAGMA user_version={CURRENT_SCHEMA_VERSION}")
    conn.commit()
    return CURRENT_SCHEMA_VERSION


def main() -> None:
    import argparse
    from .analytics import connect

    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if not args.apply:
        print("Use --apply to run additive V1.1 migrations.")
        return
    conn = connect(readonly=False)
    try:
        print("schema_version", ensure_schema(conn))
    finally:
        conn.close()


if __name__ == "__main__":
    main()
