"""Versioned, additive database migrations for the V1.1 upgrade."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone

from .factor_definitions import (
    FACTOR_CATALOG_VERSION,
    FACTOR_DEFINITIONS,
    FACTOR_STATUS_ATTRIBUTES,
)
from .factor_sources import FACTOR_SOURCES
from .strategy_taxonomy import STRATEGY_TYPES, TAXONOMY_VERSION

CURRENT_SCHEMA_VERSION = 18


SCHEMA_18_DDL: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS factor_quality_rating_runs(
      rating_run_id INTEGER PRIMARY KEY AUTOINCREMENT,
      as_of_date TEXT NOT NULL
        CHECK(length(as_of_date)=10 AND date(as_of_date)=as_of_date),
      quality_run_id INTEGER NOT NULL CHECK(quality_run_id>0),
      rating_rule_version TEXT NOT NULL
        CHECK(length(trim(rating_rule_version))>0),
      quality_rule_version TEXT NOT NULL
        CHECK(length(trim(quality_rule_version))>0),
      generated_at TEXT NOT NULL CHECK(length(trim(generated_at))>0),
      input_digest TEXT NOT NULL
        CHECK(
          length(input_digest)=71
          AND substr(input_digest,1,7)='sha256:'
          AND substr(input_digest,8) NOT GLOB '*[^0-9a-f]*'
        ),
      run_status TEXT NOT NULL
        CHECK(run_status IN ('SUCCESS','PARTIAL','FAILED')),
      error_summary TEXT,
      CHECK(
        (run_status='SUCCESS' AND error_summary IS NULL)
        OR (
          run_status IN ('PARTIAL','FAILED')
          AND error_summary IS NOT NULL
          AND length(trim(error_summary))>0
        )
      ),
      UNIQUE(rating_run_id, quality_run_id),
      FOREIGN KEY(quality_run_id) REFERENCES factor_quality_runs(id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS factor_quality_rating_results(
      rating_run_id INTEGER NOT NULL,
      factor_id TEXT NOT NULL CHECK(length(trim(factor_id))>0),
      quality_run_id INTEGER NOT NULL CHECK(quality_run_id>0),
      rating TEXT NOT NULL
        CHECK(rating IN ('PASS','WARNING','FAIL','UNASSESSED')),
      passed_checks INTEGER NOT NULL DEFAULT 0 CHECK(passed_checks>=0),
      warning_checks INTEGER NOT NULL DEFAULT 0 CHECK(warning_checks>=0),
      failed_checks INTEGER NOT NULL DEFAULT 0 CHECK(failed_checks>=0),
      unassessed_checks INTEGER NOT NULL DEFAULT 0
        CHECK(unassessed_checks>=0),
      na_checks INTEGER NOT NULL DEFAULT 0 CHECK(na_checks>=0),
      hard_failures_json TEXT NOT NULL DEFAULT '[]'
        CHECK(json_valid(hard_failures_json)
              AND json_type(hard_failures_json)='array'),
      evidence_gaps_json TEXT NOT NULL DEFAULT '[]'
        CHECK(json_valid(evidence_gaps_json)
              AND json_type(evidence_gaps_json)='array'),
      warnings_json TEXT NOT NULL DEFAULT '[]'
        CHECK(json_valid(warnings_json)
              AND json_type(warnings_json)='array'),
      rating_reasons_json TEXT NOT NULL DEFAULT '[]'
        CHECK(json_valid(rating_reasons_json)
              AND json_type(rating_reasons_json)='array'),
      review_evidence_json TEXT NOT NULL DEFAULT '[]'
        CHECK(json_valid(review_evidence_json)
              AND json_type(review_evidence_json)='array'),
      data_digest TEXT NOT NULL
        CHECK(
          length(data_digest)=71
          AND substr(data_digest,1,7)='sha256:'
          AND substr(data_digest,8) NOT GLOB '*[^0-9a-f]*'
        ),
      factor_definition_version TEXT
        CHECK(factor_definition_version IS NULL
              OR length(trim(factor_definition_version))>0),
      construction_version TEXT
        CHECK(construction_version IS NULL
              OR length(trim(construction_version))>0),
      factor_series_status TEXT
        CHECK(factor_series_status IS NULL
              OR length(trim(factor_series_status))>0),
      system_replay_available INTEGER
        CHECK(system_replay_available IN (0,1)),
      source_asof_evidence_complete INTEGER
        CHECK(source_asof_evidence_complete IN (0,1)),
      PRIMARY KEY(rating_run_id, factor_id),
      FOREIGN KEY(rating_run_id, quality_run_id)
        REFERENCES factor_quality_rating_runs(rating_run_id, quality_run_id),
      FOREIGN KEY(quality_run_id) REFERENCES factor_quality_runs(id),
      FOREIGN KEY(factor_id) REFERENCES factor_catalog(factor_code)
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_factor_quality_rating_runs_no_update
    BEFORE UPDATE ON factor_quality_rating_runs
    BEGIN
      SELECT RAISE(ABORT, 'factor_quality_rating_runs is append-only');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_factor_quality_rating_runs_no_delete
    BEFORE DELETE ON factor_quality_rating_runs
    BEGIN
      SELECT RAISE(ABORT, 'factor_quality_rating_runs is append-only');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_factor_quality_rating_results_no_update
    BEFORE UPDATE ON factor_quality_rating_results
    BEGIN
      SELECT RAISE(ABORT, 'factor_quality_rating_results is append-only');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_factor_quality_rating_results_no_delete
    BEFORE DELETE ON factor_quality_rating_results
    BEGIN
      SELECT RAISE(ABORT, 'factor_quality_rating_results is append-only');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_factor_quality_rating_runs_quality_version
    BEFORE INSERT ON factor_quality_rating_runs
    WHEN NOT EXISTS (
      SELECT 1 FROM factor_quality_runs
      WHERE id=NEW.quality_run_id
        AND rule_version=NEW.quality_rule_version
    )
    BEGIN
      SELECT RAISE(
        ABORT,
        'quality_rule_version must match factor_quality_runs.rule_version'
      );
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_factor_quality_rating_results_parent
    BEFORE INSERT ON factor_quality_rating_results
    WHEN NOT EXISTS (
      SELECT 1 FROM factor_quality_rating_runs
      WHERE rating_run_id=NEW.rating_run_id
        AND quality_run_id=NEW.quality_run_id
    )
    BEGIN
      SELECT RAISE(ABORT, 'result must match parent run and quality run');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_factor_quality_rating_results_failed_run_guard
    BEFORE INSERT ON factor_quality_rating_results
    WHEN (
      SELECT run_status FROM factor_quality_rating_runs
      WHERE rating_run_id=NEW.rating_run_id
    )='FAILED'
    BEGIN
      SELECT RAISE(ABORT, 'FAILED rating run cannot have result rows');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_factor_quality_rating_results_factor_scope
    BEFORE INSERT ON factor_quality_rating_results
    WHEN (
      SELECT factor_code FROM factor_quality_runs
      WHERE id=NEW.quality_run_id
    ) IS NOT NULL
    AND (
      SELECT factor_code FROM factor_quality_runs
      WHERE id=NEW.quality_run_id
    ) <> NEW.factor_id
    BEGIN
      SELECT RAISE(
        ABORT,
        'factor does not match single-factor quality run scope'
      );
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_factor_quality_rating_runs_no_replace
    BEFORE INSERT ON factor_quality_rating_runs
    WHEN EXISTS (
      SELECT 1 FROM factor_quality_rating_runs
      WHERE rating_run_id=NEW.rating_run_id
    )
    BEGIN
      SELECT RAISE(
        ABORT,
        'factor_quality_rating_runs cannot replace an existing run'
      );
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_factor_quality_rating_results_no_replace
    BEFORE INSERT ON factor_quality_rating_results
    WHEN EXISTS (
      SELECT 1 FROM factor_quality_rating_results
      WHERE rating_run_id=NEW.rating_run_id
        AND factor_id=NEW.factor_id
    )
    BEGIN
      SELECT RAISE(
        ABORT,
        'factor_quality_rating_results cannot replace an existing result'
      );
    END
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_fqrr_asof
      ON factor_quality_rating_runs(as_of_date, rating_run_id DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_fqrr_quality_run
      ON factor_quality_rating_runs(quality_run_id, rating_run_id DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_fqrr_generated
      ON factor_quality_rating_runs(generated_at, rating_run_id DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_fqrr_status
      ON factor_quality_rating_runs(run_status, rating_run_id DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_fqres_factor_run
      ON factor_quality_rating_results(factor_id, rating_run_id DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_fqres_quality_run_factor
      ON factor_quality_rating_results(quality_run_id, factor_id)
    """,
)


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


def _ensure_schema18(conn: sqlite3.Connection) -> None:
    """Create the append-only rating tables atomically with the v18 marker.

    The normal rating write path relies on the append-only and referential
    triggers installed here.  Schema 18 is additive and does not touch the
    existing factor, quality or review records.
    """

    rating_tables = {
        row[0]
        for row in conn.execute(
            """
            SELECT name FROM sqlite_master
            WHERE type='table'
              AND name IN (
                'factor_quality_rating_runs',
                'factor_quality_rating_results'
              )
            """
        )
    }
    version_18 = conn.execute(
        "SELECT 1 FROM schema_version WHERE version=18"
    ).fetchone()
    if rating_tables and not version_18:
        raise RuntimeError(
            "rating tables exist without schema_version 18; refusing partial migration"
        )

    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        for statement in SCHEMA_18_DDL:
            conn.execute(statement)
        already = conn.execute(
            "SELECT 1 FROM schema_version WHERE version=18"
        ).fetchone()
        if not already:
            now = _now()
            conn.execute(
                "INSERT INTO schema_version VALUES(18,?,?)",
                (
                    now,
                    "V2.1 Phase 2B-3C-3 C3-2 factor quality rating persistence",
                ),
            )
            conn.execute(
                """
                INSERT INTO migration_log(
                  version,status,details,logged_at
                ) VALUES (18,'success',?,?)
                """,
                (
                    "Added append-only factor quality rating runs/results, "
                    "digest evidence columns, constraints, indexes and triggers",
                    now,
                ),
            )
        conn.execute("PRAGMA user_version=18")
        conn.commit()
    except Exception:
        conn.rollback()
        raise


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
    max_version = conn.execute(
        "SELECT MAX(version) FROM schema_version"
    ).fetchone()[0]
    user_version = int(
        conn.execute("PRAGMA user_version").fetchone()[0] or 0
    )
    if (
        max_version is not None
        and int(max_version) > CURRENT_SCHEMA_VERSION
    ) or user_version > CURRENT_SCHEMA_VERSION:
        raise RuntimeError(
            "database schema is newer than this code supports: "
            f"max schema_version={max_version}, "
            f"user_version={user_version}, "
            f"supported={CURRENT_SCHEMA_VERSION}"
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

        CREATE TABLE IF NOT EXISTS equal_weight_searches(
          search_id INTEGER PRIMARY KEY AUTOINCREMENT,
          pool_run_id INTEGER NOT NULL,
          status TEXT NOT NULL,
          search_method TEXT NOT NULL,
          parameters_json TEXT NOT NULL,
          evaluated_count INTEGER NOT NULL,
          feasible_count INTEGER NOT NULL,
          result_count INTEGER NOT NULL,
          result_json TEXT NOT NULL,
          created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_equal_weight_searches_pool
          ON equal_weight_searches(pool_run_id,created_at DESC);

        CREATE TABLE IF NOT EXISTS equal_weight_solutions(
          search_id INTEGER NOT NULL,
          rank INTEGER NOT NULL,
          product_ids_json TEXT NOT NULL,
          weights_json TEXT NOT NULL,
          metrics_json TEXT NOT NULL,
          margins_json TEXT NOT NULL,
          feasible INTEGER NOT NULL,
          violations_json TEXT NOT NULL,
          created_at TEXT NOT NULL,
          PRIMARY KEY(search_id,rank)
        );
        """
    )
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS etf_catalog(
          global_id TEXT PRIMARY KEY,
          fund_code TEXT NOT NULL UNIQUE,
          exchange_code TEXT,
          exchange TEXT,
          display_name TEXT NOT NULL,
          full_name TEXT,
          company TEXT,
          fund_family TEXT NOT NULL,
          setup_date TEXT,
          list_date TEXT,
          fund_status TEXT,
          is_etf INTEGER NOT NULL,
          is_etf_connect INTEGER NOT NULL,
          is_lof INTEGER NOT NULL,
          underlying_asset TEXT,
          strategy_l1 TEXT,
          strategy_l2 TEXT,
          tracking_index_name TEXT,
          tracking_index_id TEXT,
          link_code TEXT,
          management_fee REAL,
          custody_fee REAL,
          current_scale_yi REAL,
          current_shares_yi REAL,
          latest_nav_date TEXT,
          nav_count INTEGER,
          first_date TEXT,
          last_date TEXT,
          recognition_reason TEXT,
          quality_reasons_json TEXT NOT NULL,
          eligible_for_etf_portfolio INTEGER NOT NULL,
          source_key TEXT NOT NULL,
          metadata_json TEXT,
          updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_etf_catalog_tracking
          ON etf_catalog(tracking_index_id);
        CREATE INDEX IF NOT EXISTS idx_etf_catalog_asset
          ON etf_catalog(underlying_asset,strategy_l2);
        CREATE INDEX IF NOT EXISTS idx_etf_catalog_eligible
          ON etf_catalog(eligible_for_etf_portfolio);

        CREATE TABLE IF NOT EXISTS etf_price_daily(
          global_id TEXT NOT NULL,
          trade_date TEXT NOT NULL,
          nav REAL,
          acc_nav REAL,
          adj_nav REAL,
          return_value REAL,
          volume REAL,
          amount REAL,
          price_basis TEXT NOT NULL,
          quality TEXT,
          source TEXT,
          observed_at TEXT NOT NULL,
          PRIMARY KEY(global_id,trade_date)
        );
        CREATE INDEX IF NOT EXISTS idx_etf_price_date
          ON etf_price_daily(trade_date);

        CREATE TABLE IF NOT EXISTS etf_liquidity_snapshot(
          global_id TEXT NOT NULL,
          as_of_date TEXT NOT NULL,
          aum_yi REAL,
          shares_yi REAL,
          latest_amount_wan REAL,
          premium_discount_pct REAL,
          subscription_status TEXT,
          redemption_status TEXT,
          lookahead_safe INTEGER NOT NULL,
          source TEXT,
          fetched_at TEXT NOT NULL,
          PRIMARY KEY(global_id,as_of_date)
        );

        CREATE TABLE IF NOT EXISTS etf_import_runs(
          run_id INTEGER PRIMARY KEY AUTOINCREMENT,
          source_db TEXT NOT NULL,
          status TEXT NOT NULL,
          catalog_rows INTEGER NOT NULL,
          price_rows INTEGER NOT NULL,
          liquidity_rows INTEGER NOT NULL,
          started_at TEXT NOT NULL,
          finished_at TEXT,
          message TEXT
        );

        CREATE TABLE IF NOT EXISTS etf_metric_snapshot(
          global_id TEXT PRIMARY KEY,
          metric_version TEXT NOT NULL,
          start_date TEXT,
          end_date TEXT,
          observations INTEGER,
          annual_return REAL,
          annual_vol REAL,
          sharpe REAL,
          max_drawdown REAL,
          es95_loss REAL,
          es99_loss REAL,
          data_quality_grade TEXT,
          metrics_json TEXT NOT NULL,
          computed_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_etf_metrics_sharpe
          ON etf_metric_snapshot(sharpe);
        CREATE INDEX IF NOT EXISTS idx_etf_metrics_quality
          ON etf_metric_snapshot(data_quality_grade);

        CREATE TABLE IF NOT EXISTS etf_candidate_pool_runs(
          run_id INTEGER PRIMARY KEY AUTOINCREMENT,
          name TEXT NOT NULL,
          status TEXT NOT NULL,
          parameters_json TEXT NOT NULL,
          metric_version TEXT,
          data_cutoff TEXT,
          evaluated_count INTEGER NOT NULL,
          quality_passed_count INTEGER NOT NULL,
          deduplicated_count INTEGER NOT NULL,
          selected_count INTEGER NOT NULL,
          summary_json TEXT NOT NULL,
          created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS etf_candidate_pool_items(
          run_id INTEGER NOT NULL,
          global_id TEXT NOT NULL,
          decision TEXT NOT NULL,
          decision_stage TEXT NOT NULL,
          underlying_asset TEXT,
          volatility_layer TEXT,
          tracking_index_id TEXT,
          issuer TEXT,
          fund_family TEXT,
          reasons_json TEXT NOT NULL,
          metrics_json TEXT NOT NULL,
          created_at TEXT NOT NULL,
          PRIMARY KEY(run_id,global_id)
        );
        CREATE INDEX IF NOT EXISTS idx_etf_pool_selected
          ON etf_candidate_pool_items(run_id,decision,volatility_layer);

        CREATE TABLE IF NOT EXISTS etf_equal_weight_searches(
          search_id INTEGER PRIMARY KEY AUTOINCREMENT,
          pool_run_id INTEGER NOT NULL,
          status TEXT NOT NULL,
          method TEXT NOT NULL,
          parameters_json TEXT NOT NULL,
          evaluated_count INTEGER NOT NULL,
          feasible_count INTEGER NOT NULL,
          result_json TEXT NOT NULL,
          created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS etf_walk_forward_runs(
          run_id INTEGER PRIMARY KEY AUTOINCREMENT,
          pool_run_id INTEGER,
          status TEXT NOT NULL,
          parameters_json TEXT NOT NULL,
          result_json TEXT NOT NULL,
          created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS etf_portfolio_runs(
          run_id INTEGER PRIMARY KEY AUTOINCREMENT,
          pool_run_id INTEGER NOT NULL,
          weighting_mode TEXT NOT NULL,
          parameters_json TEXT NOT NULL,
          result_json TEXT NOT NULL,
          created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS etf_rotation_runs(
          run_id INTEGER PRIMARY KEY AUTOINCREMENT,
          pool_run_id INTEGER NOT NULL,
          status TEXT NOT NULL,
          parameters_json TEXT NOT NULL,
          result_json TEXT NOT NULL,
          created_at TEXT NOT NULL
        );
        """
    )
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS strategy_taxonomy(
          code TEXT PRIMARY KEY,
          name TEXT NOT NULL,
          description TEXT,
          sort_order INTEGER NOT NULL,
          enabled INTEGER NOT NULL DEFAULT 1,
          taxonomy_version TEXT NOT NULL,
          created_at TEXT NOT NULL,
          updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS strategy_classification_history(
          history_id INTEGER PRIMARY KEY AUTOINCREMENT,
          instrument_id TEXT NOT NULL,
          version INTEGER NOT NULL,
          strategy_type TEXT NOT NULL,
          strategy_subtype TEXT,
          classification_source TEXT NOT NULL,
          classification_confidence TEXT NOT NULL,
          review_status TEXT NOT NULL,
          classification_as_of TEXT NOT NULL,
          classification_method_version TEXT,
          source_strategy TEXT,
          source_strategy_l1 TEXT,
          source_strategy_l2 TEXT,
          evidence_json TEXT,
          reviewed_by TEXT,
          review_note TEXT,
          change_action TEXT NOT NULL,
          previous_json TEXT,
          created_at TEXT NOT NULL,
          UNIQUE(instrument_id, version)
        );
        CREATE INDEX IF NOT EXISTS idx_strategy_classification_current
          ON strategy_classification_history(
            instrument_id, classification_as_of, version
          );
        CREATE INDEX IF NOT EXISTS idx_strategy_classification_type
          ON strategy_classification_history(
            strategy_type, classification_as_of
          );
        CREATE INDEX IF NOT EXISTS idx_strategy_classification_review
          ON strategy_classification_history(
            review_status, classification_as_of
          );
        CREATE TABLE IF NOT EXISTS strategy_profile_runs(
          run_id INTEGER PRIMARY KEY AUTOINCREMENT,
          as_of_date TEXT,
          data_cutoff TEXT,
          profile_version TEXT NOT NULL,
          metric_version TEXT,
          config_hash TEXT NOT NULL,
          input_hash TEXT,
          instrument_count INTEGER NOT NULL,
          status TEXT NOT NULL,
          warnings_json TEXT,
          created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_strategy_profile_runs_created
          ON strategy_profile_runs(created_at DESC);
        CREATE TABLE IF NOT EXISTS strategy_profile_snapshot(
          snapshot_id INTEGER PRIMARY KEY AUTOINCREMENT,
          run_id INTEGER NOT NULL,
          instrument_id TEXT NOT NULL,
          as_of_date TEXT,
          data_cutoff TEXT,
          profile_status TEXT NOT NULL,
          strategy_type TEXT,
          classification_confidence TEXT,
          data_quality_grade TEXT,
          metric_source TEXT,
          metric_version TEXT,
          profile_version TEXT NOT NULL,
          input_hash TEXT,
          snapshot_json TEXT NOT NULL,
          warnings_json TEXT,
          created_at TEXT NOT NULL,
          UNIQUE(run_id, instrument_id)
        );
        CREATE INDEX IF NOT EXISTS idx_strategy_profile_snapshot_instrument
          ON strategy_profile_snapshot(instrument_id, snapshot_id DESC);
        CREATE INDEX IF NOT EXISTS idx_strategy_profile_snapshot_status
          ON strategy_profile_snapshot(profile_status, as_of_date);
        """
    )
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS factor_catalog(
          factor_code TEXT PRIMARY KEY,
          name TEXT NOT NULL,
          factor_group TEXT NOT NULL,
          description TEXT,
          construction_method TEXT,
          formula TEXT,
          return_basis TEXT,
          frequency TEXT,
          rebalance_frequency TEXT,
          transaction_cost_assumption TEXT,
          source_db TEXT,
          source_series_json TEXT,
          publish_date TEXT,
          first_available_date TEXT,
          history_start TEXT,
          availability_status TEXT NOT NULL,
          status_reason TEXT,
          confidence TEXT,
          walk_forward_eligible INTEGER NOT NULL DEFAULT 0,
          catalog_version TEXT NOT NULL,
          evidence_json TEXT,
          notes TEXT,
          created_at TEXT NOT NULL,
          updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_factor_catalog_status
          ON factor_catalog(availability_status, factor_group);
        CREATE TABLE IF NOT EXISTS factor_return_series(
          factor_code TEXT NOT NULL,
          observation_date TEXT NOT NULL,
          period_start TEXT,
          period_end TEXT,
          available_at TEXT NOT NULL,
          return_value REAL NOT NULL,
          return_type TEXT,
          frequency TEXT,
          source TEXT,
          source_series_id TEXT,
          source_version TEXT,
          factor_version TEXT,
          construction_version TEXT NOT NULL,
          quality_flag TEXT,
          confidence TEXT,
          is_primary INTEGER NOT NULL DEFAULT 1,
          ingested_at TEXT,
          created_at TEXT NOT NULL,
          PRIMARY KEY(factor_code, observation_date, construction_version)
        );
        CREATE INDEX IF NOT EXISTS idx_factor_return_series_lookup
          ON factor_return_series(factor_code, available_at);
        CREATE INDEX IF NOT EXISTS idx_factor_return_series_date
          ON factor_return_series(observation_date);
        CREATE TABLE IF NOT EXISTS factor_data_sources(
          source_id TEXT PRIMARY KEY,
          name TEXT NOT NULL,
          source_kind TEXT NOT NULL,
          location TEXT,
          status TEXT NOT NULL,
          allowed_for_formal INTEGER NOT NULL DEFAULT 0,
          return_basis TEXT,
          publish_date_rule TEXT,
          availability_rule TEXT,
          license_notes TEXT,
          quality_notes TEXT,
          evidence_json TEXT,
          registered_at TEXT NOT NULL,
          updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_factor_data_sources_status
          ON factor_data_sources(status, allowed_for_formal);
        CREATE TABLE IF NOT EXISTS factor_data_runs(
          run_id INTEGER PRIMARY KEY AUTOINCREMENT,
          run_type TEXT NOT NULL,
          source_id TEXT,
          factor_codes_json TEXT,
          requested_as_of TEXT,
          status TEXT NOT NULL,
          series_count INTEGER,
          rows_written INTEGER,
          start_date TEXT,
          end_date TEXT,
          catalog_version TEXT,
          construction_version TEXT,
          input_hash TEXT,
          config_hash TEXT,
          summary_json TEXT,
          warnings_json TEXT,
          message TEXT,
          started_at TEXT NOT NULL,
          finished_at TEXT,
          created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_factor_data_runs_created
          ON factor_data_runs(created_at DESC);
        CREATE TABLE IF NOT EXISTS factor_quality_runs(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          run_id INTEGER,
          factor_code TEXT,
          check_type TEXT NOT NULL,
          as_of_date TEXT NOT NULL,
          observation_start TEXT,
          observation_end TEXT,
          rule_version TEXT NOT NULL,
          status TEXT NOT NULL,
          started_at TEXT NOT NULL,
          completed_at TEXT,
          total_checks INTEGER NOT NULL DEFAULT 0,
          passed_checks INTEGER NOT NULL DEFAULT 0,
          warning_checks INTEGER NOT NULL DEFAULT 0,
          failed_checks INTEGER NOT NULL DEFAULT 0,
          report_json TEXT,
          error_message TEXT,
          FOREIGN KEY(run_id) REFERENCES factor_data_runs(run_id)
        );
        CREATE INDEX IF NOT EXISTS idx_factor_quality_runs_asof_status
          ON factor_quality_runs(as_of_date, status);
        CREATE INDEX IF NOT EXISTS idx_factor_quality_runs_factor_started
          ON factor_quality_runs(factor_code, started_at);
        CREATE TABLE IF NOT EXISTS factor_quality_checks(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          quality_run_id INTEGER NOT NULL,
          factor_code TEXT NOT NULL,
          check_code TEXT NOT NULL,
          check_category TEXT NOT NULL,
          severity TEXT NOT NULL,
          result_status TEXT NOT NULL,
          actual_value REAL,
          expected_value REAL,
          affected_count INTEGER NOT NULL DEFAULT 0,
          affected_dates_json TEXT,
          details_json TEXT,
          rule_version TEXT NOT NULL,
          created_at TEXT NOT NULL,
          UNIQUE(quality_run_id, factor_code, check_code),
          FOREIGN KEY(quality_run_id) REFERENCES factor_quality_runs(id)
        );
        CREATE INDEX IF NOT EXISTS idx_factor_quality_checks_run_factor
          ON factor_quality_checks(quality_run_id, factor_code);
        CREATE INDEX IF NOT EXISTS idx_factor_quality_checks_code_status
          ON factor_quality_checks(check_code, result_status);
        CREATE TABLE IF NOT EXISTS factor_quality_snapshots(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          factor_code TEXT NOT NULL,
          quality_run_id INTEGER NOT NULL,
          series_version TEXT,
          quality_status TEXT NOT NULL,
          coverage_ratio REAL,
          freshness_days INTEGER,
          missing_count INTEGER NOT NULL DEFAULT 0,
          duplicate_count INTEGER NOT NULL DEFAULT 0,
          anomaly_count INTEGER NOT NULL DEFAULT 0,
          lookahead_safe INTEGER NOT NULL DEFAULT 0,
          quality_summary_json TEXT,
          created_at TEXT NOT NULL,
          UNIQUE(quality_run_id, factor_code),
          FOREIGN KEY(quality_run_id) REFERENCES factor_quality_runs(id)
        );
        CREATE INDEX IF NOT EXISTS idx_factor_quality_snapshots_factor_created
          ON factor_quality_snapshots(factor_code, created_at);
        CREATE INDEX IF NOT EXISTS idx_factor_quality_snapshots_run
          ON factor_quality_snapshots(quality_run_id);
        CREATE TABLE IF NOT EXISTS factor_quality_anomaly_reviews(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          anomaly_fingerprint TEXT NOT NULL,
          factor_code TEXT NOT NULL,
          construction_version TEXT,
          factor_definition_version TEXT,
          rule_version TEXT NOT NULL,
          check_code TEXT NOT NULL,
          detection_method TEXT,
          observation_date TEXT NOT NULL,
          period_label TEXT,
          original_return REAL,
          metric_name TEXT,
          metric_value REAL,
          threshold REAL,
          history_window_json TEXT,
          quality_run_id INTEGER NOT NULL,
          review_status TEXT NOT NULL CHECK(
            review_status IN (
              'PENDING_REVIEW','CONFIRMED_MARKET_EVENT',
              'CONFIRMED_DATA_ERROR','UNRESOLVED'
            )
          ),
          reviewer TEXT,
          reviewed_at TEXT NOT NULL,
          review_note TEXT,
          evidence_json TEXT,
          previous_review_id INTEGER,
          created_at TEXT NOT NULL,
          FOREIGN KEY(quality_run_id) REFERENCES factor_quality_runs(id),
          FOREIGN KEY(previous_review_id)
            REFERENCES factor_quality_anomaly_reviews(id),
          FOREIGN KEY(factor_code) REFERENCES factor_catalog(factor_code)
        );
        CREATE INDEX IF NOT EXISTS idx_factor_quality_anomaly_reviews_identity
          ON factor_quality_anomaly_reviews(
            factor_code, anomaly_fingerprint, id
          );
        CREATE INDEX IF NOT EXISTS idx_factor_quality_anomaly_reviews_run
          ON factor_quality_anomaly_reviews(quality_run_id);
        CREATE INDEX IF NOT EXISTS idx_factor_quality_anomaly_reviews_status
          ON factor_quality_anomaly_reviews(review_status, reviewed_at);
        CREATE TRIGGER IF NOT EXISTS trg_factor_quality_anomaly_reviews_no_update
        BEFORE UPDATE ON factor_quality_anomaly_reviews
        BEGIN
          SELECT RAISE(ABORT, 'factor_quality_anomaly_reviews is append-only');
        END;
        CREATE TRIGGER IF NOT EXISTS trg_factor_quality_anomaly_reviews_no_delete
        BEFORE DELETE ON factor_quality_anomaly_reviews
        BEGIN
          SELECT RAISE(ABORT, 'factor_quality_anomaly_reviews is append-only');
        END;
        """
    )
    snapshot_columns = _columns(conn, "factor_quality_snapshots")
    for column, sql_type in (
        ("as_of_date", "TEXT"),
        ("rule_version", "TEXT"),
        ("data_digest", "TEXT"),
    ):
        if column not in snapshot_columns:
            conn.execute(
                f"ALTER TABLE factor_quality_snapshots ADD COLUMN {column} {sql_type}"
            )
    factor_columns = _columns(conn, "factor_catalog")
    if "latest_quality_snapshot_id" not in factor_columns:
        conn.execute(
            """
            ALTER TABLE factor_catalog
            ADD COLUMN latest_quality_snapshot_id INTEGER
              REFERENCES factor_quality_snapshots(id)
            """
        )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_factor_quality_snapshots_factor_asof
          ON factor_quality_snapshots(factor_code, as_of_date, rule_version)
        """
    )
    conn.execute(
        """
        UPDATE factor_quality_snapshots
        SET as_of_date=COALESCE(
              as_of_date,
              (SELECT as_of_date FROM factor_quality_runs
               WHERE factor_quality_runs.id=quality_run_id)
            ),
            rule_version=COALESCE(
              rule_version,
              (SELECT rule_version FROM factor_quality_runs
               WHERE factor_quality_runs.id=quality_run_id)
            )
        """
    )
    conn.execute(
        """
        UPDATE factor_catalog
        SET latest_quality_snapshot_id=(
            SELECT snapshot.id FROM factor_quality_snapshots AS snapshot
            WHERE snapshot.factor_code=factor_catalog.factor_code
            ORDER BY snapshot.id DESC LIMIT 1
        )
        WHERE latest_quality_snapshot_id IS NULL
        """
    )
    taxonomy_now = _now()
    conn.executemany(
        """
        INSERT OR IGNORE INTO strategy_taxonomy(
          code,name,description,sort_order,enabled,taxonomy_version,
          created_at,updated_at
        ) VALUES(?,?,?,?,?,?,?,?)
        """,
        [
            (
                str(item["code"]),
                str(item["name"]),
                str(item.get("description") or ""),
                int(item["sort_order"]),
                1,
                TAXONOMY_VERSION,
                taxonomy_now,
                taxonomy_now,
            )
            for item in STRATEGY_TYPES
        ],
    )
    factor_now = _now()
    factor_rows = []
    for item in FACTOR_DEFINITIONS:
        factor_rows.append(
            (
                str(item["factor_code"]),
                str(item["name"]),
                str(item["factor_group"]),
                item.get("description"),
                item.get("construction_method"),
                item.get("formula"),
                item.get("return_basis"),
                item.get("frequency"),
                item.get("rebalance_frequency"),
                item.get("transaction_cost_assumption"),
                item.get("source_db"),
                json.dumps(
                    item.get("source_series") or [],
                    ensure_ascii=False,
                    sort_keys=True,
                ),
                item.get("publish_date"),
                item.get("first_available_date"),
                item.get("history_start"),
                str(item["availability_status"]),
                item.get("status_reason"),
                item.get("confidence"),
                int(item.get("walk_forward_eligible", 0)),
                FACTOR_CATALOG_VERSION,
                json.dumps(
                    item.get("evidence") or {},
                    ensure_ascii=False,
                    sort_keys=True,
                ),
                item.get("notes"),
                factor_now,
                factor_now,
            )
        )
    conn.executemany(
        """
        INSERT OR IGNORE INTO factor_catalog(
          factor_code,name,factor_group,description,construction_method,
          formula,return_basis,frequency,rebalance_frequency,
          transaction_cost_assumption,source_db,source_series_json,
          publish_date,first_available_date,history_start,
          availability_status,status_reason,confidence,
          walk_forward_eligible,catalog_version,evidence_json,notes,
          created_at,updated_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        factor_rows,
    )
    source_now = _now()
    source_rows = [
        (
            str(item["source_id"]),
            str(item["name"]),
            str(item["source_kind"]),
            item.get("location"),
            str(item["status"]),
            int(item.get("allowed_for_formal", 0)),
            item.get("return_basis"),
            item.get("publish_date_rule"),
            item.get("availability_rule"),
            item.get("license_notes"),
            item.get("quality_notes"),
            json.dumps(
                item.get("evidence") or {},
                ensure_ascii=False,
                sort_keys=True,
            ),
            source_now,
            source_now,
        )
        for item in FACTOR_SOURCES
    ]
    conn.executemany(
        """
        INSERT OR IGNORE INTO factor_data_sources(
          source_id,name,source_kind,location,status,allowed_for_formal,
          return_basis,publish_date_rule,availability_rule,license_notes,
          quality_notes,evidence_json,registered_at,updated_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        source_rows,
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
    already = conn.execute(
        "SELECT 1 FROM schema_version WHERE version=9"
    ).fetchone()
    if not already:
        conn.execute(
            "INSERT INTO schema_version VALUES(9,?,?)",
            (_now(), "V1.3 equal-weight subset feasibility search"),
        )
        conn.execute(
            "INSERT INTO migration_log(version,status,details,logged_at) VALUES(9,'success',?,?)",
            (
                "Added persisted equal-weight subset searches and solutions",
                _now(),
            ),
        )
    already = conn.execute(
        "SELECT 1 FROM schema_version WHERE version=10"
    ).fetchone()
    if not already:
        conn.execute(
            "INSERT INTO schema_version VALUES(10,?,?)",
            (_now(), "V1.4 ETF data foundation"),
        )
        conn.execute(
            "INSERT INTO migration_log(version,status,details,logged_at) VALUES(10,'success',?,?)",
            ("Added ETF catalog, price history, liquidity snapshots and import audit", _now()),
        )
    already = conn.execute(
        "SELECT 1 FROM schema_version WHERE version=11"
    ).fetchone()
    if not already:
        conn.execute(
            "INSERT INTO schema_version VALUES(11,?,?)",
            (_now(), "V1.4 ETF screening and equal-weight search"),
        )
        conn.execute(
            "INSERT INTO migration_log(version,status,details,logged_at) VALUES(11,'success',?,?)",
            ("Added ETF metrics, candidate pools, equal-weight searches and walk-forward audit", _now()),
        )
    already = conn.execute(
        "SELECT 1 FROM schema_version WHERE version=12"
    ).fetchone()
    if not already:
        conn.execute(
            "INSERT INTO schema_version VALUES(12,?,?)",
            (_now(), "V1.4 ETF risk budget and rotation"),
        )
        conn.execute(
            "INSERT INTO migration_log(version,status,details,logged_at) VALUES(12,'success',?,?)",
            ("Added ETF risk-budget portfolios and rotation audit", _now()),
        )
    already = conn.execute(
        "SELECT 1 FROM schema_version WHERE version=13"
    ).fetchone()
    if not already:
        conn.execute(
            "INSERT INTO schema_version VALUES(13,?,?)",
            (
                _now(),
                "V2.1 strategy classification, review history and profile snapshots",
            ),
        )
        conn.execute(
            "INSERT INTO migration_log(version,status,details,logged_at) VALUES(13,'success',?,?)",
            (
                "Added strategy taxonomy, classification history and profile runs/snapshots",
                _now(),
            ),
        )
    already = conn.execute(
        "SELECT 1 FROM schema_version WHERE version=14"
    ).fetchone()
    if not already:
        conn.execute(
            "INSERT INTO schema_version VALUES(14,?,?)",
            (
                _now(),
                "V2.1 Phase 2A factor catalog and factor data contract",
            ),
        )
        conn.execute(
            "INSERT INTO migration_log(version,status,details,logged_at) VALUES(14,'success',?,?)",
            (
                "Added factor catalog, factor return data contract and factor definitions",
                _now(),
            ),
        )
    factor_columns = _columns(conn, "factor_catalog")
    for column in (
        "factor_type",
        "definition_status",
        "series_status",
        "quality_status",
    ):
        if column not in factor_columns:
            conn.execute(
                f"ALTER TABLE factor_catalog ADD COLUMN {column} TEXT"
            )
    already = conn.execute(
        "SELECT 1 FROM schema_version WHERE version=15"
    ).fetchone()
    if not already:
        status_now = _now()
        for factor_code, attrs in FACTOR_STATUS_ATTRIBUTES.items():
            conn.execute(
                """
                UPDATE factor_catalog
                SET factor_type=?, definition_status=?, series_status=?,
                    quality_status=?, catalog_version=?, updated_at=?
                WHERE factor_code=?
                """,
                (
                    attrs["factor_type"],
                    attrs["definition_status"],
                    attrs["series_status"],
                    attrs["quality_status"],
                    FACTOR_CATALOG_VERSION,
                    status_now,
                    factor_code,
                ),
            )
        conn.execute(
            "INSERT INTO schema_version VALUES(15,?,?)",
            (
                _now(),
                "V2.1 Phase 2B factor source governance and status semantics",
            ),
        )
        conn.execute(
            "INSERT INTO migration_log(version,status,details,logged_at) VALUES(15,'success',?,?)",
            (
                "Added factor source registry, data runs, and definition/series/quality status columns",
                _now(),
            ),
        )
    already = conn.execute(
        "SELECT 1 FROM schema_version WHERE version=16"
    ).fetchone()
    if not already:
        conn.execute(
            "INSERT INTO schema_version VALUES(16,?,?)",
            (
                _now(),
                "V2.1 Phase 2B-3 factor data quality audit foundation",
            ),
        )
        conn.execute(
            "INSERT INTO migration_log(version,status,details,logged_at) VALUES(16,'success',?,?)",
            (
                "Added factor quality runs, checks and snapshots with rule-version audit",
                _now(),
            ),
        )
    already = conn.execute(
        "SELECT 1 FROM schema_version WHERE version=17"
    ).fetchone()
    if not already:
        conn.execute(
            "INSERT INTO schema_version VALUES(17,?,?)",
            (
                _now(),
                "V2.1 Phase 2B-3C quality governance and anomaly review foundation",
            ),
        )
        conn.execute(
            "INSERT INTO migration_log(version,status,details,logged_at) VALUES(17,'success',?,?)",
            (
                "Added append-only anomaly review audit, quality snapshot as-of/rule/digest fields, and current snapshot pointer",
                _now(),
            ),
        )
    _ensure_schema18(conn)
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
        conn.execute("PRAGMA foreign_keys=ON")
        print("schema_version", ensure_schema(conn))
    finally:
        conn.close()


if __name__ == "__main__":
    main()
