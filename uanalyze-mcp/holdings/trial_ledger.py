"""只增不減的研究試驗帳本（雜湊鏈 JSONL，純標準庫）。

用途：回答「到底試了幾組設定」，讓多重比較校正（stat_guard.multiple_testing_risk 的 Bonferroni）
有可信的次數來源，而不是由研究者或 agent 自己填一個數字。

設計：
- 每筆紀錄含時間、類別、策略識別、參數雜湊、資料指紋，以及前一筆雜湊與本筆雜湊（雜湊鏈）。
  任何一筆被改寫、或中間任一筆被刪除，`summarize_trials` 都會回報 chain_ok=False，校正次數改以保守倍數處理。
  限制：雜湊鏈沒有外部錨點，從尾端刪掉最後幾筆時驗證仍會通過，試驗次數會被低估（2026-12-08 探針實測）；
  要把這份帳本當成對外證據時，須另存筆數與末筆雜湊當錨點。
- 次數以「不重複參數組合」計：同一組設定重跑不會灌水，換任何一個參數就算新的一次試驗。
- 只由使用者觸發的入口（MCP 工具、本機伺服器、CLI）記錄；夜間固定預設的重跑不記錄。
- 預設位置 private/research/trial_ledger.jsonl，可用環境變數 OPENCIO_TRIAL_LEDGER 或參數覆寫
  （離線測試一律傳暫存路徑，不得寫入 private/）。

借鏡 Blave-TW/blave-agent（Apache-2.0）lib/iterate.py「輪數計數」思路，以雜湊鏈自行重寫。
"""
from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import json
import os
import threading
import time
from pathlib import Path
from typing import Any

import app_config
from .portfolio import PRIVATE

DEFAULT_TRIAL_LEDGER = PRIVATE / "research" / "trial_ledger.jsonl"
GENESIS_HASH = "0" * 64
# 帳本被竄改或讀不到時，多重比較次數改用的保守下限倍數（不宣稱「已校正」）
TAMPERED_TRIAL_MULTIPLIER = 10

_LOCK = threading.Lock()
_LOCK_TIMEOUT_S = 30.0


@contextlib.contextmanager
def _ledger_lock(path: Path, *, readonly: bool = False):
    """同時以執行緒鎖與跨程序檔案排他鎖保護讀寫，防止工作檯、CLI 與排程並行寫斷雜湊鏈。

    鎖檔固定置於帳本同目錄（`path.name + ".lock"`），確保不同 TEMP/TMPDIR 環境的程序共用同一把鎖。
    readonly=True 時絕不建立新鎖檔（避免唯讀查詢於正式資料目錄產生殘留檔），僅在鎖檔已存在時排隊取鎖。
    """
    lock_path = path.with_name(path.name + ".lock")
    if readonly:
        if not lock_path.exists():
            with _LOCK:
                yield
            return
        mode = "r+b"
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        mode = "a+b"
    with _LOCK, lock_path.open(mode) as lfh:
        if os.name == "nt":
            import msvcrt

            deadline = time.monotonic() + _LOCK_TIMEOUT_S
            while True:
                try:
                    lfh.seek(0)
                    msvcrt.locking(lfh.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"等待試驗帳本跨程序鎖逾時（{_LOCK_TIMEOUT_S}s）：{lock_path}") from None
                    time.sleep(0.02)
            try:
                yield
            finally:
                lfh.seek(0)
                msvcrt.locking(lfh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)


def default_ledger_path() -> Path:
    env = app_config.public_setting("TRIAL_LEDGER").strip()
    return Path(env) if env else DEFAULT_TRIAL_LEDGER


def _canonical(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def params_hash(params: dict[str, Any]) -> str:
    """參數字典的穩定雜湊（鍵排序後序列化；None 與空字串視為未設定而剔除）。"""
    clean = {k: v for k, v in sorted(params.items()) if v is not None and v != ""}
    return hashlib.sha256(_canonical(clean).encode("utf-8")).hexdigest()[:16]


def _entry_hash(body: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical(body).encode("utf-8")).hexdigest()


def _read_entries(path: Path) -> tuple[list[dict[str, Any]], list[str]]:
    entries: list[dict[str, Any]] = []
    problems: list[str] = []
    if not path.exists():
        return entries, problems
    with path.open("r", encoding="utf-8") as fh:
        for ln, line in enumerate(fh, start=1):
            s = line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
            except ValueError:
                problems.append(f"第 {ln} 行不是合法 JSON")
                continue
            if not isinstance(obj, dict):
                problems.append(f"第 {ln} 行不是物件")
                continue
            entries.append(obj)
    return entries, problems


def _verify_chain(entries: list[dict[str, Any]]) -> list[str]:
    problems: list[str] = []
    prev = GENESIS_HASH
    for i, e in enumerate(entries, start=1):
        body = {k: v for k, v in e.items() if k != "hash"}
        if e.get("prev_hash") != prev:
            problems.append(f"第 {i} 筆的 prev_hash 與前一筆不連續")
        if _entry_hash(body) != e.get("hash"):
            problems.append(f"第 {i} 筆內容與雜湊不符（可能被改寫）")
        prev = str(e.get("hash") or "")
    return problems


def record_trial(
    *,
    kind: str,
    strategy_id: str,
    params: dict[str, Any],
    data_fingerprint: str = "",
    path: Path | str | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """追加一筆試驗紀錄並回傳該筆（含 param_hash 與鏈雜湊）。"""
    p = Path(path) if path is not None else default_ledger_path()
    with _ledger_lock(p):
        entries, _ = _read_entries(p)
        prev = str(entries[-1].get("hash") or GENESIS_HASH) if entries else GENESIS_HASH
        body = {
            "ts": (now or dt.datetime.now()).isoformat(timespec="seconds"),
            "kind": str(kind),
            "strategy_id": str(strategy_id),
            "param_hash": params_hash(params),
            "data_fingerprint": str(data_fingerprint or ""),
            "prev_hash": prev,
        }
        entry = {**body, "hash": _entry_hash(body)}
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as fh:
            fh.write(_canonical(entry) + "\n")
            fh.flush()
    return entry


def record_trials_once(
    items: list[tuple[str, dict[str, Any]]],
    *,
    kind: str,
    data_fingerprint: str = "",
    path: Path | str | None = None,
    now: dt.datetime | None = None,
) -> dict[str, int]:
    """批次記錄多組試驗 [(strategy_id, params)]，一次寫入、雜湊鏈連續。

    同一 (kind, strategy_id, param_hash) 已在帳本就略過：重跑同一批設定不灌水，換任何參數照記新的一筆。
    """
    p = Path(path) if path is not None else default_ledger_path()
    ts = (now or dt.datetime.now()).isoformat(timespec="seconds")
    added = skipped = 0
    with _ledger_lock(p):
        entries, _ = _read_entries(p)
        seen = {(str(e.get("kind")), str(e.get("strategy_id")), str(e.get("param_hash"))) for e in entries}
        prev = str(entries[-1].get("hash") or GENESIS_HASH) if entries else GENESIS_HASH
        lines: list[str] = []
        for sid, params in items:
            ph = params_hash(params)
            key = (str(kind), str(sid), ph)
            if key in seen:
                skipped += 1
                continue
            body = {
                "ts": ts,
                "kind": str(kind),
                "strategy_id": str(sid),
                "param_hash": ph,
                "data_fingerprint": str(data_fingerprint or ""),
                "prev_hash": prev,
            }
            entry = {**body, "hash": _entry_hash(body)}
            lines.append(_canonical(entry))
            prev = entry["hash"]
            seen.add(key)
            added += 1
        if lines:
            p.parent.mkdir(parents=True, exist_ok=True)
            with p.open("a", encoding="utf-8") as fh:
                fh.write("\n".join(lines) + "\n")
                fh.flush()
    return {"added": added, "skipped_existing": skipped}


def summarize_trials(
    *,
    kind: str | None = None,
    path: Path | str | None = None,
) -> dict[str, Any]:
    """讀取帳本、驗證雜湊鏈，回傳不重複參數組合數與供 Bonferroni 使用的次數。

    n_trials_for_correction：
    - 鏈完整：不重複 (kind, strategy_id, param_hash) 組合數（至少 1）。
    - 鏈損毀或有壞行：上述次數 × TAMPERED_TRIAL_MULTIPLIER，並標 corrected=False（不宣稱已校正）。
    - 帳本不存在：回傳 None，呼叫端應把顯著性燈號標為「不適用」。
    """
    p = Path(path) if path is not None else default_ledger_path()
    if not p.exists():
        return {
            "ledger_path": str(p),
            "exists": False,
            "entries": 0,
            "distinct_configs": 0,
            "chain_ok": None,
            "problems": [],
            "n_trials_for_correction": None,
            "corrected": False,
            "note": "尚無試驗帳本，無法得知累計試驗次數。",
        }
    entries, problems = [], []
    for attempt in range(3):
        with _ledger_lock(p, readonly=True):
            entries, problems = _read_entries(p)
        problems = problems + _verify_chain(entries)
        if not problems or attempt == 2:
            break
        time.sleep(0.05)
    pool = [e for e in entries if kind is None or e.get("kind") == kind]
    distinct = {(e.get("kind"), e.get("strategy_id"), e.get("param_hash")) for e in pool}
    n_distinct = max(1, len(distinct))
    chain_ok = not problems
    n_corr = n_distinct if chain_ok else n_distinct * TAMPERED_TRIAL_MULTIPLIER
    note = (
        f"帳本共 {len(pool)} 筆、不重複設定 {len(distinct)} 組，雜湊鏈完整。"
        if chain_ok
        else f"帳本雜湊鏈異常（{len(problems)} 處），改以 {TAMPERED_TRIAL_MULTIPLIER} 倍保守次數 {n_corr} 計，不宣稱已校正。"
    )
    return {
        "ledger_path": str(p),
        "exists": True,
        "entries": len(pool),
        "distinct_configs": len(distinct),
        "chain_ok": chain_ok,
        "problems": problems[:20],
        "n_trials_for_correction": n_corr,
        "corrected": chain_ok,
        "note": note,
    }
