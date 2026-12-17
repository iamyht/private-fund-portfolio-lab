"""Regulated source registry for factor input data.

A source being locally available is not the same as being approved for formal
factor construction.  Only ``GOVERNED`` sources with ``allowed_for_formal=1``
may feed the official factor-return series.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from .integrate import OUT_DB

FACTOR_SOURCE_REGISTRY_VERSION = "v2.1-factor-sources-1.0"
FACTOR_SOURCE_STATUSES = (
    "GOVERNED",
    "CANDIDATE",
    "REFERENCE_ONLY",
    "REJECTED",
    "NOT_AVAILABLE",
)
FACTOR_SOURCE_STATUS_LABELS = {
    "GOVERNED": "已治理，可用于正式因子输入",
    "CANDIDATE": "候选来源，尚未完成治理",
    "REFERENCE_ONLY": "仅参考证据，不得直接用于正式因子",
    "REJECTED": "已拒绝",
    "NOT_AVAILABLE": "本地不可得",
}


FACTOR_SOURCES = (
    {
        "source_id": "portfolio_system.market_series",
        "name": "本系统已治理市场指数序列",
        "source_kind": "LOCAL_SQLITE",
        "location": "data/portfolio_system/private_fund_analysis.db#market_series",
        "status": "GOVERNED",
        "allowed_for_formal": 1,
        "return_basis": "逐系列 PR/TR，以 market_series_catalog 为准，不可跨口径合并",
        "publish_date_rule": "market_series_catalog.publish_date；缺失时降为 LOW 置信度，不进入正式因子",
        "availability_rule": "Phase 0.5 market_index_publish_date；交易日结束后按日期级可用",
        "license_notes": "由本地资产配置源导入；仅本地研究使用",
        "quality_notes": "已治理的 10 条独立市场指数；H00300 publish_date 缺失，不得作为正式因子输入；多数序列截至 2026-11-06",
        "evidence": {
            "series_count": 10,
            "availability_rank": "HIGH for series with publish_date",
            "caveats": [
                "H00300.CSI publish_date missing",
                "8841431.WI ends 2026-10-29",
                "latest governed factor inputs end 2026-11-06",
            ],
        },
    },
    {
        "source_id": "asset_allocation_db",
        "name": "大类资产组合源数据库",
        "source_kind": "LOCAL_EXTERNAL_SQLITE",
        "location": r"D:\mysw\大类资产组合\asset_allocation.db",
        "status": "CANDIDATE",
        "allowed_for_formal": 0,
        "return_basis": "42 条系列，PR/TR/商品/海外混合，需逐系列确认",
        "publish_date_rule": "series.publish_date 与 first_available_date；部分为空",
        "availability_rule": "尚未接入本系统统一适配层",
        "license_notes": "外部本地项目；仅作待治理来源",
        "quality_notes": "10 条已导入本系统；其余 32 条未导入；含 GAP/CONFLICTED/SOURCE_UNAVAILABLE 记录",
        "evidence": {
            "series_total": 42,
            "imported_into_market_series": 10,
            "unavailable_examples": [
                "GAP::MSCI_ACWI_NR",
                "GAP::BB_US_TREASURY_TR",
                "WIND::NH0100.NHF",
                "NEODATA::H11006.CSI (CONFLICTED)",
            ],
        },
    },
    {
        "source_id": "benchmark_indices_db",
        "name": "基准指数数据库",
        "source_kind": "LOCAL_EXTERNAL_SQLITE",
        "location": r"D:\mysw\基准指数数据库\data\benchmark_indices.db",
        "status": "CANDIDATE",
        "allowed_for_formal": 0,
        "return_basis": "按 index_instrument.return_type；多数宽基为 PR，部分为 TR",
        "publish_date_rule": "index_instrument.publish_date 部分缺失；估值序列无清晰发布日",
        "availability_rule": "尚未接入本系统统一适配层",
        "license_notes": "本地外部项目；含多来源归并，需确认可再分发边界",
        "quality_notes": "66 个指数对象、61 个有日线；279,977 条合并日线、480,955 条原始观测、2,735,864 条估值；2,052 条质量问题（critical 3）",
        "evidence": {
            "merged_daily_rows": 279977,
            "raw_daily_rows": 480955,
            "valuation_rows": 2735864,
            "quality_issues": 2052,
            "overlap_check": "H00985/H00852/H20955/CBA00201/H11001 与 market_series 重叠日收盘完全一致；8841431 在基准库多出 1999-2026 历史",
            "key_gaps": "399370/399371 为价格指数且 publish_date 缺失；不能直接作为严格总收益价值因子",
        },
    },
    {
        "source_id": "qeei_cache",
        "name": "量化超额环境监测临时缓存",
        "source_kind": "TEMP_CACHE",
        "location": r"C:\Users\YHT\AppData\Local\Temp\qeei-cache",
        "status": "REFERENCE_ONLY",
        "allowed_for_formal": 0,
        "return_basis": "申万行业/风格价格指数",
        "publish_date_rule": "文件名无发布日；不能确认历史 publish_date",
        "availability_rule": "临时抓取文件，未做统一可用时间治理",
        "license_notes": "外部项目根据公开接口抓取的临时文件；不作正式数据资产",
        "quality_notes": "43 个 sw-*.json：31 个行业、12 个风格；历史起点不一（1999-12-30、2014-02-21、2021-12-13）",
        "evidence": {
            "files": 43,
            "industry_files": 31,
            "style_files": 12,
            "earliest_start": "1999-12-30",
            "latest_end": "2026-12-10",
            "row_length_distribution": {"6507": 28, "3093": 11, "1199": 3, "3100": 1},
        },
    },
    {
        "source_id": "macro_dashboard_rates",
        "name": "宏观看板利率历史（10Y国债收益率）",
        "source_kind": "LOCAL_CSV",
        "location": r"D:\mysw\宏观经济看板\02_脚本与中间数据\history\csv\cn_10y_d.csv",
        "status": "REFERENCE_ONLY",
        "allowed_for_formal": 0,
        "return_basis": "收益率（%），不是现金回报序列",
        "publish_date_rule": "收益率日序列；未记录逐条发布时间",
        "availability_rule": "日度宏观序列，未接入因子时间适配层",
        "license_notes": "本地宏观研究导出；仅参考",
        "quality_notes": "5,486 行，2005-01-04 至 2026-12-11；10 年期收益率不能替代短端无风险回报",
        "evidence": {
            "rows": 5486,
            "first_date": "2005-01-04",
            "last_date": "2026-12-11",
            "limitation": "long-rate yield, not cash return",
        },
    },
    {
        "source_id": "cfets_public_repo",
        "name": "中国货币网公开回购利率数据",
        "source_kind": "PUBLIC_API",
        "location": (
            "https://www.chinamoney.com.cn/r/cms/www/chinamoney/data/"
            "currency/frr-chrt.csv; fdr-chrt.csv; prr-chrt.csv"
        ),
        "status": "REFERENCE_ONLY",
        "allowed_for_formal": 0,
        "return_basis": "定盘利率/质押式回购加权利率（%），不是可直接使用的回报序列",
        "publish_date_rule": "FR/FDR 定盘利率约 11:30 发布；DR 为日终行情；公开图表历史覆盖有限",
        "availability_rule": "尚未接入本系统时间适配层",
        "license_notes": "公开网站；使用前确认条款与再分发限制",
        "quality_notes": "FDR007 为定盘利率而非 DR007 加权；本地 FDR007 历史不完整；公开 DR 图表约 3 个月，不能用 FDR 冒充 DR007",
        "evidence": {
            "frr_csv_latest": "2026-12-17",
            "fdr_csv_coverage": "approximately 1 year",
            "prr_chart_rows": 62,
            "prr_chart_first": "2026-09-16",
            "warning": "FDR007 is a fixing rate, not the DR007 weighted average",
        },
    },
    {
        "source_id": "cfets_dr007_weighted_history",
        "name": "存款类机构质押式回购加权利率（DR001/DR007）历史",
        "source_kind": "LICENSED_OR_USER_PROVIDED",
        "location": None,
        "status": "NOT_AVAILABLE",
        "allowed_for_formal": 0,
        "return_basis": "利率（%）待导入，需转换为现金收益序列",
        "publish_date_rule": "需用户提供/授权数据说明，原则上日终 17:00 公布",
        "availability_rule": "待建立",
        "license_notes": "本地无可用完整历史；公开网站仅提供近 3 个月图表；需要授权的 DR001/DR007 历史或明确批准的替代口径",
        "quality_notes": "无完整可审计序列",
        "evidence": {
            "local_attempts": [
                "Stock Market Cockpit: FDR007 only; iFinD direct token expired",
                "ChinaMoney public DR chart: about 3 months",
                "Akshare: FR/FDR fixing rates only; no DR weighted history",
            ],
            "decision_needed": "用户提供 DR001/DR007 历史，或明确批准使用 FDR007/其他短端利率作为 CASH_RATE_PROXY",
        },
    },
)


def _connect(db: Path = OUT_DB) -> sqlite3.Connection:
    path = Path(db).resolve()
    conn = sqlite3.connect(
        path.as_uri() + "?mode=ro",
        uri=True,
        timeout=60,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=60000")
    return conn


def _json_load(value: Any, default: Any) -> Any:
    if value in (None, ""):
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return value


def list_factor_sources(
    status: str | None = None,
    source_kind: str | None = None,
    db: Path = OUT_DB,
) -> dict[str, Any]:
    status_text = str(status or "").strip().upper()
    if status_text and status_text not in FACTOR_SOURCE_STATUSES:
        raise ValueError(f"无效的数据源状态: {status}")
    kind_text = str(source_kind or "").strip().upper()
    clauses = []
    params: list[Any] = []
    if status_text:
        clauses.append("status=?")
        params.append(status_text)
    if kind_text:
        clauses.append("source_kind=?")
        params.append(kind_text)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    conn = _connect(db)
    try:
        rows = conn.execute(
            f"SELECT * FROM factor_data_sources {where} ORDER BY source_id",
            params,
        ).fetchall()
    finally:
        conn.close()
    payload = []
    for row in rows:
        item = dict(row)
        item["evidence"] = _json_load(
            item.pop("evidence_json", None), {}
        )
        item["status_label"] = FACTOR_SOURCE_STATUS_LABELS.get(
            item.get("status"), item.get("status")
        )
        item["allowed_for_formal"] = bool(item.get("allowed_for_formal"))
        payload.append(item)
    return {
        "api_version": "v5",
        "registry_version": FACTOR_SOURCE_REGISTRY_VERSION,
        "total": len(payload),
        "rows": payload,
    }


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(
        description="Show the factor input source registry."
    )
    parser.add_argument("--status", default="")
    parser.add_argument("--kind", default="")
    args = parser.parse_args()
    payload = list_factor_sources(
        status=args.status or None,
        source_kind=args.kind or None,
    )
    print(json.dumps(payload, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
