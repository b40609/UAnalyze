"""排程健康狀態：讀 `private/data/ops_status.json`，找出失敗、中斷、跑太久與太久沒跑的排程。

寫入端是 `ops_status.ps1`（六支排程腳本開頭與結尾各寫一次，純 PowerShell、離線）。這裡只讀：
- `build.py`：把狀態放進 `data.json`，並確保儀表板旁路檔 `ops_status.js` 存在。
- `notify.py --ops-catchup`：連網推播成功時，補報之前失敗或中斷、還沒成功推過的排程。
- 儀表板 `dashboard.html` 自己用同一套規則即時判斷（看的人打開頁面的當下才知道「太久沒跑」）。

用法（在 uanalyze-mcp 目錄）：
  python -X utf8 -m holdings.ops_status          # 列出目前有問題的排程；全部正常回 0，有問題回 1
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

from .portfolio import PRIVATE

STATUS_PATH = PRIVATE / "data" / "ops_status.json"
JS_NAME = "ops_status.js"
SCRIPT_PLACEHOLDER = "<!--__OPS_STATUS_JS__-->"
CATCHUP_MAX_AGE_DAYS = 14
RUNNING_GRACE_MINUTES = 180  # 排程沒寫 max_minutes 時，開始後超過這麼久還沒結束就算異常
LOAD_RETRIES = 4
LOAD_RETRY_WAIT_S = 0.15


def load(path: Path | None = None) -> dict[str, Any] | None:
    """讀狀態檔；檔案不存在或壞掉回 None（排程還沒跑過新版腳本時就是沒有）。"""
    p = Path(path) if path is not None else STATUS_PATH
    obj = None
    for attempt in range(LOAD_RETRIES):
        try:
            obj = json.loads(p.read_text(encoding="utf-8-sig"))
            break
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            # 排程腳本正好在改名換檔的那一瞬間會讀不到，稍等再試；一直讀不到才當作沒有
            if attempt + 1 < LOAD_RETRIES:
                time.sleep(LOAD_RETRY_WAIT_S)
    return obj if isinstance(obj, dict) and isinstance(obj.get("jobs"), dict) else None


def _parse(ts: Any) -> dt.datetime | None:
    if not isinstance(ts, str) or not ts:
        return None
    try:
        return dt.datetime.fromisoformat(ts).replace(tzinfo=None)
    except ValueError:
        return None


def _when(ts: Any) -> str:
    d = _parse(ts)
    return d.strftime("%m-%d %H:%M") if d else "時間不明"


def _run_text(label: str, rec: dict[str, Any]) -> str | None:
    """單一輪執行紀錄的問題描述；正常結束回 None。"""
    if rec.get("aborted"):
        return f"{label}：{_when(rec.get('started_at'))} 開始的那一輪沒有跑完（沒有結束紀錄）"
    code = rec.get("exit")
    if code not in (0, None):
        detail = str(rec.get("detail") or "").strip()
        return f"{label}：{_when(rec.get('started_at'))} 那一輪結束碼 {code}" + (f"（{detail}）" if detail else "")
    return None


def _jobs(status: dict[str, Any] | None) -> list[tuple[str, dict[str, Any]]]:
    jobs = (status or {}).get("jobs")
    if not isinstance(jobs, dict):
        return []
    return [(str(k), v) for k, v in jobs.items() if isinstance(v, dict)]


def problems(status: dict[str, Any] | None, now: dt.datetime | None = None) -> list[dict[str, Any]]:
    """目前狀態有問題的排程（每個排程最多一則）。規則與 dashboard.html 的 opsProblems 相同。"""
    now = now or dt.datetime.now()
    out: list[dict[str, Any]] = []
    for job, j in _jobs(status):
        label = str(j.get("label") or job)
        last = j.get("last") if isinstance(j.get("last"), dict) else None
        running = j.get("running") if isinstance(j.get("running"), dict) else None
        started = _parse((running or {}).get("started_at"))
        max_min = j.get("max_minutes") if isinstance(j.get("max_minutes"), (int, float)) else RUNNING_GRACE_MINUTES
        text = None
        kind = ""
        if started and (now - started).total_seconds() > max_min * 60:
            kind, text = "stuck", f"{label}：{_when(running.get('started_at'))} 開始後一直沒有結束紀錄"
        elif last and _run_text(label, last):
            kind, text = ("aborted" if last.get("aborted") else "failed"), _run_text(label, last)
        elif started is None:
            expect_h = j.get("expect_hours")
            ref = _parse((last or {}).get("finished_at")) or _parse((last or {}).get("started_at"))
            if isinstance(expect_h, (int, float)) and expect_h > 0 and ref and (now - ref).total_seconds() > expect_h * 3600:
                days = int((now - ref).total_seconds() // 86400)
                kind, text = "stale", f"{label}：已經 {days} 天沒有跑（上次 {_when((last or {}).get('finished_at') or (last or {}).get('started_at'))}）"
        if text:
            out.append({"job": job, "label": label, "kind": kind, "text": text, "log": j.get("log")})
    return out


def run_sig(job: str, rec: dict[str, Any]) -> str:
    """一輪執行的簽章：排程名＋開始時間。補報去重用。"""
    return f"{job}@{rec.get('started_at') or ''}"


def running_sig(status: dict[str, Any] | None, job: str) -> str | None:
    j = dict(_jobs(status)).get(job)
    running = (j or {}).get("running")
    if isinstance(running, dict) and running.get("started_at"):
        return run_sig(job, running)
    return None


def unreported(
    status: dict[str, Any] | None,
    reported: dict[str, Any] | None,
    now: dt.datetime | None = None,
    *,
    max_age_days: int = CATCHUP_MAX_AGE_DAYS,
    self_job: str = "",
) -> list[dict[str, Any]]:
    """之前失敗或中斷、還沒成功推過的執行紀錄（看每個排程最近 10 輪），由舊到新。

    開始後超過時限還沒有結束紀錄的那一輪也算（不必等它下次開跑才被標成中斷；每週才跑一次的排程會晚一週）。
    它之後被標成中斷時簽章相同（排程名＋開始時間），不會再報第二次。self_job 是呼叫這次推播的排程自己：它正在跑是正常的，不算。"""
    now = now or dt.datetime.now()
    seen = reported if isinstance(reported, dict) else {}
    out: list[dict[str, Any]] = []
    for job, j in _jobs(status):
        label = str(j.get("label") or job)
        running = j.get("running") if isinstance(j.get("running"), dict) else None
        run_started = _parse((running or {}).get("started_at"))
        max_min = j.get("max_minutes") if isinstance(j.get("max_minutes"), (int, float)) else RUNNING_GRACE_MINUTES
        if (job != self_job and run_started and (now - run_started).total_seconds() > max_min * 60
                and (now - run_started).days <= max_age_days):
            sig = run_sig(job, running)
            if sig not in seen:
                out.append({"job": job, "sig": sig, "started_at": running.get("started_at"),
                            "text": f"補報｜{label}：{_when(running.get('started_at'))} 開始後一直沒有結束紀錄"})
        for rec in j.get("history") or []:
            if not isinstance(rec, dict):
                continue
            text = _run_text(label, rec)
            sig = run_sig(job, rec)
            started = _parse(rec.get("started_at"))
            if not text or sig in seen or not started or (now - started).days > max_age_days:
                continue
            out.append({"job": job, "sig": sig, "text": f"補報｜{text}", "started_at": rec.get("started_at")})
    out.sort(key=lambda x: str(x["started_at"]))
    return out


def write_js(status_path: Path | None = None, js_path: Path | None = None) -> Path:
    """把狀態檔轉成儀表板旁路檔（`window.__OPS_STATUS__ = ...`）。沒有狀態檔時寫 null，讓頁面的 script 引用一定讀得到檔案。"""
    from .build import OUT  # 延後 import，避免與 build.py 互相 import

    target = Path(js_path) if js_path is not None else OUT / JS_NAME
    src = Path(status_path) if status_path is not None else STATUS_PATH
    status = load(src)
    payload = json.dumps(status, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    text = f"window.__OPS_STATUS__ = {payload};\n"
    tmp = target.with_name(f"{target.name}.tmp-{os.getpid()}")
    try:
        if target.exists() and ((status is None and src.exists()) or target.read_text(encoding="utf-8") == text):
            return target  # 內容沒變，或狀態檔暫時讀不到：保留排程腳本寫好的那份，不拿 null 蓋掉
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(text, encoding="utf-8")
        for attempt in range(LOAD_RETRIES):
            try:
                os.replace(tmp, target)
                break
            except PermissionError:  # 瀏覽器或排程腳本正好開著它
                if attempt + 1 == LOAD_RETRIES:
                    raise
                time.sleep(LOAD_RETRY_WAIT_S)
    except OSError as e:
        # 旁路檔寫不進去不能讓總表重建失敗；下一次排程結尾會再寫
        print(f"ops_status.js 沒有更新（{type(e).__name__}）", file=sys.stderr)
        tmp.unlink(missing_ok=True)
    return target


def script_tag(page_dir: Path, dashboard_root: Path) -> str:
    """本機儀表板頁面引用旁路檔的 script 標籤（子組合頁在下一層，要往上找）。"""
    rel = os.path.relpath(Path(dashboard_root) / JS_NAME, Path(page_dir)).replace(os.sep, "/")
    return f'<script src="{rel}"></script>'


def main(argv: list[str] | None = None) -> int:
    _ = argv
    status = load()
    if status is None:
        print(f"還沒有排程狀態檔：{STATUS_PATH}（六支排程腳本跑過一次後才會出現）")
        return 0
    found = problems(status)
    if not found:
        print(f"排程全部正常（{len(_jobs(status))} 支有紀錄）")
        return 0
    for p in found:
        print(f"- {p['text']}" + (f"（log：private\\data\\{p['log']}）" if p.get("log") else ""))
    return 1


if __name__ == "__main__":
    sys.exit(main())
