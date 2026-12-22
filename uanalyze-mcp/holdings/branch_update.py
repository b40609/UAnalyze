"""分點資料更新與關鍵分點分析。

每天：持股的近一日、近 20 日前 15 大（每檔 2 頁）。
每週（或還沒分析過）：近 240 日、近 60 日前 15 大的分點當候選，逐一抓一年的逐日買賣，算關鍵分點。
輸出 private/data/key_branches.json。

用法：python -X utf8 -m holdings.branch_update [--rescan | --reanalyze]
"""
from __future__ import annotations

import tempfile
from pathlib import Path

import os

import argparse
import datetime as dt
import json
import sys

from . import branches as br
from .portfolio import PRIVATE, universe
from .store import Store

KEY_FILE = PRIVATE / "data" / "key_branches.json"
RESCAN_DAYS = 7


def daily_tops(store: Store, src: br.BranchSource, codes: list[str], date: str, log=print):
    for c in codes:
        for n in (1, 4):
            rows, summ = src.top(c, n, date)
            store.upsert("br_top", rows)
            if summ:
                store.upsert("br_sum", [summ])
    log(f"分點前 15 大：{len(codes)} 檔 × 2 頁（{date}）")


def analyze(store: Store, code: str, date: str) -> dict:
    """只用資料庫裡已抓的資料算關鍵分點（不連網）。候選 = 近 240 日、近 60 日前 15 大。"""
    names = {}
    for r in store.db.execute("SELECT branch_id, name FROM br_top WHERE code=? AND period IN ('240d','60d') AND date=?",
                              (code, date)):
        names[r["branch_id"]] = r["name"]
    start = (dt.date.fromisoformat(date) - dt.timedelta(days=365)).isoformat()
    by_branch = {}
    for bid in names:
        by_branch[bid] = [dict(r) for r in store.db.execute(
            "SELECT * FROM br_daily WHERE code=? AND branch_id=? AND date>=? AND date<=? ORDER BY date",
            (code, bid, start, date))]
    keys = br.find_key_branches(by_branch, names, store.adjusted_prices(code, 400))
    return {"candidates": len(names), "branches": keys}


def rescan(store: Store, src: br.BranchSource, codes: list[str], date: str, log=print, fetch: bool = True,
           base: dict | None = None) -> dict:
    """base：只補幾檔時，併進既有的結果（整體 asof 不變，該檔另記 asof）。"""
    end = dt.date.fromisoformat(date)
    start = end - dt.timedelta(days=365)
    result = base or {"asof": date, "method": "見 holdings/branches.py 的說明", "stocks": {}}
    for c in codes:
        if fetch:
            cand = {}
            for n in (8, 6):
                rows, summ = src.top(c, n, date)
                store.upsert("br_top", rows)
                if summ:
                    store.upsert("br_sum", [summ])
                cand.update((r["branch_id"], True) for r in rows)
            for bid in cand:
                store.upsert("br_daily", src.daily(c, bid, start, end))
        result["stocks"][c] = analyze(store, c, date)
        if base is not None:
            result["stocks"][c]["asof"] = date
        keys = result["stocks"][c]["branches"]
        log(f"{c}：候選 {result['stocks'][c]['candidates']} 個分點，關鍵 {sum(1 for k in keys if k['role'] == '關鍵')} 個")
        KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
        _tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=KEY_FILE.parent, suffix=".tmp", delete=False
            ) as _tf:
                _tmp_path = Path(_tf.name)
                json.dump(result, _tf, ensure_ascii=False, indent=1)
                _tf.flush()
                os.fsync(_tf.fileno())
            os.replace(_tmp_path, KEY_FILE)  # 每檔原子存一次，中斷也留得住
            _tmp_path = None
        finally:
            if _tmp_path is not None:
                _tmp_path.unlink(missing_ok=True)
    return result


def run(force_rescan: bool = False, store: Store | None = None, src: br.BranchSource | None = None, log=print):
    store = store or Store()
    src = src or br.BranchSource()
    codes = sorted({h.code for h in universe(store.names()) if h.market in ("sii", "otc")})
    date = store.latest_date("prices")
    if not date:
        log("prices 表無資料日期，略過分點更新")
        return
    daily_tops(store, src, codes, date, log)
    old = json.loads(KEY_FILE.read_text(encoding="utf-8")) if KEY_FILE.exists() else None
    stale = old is None or (dt.date.fromisoformat(date) - dt.date.fromisoformat(old["asof"])).days >= RESCAN_DAYS
    if force_rescan or stale:
        rescan(store, src, codes, date, log)
    else:  # 新加入的股票不用等到每週重算
        new = [c for c in codes if c not in old["stocks"]]
        if new:
            rescan(store, src, new, date, log, base=old)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--rescan", action="store_true", help="重抓候選分點一年逐日資料並重算")
    ap.add_argument("--reanalyze", action="store_true", help="不連網，只用資料庫已有的逐日資料重算")
    a = ap.parse_args(argv)
    if a.reanalyze:
        store = Store()
        codes = sorted({h.code for h in universe(store.names()) if h.market in ("sii", "otc")})
        date = store.db.execute("SELECT MAX(date) FROM br_top WHERE period='240d'").fetchone()[0]
        if not date:
            print("br_top 無 240d 資料日期，略過重算")
            return
        rescan(store, None, codes, date, fetch=False)
        return
    run(a.rescan)


if __name__ == "__main__":
    sys.exit(main())
