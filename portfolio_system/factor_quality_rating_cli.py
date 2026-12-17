"""Explicit management CLI for C3-2 factor quality rating runs.

This is a thin command/control layer.  It validates and presents operator
input/output, then delegates every rating write to the already accepted
``create_factor_quality_rating_run`` service.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from typing import Any, Sequence

from .factor_quality_rating import (
    RATING_RULE_VERSION,
    RatingRequestError,
)
from .factor_quality_rating_store import (
    RatingRunError,
    create_factor_quality_rating_run,
)


EXIT_SUCCESS = 0
EXIT_USAGE = 2
EXIT_REQUEST_REJECTED = 3
EXIT_RUN_FAILED = 4
EXIT_INFRASTRUCTURE = 5


def _iso_date(value: str) -> str:
    try:
        date.fromisoformat(str(value))
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"invalid date (expected YYYY-MM-DD): {value}"
        ) from exc
    return str(value)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m portfolio_system.factor_quality_rating_cli",
        description=(
            "Explicitly trigger one persisted C3-2 rating run. "
            "Every invocation is a separate append-only run; this command "
            "never retries, deduplicates, or migrates schemas."
        ),
    )
    parser.add_argument(
        "--run",
        action="store_true",
        help="Explicitly trigger the rating run.",
    )
    parser.add_argument(
        "--quality-run-id",
        type=int,
        required=True,
        help="Existing factor quality run ID.",
    )
    parser.add_argument(
        "--as-of",
        type=_iso_date,
        required=True,
        help="Rating as-of date (YYYY-MM-DD); must match the quality run.",
    )
    parser.add_argument(
        "--rating-rule-version",
        default=RATING_RULE_VERSION,
        help="Rating rule version to use.",
    )
    parser.add_argument(
        "--db",
        default=None,
        help="Optional SQLite database path; defaults to the configured output DB.",
    )
    parser.add_argument(
        "--rules-path",
        default=None,
        help="Optional explicit rating-rules file path.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable output.",
    )
    return parser


def _compact_json(payload: Any) -> str:
    return json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )


def _success_payload(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "ok": True,
        "rating_run_id": payload.get("rating_run_id"),
        "quality_run_id": payload.get("quality_run_id"),
        "as_of_date": payload.get("as_of_date"),
        "run_status": payload.get("run_status"),
        "result_count": len(payload.get("results") or []),
        "input_digest": payload.get("input_digest"),
        "rating_rule_version": payload.get("rating_rule_version"),
        "error_summary": payload.get("error_summary"),
    }


def _print_success(args: argparse.Namespace, payload: dict[str, Any]) -> int:
    summary = _success_payload(payload)
    if args.json:
        print(_compact_json(summary))
    else:
        print(
            "RATING_RUN",
            summary["rating_run_id"],
            "QUALITY_RUN",
            summary["quality_run_id"],
            "AS_OF",
            summary["as_of_date"],
            "STATUS",
            summary["run_status"],
            "RESULTS",
            summary["result_count"],
        )
    return EXIT_SUCCESS


def _error_payload(
    error_type: str,
    message: str,
    *,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "ok": False,
        "error_type": error_type,
        "error": message,
    }
    if details:
        payload.update(details)
    return payload


def _print_error(
    args: argparse.Namespace | None,
    payload: dict[str, Any],
) -> None:
    if args is not None and args.json:
        print(_compact_json(payload), file=sys.stderr)
        return
    for key in (
        "error_type",
        "failure_type",
        "rating_run_id",
        "audit_attempted",
        "audit_outcome",
        "attempted_rating_run_id",
        "error",
        "cause",
        "rollback_error",
        "close_error",
        "audit_error",
        "commit_verification_error",
        "code",
    ):
        if key in payload and payload[key] is not None:
            print(f"{key.upper()}={payload[key]}", file=sys.stderr)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.run:
        parser.error(
            "--run is required; this command never writes by default"
        )
    runtime_args: dict[str, Any] = {
        "rating_rule_version": args.rating_rule_version,
    }
    if args.db is not None:
        runtime_args["db"] = args.db
    if args.rules_path is not None:
        runtime_args["rules_path"] = args.rules_path
    try:
        payload = create_factor_quality_rating_run(
            args.quality_run_id,
            args.as_of,
            **runtime_args,
        )
    except RatingRequestError as exc:
        error = _error_payload(
            "RatingRequestError",
            str(exc),
            details={
                "code": getattr(exc, "code", "RATING_REQUEST_ERROR"),
                "details": getattr(exc, "details", {}),
            },
        )
        _print_error(args, error)
        return EXIT_REQUEST_REJECTED
    except RatingRunError as exc:
        error = {
            "ok": False,
            "error_type": "RatingRunError",
            **exc.to_dict(),
        }
        _print_error(args, error)
        return EXIT_RUN_FAILED
    except Exception as exc:  # noqa: BLE001 - explicit CLI boundary
        error = _error_payload(
            type(exc).__name__,
            str(exc),
        )
        _print_error(args, error)
        return EXIT_INFRASTRUCTURE
    return _print_success(args, payload)


if __name__ == "__main__":
    raise SystemExit(main())
