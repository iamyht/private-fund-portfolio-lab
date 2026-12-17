"""V2.1 Phase 1 strategy taxonomy constants.

The taxonomy is data, not a performance score.  Classification history stores
the taxonomy version used for each classification row.
"""

from __future__ import annotations

TAXONOMY_VERSION = "v2.1-strategy-taxonomy-1.0"

STRATEGY_TYPES: tuple[dict[str, object], ...] = (
    {
        "code": "QUANT_LONG",
        "name": "量化多头",
        "description": "量化选股、指数增强、多头",
        "sort_order": 1,
    },
    {
        "code": "MARKET_NEUTRAL",
        "name": "量化市场中性",
        "description": "股票多空、市场中性",
        "sort_order": 2,
    },
    {
        "code": "STAT_ARB",
        "name": "统计套利",
        "description": "配对、价差、统计套利",
        "sort_order": 3,
    },
    {
        "code": "CTA_TREND",
        "name": "CTA趋势",
        "description": "趋势跟踪、期货趋势",
        "sort_order": 4,
    },
    {
        "code": "CTA_MULTI",
        "name": "CTA复合",
        "description": "多信号、多品种 CTA",
        "sort_order": 5,
    },
    {
        "code": "OPTIONS",
        "name": "期权策略",
        "description": "波动率、期权套利及方向策略",
        "sort_order": 6,
    },
    {
        "code": "QUANT_ARB",
        "name": "量化套利",
        "description": "跨品种、跨期、基差套利",
        "sort_order": 7,
    },
    {
        "code": "MULTI_STRATEGY",
        "name": "多策略",
        "description": "多种量化策略组合",
        "sort_order": 8,
    },
    {
        "code": "QUANT_FIXED_INCOME",
        "name": "量化固收",
        "description": "固收量化和信用策略",
        "sort_order": 9,
    },
    {
        "code": "UNKNOWN",
        "name": "其他/未知",
        "description": "无法可靠识别，保留给人工审核",
        "sort_order": 10,
    },
)

STRATEGY_TYPE_CODES = tuple(str(item["code"]) for item in STRATEGY_TYPES)
STRATEGY_TYPE_LABELS = {
    str(item["code"]): str(item["name"]) for item in STRATEGY_TYPES
}
