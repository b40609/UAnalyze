"""盤後例外推播（Telegram）：整合持股變動、5.0 論點證偽觸發、五維體制切換與新財報/月營收期別就緒提醒，平時無變化不洗版。

設計原則：
- Token 與 Chat ID 只從環境變數讀取（TELEGRAM_BOT_TOKEN、TELEGRAM_CHAT_ID），不寫死、不印出。
- 未設定環境變數時直接靜默跳過（exit 0），不影響每日排程。
- 免持股也可獨立運作：沒有個人 data.json 時，仍可依 research_data.json 偵測 5.0 證偽與體制切換。
- 只傳送客觀事實提醒（不含個人資產總額／損益，不含任何買賣推介字眼）。

用法（在 uanalyze-mcp 目錄）：
  python -X utf8 -m holdings.notify --dry-run    # 離線預覽訊息文字（不送出、不寫狀態檔）
  python -X utf8 -m holdings.notify              # 若環境變數齊全且有變化，送出 Telegram 通知並更新狀態
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import hashlib
import http.client

from . import ops_status
from .build import OUT
from .debate import assert_clean_debate
from .portfolio import PRIVATE
from .source_tier import PUBLIC_ONLY_TIERS, strip_non_public

MAX_ITEMS = 12
MAX_TRAFFIC_LIGHTS = 10
DEFAULT_COOLDOWN_HOURS = 24.0
RESEARCH_PATH = OUT / "research_data.json"
STATE_PATH = OUT / "notify_state.json"
RESEARCH_SYNC_STATE = PRIVATE / "data" / "research_sync_state.json"
FRESHNESS_STATE_PATH = PRIVATE / "data" / "freshness_state.json"
EXIT_NO_CHANNEL = 3  # 有訊息要推但沒有設定推播管道
MAX_OPS_REPORTED = 100  # notify_state.json 裡保留的「已補報」簽章筆數上限
MAX_CATCHUP_LINES = 8  # 一次補報最多逐筆列幾輪；更早的合成一行（斷網好幾天後恢復時不洗版）
MAX_CATCHUP_TEXT = 200  # 單筆補報文字長度上限
TELEGRAM_CHUNK_CHARS = 3500  # Telegram 單則訊息上限 4,096 字元；留餘裕，超過就拆成多則依序送

_QUIET_RE = re.compile(r"^(\d{1,2}):(\d{2})\s*[-–~]\s*(\d{1,2}):(\d{2})$")
_DATE_HDR_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")


def is_in_quiet_hours(now: _dt.datetime | None = None, quiet_spec: str | None = None) -> bool:
    """檢查目前時刻是否落於靜音時段（格式 HH:MM-HH:MM，支援跨午夜如 23:00-07:30；格式錯誤印出警告）。"""
    spec = (quiet_spec if quiet_spec is not None else os.getenv("NOTIFY_QUIET_HOURS", "")).strip()
    if not spec:
        return False
    m = _QUIET_RE.match(spec)
    if not m:
        print(f"[WARN] NOTIFY_QUIET_HOURS / --quiet-hours 格式無效：{spec!r}（應為 HH:MM-HH:MM）", file=sys.stderr)
        return False
    sh, sm, eh, em = int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4))
    if not (0 <= sh <= 23 and 0 <= eh <= 23 and 0 <= sm <= 59 and 0 <= em <= 59):
        print(f"[WARN] 靜音時段時間超出 00:00~23:59：{spec!r}", file=sys.stderr)
        return False
    now = now or _dt.datetime.now()
    cur_m = now.hour * 60 + now.minute
    start_m = sh * 60 + sm
    end_m = eh * 60 + em
    if start_m == end_m:
        return False
    if start_m < end_m:
        return start_m <= cur_m < end_m
    return cur_m >= start_m or cur_m < end_m


def message_fingerprint(text: str) -> str:
    """對通知正文產生雜湊指紋（忽略標題日期 YYYY-MM-DD，使跨日完全相同的未解除異常可於 24h 冷卻視窗去重）。"""
    normalized = _DATE_HDR_RE.sub("<DATE>", text.strip())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def is_cooled_down(
    fp: str,
    prev_state: dict[str, Any] | None,
    *,
    now: _dt.datetime | None = None,
    cooldown_hours: float = DEFAULT_COOLDOWN_HOURS,
) -> bool:
    """回傳 True 代表該訊息仍在冷卻視窗內、應壓抑免洗版。"""
    if cooldown_hours <= 0 or not isinstance(prev_state, dict):
        return False
    sent_map = prev_state.get("sent_fingerprints")
    if not isinstance(sent_map, dict) or fp not in sent_map:
        return False
    try:
        last_at = _dt.datetime.fromisoformat(str(sent_map[fp]))
    except ValueError:
        return False
    now = now or _dt.datetime.now()
    return (now - last_at).total_seconds() < cooldown_hours * 3600.0


def build_watchlist_traffic_lights(
    data: dict[str, Any] | None = None,
    research: dict[str, Any] | None = None,
    *,
    max_items: int = MAX_TRAFFIC_LIGHTS,
) -> list[str]:
    """產出持股與研究論點名單之「一句話客觀燈號摘要」（每檔 <= 1 行，僅用公開白名單欄位、零買賣禁語）。"""
    pub_data = strip_non_public(data or {}, allowed_tiers=PUBLIC_ONLY_TIERS, drop_private_keys=True) if data else {}
    pub_res = strip_non_public(research or {}, allowed_tiers=PUBLIC_ONLY_TIERS, drop_private_keys=True) if research else {}
    rows = pub_data.get("rows") or []
    entries = ((pub_res.get("ledger") or {}).get("entries") or [])

    # 從 review.buckets 反查每檔真實分桶（因 data.json 的 row 本身不帶 bucket 鍵）
    bucket_by_code: dict[str, str] = {}
    for b in ((pub_data.get("review") or {}).get("buckets") or []):
        bkey = str(b.get("key") or "")
        for it in (b.get("items") or []):
            c = str(it.get("code") or "").strip()
            if c and bkey:
                bucket_by_code[c] = bkey

    falsified_codes = {
        str(e.get("code") or "")
        for e in entries
        if e.get("verdict_code") == "falsified" or (e.get("triggered_count") or 0) > 0
    }
    lines: list[str] = []
    seen: set[str] = set()

    # 1. 持股或觀察列（每檔嚴格 <= 1 行純公開客觀燈號，不引用可能帶法人共識語句的 plain.headline）
    for r in rows:
        code = str(r.get("code") or "").strip()
        name = str(r.get("name") or code).strip()
        if not code or code in seen:
            continue
        seen.add(code)
        m = r.get("m") or {}
        rev = (r.get("card") or {}).get("revenue") or m.get("revenue") or {}
        cy = rev.get("cum_yoy")
        vs240 = m.get("vs_ma240", {}).get("v") if isinstance(m.get("vs_ma240"), dict) else None
        bucket = bucket_by_code.get(code) or str(r.get("bucket") or "")

        red = (code in falsified_codes) or (bucket == "review") or (cy is not None and cy < -10)
        green = (not red) and ((cy is not None and cy >= 15) and (vs240 is None or vs240 >= 0))
        lamp = "🔴" if red else ("🟢" if green else "🟡")
        parts: list[str] = []
        if code in falsified_codes:
            parts.append("證偽觸發")
        elif bucket == "review":
            parts.append("優先檢視")
        if cy is not None:
            parts.append(f"累計營收 {cy:+.1f}%")
        if vs240 is not None:
            parts.append(f"距年線 {vs240:+.1f}%")
        disp_m = m.get("disposition") if isinstance(m.get("disposition"), dict) else {}
        if disp_m.get("flag_code") in ("active", "upcoming", "expiring_today"):
            parts.append("處置中")
        elif disp_m.get("flag_code") == "attention_accum":
            parts.append("注意累計")
        summary = "｜".join(parts) if parts else "常態追蹤"
        lines.append(f"{lamp} {name} {code}：{summary}")
        if len(lines) >= max_items:
            break

    # 2. 免持股模式：補入研究論點時光機標的（統一紅燈判準：verdict_code == falsified 或 triggered_count > 0）
    if len(lines) < max_items:
        for e in entries:
            code = str(e.get("code") or "").strip()
            name = str(e.get("name") or code).strip()
            if not code or code in seen:
                continue
            seen.add(code)
            is_red = e.get("verdict_code") == "falsified" or (e.get("triggered_count") or 0) > 0
            vc = e.get("verdict_code")
            lamp = "🔴" if is_red else ("🟢" if vc == "strengthened" else "🟡")
            ex = e.get("excess_return_pct")
            ex_s = f"｜超額 {ex:+.1f}%" if ex is not None else ""
            lines.append(f"{lamp} {name} {code}：{e.get('verdict', '追蹤中')}{ex_s}")
            if len(lines) >= max_items:
                break

    if lines:
        assert_clean_debate(lines)
    return lines

_Q_RE = re.compile(r"^(\d{4})Q([1-4])$")
_YM_RE = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")


def _parse_quarter(s: Any) -> tuple[int, int] | None:
    if not isinstance(s, str):
        return None
    m = _Q_RE.match(s.strip())
    return (int(m.group(1)), int(m.group(2))) if m else None


def _parse_ym(s: Any) -> tuple[int, int] | None:
    if not isinstance(s, str):
        return None
    m = _YM_RE.match(s.strip())
    return (int(m.group(1)), int(m.group(2))) if m else None


def _falsified_key(entry: dict[str, Any]) -> str:
    """為單筆論點卡產生穩定的證偽觸發指紋，避免同一條件每日重複推播或空鍵撞號。"""
    eid = str(
        entry.get("id")
        or entry.get("code")
        or entry.get("name")
        or entry.get("created_at")
        or "unknown"
    )
    code_s = str(entry.get("code") or "")
    hit_metrics = sorted(
        f"{ck.get('metric', '')}:{ck.get('threshold', '')}"
        for ck in (entry.get("ks_checks") or [])
        if ck.get("triggered")
    )
    return f"{eid}:{code_s}|{'+'.join(hit_metrics)}"


def build_notify_state(
    research: dict[str, Any] | None,
    sync_state: dict[str, Any] | None = None,
    freshness_state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """從 research_data.json（與研究同步錯誤／新鮮度守衛狀態檔）萃取最新基準狀態。"""
    if not isinstance(research, dict) and not isinstance(sync_state, dict) and not isinstance(freshness_state, dict):
        return {}
    research = research if isinstance(research, dict) else {}
    meta = research.get("meta") or {}
    syn = (research.get("regime") or {}).get("synthesis") or {}
    rt = research.get("routing") or {}
    entries = (research.get("ledger") or {}).get("entries") or []
    falsified_keys = sorted(
        _falsified_key(e)
        for e in entries
        if e.get("verdict_code") == "falsified" or (e.get("triggered_count") or 0) > 0
    )
    sync_errs = list((sync_state or {}).get("errors") or []) if isinstance(sync_state, dict) else []
    sync_sig = f"{sync_state.get('date', '')}|{'|'.join(sync_errs)}" if sync_errs and isinstance(sync_state, dict) else ""
    fresh_blocked = sorted((freshness_state or {}).get("blocked_tables") or []) if isinstance(freshness_state, dict) else []
    fresh_sig = (
        f"{freshness_state.get('ref_date', '')}|{'|'.join(fresh_blocked)}"
        if fresh_blocked and isinstance(freshness_state, dict)
        else ""
    )
    # 不擋發佈但要提醒的來源（例如優分析個股共識停更）：用「來源＋它停在哪一天」當簽章，停更期間只提醒一次
    fresh_alerts = sorted((freshness_state or {}).get("alert_tables") or []) if isinstance(freshness_state, dict) else []
    alert_dates = {
        t.get("table"): t.get("latest_date")
        for t in ((freshness_state or {}).get("tables") or [])
        if isinstance(t, dict)
    } if fresh_alerts else {}
    alert_sig = "|".join(f"{n}@{alert_dates.get(n) or ''}" for n in fresh_alerts)
    return {
        "freshness_alert_sig": alert_sig,
        "regime_code": syn.get("regime_code"),
        "regime_label": syn.get("regime_label"),
        "primary_id": rt.get("primary_id"),
        "fin_market_latest": meta.get("fin_market_latest"),
        "rev_latest": meta.get("rev_latest"),
        "falsified_keys": falsified_keys,
        "research_sync_err_sig": sync_sig,
        "freshness_block_sig": fresh_sig,
    }


def extract_research_signals(
    research: dict[str, Any] | None,
    prev_state: dict[str, Any] | None = None,
    *,
    sync_state: dict[str, Any] | None = None,
    freshness_state: dict[str, Any] | None = None,
) -> tuple[list[str], dict[str, Any]]:
    """偵測 5.0 例外事件（論點證偽觸發、五維體制切換、新季報/月營收期別就緒、同步錯誤、日更表新鮮度斷檔），回傳（提醒段落行列表, 最新狀態）。"""
    cur_state = build_notify_state(research, sync_state, freshness_state)
    if not isinstance(research, dict) and not isinstance(sync_state, dict) and not isinstance(freshness_state, dict):
        return [], cur_state
    prev = prev_state or {}
    lines: list[str] = []

    # 0. 研究底座增量同步錯誤提醒（有新錯誤才提示，避免重複洗版）
    sync_errs = list((sync_state or {}).get("errors") or []) if isinstance(sync_state, dict) else []
    cur_sig = cur_state.get("research_sync_err_sig") or ""
    if sync_errs and cur_sig != (prev.get("research_sync_err_sig") or ""):
        lines.append(f"⚠️ 5.0 研究底座增量同步異常（共 {len(sync_errs)} 項）：{'；'.join(sync_errs[:3])}")

    # 0.5 日更資料表新鮮度斷檔告警（連續落後超過容許交易日時觸發）
    fresh_blocked = list((freshness_state or {}).get("blocked_tables") or []) if isinstance(freshness_state, dict) else []
    cur_fresh_sig = cur_state.get("freshness_block_sig") or ""
    if fresh_blocked and cur_fresh_sig != (prev.get("freshness_block_sig") or ""):
        ref_d = (freshness_state or {}).get("ref_date") or ""
        details = [
            f"{t.get('table')}({t.get('latest_date')})"
            for t in ((freshness_state or {}).get("tables") or [])
            if t.get("status") == "block"
        ]
        summary_s = "、".join(details[:6]) if details else "、".join(fresh_blocked[:6])
        lines.append(f"🚨 日更資料表斷檔警報（基準日 {ref_d}）：{summary_s}")

    # 0.6 不擋發佈但已停更的來源（F-03：優分析個股共識沒人更新時不能每晚靜默通過）
    cur_alert_sig = cur_state.get("freshness_alert_sig") or ""
    if cur_alert_sig and cur_alert_sig != (prev.get("freshness_alert_sig") or ""):
        alert_names = set((freshness_state or {}).get("alert_tables") or [])
        for t in ((freshness_state or {}).get("tables") or []):
            if isinstance(t, dict) and t.get("table") in alert_names:
                lines.append(f"⚠️ 資料來源停更：{t.get('detail') or t.get('table')}")

    if not isinstance(research, dict):
        return lines, cur_state

    # 1. 研究論點時光機（Thesis Ledger）證偽線新觸發
    # 註：證偽破線屬於當前違規告警（state alarm），即便首次建立基準仍會提醒一次，之後由指紋去重
    prev_fkeys = set(prev.get("falsified_keys") or [])
    entries = (research.get("ledger") or {}).get("entries") or []
    new_falsified: list[str] = []
    for e in entries:
        is_hit = e.get("verdict_code") == "falsified" or (e.get("triggered_count") or 0) > 0
        if not is_hit:
            continue
        fk = _falsified_key(e)
        if fk in prev_fkeys:
            continue
        hit_labels = [
            f"{ck.get('label') or ck.get('metric')}（現值 {ck.get('current')} / 門檻 {ck.get('threshold')}）"
            for ck in (e.get("ks_checks") or [])
            if ck.get("triggered")
        ]
        detail = "；".join(hit_labels[:2]) if hit_labels else "已達證偽門檻"
        cnt = e.get("triggered_count") or len(hit_labels)
        tot = len(e.get("ks_checks") or []) or cnt
        new_falsified.append(f"• {e.get('name', '')} {e.get('code', '')}：觸發 {cnt}/{tot} 條證偽線（{detail}）")
    if new_falsified:
        lines.append("\n🚨 論點時光機證偽觸發：")
        lines.extend(new_falsified[:MAX_ITEMS])

    # 2. 五維全景體制切換（需有前次基準才判定切換，避免首次誤報）
    syn = (research.get("regime") or {}).get("synthesis") or {}
    rt = research.get("routing") or {}
    prev_rc = prev.get("regime_code")
    cur_rc = syn.get("regime_code")
    if prev_rc and cur_rc and cur_rc != prev_rc:
        prev_lbl = prev.get("regime_label") or prev_rc
        cur_lbl = syn.get("regime_label") or cur_rc
        stress = syn.get("stress_score")
        pid = rt.get("primary_id") or "—"
        pname = rt.get("primary_name") or ""
        stress_s = f"壓力 {stress}/100，" if stress is not None else ""
        lines.append(f"\n🧭 五維體制切換：{prev_lbl} → {cur_lbl}（{stress_s}路由劇本 {pid} {pname}）".strip())

    # 3. 全市場基本面新期別就緒（嚴格解析 YYYYQ[1-4] 與 YYYY-MM 後以數值 tuple 比較，防格式異常誤報）
    meta = research.get("meta") or {}
    hl = research.get("highlights") or {}
    prev_fin_p = _parse_quarter(prev.get("fin_market_latest"))
    cur_fin_p = _parse_quarter(meta.get("fin_market_latest"))
    if prev_fin_p and cur_fin_p and cur_fin_p > prev_fin_p:
        cur_fin = meta.get("fin_market_latest")
        tm = hl.get("three_margins_up") or {}
        top_s = "、".join(f"{x['name']}({x['code']})" for x in (tm.get("top") or [])[:3])
        extra = f"；三率雙升排雷共 {tm.get('total_matched', 0)} 檔（例：{top_s}）" if top_s else ""
        lines.append(f"\n📑 新季報彙總就緒：{cur_fin}（覆蓋 {meta.get('fin_market_codes', 0)} 檔{extra}）")

    prev_rev_p = _parse_ym(prev.get("rev_latest"))
    cur_rev_p = _parse_ym(meta.get("rev_latest"))
    if prev_rev_p and cur_rev_p and cur_rev_p > prev_rev_p:
        cur_rev = meta.get("rev_latest")
        rb = hl.get("revenue_breakout") or hl.get("rev_breakout") or {}
        top_s = "、".join(f"{x['name']}({x['code']})" for x in (rb.get("top") or [])[:3])
        extra = f"；月營收爆發排雷共 {rb.get('total_matched', 0)} 檔（例：{top_s}）" if top_s else ""
        lines.append(f"\n📆 新月營收彙總就緒：{cur_rev}{extra}")

    return lines, cur_state


def format_message(
    data: dict[str, Any] | None = None,
    *,
    research: dict[str, Any] | None = None,
    prev_state: dict[str, Any] | None = None,
    sync_state: dict[str, Any] | None = None,
    freshness_state: dict[str, Any] | None = None,
    include_traffic_lights: bool = False,
    public_only: bool = True,
    catalyst_alerts: list[dict[str, Any]] | None = None,
    revenue_run_rate: list[dict[str, Any]] | None = None,
    overhang_alerts: list[dict[str, Any]] | None = None,
    macro_regime_alert: dict[str, Any] | None = None,
    watchlist_red_lines: str | None = None,
) -> str | None:
    """從持股 data.json 與／或 5.0 research_data.json 組裝例外通知文字；沒有任何變化與異常時回傳 None。
    預設 `public_only=True`：濾除 `ua_` 開頭規則（如 `ua_revision` 優分析法人預估數值變動），避免群組推播外流私有資料。
    """
    data = data or {}
    raw_changes = data.get("changes") or []
    if public_only:
        changes = [
            a for a in raw_changes
            if isinstance(a, dict)
            and not str(a.get("rule", "")).startswith("ua_")
            and (a.get("source_tier") in (None, "public_official"))
        ]
    else:
        changes = list(raw_changes)
    notice = data.get("ua_notice")
    research_lines, _ = extract_research_signals(
        research, prev_state, sync_state=sync_state, freshness_state=freshness_state
    )
    lights = build_watchlist_traffic_lights(data, research) if (include_traffic_lights or changes or research_lines) else []

    cat_items = list(catalyst_alerts or [])
    rr_items = [x for x in (revenue_run_rate or []) if isinstance(x, dict) and x.get("signal") != "in_line"]
    ov_items = [x for x in (overhang_alerts or []) if isinstance(x, dict) and x.get("dilution_warning")]
    macro_item = macro_regime_alert if (isinstance(macro_regime_alert, dict) and macro_regime_alert.get("changed")) else None
    red_line_block = (watchlist_red_lines or "").strip()
    if not changes and not notice and not research_lines and not cat_items and not rr_items and not ov_items and not macro_item and not red_line_block and not (include_traffic_lights and lights):
        return None

    day = (
        data.get("last_trading_day")
        or ((research or {}).get("regime") or {}).get("asof_date")
        or str((research or {}).get("generated_at") or "")[:10]
        or str((sync_state or {}).get("date") or "")
        or str((freshness_state or {}).get("ref_date") or "")
    )
    lines = [f"【UAnalyze 盤後異常追蹤】{day}"]
    if notice:
        lines.append(f"⚠️ 同步提示：{notice}")

    if changes:
        lines.append(f"\n📌 今日有變化（共 {len(changes)} 則）：")
        for a in changes[:MAX_ITEMS]:
            code = f" {a['code']}" if a.get("code") else ""
            lines.append(f"• {a['name']}{code}：{a['text']}")
        if len(changes) > MAX_ITEMS:
            lines.append(f"…其餘 {len(changes) - MAX_ITEMS} 則請開儀表板查看")

    rv = data.get("review") or {}
    xray = rv.get("xray") or {}
    if rv.get("buckets"):
        bm = {b["key"]: b for b in rv["buckets"]}
        lines.append(
            f"\n📊 組合快照：優先檢視 {bm.get('review', {}).get('count', 0)} 檔｜"
            f"緊盯 {bm.get('watch', {}).get('count', 0)} 檔｜"
            f"核心 {bm.get('core', {}).get('count', 0)} 檔｜"
            f"盲區 {bm.get('blind', {}).get('count', 0)} 檔"
        )
    if xray.get("enb_weighted"):
        lines.append(f"🔗 有效獨立押注：{xray['enb_weighted']} 檔（平均相關 {xray.get('avg_corr', '—')}）")

    if lights:
        lines.append(f"\n🚦 一句話燈號摘要（純公開指標，共 {len(lights)} 檔）：")
        lines.extend(lights)

    if research_lines:
        lines.extend(research_lines)
    if cat_items:
        lines.append(f"\n📅 重大催化劑倒數預警（共 {len(cat_items)} 項）：")
        for ca in cat_items[:MAX_ITEMS]:
            lines.append(ca.get("line") or f"• {ca.get('date','')} {ca.get('title','')}")
    if rr_items:
        lines.append(f"\n📈 月營收季報動能與毛利交叉雷達（共 {len(rr_items)} 檔異動）：")
        for rr in rr_items[:MAX_ITEMS]:
            lines.append(f"• {rr.get('summary','')}")
    if ov_items:
        lines.append(f"\n🧨 前置稀釋與內部人籌碼風險雷達（共 {len(ov_items)} 檔）：")
        for ov in ov_items[:MAX_ITEMS]:
            nm_s = ov.get("name") or ov.get("code") or ""
            lines.append(f"• {ov.get('code','')} {nm_s} [{ov.get('severity','moderate')}]：{ov.get('summary','')}")

    if red_line_block:
        lines.append("\n" + red_line_block)
    if macro_item:
        lines.append("\n🌐 全球總經體制切換／壓力紅線警示：")
        lines.append(str(macro_item.get("line") or macro_item.get("summary") or ""))
    lines.append("\n※ 純屬公開數據客觀提醒，非投資推介。")
    msg = "\n".join(lines)

    assert_clean_debate(msg)
    return msg


def send_telegram(text: str, token: str, chat_id: str, opener=None) -> dict:
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    body = urllib.parse.urlencode({"chat_id": chat_id, "text": text, "disable_web_page_preview": "true"}).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST")
    ctx = ssl.create_default_context()
    fn = opener or urllib.request.urlopen
    with fn(req, context=ctx, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def split_for_telegram(text: str, limit: int = TELEGRAM_CHUNK_CHARS) -> list[str]:
    """把訊息拆成每則不超過 limit 字元的幾段，盡量在換行處切；單行就超過時硬切。"""
    parts: list[str] = []
    cur = ""
    for line in text.split("\n"):
        while len(line) > limit:
            if cur:
                parts.append(cur)
                cur = ""
            parts.append(line[:limit])
            line = line[limit:]
        if cur and len(cur) + 1 + len(line) > limit:
            parts.append(cur)
            cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    if cur.strip():
        parts.append(cur)
    return parts


def catchup_lines(catchup: list[dict[str, Any]]) -> list[str]:
    """補報要列出的文字：最近 MAX_CATCHUP_LINES 輪逐筆列，更早的合成一行。"""
    shown = catchup[-MAX_CATCHUP_LINES:]
    older = len(catchup) - len(shown)
    lines = [f"補報｜另有 {older} 輪更早的排程失敗沒有逐筆列出（看本機儀表板的排程異常提示）"] if older > 0 else []
    for c in shown:
        t = str(c["text"])
        lines.append(t if len(t) <= MAX_CATCHUP_TEXT else t[: MAX_CATCHUP_TEXT - 1] + "…")
    return lines


def _read_json_optional(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _carry_ops_reported(state: dict[str, Any], prev_state: dict[str, Any] | None,
                        new_sigs: list[str] | None = None, now: _dt.datetime | None = None) -> dict[str, Any]:
    """把「已補報過的排程失敗」簽章帶進要寫回的狀態（任何一條寫狀態檔的路徑都不能把它洗掉）。"""
    reported = dict((prev_state or {}).get("ops_reported") or {}) if isinstance((prev_state or {}).get("ops_reported"), dict) else {}
    stamp = (now or _dt.datetime.now()).isoformat(timespec="seconds")
    for sig in new_sigs or []:
        reported[sig] = stamp
    if reported:
        state["ops_reported"] = dict(list(reported.items())[-MAX_OPS_REPORTED:])
    return state


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="盤後異常變化 Telegram 推播（整合持股變化與 5.0 研究訊號）")
    ap.add_argument("--data", default=str(OUT / "data.json"), help="持股儀表板 data.json 路徑（選用）")
    ap.add_argument("--research", default=str(RESEARCH_PATH), help="5.0 研究工作檯 research_data.json 路徑（選用）")
    ap.add_argument("--sync-state", default=str(RESEARCH_SYNC_STATE), help="5.0 增量同步狀態檔路徑（選用）")
    ap.add_argument("--freshness-state", default=str(FRESHNESS_STATE_PATH), help="日更表新鮮度守衛狀態檔路徑（選用）")
    ap.add_argument("--state", default=str(STATE_PATH), help="上次推播基準狀態檔路徑")
    ap.add_argument("--dry-run", action="store_true", help="只印出推播內容，不對外發送且不修改狀態檔")
    ap.add_argument("--with-summary", action="store_true", help="即使無例外變動，仍附上持股／論點名單一句話燈號摘要")
    ap.add_argument("--with-u6-radars", action="store_true", help="自動附加 UAnalyze 6.0 催化劑 D-7/D-1 倒數與月營收毛利交叉雷達")
    ap.add_argument("--include-ua-changes", action="store_true", help="顯式包含 ua_* 私有預估變化（僅限確認為個人私訊時使用；預設濾除防群組外流）")
    ap.add_argument("--quiet-hours", default=None, help="靜音時段 HH:MM-HH:MM（如 23:00-07:30；緊急 --ops-alert 不受靜音限制）")
    ap.add_argument("--cooldown-hours", type=float, default=DEFAULT_COOLDOWN_HOURS, help="相同內容冷卻時數（預設 24 小時防洗版）")
    ap.add_argument("--ops-alert", action="append", default=[], metavar="TEXT",
                    help="排程異常說明（可重複）；有帶就一定會組出訊息，給 run_daily.ps1 回報失敗步驟")
    ap.add_argument("--ops-only", action="store_true", help="只推排程異常，不讀持股與研究訊號（build 失敗時避免重送舊變化）")
    ap.add_argument("--ops-catchup", action="store_true",
                    help="補報：讀排程健康狀態檔，把之前失敗或中斷、還沒成功推過的排程一併推出（斷網當天沒送到的隔天補上）")
    ap.add_argument("--ops-status", default=str(ops_status.STATUS_PATH), help="排程健康狀態檔路徑（搭配 --ops-catchup）")
    ap.add_argument("--ops-self", default="", metavar="JOB",
                    help="呼叫這次推播的排程名稱：它這一輪的異常已用 --ops-alert 帶入，送達後記成已報，隔天不重複補報")
    a = ap.parse_args(argv)
    ops_alerts = [str(x).strip() for x in (a.ops_alert or []) if str(x).strip()]
    state_p = Path(a.state)
    prev_state = _read_json_optional(state_p)
    has_own_alerts = bool(ops_alerts)
    ops_doc = ops_status.load(Path(a.ops_status)) if a.ops_catchup else None
    catchup = (ops_status.unreported(ops_doc, (prev_state or {}).get("ops_reported"), self_job=a.ops_self)
               if a.ops_catchup else [])
    ops_alerts += catchup_lines(catchup)

    data = _read_json_optional(Path(a.data))
    research = _read_json_optional(Path(a.research))
    sync_state = _read_json_optional(Path(a.sync_state))
    freshness_state = _read_json_optional(Path(a.freshness_state))
    if a.ops_only:
        data = research = sync_state = None
    if data is None and research is None and sync_state is None and freshness_state is None and not ops_alerts:
        print(f"找不到 {a.data} 與 {a.research}，略過推播")
        return 0

    _, cur_state = extract_research_signals(
        research, prev_state, sync_state=sync_state, freshness_state=freshness_state
    )
    compliance_blocked = False
    u6_cat_alerts: list[dict[str, Any]] | None = None
    u6_rev_rr: list[dict[str, Any]] | None = None
    u6_overhang: list[dict[str, Any]] | None = None
    u6_macro_alert: dict[str, Any] | None = None
    if getattr(a, "with_u6_radars", False) and not a.ops_only:
        raw_items = (data or {}).get("holdings") or (data or {}).get("items") or []
        watch_codes = sorted({
            str(x.get("code")).strip()
            for x in raw_items
            if isinstance(x, dict) and str(x.get("code") or "").strip()
        })
        try:
            u6_cat_alerts = build_pre_event_catalyst_alerts(watch_codes or None, window_days=7)
        except Exception:
            u6_cat_alerts = []
        try:
            prev_gid = (prev_state or {}).get("global_macro_regime_id") if isinstance(prev_state, dict) else None
            u6_macro_alert = build_macro_regime_alert(prev_regime_id=prev_gid)
            if u6_macro_alert and u6_macro_alert.get("cur_regime_id"):
                cur_state["global_macro_regime_id"] = u6_macro_alert["cur_regime_id"]
        except Exception:
            u6_macro_alert = None
        if watch_codes:
            try:
                from .store import DEFAULT_DB, Store
                if DEFAULT_DB.exists():
                    _st = Store(DEFAULT_DB, readonly=True)
                    try:
                        u6_rev_rr = compute_monthly_revenue_run_rate(_st, watch_codes)
                        u6_overhang = build_overhang_alerts(_st, watch_codes)
                        u6_red_lines = format_watchlist_red_line_digest(_st, watch_codes)
                    finally:
                        _st.db.close()
            except Exception:
                u6_rev_rr = []

    try:
        msg = format_message(
            data,
            research=research,
            prev_state=prev_state,
            sync_state=sync_state,
            freshness_state=freshness_state,
            include_traffic_lights=a.with_summary,
            public_only=not a.include_ua_changes,
            catalyst_alerts=u6_cat_alerts,
            revenue_run_rate=u6_rev_rr,
            overhang_alerts=u6_overhang,
            macro_regime_alert=u6_macro_alert,
            watchlist_red_lines=locals().get("u6_red_lines") or None,
        )
    except ValueError as e:
        # 合規斷言命中時不讓排程靜默崩潰，改發固定安全告警文字並回傳非 0（讓失敗看得見）
        compliance_blocked = True
        print(f"[COMPLIANCE BLOCK] {e}", file=sys.stderr)
        ops_alerts = list(ops_alerts) + ["推播內容觸及合規禁語，已自動攔下（詳見本機 stderr 日誌）"]
        msg = None

    if ops_alerts:
        ops_block = "\n".join(
            [f"【UAnalyze 排程異常】{_dt.date.today().isoformat()}"] + [f"🚨 {x}" for x in ops_alerts]
        )
        msg = f"{ops_block}\n\n{msg}" if msg else f"{ops_block}\n\n※ 純屬系統運作狀態通知，非投資推介。"
    if not msg:
        # 無訊息且非 dry-run 時同步更新基準狀態，同時保留既有的 sent_fingerprints 防被洗掉
        if not a.dry_run and cur_state:
            merged_idle = dict(cur_state)
            if isinstance((prev_state or {}).get("sent_fingerprints"), dict):
                merged_idle["sent_fingerprints"] = dict(prev_state["sent_fingerprints"])
            _carry_ops_reported(merged_idle, prev_state)
            if prev_state != merged_idle:
                state_p.parent.mkdir(parents=True, exist_ok=True)
                state_p.write_text(json.dumps(merged_idle, ensure_ascii=False, indent=2), encoding="utf-8")
        print("今天沒有異常變化或 5.0 例外訊號，無需推播")
        return 1 if compliance_blocked else 0
    if a.dry_run:
        print(msg)
        return 1 if compliance_blocked else 0

    now = _dt.datetime.now()
    # 靜音時段與冷卻防洗版（緊急 --ops-alert 永遠穿透不壓抑）
    if not ops_alerts and is_in_quiet_hours(now, a.quiet_hours):
        print("目前處於靜音時段，略過非緊急推播（既有基準狀態維持不變）")
        return 0
    fp = message_fingerprint(msg)
    if not ops_alerts and is_cooled_down(fp, prev_state, now=now, cooldown_hours=a.cooldown_hours):
        print("相同推播內容仍在冷卻視窗內，略過重複發送")
        return 0

    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        # 有訊息要推卻沒有管道，是「應推而沒推」：回傳非 0 讓排程與 log 看得見，且不更新基準狀態（之後補上設定仍會推）。
        print(
            "應推播但未設定 TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID（請寫進 repo 根目錄 .env）："
            f"本次有 {len(msg.splitlines())} 行訊息沒有送出",
            file=sys.stderr,
        )
        return EXIT_NO_CHANNEL
    try:
        # 太長就拆成多則依序送；全部送達才算成功（中途失敗下次整批重送，寧可重複不可漏報）
        ok = all(bool(send_telegram(part, token, chat_id).get("ok")) for part in split_for_telegram(msg))
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as e:
        # 斷網或對方沒回應：不寫任何狀態，下次連得上時由 --ops-catchup 補報
        print(f"Telegram 推播送不出去（{type(e).__name__}: {e}）；排程異常會在下次連得上時補報", file=sys.stderr)
        return 1
    print(f"Telegram 推播完成：ok={ok}")
    # 送達才記「已報」：補報的每一輪，加上呼叫端這一輪（它的異常就是這次帶進來的 --ops-alert，或這次送出的合規攔截告警）
    sent_sigs = [c["sig"] for c in catchup] if ok else []
    if ok and (has_own_alerts or compliance_blocked) and a.ops_self:
        self_sig = ops_status.running_sig(ops_doc, a.ops_self)
        if self_sig:
            sent_sigs.append(self_sig)
    if ok and sent_sigs and (a.ops_only or compliance_blocked):
        # 這兩種情況不更新研究基準狀態，只補記已報簽章
        only_ops = _carry_ops_reported(dict(prev_state or {}), prev_state, sent_sigs, now)
        state_p.parent.mkdir(parents=True, exist_ok=True)
        state_p.write_text(json.dumps(only_ops, ensure_ascii=False, indent=2), encoding="utf-8")
    if ok and not a.ops_only and not compliance_blocked:
        # 若當日 research 檔缺席導致 cur_state 為空，以 prev_state 為底只更新 sent_fingerprints，絕不洗掉既有基準
        merged_state = dict(cur_state) if cur_state else dict(prev_state or {})
        sent_fps = dict((prev_state or {}).get("sent_fingerprints") or {})
        sent_fps[fp] = now.isoformat(timespec="seconds")
        # 僅保留最近 50 筆指紋避免狀態檔膨脹
        merged_state["sent_fingerprints"] = dict(list(sent_fps.items())[-50:])
        _carry_ops_reported(merged_state, prev_state, sent_sigs, now)
        state_p.parent.mkdir(parents=True, exist_ok=True)
        state_p.write_text(json.dumps(merged_state, ensure_ascii=False, indent=2), encoding="utf-8")
    return 1 if (compliance_blocked or not ok) else 0



def build_pre_event_catalyst_alerts(
    codes: list[str] | None = None,
    *,
    today: _dt.date | None = None,
    window_days: int = 7,
    path: Path | None = None,
) -> list[dict[str, Any]]:
    """建立 D-7 / D-1 重大催化劑事前倒數預警清單（純確定性離線比對）。"""
    from .catalyst_engine import CATALYST_FILE, get_upcoming_catalysts

    cat_path = path if path is not None else CATALYST_FILE
    items = get_upcoming_catalysts(today=today, horizon_days=window_days, path=cat_path)
    code_set = {str(c).strip() for c in (codes or []) if str(c).strip()}
    alerts: list[dict[str, Any]] = []
    for it in items:
        ev_codes = [str(x).strip() for x in (it.get("codes") or []) if str(x).strip()]
        if code_set and ev_codes and not (code_set & set(ev_codes)):
            continue
        days_away = int(it.get("days_away", 0))
        if days_away < 0 or days_away > window_days:
            continue
        urgency = "D-1 臨界倒數" if days_away <= 1 else f"D-{days_away} 事前預警"
        matched_codes = sorted(code_set & set(ev_codes)) if (code_set and ev_codes) else ev_codes[:4]
        code_tag = f"（{'／'.join(matched_codes)}）" if matched_codes else ""
        line = (
            f"• [{urgency}] {it.get('date', '')} {it.get('title', '')}{code_tag}"
            f"｜驗證指標：{it.get('verify_metric', '—')}"
        )
        alerts.append({
            "id": it.get("id"),
            "date": it.get("date"),
            "days_away": days_away,
            "urgency": urgency,
            "title": it.get("title"),
            "codes": matched_codes,
            "verify_metric": it.get("verify_metric"),
            "line": line,
        })
    alerts.sort(key=lambda x: (x["days_away"], str(x.get("date") or "")))
    return alerts


def compute_monthly_revenue_run_rate(
    store: Any,
    codes: list[str],
    *,
    beat_threshold_pct: float = 20.0,
    miss_threshold_pct: float = -15.0,
    gm_drop_warn_pp: float = -1.5,
) -> list[dict[str, Any]]:
    """以最新單季已公布月營收對比去年同期，並強制交叉檢核最近兩季毛利率變化，防止「量增毛利崩」假利多。"""
    results: list[dict[str, Any]] = []
    names = store.names() if hasattr(store, "names") else {}
    for raw_c in codes:
        c = str(raw_c).strip()
        if not c:
            continue
        rows = store.db.execute(
            "SELECT date, revenue, yoy FROM revenue WHERE code=? AND revenue IS NOT NULL ORDER BY date DESC LIMIT 24",
            (c,),
        ).fetchall()
        if not rows:
            continue
        rev_map = {str(d): float(r) for d, r, _ in rows}
        yoy_map = {str(d): (float(y) if y is not None else None) for d, _, y in rows}
        latest_ym = str(rows[0][0])
        m_ym = re.fullmatch(r"(\d{4})-(\d{2})", latest_ym)
        if not m_ym:
            continue
        yr, mo = int(m_ym.group(1)), int(m_ym.group(2))
        q_idx = (mo - 1) // 3 + 1
        q_start_mo = (q_idx - 1) * 3 + 1
        cur_months = [f"{yr:04d}-{m:02d}" for m in range(q_start_mo, mo + 1)]
        prv_months = [f"{yr - 1:04d}-{m:02d}" for m in range(q_start_mo, mo + 1)]
        if not all(k in rev_map for k in cur_months):
            continue
        qtd_cur = sum(rev_map[k] for k in cur_months)
        qtd_prv = 0.0
        ok_prv = True
        for ck, pk in zip(cur_months, prv_months):
            if pk in rev_map:
                qtd_prv += rev_map[pk]
            else:
                yv = yoy_map.get(ck)
                if yv is not None and (1.0 + yv / 100.0) > 0:
                    qtd_prv += rev_map[ck] / (1.0 + yv / 100.0)
                else:
                    ok_prv = False
                    break
        if not ok_prv or qtd_prv <= 0:
            continue
        rr_yoy = round((qtd_cur - qtd_prv) / qtd_prv * 100.0, 2)

        # 交叉檢核最近兩季毛利率變化（防「營收暴衝、毛利崩跌」陷阱）
        gm_rows = store.db.execute(
            "SELECT date, revenue_q, gross_q FROM fin_market WHERE code=? AND revenue_q > 0 AND gross_q IS NOT NULL ORDER BY date DESC LIMIT 2",
            (c,),
        ).fetchall()
        gm_now: float | None = None
        gm_qoq_pp: float | None = None
        gm_quarter: str | None = None
        if gm_rows:
            gm_quarter = str(gm_rows[0][0])
            gm_now = round(float(gm_rows[0][2]) / float(gm_rows[0][1]) * 100.0, 2)
            if len(gm_rows) >= 2:
                gm_prev = float(gm_rows[1][2]) / float(gm_rows[1][1]) * 100.0
                gm_qoq_pp = round(gm_now - gm_prev, 2)

        margin_warning = bool(gm_qoq_pp is not None and gm_qoq_pp <= gm_drop_warn_pp)
        if rr_yoy >= beat_threshold_pct and margin_warning:
            sig = "rev_up_margin_warn"
            tag = f"營收高增但毛利承壓警示（{gm_quarter} 毛利季減 {gm_qoq_pp:+.1f}pp，防量增價跌）"
        elif rr_yoy >= beat_threshold_pct:
            sig = "rev_momentum_strong"
            tag = "營收高增速動能（仍須對照市場既有共識與毛利兌現）"
        elif rr_yoy <= miss_threshold_pct:
            sig = "rev_momentum_weak"
            tag = "營收動能落後警戒"
        else:
            sig = "in_line"
            tag = "符合常態"

        nm = (names.get(c) or {}).get("name") or c
        q_label = f"{yr}Q{q_idx}（前 {len(cur_months)} 月累計，截至 {latest_ym}）"
        gm_note = f"｜{gm_quarter} 毛利 {gm_now:.1f}%（QoQ {gm_qoq_pp:+.1f}pp）" if (gm_now is not None and gm_qoq_pp is not None) else ""
        results.append({
            "code": c,
            "name": nm,
            "quarter": f"{yr}Q{q_idx}",
            "months_covered": len(cur_months),
            "latest_month": latest_ym,
            "qtd_revenue": round(qtd_cur, 1),
            "prev_qtd_revenue": round(qtd_prv, 1),
            "run_rate_yoy_pct": rr_yoy,
            "gm_latest_pct": gm_now,
            "gm_qoq_pp": gm_qoq_pp,
            "margin_warning": margin_warning,
            "signal": sig,
            "label": tag,
            "summary": f"{nm}({c}) {q_label} 營收年增 {rr_yoy:+.1f}%{gm_note} → {tag}",
        })
    results.sort(key=lambda x: -abs(float(x["run_rate_yoy_pct"])))
    return results


if __name__ == "__main__":
    sys.exit(main())


def build_overhang_alerts(
    store: Any,
    codes: list[str],
    *,
    today: _dt.date | None = None,
    catalyst_path: Path | None = None,
) -> list[dict[str, Any]]:
    """掃描持股／觀察名單之四層前置稀釋與大股東籌碼警報（僅回傳有異常標的，高風險優先排序）。"""
    from .catalyst_engine import CATALYST_FILE, detect_equity_dilution

    names_map = store.names() if hasattr(store, "names") else {}
    out: list[dict[str, Any]] = []
    cpath = catalyst_path or CATALYST_FILE
    for raw_c in codes:
        c = str(raw_c or "").strip()
        if not c:
            continue
        res = detect_equity_dilution(store, c, catalyst_path=cpath, today=today)
        if res.get("dilution_warning"):
            nm = (names_map.get(c) or {}).get("name", c)
            out.append({**res, "name": nm})
    sev_rank = {"high": 0, "moderate": 1, "none": 2}
    out.sort(key=lambda x: (sev_rank.get(str(x.get("severity")), 9), x.get("code", "")))
    return out


def build_macro_regime_alert(
    cur_macro: dict[str, Any] | None = None,
    *,
    prev_regime_id: str | None = None,
    macro_path: Path | None = None,
) -> dict[str, Any] | None:
    """比對目前全球總經體制與前次已通知體制；僅在體制切換時回傳合規警示物件（平時不洗版）。"""
    from .global_forecast import (
        GLOBAL_MACRO_FILE,
        classify_global_macro_regime,
        load_global_macro_snapshot,
    )

    m_path = macro_path if macro_path is not None else GLOBAL_MACRO_FILE
    snap = cur_macro if isinstance(cur_macro, dict) else load_global_macro_snapshot(m_path)
    reg = classify_global_macro_regime(snap)
    cur_id = str(reg.get("regime_id") or "")
    changed = bool(prev_regime_id and cur_id and prev_regime_id != cur_id)
    sig = reg.get("signals") or {}
    summary = (
        f"全球總經體制切換：{prev_regime_id} → {reg.get('regime_label')}"
        if changed
        else f"全球總經體制：{reg.get('regime_label')}"
    )
    from .global_signals import load_global_signals_snapshot, score_global_signals_pillar
    p7 = score_global_signals_pillar(load_global_signals_snapshot(), sig)
    vtr = sig.get("vix_term_ratio")
    tail_note = f"｜尾端警示：{p7['tail_risk_flags'][0]}" if p7.get("tail_risk_flags") else ""
    vtr_note = f" (VIX/3M={vtr:.2f})" if isinstance(vtr, (int, float)) else ""
    from .regime_falsification_engine import load_v15_monetary_microstructure_bundle
    v15_p9 = load_v15_monetary_microstructure_bundle().get("pillar_9") or {}
    v15_state = str(v15_p9.get("systemic_state") or "NORMAL")
    v15_trig = int(v15_p9.get("triggered_stress_count") or 0)
    v15_tot = int(v15_p9.get("total_falsification_checks") or 8)
    v15_stale = bool((v15_p9.get("freshness") or {}).get("stale_warning", False))
    v15_fresh_tag = "[待同步]" if v15_stale else ""
    v15_note = f"｜v15管道{v15_fresh_tag}:{v15_state}({v15_trig}/{v15_tot},波動{v15_p9.get('volatility_band_multiplier', 1.0)}x)"
    if v15_state in ("PLUMBING_STRESS", "SYSTEMIC_DRY_UP") or v15_trig >= 3:
        changed = True
    line = (
        f"• {summary}｜US10Y {sig.get('us10y', '—')}% / HY OAS {sig.get('hy_oas', '—')}% / "
        f"VIX {sig.get('vix', '—')}{vtr_note} / DXY {sig.get('dxy_broad', '—')}{tail_note}{v15_note}"
    )
    assert_clean_debate([line])
    return {
        "changed": changed,
        "prev_regime_id": prev_regime_id,
        "cur_regime_id": cur_id,
        "cur_regime_label": reg.get("regime_label"),
        "summary": summary,
        "line": line,
    }


def format_watchlist_red_line_digest(store: Any, codes: list[str]) -> str:
    """v22：盤後掃描自選股／持股是否觸發三條紅線，僅於有異常時輸出白話提醒（無異常回傳空字串）。"""
    try:
        from .executive_brief import check_watchlist_red_lines
        hits = check_watchlist_red_lines(store, codes)
    except Exception:
        return ""
    if not hits:
        return ""
    lines = ["🚨 自選股紅線快訊（觸發基本面／籌碼警戒）"]
    for h in hits[:10]:
        lines.append(f"• {h['name']}（{h['code']}）：" + "；".join(h["triggers"]))
    assert_clean_debate(lines)
    return "\n".join(lines)
