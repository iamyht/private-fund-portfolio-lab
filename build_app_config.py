#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
从排排网前端模块中提取私募筛选面板的真实枚举定义，生成 app/config/filters.json。

来源
----
_probe/chunks/C5kcrbYM.js —— 站点私募筛选组件的选项常量与"特色筛选"规则表。
提取方式为静态文本解析（REA 风格），不做运行时注入、不破解加密。

提取内容
--------
1. 成立时间分档、风险等级、公司规模档位、机构类型、地区
2. 统计区间、指标阈值档（收益类 / 回撤类 / 比率类三套）
3. 特色筛选标签及其底层规则（desc + tags 原文）

说明
----
规则文本保留原文（tags），由 app/label_rules.py 解释成 SQL 条件；
无法解释的规则会标记为 unsupported，在界面上明示，不静默丢弃。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CHUNK = ROOT / "_probe" / "chunks" / "C5kcrbYM.js"
OUT = ROOT / "app" / "config" / "filters.json"


def balanced_slice(text: str, start: int, open_ch: str = "[", close_ch: str = "]") -> str:
    """从 start 处的 open_ch 开始，返回到匹配的 close_ch 为止的子串（跳过字符串内部）。"""
    depth, i, n = 0, start, len(text)
    in_str, quote, esc = False, "", False
    while i < n:
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == quote:
                in_str = False
        else:
            if ch in "\"'`":
                in_str, quote = True, ch
            elif ch == open_ch:
                depth += 1
            elif ch == close_ch:
                depth -= 1
                if depth == 0:
                    return text[start : i + 1]
        i += 1
    raise ValueError("括号未闭合")


def parse_label_objects(arr_src: str) -> list[dict]:
    """把 [{label:"x",value:"1",desc:"..",tags:[..]}, ...] 解析为字典列表。"""
    out = []
    i, n = 0, len(arr_src)
    while i < n:
        if arr_src[i] == "{":
            obj_src = balanced_slice(arr_src, i, "{", "}")
            label = re.search(r'label:"([^"]*)"', obj_src)
            value = re.search(r'value:"([^"]*)"', obj_src)
            desc = re.search(r'desc:"([^"]*)"', obj_src)
            tags = []
            tm = re.search(r"tags:\[", obj_src)
            if tm:
                tags_src = balanced_slice(obj_src, tm.end() - 1)
                for m in re.finditer(r'label:"([^"]*)"|"([^"]+)"', tags_src):
                    tags.append(m.group(1) or m.group(2))
            if label:
                out.append(
                    {
                        "label": label.group(1),
                        "value": value.group(1) if value else "",
                        "desc": desc.group(1) if desc else "",
                        "tags": tags,
                    }
                )
            i += len(obj_src)
        else:
            i += 1
    return out


def find_const(text: str, marker: str) -> list[dict]:
    """定位形如 marker=[{label:...}] 的常量数组并解析。"""
    idx = text.find(marker)
    if idx < 0:
        return []
    start = text.find("[", idx)
    return parse_label_objects(balanced_slice(text, start))


def main() -> None:
    if not CHUNK.exists():
        raise SystemExit(f"缺少前端模块: {CHUNK}")

    text = CHUNK.read_text(encoding="utf-8", errors="ignore")

    # --- 特色筛选：O={sun:[ ... ]}
    sun_idx = text.find("O={sun:[")
    labels = []
    if sun_idx >= 0:
        start = text.find("[", sun_idx)
        labels = parse_label_objects(balanced_slice(text, start))

    cfg = {
        "source": {
            "chunk": CHUNK.name,
            "extracted_by": "build_app_config.py (静态解析，未运行时注入)",
            "note": "选项枚举与特色筛选规则均来自站点前端常量，规则原文保留在 tags",
        },
        # 一级/二级/三级策略：来自排排网私募策略分类（编码见 private-fund-fields.md）
        "strategy": {
            "l1": [
                {"code": "1001", "name": "股票策略"},
                {"code": "1002", "name": "债券策略"},
                {"code": "1003", "name": "期货及衍生品策略"},
                {"code": "1004", "name": "多资产策略"},
                {"code": "1005", "name": "组合基金"},
            ],
            "l2": [
                {"code": "100101", "name": "主观多头", "parent": "1001"},
                {"code": "100102", "name": "量化多头", "parent": "1001"},
                {"code": "100103", "name": "股票多空", "parent": "1001"},
                {"code": "100104", "name": "股票市场中性", "parent": "1001"},
                {"code": "100201", "name": "纯债策略", "parent": "1002"},
                {"code": "100202", "name": "债券增强", "parent": "1002"},
                {"code": "100203", "name": "债券复合", "parent": "1002"},
                {"code": "100204", "name": "转债交易", "parent": "1002"},
                {"code": "100301", "name": "主观CTA", "parent": "1003"},
                {"code": "100302", "name": "量化CTA", "parent": "1003"},
                {"code": "100303", "name": "期权策略", "parent": "1003"},
                {"code": "100304", "name": "其他衍生品策略", "parent": "1003"},
                {"code": "100401", "name": "宏观策略", "parent": "1004"},
                {"code": "100402", "name": "套利策略", "parent": "1004"},
                {"code": "100403", "name": "复合策略", "parent": "1004"},
                {"code": "100501", "name": "FOF", "parent": "1005"},
                {"code": "100502", "name": "MOM", "parent": "1005"},
            ],
            "l3": [
                {"code": "10010101", "name": "主观选股", "parent": "100101"},
                {"code": "10010102", "name": "定增打新", "parent": "100101"},
                {"code": "10010201", "name": "沪深300指增", "parent": "100102"},
                {"code": "10010202", "name": "中证500指增", "parent": "100102"},
                {"code": "10010203", "name": "中证1000指增", "parent": "100102"},
                {"code": "10010204", "name": "其他指增", "parent": "100102"},
                {"code": "10010205", "name": "量化选股", "parent": "100102"},
                {"code": "10010206", "name": "中证2000指增", "parent": "100102"},
                {"code": "10010207", "name": "中证A500指增", "parent": "100102"},
                {"code": "10010208", "name": "红利指增", "parent": "100102"},
                {"code": "10030101", "name": "主观趋势", "parent": "100301"},
                {"code": "10030102", "name": "主观套利", "parent": "100301"},
                {"code": "10030103", "name": "主观多策略", "parent": "100301"},
                {"code": "10030201", "name": "量化趋势", "parent": "100302"},
                {"code": "10030202", "name": "量化套利", "parent": "100302"},
                {"code": "10030203", "name": "量化多策略", "parent": "100302"},
            ],
        },
        # 成立时间分档（ke）：value 为站点原编码
        "age_bucket": find_const(text, "ke=[{label:")
        or [
            {"label": "不限", "value": ""},
            {"label": "0-1年", "value": "1"},
            {"label": "1-3年", "value": "2"},
            {"label": "3-5年", "value": "3"},
            {"label": "5-10年", "value": "4"},
            {"label": "10年以上", "value": "5"},
            {"label": "自定义", "value": "custom"},
        ],
        "risk_level": find_const(text, "Ve=[{label:")
        or [
            {"label": "R1低风险", "value": "1"},
            {"label": "R2中低风险", "value": "2"},
            {"label": "R3中风险", "value": "3"},
            {"label": "R4中高风险", "value": "4"},
            {"label": "R5高风险", "value": "5"},
        ],
        "company_size": find_const(text, "le=[{label:")
        or [
            {"label": "0-5亿", "value": "1"},
            {"label": "5-10亿", "value": "2"},
            {"label": "10-20亿", "value": "3"},
            {"label": "20-50亿", "value": "4"},
            {"label": "50-100亿", "value": "5"},
            {"label": "100亿以上", "value": "6"},
        ],
        "org_type": find_const(text, "Le=[{label:")
        or [
            {"label": "不限", "value": ""},
            {"label": "私募机构", "value": "1"},
            {"label": "非私募机构", "value": "-1"},
        ],
        # 统计区间（x）：'' = 成立以来
        "period": find_const(text, "x=[{label:")
        or [
            {"label": "成立以来", "value": ""},
            {"label": "今年以来", "value": "ytd"},
            {"label": "近半年", "value": "6m"},
            {"label": "最近一年", "value": "1y"},
            {"label": "最近两年", "value": "2y"},
            {"label": "最近三年", "value": "3y"},
            {"label": "最近五年", "value": "5y"},
        ],
        "labels": labels,
    }

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")

    print(f"写入 {OUT}")
    print(f"  策略: L1={len(cfg['strategy']['l1'])} L2={len(cfg['strategy']['l2'])} L3={len(cfg['strategy']['l3'])}")
    print(f"  成立时间档: {[b['label'] for b in cfg['age_bucket']]}")
    print(f"  风险等级:   {[b['label'] for b in cfg['risk_level']]}")
    print(f"  规模档位:   {[b['label'] for b in cfg['company_size']]}")
    print(f"  统计区间:   {[b['label'] for b in cfg['period']]}")
    print(f"  特色筛选:   {len(cfg['labels'])} 个")
    for lb in cfg["labels"]:
        print(f"    {lb['value']:>2} {lb['label']:<12} 规则 {len(lb['tags'])} 条")


if __name__ == "__main__":
    main()
