"""本機網頁判斷卡。只讀公開表，寫入獨立的私人檔案。"""
from __future__ import annotations

import datetime as dt
import re
import sqlite3
import subprocess
import uuid
from contextlib import closing, nullcontext
from pathlib import Path

from . import judgement as j
from .debate import assert_clean_debate
from .fundamentals import latest_available_quarter, latest_closed_revenue_month
from .portfolio import PRIVATE
from .research_lab import _locked_ledger_file, load_thesis_ledger, save_thesis_ledger
from .store import DEFAULT_DB, Store

CARDS = PRIVATE / "recheck" / "cards.json"
METRICS = {"gm_lt", "yoy_lt", "cum_yoy_lt"}


def market_path():
    """乾淨的 git worktree 沒有 private 副本，沿用主工作區既有的排程資料庫。"""
    if DEFAULT_DB.is_file():
        return DEFAULT_DB
    try:
        common = subprocess.check_output(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=PRIVATE.parent, text=True, encoding="utf8", stderr=subprocess.DEVNULL, timeout=3)
        return Path(common.strip()).parent / "private" / "data" / "market.db"
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return DEFAULT_DB


def _read(store, code, today):
    def latest(table):
        rows = store.series(table, code, 1)
        return rows[-1] if rows else {}

    fin, rev = latest("fin_market"), latest("revenue")
    q, m = fin.get("date"), rev.get("date")
    y, season = latest_available_quarter(today)
    year, month = latest_closed_revenue_month(today)
    q_min, m_min = f"{y}Q{season}", f"{year}-{month:02d}"
    # 公開資料庫已由 recompute_standalone_quarters 在同一年度內差分。
    gross, revenue = fin.get("gross_q"), fin.get("revenue_q")
    gm = gross / revenue * 100 if j.number(gross) and j.number(revenue) and revenue > 0 else None
    name = store.db.execute("SELECT name FROM names WHERE code=?", (code,)).fetchone()
    filed = store.db.execute("SELECT filed_date FROM fin_filing_dates WHERE code=? AND date=?", (code, q)).fetchone()
    snap = {"fin_quarter": q, "rev_month": m}
    sources = {}
    for metric, value in (("gm_lt", gm), ("yoy_lt", rev.get("yoy")), ("cum_yoy_lt", rev.get("cum_yoy"))):
        label, field, *_ = j.METRICS[metric]
        quarterly = metric == "gm_lt"
        row, period, minimum = (fin, q, q_min) if quarterly else (rev, m, m_min)
        filed_date = filed[0] if quarterly and filed else None
        issue = None
        current_period = f"{today.year}Q{(today.month - 1) // 3 + 1}" if quarterly else today.strftime("%Y-%m")
        pattern = r"[0-9]{4}Q[1-4]" if quarterly else r"[0-9]{4}-(0[1-9]|1[0-2])"
        if not period:
            issue = f"查無{label}的公開資料"
        elif not isinstance(period, str) or not re.fullmatch(pattern, period) or period >= current_period:
            issue = f"{label}的期別無效或尚未結束"
        elif period < minimum:
            issue = f"{label}僅更新到 {period}，缺 {minimum} 資料"
        elif filed_date and filed_date > today.isoformat():
            issue = f"{period} 尚未申報"
        elif not j.number(value):
            issue = f"{period} 缺少{label}所需欄位"
        elif not row.get("src"):
            issue = f"{period} {label}缺少來源"
        snap[field] = None if issue else value
        sources[metric] = dict(source_detail=row.get("src"), filed_date=filed_date, issue=issue)
    return (name[0] if name else code), snap, sources


def _baseline(snap, rules):
    """無有效觀測的期別不作基準。保留當次原始期別供缺件說明使用。"""
    baseline = snap.copy()
    if not j.number(snap["gross_margin_q"]):
        baseline["fin_quarter"] = None
    monthly = [j.METRICS[r["metric"]][1] for r in rules if r["metric"] != "gm_lt"]
    if not any(j.number(snap[field]) for field in monthly or ("yoy", "cum_yoy")):
        baseline["rev_month"] = None
    return baseline


def _evaluate(entry, data, warning):
    _, snap, sources = data
    result = j.recheck(entry, {"fm": snap, "rv": {}})
    issues = []
    for check in result["ks_checks"]:
        check.update(sources.get(check["metric"], dict(source_detail=None, filed_date=None, issue=warning)))
        if check["issue"]:
            issues.append(check["issue"])
    if issues:
        result["reason"] = "、".join(dict.fromkeys(issues))
    return {**result, "current_snapshot": snap}


def _text(req, key):
    v = req.get(key)
    if not isinstance(v, str) or not v.strip() or len(v) > 4000:
        raise ValueError(f"請填寫 {key}（最多 4000 字）")
    return v.strip()


def _write(cards, req, read, now):
    action = req.get("action")
    if action not in ("add", "review", "revise"):
        raise ValueError("不支援的動作")
    if action != "review":
        rules = j.normalize(req.get("kill_switches"))
        if any(r["metric"] not in METRICS for r in rules):
            raise ValueError("僅支援單季毛利率、單月及累計營收年增")
    if action == "add":
        code = _text(req, "code")
        if not re.fullmatch("[0-9]{4}", code):
            raise ValueError("請填台股四位代號")
        card = dict(id=uuid.uuid4().hex, version=1, code=code, thesis=_text(req, "thesis"),
                    source_quote=_text(req, "source_quote"), history=[], reviews=[])
        cards.insert(0, card)
    else:
        matches = [e for e in cards if e["id"] == req.get("entry_id")]
        version = req.get("expected_version")
        if len(matches) != 1 or type(version) is not int or matches[0]["version"] != version:
            raise ValueError("卡片或版本已變更，請重新載入")
        card = matches[0]
        code = card["code"]
        if not j.intact(card):
            raise ValueError("原判斷已變動，請核對備份")
        result = _evaluate(card, read(code), None)
        if action == "review" and "event_id" not in req:
            raise ValueError("請指定當次核對的 event_id")
        if "event_id" in req and req["event_id"] != result["event_id"]:
            raise ValueError("核對資料已變更，請重新載入")
        if action == "review":
            if req.get("decision") not in ("keep", "supplement"):
                raise ValueError("請選擇維持或補證據")
            card["reviews"].append(dict(decision=req["decision"], note=_text(req, "note"),
                                        recorded_at=now.isoformat(), version=version,
                                        event_id=result["event_id"], check=result))
        else:
            if ({r["metric"]: r["threshold"] for r in rules}
                    == {r["metric"]: r["threshold"] for r in card["kill_switches"]}):
                raise ValueError("條件與現有版本相同，未建立新版本")
            prior = {k: v for k, v in card.items() if k not in ("history", "fingerprint", "reviews")}
            card["history"].append(dict(prior, last_check=result))
            card["version"] += 1
    if action != "review":
        name, snap, sources = read(code)
        if not snap.get("fin_quarter") and not snap.get("rev_month"):
            raise ValueError("證據不足，查無此代號的公開季報或月營收")
        card.update(name=name, recorded_at=now.isoformat(), created_at=now.date().isoformat(),
                    entry_snapshot=_baseline(snap, rules), entry_sources=sources, kill_switches=rules)
    assert_clean_debate(card)
    card["fingerprint"] = j.fingerprint(card)
    return card["id"]


def recheck(store, path, request=None, *, today=None):
    cache = {}
    warning = None if store else "證據不足，無法讀取公開資料庫，請確認既有資料同步狀態"

    def read(code):
        if code not in cache:
            cache[code] = _read(store, code, today or now.date()) if store else (code, {}, {})
        return cache[code]

    with _locked_ledger_file(path) if request is not None else nullcontext():
        now = dt.datetime.now(j.TAIPEI)
        cards = load_thesis_ledger(path, strict=True)
        changed = None
        if request is not None:
            if warning:
                raise ValueError(warning)
            changed = _write(cards, request, read, now)
        rows = [{**e, **_evaluate(e, read(e["code"]), warning)} for e in cards]
        if changed:
            save_thesis_ledger(cards, path)
    return dict(ok=True, schema_version="judgement.v1", data_mode="public", data_warning=warning,
                audited_at=now.isoformat(), total=len(rows), entries=rows, entry_id=changed,
                falsified_count=sum(r["verdict_code"] == "falsified" for r in rows),
                insufficient_count=sum(r["verdict_code"] == "insufficient" for r in rows),
                strengthened_count=0, disclaimer="公開資料僅供研究核對，不構成投資建議。")


def run(db_path, path, request):
    try:
        store = Store(db_path, readonly=True, busy_timeout_s=2)
        with closing(store.db):
            store.db.execute("BEGIN")  # 每次讀取使用一致的 SQLite 快照
            return recheck(store, path, request)
    except (sqlite3.Error, OSError):
        return recheck(None, path, request)
