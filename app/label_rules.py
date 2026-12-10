#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
特色筛选规则解释器：把排排网前端 tags 文本翻译为 SQLite 条件。

规则原文示例（来自 filters.json）
    "成立年限满5年" / "近3年收益同类前25%" / "近5年最大回撤不超过50%"
    "近3年夏普比率大于1" / "近3年胜率大于70%" / "近3年最大回撤修复天数低于30天"
    "基金规模不超过30亿" / "2022年度收益正收益"

设计原则
--------
1. 只解释能落到已有字段的规则；解释不了的返回 supported=False 并附原因，
   由调用方在界面上明示，绝不静默忽略（否则"筛选结果"会失真）。
2. 排名类字段在库里是 "排名/总数" 文本，用 SQL 现算分位数。
3. 百分比阈值统一按小数处理（0.5 表示 50%）。若实测回包为百分数口径，
   只需把 filters.json 里 metric_unit 改为 "percent"，此处自动换算。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field


@dataclass
class RuleResult:
    clauses: list[str] = field(default_factory=list)
    params: list[object] = field(default_factory=list)
    supported: bool = True
    reason: str = ""


def _pct(v: str, unit: str) -> float:
    x = float(v)
    return x if unit == "percent" else x / 100.0


def _rank_pct(col: str, pct: str, unit: str) -> tuple[str, list]:
    """把 "排名/总数" 文本列换算成百分位并与阈值比较。"""
    thr = float(pct)
    expr = (
        f'CAST(substr({col}, 1, instr({col}, "/") - 1) AS REAL)'
        f' / CAST(substr({col}, instr({col}, "/") + 1) AS REAL) * 100'
    )
    return f"({col} LIKE '%/%' AND {expr} <= ?)", [thr]


def _mx(col: str) -> str:
    """指标列统一加 mx. 前缀：名录与指标表 join 后，裸列名会 ambiguous。"""
    return f'mx."{col}"'


def translate(tag: str, unit: str = "decimal", has_col=None) -> RuleResult:
    """把一条规则文本翻译为 SQL 片段。

    has_col(col) -> bool 用于确认指标列是否真实存在；缺列时该规则标记为不可执行，
    避免拼出引用不存在列的 SQL（那会直接报 no such column 而不是少筛一部分）。
    """
    if has_col is None:
        has_col = lambda _c: True  # noqa: E731
    t = tag.strip()

    def need(col: str) -> RuleResult | None:
        return None if has_col(col) else RuleResult(
            supported=False, reason=f"缺字段 {col}（指标未入库）")

    m = re.fullmatch(r"成立年限满(\d+)年", t)
    if m:
        return RuleResult(["f.inception_date IS NOT NULL",
                           f"date(f.inception_date) <= date('now', '-{int(m.group(1))} years')"])

    m = re.fullmatch(r"近(\d)年收益同类前(\d+)%", t)
    if m:
        col = f"ret_{m.group(1)}y_rank"
        if (bad := need(col)): return bad
        sql, ps = _rank_pct(_mx(col), m.group(2), unit)
        return RuleResult([f'"{col}" IS NOT NULL', sql], ps)

    m = re.fullmatch(r"近(\d+)月收益同类前(\d+)%", t)
    if m:
        col = f"ret_{m.group(1)}m_rank"
        if (bad := need(col)): return bad
        sql, ps = _rank_pct(_mx(col), m.group(2), unit)
        return RuleResult([f'"{col}" IS NOT NULL', sql], ps)

    m = re.fullmatch(r"今年来收益同类前(\d+)%", t)
    if m:
        col = "ret_ytd_rank"
        if (bad := need(col)): return bad
        sql, ps = _rank_pct(_mx(col), m.group(1), unit)
        return RuleResult([f'"{col}" IS NOT NULL', sql], ps)

    m = re.fullmatch(r"近(\d)年最大回撤不超过(\d+)%", t)
    if m:
        col = f"maxdrawdown_{m.group(1)}y"
        if (bad := need(col)): return bad
        return RuleResult([f'{_mx(col)} IS NOT NULL', f'{_mx(col)} <= ?'],
                          [_pct(m.group(2), unit)])

    m = re.fullmatch(r"成立来最大回撤不超过(\d+)%", t)
    if m:
        col = "maxdrawdown_incep"
        if (bad := need(col)): return bad
        return RuleResult([f'{_mx(col)} IS NOT NULL', f'{_mx(col)} <= ?'],
                          [_pct(m.group(1), unit)])

    m = re.fullmatch(r"近(\d)年年化波动率不超过(\d+)%", t)
    if m:
        col = f"stddev_{m.group(1)}y"
        if (bad := need(col)): return bad
        return RuleResult([f'{_mx(col)} IS NOT NULL', f'{_mx(col)} <= ?'],
                          [_pct(m.group(2), unit)])

    m = re.fullmatch(r"近(\d)年夏普比率大于([\d.]+)", t)
    if m:
        col = f"sharperatio_{m.group(1)}y"
        if (bad := need(col)): return bad
        return RuleResult([f'{_mx(col)} IS NOT NULL', f'{_mx(col)} > ?'], [float(m.group(2))])

    m = re.fullmatch(r"近(\d)年胜率大于(\d+)%", t)
    if m:
        col = f"winrate_{m.group(1)}y"
        if (bad := need(col)): return bad
        return RuleResult([f'{_mx(col)} IS NOT NULL', f'{_mx(col)} > ?'],
                          [_pct(m.group(2), unit)])

    m = re.fullmatch(r"近(\d)年最大回撤修复天数低于(\d+)天", t)
    if m:
        col = f"maxdrawdown_recoverydays_{m.group(1)}y"
        if (bad := need(col)): return bad
        return RuleResult([f'{_mx(col)} IS NOT NULL', f'{_mx(col)} < ?'], [float(m.group(2))])

    m = re.fullmatch(r"成立来最大回撤修复天数低于(\d+)天", t)
    if m:
        col = "maxdrawdown_recoverydays_incep"
        if (bad := need(col)): return bad
        return RuleResult([f'{_mx(col)} IS NOT NULL', f'{_mx(col)} < ?'], [float(m.group(1))])

    m = re.fullmatch(r"基金规模不超过(\d+)亿", t)
    if m:
        # fund_asset_size 单位为万元
        if (bad := need("fund_asset_size")): return bad
        return RuleResult(["f.fund_asset_size IS NOT NULL", "CAST(f.fund_asset_size AS REAL) <= ?"],
                          [float(m.group(1)) * 10000])

    if re.fullmatch(r"\d{4}年度收益正收益", t):
        return RuleResult(supported=False, reason="需要逐年度收益明细，当前字段契约未提供可直接比较的年度列")

    if "基金经理从业年限" in t:
        return RuleResult(supported=False, reason="需要基金经理履历字段，当前本地库未收录")

    return RuleResult(supported=False, reason="规则文本未匹配已知模式")


def translate_label(label: dict, unit: str = "decimal", has_col=None) -> dict:
    """整条特色筛选：所有规则取交集。"""
    clauses: list[str] = []
    params: list[object] = []
    unsupported: list[str] = []
    for tag in label.get("tags", []):
        r = translate(tag, unit, has_col)
        if r.supported:
            clauses.extend(r.clauses)
            params.extend(r.params)
        else:
            unsupported.append(f"{tag}（{r.reason}）")
    return {
        "label": label.get("label"),
        "value": label.get("value"),
        "sql": clauses,
        "params": params,
        "unsupported": unsupported,
    }
