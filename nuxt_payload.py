"""Nuxt3 __NUXT_DATA__ (devalue) 解析器。

私募排排网 dc.simuwang.com 的榜单页是 Nuxt3 SSR，页面内嵌的
<script id="__NUXT_DATA__"> 是一份扁平化的 devalue 数组：容器内整数是
对其它节点的引用，顶层数字才是字面量。本模块把引用还原为普通 Python 对象，
从而读取页面公开渲染出的基金分类与净值字段。

仅解析公开页面已渲染的 HTML，不调用任何加密接口、不绕过登录或认证。
"""
from __future__ import annotations

import json
import re

SENTINELS = {
    -1: None, -2: None, -3: float("nan"), -4: float("inf"),
    -5: float("-inf"), -6: -0.0,
}
SPECIAL = {
    "ShallowReactive", "Reactive", "Ref", "ShallowRef", "EmptyRef",
    "NotEmptyRef", "Date", "RegExp", "Set", "Map", "BigInt",
    "Promise", "Error", "NaN", "Infinity", "-Infinity", "undefined",
    "null", "Hole",
}
PAYLOAD_RE = re.compile(
    r'<script[^>]*id="__NUXT_DATA__"[^>]*>(.*?)</script>', re.S)


def hydrate(flat: list, idx: int, cache: dict):
    """把 devalue 扁平数组中的某个引用还原为对象。"""
    if isinstance(idx, bool):
        return idx
    if isinstance(idx, int) and idx < 0:
        return SENTINELS.get(idx)
    if idx in cache:
        return cache[idx]
    if not isinstance(idx, int) or idx >= len(flat):
        return idx
    value = flat[idx]
    if not isinstance(value, (list, dict)):
        cache[idx] = value
        return value
    if isinstance(value, list):
        if value and isinstance(value[0], str) and value[0] in SPECIAL:
            tag = value[0]
            if tag in ("ShallowReactive", "Reactive", "Ref", "ShallowRef",
                       "EmptyRef", "NotEmptyRef", "Date"):
                out = hydrate(flat, value[1], cache)
            else:
                out = {"__type__": tag,
                       "value": [hydrate(flat, v, cache) for v in value[1:]]}
            cache[idx] = out
            return out
        arr = []
        cache[idx] = arr
        for item in value:
            arr.append(hydrate(flat, item, cache))
        return arr
    obj = {}
    cache[idx] = obj
    for key, ref in value.items():
        obj[key] = hydrate(flat, ref, cache)
    return obj


def parse_html(html: str) -> dict:
    """从 SSR HTML 还原根对象；无载荷时返回空 dict。"""
    m = PAYLOAD_RE.search(html)
    if not m:
        return {}
    flat = json.loads(m.group(1))
    return hydrate(flat, 0, {})


def walk(node, out=None):
    """收集所有 dict 节点（用于不依赖字段路径地提取基金记录）。"""
    if out is None:
        out = []
    if isinstance(node, dict):
        out.append(node)
        for value in node.values():
            walk(value, out)
    elif isinstance(node, list):
        for value in node:
            walk(value, out)
    return out


def extract_funds(root: dict) -> list[dict]:
    """提取基金记录：必须同时有 fund_id 和分类或净值字段。"""
    return [d for d in walk(root)
            if "fund_id" in d and ("strategy" in d or "first_strategy" in d or "nav" in d)]


def extract_paging(root: dict) -> dict:
    """提取榜单分页信息（total / pages / price_date）。"""
    candidates = [
        d for d in walk(root)
        if "pages" in d and "total" in d and isinstance(d.get("list"), list)
    ]
    if not candidates:
        return {}
    # 推荐位等空列表也带 total/pages=0；必须选真正装有基金记录的榜单对象。
    d = max(
        candidates,
        key=lambda item: (
            len(item.get("list") or []),
            int(item.get("total") or 0),
        ),
    )
    return {"total": d.get("total"), "pages": d.get("pages"),
            "price_date": d.get("price_date", "")}


def extract_categories(root: dict) -> list[dict]:
    """提取页面里公开的分类枚举（策略名 / 类型名）。"""
    out = []
    for d in walk(root):
        if "strategy_str" in d and "strategy" in d:
            out.append({"level": "公募一级", "code": d.get("strategy"),
                        "name": d.get("strategy_str")})
        elif "strategy_name" in d and "strategy_id" in d:
            out.append({"level": "私募细分策略", "code": d.get("strategy_id"),
                        "name": d.get("strategy_name"), "count": d.get("total")})
    return out
