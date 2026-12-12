"""Versioned, additive database migrations for the V1.1 upgrade."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone


CURRENT_SCHEMA_VERSION = 8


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

        CREATE TABLE IF NOT EXISTS unified_source_registry(
          source_key TEXT PRIMARY KEY,
          asset_class TEXT NOT NULL,
          db_path TEXT NOT NULL,
          access_mode TEXT NOT NULL,
          enabled INTEGER NOT NULL,
          schema_version INTEGER,
          data_cutoff TEXT,
          notes TEXT,
          updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS instrument_catalog(
          global_id TEXT PRIMARY KEY,
          asset_class TEXT NOT NULL,
          source_key TEXT NOT NULL,
          source_id TEXT NOT NULL,
          display_name TEXT NOT NULL,
          full_name TEXT,
          strategy TEXT NOT NULL,
          strategy_l1 TEXT,
          strategy_l2 TEXT,
          company TEXT,
          manager TEXT,
          inception_date TEXT,
          status TEXT,
          is_sale TEXT,
          fund_family TEXT NOT NULL,
          source_quality TEXT,
          nav_count INTEGER,
          first_date TEXT,
          last_date TEXT,
          metadata_json TEXT,
          updated_at TEXT NOT NULL,
          UNIQUE(asset_class,source_id)
        );
        CREATE INDEX IF NOT EXISTS idx_catalog_class
          ON instrument_catalog(asset_class,strategy);
        CREATE INDEX IF NOT EXISTS idx_catalog_name
          ON instrument_catalog(display_name);
        CREATE INDEX IF NOT EXISTS idx_catalog_manager
          ON instrument_catalog(manager);
        CREATE INDEX IF NOT EXISTS idx_catalog_family
          ON instrument_catalog(fund_family);

        CREATE TABLE IF NOT EXISTS instrument_metric_snapshot(
          global_id TEXT PRIMARY KEY,
          asset_class TEXT NOT NULL,
          display_name TEXT,
          strategy TEXT,
          company TEXT,
          manager TEXT,
          primary_source TEXT,
          primary_quality TEXT,
          nav_count INTEGER,
          weekly_obs INTEGER,
          analysis_obs INTEGER,
          start_date TEXT,
          end_date TEXT,
          years REAL,
          total_return REAL,
          annual_return REAL,
          annual_arithmetic_return REAL,
          annual_vol REAL,
          sharpe REAL,
          sharpe_cagr_legacy REAL,
          downside_vol REAL,
          sortino REAL,
          calmar REAL,
          max_drawdown REAL,
          skew REAL,
          excess_kurtosis REAL,
          var95_loss REAL,
          var99_loss REAL,
          es95 REAL,
          es99 REAL,
          es95_loss REAL,
          es99_loss REAL,
          tail_count95 INTEGER,
          tail_count99 INTEGER,
          positive_rate REAL,
          median_gap_days REAL,
          frequency_class TEXT,
          annualization_factor REAL,
          autocorr1 REAL,
          zero_return_rate REAL,
          worst_4w REAL,
          worst_12w REAL,
          worst_26w REAL,
          best_1w_share REAL,
          best_4w_share REAL,
          best_8w_share REAL,
          cagr_ex_best_1 REAL,
          cagr_ex_best_4 REAL,
          cagr_ex_best_8 REAL,
          concentration_flag INTEGER,
          max_gap_days REAL,
          gap_p95_days REAL,
          long_gap_rate REAL,
          data_quality_grade TEXT,
          data_quality_reasons_json TEXT,
          volatility_regime_ratio REAL,
          rolling_vol_13w REAL,
          rolling_vol_52w REAL,
          rolling_sharpe_26w REAL,
          rolling_sharpe_52w REAL,
          cagr_12w REAL,
          cagr_26w REAL,
          cagr_52w REAL,
          cagr_156w REAL,
          smoothing_flag INTEGER,
          metric_version TEXT,
          sample_policy TEXT,
          warnings_json TEXT,
          computed_at TEXT,
          frequency_days REAL
        );
        CREATE INDEX IF NOT EXISTS idx_instrument_metrics_class
          ON instrument_metric_snapshot(asset_class,sharpe);
        CREATE INDEX IF NOT EXISTS idx_instrument_metrics_strategy
          ON instrument_metric_snapshot(strategy);
        CREATE INDEX IF NOT EXISTS idx_instrument_metrics_quality
          ON instrument_metric_snapshot(data_quality_grade);

        CREATE TABLE IF NOT EXISTS unified_import_runs(
          run_id INTEGER PRIMARY KEY AUTOINCREMENT,
          asset_class TEXT NOT NULL,
          source_key TEXT NOT NULL,
          status TEXT NOT NULL,
          catalog_rows INTEGER,
          metric_rows INTEGER,
          skipped_rows INTEGER,
          source_sha256 TEXT,
          started_at TEXT NOT NULL,
          finished_at TEXT,
          message TEXT
        );

        CREATE TABLE IF NOT EXISTS candidate_pool_runs(
          run_id INTEGER PRIMARY KEY AUTOINCREMENT,
          name TEXT NOT NULL,
          universe_scope TEXT NOT NULL,
          status TEXT NOT NULL,
          parameters_json TEXT NOT NULL,
          thresholds_json TEXT NOT NULL,
          metric_version TEXT,
          schema_version INTEGER NOT NULL,
          data_cutoff TEXT,
          data_fingerprint TEXT NOT NULL,
          evaluated_count INTEGER NOT NULL,
          quality_passed_count INTEGER NOT NULL,
          pareto_passed_count INTEGER NOT NULL,
          selected_count INTEGER NOT NULL,
          summary_json TEXT NOT NULL,
          created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_candidate_pool_runs_created
          ON candidate_pool_runs(created_at DESC);

        CREATE TABLE IF NOT EXISTS candidate_pool_groups(
          run_id INTEGER NOT NULL,
          comparable_group TEXT NOT NULL,
          volatility_layer TEXT NOT NULL,
          evaluated_count INTEGER NOT NULL,
          quality_passed_count INTEGER NOT NULL,
          pareto_passed_count INTEGER NOT NULL,
          selected_count INTEGER NOT NULL,
          threshold_low REAL NOT NULL,
          threshold_high REAL NOT NULL,
          median_vol REAL,
          created_at TEXT NOT NULL,
          PRIMARY KEY(run_id, comparable_group, volatility_layer)
        );

        CREATE TABLE IF NOT EXISTS candidate_pool_items(
          run_id INTEGER NOT NULL,
          global_id TEXT NOT NULL,
          asset_class TEXT NOT NULL,
          strategy TEXT NOT NULL,
          company TEXT,
          manager TEXT,
          fund_family TEXT NOT NULL,
          comparable_group TEXT NOT NULL,
          duplicate_group TEXT NOT NULL,
          volatility_layer TEXT NOT NULL,
          decision TEXT NOT NULL,
          decision_stage TEXT NOT NULL,
          reasons_json TEXT NOT NULL,
          rank INTEGER,
          metrics_json TEXT NOT NULL,
          created_at TEXT NOT NULL,
          PRIMARY KEY(run_id, global_id)
        );
        CREATE INDEX IF NOT EXISTS idx_candidate_pool_items_selected
          ON candidate_pool_items(run_id, decision, volatility_layer);
        CREATE INDEX IF NOT EXISTS idx_candidate_pool_items_strategy
          ON candidate_pool_items(run_id, strategy);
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
    already = conn.execute(
        "SELECT 1 FROM schema_version WHERE version=7"
    ).fetchone()
    if not already:
        conn.execute(
            "INSERT INTO schema_version VALUES(7,?,?)",
            (_now(), "V1.2 unified public/private instrument layer"),
        )
        conn.execute(
            "INSERT INTO migration_log(version,status,details,logged_at) VALUES(7,'success',?,?)",
            (
                "Added unified source registry, instrument catalog and metrics",
                _now(),
            ),
        )
    already = conn.execute(
        "SELECT 1 FROM schema_version WHERE version=8"
    ).fetchone()
    if not already:
        conn.execute(
            "INSERT INTO schema_version VALUES(8,?,?)",
            (_now(), "V1.3 versioned candidate-pool construction layer"),
        )
        conn.execute(
            "INSERT INTO migration_log(version,status,details,logged_at) VALUES(8,'success',?,?)",
            (
                "Added candidate-pool runs, group thresholds and auditable members",
                _now(),
            ),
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
