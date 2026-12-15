"""Versioned metric-definition catalog for the V2 research contract."""

from __future__ import annotations

from typing import Any

from .analytics import METRIC_VERSION
from .etf_portfolio import METRIC_VERSION as ETF_METRIC_VERSION


CATALOG_VERSION = "metric-catalog-v2.0.1"
CONSTRAINT_CATALOG_VERSION = "constraint-catalog-v2.0.1"

DEFINITIONS: tuple[dict[str, Any], ...] = (
    {
        "code": "cagr",
        "name": "CAGR / 几何年化收益",
        "category": "return",
        "unit": "ratio",
        "direction": "higher",
        "formula": "(ending wealth / starting wealth) ** (365.25 / actual calendar days) - 1",
        "frequency_policy": "always based on the common portfolio path or product NAV path",
        "warnings": ["Short histories can exaggerate CAGR."],
    },
    {
        "code": "annual_arithmetic_return",
        "name": "年化算术收益",
        "category": "return",
        "unit": "ratio",
        "direction": "higher",
        "formula": "mean(analysis-period return) * annualization_factor",
        "frequency_policy": "daily=252, weekly=52, monthly=12, irregular=observed density",
        "warnings": ["Not the same as geometric CAGR."],
    },
    {
        "code": "annual_vol",
        "name": "年化波动率",
        "category": "risk",
        "unit": "ratio",
        "direction": "lower",
        "formula": "sample_std(analysis-period return, ddof=1) * sqrt(annualization_factor)",
        "frequency_policy": "Return frequency and annualization factor must match.",
        "warnings": ["Smoothed or infrequently valued NAV can understate volatility."],
    },
    {
        "code": "sharpe",
        "name": "标准 Sharpe",
        "category": "risk_adjusted_return",
        "unit": "ratio",
        "direction": "higher",
        "formula": "(annual_arithmetic_return - risk_free_rate) / annual_vol",
        "frequency_policy": "Uses the same return frequency as annual_vol.",
        "warnings": ["Null when volatility is zero; inspect tails and smoothing."],
    },
    {
        "code": "max_drawdown",
        "name": "最大回撤 MDD",
        "category": "risk",
        "unit": "ratio",
        "direction": "closer_to_zero",
        "formula": "min(wealth / running_peak - 1)",
        "frequency_policy": "Computed on the wealth path at the analysis frequency.",
        "warnings": ["Unrecovered drawdowns are retained."],
    },
    {
        "code": "es95_loss",
        "name": "ES95 条件尾部损失",
        "category": "tail_risk",
        "unit": "positive_loss_ratio",
        "direction": "lower",
        "formula": "mean(losses >= empirical 95th-percentile loss)",
        "frequency_policy": "Computed on analysis-period returns.",
        "warnings": ["Must be compared with tail sample count; small samples are noisy."],
    },
    {
        "code": "es99_loss",
        "name": "ES99 条件尾部损失",
        "category": "tail_risk",
        "unit": "positive_loss_ratio",
        "direction": "lower",
        "formula": "mean(losses >= empirical 99th-percentile loss)",
        "frequency_policy": "Computed on analysis-period returns.",
        "warnings": ["Must be compared with tail sample count; small samples are noisy."],
    },
    {
        "code": "skew",
        "name": "收益偏度",
        "category": "distribution",
        "unit": "ratio",
        "direction": "contextual",
        "formula": "sample skewness of analysis-period returns",
        "frequency_policy": "Not annualized.",
        "warnings": ["Positive skew can also depend on a few extreme gains."],
    },
    {
        "code": "excess_kurtosis",
        "name": "超额峰度",
        "category": "distribution",
        "unit": "ratio",
        "direction": "lower",
        "formula": "sample excess kurtosis; normal distribution equals 0",
        "frequency_policy": "Not annualized.",
        "warnings": ["Read jointly with skew, ES95 and ES99."],
    },
    {
        "code": "cagr_ex_best_1",
        "name": "剔除最佳 1 期 CAGR",
        "category": "return_quality",
        "unit": "ratio",
        "direction": "higher",
        "formula": "CAGR after removing the single best analysis-period return",
        "frequency_policy": "Uses the same horizon and frequency as the source series.",
        "warnings": ["A large fall versus CAGR indicates dependence on a rare event."],
    },
    {
        "code": "volatility_tier",
        "name": "波动率层级",
        "category": "classification",
        "unit": "enum",
        "direction": "descriptive",
        "formula": "low <= 8%; mid <= 15%; high <= 25%; otherwise out_of_range",
        "frequency_policy": "Boundaries are versioned and must not be changed silently.",
        "warnings": ["Volatility is a statistical attribute, not a permanent portfolio role."],
    },
)

CONSTRAINTS: tuple[dict[str, Any], ...] = (
    {
        "code": "min_products",
        "scope": "equal_weight_subset_search",
        "unit": "count",
        "semantics": "Hard lower bound on selected products.",
    },
    {
        "code": "target_max_drawdown",
        "scope": "equal_weight_subset_search",
        "unit": "ratio",
        "semantics": "Hard upper bound on absolute portfolio max drawdown.",
    },
    {
        "code": "target_volatility",
        "scope": "equal_weight_subset_search",
        "unit": "ratio",
        "semantics": "Hard upper bound on portfolio annualized volatility.",
    },
    {
        "code": "target_return",
        "scope": "equal_weight_subset_search",
        "unit": "ratio",
        "semantics": "Research target, never a guaranteed return.",
    },
    {
        "code": "lookahead_safe",
        "scope": "historical_validation",
        "unit": "boolean",
        "semantics": "Any false field is forbidden in historical folds and execution decisions.",
    },
)


def metric_definition_catalog() -> dict[str, Any]:
    return {
        "catalog_version": CATALOG_VERSION,
        "constraint_catalog_version": CONSTRAINT_CATALOG_VERSION,
        "algorithm_versions": {
            "core_metrics": METRIC_VERSION,
            "etf_metrics": ETF_METRIC_VERSION,
            "equal_weight_search": "equal-weight-search-1.0",
            "candidate_pool": "candidate-pool-v1",
        },
        "volatility_boundaries": {
            "low_max": 0.08,
            "mid_max": 0.15,
            "high_max": 0.25,
        },
        "definitions": list(DEFINITIONS),
        "constraints": list(CONSTRAINTS),
        "policies": {
            "missing_data": "未披露不视为 0，不使用前向填充制造共同收益。",
            "frequency": "日频、周频、月频及不规则披露分别按声明年化因子处理。",
            "snapshots": "历史研究结果绑定数据、指标、预设和算法版本，不静默覆盖。",
            "portfolio_cagr": "必须从组合实际净值和再平衡路径计算，不能用产品 CAGR 加权替代。",
        },
    }
