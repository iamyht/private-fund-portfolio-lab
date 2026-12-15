"""Read-only Phase 0 audit for the V2 architecture refactor."""

from __future__ import annotations

import argparse
import ast
import json
import re
import sqlite3
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .integrate import OUT_DB, PRESERVED_EXTENSION_TABLES


ROUTE_PATTERN = re.compile(r'["\'](/api/[^"\']+)["\']')

COMPATIBILITY_MAP = [
    ("unified_universe.py", "Identity Catalog / Application"),
    ("instrument_catalog", "Unified Catalog"),
    ("instrument_metric_snapshot", "Metric Snapshots"),
    ("screening_engine.py", "Screening Engine"),
    ("candidate_pool.py", "Candidate Pool Engine"),
    ("equal_weight_search.py", "Equal-weight Baseline Search"),
    ("etf_data.py / etf_portfolio.py", "ETF Adapter / Analytics"),
    ("walk_forward.py", "Validation Engine"),
    ("analytics.py", "Shared Returns / Risk / Portfolio Analytics"),
    ("static/index.html", "Presentation"),
]


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _git(root: Path, *args: str) -> str | None:
    try:
        output = subprocess.run(
            ["git", *args],
            cwd=root,
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return output.stdout.strip()


def _module_inventory(package: Path) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    modules: list[dict[str, Any]] = []
    edges: list[dict[str, str]] = []
    for path in sorted(package.glob("*.py")):
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text)
        imports: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                if node.level and node.module:
                    imports.add(node.module.split(".", 1)[0])
                elif node.module and node.module.startswith("portfolio_system."):
                    imports.add(node.module.split(".", 2)[1])
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("portfolio_system."):
                        imports.add(alias.name.split(".", 2)[1])
        imports.discard(path.stem)
        modules.append(
            {
                "module": path.stem,
                "path": str(path),
                "lines": len(text.splitlines()),
                "size_bytes": path.stat().st_size,
                "imports": sorted(imports),
            }
        )
        edges.extend(
            {"from": path.stem, "to": dependency}
            for dependency in sorted(imports)
        )
    return modules, edges


def _route_inventory(server_path: Path) -> list[str]:
    if not server_path.exists():
        return []
    text = server_path.read_text(encoding="utf-8")
    return sorted(set(ROUTE_PATTERN.findall(text)))


def _database_inventory(db: Path) -> dict[str, Any]:
    if not db.exists():
        return {"exists": False, "path": str(db)}
    size = db.stat().st_size
    modified = datetime.fromtimestamp(db.stat().st_mtime).astimezone().isoformat(
        timespec="seconds"
    )
    uri = db.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=30)
    try:
        tables = [
            row[0]
            for row in conn.execute(
                """
                SELECT name FROM sqlite_master
                WHERE type='table' AND name NOT LIKE 'sqlite_%'
                ORDER BY name
                """
            )
        ]
        counts = {
            table: conn.execute(
                f'SELECT COUNT(*) FROM "{table}"'
            ).fetchone()[0]
            for table in tables
        }
        schema_version = (
            conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
            if "schema_version" in tables
            else None
        )
        user_version = conn.execute("PRAGMA user_version").fetchone()[0]
        indexes = conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='index'"
        ).fetchone()[0]
    finally:
        conn.close()
    return {
        "exists": True,
        "path": str(db),
        "size_bytes": size,
        "modified_at": modified,
        "schema_version": schema_version,
        "user_version": user_version,
        "index_count": indexes,
        "table_count": len(tables),
        "counts": counts,
    }


def audit_project(
    root: Path,
    db: Path = OUT_DB,
) -> dict[str, Any]:
    root = root.resolve()
    package = root / "portfolio_system"
    modules, edges = _module_inventory(package)
    routes = _route_inventory(package / "server.py")
    database = _database_inventory(Path(db))
    counts = database.get("counts", {})
    risks: list[dict[str, Any]] = []
    for key, label in (
        ("instrument_catalog", "V1.2 统一产品目录"),
        ("candidate_pool_items", "V1.3 候选池成员"),
        ("equal_weight_searches", "V1.4 等权搜索"),
        ("etf_price_daily", "ETF 价格序列"),
    ):
        if counts.get(key) == 0:
            risks.append(
                {
                    "severity": "critical",
                    "code": f"EMPTY_{key.upper()}",
                    "message": f"{label}表为空，需核验是否由全量重建导致",
                }
            )
    missing_tables = sorted(
        {
            "instrument_catalog",
            "candidate_pool_items",
            "equal_weight_searches",
            "etf_price_daily",
        }
        - set(PRESERVED_EXTENSION_TABLES)
    )
    if missing_tables:
        risks.append(
            {
                "severity": "high",
                "code": "REBUILD_WOULD_DROP_EXTENSIONS",
                "message": "全量重建保留清单漏表：" + ", ".join(missing_tables),
            }
        )
    status = _git(root, "status", "--short")
    return {
        "audit_version": "v2-phase0-1",
        "generated_at": _now(),
        "repository": {
            "root": str(root),
            "branch": _git(root, "branch", "--show-current"),
            "commit": _git(root, "rev-parse", "HEAD"),
            "dirty_files": [
                line.strip()
                for line in (status or "").splitlines()
                if line.strip()
            ],
        },
        "modules": modules,
        "dependency_edges": edges,
        "api_routes": routes,
        "database": database,
        "preserved_extension_tables": list(PRESERVED_EXTENSION_TABLES),
        "compatibility_map": [
            {"existing": existing, "target": target}
            for existing, target in COMPATIBILITY_MAP
        ],
        "risks": risks,
    }


def render_markdown(audit: dict[str, Any]) -> str:
    repo = audit["repository"]
    db = audit["database"]
    counts = db.get("counts", {})
    lines = [
        "# V2.0 Phase 0 现状审计（自动生成）",
        "",
        f"- 生成时间：{audit['generated_at']}",
        f"- 分支：{repo.get('branch') or '—'}",
        f"- Commit：{repo.get('commit') or '—'}",
        f"- 模块数：{len(audit['modules'])}",
        f"- API 路径字面量：{len(audit['api_routes'])}",
        f"- 数据库：{db.get('path', '—')}",
        f"- Schema：{db.get('schema_version') or '—'}",
        "",
        "## 关键表状态",
        "",
        "| 表 | 行数 |",
        "|---|---:|",
    ]
    for table in (
        "products",
        "product_metrics",
        "nav_history",
        "instrument_catalog",
        "instrument_metric_snapshot",
        "candidate_pool_runs",
        "candidate_pool_items",
        "equal_weight_searches",
        "etf_catalog",
        "etf_price_daily",
        "etf_metric_snapshot",
    ):
        lines.append(f"| `{table}` | {counts.get(table, 0):,} |")
    lines.extend(["", "## 审计风险", ""])
    if audit["risks"]:
        lines.extend(
            f"- **{item['severity']}** `{item['code']}`：{item['message']}"
            for item in audit["risks"]
        )
    else:
        lines.append("- 未发现阻断级风险。")
    lines.extend(
        [
            "",
            "## 兼容性映射",
            "",
            "| 现有资产 | 目标模块 |",
            "|---|---|",
        ]
    )
    lines.extend(
        f"| `{item['existing']}` | {item['target']} |"
        for item in audit["compatibility_map"]
    )
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(
        description="V2.0 Phase 0 read-only repository/database audit"
    )
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent)
    parser.add_argument("--db", type=Path, default=OUT_DB)
    parser.add_argument("--json-output", type=Path)
    parser.add_argument("--markdown-output", type=Path)
    args = parser.parse_args()
    result = audit_project(args.root, args.db)
    if args.json_output:
        args.json_output.parent.mkdir(parents=True, exist_ok=True)
        args.json_output.write_text(
            json.dumps(result, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    if args.markdown_output:
        args.markdown_output.parent.mkdir(parents=True, exist_ok=True)
        args.markdown_output.write_text(
            render_markdown(result),
            encoding="utf-8",
        )
    print(
        json.dumps(
            {
                "modules": len(result["modules"]),
                "api_routes": len(result["api_routes"]),
                "schema_version": result["database"].get("schema_version"),
                "risks": result["risks"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
