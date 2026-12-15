"""循环续采：探测 1 只 -> 成功则续采 FOLLOW_COUNT 只 -> 暂停 ROUND_PAUSE_MIN 分钟 -> 重复。

严格遵循《私募排排历史净值采集交接说明》的合规边界：
- 不绕过验证码 / 短信验证 / 账户安全验证；
- 单浏览器、单标签页、单路请求、--batch-size 1；
- 出现限流或验证提示即冷却，不尝试绕过；
- 不使用 --restart（只采 status 为 NULL 或 failed 的产品）。

循环策略（用户指定，两次实测校准 + 07:20 风控后下调 + 12-11 适度提速）：
  每轮 = 探测 1 只 + 续采 7 只（合计 8 只），轮间暂停 20 分钟。
  校准依据：两次独立实测均显示每轮 10 只安全、第 11 只触发 AccessBlocked；
  2026-12-10 07:18 第 11 只（HF00007380）被拦后账号进入「隐私保护模式」需短信验证，
  说明 10 只虽在阈值内侧，但已贴近账户风控边界，故下调到 8 只。
  2026-12-11 04:38 用户授权「适度缩短冷却」：轮间 45 → 35 分钟（≈312 只/天），
  同时把「受阻冷却」反向加长到 60 分钟——正常路径提速，异常路径加重惩罚。
  2026-12-14 20:06 用户再次授权：轮间 35 → 20 分钟（≈528 只/天）。
  2026-12-15 20:38 用户授权回退：轮间 20 → 35 分钟（≈313 只/天）。
    回退原因：提速约 22 小时后（约 520 只）站点开始对登录态多数产品页返回伪 404，
    匿名访问同一 URL 仍 200。疑似触达账号级查看额度/风控，故恢复 35 分钟节拍；
    同时 404 不再视为「已下架空样本」，只记 failed 并触发 repeated-404 停轮报警。
  只压缩轮间静默期，单轮突发仍为 8 只；回滚条件见 ROUND_PAUSE_MIN 处注释。
  探测若被限流，冷却后重试；连续 MAX_CONSEC_FAIL 次仍失败则整体退出。

断点续跑：进度落在 funds.db::private_performance_progress，中断后重跑自动跳过已成功项。
单实例锁：_probe/crawl_loop.lock，O_CREAT|O_EXCL 原子创建（防同秒双启动并发请求）。
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path

from priority_queue import PRIORITY_LABEL, build_order_sql

ROOT = Path(r"D:\mysw\私募排排")
PYEXE = ROOT / ".venv" / "Scripts" / "python.exe"
PY315 = Path(r"C:\Python315\python.exe")
DB = ROOT / "data" / "funds.db"
OUT = ROOT / "_probe"
LOCK = OUT / "crawl_loop.lock"
STATE = OUT / "crawl_loop_state.json"
LOG = OUT / "crawl_loop.log"

CDP = "http://127.0.0.1:9222"

PROBE_COUNT = 1            # 每轮探测只数
# 续采只数：两次独立实测均指向「每轮 10 只是安全上限，第 11 只必触发」——
#   07:03 批次：10 只连续通过，无提示；
#   07:15 本轮：探测 1 + 续采 9 成功后，第 11 只 HF00007380 报 AccessBlocked，
#               且账号随即进入短信验证态（需人工解封）。
# 结论：10 只虽在阈值内侧，但距账户风控边界过近。用户已同意降低每日目标，
# 故 07:20 起下调为 7，使「探测 1 + 续采 7 = 8 只/轮」，配合 45 分钟轮间隔 ≈ 250 只/天。
FOLLOW_COUNT = 7
# 轮间暂停：12-11 04:38 由 45 → 35 分钟；12-14 20:06 用户授权再降至 20 分钟。
#   2026-12-15 20:38 用户授权回退至 35 分钟（≈313 只/天）：20 分钟节拍运行约 22 小时
#   （约 520 只）后，登录态下多数产品页返回伪 404（匿名仍 200），疑似账号级查看额度受限。
#   历史风控边界（两次实测）：
#     - 10 只 / 30 分钟：第 11 只 HF00007380 触发 AccessBlocked，账号转短信验证；
#     - 8 只 / 45 分钟：连续 27 轮（约 20 小时）零风控。
#   恢复 35 分钟后仍需观察；若再出现 blocked 或 repeated_404，优先考虑 45 分钟或日上限。
#   日均产能 312 → 约 528 → 约 313 只（DAILY_CAPACITY 由参数自动推导）。
ROUND_PAUSE_MIN = 35
# 受阻冷却：一旦真的被限流/前置检查未通过，冷却时间不减反增（45 → 60 分钟）。
#   逻辑是「正常节奏缩短、异常惩罚加重」，把缩短的风险只放在无异常路径上。
BLOCK_PAUSE_MIN = 60
DELAY = 10.0
TIMEOUT = 30
MAX_CONSEC_FAIL = 6        # 连续失败上限（6 次 × 60 分钟受阻冷却 = 6 小时）
ZERO_PROGRESS_LIMIT = 3    # 连续零进展轮次上限（每轮 20 分钟静默，3 轮≈1 小时即熔断）
POSTPROCESS_EVERY = 5      # 每 N 轮做一次合并 + 重算（仅用于 policy 展示）
# 真正的重算触发条件：每新增 N 只成功产品。
# 原先按 round_no % 5 触发，但 round_no 每次启动都从 1 重新计数，一旦中途重启
# （改参数、验证恢复），永远到不了第 5 轮，指标就永远不刷新。改为按成功数累计，跨重启有效。
POSTPROCESS_EVERY_FUNDS = 40
MARK = OUT / "postprocess_marker.json"
REPORTS = OUT / "reports"          # 每轮总结报告：按日归档 + latest.md
LATEST_JSON = OUT / "latest_round.json"
ALERT_404 = OUT / "ALERT_repeated_404.json"   # repeated-404 停轮报警落盘
ROUND_EXEC_MIN = 1.8               # 实测单轮采集耗时（探测 + 续采，约 1.8~2.0 分钟）
# 日均产能按参数推导，而不是硬编码。教训：12-11 把 45 分钟改成 35 分钟后，
# 报告里的 ETA 仍按旧的 240 只/天计算，连续给出了偏差 30% 的"15.5 天"。
DAILY_CAPACITY = int(1440 / (ROUND_PAUSE_MIN + ROUND_EXEC_MIN) * (PROBE_COUNT + FOLLOW_COUNT))

# 核心域优先队列（2026-12-11 19:05 口径修正后）。
#   用户确认为核心研究域：量化指增 / 宏观策略 / 多策略多资产。
#   判定改为读站点结构化字段 third_strategy / second_strategy，不再按产品名称猜测：
#   名称口径只能识别 331 只指增，策略字段能识别 531 只（漏掉的 237 只多为
#   红利指增、其他指增，名称里没有"指增"二字）；且名称口径完全未覆盖宏观策略
#   与复合策略。三域并集 1,261 只，待采 934 只，约 3.0 天到位。
#   实现（19:45 改为分域顺序）：域分层作排序键第一位，指增→复合→宏观→其余，
#   域内仍按成立日升序；三域采完后该键恒为 3，顺序自动退回纯 inception，
#   不需要额外的开关状态。这样量化指增可单独整块到位，不必等另两域。
#   口径唯一定义在 priority_queue.py，与 performance_history.py --order core 共用。
PRIORITY_ORDER = True

MARKERS = (
    "账户安全验证", "访问频率过高", "异常浏览行为", "短信验证",
    "立即验证", "登录后查看", "立即登录",
)
BLOCK_PATTERNS = (
    # 数字必须带 HTTP 语境，否则 "403 dates"（某只产品正好 403 个点）会被当成 HTTP 403。
    # 2026-12-10 15:13 实测反例：7 只全部成功、rc=0，只因明细行 "[4/7] HF0000C8SO: 403 dates"
    # 被判 follow_blocked。
    r"\b(?:http|status|status_code|code|返回|响应|error)\W{0,6}(?:403|429)\b",
    r"\b(?:403|429)\s*(?:forbidden|too\s+many\s+requests)",
    r"访问频率过高",
    r"账户安全验证",
    r"异常浏览行为",
    r"短信验证",
    r"请先?登录",
    r"登录后查看",
    r"登录已失效",
    r"未登录",
)
# 限流/风控判定必须要求"明确"证据，不能用裸子串匹配。
# 2026-12-10 08:15 实测反例：探测完全成功（rc=0，1 只 / 596 点，stdout 无任何风控文案），
# 却因汇总 JSON 里 "total_success": 1403 含子串 "403" 被判 blocked=True，白等 45 分钟冷却。
# 裸 "登录" 同理会被"已登录/登录成功"之类正常文案命中，故一律改为完整短语。
BLOCK_RE = re.compile("|".join(BLOCK_PATTERNS), re.IGNORECASE)


def stamp() -> str:
    return datetime.now().isoformat(timespec="seconds")


def log(msg: str) -> None:
    line = f"[{stamp()}] {msg}"
    print(line, flush=True)
    try:
        OUT.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception:                                   # noqa: BLE001
        pass


def preflight() -> tuple[bool, str]:
    """只读当前页面：要求站点页面恰好 1 个、且无可见风险提示。

    不导航、不发站点请求。会顺手关闭无标题的 about:blank 空页——它们无内容可丢，
    但会把「标签页恰好 1 个」这条硬性检查卡死，导致循环空转。

    仍严格要求站点页面唯一：多个 simuwang 标签页时，采集脚本可能复用错页面。
    """
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:                            # noqa: BLE001
        return False, f"playwright 不可用: {exc}"
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.connect_over_cdp(CDP)
            contexts = browser.contexts
            if not contexts:
                return False, "CDP 已连接但没有浏览器上下文"
            ctx = contexts[0]

            cleaned = 0
            for item in list(ctx.pages):
                try:
                    if item.url == "about:blank" and not item.title():
                        item.close()
                        cleaned += 1
                except Exception:                       # noqa: BLE001
                    pass

            pages = ctx.pages
            site = [p for p in pages if "simuwang.com" in p.url]
            if not site:
                return False, f"没有站点标签页（当前 {len(pages)} 个）"
            if len(site) > 1:
                return False, (
                    f"站点标签页有 {len(site)} 个，要求恰好 1 个，"
                    "请关闭多余的产品页后重试"
                )
            page = site[0]
            hits = []
            for m in MARKERS:
                try:
                    n = page.get_by_text(m, exact=False).filter(visible=True).count()
                    if n:
                        hits.append(f"{m}x{n}")
                except Exception:                       # noqa: BLE001
                    pass
            if hits:
                return False, "可见风险提示：" + ", ".join(hits)
            note = f"清理空页 {cleaned} 个；" if cleaned else ""
            return True, f"{note}站点页 1 个：{page.url[:80]}"
    except Exception as exc:                            # noqa: BLE001
        return False, f"CDP 连接失败: {exc}"


def snapshot() -> dict:
    con = sqlite3.connect(DB)
    try:
        dist = dict(con.execute(
            "SELECT status, COUNT(*) FROM private_performance_progress GROUP BY status"
        ).fetchall())
        total = con.execute(
            "SELECT COUNT(*) FROM funds WHERE fund_type='私募'").fetchone()[0]
        rows = con.execute(
            "SELECT COUNT(*) FROM private_performance_history").fetchone()[0]
        success = dist.get("success", 0)
        empty = dist.get("empty", 0)
        return {
            "private_total": total,
            "success": success,
            "empty": empty,
            "failed": dist.get("failed", 0),
            "pending": total - success - empty,
            "history_rows": rows,
        }
    finally:
        con.close()


def next_pending_fund() -> str | None:
    """取下一个待采产品：核心域优先，组内按「业绩年限从长到短」。

    排序口径（与 performance_history.py --order core 完全一致，定义见
    priority_queue.py）：
      1. 核心域（量化指增 / 宏观策略 / 多策略多资产）排 0，其余排 1；
         核心域采完后该键恒为 1，顺序自动退回纯 inception —— 不需要额外的
         开关状态，也不会有「队列采空后停住」的风险；
      2. inception_date 升序 —— 成立越早、可核算的历史越长，越先采；
      3. 成立日期缺失的排最后（实测待采全部有日期，该分支仅作兜底）；
      4. fund_id 兜底，保证顺序稳定、断点续跑可复现。

    注意：这里只决定「探测的那 1 只」，续采 7 只由 performance_history.py
    自行排序；两处必须用同一口径，否则探测与续采会错位。
    """
    con = sqlite3.connect(DB)
    try:
        row = con.execute(
            f"""SELECT f.fund_id FROM funds f
               LEFT JOIN private_performance_progress p ON p.fund_id=f.fund_id
               WHERE f.fund_type='私募'
                 AND (p.status IS NULL OR p.status='failed')
               {build_order_sql(PRIORITY_ORDER)}
               LIMIT 1"""
        ).fetchone()
        return row[0] if row else None
    finally:
        con.close()


def _trailing_summary(text: str) -> dict | None:
    """从采集脚本 stdout 里取出末尾的汇总 JSON，失败返回 None。"""
    idx = text.rfind('{\n  "finished_at"')
    if idx < 0:
        idx = text.rfind("{")
    if idx < 0:
        return None
    try:
        payload = json.loads(text[idx:])
    except Exception:                                   # noqa: BLE001
        return None
    return payload if isinstance(payload, dict) else None


def run_stage(name: str, cmd: list[str], timeout: int) -> dict:
    t0 = time.time()
    log(f"  -> {name} 启动")
    try:
        proc = subprocess.run(
            cmd, cwd=str(ROOT), capture_output=True, text=True,
            timeout=timeout, encoding="utf-8", errors="replace",
        )
    except subprocess.TimeoutExpired:
        log(f"  -> {name} 超时 {round(time.time()-t0,1)}s")
        return {"stage": name, "status": "timeout", "blocked": True,
                "elapsed_s": round(time.time() - t0, 1)}
    except Exception as exc:                            # noqa: BLE001
        log(f"  -> {name} 启动失败: {exc}")
        return {"stage": name, "status": "error", "blocked": False,
                "elapsed_s": round(time.time() - t0, 1),
                "stderr": f"{type(exc).__name__}: {exc}"}

    elapsed = round(time.time() - t0, 1)
    blob = (proc.stdout or "") + (proc.stderr or "")
    summary = _trailing_summary(proc.stdout or "")
    blocked = BLOCK_RE.search(blob) is not None
    # 强证据优先：采集脚本每轮结束会打印汇总 JSON（processed/success/failed）。
    # 若汇总显示 failed==0 且确有成功项，则本轮不存在被拦截的产品，
    # 无论文本里出现了什么数字或提示词，都判为未受限流。
    # 这是"以结构化结果推翻文本猜测"的兜底，专治计数里恰好出现 403/429 的误报。
    if blocked:
        if summary is not None and summary.get("failed", 1) == 0 \
                and summary.get("success", 0) > 0:
            blocked = False
            log("  -> 汇总 JSON 显示 failed=0 且有成功项，覆盖率判定为未限流")
    log(f"  -> {name} 结束 rc={proc.returncode} 耗时={elapsed}s blocked={blocked}")
    return {
        "stage": name,
        "status": "ok" if proc.returncode == 0 else "nonzero",
        "returncode": proc.returncode,
        "elapsed_s": elapsed,
        "blocked": blocked,
        "summary": summary,
        "stdout_tail": (proc.stdout or "")[-800:],
        "stderr_tail": (proc.stderr or "")[-400:],
    }


def crawl_cmd(extra: list[str]) -> list[str]:
    order = "core" if PRIORITY_ORDER else "inception"
    return [
        str(PYEXE), "performance_history.py", "--cdp-url", CDP,
        "--batch-size", "1", "--chart-mode", "--order", order,
        "--delay", str(DELAY), "--timeout", str(TIMEOUT),
        *extra,
    ]


def acquire_lock() -> bool:
    """原子创建锁文件。

    早期实现是「先 exists() 再 write_text()」，两步之间没有原子性：
    同一秒内启动的两个进程会同时通过检查、同时写锁、双双开始采集，
    直接把站点请求速率翻倍（2026-12-10 07:19:34 实测发生过一次）。
    改用 O_CREAT|O_EXCL，由内核保证只有一个进程创建成功。
    """
    OUT.mkdir(parents=True, exist_ok=True)
    for _ in range(2):
        try:
            fd = os.open(str(LOCK), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                pid = int(LOCK.read_text(encoding="utf-8").strip() or "0")
            except Exception:                           # noqa: BLE001
                pid = 0
            if pid and pid != os.getpid() and _pid_alive(pid):
                log(f"已有实例在运行 (PID={pid})，本次启动退出")
                return False
            log(f"发现陈旧锁 (PID={pid})，已清理")
            try:
                LOCK.unlink(missing_ok=True)
            except Exception:                           # noqa: BLE001
                return False
            continue                                    # 清理后重试一次
        else:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(str(os.getpid()))
            return True
    return False


def _pid_alive(pid: int) -> bool:
    try:
        out = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
            capture_output=True, text=True, timeout=10,
            encoding="utf-8", errors="replace",
        )
        # 必须精确匹配 PID 列，避免内存数字里恰好含有该 PID 造成误判
        return re.search(rf"\s{pid}\s", out.stdout or "") is not None
    except Exception:                                   # noqa: BLE001
        return False


def release_lock() -> None:
    try:
        LOCK.unlink(missing_ok=True)
    except Exception:                                   # noqa: BLE001
        pass


def write_state(state: dict) -> None:
    try:
        STATE.write_text(
            json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:                                   # noqa: BLE001
        pass


def sleep_with_log(minutes: float, reason: str) -> None:
    total = int(minutes * 60)
    log(f"暂停 {minutes:.0f} 分钟（{reason}），至 {datetime.fromtimestamp(time.time()+total):%H:%M:%S}")
    # 分片休眠，便于中途观察与优雅退出
    step = 60
    slept = 0
    while slept < total:
        chunk = min(step, total - slept)
        time.sleep(chunk)
        slept += chunk
        if slept % 600 == 0:
            log(f"  暂停中… 已 {slept//60} 分钟 / {minutes:.0f} 分钟")


def align_restart_pace(state: dict) -> None:
    """重启后对齐上一轮节拍，避免「重启即开跑」把单位时间请求量翻倍。

    历史教训：改参数/恢复验证后重启，新进程立刻进入探测，而上一轮刚在 1 分钟前
    结束，瞬时速率从「8 只/45 分钟」变成「16 只/2 分钟」，正是触发风控的形态。
    """
    rounds = state.get("rounds") or []
    if not rounds:
        return
    fin = rounds[-1].get("finished_at")
    if not fin:
        return
    try:
        elapsed = time.time() - datetime.fromisoformat(fin).timestamp()
    except Exception:                                   # noqa: BLE001
        return
    gap = ROUND_PAUSE_MIN * 60 - elapsed
    if gap >= 60:
        sleep_with_log(gap / 60.0, "重启对齐上一轮节拍")


def _three_year_cutoff() -> str:
    """成立日 ≤ 该日期的产品，视为具备 ≥3 年可核算业绩。"""
    today = datetime.now().date()
    try:
        return today.replace(year=today.year - 3).isoformat()
    except ValueError:                                  # 2 月 29 日
        return today.replace(year=today.year - 3, day=28).isoformat()


def write_repeated_404_alert(rd: dict) -> None:
    """repeated-404 停轮报警落盘：供人工/外部脚本查看，不参与采集逻辑。"""
    try:
        summary = (rd.get("follow") or {}).get("summary") or {}
        payload = {
            "at": stamp(),
            "round": rd.get("round"),
            "started_at": rd.get("started_at"),
            "finished_at": rd.get("finished_at"),
            "not_found": summary.get("not_found"),
            "delta": rd.get("delta"),
            "message": (
                "单轮内累计多条产品页返回 HTTP 404（找不到该基金产品）；"
                "匿名访问同一 URL 为 200，疑似账号访问受限（非产品下架）。"
                "已提前停轮、未写入空样本，循环退出，需人工核验账号状态后再启动。"
            ),
        }
        ALERT_404.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        log(f"报警文件已写入 {ALERT_404.name}")
    except Exception as exc:                            # noqa: BLE001
        log(f"报警文件写入失败（不影响停轮）: {type(exc).__name__}: {exc}")


def write_round_report(rd: dict) -> None:
    """把本轮结果落成一份可直接阅读的总结报告。

    三处产物：
      - reports/YYYY-MM-DD.md   按日追加，用于全天复盘
      - reports/latest.md       覆盖写，永远是最近一轮
      - latest_round.json       机器可读摘要，外部监听器靠它判断"是否出现新轮次"
    报告生成失败不得影响采集，全部异常吞掉。
    """
    try:
        REPORTS.mkdir(parents=True, exist_ok=True)
        start = rd.get("started_at") or ""
        con = sqlite3.connect(DB)
        try:
            funds = con.execute(
                """SELECT p.fund_id, f.fund_name, f.inception_date, p.status, p.rows
                   FROM private_performance_progress p
                   LEFT JOIN funds f ON f.fund_id=p.fund_id
                   WHERE p.captured_at >= ? ORDER BY p.captured_at""",
                (start,)).fetchall()
            after = snapshot()
            pend = con.execute(
                """SELECT COUNT(*) FROM funds f
                   LEFT JOIN private_performance_progress p ON p.fund_id=f.fund_id
                   WHERE f.fund_type='私募'
                     AND (p.status IS NULL OR p.status='failed')""").fetchone()[0]
            pend3 = con.execute(
                """SELECT COUNT(*) FROM funds f
                   LEFT JOIN private_performance_progress p ON p.fund_id=f.fund_id
                   WHERE f.fund_type='私募'
                     AND (p.status IS NULL OR p.status='failed')
                     AND f.inception_date <= ?""",
                (_three_year_cutoff(),)).fetchone()[0]
        finally:
            con.close()

        delta = rd.get("delta") or {}
        outcome = rd.get("outcome", "unknown")
        label = {"ok": "正常", "follow_blocked": "续采期被限流",
                 "probe_blocked": "探测被限流",
                 "repeated_404": "重复 404 报警（已停轮）"}.get(outcome, outcome)
        done_total = after["success"] + after["empty"]
        pct = 100.0 * done_total / after["private_total"] if after["private_total"] else 0.0
        eta_all = pend / DAILY_CAPACITY
        eta_3y = pend3 / DAILY_CAPACITY

        lines = [
            f"## 第 {rd.get('round')} 轮 · {start[11:19]} → "
            f"{(rd.get('finished_at') or '')[11:19] or '—'} · 状态：{label}",
            "",
            f"- 本轮：成功 **{delta.get('success', 0)}** / 空 "
            f"{delta.get('empty', 0)} / 失败 {delta.get('failed', 0)}，"
            f"净值点 **+{delta.get('history_rows', 0):,}**",
            f"- 累计：成功 **{after['success']:,}** / {after['private_total']:,}"
            f"（{pct:.1f}%，含空 {after['empty']}），待采 **{pend:,}**，"
            f"净值点 **{after['history_rows']:,}**",
            f"- 预计：全量约 **{eta_all:.1f} 天**；其中 ≥3 年业绩的 {pend3:,} 只约 "
            f"**{eta_3y:.1f} 天**（按 {DAILY_CAPACITY} 只/天）",
        ]
        if funds:
            lines.append("- 明细：")
            for fid, name, incep, status, nrows in funds:
                nm = (name or "")[:18]
                lines.append(
                    f"  - `{fid}` {nm} 成立 {incep or '—'} · {status} {nrows} 点")
        else:
            lines.append("- 明细：本轮无入库记录")
        if outcome != "ok":
            if outcome == "repeated_404":
                lines.append(
                    "- ⚠️ 报警：本轮累计多只产品页返回 404（疑似账号访问受限），"
                    "已停轮、未写入空样本；循环已退出，需人工核验账号状态后再启动"
                )
            else:
                lines.append(f"- ⚠️ 异常：{label}，已按策略冷却后重试")

        text = "\n".join(lines) + "\n"
        day_file = REPORTS / f"{datetime.now():%Y-%m-%d}.md"
        with day_file.open("a", encoding="utf-8") as fh:
            fh.write(text + "\n")
        (REPORTS / "latest.md").write_text(text, encoding="utf-8")
        LATEST_JSON.write_text(json.dumps({
            "round": rd.get("round"),
            "started_at": rd.get("started_at"),
            "finished_at": rd.get("finished_at"),
            "outcome": outcome,
            "delta": delta,
            "cumulative": after,
            "pending": pend,
            "pending_3y": pend3,
            "eta_days_all": round(eta_all, 1),
            "eta_days_3y": round(eta_3y, 1),
            "funds": [f[0] for f in funds],
            "markdown": text,
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        log(f"  总结报告已写入 {day_file.name}")
    except Exception as exc:                            # noqa: BLE001
        log(f"  总结报告生成失败（不影响采集）: {type(exc).__name__}: {exc}")


def postprocess_due(success_now: int) -> bool:
    """是否该做一次合并 + 指标重算。

    以「上次重算时的成功数」为基准，累计新增达标即触发；基准落在
    `_probe/postprocess_marker.json`，重启不清零。基准文件缺失时（首次运行）
    只写入基准、不立即触发，避免启动瞬间跑一次全量重算。
    """
    try:
        mark = int(json.loads(
            MARK.read_text(encoding="utf-8")).get("success_at", success_now))
    except Exception:                                   # noqa: BLE001
        try:
            MARK.write_text(json.dumps(
                {"success_at": success_now, "at": stamp()},
                ensure_ascii=False), encoding="utf-8")
        except Exception:                               # noqa: BLE001
            pass
        return False
    return success_now - mark >= POSTPROCESS_EVERY_FUNDS


def postprocess(state: dict) -> None:
    log("执行合并与指标重算")
    s1 = run_stage("integrate", [str(PYEXE), "-m", "portfolio_system.integrate", "--build"], 1800)
    state.setdefault("rounds", [])
    state["last_postprocess"] = {"at": stamp(), "integrate": s1["status"]}
    if s1["status"] == "ok":
        s2 = run_stage("recompute", [str(PY315), "-m", "portfolio_system.analytics", "compute"], 3600)
        state["last_postprocess"]["recompute"] = s2["status"]
    try:
        success_now = snapshot()["success"]
        MARK.write_text(json.dumps(
            {"success_at": success_now, "at": stamp()},
            ensure_ascii=False), encoding="utf-8")
        state["last_postprocess"]["success_at"] = success_now
    except Exception:                                   # noqa: BLE001
        pass
    write_state(state)


def main() -> int:
    if not acquire_lock():
        return 1

    state: dict = {
        "started_at": stamp(),
        "policy": {
            "probe": PROBE_COUNT, "follow": FOLLOW_COUNT,
            "pause_min": ROUND_PAUSE_MIN, "delay": DELAY,
            "max_consec_fail": MAX_CONSEC_FAIL,
            "postprocess_every": POSTPROCESS_EVERY,
        },
        "rounds": [],
        "stop_reason": None,
    }
    # 轮次编号跨重启连续：继承上次 state 文件的 rounds，报告/日志才能对齐。
    # 否则每次重启都从「第 1 轮」重来，报告序号失去意义（今日已发生 4 次）。
    try:
        prev = json.loads(STATE.read_text(encoding="utf-8"))
        if isinstance(prev.get("rounds"), list):
            state["rounds"] = prev["rounds"]
    except Exception:                                   # noqa: BLE001
        pass
    consec_fail = 0
    consec_zero = 0
    round_no = max([r.get("round") or 0 for r in state["rounds"]] + [0])
    exit_code = 0

    try:
        base = snapshot()
        log(f"启动：待采 {base['pending']:,} / 名录 {base['private_total']:,}, "
            f"已成功 {base['success']:,}, 净值点 {base['history_rows']:,}")
        state["baseline"] = base
        write_state(state)

        align_restart_pace(state)

        while True:
            now = snapshot()
            if now["pending"] <= 0:
                state["stop_reason"] = "all_done"
                log("全部待采产品已处理完毕")
                break

            round_no += 1
            log(f"===== 第 {round_no} 轮开始  待采 {now['pending']:,} =====")
            rd: dict = {"round": round_no, "started_at": stamp(), "pending_before": now["pending"]}

            ok, why = preflight()
            rd["preflight"] = {"ok": ok, "detail": why}
            if not ok:
                log(f"前置检查未通过：{why}")
                rd["outcome"] = "preflight_blocked"
                state["rounds"].append(rd)
                consec_fail += 1
                if consec_fail >= MAX_CONSEC_FAIL:
                    state["stop_reason"] = f"preflight_failed_{consec_fail}_times"
                    log(f"前置检查连续失败 {consec_fail} 次，整体退出")
                    break
                write_state(state)
                sleep_with_log(BLOCK_PAUSE_MIN, "前置检查未通过，冷却")
                continue

            probe_id = next_pending_fund()
            if not probe_id:
                state["stop_reason"] = "no_pending_fund"
                break
            rd["probe_id"] = probe_id
            log(f"探测产品：{probe_id}")

            s_probe = run_stage(
                "probe", crawl_cmd(["--fund-id", probe_id, "--limit", str(PROBE_COUNT)]), 1800)
            rd["probe"] = s_probe

            if s_probe["blocked"] or s_probe["status"] in ("timeout", "error"):
                log("探测被限流或失败，进入冷却")
                rd["outcome"] = "probe_blocked"
                state["rounds"].append(rd)
                consec_fail += 1
                if consec_fail >= MAX_CONSEC_FAIL:
                    state["stop_reason"] = f"probe_failed_{consec_fail}_times"
                    log(f"探测连续失败 {consec_fail} 次，整体退出")
                    break
                write_state(state)
                sleep_with_log(BLOCK_PAUSE_MIN, "探测受阻冷却")
                continue

            consec_fail = 0
            log(f"探测通过，开始续采 {FOLLOW_COUNT} 只")
            s_follow = run_stage(
                "follow", crawl_cmd(["--limit", str(FOLLOW_COUNT)]), 3600)
            rd["follow"] = s_follow

            after = snapshot()
            rd["delta"] = {
                "success": after["success"] - now["success"],
                "empty": after["empty"] - now["empty"],
                "failed": after["failed"] - now["failed"],
                "history_rows": after["history_rows"] - now["history_rows"],
                "pending": now["pending"] - after["pending"],
            }
            rd["pending_after"] = after["pending"]
            rd["finished_at"] = stamp()

            probe_sum = s_probe.get("summary") or {}
            follow_sum = s_follow.get("summary") or {}
            rd["not_found"] = {
                "probe": probe_sum.get("not_found", 0),
                "follow": follow_sum.get("not_found", 0),
            }
            if probe_sum.get("repeated_404") or follow_sum.get("repeated_404"):
                rd["outcome"] = "repeated_404"
                state["rounds"].append(rd)
                state["cumulative"] = after
                state["stop_reason"] = "repeated_404_suspected_access_restricted"
                log(
                    f"⚠️ 报警：第 {round_no} 轮累计 "
                    f"{rd['not_found']['probe'] + rd['not_found']['follow']} "
                    "只产品页返回 HTTP 404（疑似账号访问受限，非产品下架）；"
                    "已提前停轮、未写入空样本；循环退出，待人工核验账号状态后再启动"
                )
                write_state(state)
                write_round_report(rd)
                write_repeated_404_alert(rd)
                break

            if s_follow["blocked"]:
                rd["outcome"] = "follow_blocked"
                consec_fail += 1
                log(f"续采期间触发限流，本轮增量 {rd['delta']}")
            else:
                rd["outcome"] = "ok"
                log(f"本轮完成，增量 {json.dumps(rd['delta'], ensure_ascii=False)}")

            state["rounds"].append(rd)
            state["cumulative"] = after
            write_state(state)
            write_round_report(rd)

            # 零产出熔断：2026-12-15 18:27 起，7 只下架产品（详情页 404）被反复重试，
            # 4 轮各耗时 22 秒却零成功零空，且 failed 增量只在第一轮出现，后续 delta 全 0，
            # 原有的 blocked/连续失败判定全都不触发 → 循环"空转"1.5 小时无人察觉。
            # 判据只看"本轮是否有任何终态进展（成功或空）"，连续 3 轮即停并写明原因。
            if rd["delta"]["success"] == 0 and rd["delta"]["empty"] == 0:
                consec_zero += 1
                log(f"本轮零进展（连续 {consec_zero} 轮），待采 {rd['delta']['pending']:+d}")
                if consec_zero >= ZERO_PROGRESS_LIMIT:
                    state["stop_reason"] = f"zero_progress_{consec_zero}_times"
                    log("连续零进展，整体退出（检查页面结构/下架样本）")
                    break
            else:
                consec_zero = 0

            if rd["delta"]["success"] > 0 and postprocess_due(after["success"]):
                postprocess(state)

            if s_follow["blocked"] and consec_fail >= MAX_CONSEC_FAIL:
                state["stop_reason"] = f"follow_blocked_{consec_fail}_times"
                log(f"连续 {consec_fail} 轮触发限流，整体退出")
                break

            sleep_with_log(ROUND_PAUSE_MIN, "轮间暂停")

        # 收尾
        final = snapshot()
        state["final"] = final
        if final["history_rows"] > 0:
            postprocess(state)
        log(f"结束：累计成功 {final['success']:,}，待采 {final['pending']:,}，"
            f"净值点 {final['history_rows']:,}")
    except KeyboardInterrupt:
        state["stop_reason"] = "interrupted"
        log("收到中断信号，写入状态后退出")
    except Exception:                                   # noqa: BLE001
        state["stop_reason"] = "unexpected_exception"
        state["traceback"] = traceback.format_exc()[-2000:]
        log("未预期异常，写入状态后退出")
        exit_code = 5
    finally:
        state["finished_at"] = stamp()
        write_state(state)
        release_lock()
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
