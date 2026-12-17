"""C3-2-1 Schema 18 migration and preservation tests."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from portfolio_system import analytics, migrations
from portfolio_system.migrations import CURRENT_SCHEMA_VERSION, ensure_schema


FACTOR_RETURN_COLUMNS = (
    "factor_code",
    "observation_date",
    "period_start",
    "period_end",
    "available_at",
    "return_value",
    "return_type",
    "frequency",
    "source",
    "source_series_id",
    "source_version",
    "factor_version",
    "construction_version",
    "quality_flag",
    "confidence",
    "is_primary",
    "ingested_at",
    "created_at",
)
SCHEMA_17_VALIDATION_SOURCE = (
    Path(__file__).resolve().parents[2]
    / "data"
    / "portfolio_system"
    / "backups"
    / "v21_phase2b3c2_schema17_validation_20261217_165422.db"
)


def _create_v17_database(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(analytics.METRICS_SCHEMA)
        ensure_schema(conn)
        conn.execute("DROP TABLE factor_quality_rating_results")
        conn.execute("DROP TABLE factor_quality_rating_runs")
        conn.execute("DELETE FROM schema_version WHERE version=18")
        conn.execute("DELETE FROM migration_log WHERE version=18")
        conn.execute("PRAGMA user_version=17")
        conn.commit()
    finally:
        conn.close()


def _factor_return_digest(conn: sqlite3.Connection) -> tuple[int, str]:
    digest = hashlib.sha256()
    count = 0
    columns = ", ".join(FACTOR_RETURN_COLUMNS)
    rows = conn.execute(
        f"""
        SELECT {columns} FROM factor_return_series
        ORDER BY factor_code, observation_date, construction_version
        """
    )
    for row in rows:
        count += 1
        payload = json.dumps(
            list(row),
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
        digest.update(payload.encode("utf-8"))
        digest.update(b"\n")
    return count, digest.hexdigest()


class FactorQualityRatingMigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "migration_case.db"
        _create_v17_database(self.db)

    def _copy_factor_returns(self, source: Path) -> tuple[int, str]:
        source_conn = sqlite3.connect(
            source.resolve().as_uri() + "?mode=ro",
            uri=True,
        )
        source_conn.row_factory = sqlite3.Row
        target_conn = sqlite3.connect(self.db)
        try:
            source_columns = [
                row[1]
                for row in source_conn.execute(
                    "PRAGMA table_info(factor_return_series)"
                )
            ]
            target_columns = [
                row[1]
                for row in target_conn.execute(
                    "PRAGMA table_info(factor_return_series)"
                )
            ]
            self.assertEqual(source_columns, target_columns)
            rows = source_conn.execute(
                f"""
                SELECT {", ".join(FACTOR_RETURN_COLUMNS)}
                FROM factor_return_series
                ORDER BY factor_code, observation_date, construction_version
                """
            ).fetchall()
            target_conn.execute("DELETE FROM factor_return_series")
            target_conn.executemany(
                f"""
                INSERT INTO factor_return_series(
                  {", ".join(FACTOR_RETURN_COLUMNS)}
                ) VALUES({",".join("?" for _ in FACTOR_RETURN_COLUMNS)})
                """,
                [tuple(row) for row in rows],
            )
            target_conn.commit()
            count, digest = _factor_return_digest(target_conn)
            self.assertEqual(count, 3147)
            return count, digest
        finally:
            source_conn.close()
            target_conn.close()

    def test_schema17_to_18_preserves_3147_factor_returns_and_digest(self) -> None:
        if not SCHEMA_17_VALIDATION_SOURCE.is_file():
            self.skipTest(
                "Schema 17 validation database is not available locally"
            )
        source_conn = sqlite3.connect(
            SCHEMA_17_VALIDATION_SOURCE.resolve().as_uri() + "?mode=ro",
            uri=True,
        )
        try:
            self.assertEqual(
                source_conn.execute(
                    "SELECT MAX(version) FROM schema_version"
                ).fetchone()[0],
                17,
            )
            source_count, source_digest = _factor_return_digest(source_conn)
        finally:
            source_conn.close()
        self.assertEqual(source_count, 3147)

        before_count, before_digest = self._copy_factor_returns(
            SCHEMA_17_VALIDATION_SOURCE
        )
        self.assertEqual(before_count, source_count)
        self.assertEqual(before_digest, source_digest)

        conn = sqlite3.connect(self.db)
        try:
            quality_before = conn.execute(
                """
                SELECT factor_code, quality_status
                FROM factor_catalog ORDER BY factor_code
                """
            ).fetchall()
            schema = ensure_schema(conn)
            schema_repeat = ensure_schema(conn)
            schema_max = conn.execute(
                "SELECT MAX(version) FROM schema_version"
            ).fetchone()[0]
            user_version = conn.execute(
                "PRAGMA user_version"
            ).fetchone()[0]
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
            migration_count = conn.execute(
                """
                SELECT COUNT(*) FROM migration_log WHERE version=18
                """
            ).fetchone()[0]
            after_count, after_digest = _factor_return_digest(conn)
            quality_after = conn.execute(
                """
                SELECT factor_code, quality_status
                FROM factor_catalog ORDER BY factor_code
                """
            ).fetchall()
        finally:
            conn.close()

        self.assertEqual(schema, CURRENT_SCHEMA_VERSION)
        self.assertEqual(schema_repeat, CURRENT_SCHEMA_VERSION)
        self.assertEqual(CURRENT_SCHEMA_VERSION, 18)
        self.assertEqual(schema_max, 18)
        self.assertEqual(user_version, 18)
        self.assertEqual(
            rating_tables,
            {
                "factor_quality_rating_runs",
                "factor_quality_rating_results",
            },
        )
        self.assertEqual(migration_count, 1)
        self.assertEqual(after_count, 3147)
        self.assertEqual(after_digest, source_digest)
        self.assertEqual(quality_after, quality_before)

    def test_schema18_failure_rolls_back_all_v18_objects(self) -> None:
        conn = sqlite3.connect(self.db)
        try:
            with patch.object(
                migrations,
                "SCHEMA_18_DDL",
                migrations.SCHEMA_18_DDL
                + ("CREATE TABLE this is invalid sql",),
            ):
                with self.assertRaises(sqlite3.OperationalError):
                    ensure_schema(conn)
            rating_objects = conn.execute(
                """
                SELECT COUNT(*) FROM sqlite_master
                WHERE name IN (
                  'factor_quality_rating_runs',
                  'factor_quality_rating_results',
                  'trg_factor_quality_rating_runs_no_update'
                )
                """
            ).fetchone()[0]
            schema_max = conn.execute(
                "SELECT MAX(version) FROM schema_version"
            ).fetchone()[0]
            user_version = conn.execute(
                "PRAGMA user_version"
            ).fetchone()[0]
            migration_count = conn.execute(
                "SELECT COUNT(*) FROM migration_log WHERE version=18"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(rating_objects, 0)
        self.assertEqual(schema_max, 17)
        self.assertEqual(user_version, 17)
        self.assertEqual(migration_count, 0)

    def test_schema18_manifest_and_idempotent_objects(self) -> None:
        def normalize(value: object) -> str:
            return " ".join(str(value or "").lower().split())

        conn = sqlite3.connect(self.db)
        try:
            ensure_schema(conn)
            object_counts = {
                kind: conn.execute(
                    "SELECT COUNT(*) FROM sqlite_master WHERE type=?",
                    (kind,),
                ).fetchone()[0]
                for kind in ("table", "trigger", "index")
            }
            schema_max = conn.execute(
                "SELECT MAX(version) FROM schema_version"
            ).fetchone()[0]
            user_version = conn.execute(
                "PRAGMA user_version"
            ).fetchone()[0]
            migration_count = conn.execute(
                "SELECT COUNT(*) FROM migration_log WHERE version=18"
            ).fetchone()[0]
            run_columns = [
                row[1]
                for row in conn.execute(
                    "PRAGMA table_info(factor_quality_rating_runs)"
                )
            ]
            result_columns = [
                row[1]
                for row in conn.execute(
                    "PRAGMA table_info(factor_quality_rating_results)"
                )
            ]
            table_sql = {
                row[0]: normalize(row[1])
                for row in conn.execute(
                    """
                    SELECT name, sql FROM sqlite_master
                    WHERE type='table' AND name IN (
                      'factor_quality_rating_runs',
                      'factor_quality_rating_results'
                    )
                    """
                )
            }
            triggers = {
                row[0]: normalize(row[1])
                for row in conn.execute(
                    """
                    SELECT name, sql FROM sqlite_master
                    WHERE type='trigger'
                      AND name LIKE 'trg_factor_quality_rating_%'
                    """
                )
            }
            indexes = {
                row[0]: row[1]
                for row in conn.execute(
                    """
                    SELECT name, sql FROM sqlite_master
                    WHERE type='index' AND name LIKE 'idx_fq%'
                    """
                )
            }
            index_columns = {
                name: [
                    row[2]
                    for row in conn.execute(f"PRAGMA index_info({name})")
                ]
                for name in indexes
            }
            run_foreign_keys = {
                (row[2], row[3], row[4])
                for row in conn.execute(
                    "PRAGMA foreign_key_list(factor_quality_rating_runs)"
                )
            }
            result_foreign_keys = {
                (row[2], row[3], row[4])
                for row in conn.execute(
                    "PRAGMA foreign_key_list(factor_quality_rating_results)"
                )
            }
            unique_pairs = []
            for row in conn.execute(
                "PRAGMA index_list(factor_quality_rating_runs)"
            ):
                if int(row[2]) != 1:
                    continue
                columns = tuple(
                    item[2]
                    for item in conn.execute(
                        f"PRAGMA index_info({row[1]})"
                    )
                )
                unique_pairs.append(columns)

            ensure_schema(conn)
            object_counts_after = {
                kind: conn.execute(
                    "SELECT COUNT(*) FROM sqlite_master WHERE type=?",
                    (kind,),
                ).fetchone()[0]
                for kind in ("table", "trigger", "index")
            }
            migration_count_after = conn.execute(
                "SELECT COUNT(*) FROM migration_log WHERE version=18"
            ).fetchone()[0]
            rating_rows = [
                conn.execute(
                    "SELECT COUNT(*) FROM factor_quality_rating_runs"
                ).fetchone()[0],
                conn.execute(
                    "SELECT COUNT(*) FROM factor_quality_rating_results"
                ).fetchone()[0],
            ]
        finally:
            conn.close()

        self.assertEqual(schema_max, 18)
        self.assertEqual(user_version, 18)
        self.assertEqual(migration_count, 1)
        self.assertEqual(run_columns, [
            "rating_run_id",
            "as_of_date",
            "quality_run_id",
            "rating_rule_version",
            "quality_rule_version",
            "generated_at",
            "input_digest",
            "run_status",
            "error_summary",
        ])
        self.assertEqual(result_columns, [
            "rating_run_id",
            "factor_id",
            "quality_run_id",
            "rating",
            "passed_checks",
            "warning_checks",
            "failed_checks",
            "unassessed_checks",
            "na_checks",
            "hard_failures_json",
            "evidence_gaps_json",
            "warnings_json",
            "rating_reasons_json",
            "review_evidence_json",
            "data_digest",
            "factor_definition_version",
            "construction_version",
            "factor_series_status",
            "system_replay_available",
            "source_asof_evidence_complete",
        ])
        self.assertIn(
            "run_status in ('success','partial','failed')",
            table_sql["factor_quality_rating_runs"],
        )
        self.assertIn(
            "unique(rating_run_id, quality_run_id)",
            table_sql["factor_quality_rating_runs"],
        )
        self.assertIn(
            "length(input_digest)=71",
            table_sql["factor_quality_rating_runs"],
        )
        self.assertIn(
            "json_valid(hard_failures_json)",
            table_sql["factor_quality_rating_results"],
        )
        self.assertIn(
            "json_type(review_evidence_json)='array'",
            table_sql["factor_quality_rating_results"],
        )
        self.assertIn(
            "primary key(rating_run_id, factor_id)",
            table_sql["factor_quality_rating_results"],
        )
        self.assertIn(
            "foreign key(rating_run_id, quality_run_id)",
            table_sql["factor_quality_rating_results"],
        )
        self.assertEqual(
            set(triggers),
            {
                "trg_factor_quality_rating_runs_no_update",
                "trg_factor_quality_rating_runs_no_delete",
                "trg_factor_quality_rating_results_no_update",
                "trg_factor_quality_rating_results_no_delete",
                "trg_factor_quality_rating_runs_quality_version",
                "trg_factor_quality_rating_results_parent",
                "trg_factor_quality_rating_results_failed_run_guard",
                "trg_factor_quality_rating_results_factor_scope",
                "trg_factor_quality_rating_runs_no_replace",
                "trg_factor_quality_rating_results_no_replace",
            },
        )
        self.assertIn(
            "factor_quality_rating_runs is append-only",
            triggers["trg_factor_quality_rating_runs_no_update"],
        )
        self.assertIn(
            "factor_quality_rating_runs cannot replace an existing run",
            triggers["trg_factor_quality_rating_runs_no_replace"],
        )
        self.assertIn(
            "failed rating run cannot have result rows",
            triggers["trg_factor_quality_rating_results_failed_run_guard"],
        )
        self.assertIn(
            "single-factor quality run scope",
            triggers["trg_factor_quality_rating_results_factor_scope"],
        )
        self.assertEqual(
            set(indexes),
            {
                "idx_fqrr_asof",
                "idx_fqrr_quality_run",
                "idx_fqrr_generated",
                "idx_fqrr_status",
                "idx_fqres_factor_run",
                "idx_fqres_quality_run_factor",
            },
        )
        self.assertEqual(
            index_columns["idx_fqrr_asof"],
            ["as_of_date", "rating_run_id"],
        )
        self.assertEqual(
            index_columns["idx_fqrr_status"],
            ["run_status", "rating_run_id"],
        )
        self.assertEqual(
            index_columns["idx_fqres_factor_run"],
            ["factor_id", "rating_run_id"],
        )
        self.assertEqual(
            index_columns["idx_fqres_quality_run_factor"],
            ["quality_run_id", "factor_id"],
        )
        self.assertEqual(
            run_foreign_keys,
            {("factor_quality_runs", "quality_run_id", "id")},
        )
        self.assertIn(
            ("factor_quality_rating_runs", "rating_run_id", "rating_run_id"),
            result_foreign_keys,
        )
        self.assertIn(
            ("factor_quality_rating_runs", "quality_run_id", "quality_run_id"),
            result_foreign_keys,
        )
        self.assertIn(
            ("factor_quality_runs", "quality_run_id", "id"),
            result_foreign_keys,
        )
        self.assertIn(
            ("factor_catalog", "factor_id", "factor_code"),
            result_foreign_keys,
        )
        self.assertIn(
            ("rating_run_id", "quality_run_id"),
            unique_pairs,
        )
        self.assertEqual(object_counts_after, object_counts)
        self.assertEqual(migration_count_after, 1)
        self.assertEqual(rating_rows, [0, 0])


if __name__ == "__main__":
    unittest.main()
