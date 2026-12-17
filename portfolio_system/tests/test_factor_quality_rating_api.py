"""C3-2-3 read-only API tests (T419-T431)."""

from __future__ import annotations

import json
import shutil
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest.mock import patch

import portfolio_system.factor_quality_rating as rating_module
import portfolio_system.factor_quality_rating_api as api
from portfolio_system import server
from portfolio_system.factor_quality_rating import (
    RATING_RULE_VERSION,
    build_factor_rating_input_digest,
)
from portfolio_system.factor_quality_rating_api import (
    RatingNotFoundError,
    RatingReadError,
    RatingSchemaUnavailableError,
)
from portfolio_system.factor_quality_rating_store import (
    RatingRunError,
    create_factor_quality_rating_run,
)
from portfolio_system.tests.factor_rating_fault_support import (
    insert_catalog_factor,
)
from portfolio_system.tests.factor_rating_support import (
    add_review,
    add_single_factor_quality_run,
    fresh_case,
    rating_template,
)


def _open(db: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    return conn


def _all_table_snapshot(db: Path) -> dict[str, list[tuple]]:
    conn = sqlite3.connect(str(db))
    try:
        tables = [
            row[0]
            for row in conn.execute(
                """
                SELECT name FROM sqlite_master
                WHERE type='table' ORDER BY name
                """
            )
        ]
        snapshot: dict[str, list[tuple]] = {}
        for table in tables:
            rows = conn.execute(f'SELECT * FROM "{table}"').fetchall()
            snapshot[table] = sorted(
                [tuple(row) for row in rows],
                key=repr,
            )
        return snapshot
    finally:
        conn.close()


@contextmanager
def _running_server(db: Path):
    class QuietHandler(server.Handler):
        def log_message(self, fmt, *args):
            return

    with ExitStack() as stack:
        stack.enter_context(
            patch.object(
                server,
                "list_current_factor_quality_ratings",
                lambda **kw: api.list_current_factor_quality_ratings(
                    db=db,
                    **kw,
                ),
            )
        )
        stack.enter_context(
            patch.object(
                server,
                "get_factor_quality_rating",
                lambda factor_id, **kw: api.get_factor_quality_rating(
                    factor_id,
                    db=db,
                    **kw,
                ),
            )
        )
        stack.enter_context(
            patch.object(
                server,
                "list_factor_quality_rating_runs",
                lambda **kw: api.list_factor_quality_rating_runs(
                    db=db,
                    **kw,
                ),
            )
        )
        stack.enter_context(
            patch.object(
                server,
                "get_factor_quality_rating_run_detail",
                lambda run_id: api.get_factor_quality_rating_run_detail(
                    run_id,
                    db=db,
                ),
            )
        )
        stack.enter_context(
            patch.object(
                server,
                "explain_factor_quality_rating",
                lambda factor_id, **kw: api.explain_factor_quality_rating(
                    factor_id,
                    db=db,
                    **kw,
                ),
            )
        )
        httpd = server.ThreadingHTTPServer(
            ("127.0.0.1", 0),
            QuietHandler,
        )
        thread = threading.Thread(
            target=httpd.serve_forever,
            daemon=True,
        )
        thread.start()
        try:
            yield f"http://127.0.0.1:{httpd.server_address[1]}"
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=5)


def _get(base_url: str, path: str) -> tuple[int, dict]:
    try:
        with urllib.request.urlopen(
            base_url + path,
            timeout=10,
        ) as response:
            return response.status, json.loads(
                response.read().decode("utf-8")
            )
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read().decode("utf-8")
            try:
                payload = json.loads(body)
            except ValueError:
                payload = {"error": body}
            return exc.code, payload
        finally:
            exc.close()


class RatingApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.template = rating_template()
        self.db = fresh_case(Path(self.tmp.name))
        self.as_of = self.template.as_of
        self.quality_run_id = self.template.quality_run_id

    def _create(self, db: Path | None = None) -> dict:
        return create_factor_quality_rating_run(
            self.quality_run_id,
            self.as_of,
            db=db or self.db,
        )

    def _new_case(self, name: str) -> Path:
        return fresh_case(Path(self.tmp.name) / name)

    def _add_result_trigger(self, db: Path | None = None) -> None:
        conn = _open(db or self.db)
        try:
            conn.execute(
                """
                CREATE TRIGGER test_fail_results
                BEFORE INSERT ON factor_quality_rating_results
                BEGIN
                  SELECT RAISE(ABORT, 'forced result failure');
                END
                """
            )
            conn.commit()
        finally:
            conn.close()

    def _drop_result_trigger(self, db: Path | None = None) -> None:
        conn = _open(db or self.db)
        try:
            conn.execute("DROP TRIGGER test_fail_results")
            conn.commit()
        finally:
            conn.close()

    def test_t419_current_list_uses_latest_persisted_result(self) -> None:
        first = self._create()
        second = self._create()
        listing = api.list_current_factor_quality_ratings(db=self.db)
        self.assertEqual(listing["total"], 13)
        self.assertEqual(len(listing["rows"]), 13)
        market = next(
            row for row in listing["rows"] if row["factor_id"] == "MARKET"
        )
        self.assertEqual(market["rating_run_id"], second["rating_run_id"])
        self.assertTrue(market["has_persisted_rating"])
        self.assertEqual(market["factor_catalog_status"], "ACTIVE")
        self.assertEqual(market["integrity_status"], "VALID")
        self.assertEqual(market["run_integrity_status"], "VALID")
        self.assertTrue(all(row["has_persisted_rating"] for row in listing["rows"]))
        self.assertNotEqual(first["rating_run_id"], second["rating_run_id"])

    def test_t420_failed_run_does_not_shadow_previous_rating(self) -> None:
        created = self._create()
        self._add_result_trigger()
        with self.assertRaises(RatingRunError) as caught:
            self._create()
        self.assertEqual(caught.exception.failure_type, "RATING_PERSISTENCE_FAILED")
        self._drop_result_trigger()
        failed_id = caught.exception.rating_run_id
        self.assertIsNotNone(failed_id)

        current = api.list_current_factor_quality_ratings(db=self.db)
        market = next(
            row for row in current["rows"] if row["factor_id"] == "MARKET"
        )
        self.assertEqual(
            market["rating_run_id"],
            created["rating_run_id"],
        )
        runs = api.list_factor_quality_rating_runs(db=self.db)
        failed = next(
            row for row in runs["rows"] if row["rating_run_id"] == failed_id
        )
        self.assertEqual(failed["run_status"], "FAILED")
        self.assertEqual(failed["result_count"], 0)

    def test_t421_partial_unassessed_does_not_fall_back(self) -> None:
        self._create()
        original = rating_module._calculate_factor_rating

        def fail_market(*, context, rules, factor_code, generated_at):
            if factor_code == "MARKET":
                raise RuntimeError("simulated market failure")
            return original(
                context=context,
                rules=rules,
                factor_code=factor_code,
                generated_at=generated_at,
            )

        with patch.object(
            rating_module,
            "_calculate_factor_rating",
            side_effect=fail_market,
        ):
            partial = self._create()
        self.assertEqual(partial["run_status"], "PARTIAL")
        current = api.list_current_factor_quality_ratings(db=self.db)
        market = next(
            row for row in current["rows"] if row["factor_id"] == "MARKET"
        )
        self.assertEqual(market["rating_run_id"], partial["rating_run_id"])
        self.assertEqual(market["run_status"], "PARTIAL")
        self.assertEqual(market["stored_rating"], "UNASSESSED")
        self.assertEqual(market["effective_rating"], "UNASSESSED")

    def test_t422_as_of_uses_generated_at_cutoff(self) -> None:
        with patch.object(
            rating_module,
            "_now_iso",
            return_value="2027-01-01T00:00:00+08:00",
        ):
            self._create()
        current = api.list_current_factor_quality_ratings(db=self.db)
        self.assertEqual(current["total"], 13)
        before = api.list_current_factor_quality_ratings(
            as_of_date="2026-12-31",
            db=self.db,
        )
        self.assertEqual(before["total"], 0)
        self.assertEqual(
            before["selection"]["cutoff_at"],
            "2027-01-01T00:00:00+08:00",
        )
        after = api.list_current_factor_quality_ratings(
            as_of_date="2027-01-01",
            db=self.db,
        )
        self.assertEqual(after["total"], 13)
        self.assertEqual(
            after["selection"]["cutoff_at"],
            "2027-01-02T00:00:00+08:00",
        )
        with self.assertRaises(RatingNotFoundError) as caught:
            api.get_factor_quality_rating(
                "MARKET",
                as_of_date="2026-12-31",
                db=self.db,
            )
        self.assertEqual(caught.exception.code, "RATING_NOT_FOUND")

    def test_t423_exact_run_and_scope_errors(self) -> None:
        created = self._create()
        exact = api.get_factor_quality_rating(
            "MARKET",
            rating_run_id=created["rating_run_id"],
            db=self.db,
        )
        self.assertEqual(exact["factor_id"], "MARKET")
        self.assertEqual(exact["result"]["factor_id"], "MARKET")
        self.assertEqual(exact["selection"]["mode"], "EXACT_RUN")
        with self.assertRaises(RatingNotFoundError) as caught:
            api.get_factor_quality_rating(
                "MARKET",
                rating_run_id=999999,
                db=self.db,
            )
        self.assertEqual(caught.exception.code, "RUN_NOT_FOUND")

        single_quality = add_single_factor_quality_run(self.db, "BOND")
        single_run = create_factor_quality_rating_run(
            single_quality,
            self.as_of,
            db=self.db,
        )
        with self.assertRaises(RatingNotFoundError) as caught:
            api.get_factor_quality_rating(
                "MARKET",
                rating_run_id=single_run["rating_run_id"],
                db=self.db,
            )
        self.assertEqual(
            caught.exception.code,
            "FACTOR_NOT_IN_RUN_SCOPE",
        )

    def test_t424_no_result_semantics(self) -> None:
        with self.assertRaises(RatingNotFoundError) as caught:
            api.get_factor_quality_rating("MARKET", db=self.db)
        self.assertEqual(caught.exception.code, "RATING_NOT_FOUND")
        with self.assertRaises(RatingNotFoundError) as caught:
            api.get_factor_quality_rating("UNKNOWN", db=self.db)
        self.assertEqual(caught.exception.code, "FACTOR_NOT_FOUND")

        self._add_result_trigger()
        with self.assertRaises(RatingRunError) as caught:
            self._create()
        self._drop_result_trigger()
        failed_run_id = caught.exception.rating_run_id
        failed = api.get_factor_quality_rating(
            "MARKET",
            rating_run_id=failed_run_id,
            db=self.db,
        )
        self.assertIsNone(failed["result"])
        self.assertEqual(
            failed["result_absent_reason"],
            "RUN_STATUS_FAILED",
        )
        self.assertEqual(failed["run"]["run_status"], "FAILED")

        conn = _open(self.db)
        try:
            quality_rule_version = conn.execute(
                "SELECT rule_version FROM factor_quality_runs WHERE id=?",
                (self.quality_run_id,),
            ).fetchone()[0]
            empty_digest = build_factor_rating_input_digest(
                as_of_date=self.as_of,
                quality_run_id=self.quality_run_id,
                quality_rule_version=quality_rule_version,
                rating_rule_version=RATING_RULE_VERSION,
                results=[],
            )
            conn.execute(
                """
                INSERT INTO factor_quality_rating_runs(
                  as_of_date, quality_run_id, rating_rule_version,
                  quality_rule_version, generated_at, input_digest,
                  run_status, error_summary
                ) VALUES(?,?,?,?,?,?,?,?)
                """,
                (
                    self.as_of,
                    self.quality_run_id,
                    RATING_RULE_VERSION,
                    quality_rule_version,
                    "2025-01-01T00:00:00+08:00",
                    empty_digest,
                    "SUCCESS",
                    None,
                ),
            )
            missing_run_id = conn.execute(
                "SELECT last_insert_rowid()"
            ).fetchone()[0]
            conn.commit()
        finally:
            conn.close()
        missing = api.get_factor_quality_rating(
            "MARKET",
            rating_run_id=missing_run_id,
            db=self.db,
        )
        self.assertIsNone(missing["result"])
        self.assertEqual(
            missing["result_absent_reason"],
            "RESULT_MISSING",
        )
        self.assertFalse(missing["integrity"]["integrity_ok"])

    def test_t425_retired_factor_remains_queryable(self) -> None:
        created = self._create()
        conn = _open(self.db)
        try:
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute(
                "DELETE FROM factor_catalog WHERE factor_code='MARKET'"
            )
            conn.commit()
        finally:
            conn.close()
        current = api.list_current_factor_quality_ratings(db=self.db)
        market = next(
            row for row in current["rows"] if row["factor_id"] == "MARKET"
        )
        self.assertEqual(market["factor_catalog_status"], "RETIRED")
        self.assertTrue(market["has_persisted_rating"])
        self.assertEqual(market["integrity_status"], "WARNING")
        self.assertTrue(market["integrity_summary"]["catalog_drift"])
        self.assertNotEqual(market["effective_rating"], "UNASSESSED")

        single = api.get_factor_quality_rating(
            "MARKET",
            rating_run_id=created["rating_run_id"],
            db=self.db,
        )
        self.assertEqual(
            single["result"]["factor_catalog_status"],
            "RETIRED",
        )
        self.assertEqual(single["result"]["effective_rating"], market["stored_rating"])

    def test_t426_catalog_addition_is_warning_only(self) -> None:
        self._create()
        insert_catalog_factor(self.db, "TEST_DRIFT")
        current = api.list_current_factor_quality_ratings(db=self.db)
        self.assertEqual(current["total"], 13)
        market = next(
            row for row in current["rows"] if row["factor_id"] == "MARKET"
        )
        self.assertEqual(market["integrity_status"], "WARNING")
        self.assertFalse(market["integrity_summary"]["integrity_ok"] is False)
        self.assertTrue(market["integrity_summary"]["catalog_drift"])
        self.assertEqual(
            market["effective_rating"],
            market["stored_rating"],
        )
        self.assertEqual(market["run_integrity_status"], "WARNING")

    def test_t427_integrity_downgrade_scope(self) -> None:
        self._create()
        conn = _open(self.db)
        try:
            conn.execute(
                "DROP TRIGGER trg_factor_quality_rating_runs_no_update"
            )
            conn.execute(
                "UPDATE factor_quality_rating_runs SET input_digest=?",
                ("sha256:" + "0" * 64,),
            )
            conn.commit()
        finally:
            conn.close()
        current = api.list_current_factor_quality_ratings(db=self.db)
        self.assertEqual(current["total"], 13)
        for row in current["rows"]:
            self.assertEqual(row["effective_rating"], "UNASSESSED")
            self.assertEqual(row["integrity_status"], "ERROR")
            self.assertEqual(row["run_integrity_status"], "ERROR")
            self.assertIn(
                row["stored_rating"],
                {"PASS", "WARNING", "FAIL", "UNASSESSED"},
            )

        second = self._new_case("factor-local")
        self._create(second)
        conn = _open(second)
        try:
            conn.execute("PRAGMA ignore_check_constraints=ON")
            conn.execute(
                "DROP TRIGGER trg_factor_quality_rating_results_no_update"
            )
            conn.execute(
                """
                UPDATE factor_quality_rating_results
                SET review_evidence_json='not-json'
                WHERE factor_id='MARKET'
                """
            )
            stored = conn.execute(
                """
                SELECT rating, rating_reasons_json
                FROM factor_quality_rating_results
                WHERE factor_id='MARKET'
                LIMIT 1
                """
            ).fetchone()
            conn.commit()
        finally:
            conn.close()
        local = api.list_current_factor_quality_ratings(db=second)
        market = next(
            row for row in local["rows"] if row["factor_id"] == "MARKET"
        )
        bond = next(
            row for row in local["rows"] if row["factor_id"] == "BOND"
        )
        self.assertEqual(market["integrity_status"], "ERROR")
        self.assertEqual(market["effective_rating"], "UNASSESSED")
        self.assertEqual(market["stored_rating"], stored["rating"])
        self.assertEqual(bond["integrity_status"], "VALID")
        self.assertEqual(bond["effective_rating"], bond["stored_rating"])
        self.assertEqual(market["run_integrity_status"], "ERROR")

        detail = api.get_factor_quality_rating_run_detail(
            self._run_id(second),
            db=second,
        )
        market_detail = next(
            item
            for item in detail["results"]
            if item["factor_id"] == "MARKET"
        )
        self.assertEqual(market_detail["integrity_status"], "ERROR")
        self.assertNotIn("rating_reasons", market_detail)
        self.assertNotIn("review_evidence", market_detail)
        self.assertEqual(
            json.loads(stored["rating_reasons_json"]),
            api.get_factor_quality_rating(
                "MARKET",
                rating_run_id=self._run_id(second),
                db=second,
            )["result"]["rating_reasons"],
        )

    def _run_id(self, db: Path) -> int:
        conn = _open(db)
        try:
            return int(
                conn.execute(
                    "SELECT rating_run_id FROM factor_quality_rating_runs "
                    "ORDER BY rating_run_id LIMIT 1"
                ).fetchone()[0]
            )
        finally:
            conn.close()

    def test_t428_run_list_pagination_and_not_checked(self) -> None:
        for _ in range(3):
            self._create()
        first = api.list_factor_quality_rating_runs(
            limit=2,
            offset=0,
            db=self.db,
        )
        self.assertEqual(first["total"], 3)
        self.assertEqual(len(first["rows"]), 2)
        self.assertTrue(first["has_more"])
        self.assertEqual(
            [row["rating_run_id"] for row in first["rows"]],
            sorted(
                [row["rating_run_id"] for row in first["rows"]],
                reverse=True,
            ),
        )
        self.assertTrue(
            all(
                row["integrity_status"] == "NOT_CHECKED"
                and row["integrity_summary"]["checked"] is False
                for row in first["rows"]
            )
        )
        second = api.list_factor_quality_rating_runs(
            limit=2,
            offset=2,
            db=self.db,
        )
        self.assertEqual(len(second["rows"]), 1)
        self.assertFalse(second["has_more"])

    def test_t429_run_detail_summary_and_integrity(self) -> None:
        created = self._create()
        detail = api.get_factor_quality_rating_run_detail(
            created["rating_run_id"],
            db=self.db,
        )
        run = detail["run"]
        self.assertEqual(run["result_count"], 13)
        self.assertEqual(run["factor_count"], 13)
        self.assertEqual(len(run["data_digests"]), 13)
        self.assertIsNotNone(run["input_digest"])
        self.assertEqual(run["integrity_status"], "VALID")
        self.assertEqual(detail["result_count"], 13)
        self.assertEqual(len(detail["results"]), 13)
        self.assertTrue(
            all(
                "rating_reasons" not in item
                and "review_evidence" not in item
                for item in detail["results"]
            )
        )
        self.assertTrue(detail["integrity"]["integrity_ok"])

    def test_t430_explain_uses_persisted_evidence(self) -> None:
        self._create()
        before = api.explain_factor_quality_rating(
            "MARKET",
            db=self.db,
        )
        add_review(
            self.db,
            factor_code="MARKET",
            check_code="ANOM002",
            review_status="PENDING_REVIEW",
            reviewed_at="2024-01-01T00:00:00+08:00",
        )
        after = api.explain_factor_quality_rating(
            "MARKET",
            db=self.db,
        )
        self.assertEqual(after["result"], before["result"])
        self.assertEqual(
            after["explanation"]["quality_run"]["id"],
            self.quality_run_id,
        )
        self.assertEqual(
            after["explanation"]["quality_check_count"],
            24,
        )
        self.assertTrue(
            after["explanation"]["quality_run_available"]
        )
        self.assertTrue(
            all(
                check["factor_code"] == "MARKET"
                for check in after["explanation"]["quality_checks"]
            )
        )

    def test_t431_read_only_schema_and_http(self) -> None:
        created = self._create()
        before = _all_table_snapshot(self.db)
        api.list_current_factor_quality_ratings(db=self.db)
        api.get_factor_quality_rating("MARKET", db=self.db)
        api.list_factor_quality_rating_runs(db=self.db)
        api.get_factor_quality_rating_run_detail(
            created["rating_run_id"],
            db=self.db,
        )
        api.explain_factor_quality_rating("MARKET", db=self.db)
        self.assertEqual(_all_table_snapshot(self.db), before)

        with _running_server(self.db) as base:
            status, current = _get(
                base,
                "/api/v5/factors/quality-ratings",
            )
            self.assertEqual(status, 200)
            self.assertEqual(current["total"], 13)
            status, single = _get(
                base,
                "/api/v5/factors/MARKET/quality-rating",
            )
            self.assertEqual(status, 200)
            self.assertEqual(single["factor_id"], "MARKET")
            status, runs = _get(
                base,
                "/api/v5/factors/quality-ratings/runs?limit=1",
            )
            self.assertEqual(status, 200)
            self.assertEqual(runs["limit"], 1)
            status, detail = _get(
                base,
                f"/api/v5/factors/quality-ratings/runs/{created['rating_run_id']}",
            )
            self.assertEqual(status, 200)
            self.assertEqual(detail["result_count"], 13)
            status, explain = _get(
                base,
                "/api/v5/factors/MARKET/quality-rating/explain",
            )
            self.assertEqual(status, 200)
            self.assertEqual(
                explain["explanation"]["quality_check_count"],
                24,
            )
            status, invalid = _get(
                base,
                "/api/v5/factors/MARKET/quality-rating?rating_run_id=abc",
            )
            self.assertEqual(status, 400)
            self.assertEqual(invalid["code"], "INVALID_INPUT")
            status, missing = _get(
                base,
                "/api/v5/factors/quality-ratings/runs/999999",
            )
            self.assertEqual(status, 404)
            self.assertEqual(missing["code"], "RUN_NOT_FOUND")
        self.assertEqual(_all_table_snapshot(self.db), before)

        bad = self._new_case("schema15")
        conn = _open(bad)
        try:
            conn.execute(
                "DROP TRIGGER trg_factor_quality_rating_results_factor_scope"
            )
            conn.execute(
                "DROP TRIGGER trg_factor_quality_rating_results_failed_run_guard"
            )
            conn.execute(
                "DROP TRIGGER trg_factor_quality_rating_results_no_delete"
            )
            conn.execute(
                "DROP TRIGGER trg_factor_quality_rating_results_no_replace"
            )
            conn.execute(
                "DROP TRIGGER trg_factor_quality_rating_results_no_update"
            )
            conn.execute(
                "DROP TRIGGER trg_factor_quality_rating_results_parent"
            )
            conn.execute(
                "DROP TRIGGER trg_factor_quality_rating_runs_no_delete"
            )
            conn.execute(
                "DROP TRIGGER trg_factor_quality_rating_runs_no_replace"
            )
            conn.execute(
                "DROP TRIGGER trg_factor_quality_rating_runs_no_update"
            )
            conn.execute(
                "DROP TRIGGER trg_factor_quality_rating_runs_quality_version"
            )
            conn.execute("DROP TABLE factor_quality_rating_results")
            conn.execute("DROP TABLE factor_quality_rating_runs")
            conn.execute("PRAGMA user_version=15")
            conn.commit()
        finally:
            conn.close()
        with self.assertRaises(RatingSchemaUnavailableError) as caught:
            api.list_factor_quality_rating_runs(db=bad)
        self.assertEqual(caught.exception.status, 503)
        self.assertEqual(
            caught.exception.code,
            "RATING_SCHEMA_NOT_AVAILABLE",
        )
        with _running_server(bad) as base:
            status, payload = _get(
                base,
                "/api/v5/factors/quality-ratings",
            )
        self.assertEqual(status, 503)
        self.assertEqual(
            payload["code"],
            "RATING_SCHEMA_NOT_AVAILABLE",
        )
        conn = _open(bad)
        try:
            self.assertEqual(
                conn.execute("PRAGMA user_version").fetchone()[0],
                15,
            )
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            self.assertNotIn("factor_quality_rating_runs", tables)
            self.assertNotIn("factor_quality_rating_results", tables)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
