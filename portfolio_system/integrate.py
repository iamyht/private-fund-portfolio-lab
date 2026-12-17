#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Build one conservative, source-aware private-fund database."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import time
import unicodedata
from pathlib import Path
from typing import Iterable


ROOT = Path(
    os.environ.get(
        "PRIVATE_FUND_PROJECT_ROOT",
        Path(__file__).resolve().parent.parent,
    )
).resolve()
OUT_DIR = ROOT / "data" / "portfolio_system"
OUT_DB = Path(
    os.environ.get(
        "PRIVATE_FUND_DB",
        OUT_DIR / "private_fund_analysis.db",
    )
).resolve()
TMP_DB = OUT_DB.with_name(OUT_DB.stem + ".building.db")

PRESERVED_EXTENSION_TABLES = (
    "schema_version",
    "migration_log",
    "metric_runs",
    "data_quality_events",
    "market_series",
    "market_series_catalog",
    "market_import_runs",
    "market_regimes",
    "portfolio_runs",
    "portfolio_weights",
    "walk_forward_runs",
    "walk_forward_folds",
    "screening_presets",
    "screening_runs",
    "screening_results",
    "screening_groups",
    "portfolio_group_links",
    "unified_source_registry",
    "instrument_catalog",
    "instrument_metric_snapshot",
    "unified_import_runs",
    "candidate_pool_runs",
    "candidate_pool_groups",
    "candidate_pool_items",
    "equal_weight_searches",
    "equal_weight_solutions",
    "etf_catalog",
    "etf_price_daily",
    "etf_liquidity_snapshot",
    "etf_import_runs",
    "etf_metric_snapshot",
    "etf_candidate_pool_runs",
    "etf_candidate_pool_items",
    "etf_equal_weight_searches",
    "etf_walk_forward_runs",
    "etf_portfolio_runs",
    "etf_rotation_runs",
    "strategy_taxonomy",
    "strategy_classification_history",
    "strategy_profile_runs",
    "strategy_profile_snapshot",
    "factor_catalog",
    "factor_return_series",
    "factor_data_sources",
    "factor_data_runs",
    "factor_quality_runs",
    "factor_quality_checks",
    "factor_quality_snapshots",
    "factor_quality_anomaly_reviews",
)

SOURCE_DBS = {
    "hexun_products": Path(r"D:\mysw\和讯私募\data\licaike_private.db"),
    "hexun_nav": Path(r"D:\mysw\和讯私募\data\nav_history.db"),
    "jfz": Path(r"D:\mysw\金斧子私募\data\jfz_private.db"),
    "ppw": ROOT / "data" / "funds.db",
    "xueqiu": ROOT / "data" / "xq_private_full.db",
}


def ro_connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=60)
    conn.row_factory = sqlite3.Row
    return conn


def normalize_name(value: object) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).lower()
    text = re.sub(r"[\s\-_—·•（）()【】\[\]，,。./]+", "", text)
    for suffix in (
        "私募证券投资基金",
        "证券投资基金",
        "集合资产管理计划",
        "私募基金",
        "基金",
    ):
        if text.endswith(suffix) and len(text) > len(suffix) + 2:
            text = text[: -len(suffix)]
    return text


def normalize_date(value: object) -> str | None:
    text = str(value or "").strip()
    if re.fullmatch(r"\d{8}", text):
        return f"{text[:4]}-{text[4:6]}-{text[6:]}"
    match = re.match(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})$", text)
    if match:
        return f"{int(match.group(1)):04d}-{int(match.group(2)):02d}-{int(match.group(3)):02d}"
    return text or None


def safe_float(value: object, positive: bool = False) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    if positive and number <= 0:
        return None
    return number


def normalize_strategy(l1: object, l2: object, l3: object = None) -> tuple[str, str, str]:
    raw_l1 = str(l1 or "").strip()
    raw_l2 = str(l2 or "").strip()
    raw_l3 = str(l3 or "").strip()
    text = " ".join((raw_l1, raw_l2, raw_l3))

    if any(word in text for word in ("市场中性", "股票对冲", "股票多空")):
        return "股票对冲", raw_l1 or "股票策略", raw_l2 or "股票对冲"
    if any(word in text for word in ("量化股", "量化多头", "量化选股", "指数增强", "指增")):
        return "量化股多", raw_l1 or "股票策略", raw_l2 or "量化多头"
    if any(word in text for word in ("主观股", "主观多头", "主观选股")):
        return "主观股多", raw_l1 or "股票策略", raw_l2 or "主观多头"
    if "转债" in text:
        return "可转债", raw_l1 or "债券策略", raw_l2 or "转债策略"
    if any(word in text for word in ("债券增强", "固收+", "固收增强")):
        return "固收+", raw_l1 or "债券策略", raw_l2 or "债券增强"
    if any(word in text for word in ("纯债", "债券复合", "债券策略")):
        l2name = raw_l2 or "纯债策略"
        return ("纯债" if "纯债" in l2name else "固收+"), raw_l1 or "债券策略", l2name
    if any(word in text for word in ("CTA+", "CTA增强")):
        return "CTA+", raw_l1 or "期货及衍生品策略", raw_l2 or "CTA+"
    if any(word in text for word in ("CTA", "管理期货", "期货策略")):
        return "CTA", raw_l1 or "期货及衍生品策略", raw_l2 or "CTA"
    if "期权" in text:
        return "期权策略", raw_l1 or "期货及衍生品策略", raw_l2 or "期权策略"
    if "期货" in text or "衍生品" in text:
        return "期货及衍生品", raw_l1 or "期货及衍生品策略", raw_l2 or "其他衍生品策略"
    if "宏观" in text:
        return "宏观策略", raw_l1 or "多资产策略", raw_l2 or "宏观策略"
    if "套利" in text:
        return "套利策略", raw_l1 or "多资产策略", raw_l2 or "套利策略"
    if any(word in text for word in ("组合基金", "FOF", "组合策略")):
        return "组合基金", raw_l1 or "组合基金", raw_l2 or "FOF"
    if any(word in text for word in ("复合", "多策略", "多资产")):
        return "多资产/多策略", raw_l1 or "多资产策略", raw_l2 or "复合策略"
    if "海外" in text or "QDII" in text.upper():
        return "海外市场", raw_l1 or "其他策略", raw_l2 or "海外市场"
    if "另类" in text:
        return "另类策略", raw_l1 or "另类策略", raw_l2 or "另类策略"
    if "股票" in text:
        return "股票策略", raw_l1 or "股票策略", raw_l2 or "其他策略"
    return raw_l2 or raw_l1 or "未分类", raw_l1 or "未分类", raw_l2 or "未分类"


def source_rows() -> Iterable[dict]:
    """Yield normalized source products in metadata-priority order."""
    jfz = ro_connect(SOURCE_DBS["jfz"])
    for row in jfz.execute(
        """
        SELECT prd_code, name, fname, risk_level, com_name, mng_name,
               build_date, state, fund_type, fund_type_desc, tags, raw_json
        FROM products
        """
    ):
        strategy, l1, l2 = normalize_strategy(
            row["fund_type"], row["fund_type_desc"]
        )
        yield {
            "source": "jfz",
            "source_id": row["prd_code"],
            "name": row["name"],
            "full_name": row["fname"] or row["name"],
            "strategy": strategy,
            "strategy_l1": l1,
            "strategy_l2": l2,
            "strategy_l3": row["fund_type_desc"],
            "company": row["com_name"],
            "manager": row["mng_name"],
            "inception_date": normalize_date(row["build_date"]),
            "risk_level": row["risk_level"],
            "status": row["state"],
            "is_sale": None,
            "reg_number": None,
            "raw": row["raw_json"],
        }
    jfz.close()

    hx_products = ro_connect(SOURCE_DBS["hexun_products"])
    hx_nav = ro_connect(SOURCE_DBS["hexun_nav"])
    nav_meta = {
        row["fundcode"]: dict(row)
        for row in hx_nav.execute(
            "SELECT fundcode,rows,first_date,last_date,error FROM fund_meta"
        )
    }
    hx_nav.close()
    for row in hx_products.execute("SELECT * FROM products"):
        strategy, l1, l2 = normalize_strategy(
            row["strategy_l1_name"], row["strategy_l2_name"]
        )
        raw = dict(row)
        raw["nav_meta"] = nav_meta.get(row["fundcode"])
        yield {
            "source": "hexun",
            "source_id": row["fundcode"],
            "name": row["fundshortname"] or row["fundname"],
            "full_name": row["fundname"],
            "strategy": strategy,
            "strategy_l1": l1,
            "strategy_l2": l2,
            "strategy_l3": None,
            "company": None,
            "manager": row["manager_name"],
            "inception_date": normalize_date(row["foundingdate"]),
            "risk_level": row["risklevel"],
            "status": row["fund_status"],
            "is_sale": row["issale"],
            "reg_number": None,
            "raw": json.dumps(raw, ensure_ascii=False),
        }
    hx_products.close()

    xq = ro_connect(SOURCE_DBS["xueqiu"])
    for row in xq.execute("SELECT * FROM products"):
        try:
            raw_data = json.loads(row["raw_json"] or "{}")
        except json.JSONDecodeError:
            raw_data = {}
        strategy, l1, l2 = normalize_strategy(
            row["strategy"], row["strategy"]
        )
        yield {
            "source": "xueqiu",
            "source_id": row["prd_code"],
            "name": row["name"],
            "full_name": raw_data.get("full_name") or row["name"],
            "strategy": strategy,
            "strategy_l1": l1,
            "strategy_l2": l2,
            "strategy_l3": row["strategy"],
            "company": row["company"],
            "manager": row["manager"] or raw_data.get("fund_manager"),
            "inception_date": normalize_date(row["found_date"]),
            "risk_level": row["risk_level"],
            "status": raw_data.get("status"),
            "is_sale": None,
            "reg_number": None,
            "raw": row["raw_json"],
        }
    xq.close()

    ppw = ro_connect(SOURCE_DBS["ppw"])
    # 'SQF_*' 是外部导入的官方净值序列（如平方和代表产品 xlsx），不经排排网抓取，
    # 但必须进入同一分析链路才能算指标。用显式前缀区分来源，避免伪造 HF 编号。
    # GLOB 中 '_' 是字面量，无需转义。
    for row in ppw.execute(
        "SELECT * FROM funds WHERE fund_id LIKE 'HF%' OR fund_id GLOB 'SQF_*' "
        "ORDER BY fund_id"
    ):
        strategy, l1, l2 = normalize_strategy(
            row["first_strategy"], row["second_strategy"], row["third_strategy"]
        )
        yield {
            "source": "ppw",
            "source_id": row["fund_id"],
            "name": row["fund_short_name"] or row["fund_name"],
            "full_name": row["fund_name"],
            "strategy": strategy,
            "strategy_l1": l1,
            "strategy_l2": l2,
            "strategy_l3": row["third_strategy"],
            "company": row["company_name"],
            "manager": row["manager_name"],
            "inception_date": normalize_date(row["inception_date"]),
            "risk_level": row["risk_level"],
            "status": row["fund_status"],
            "is_sale": row["is_sale"],
            "reg_number": row["register_number"],
            "raw": row["captured_at"],
        }
    ppw.close()


SCHEMA = """
PRAGMA journal_mode=OFF;
PRAGMA synchronous=OFF;
PRAGMA temp_store=MEMORY;
PRAGMA cache_size=-200000;

CREATE TABLE products(
  canonical_id TEXT PRIMARY KEY,
  display_name TEXT NOT NULL,
  full_name TEXT,
  strategy TEXT NOT NULL,
  strategy_l1 TEXT,
  strategy_l2 TEXT,
  strategy_l3_raw TEXT,
  company TEXT,
  manager TEXT,
  inception_date TEXT,
  risk_level TEXT,
  status TEXT,
  is_sale TEXT,
  reg_number TEXT,
  sources TEXT,
  source_count INTEGER DEFAULT 0,
  primary_source TEXT,
  primary_source_id TEXT,
  primary_quality TEXT,
  nav_count INTEGER DEFAULT 0,
  first_date TEXT,
  last_date TEXT,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE source_products(
  source TEXT NOT NULL,
  source_id TEXT NOT NULL,
  canonical_id TEXT NOT NULL,
  name TEXT,
  full_name TEXT,
  strategy TEXT,
  strategy_l1 TEXT,
  strategy_l2 TEXT,
  strategy_l3 TEXT,
  company TEXT,
  manager TEXT,
  inception_date TEXT,
  risk_level TEXT,
  status TEXT,
  is_sale TEXT,
  reg_number TEXT,
  raw TEXT,
  PRIMARY KEY(source, source_id)
);

CREATE TABLE nav_history(
  source TEXT NOT NULL,
  source_id TEXT NOT NULL,
  nav_date TEXT NOT NULL,
  unit_nav REAL,
  acc_nav REAL,
  adj_nav REAL NOT NULL,
  quality TEXT NOT NULL,
  PRIMARY KEY(source, source_id, nav_date)
);

CREATE TABLE series_catalog(
  source TEXT NOT NULL,
  source_id TEXT NOT NULL,
  canonical_id TEXT NOT NULL,
  quality TEXT NOT NULL,
  nav_count INTEGER NOT NULL,
  first_date TEXT,
  last_date TEXT,
  PRIMARY KEY(source, source_id)
);

CREATE TABLE source_stats(
  source TEXT PRIMARY KEY,
  products INTEGER,
  series_products INTEGER,
  nav_rows INTEGER,
  first_date TEXT,
  last_date TEXT,
  imported_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX idx_source_products_canonical
  ON source_products(canonical_id);
CREATE INDEX idx_nav_source_id_date
  ON nav_history(source, source_id, nav_date);
CREATE INDEX idx_nav_date
  ON nav_history(nav_date);
"""


QUALITY_PRIORITY = {
    "hexun_restored": 100,
    "jfz_adjusted": 95,
    "ppw_performance": 85,
    "xueqiu_adjusted": 80,
    "ppw_recent": 30,
    "ppw_snapshot": 10,
}


def insert_product(conn: sqlite3.Connection, item: dict) -> str:
    reg_number = str(item.get("reg_number") or "").strip()
    full_name = item.get("full_name") or item.get("name") or ""
    full_key = normalize_name(full_name)
    base_key = normalize_name(item.get("name") or full_name)
    if not full_key:
        full_key = f"{item['source']}:{item['source_id']}"
    if not base_key:
        base_key = full_key

    lookup_keys = []
    if reg_number:
        lookup_keys.append(("reg", reg_number.upper()))
    lookup_keys.append(("full", full_key))
    if len(base_key) >= 4:
        lookup_keys.append(("base", base_key))

    canonical_id = None
    for kind, key in lookup_keys:
        row = conn.execute(
            """
            SELECT canonical_id FROM products
            WHERE (?='reg' AND reg_number=?) OR (?='full' AND full_name=?)
               OR (?='base' AND display_name=?)
            LIMIT 1
            """,
            (kind, key, kind, full_name, kind, item.get("name")),
        ).fetchone()
        if row:
            canonical_id = row[0]
            break

    # The SQL fallback above cannot match normalized keys, so keep a deterministic
    # key in a helper table-backed mapping.
    if canonical_id is None:
        digest = hashlib.sha1(
            f"{item['source']}:{item['source_id']}".encode("utf-8")
        ).hexdigest()[:12].upper()
        canonical_id = f"PF{digest}"
        conn.execute(
            """
            INSERT INTO products(
              canonical_id,display_name,full_name,strategy,strategy_l1,strategy_l2,
              strategy_l3_raw,company,manager,inception_date,risk_level,status,is_sale,
              reg_number,sources,source_count
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1)
            """,
            (
                canonical_id, item.get("name") or canonical_id, full_name,
                item["strategy"], item.get("strategy_l1"), item.get("strategy_l2"),
                item.get("strategy_l3"), item.get("company"), item.get("manager"),
                item.get("inception_date"), item.get("risk_level"), item.get("status"),
                item.get("is_sale"), reg_number or None, item["source"],
            ),
        )
    return canonical_id


class CanonicalIndex:
    def __init__(self) -> None:
        self.by_reg: dict[str, str] = {}
        self.by_full: dict[str, str] = {}
        self.by_base: dict[str, str] = {}

    def find(self, item: dict) -> str | None:
        if item.get("reg_number"):
            code = self.by_reg.get(str(item["reg_number"]).upper())
            if code:
                return code
        full_key = normalize_name(item.get("full_name") or item.get("name"))
        if full_key and full_key in self.by_full:
            return self.by_full[full_key]
        base_key = normalize_name(item.get("name") or item.get("full_name"))
        if len(base_key) >= 4 and base_key in self.by_base:
            return self.by_base[base_key]
        return None

    def remember(self, item: dict, canonical_id: str) -> None:
        if item.get("reg_number"):
            self.by_reg.setdefault(str(item["reg_number"]).upper(), canonical_id)
        full_key = normalize_name(item.get("full_name") or item.get("name"))
        if full_key:
            self.by_full.setdefault(full_key, canonical_id)
        base_key = normalize_name(item.get("name") or item.get("full_name"))
        if len(base_key) >= 4:
            self.by_base.setdefault(base_key, canonical_id)


def add_source_products(conn: sqlite3.Connection) -> tuple[dict, dict]:
    index = CanonicalIndex()
    source_lookup: dict[tuple[str, str], str] = {}
    counts: dict[str, int] = {}
    for number, item in enumerate(source_rows(), 1):
        canonical_id = index.find(item)
        if canonical_id is None:
            digest_seed = f"{item['source']}:{item['source_id']}"
            canonical_id = "PF" + hashlib.sha1(
                digest_seed.encode("utf-8")
            ).hexdigest()[:12].upper()
            conn.execute(
                """
                INSERT INTO products(
                  canonical_id,display_name,full_name,strategy,strategy_l1,strategy_l2,
                  strategy_l3_raw,company,manager,inception_date,risk_level,status,is_sale,
                  reg_number,sources,source_count
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1)
                """,
                (
                    canonical_id, item.get("name") or canonical_id,
                    item.get("full_name"), item["strategy"], item.get("strategy_l1"),
                    item.get("strategy_l2"), item.get("strategy_l3"),
                    item.get("company"), item.get("manager"), item.get("inception_date"),
                    item.get("risk_level"), item.get("status"), item.get("is_sale"),
                    item.get("reg_number") or None, item["source"],
                ),
            )
            index.remember(item, canonical_id)
        else:
            current = conn.execute(
                "SELECT sources,source_count FROM products WHERE canonical_id=?",
                (canonical_id,),
            ).fetchone()
            source_set = set((current["sources"] or "").split(";"))
            source_set.add(item["source"])
            conn.execute(
                """
                UPDATE products SET
                  sources=?, source_count=?,
                  company=COALESCE(NULLIF(company,''),?),
                  manager=COALESCE(NULLIF(manager,''),?),
                  inception_date=COALESCE(NULLIF(inception_date,''),?),
                  risk_level=COALESCE(NULLIF(risk_level,''),?),
                  strategy=COALESCE(NULLIF(strategy,''),?),
                  strategy_l1=COALESCE(NULLIF(strategy_l1,''),?),
                  strategy_l2=COALESCE(NULLIF(strategy_l2,''),?),
                  reg_number=COALESCE(NULLIF(reg_number,''),?)
                WHERE canonical_id=?
                """,
                (
                    ";".join(sorted(source_set)), len(source_set),
                    item.get("company"), item.get("manager"), item.get("inception_date"),
                    item.get("risk_level"), item.get("strategy"), item.get("strategy_l1"),
                    item.get("strategy_l2"), item.get("reg_number"), canonical_id,
                ),
            )

        source_lookup[(item["source"], item["source_id"])] = canonical_id
        counts[item["source"]] = counts.get(item["source"], 0) + 1
        conn.execute(
            """
            INSERT OR REPLACE INTO source_products(
              source,source_id,canonical_id,name,full_name,strategy,strategy_l1,
              strategy_l2,strategy_l3,company,manager,inception_date,risk_level,
              status,is_sale,reg_number,raw
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                item["source"], item["source_id"], canonical_id, item.get("name"),
                item.get("full_name"), item.get("strategy"), item.get("strategy_l1"),
                item.get("strategy_l2"), item.get("strategy_l3"), item.get("company"),
                item.get("manager"), item.get("inception_date"), item.get("risk_level"),
                item.get("status"), item.get("is_sale"), item.get("reg_number"),
                item.get("raw"),
            ),
        )
        if number % 1000 == 0:
            conn.commit()
            print(f"  产品元数据 {number:,}", flush=True)
    conn.commit()
    return source_lookup, counts


def import_hexun(conn: sqlite3.Connection, lookup: dict) -> None:
    source = ro_connect(SOURCE_DBS["hexun_nav"])
    batch = []
    rows = source.execute(
        "SELECT fundcode,navdate,unit_nv,acc_nv,restored_nv FROM nav_history"
    )
    for row in rows:
        canonical = lookup.get(("hexun", row["fundcode"]))
        adj = safe_float(row["restored_nv"], positive=True)
        if not canonical or adj is None:
            continue
        batch.append((
            "hexun", row["fundcode"], normalize_date(row["navdate"]),
            safe_float(row["unit_nv"], positive=True),
            safe_float(row["acc_nv"], positive=True), adj, "hexun_restored",
        ))
        if len(batch) >= 5000:
            conn.executemany(
                "INSERT OR IGNORE INTO nav_history VALUES(?,?,?,?,?,?,?)", batch
            )
            batch.clear()
    if batch:
        conn.executemany(
            "INSERT OR IGNORE INTO nav_history VALUES(?,?,?,?,?,?,?)", batch
        )
    conn.commit()
    source.close()


def import_jfz(conn: sqlite3.Connection, lookup: dict) -> None:
    source = ro_connect(SOURCE_DBS["jfz"])
    batch = []
    rows = source.execute(
        """
        SELECT prd_code,nav_date,unit_nv,acc_nv,
               COALESCE(fac_nv_plain,fac_nv) adj_nv
        FROM nav_history
        """
    )
    for row in rows:
        canonical = lookup.get(("jfz", row["prd_code"]))
        adj = safe_float(row["adj_nv"], positive=True)
        if not canonical or adj is None:
            continue
        batch.append((
            "jfz", row["prd_code"], normalize_date(row["nav_date"]),
            safe_float(row["unit_nv"], positive=True),
            safe_float(row["acc_nv"], positive=True), adj, "jfz_adjusted",
        ))
        if len(batch) >= 5000:
            conn.executemany(
                "INSERT OR IGNORE INTO nav_history VALUES(?,?,?,?,?,?,?)", batch
            )
            batch.clear()
    if batch:
        conn.executemany(
            "INSERT OR IGNORE INTO nav_history VALUES(?,?,?,?,?,?,?)", batch
        )
    conn.commit()
    source.close()


def import_xueqiu(conn: sqlite3.Connection, lookup: dict) -> None:
    source = ro_connect(SOURCE_DBS["xueqiu"])
    batch = []
    rows = source.execute(
        "SELECT prd_code,nav_date,unit_nv,fac_nv FROM nav_history"
    )
    for row in rows:
        canonical = lookup.get(("xueqiu", row["prd_code"]))
        adj = safe_float(row["fac_nv"], positive=True)
        if not canonical or adj is None:
            continue
        batch.append((
            "xueqiu", row["prd_code"], normalize_date(row["nav_date"]),
            safe_float(row["unit_nv"], positive=True), None, adj, "xueqiu_adjusted",
        ))
        if len(batch) >= 5000:
            conn.executemany(
                "INSERT OR IGNORE INTO nav_history VALUES(?,?,?,?,?,?,?)", batch
            )
            batch.clear()
    if batch:
        conn.executemany(
            "INSERT OR IGNORE INTO nav_history VALUES(?,?,?,?,?,?,?)", batch
        )
    conn.commit()
    source.close()


def import_ppw(conn: sqlite3.Connection, lookup: dict) -> None:
    source = ro_connect(SOURCE_DBS["ppw"])
    sources = [
        (
            "private_performance_history",
            "SELECT fund_id,data_date,NULL unit_nav,NULL acc_nav,"
            "nav_index_rebased adj_nav,'ppw_performance' quality "
            "FROM private_performance_history WHERE nav_index_rebased>0",
        ),
        (
            "nav_history",
            "SELECT fund_id,price_date,nav unit_nav,cumulative_nav acc_nav,"
            "nav adj_nav,'ppw_recent' quality FROM nav_history WHERE nav>0",
        ),
        (
            "nav_snapshot",
            "SELECT fund_id,price_date,nav unit_nav,cumulative_nav acc_nav,"
            "nav adj_nav,'ppw_snapshot' quality FROM nav_snapshot "
            "WHERE nav_is_public=1 AND nav>0",
        ),
    ]
    for table, query in sources:
        count = 0
        batch = []
        print(f"  导入 PPW {table} ...", flush=True)
        for row in source.execute(query):
            if ("ppw", row["fund_id"]) not in lookup:
                continue
            adj = safe_float(row["adj_nav"], positive=True)
            if adj is None:
                continue
            batch.append((
                "ppw", row["fund_id"], normalize_date(row[1]),
                safe_float(row["unit_nav"], positive=True),
                safe_float(row["acc_nav"], positive=True),
                adj, row["quality"],
            ))
            count += 1
            if len(batch) >= 5000:
                conn.executemany(
                    "INSERT OR IGNORE INTO nav_history VALUES(?,?,?,?,?,?,?)",
                    batch,
                )
                batch.clear()
        if batch:
            conn.executemany(
                "INSERT OR IGNORE INTO nav_history VALUES(?,?,?,?,?,?,?)", batch
            )
        conn.commit()
        print(f"    {count:,} 点", flush=True)
    source.close()


def finalize(conn: sqlite3.Connection, product_counts: dict[str, int]) -> None:
    conn.executescript(
        """
        CREATE TABLE canonical_keys(
          kind TEXT NOT NULL,
          value TEXT NOT NULL,
          canonical_id TEXT NOT NULL,
          PRIMARY KEY(kind,value)
        );
        """
    )
    for row in conn.execute(
        """
        SELECT source,source_id,canonical_id,name,full_name,reg_number
        FROM source_products
        """
    ):
        keys = [
            ("full", normalize_name(row["full_name"] or row["name"])),
            ("base", normalize_name(row["name"] or row["full_name"])),
        ]
        if row["reg_number"]:
            keys.append(("reg", str(row["reg_number"]).upper()))
        for kind, value in keys:
            if value:
                conn.execute(
                    "INSERT OR IGNORE INTO canonical_keys VALUES(?,?,?)",
                    (kind, value, row["canonical_id"]),
                )

    conn.execute(
        """
        INSERT INTO series_catalog(
          source,source_id,canonical_id,quality,nav_count,first_date,last_date
        )
        SELECT n.source,n.source_id,sp.canonical_id,
               CASE MAX(CASE n.quality
                 WHEN 'hexun_restored' THEN 100
                 WHEN 'jfz_adjusted' THEN 95
                 WHEN 'ppw_performance' THEN 85
                 WHEN 'xueqiu_adjusted' THEN 80
                 WHEN 'ppw_recent' THEN 30
                 ELSE 10 END)
                 WHEN 100 THEN 'hexun_restored'
                 WHEN 95 THEN 'jfz_adjusted'
                 WHEN 85 THEN 'ppw_performance'
                 WHEN 80 THEN 'xueqiu_adjusted'
                 WHEN 30 THEN 'ppw_recent'
                 ELSE 'ppw_snapshot' END,
               COUNT(*),MIN(n.nav_date),MAX(n.nav_date)
        FROM nav_history n
        JOIN source_products sp
          ON sp.source=n.source AND sp.source_id=n.source_id
        GROUP BY n.source,n.source_id,sp.canonical_id
        """
    )
    conn.execute(
        """
        WITH ranked AS (
          SELECT sc.*,
                 ROW_NUMBER() OVER(
                   PARTITION BY canonical_id
                   ORDER BY CASE quality
                     WHEN 'hexun_restored' THEN 100
                     WHEN 'jfz_adjusted' THEN 95
                     WHEN 'ppw_performance' THEN 85
                     WHEN 'xueqiu_adjusted' THEN 80
                     WHEN 'ppw_recent' THEN 30
                     ELSE 10 END DESC,
                     nav_count DESC,last_date DESC
                 ) rn
          FROM series_catalog sc
          WHERE nav_count>=2
        )
        UPDATE products SET
          primary_source=(SELECT source FROM ranked WHERE ranked.canonical_id=products.canonical_id AND rn=1),
          primary_source_id=(SELECT source_id FROM ranked WHERE ranked.canonical_id=products.canonical_id AND rn=1),
          primary_quality=(SELECT quality FROM ranked WHERE ranked.canonical_id=products.canonical_id AND rn=1),
          nav_count=COALESCE((SELECT nav_count FROM ranked WHERE ranked.canonical_id=products.canonical_id AND rn=1),0),
          first_date=(SELECT first_date FROM ranked WHERE ranked.canonical_id=products.canonical_id AND rn=1),
          last_date=(SELECT last_date FROM ranked WHERE ranked.canonical_id=products.canonical_id AND rn=1)
        """
    )
    for source, count in product_counts.items():
        row = conn.execute(
            """
            SELECT
              (SELECT COUNT(*) FROM series_catalog
               WHERE source=? AND nav_count>=12),
              COUNT(*),MIN(nav_date),MAX(nav_date)
            FROM nav_history WHERE source=?
            """,
            (source, source),
        ).fetchone()
        conn.execute(
            "INSERT INTO source_stats VALUES(?,?,?,?,?,?,CURRENT_TIMESTAMP)",
            (source, count, row[0], row[1], row[2], row[3]),
        )
    conn.executescript(
        """
        ANALYZE;
        """
    )
    conn.commit()


def verify(conn: sqlite3.Connection) -> None:
    checks = {
        "产品": conn.execute("SELECT COUNT(*) FROM products").fetchone()[0],
        "来源产品": conn.execute("SELECT COUNT(*) FROM source_products").fetchone()[0],
        "跨来源产品": conn.execute(
            "SELECT COUNT(*) FROM products WHERE source_count>1"
        ).fetchone()[0],
        "净值点": conn.execute("SELECT COUNT(*) FROM nav_history").fetchone()[0],
        "有序列来源产品": conn.execute(
            "SELECT COUNT(*) FROM series_catalog WHERE nav_count>=2"
        ).fetchone()[0],
        "主序列产品": conn.execute(
            "SELECT COUNT(*) FROM products WHERE nav_count>=2"
        ).fetchone()[0],
        "重复净值主键": conn.execute(
            """
            SELECT COUNT(*) FROM (
              SELECT source,source_id,nav_date,COUNT(*) n
              FROM nav_history
              GROUP BY source,source_id,nav_date HAVING n>1
            )
            """
        ).fetchone()[0],
        "非正复权净值": conn.execute(
            "SELECT COUNT(*) FROM nav_history WHERE adj_nav IS NULL OR adj_nav<=0"
        ).fetchone()[0],
    }
    print("\n统一库校验")
    for key, value in checks.items():
        print(f"  {key}: {value:,}")
    date_range = conn.execute(
        "SELECT MIN(nav_date),MAX(nav_date) FROM nav_history"
    ).fetchone()
    print(f"  日期区间: {date_range[0]} ~ {date_range[1]}")


def preserve_extension_tables(
    conn: sqlite3.Connection,
    source_db: Path = OUT_DB,
) -> list[str]:
    """Carry additive analysis/audit tables across a full core rebuild."""
    if not source_db.exists():
        return []
    conn.execute("ATTACH DATABASE ? AS previous", (str(source_db),))
    copied = []
    index_sql: list[tuple[str, str]] = []
    trigger_sql: list[tuple[str, str]] = []
    try:
        existing = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM previous.sqlite_master WHERE type='table'"
            )
        }
        for table in PRESERVED_EXTENSION_TABLES:
            if table not in existing:
                continue
            create_sql = conn.execute(
                """
                SELECT sql FROM previous.sqlite_master
                WHERE type='table' AND name=?
                """,
                (table,),
            ).fetchone()[0]
            if not create_sql:
                continue
            conn.execute(create_sql)
            columns = [
                row[1]
                for row in conn.execute(f'PRAGMA previous.table_info("{table}")')
            ]
            quoted = ",".join(f'"{column}"' for column in columns)
            conn.execute(
                f"""
                INSERT OR REPLACE INTO main."{table}"({quoted})
                SELECT {quoted} FROM previous."{table}"
                """
            )
            copied.append(table)
            index_sql.extend(
                (row[0], row[1])
                for row in conn.execute(
                    """
                    SELECT name,sql FROM previous.sqlite_master
                    WHERE type='index' AND tbl_name=? AND sql IS NOT NULL
                    ORDER BY name
                    """,
                    (table,),
                ).fetchall()
            )
            trigger_sql.extend(
                (row[0], row[1])
                for row in conn.execute(
                    """
                    SELECT name,sql FROM previous.sqlite_master
                    WHERE type='trigger' AND tbl_name=? AND sql IS NOT NULL
                    ORDER BY name
                    """,
                    (table,),
                ).fetchall()
            )
        existing_indexes = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM main.sqlite_master WHERE type='index'"
            ).fetchall()
        }
        for name, sql in index_sql:
            if name in existing_indexes:
                continue
            conn.execute(sql)
            existing_indexes.add(name)
        existing_triggers = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM main.sqlite_master WHERE type='trigger'"
            ).fetchall()
        }
        for name, sql in trigger_sql:
            if name in existing_triggers:
                continue
            conn.execute(sql)
            existing_triggers.add(name)
        conn.commit()
    finally:
        conn.execute("DETACH DATABASE previous")
    return copied


def build() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    for path in (TMP_DB, Path(str(TMP_DB) + "-wal"), Path(str(TMP_DB) + "-shm")):
        if path.exists():
            path.unlink()
    started = time.time()
    conn = sqlite3.connect(TMP_DB)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    print("1. 合并产品主数据", flush=True)
    lookup, counts = add_source_products(conn)
    print(f"  {len(lookup):,} 个来源产品，{conn.execute('SELECT COUNT(*) FROM products').fetchone()[0]:,} 个保守去重产品")
    print("2. 导入和讯净值", flush=True)
    import_hexun(conn, lookup)
    print("3. 导入金斧子净值", flush=True)
    import_jfz(conn, lookup)
    print("4. 导入雪球净值", flush=True)
    import_xueqiu(conn, lookup)
    print("5. 导入私募排排净值", flush=True)
    import_ppw(conn, lookup)
    print("6. 建立序列目录和主序列", flush=True)
    finalize(conn, counts)
    copied = preserve_extension_tables(conn)
    if copied:
        print(
            f"7. 保留扩展分析表: {len(copied)} 张",
            flush=True,
        )
    verify(conn)
    conn.close()
    os.replace(TMP_DB, OUT_DB)
    print(f"\n数据库: {OUT_DB}")
    print(f"耗时: {time.time()-started:.1f}s")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--build", action="store_true", help="Build the unified database")
    parser.add_argument("--verify", action="store_true", help="Verify the existing database")
    args = parser.parse_args()
    if args.build:
        build()
    elif args.verify:
        if not OUT_DB.exists():
            raise SystemExit(f"Database does not exist: {OUT_DB}")
        conn = ro_connect(OUT_DB)
        verify(conn)
        conn.close()
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
