"""Local fault-injection helpers for C3-2-2 rating persistence tests."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Callable


class FaultyConnection:
    """Delegate sqlite operations while optionally failing at one boundary."""

    def __init__(
        self,
        inner: sqlite3.Connection,
        *,
        commit: Callable[[sqlite3.Connection], Any] | None = None,
        rollback: Callable[[sqlite3.Connection], Any] | None = None,
        close: Callable[[sqlite3.Connection], Any] | None = None,
    ) -> None:
        self._inner = inner
        self._commit = commit
        self._rollback = rollback
        self._close = close

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def commit(self) -> Any:
        if self._commit is not None:
            return self._commit(self._inner)
        return self._inner.commit()

    def rollback(self) -> Any:
        if self._rollback is not None:
            return self._rollback(self._inner)
        return self._inner.rollback()

    def close(self) -> Any:
        if self._close is not None:
            return self._close(self._inner)
        return self._inner.close()


def rating_tables_snapshot(
    db: str | Path,
) -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]]]:
    """Return canonical rows of both rating tables for final-state checks."""

    conn = sqlite3.connect(str(db))
    try:
        runs = conn.execute(
            """
            SELECT * FROM factor_quality_rating_runs
            ORDER BY rating_run_id
            """
        ).fetchall()
        results = conn.execute(
            """
            SELECT * FROM factor_quality_rating_results
            ORDER BY rating_run_id, factor_id
            """
        ).fetchall()
        return runs, results
    finally:
        conn.close()


def insert_catalog_factor(db: str | Path, factor_code: str) -> None:
    """Clone an existing catalog row under a new code for drift tests."""

    conn = sqlite3.connect(str(db))
    try:
        columns = [
            row[1]
            for row in conn.execute("PRAGMA table_info(factor_catalog)")
        ]
        non_key_columns = [column for column in columns if column != "factor_code"]
        row = conn.execute(
            f"""
            SELECT {", ".join(non_key_columns)}
            FROM factor_catalog WHERE factor_code='MARKET'
            """
        ).fetchone()
        if row is None:
            raise AssertionError("MARKET catalog row missing")
        conn.execute(
            f"""
            INSERT INTO factor_catalog(
              factor_code, {", ".join(non_key_columns)}
            ) VALUES({",".join("?" for _ in range(len(columns)))})
            """,
            (str(factor_code), *tuple(row)),
        )
        conn.commit()
    finally:
        conn.close()
