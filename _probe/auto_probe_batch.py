"""定时探测批次：前置检查 -> 单只探测 -> 小批次续采 -> 合并 -> 重算 -> 报告。

严格遵循《私募排排历史净值采集交接说明》：
- 不绕过验证码/短信验证/账户安全验证；
- 单浏览器、单标签页、单路请求、--batch-size 1；
- 出现限流或验证提示立即停止，不自动重试；
- 不做全量、不使用 --restart。

批次规模：文档既称「连续 10-12 只触发限流」又允许单批 20 只，取保守侧
——单只成功后续采 9 只，合计 10 只。

v2 加固（依据复核意见）：
1. 前置检查严格要求标签页数为 1；
2. subprocess 超时异常捕获，任何路径都写报告；
3. 批次完成后串行执行统一库合并与指标重算（失败不影响采集结论记录）。
"""
from __future__ import annotations

import json
import sqlite3
import subprocess
import time
import traceback
from datetime import datetime
from pathlib import Path

ROOT = Path(r"D:\mysw\私募排排")
PYEXE = ROOT / ".venv" / "Scripts" / "python.exe"
PY315 = Path(r"C:\Python315\python.exe")
DB = ROOT / "data" / "funds.db"
OUT = ROOT / "_probe"

PROBE_ID = "HF000071T5"
FOLLOW_LIMIT = 9          # 合计 10 只
CDP = "http://127.0.0.1:9222"

MARKERS = (
    "账户安全验证", "访问频率过高", "异常浏览行为", "短信验证",
    "立即验证", "登录后查看", "立即登录",
)
BLOCK_TOKENS = ("403", "429", "登录", "访问频率过高", "账户安全验证", "异常浏览行为")


def stamp() -> str:
    return datetime.now().isoformat(timespec="seconds")


def log(msg: str) -> None:
    print(f"[{stamp()}] {msg}", flush=True)


def preflight() -> tuple[bool, str]:
    """只读当前页面：要求单标签页、无可见风险提示。不导航、不发站点请求。"""
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:                      # noqa: BLE001
        return False, f"playwright 不可用: {exc}"

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.connect_over_cdp(CDP)
            contexts = browser.contexts
            if not contexts:
                return False, "CDP 已连接但没有浏览器上下文"
            pages = contexts[0].pages
            if len(pages) != 1:
                return False, (
                    f"标签页数为 {len(pages)}，要求恰好 1 个。"
                    "请关闭多余标签页（含 about:blank）后重跑。"
                )
            page = pages[0]
            if "simuwang.com" not in page.url:
                return False, f"唯一标签页不是站点页面：{page.url[:80]}"
            hits = []
            for m in MARKERS:
                try:
                    n = page.get_by_text(m, exact=False).filter(visible=True).count()
                    if n:
                        hits.append(f"{m}x{n}")
                except Exception:                 # noqa: BLE001
                    pass
            if hits:
                return False, "页面存在可见风险提示：" + ", ".join(hits)
            return True, f"单标签页、页面干净：{page.url[:80]}"
    except Exception as exc:                      # noqa: BLE001
        return False, f"CDP 连接失败: {exc}"


def run_stage(name: str, cmd: list[str], timeout: int) -> dict:
    log(f"开始 {name}（timeout={timeout}s）")
    t0 = time.time()
    try:
        proc = subprocess.run(
            cmd, cwd=str(ROOT), capture_output=True, text=True,
            timeout=timeout, encoding="utf-8", errors="replace",
        )
    except subprocess.TimeoutExpired as exc:
        elapsed = round(time.time() - t0, 1)
        out = exc.stdout or ""
        if isinstance(out, bytes):
            out = out.decode("utf-8", "replace")
        log(f"{name} 超时 {elapsed}s")
        return {
            "stage": name, "status": "timeout", "elapsed_s": elapsed,
            "blocked_signal": True,
            "stdout_tail": str(out)[-1500:], "stderr_tail": "TimeoutExpired",
        }
    except Exception as exc:                      # noqa: BLE001
        elapsed = round(time.time() - t0, 1)
        log(f"{name} 启动失败: {exc}")
        return {
            "stage": name, "status": "error", "elapsed_s": elapsed,
            "blocked_signal": False,
            "stdout_tail": "", "stderr_tail": f"{type(exc).__name__}: {exc}",
        }

    elapsed = round(time.time() - t0, 1)
    tail, err = (proc.stdout or "")[-1500:], (proc.stderr or "")[-800:]
    log(f"{name} 结束 rc={proc.returncode} 耗时={elapsed}s")
    if tail:
        log(f"{name} stdout 尾部:\n{tail}")
    if err:
        log(f"{name} stderr 尾部:\n{err}")
    blocked = any(t in (proc.stdout or "") + (proc.stderr or "") for t in BLOCK_TOKENS)
    return {
        "stage": name, "status": "ok" if proc.returncode == 0 else "nonzero",
        "returncode": proc.returncode, "elapsed_s": elapsed,
        "blocked_signal": blocked,
        "stdout_tail": tail, "stderr_tail": err,
    }


def snapshot() -> dict:
    con = sqlite3.connect(DB)
    try:
        dist = dict(con.execute(
            "SELECT status, COUNT(*) FROM private_performance_progress GROUP BY status"
        ).fetchall())
        total = con.execute("SELECT COUNT(*) FROM funds WHERE fund_type='私募'").fetchone()[0]
        rows = con.execute("SELECT COUNT(*) FROM private_performance_history").fetchone()[0]
        rng = con.execute(
            "SELECT MIN(data_date), MAX(data_date) FROM private_performance_history"
        ).fetchone()
        probe = con.execute(
            "SELECT status, rows, error, captured_at FROM private_performance_progress "
            "WHERE fund_id=?", (PROBE_ID,)
        ).fetchone()
        return {
            "status_dist": dist, "private_total": total,
            "history_rows": rows, "date_range": rng, "probe_state": probe,
            "pending": total - dist.get("success", 0) - dist.get("empty", 0),
        }
    finally:
        con.close()


def main() -> int:
    started = stamp()
    report: dict = {"started_at": started, "probe_id": PROBE_ID,
                    "follow_limit": FOLLOW_LIMIT, "stages": []}
    rc = 0
    try:
        before = snapshot()
        report["before"] = before
        log(f"采集前：success={before['status_dist'].get('success')} "
            f"empty={before['status_dist'].get('empty')} "
            f"failed={before['status_dist'].get('failed')} 待处理={before['pending']}")

        ok, why = preflight()
        report["preflight"] = {"ok": ok, "detail": why}
        log(f"前置检查：{'通过' if ok else '未通过'} - {why}")
        if not ok:
            report["aborted"] = "preflight"
            return 2

        s1 = run_stage("probe_one", [
            str(PYEXE), "performance_history.py", "--cdp-url", CDP,
            "--batch-size", "1", "--chart-mode", "--delay", "10", "--timeout", "30",
            "--fund-id", PROBE_ID, "--limit", "1",
        ], timeout=1800)
        report["stages"].append(s1)
        state = snapshot()
        report["after_probe"] = state
        log(f"探测后：{PROBE_ID} 状态={state['probe_state']}")

        if s1["blocked_signal"] or s1.get("status") != "ok":
            report["aborted"] = "probe_blocked_or_failed"
            rc = 3
            return rc

        time.sleep(30)
        s2 = run_stage("follow_batch", [
            str(PYEXE), "performance_history.py", "--cdp-url", CDP,
            "--batch-size", "1", "--chart-mode", "--delay", "10", "--timeout", "30",
            "--limit", str(FOLLOW_LIMIT),
        ], timeout=3600)
        report["stages"].append(s2)
        if s2["blocked_signal"] or s2.get("status") != "ok":
            report["aborted"] = (
                "follow_batch_blocked"
                if s2["blocked_signal"]
                else "follow_batch_failed"
            )
            rc = 4

        after = snapshot()
        report["after"] = after
        report["delta"] = {
            "success": after["status_dist"].get("success", 0) - before["status_dist"].get("success", 0),
            "empty": after["status_dist"].get("empty", 0) - before["status_dist"].get("empty", 0),
            "failed": after["status_dist"].get("failed", 0) - before["status_dist"].get("failed", 0),
            "history_rows": after["history_rows"] - before["history_rows"],
            "pending": before["pending"] - after["pending"],
        }
        log(f"采集增量：{json.dumps(report['delta'], ensure_ascii=False)}")

        # 阶段 3/4：仅在采集确有增量且未触发限流时执行。
        if report["delta"]["history_rows"] > 0 and not report.get("aborted"):
            s3 = run_stage("integrate", [
                str(PYEXE), "-m", "portfolio_system.integrate", "--build",
            ], timeout=1800)
            report["stages"].append(s3)
            if s3.get("status") == "ok":
                s4 = run_stage("recompute", [
                    str(PY315), "-m", "portfolio_system.analytics", "compute",
                ], timeout=3600)
                report["stages"].append(s4)
                if s4.get("status") != "ok":
                    report["postprocess_error"] = "recompute_failed"
                    rc = max(rc, 5)
            else:
                report["postprocess_error"] = "integrate_failed"
                rc = max(rc, 5)
        else:
            report["skipped_postprocess"] = "无新增净值点或已触发限流，跳过合并与重算"
            log(report["skipped_postprocess"])
        return rc
    except Exception:                             # noqa: BLE001
        report["aborted"] = "unexpected_exception"
        report["traceback"] = traceback.format_exc()[-2000:]
        log("未预期异常，写入报告后退出")
        return 5
    finally:
        report["finished_at"] = stamp()
        _write(report)


def _write(report: dict) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / f"auto_probe_{datetime.now():%Y%m%d_%H%M}.json"
    try:
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        log(f"报告已写入 {path}")
    except Exception as exc:                      # noqa: BLE001
        log(f"报告写入失败: {exc}")


if __name__ == "__main__":
    raise SystemExit(main())
