"""ETF catalog, price-history and current liquidity ingestion."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .integrate import OUT_DB
from .migrations import ensure_schema


DEFAULT_SOURCE = Path(r"D:\mysw\公募筛选组合回测系统\app\database\fund_real.db")
SOURCE_KEY = "fund_real_etf"


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _source_uri(path: Path) -> str:
    return path.resolve().as_uri() + "?mode=ro&immutable=1"


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _float(value: Any) -> float | None:
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError):
        return None


def _tracking_id(name: str | None) -> str | None:
    normalized = re.sub(r"\s+", "", str(name or "")).lower()
    if not normalized:
        return None
    digest = hashlib.sha1(normalized.encode("utf-8")).hexdigest()[:12]
    return f"TRK:{digest}"


def _underlying_asset(*values: Any) -> str:
    text = " ".join(str(value or "") for value in values).lower()
    groups = (
        ("reits", ("reits", "reit", "不动产")),
        ("gold", ("黄金", "au9999", "黄金etf")),
        ("commodity", ("商品", "豆粕", "原油", "有色", "能源化工", "白银", "农产品")),
        ("bond", ("债", "国开", "信用", "转债", "利率", "同业存单")),
        ("cash", ("货币",)),
        ("overseas", ("纳斯达克", "标普", "恒生", "港股", "海外", "qdii", "德国", "日经", "法国", "东南亚")),
    )
    if "现金流" not in text and "现金" in text:
        return "cash"
    for result, keywords in groups:
        if any(keyword in text for keyword in keywords):
            return result
    return "equity"


def _classify(row: sqlite3.Row) -> tuple[int, int, int, str]:
    code = str(row["fund_code"] or "")
    name = str(row["name"] or "")
    full = str(row["fullname"] or "")
    text = f"{name} {full}".upper()
    is_lof = int("LOF" in text or "上市开放式" in full)
    is_connect = int("联接" in text)
    exchange_prefix = code.startswith(("15", "51", "52", "53", "56", "58"))
    named_etf = "ETF" in text or "交易型开放式" in full
    is_etf = int(
        not is_lof
        and not is_connect
        and (named_etf or exchange_prefix)
    )
    if is_connect:
        reason = "ETF联接基金"
    elif is_lof:
        reason = "LOF"
    elif is_etf and named_etf:
        reason = "名称或全称明确为ETF"
    elif is_etf:
        reason = "交易所ETF代码段"
    else:
        reason = "无法确认ETF身份"
    return is_etf, is_connect, is_lof, reason


def _exchange(code: str) -> str | None:
    if code.startswith(("51", "52", "53", "56", "58")):
        return "SSE"
    if code.startswith("15"):
        return "SZSE"
    return None


def _nav_stats(source: sqlite3.Connection) -> dict[str, tuple[int, str, str]]:
    return {
        str(row[0]): (int(row[1]), str(row[2]), str(row[3]))
        for row in source.execute(
            """
            SELECT fund_id,COUNT(*),MIN(date),MAX(date)
            FROM fund_nav
            GROUP BY fund_id
            """
        )
    }


def import_etf_data(
    source_db: Path = DEFAULT_SOURCE,
    target_db: Path = OUT_DB,
) -> dict:
    source_db = source_db.resolve()
    target_db = target_db.resolve()
    if not source_db.exists():
        raise FileNotFoundError(source_db)
    source = sqlite3.connect(_source_uri(source_db), uri=True)
    source.row_factory = sqlite3.Row
    target = sqlite3.connect(target_db)
    ensure_schema(target)
    started_at = _now()
    run_cursor = target.execute(
        """
        INSERT INTO etf_import_runs(
          source_db,status,catalog_rows,price_rows,liquidity_rows,started_at
        ) VALUES(?,?,?,?,?,?)
        """,
        (str(source_db), "running", 0, 0, 0, started_at),
    )
    run_id = int(run_cursor.lastrowid)
    target.commit()
    catalog_rows = price_rows = liquidity_rows = 0
    try:
        stats = _nav_stats(source)
        source_rows = source.execute(
            """
            SELECT e.*,f.fund_type,f.strategy_type,f.benchmark,f.status,
                   f.management_fee,f.custody_fee,f.fund_company,
                   x.risk_level,x.index_type
            FROM fd_etf e
            LEFT JOIN fund f ON f.fund_code=e.fund_code
            LEFT JOIN fd_fund_extra x ON x.fund_code=e.fund_code
            ORDER BY e.fund_code
            """
        ).fetchall()
        etf_codes: list[str] = []
        imported_at = _now()
        for row in source_rows:
            code = str(row["fund_code"] or "")
            if not code:
                continue
            is_etf, is_connect, is_lof, recognition = _classify(row)
            nav_count, first_date, last_date = stats.get(code, (0, "", ""))
            tracking_name = str(row["track_index"] or "").strip() or None
            reasons = []
            if is_etf and not tracking_name:
                reasons.append("跟踪指数缺失，不能参与同指数去重")
            if is_etf and nav_count < 104:
                reasons.append(f"历史净值不足104周：{nav_count}")
            if is_etf and row["nav_date"] is None:
                reasons.append("缺少最新净值日期")
            eligible = int(is_etf and nav_count >= 52 and bool(row["nav_date"]))
            global_id = f"OF:{code}"
            metadata = {
                "fund_type": row["fund_type"],
                "strategy_type": row["strategy_type"],
                "benchmark": row["benchmark"],
                "risk_level": row["risk_level"],
                "index_type": row["index_type"],
                "source_nav_date": row["nav_date"],
                "source_updated_at": row["updated_at"],
            }
            target.execute(
                """
                INSERT INTO etf_catalog(
                  global_id,fund_code,exchange_code,exchange,display_name,
                  full_name,company,fund_family,setup_date,list_date,fund_status,
                  is_etf,is_etf_connect,is_lof,underlying_asset,strategy_l1,
                  strategy_l2,tracking_index_name,tracking_index_id,link_code,
                  management_fee,custody_fee,current_scale_yi,current_shares_yi,
                  latest_nav_date,nav_count,first_date,last_date,
                  recognition_reason,quality_reasons_json,
                  eligible_for_etf_portfolio,source_key,metadata_json,updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(global_id) DO UPDATE SET
                  exchange_code=excluded.exchange_code,
                  exchange=excluded.exchange,
                  display_name=excluded.display_name,
                  full_name=excluded.full_name,
                  company=excluded.company,
                  fund_family=excluded.fund_family,
                  setup_date=excluded.setup_date,
                  fund_status=excluded.fund_status,
                  is_etf=excluded.is_etf,
                  is_etf_connect=excluded.is_etf_connect,
                  is_lof=excluded.is_lof,
                  underlying_asset=excluded.underlying_asset,
                  strategy_l1=excluded.strategy_l1,
                  strategy_l2=excluded.strategy_l2,
                  tracking_index_name=excluded.tracking_index_name,
                  tracking_index_id=excluded.tracking_index_id,
                  link_code=excluded.link_code,
                  management_fee=excluded.management_fee,
                  custody_fee=excluded.custody_fee,
                  current_scale_yi=excluded.current_scale_yi,
                  current_shares_yi=excluded.current_shares_yi,
                  latest_nav_date=excluded.latest_nav_date,
                  nav_count=excluded.nav_count,
                  first_date=excluded.first_date,
                  last_date=excluded.last_date,
                  recognition_reason=excluded.recognition_reason,
                  quality_reasons_json=excluded.quality_reasons_json,
                  eligible_for_etf_portfolio=excluded.eligible_for_etf_portfolio,
                  source_key=excluded.source_key,
                  metadata_json=excluded.metadata_json,
                  updated_at=excluded.updated_at
                """,
                (
                    global_id,
                    code,
                    code,
                    _exchange(code),
                    row["name"] or code,
                    row["fullname"],
                    row["company"] or row["fund_company"],
                    row["company"] or row["fund_company"] or "未知公司",
                    row["setup_date"],
                    None,
                    row["status"],
                    is_etf,
                    is_connect,
                    is_lof,
                    _underlying_asset(row["name"], row["track_index"], row["benchmark"]),
                    row["fund_type"],
                    row["strategy_type"] or row["index_type"],
                    tracking_name,
                    _tracking_id(tracking_name),
                    row["link_code"],
                    _float(row["management_fee"]),
                    _float(row["custody_fee"]),
                    _float(row["scale"]),
                    _float(row["shares"]),
                    row["nav_date"],
                    nav_count,
                    first_date or None,
                    last_date or None,
                    recognition,
                    _json(reasons),
                    eligible,
                    SOURCE_KEY,
                    _json(metadata),
                    imported_at,
                ),
            )
            catalog_rows += 1
            if is_etf:
                etf_codes.append(code)
                as_of_date = str(row["nav_date"] or imported_at[:10])[:10]
                target.execute(
                    """
                    INSERT INTO etf_liquidity_snapshot(
                      global_id,as_of_date,aum_yi,shares_yi,latest_amount_wan,
                      premium_discount_pct,subscription_status,redemption_status,
                      lookahead_safe,source,fetched_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(global_id,as_of_date) DO UPDATE SET
                      aum_yi=excluded.aum_yi,
                      shares_yi=excluded.shares_yi,
                      latest_amount_wan=excluded.latest_amount_wan,
                      premium_discount_pct=excluded.premium_discount_pct,
                      subscription_status=excluded.subscription_status,
                      redemption_status=excluded.redemption_status,
                      lookahead_safe=excluded.lookahead_safe,
                      source=excluded.source,
                      fetched_at=excluded.fetched_at
                    """,
                    (
                        global_id,
                        as_of_date,
                        _float(row["scale"]),
                        _float(row["shares"]),
                        _float(row["amount"]),
                        _float(row["premium"]),
                        row["sg_status"],
                        row["sh_status"],
                        0,
                        SOURCE_KEY,
                        row["updated_at"] or imported_at,
                    ),
                )
                liquidity_rows += 1
        target.commit()

        for code in etf_codes:
            previous_adj = None
            batch = []
            for row in source.execute(
                """
                SELECT date,nav,acc_nav,adj_nav,daily_return,information_date,source
                FROM fund_nav WHERE fund_id=? ORDER BY date
                """,
                (code,),
            ):
                adj = _float(row["adj_nav"])
                if adj is None:
                    adj = _float(row["nav"])
                return_value = _float(row["daily_return"])
                if return_value is None and previous_adj and adj is not None:
                    return_value = adj / previous_adj - 1.0
                batch.append((
                    f"OF:{code}",
                    str(row["date"])[:10],
                    _float(row["nav"]),
                    _float(row["acc_nav"]),
                    adj,
                    return_value,
                    None,
                    None,
                    "adjusted_nav_proxy",
                    "estimated" if row["daily_return"] is None else "source",
                    row["source"],
                    row["information_date"] or imported_at,
                ))
                previous_adj = adj or previous_adj
                if len(batch) >= 1000:
                    target.executemany(
                        """
                        INSERT INTO etf_price_daily(
                          global_id,trade_date,nav,acc_nav,adj_nav,return_value,
                          volume,amount,price_basis,quality,source,observed_at
                        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                        ON CONFLICT(global_id,trade_date) DO UPDATE SET
                          nav=excluded.nav,
                          acc_nav=excluded.acc_nav,
                          adj_nav=excluded.adj_nav,
                          return_value=excluded.return_value,
                          price_basis=excluded.price_basis,
                          quality=excluded.quality,
                          source=excluded.source,
                          observed_at=excluded.observed_at
                        """,
                        batch,
                    )
                    price_rows += len(batch)
                    batch = []
            if batch:
                target.executemany(
                    """
                    INSERT INTO etf_price_daily(
                      global_id,trade_date,nav,acc_nav,adj_nav,return_value,
                      volume,amount,price_basis,quality,source,observed_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(global_id,trade_date) DO UPDATE SET
                      nav=excluded.nav,
                      acc_nav=excluded.acc_nav,
                      adj_nav=excluded.adj_nav,
                      return_value=excluded.return_value,
                      price_basis=excluded.price_basis,
                      quality=excluded.quality,
                      source=excluded.source,
                      observed_at=excluded.observed_at
                    """,
                    batch,
                )
                price_rows += len(batch)
            target.commit()

        target.execute(
            """
            UPDATE etf_import_runs SET status='success',catalog_rows=?,
              price_rows=?,liquidity_rows=?,finished_at=?,message=?
            WHERE run_id=?
            """,
            (
                catalog_rows,
                price_rows,
                liquidity_rows,
                _now(),
                "ETF catalog plus adjusted NAV proxy history",
                run_id,
            ),
        )
        target.commit()
        return {
            "run_id": run_id,
            "status": "success",
            "catalog_rows": catalog_rows,
            "etf_rows": len(etf_codes),
            "price_rows": price_rows,
            "liquidity_rows": liquidity_rows,
        }
    except Exception as exc:
        target.rollback()
        target.execute(
            "UPDATE etf_import_runs SET status='failed',finished_at=?,message=? WHERE run_id=?",
            (_now(), str(exc)[:1000], run_id),
        )
        target.commit()
        raise
    finally:
        source.close()
        target.close()


def etf_summary(target_db: Path = OUT_DB) -> dict:
    target = sqlite3.connect(target_db)
    ensure_schema(target)
    queries = {
        "catalog": "SELECT COUNT(*) FROM etf_catalog",
        "confirmed_etf": "SELECT COUNT(*) FROM etf_catalog WHERE is_etf=1",
        "connect_funds": "SELECT COUNT(*) FROM etf_catalog WHERE is_etf_connect=1",
        "lof": "SELECT COUNT(*) FROM etf_catalog WHERE is_lof=1",
        "eligible": "SELECT COUNT(*) FROM etf_catalog WHERE eligible_for_etf_portfolio=1",
        "tracking_present": "SELECT COUNT(*) FROM etf_catalog WHERE is_etf=1 AND tracking_index_id IS NOT NULL",
        "price_rows": "SELECT COUNT(*) FROM etf_price_daily",
        "liquidity_rows": "SELECT COUNT(*) FROM etf_liquidity_snapshot",
        "price_range": "SELECT MIN(trade_date)||'|'||MAX(trade_date) FROM etf_price_daily",
    }
    output = {key: target.execute(sql).fetchone()[0] for key, sql in queries.items()}
    target.close()
    return output


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source-db", default=str(DEFAULT_SOURCE))
    parser.add_argument("--target-db", default=str(OUT_DB))
    parser.add_argument("--import", action="store_true", dest="do_import")
    parser.add_argument("--summary", action="store_true")
    args = parser.parse_args()
    if args.do_import:
        result = import_etf_data(Path(args.source_db), Path(args.target_db))
    elif args.summary:
        result = etf_summary(Path(args.target_db))
    else:
        parser.error("choose --import or --summary")
        return
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
