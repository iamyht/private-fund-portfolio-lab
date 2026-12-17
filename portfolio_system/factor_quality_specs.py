"""Independent formula metadata for Phase 2B-3B factor verification.

These specs describe the five governed factor constructions and their raw
inputs.  They are intentionally separate from the factor builder so the
quality engine can recompute returns without calling the original build
functions.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class InputSpec:
    series_id: str
    sign: float
    allowed_return_types: tuple[str, ...]
    benchmark_instrument_id: str


@dataclass(frozen=True)
class FactorQualitySpec:
    factor_code: str
    formula: str
    catalog_return_basis: str
    factor_return_type: str
    inputs: tuple[InputSpec, ...]
    frequency: str = "weekly"
    return_unit: str = "decimal_ratio"


FACTOR_QUALITY_SPECS: dict[str, FactorQualitySpec] = {
    "MARKET": FactorQualitySpec(
        factor_code="MARKET",
        formula="F_market,t = R_t(WIND::H00985.CSI)",
        catalog_return_basis="TOTAL_RETURN_INDEX",
        factor_return_type="TOTAL_RETURN",
        inputs=(
            InputSpec(
                "WIND::H00985.CSI",
                1.0,
                ("TR",),
                "H00985.CSI::point",
            ),
        ),
    ),
    "BOND": FactorQualitySpec(
        factor_code="BOND",
        formula="F_bond,t = R_t(NEODATA::CBA00201.CS)",
        catalog_return_basis="TOTAL_RETURN_INDEX",
        factor_return_type="TOTAL_RETURN",
        inputs=(
            InputSpec(
                "NEODATA::CBA00201.CS",
                1.0,
                ("TR",),
                "CBA00201.CS::point",
            ),
        ),
    ),
    "SIZE": FactorQualitySpec(
        factor_code="SIZE",
        formula=(
            "F_size_proxy,t = R_t(WIND::H00852.SH) "
            "- R_t(WIND::H00985.CSI)"
        ),
        catalog_return_basis="LONG_SHORT_TOTAL_RETURN_PROXY",
        factor_return_type="TOTAL_RETURN_SPREAD_PROXY",
        inputs=(
            InputSpec(
                "WIND::H00852.SH",
                1.0,
                ("TR",),
                "H00852.SH::point",
            ),
            InputSpec(
                "WIND::H00985.CSI",
                -1.0,
                ("TR",),
                "H00985.CSI::point",
            ),
        ),
    ),
    "MICROCAP": FactorQualitySpec(
        factor_code="MICROCAP",
        formula=(
            "F_microcap_proxy,t = R_t(WIND::8841431.WI) "
            "- R_t(WIND::H00985.CSI)"
        ),
        catalog_return_basis="LONG_SHORT_TOTAL_RETURN_PROXY",
        factor_return_type="TOTAL_RETURN_SPREAD_PROXY",
        inputs=(
            InputSpec(
                "WIND::8841431.WI",
                1.0,
                ("TR_WIND_EQUAL",),
                "8841431.WI::point",
            ),
            InputSpec(
                "WIND::H00985.CSI",
                -1.0,
                ("TR",),
                "H00985.CSI::point",
            ),
        ),
    ),
    "LOW_VOL": FactorQualitySpec(
        factor_code="LOW_VOL",
        formula=(
            "F_low_vol_proxy,t = R_t(WIND::H20955.CSI) "
            "- R_t(WIND::H00985.CSI)"
        ),
        catalog_return_basis="LONG_SHORT_TOTAL_RETURN_PROXY",
        factor_return_type="TOTAL_RETURN_SPREAD_PROXY",
        inputs=(
            InputSpec(
                "WIND::H20955.CSI",
                1.0,
                ("TR",),
                "H20955.CSI::point",
            ),
            InputSpec(
                "WIND::H00985.CSI",
                -1.0,
                ("TR",),
                "H00985.CSI::point",
            ),
        ),
    ),
}


def factor_quality_spec(factor_code: str) -> FactorQualitySpec | None:
    return FACTOR_QUALITY_SPECS.get(factor_code)
