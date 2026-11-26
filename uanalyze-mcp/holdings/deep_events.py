"""UAnalyze 5.5 B2：財報結構深剖（存貨×折舊時滯）× S3 開獎夜事件轉折榜 × 董監質押與公司行事曆引擎。

三大核心模組（100% 免費官方公開源、純確定性計算、零買賣禁語、零 LaTeX）：
1. Stage B 財報結構深剖（`sync_stock_deep_fin` / `analyze_stock_deep_structure`）：
   - 復用 MOPS `ajax_t164sb03/04/05` 永久快取，補抓應收帳款（DSO 塞貨偵測）、不動產廠房設備（PPE）、
     折舊與攤銷 TTM 與資本支出 CAPEX TTM。
   - 計算 `CAPEX / TTM營收`、`折舊攤銷 / TTM毛利`、`CAPEX / 折舊攤銷倍數` 與 `EBITDA 估算`，
     判讀公司處於「擴產初期折舊壓抑毛利（甜蜜觀察期）」或「成熟收割期」（方法庫第 25、38 節）。
   - 支援選填寫入財報附註之存貨三細項（原料／在製品 WIP／製成品）；公開彙總表未揭露時誠實標示，
     改以「存貨變動 × 合約負債季增 × DSO × 存銷比」交叉判讀備料接單 vs 成品滯銷。
2. S3 開獎夜事件轉折榜（`compute_earnings_night_radar`）：
   - 月營收開獎榜：計算全市場最新單月營收相對過去 12～36 個月之季節性常模 Z-Score 與加速差，
     隔離業外陷阱與營建單季交屋波動，並對照 16 條細分供應鏈＋官方產業計算 `>= 3` 家細族群集體共振。
   - 季報開獎榜：最新單季三率雙升＋營業費用稀釋飛輪（本業純度 `>= 80%`）vs 業外灌水假低 PE 警戒隔離池。
3. 董監質押異常 × 內部人事前轉讓申報 × 法說會／除權息行事曆（`sync_governance_and_events` / `query_governance_and_events`）：
   - 串接 6 支 2026-11-24 一手實測通過之官方免費端點：
     TWSE `t187ap11_L` / TPEx `mopsfin_t187ap11_O`（董監持股與質押）、
     TWSE `t187ap12_L` / TPEx `mopsfin_t187ap12_O`（每日內部人事前轉讓申報）、
     MOPS `ajax_t100sb02_1`（上市櫃法說會行事曆與簡報檔名）、
     TWSE `TWT48U_ALL` / TPEx `tpex_exright_prepost`（除權除息預告表）。

用法（在 uanalyze-mcp 資料夾）：
  python -X utf8 -m holdings.deep_events --sync-gov
  python -X utf8 -m holdings.deep_events --radar
  python -X utf8 -m holdings.deep_events --deep 2330 [--fetch]
  python -X utf8 -m holdings.deep_events --gov [--code 2330]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import re
import statistics
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from public_data import (  # noqa: E402
    MOPS_CONFERENCE_CALENDAR,
    PublicData,
    PublicHttp,
    SNAPSHOT_TTL,
    TPEX_OPENAPI,
    TWSE_OPENAPI,
    decode_html,
    to_number,
)
from .fundamentals import _consecutive_4_rows, _sum4, compute_market_fundamentals, parse_quarter_label
from .peers import load_supply_chains
from .store import Store

DISCLAIMER = (
    "免責聲明：本財報結構深剖、開獎夜事件轉折與董監質押／公司行事曆資料完全由台灣證交所、櫃買中心與公開資訊觀測站"
    "官方公開端點確定性彙整，僅供客觀研究參考，不構成任何投資推介或買賣建議。"
)

TWSE_INSIDER_PLEDGE = f"{TWSE_OPENAPI}/t187ap11_L"
TPEX_INSIDER_PLEDGE = f"{TPEX_OPENAPI}/mopsfin_t187ap11_O"
TWSE_INSIDER_TRANSFER = f"{TWSE_OPENAPI}/t187ap12_L"
TPEX_INSIDER_TRANSFER = f"{TPEX_OPENAPI}/mopsfin_t187ap12_O"
TWSE_EXDIV_PREANNOUNCE = "https://openapi.twse.com.tw/v1/exchangeReport/TWT48U_ALL"
TPEX_EXDIV_PREANNOUNCE = f"{TPEX_OPENAPI}/tpex_exright_prepost"


def _roc_compact_to_iso(s: str | None) -> str | None:
    """將民國日期字串（'1151125' 或 '115/11/25'）轉為西元 'YYYY-MM-DD'。"""
    if not s:
        return None
    t = str(s).strip()
    m_slash = re.match(r"^(\d{2,3})/(\d{1,2})/(\d{1,2})", t)
    if m_slash:
        y, mo, da = int(m_slash.group(1)) + 1911, int(m_slash.group(2)), int(m_slash.group(3))
        try:
            return dt.date(y, mo, da).isoformat()
        except ValueError:
            return None
    digits = "".join(ch for ch in t if ch.isdigit())
    if len(digits) == 7:
        y, mo, da = int(digits[:3]) + 1911, int(digits[3:5]), int(digits[5:7])
        try:
            return dt.date(y, mo, da).isoformat()
        except ValueError:
            return None
    if len(digits) == 8:
        y, mo, da = int(digits[:4]), int(digits[4:6]), int(digits[6:8])
        try:
            return dt.date(y, mo, da).isoformat()
        except ValueError:
            return None
    return None


def _roc_ym_to_iso(s: str | None) -> str | None:
    """'11510' -> '2026-10'。"""
    if not s:
        return None
    digits = "".join(ch for ch in str(s) if ch.isdigit())
    if len(digits) == 5:
        return f"{int(digits[:3]) + 1911:04d}-{int(digits[3:5]):02d}"
    if len(digits) == 6:
        return f"{int(digits[:4]):04d}-{int(digits[4:6]):02d}"
    return None


def _pct_val(s: Any) -> float | None:
    if s is None:
        return None
    return to_number(str(s).replace("%", "").strip())


# ── 一、純函式解析：董監質押、內部人轉讓、法說會與除權息預告 ──────────────────

def parse_insider_pledge(raw: bytes, market: str, src: str) -> list[dict[str, Any]]:
    """解析 TWSE t187ap11_L / TPEx mopsfin_t187ap11_O 董監持股明細，彙總為每家公司最新設質風險指標。

    口徑說明：僅彙總內部人本人持股與設質（不含配偶及未成年子女等關係人持股）；
    缺有效資料年月（YYYY-MM）之列直接略過，並先依 (code, ym, 職稱, 姓名) 去重避免重複加總。
    """
    rows = json.loads(raw.decode("utf-8", errors="replace"))
    if not isinstance(rows, list):
        return []
    # 先以 (code, ym, role, person_name) 去重（保留最新／持股最大列）
    dedup: dict[tuple[str, str, str, str], tuple[float, float, float | None, str]] = {}
    for raw_r in rows:
        if not isinstance(raw_r, dict):
            continue
        r = {str(k).strip(): v for k, v in raw_r.items()}
        code = str(r.get("公司代號") or r.get("SecuritiesCompanyCode") or "").strip()
        if not re.fullmatch(r"\d{4,6}", code):
            continue
        ym = _roc_ym_to_iso(r.get("資料年月"))
        if not ym or not re.fullmatch(r"\d{4}-\d{2}", ym):
            continue
        cur_sh = max(0.0, to_number(r.get("目前持股")) or 0.0)
        pl_sh = max(0.0, to_number(r.get("設質股數")) or 0.0)
        pl_pct = _pct_val(r.get("設質股數佔持股比例"))
        if pl_pct is None and cur_sh > 0:
            pl_pct = round(pl_sh / cur_sh * 100.0, 2)
        role = str(r.get("職稱") or "").strip()
        person = str(r.get("姓名") or "").strip()
        dkey = (code, ym, role, person)
        old = dedup.get(dkey)
        if old is None or cur_sh > old[0]:
            dedup[dkey] = (cur_sh, pl_sh, pl_pct, role)

    agg: dict[tuple[str, str], dict[str, Any]] = {}
    for (code, ym, _, _), (cur_sh, pl_sh, pl_pct, role) in dedup.items():
        slot = agg.setdefault((code, ym), {
            "code": code, "ym": ym, "market": market,
            "total_shares": 0.0, "pledged_shares": 0.0,
            "max_pledge_pct": 0.0, "max_pledge_role": "",
            "high_pledge_count": 0, "insider_count": 0, "src": src,
        })
        slot["total_shares"] += cur_sh
        slot["pledged_shares"] += pl_sh
        slot["insider_count"] += 1
        if pl_pct is not None and cur_sh > 0:
            if pl_pct >= 50.0:
                slot["high_pledge_count"] += 1
            if pl_pct > slot["max_pledge_pct"]:
                slot["max_pledge_pct"] = round(pl_pct, 2)
                slot["max_pledge_role"] = role

    out: list[dict[str, Any]] = []
    for slot in agg.values():
        tot = slot["total_shares"]
        slot["avg_pledge_pct"] = round(slot["pledged_shares"] / tot * 100.0, 2) if tot > 0 else 0.0
        slot["total_shares"] = round(tot, 0)
        slot["pledged_shares"] = round(slot["pledged_shares"], 0)
        out.append(slot)
    return out


def parse_insider_transfers(raw: bytes, market: str, src: str) -> list[dict[str, Any]]:
    """解析 TWSE t187ap12_L / TPEx mopsfin_t187ap12_O 每日內部人事前轉讓申報表。"""
    rows = json.loads(raw.decode("utf-8", errors="replace"))
    if not isinstance(rows, list):
        return []
    out: list[dict[str, Any]] = []
    for raw_r in rows:
        if not isinstance(raw_r, dict):
            continue
        r = {str(k).strip(): v for k, v in raw_r.items()}
        code = str(r.get("公司代號") or r.get("SecuritiesCompanyCode") or "").strip()
        if not re.fullmatch(r"\d{4,6}", code):
            continue
        name = str(r.get("公司名稱") or r.get("CompanyName") or "").strip()
        ev_date = _roc_compact_to_iso(r.get("出表日期") or r.get("Date")) or dt.date.today().isoformat()
        role = str(r.get("申報人身分") or r.get("申請人身分") or "").strip()
        person = str(r.get("姓名") or "").strip()
        method = str(r.get("預定轉讓方式及股數-轉讓方式") or "").strip()
        sh_raw = (
            to_number(r.get("預定轉讓方式及股數-轉讓股數"))
            or to_number(r.get("預定轉讓總股數-自有持股"))
            or to_number(r.get("每日於盤中交易最大得轉讓股數"))
        )
        lots_s = f"{round(sh_raw / 1000.0, 1):,.1f} 張" if sh_raw else "未列股數"
        period = str(r.get("有效轉讓期間") or "").strip()
        title = f"{role} {person}（{method or '轉讓'}）".strip()
        detail = f"預定轉讓 {lots_s}" + (f"｜有效期間 {period}" if period else "")
        out.append({
            "code": code,
            "event_date": ev_date,
            "event_type": "insider_transfer",
            "name": name,
            "title": title[:120],
            "detail": detail[:240],
            "extra": json.dumps({"market": market, "method": method, "shares": sh_raw, "role": role}, ensure_ascii=False),
            "src": src,
        })
    return out


def parse_mops_conferences(html_text: str, market: str, src: str) -> list[dict[str, Any]]:
    """解析 MOPS ajax_t100sb02_1 上市櫃法人說明會行事曆。"""
    if "查無符合條件" in html_text or "資料庫中查無需求資料" in html_text:
        return []
    out: list[dict[str, Any]] = []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", html_text, re.S | re.I):
        cells = [
            re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", c)).replace("\xa0", " ").strip()
            for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", tr, re.S | re.I)
        ]
        if len(cells) < 6:
            continue
        code = cells[0].strip()
        if not re.fullmatch(r"\d{4,6}", code):
            continue
        name = cells[1].strip()
        ev_date = _roc_compact_to_iso(cells[2])
        if not ev_date:
            continue
        ev_time = cells[3].strip()
        loc = cells[4].strip()
        summary = cells[5].strip()
        pdf_zh = cells[6].strip() if len(cells) > 6 else ""
        title = f"法人說明會 {ev_time}".strip()
        detail = f"地點：{loc}｜{summary}"
        out.append({
            "code": code,
            "event_date": ev_date,
            "event_type": "conference",
            "name": name,
            "title": title[:120],
            "detail": detail[:300],
            "extra": json.dumps({"market": market, "time": ev_time, "location": loc, "pdf": pdf_zh}, ensure_ascii=False),
            "src": src,
        })
    return out


def parse_exdiv_preannounce(raw: bytes, market: str, src: str) -> list[dict[str, Any]]:
    """解析上市 TWT48U_ALL / 上櫃 tpex_exright_prepost 除權除息預告表。"""
    rows = json.loads(raw.decode("utf-8", errors="replace"))
    if not isinstance(rows, list):
        return []
    out: list[dict[str, Any]] = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        code = str(r.get("Code") or r.get("SecuritiesCompanyCode") or "").strip()
        if not re.fullmatch(r"\d{4,6}", code):
            continue
        name = str(r.get("Name") or r.get("CompanyName") or "").strip()
        ev_date = _roc_compact_to_iso(r.get("Date") or r.get("ExRrightsExDividendDate"))
        if not ev_date:
            continue
        kind = str(r.get("Exdividend") or r.get("ExRrightsExDividend") or "除權息").strip()
        cash = to_number(r.get("CashDividend"))
        stock = to_number(r.get("StockDividendRatio"))
        parts = []
        if cash and cash > 0:
            parts.append(f"現金股利 {cash:.2f} 元")
        if stock and stock > 0:
            parts.append(f"股票股利 {stock:.2f}")
        title = f"除權息預告（{kind}）"
        detail = "、".join(parts) if parts else f"{kind}預告（金額依公告）"
        out.append({
            "code": code,
            "event_date": ev_date,
            "event_type": "ex_dividend",
            "name": name,
            "title": title,
            "detail": detail,
            "extra": json.dumps({"market": market, "cash_dividend": cash, "stock_dividend": stock}, ensure_ascii=False),
            "src": src,
        })
    return out


def sync_governance_and_events(
    store: Store | None = None,
    *,
    today: dt.date | None = None,
    http: PublicHttp | None = None,
    ttl: float | None = SNAPSHOT_TTL,
    log=print,
) -> dict[str, Any]:
    """同步全市場董監質押、內部人轉讓事前申報、法說會行事曆（當月＋下月）與除權息預告。"""
    store = store or Store()
    today = today or dt.date.today()
    http = http or PublicHttp()
    stats = {"pledge": 0, "transfer": 0, "conference": 0, "ex_dividend": 0, "errors": []}

    # 1. 董監持股與質押（上市＋上櫃）
    for mkt, url in (("sii", TWSE_INSIDER_PLEDGE), ("otc", TPEX_INSIDER_PLEDGE)):
        try:
            raw, meta = http.fetch(url, ttl=ttl)
            parsed = parse_insider_pledge(raw, mkt, meta.get("url") or url)
            stats["pledge"] += store.upsert("insider_pledge", parsed)
        except Exception as e:
            stats["errors"].append(f"pledge_{mkt}: {e}")
            log(f"[治理] 董監質押 {mkt} 失敗：{e}")

    # 2. 每日內部人事前轉讓申報（上市＋上櫃）
    for mkt, url in (("sii", TWSE_INSIDER_TRANSFER), ("otc", TPEX_INSIDER_TRANSFER)):
        try:
            raw, meta = http.fetch(url, ttl=ttl)
            parsed = parse_insider_transfers(raw, mkt, meta.get("url") or url)
            stats["transfer"] += store.upsert("corporate_events", parsed)
        except Exception as e:
            stats["errors"].append(f"transfer_{mkt}: {e}")
            log(f"[治理] 內部人轉讓 {mkt} 失敗：{e}")

    # 3. 除權除息預告（上市＋上櫃）
    for mkt, url in (("sii", TWSE_EXDIV_PREANNOUNCE), ("otc", TPEX_EXDIV_PREANNOUNCE)):
        try:
            raw, meta = http.fetch(url, ttl=ttl)
            parsed = parse_exdiv_preannounce(raw, mkt, meta.get("url") or url)
            stats["ex_dividend"] += store.upsert("corporate_events", parsed)
        except Exception as e:
            stats["errors"].append(f"exdiv_{mkt}: {e}")
            log(f"[治理] 除權息預告 {mkt} 失敗：{e}")

    # 4. MOPS 法說會行事曆（當月＋下月，上市＋上櫃）
    months_to_check = [(today.year, today.month)]
    ny, nm = (today.year + 1, 1) if today.month == 12 else (today.year, today.month + 1)
    months_to_check.append((ny, nm))
    for yr, mo in months_to_check:
        roc_y = yr - 1911
        for mkt in ("sii", "otc"):
            try:
                raw, meta = http.fetch(
                    MOPS_CONFERENCE_CALENDAR,
                    data={
                        "encodeURIComponent": 1, "step": 1, "firstin": 1, "off": 1,
                        "TYPEK": mkt, "year": roc_y, "month": f"{mo:02d}",
                    },
                    ttl=ttl,
                )
                parsed = parse_mops_conferences(decode_html(raw), mkt, meta.get("url") or MOPS_CONFERENCE_CALENDAR)
                stats["conference"] += store.upsert("corporate_events", parsed)
            except Exception as e:
                stats["errors"].append(f"conf_{mkt}_{yr}{mo:02d}: {e}")
                log(f"[行事曆] 法說會 {mkt} {yr}-{mo:02d} 失敗：{e}")

    log(
        f"[治理與行事曆] 同步完成：董監質押 {stats['pledge']} 檔｜內部人轉讓 {stats['transfer']} 筆｜"
        f"法說會 {stats['conference']} 場｜除權息預告 {stats['ex_dividend']} 檔"
    )
    return stats


def query_governance_and_events(
    store: Store | None = None,
    *,
    code: str | None = None,
    today: dt.date | None = None,
    days_ahead: int = 30,
    min_pledge_pct: float = 40.0,
    limit: int = 20,
) -> dict[str, Any]:
    """查詢單股或全市場董監高質押警戒、近期內部人轉讓申報與即將召開法說會／除權息行事曆。"""
    store = store or Store()
    today = today or dt.date.today()
    names = store.names()
    t0 = (today - dt.timedelta(days=7)).isoformat()
    t1 = (today + dt.timedelta(days=days_ahead)).isoformat()

    if code:
        c = code.strip()
        pl_rows = [
            dict(r) for r in store.db.execute(
                "SELECT * FROM insider_pledge WHERE code=? AND ym GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]' ORDER BY ym DESC LIMIT 2",
                (c,),
            )
        ]
        ev_rows = [
            dict(r) for r in store.db.execute(
                "SELECT * FROM corporate_events WHERE code=? AND event_date>=? ORDER BY event_date ASC LIMIT 20",
                (c, t0),
            )
        ]
        pl = pl_rows[0] if pl_rows else None
        pledge_flag = "無資料"
        if pl:
            if pl["max_pledge_pct"] >= 60.0 or pl["avg_pledge_pct"] >= 40.0:
                pledge_flag = "高質押警戒（防大盤急跌斷頭風險）"
            elif pl["max_pledge_pct"] >= 30.0:
                pledge_flag = "中度質押（持續觀察）"
            else:
                pledge_flag = "低質押正常"
        return {
            "ok": True,
            "mode": "stock",
            "code": c,
            "name": (names.get(c) or {}).get("name", c),
            "pledge": pl,
            "pledge_flag": pledge_flag,
            "pledge_scope_note": "僅彙總董監／內部人本人持股與設質（不含配偶及未成年子女等關係人持股）",
            "events": ev_rows,
            "disclaimer": DISCLAIMER,
        }

    # 全市場最新董監高質押榜（僅取標準 YYYY-MM 格式，防非標準值覆蓋）
    latest_ym_row = store.db.execute(
        "SELECT MAX(ym) FROM insider_pledge WHERE ym GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]'"
    ).fetchone()
    latest_ym = latest_ym_row[0] if latest_ym_row else None
    high_pledge: list[dict[str, Any]] = []
    if latest_ym:
        for r in store.db.execute(
            "SELECT * FROM insider_pledge WHERE ym=? AND (avg_pledge_pct>=? OR max_pledge_pct>=?) "
            "ORDER BY avg_pledge_pct DESC, max_pledge_pct DESC LIMIT ?",
            (latest_ym, min_pledge_pct, min_pledge_pct + 15.0, limit),
        ):
            d = dict(r)
            d["name"] = (names.get(d["code"]) or {}).get("name", d["code"])
            high_pledge.append(d)

    upcoming_confs = [
        dict(r) for r in store.db.execute(
            "SELECT * FROM corporate_events WHERE event_type='conference' AND event_date>=? AND event_date<=? "
            "ORDER BY event_date ASC, code ASC LIMIT ?",
            (today.isoformat(), t1, limit),
        )
    ]
    recent_transfers = [
        dict(r) for r in store.db.execute(
            "SELECT * FROM corporate_events WHERE event_type='insider_transfer' AND event_date>=? "
            "ORDER BY event_date DESC, code ASC LIMIT ?",
            (t0, limit),
        )
    ]
    upcoming_exdiv = [
        dict(r) for r in store.db.execute(
            "SELECT * FROM corporate_events WHERE event_type='ex_dividend' AND event_date>=? AND event_date<=? "
            "ORDER BY event_date ASC, code ASC LIMIT ?",
            (today.isoformat(), t1, limit),
        )
    ]
    return {
        "ok": True,
        "mode": "market",
        "asof": today.isoformat(),
        "pledge_ym": latest_ym,
        "high_pledge_alerts": high_pledge,
        "upcoming_conferences": upcoming_confs,
        "recent_insider_transfers": recent_transfers,
        "upcoming_ex_dividends": upcoming_exdiv,
        "disclaimer": DISCLAIMER,
    }


# ── 二、Stage B 財報結構深剖（存貨三細項／備料判讀 × CAPEX 折舊時滯曲線） ────

def sync_stock_deep_fin(
    store: Store,
    codes: list[str],
    *,
    pd: PublicData | None = None,
    quarters: int = 5,
    log=print,
) -> dict[str, Any]:
    """按需補抓個股 Stage B 精細財報（存貨、合約負債、應收帳款、PPE、OCF、CAPEX、折舊攤銷）並永久快取。"""
    pd = pd or PublicData()
    names = store.names()
    synced = 0
    errors: list[str] = []

    for raw_c in codes:
        c = raw_c.strip()
        if not c:
            continue
        mkt = (names.get(c) or {}).get("market")
        try:
            qs = pd.quarters(c, n=quarters, market=mkt)
            fcf = pd.fcf_ttm(c, market=mkt)
            fin_rows = []
            det_rows = []
            latest_cf = (fcf.get("parts") or [{}])[0] if isinstance(fcf, dict) else {}
            for i, q in enumerate(qs):
                is_last = (i == len(qs) - 1)
                # 保留舊季已有之 TTM 現金流與使用者附註三細項，避免重複同步將舊季覆寫為 None
                old_fin = store.db.execute(
                    "SELECT ocf_ttm, capex_ttm, fcf_ttm, fcf_period FROM fin WHERE code=? AND date=?",
                    (c, q["label"]),
                ).fetchone()
                old_det = store.db.execute(
                    "SELECT depreciation_ytd, amortization_ytd, dep_amort_ttm, capex_ttm_abs, inv_raw, inv_wip, inv_fg, inv_note "
                    "FROM fin_detail WHERE code=? AND date=?",
                    (c, q["label"]),
                ).fetchone()
                fin_rows.append({
                    "code": c, "date": q["label"],
                    "revenue": q.get("revenue"), "cogs": q.get("cogs"), "net_parent": q.get("net_parent"),
                    "inventory": q.get("inventory"), "contract_liab": q.get("contract_liabilities"),
                    "ocf_ttm": fcf.get("ocf") if is_last else (old_fin["ocf_ttm"] if old_fin else None),
                    "capex_ttm": fcf.get("capex") if is_last else (old_fin["capex_ttm"] if old_fin else None),
                    "fcf_ttm": fcf.get("value") if is_last else (old_fin["fcf_ttm"] if old_fin else None),
                    "fcf_period": fcf.get("period") if is_last else (old_fin["fcf_period"] if old_fin else None),
                    "src": (q.get("sources") or {}).get("balance_sheet") or "MOPS t164sb03/04/05",
                })
                capex_abs = abs(fcf["capex"]) if (is_last and fcf.get("capex") is not None) else (old_det["capex_ttm_abs"] if old_det else None)
                det_rows.append({
                    "code": c, "date": q["label"],
                    "receivables": q.get("receivables"),
                    "ppe": q.get("ppe"),
                    "depreciation_ytd": latest_cf.get("depreciation") if is_last else (old_det["depreciation_ytd"] if old_det else None),
                    "amortization_ytd": latest_cf.get("amortization") if is_last else (old_det["amortization_ytd"] if old_det else None),
                    "dep_amort_ttm": fcf.get("dep_amort_ttm") if is_last else (old_det["dep_amort_ttm"] if old_det else None),
                    "capex_ttm_abs": capex_abs,
                    "inv_raw": old_det["inv_raw"] if old_det else None,
                    "inv_wip": old_det["inv_wip"] if old_det else None,
                    "inv_fg": old_det["inv_fg"] if old_det else None,
                    "inv_note": old_det["inv_note"] if old_det else None,
                    "src": "MOPS ajax_t164sb03/05",
                })
            if fin_rows:
                store.upsert("fin", fin_rows)
            if det_rows:
                store.upsert("fin_detail", det_rows)
            synced += 1
            log(f"[深剖] {c} 同步完成（{len(det_rows)} 季，折舊攤銷 TTM={fcf.get('dep_amort_ttm')} 千元）")
        except Exception as e:
            errors.append(f"{c}: {e}")
            log(f"[深剖] {c} 同步失敗：{e}")
    return {"synced_codes": synced, "errors": errors}


def save_inventory_breakdown(
    store: Store,
    code: str,
    quarter: str,
    *,
    inv_raw: float | None = None,
    inv_wip: float | None = None,
    inv_fg: float | None = None,
    note: str = "財報附註手動匯入",
) -> dict[str, Any]:
    """寫入個股財報附註揭露之存貨三細項（原料／在製品 WIP／製成品，單位仟元），不覆寫既有關聯欄位。"""
    c = code.strip()
    q = quarter.strip().upper()
    old = store.db.execute("SELECT * FROM fin_detail WHERE code=? AND date=?", (c, q)).fetchone()
    base = dict(old) if old else {
        "code": c, "date": q, "receivables": None, "ppe": None,
        "depreciation_ytd": None, "amortization_ytd": None,
        "dep_amort_ttm": None, "capex_ttm_abs": None, "src": note,
    }
    base["inv_raw"] = inv_raw
    base["inv_wip"] = inv_wip
    base["inv_fg"] = inv_fg
    base["inv_note"] = note
    store.upsert("fin_detail", [base])
    return {"ok": True, "code": c, "date": q, "inv_raw": inv_raw, "inv_wip": inv_wip, "inv_fg": inv_fg}


def analyze_stock_deep_structure(store: Store, code: str) -> dict[str, Any]:
    """輸出單股 Stage B 財報結構深剖：存貨結構＋收款 DSO＋CAPEX 折舊時滯壓力曲線。"""
    c = code.strip()
    names = store.names()
    nm = (names.get(c) or {}).get("name", c)
    fm = store.series("fin_market", c, 8)
    fin = store.series("fin", c, 8)
    det = store.series("fin_detail", c, 8)

    if not fm and not fin:
        return {"ok": False, "error": f"查無 {c} 財報資料，請先同步全市場財報或 Stage B 個股深剖。"}

    det_by_q = {r["date"]: r for r in det}
    fin_by_q = {r["date"]: r for r in fin}
    fm_by_q = {r["date"]: r for r in fm}

    # 嚴格驗證最新連續 4 季再計算 TTM（支援 4～8 季歷史，缺任一季絕不跨期錯算或低估）
    fm_last4 = _consecutive_4_rows(fm_by_q, fm[-1]["date"]) if fm and fm[-1].get("date") else []
    fin_last4 = _consecutive_4_rows(fin_by_q, fin[-1]["date"]) if fin and fin[-1].get("date") else []
    ttm_rev = _sum4(fm_last4, "revenue_q")
    ttm_gross = _sum4(fm_last4, "gross_q")
    ttm_op = _sum4(fm_last4, "op_inc_q")
    ttm_cogs = _sum4(fm_last4, "cogs_q")
    if ttm_rev is None:
        ttm_rev = _sum4(fin_last4, "revenue")
    if ttm_cogs is None:
        ttm_cogs = _sum4(fin_last4, "cogs")

    latest_fin = fin[-1] if fin else {}
    prev_fin = fin[-2] if len(fin) >= 2 else {}
    latest_det = det[-1] if det else {}
    # 嚴格查找去年同季（y-1, s）當作年增基準，不足 4 季絕不以 det[0] 冒充年增
    prev_yoy_det = None
    if latest_det.get("date"):
        pq = parse_quarter_label(latest_det["date"])
        if pq:
            prev_yoy_det = det_by_q.get(f"{pq[0] - 1}Q{pq[1]}")

    inv_cur = latest_fin.get("inventory")
    inv_prev = prev_fin.get("inventory")
    cl_cur = latest_fin.get("contract_liab")
    cl_prev = prev_fin.get("contract_liab")
    latest_rev_q = (fm[-1].get("revenue_q") if fm else None) or latest_fin.get("revenue")
    inv_qoq = round((inv_cur - inv_prev) / abs(inv_prev) * 100.0, 1) if (inv_cur is not None and inv_prev) else None
    cl_qoq = round((cl_cur - cl_prev) / abs(cl_prev) * 100.0, 1) if (cl_cur is not None and cl_prev) else None
    cl_to_rev_pct = (
        round(cl_cur / latest_rev_q * 100.0, 2)
        if (cl_cur is not None and latest_rev_q and latest_rev_q > 0)
        else None
    )
    doih = round(365.0 * inv_cur / ttm_cogs, 1) if (inv_cur is not None and ttm_cogs and ttm_cogs > 0) else None
    inv_to_sales = round(inv_cur / (fm[-1]["revenue_q"]), 3) if (inv_cur is not None and fm and fm[-1].get("revenue_q")) else None

    # 應收帳款週轉天數 DSO（塞貨偵測）
    rec_cur = latest_det.get("receivables")
    dso = round(365.0 * rec_cur / ttm_rev, 1) if (rec_cur is not None and ttm_rev and ttm_rev > 0) else None
    rec_prev4 = prev_yoy_det.get("receivables") if prev_yoy_det else None
    rec_growth = round((rec_cur - rec_prev4) / abs(rec_prev4) * 100.0, 1) if (rec_cur is not None and rec_prev4) else None

    # 存貨三細項（若附註已匯入）
    inv_raw = latest_det.get("inv_raw")
    inv_wip = latest_det.get("inv_wip")
    inv_fg = latest_det.get("inv_fg")
    has_inv_split = any(v is not None for v in (inv_raw, inv_wip, inv_fg))
    inv_split = None
    if has_inv_split:
        s_tot = (inv_raw or 0.0) + (inv_wip or 0.0) + (inv_fg or 0.0)
        inv_split = {
            "raw": inv_raw, "wip": inv_wip, "fg": inv_fg,
            "raw_pct": round((inv_raw or 0.0) / s_tot * 100.0, 1) if s_tot > 0 else None,
            "wip_pct": round((inv_wip or 0.0) / s_tot * 100.0, 1) if s_tot > 0 else None,
            "fg_pct": round((inv_fg or 0.0) / s_tot * 100.0, 1) if s_tot > 0 else None,
            "note": latest_det.get("inv_note") or "財報附註三細項",
        }
        if (inv_split["raw_pct"] or 0) + (inv_split["wip_pct"] or 0) >= 65.0 and (cl_qoq is None or cl_qoq >= 0):
            inv_verdict = "原料與在製品主導（積極備料接單結構）"
        elif (inv_split["fg_pct"] or 0) >= 50.0 and (inv_qoq or 0) > 10.0:
            inv_verdict = "製成品佔比偏高且庫存跳升（防成品滯銷跌價）"
        else:
            inv_verdict = "存貨三細項配置均衡"
    else:
        cl_material = cl_to_rev_pct is not None and cl_to_rev_pct >= 5.0
        if inv_cur is None:
            inv_verdict = "尚未同步 Stage B 個股資產負債表（執行 --deep CODE --fetch 補抓）"
        elif (inv_qoq or 0) > 10.0 and (cl_qoq or 0) >= 10.0 and cl_material:
            inv_verdict = "存貨與合約負債同步擴張（客製備料訊號；附註三細項公開表未揭露）"
        elif (inv_qoq or 0) > 10.0 and (cl_qoq or 0) >= 10.0 and not cl_material:
            pct_s = f"{cl_to_rev_pct:.2f}%" if cl_to_rev_pct is not None else "未知"
            inv_verdict = f"存貨擴張，但合約負債佔單季營收僅 {pct_s}（< 5% 門檻，不採信為客製備料訊號）"
        elif (inv_qoq or 0) > 15.0 and (cl_qoq is not None and cl_qoq < -10.0) and cl_material:
            inv_verdict = "存貨大增但合約負債下滑（庫存堆積警戒；建議核查財報附註製成品比例）"
        else:
            inv_verdict = "存貨變動平穩（公開彙總表未列原料／WIP／製成品細項，可按需補錄附註）"

    # CAPEX 與折舊時滯模型（方法庫第 25、38 節）
    capex_abs = latest_det.get("capex_ttm_abs")
    if capex_abs is None and latest_fin.get("capex_ttm") is not None:
        capex_abs = abs(latest_fin["capex_ttm"])
    dep_ttm = latest_det.get("dep_amort_ttm")
    capex_to_rev = round(capex_abs / ttm_rev * 100.0, 1) if (capex_abs is not None and ttm_rev and ttm_rev > 0) else None
    dep_to_gross = round(dep_ttm / ttm_gross * 100.0, 1) if (dep_ttm is not None and ttm_gross and ttm_gross > 0) else None
    capex_to_dep = round(capex_abs / dep_ttm, 2) if (capex_abs is not None and dep_ttm and dep_ttm > 0) else None
    ebitda_ttm = round(ttm_op + dep_ttm, 1) if (ttm_op is not None and dep_ttm is not None) else None

    ppe_cur = latest_det.get("ppe")
    ppe_prev4 = prev_yoy_det.get("ppe") if prev_yoy_det else None
    ppe_growth = round((ppe_cur - ppe_prev4) / abs(ppe_prev4) * 100.0, 1) if (ppe_cur is not None and ppe_prev4) else None

    if capex_to_dep is None:
        capex_phase = "尚未取得 Stage B 折舊與 CAPEX 現金流（執行 --deep CODE --fetch 補抓）"
    elif capex_to_dep >= 1.8 and (capex_to_rev or 0) >= 12.0:
        capex_phase = "積極擴產投入期（CAPEX 遠高於折舊，未來 4～8 季將迎折舊爬坡，建議搭配 EBITDA／OCF 觀察）"
    elif (dep_to_gross or 0) >= 35.0 and capex_to_dep < 1.2:
        capex_phase = "高折舊壓力消化期（資本支出已降溫，折舊佔毛利比重高，留意稼動率翻揚槓桿）"
    elif capex_to_dep < 0.85:
        capex_phase = "成熟產能收割期（折舊大於資本支出，自由現金流轉化率具優勢）"
    else:
        capex_phase = "穩健維護與溫和擴產期"

    return {
        "ok": True,
        "code": c,
        "name": nm,
        "latest_quarter": latest_det.get("date") or latest_fin.get("date") or (fm[-1]["date"] if fm else None),
        "inventory_section": {
            "inventory_k": inv_cur,
            "inv_qoq_pct": inv_qoq,
            "inv_to_sales": inv_to_sales,
            "doih_days": doih,
            "contract_liab_k": cl_cur,
            "cl_qoq_pct": cl_qoq,
            "contract_liab_to_rev_pct": cl_to_rev_pct,
            "contract_liab_material": bool(cl_to_rev_pct is not None and cl_to_rev_pct >= 5.0),
            "receivables_k": rec_cur,
            "dso_days": dso,
            "receivables_yoy_pct": rec_growth,
            "has_note_split": has_inv_split,
            "note_split": inv_split,
            "verdict": inv_verdict,
        },
        "capex_depreciation_section": {
            "capex_ttm_abs_k": capex_abs,
            "dep_amort_ttm_k": dep_ttm,
            "ppe_k": ppe_cur,
            "ppe_growth_pct": ppe_growth,
            "capex_to_rev_pct": capex_to_rev,
            "dep_to_gross_pct": dep_to_gross,
            "capex_to_dep_ratio": capex_to_dep,
            "ebitda_ttm_k": ebitda_ttm,
            "ocf_ttm_k": latest_fin.get("ocf_ttm"),
            "fcf_ttm_k": latest_fin.get("fcf_ttm"),
            "phase": capex_phase,
        },
        "disclaimer": DISCLAIMER,
    }


# ── 三、S3 開獎夜事件轉折榜（去季節性 Z-Score × 細族群共振 × 季報假利多隔離） ──

def compute_earnings_night_radar(
    store: Store | None = None,
    *,
    limit: int = 15,
    exclude_construction: bool = True,
) -> dict[str, Any]:
    """全市場開獎夜轉折雷達：去季節性月營收 Z-Score 轉強榜＋細族群 >= 3 家共振＋季報真爆發 vs 業外隔離榜。"""
    store = store or Store()
    universe, meta = compute_market_fundamentals(store)
    by_code = {r["code"]: r for r in universe}

    # 讀取近 36 個月月營收計算每檔「扣除季節性同月／近 12 月常模之標準化 Z-Score」
    rev_hist: dict[str, list[tuple[str, float]]] = {}
    for r in store.db.execute("SELECT code, date, revenue FROM revenue WHERE revenue IS NOT NULL AND revenue > 0 ORDER BY date"):
        rev_hist.setdefault(r["code"], []).append((r["date"], float(r["revenue"])))

    rev_z_hits: list[dict[str, Any]] = []
    for code, pts in rev_hist.items():
        if len(pts) < 6:
            continue
        u = by_code.get(code)
        if not u:
            continue
        ind = u.get("industry") or "未分類"
        if exclude_construction and ("營造" in ind or "營建" in ind):
            continue
        if u.get("non_op_trap"):
            continue
        cur_ym, cur_val = pts[-1]
        if meta.get("rev_latest") and cur_ym != meta["rev_latest"]:
            continue
        base_vals = [v for _, v in pts[-13:-1]]
        if len(base_vals) < 5:
            continue
        mean_v = statistics.mean(base_vals)
        std_v = statistics.pstdev(base_vals)
        if std_v <= 0 or mean_v <= 0:
            continue
        z_score = round((cur_val - mean_v) / std_v, 2)
        # 若有歷年同月值，計算同月比（排除淡旺季錯覺）
        cur_m = cur_ym[5:7]
        same_m = [v for ym, v in pts[:-1] if ym[5:7] == cur_m]
        same_m_ratio = round(cur_val / statistics.mean(same_m), 2) if same_m else None

        yoy = u.get("yoy")
        cum_yoy = u.get("cum_yoy")
        if z_score >= 1.5 and (yoy is not None and yoy >= 15.0) and (cum_yoy is not None and cum_yoy >= 10.0):
            if same_m_ratio is not None and same_m_ratio < 1.10:
                continue  # 旺季常態但較歷年同月未顯著轉強，濾除
            rev_z_hits.append({
                "code": code,
                "name": u["name"],
                "industry": ind,
                "rev_month": cur_ym,
                "z_score": z_score,
                "same_month_ratio": same_m_ratio,
                "yoy": yoy,
                "cum_yoy": cum_yoy,
                "rev_accel": u.get("rev_accel"),
                "is_new_high": bool(u.get("rev_is_new_high")),
                "pe": u.get("pe"),
                "gm_yoy_pp": u.get("gm_yoy_pp"),
                "core_purity_pct": u.get("core_purity_pct"),
            })
    rev_z_hits.sort(key=lambda x: (-x["z_score"], -(x["yoy"] or -999)))

    # 細分供應鏈＋官方產業集體共振偵測（>= 3 家同時入榜）
    hit_codes = {x["code"] for x in rev_z_hits}
    chains = load_supply_chains()
    chain_resonance: list[dict[str, Any]] = []
    for ch in chains.values():
        m_hits = [x for x in rev_z_hits if x["code"] in {m["code"] for m in ch.get("members", [])}]
        if len(m_hits) >= 2:
            chain_resonance.append({
                "kind": "supply_chain",
                "id": ch["id"],
                "name": ch["name"],
                "hit_count": len(m_hits),
                "total_members": len(ch.get("members", [])),
                "strong_resonance": len(m_hits) >= 3,
                "stocks": [f"{x['name']}({x['code']}, Z={x['z_score']})" for x in m_hits[:5]],
            })
    chain_resonance.sort(key=lambda x: (-x["hit_count"], -x["hit_count"] / max(1, x["total_members"])))

    ind_map: dict[str, list[dict[str, Any]]] = {}
    for x in rev_z_hits:
        ind_map.setdefault(x["industry"], []).append(x)
    sector_resonance = sorted(
        (
            {
                "kind": "official_sector",
                "name": k,
                "hit_count": len(v),
                "avg_z": round(statistics.mean([i["z_score"] for i in v]), 2),
                "stocks": [f"{i['name']}({i['code']})" for i in v[:4]],
            }
            for k, v in ind_map.items()
            if len(v) >= 3
        ),
        key=lambda x: (-x["hit_count"], -x["avg_z"]),
    )[:8]

    # 季報開獎真爆發（三率雙升＋費用飛輪＋本業純度>=80%）vs 假利多隔離池（業外灌水低 PE）
    q_true: list[dict[str, Any]] = []
    q_traps: list[dict[str, Any]] = []
    for u in universe:
        ind = u.get("industry") or "未分類"
        if exclude_construction and ("營造" in ind or "營建" in ind):
            continue
        if (
            (u.get("gm_yoy_pp") or -99) >= 1.5
            and (u.get("om_yoy_pp") or -99) >= 2.0
            and (u.get("opex_dilution_pp") or -99) >= 0.5
            and (u.get("rev_q_yoy_pct") or -99) >= 10.0
            and (u.get("core_purity_pct") or 0) >= 80.0
            and not u.get("non_op_trap")
            and not u.get("cyclical_peak_warning")
        ):
            q_true.append({
                "code": u["code"], "name": u["name"], "industry": ind,
                "fin_quarter": u.get("fin_quarter"),
                "rev_q_yoy_pct": u.get("rev_q_yoy_pct"),
                "gm_yoy_pp": u.get("gm_yoy_pp"), "om_yoy_pp": u.get("om_yoy_pp"),
                "opex_dilution_pp": u.get("opex_dilution_pp"), "dol": u.get("dol"),
                "core_purity_pct": u.get("core_purity_pct"), "pe": u.get("pe"),
            })
        elif u.get("non_op_trap") and u.get("pe") is not None and 0 < u["pe"] <= 15.0:
            q_traps.append({
                "code": u["code"], "name": u["name"], "industry": ind,
                "fin_quarter": u.get("fin_quarter"),
                "pe": u.get("pe"),
                "core_purity_pct": u.get("core_purity_pct"),
                "reason": "表面低 PE 但本業純度偏低（業外損益灌水警戒）",
            })
    q_true.sort(key=lambda x: (-(x["om_yoy_pp"] or -99), -(x["rev_q_yoy_pct"] or -99)))
    q_traps.sort(key=lambda x: (x["pe"] or 999))

    return {
        "ok": True,
        "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "rev_month": meta.get("rev_latest"),
        "fin_quarter": meta.get("fin_market_latest"),
        "rev_zscore_total": len(rev_z_hits),
        "rev_zscore_top": rev_z_hits[:limit],
        "chain_resonance": chain_resonance[:8],
        "sector_resonance": sector_resonance,
        "quarterly_true_total": len(q_true),
        "quarterly_true_top": q_true[:limit],
        "non_op_trap_isolated_total": len(q_traps),
        "non_op_trap_isolated_top": q_traps[:8],
        "disclaimer": DISCLAIMER,
    }


def format_deep_structure_markdown(res: dict[str, Any]) -> str:
    if not res.get("ok"):
        return f"無法產生財報深剖：{res.get('error', '')}"
    na = lambda v, suf="": "—" if v is None else f"{v}{suf}"
    inv = res["inventory_section"]
    cap = res["capex_depreciation_section"]
    L = [
        f"# UAnalyze 5.5 Stage B 財報結構深剖｜{res['code']} {res['name']}（{res.get('latest_quarter') or '—'}）",
        "",
        "## 一、存貨結構 × 合約負債 × 應收帳款（備料接單 vs 滯銷塞貨）",
        f"- **判讀**：**{inv['verdict']}**",
        f"- 存貨金額：`{na(inv['inventory_k'], ' 仟元')}`（季增 `{na(inv['inv_qoq_pct'], '%')}`）｜存銷比 `{na(inv['inv_to_sales'])}`｜存貨週轉天數 DOIH `{na(inv['doih_days'], ' 天')}`",
        f"- 合約負債：`{na(inv['contract_liab_k'], ' 仟元')}`（季增 `{na(inv['cl_qoq_pct'], '%')}`）",
        f"- 應收帳款：`{na(inv['receivables_k'], ' 仟元')}`（年增 `{na(inv['receivables_yoy_pct'], '%')}`）｜應收週轉天數 DSO `{na(inv['dso_days'], ' 天')}`",
    ]
    if inv.get("has_note_split") and inv.get("note_split"):
        sp = inv["note_split"]
        L.append(
            f"- 附註存貨三細項：原料 `{na(sp['raw_pct'], '%')}` / 在製品 WIP `{na(sp['wip_pct'], '%')}` / 製成品 `{na(sp['fg_pct'], '%')}`（{sp['note']}）"
        )
    L += [
        "",
        "## 二、CAPEX 擴產與折舊時滯壓力曲線（方法庫第 25、38 節）",
        f"- **擴產週期判定**：**{cap['phase']}**",
        f"- 近四季 CAPEX：`{na(cap['capex_ttm_abs_k'], ' 仟元')}`（佔 TTM 營收 `{na(cap['capex_to_rev_pct'], '%')}`）",
        f"- 近四季折舊攤銷：`{na(cap['dep_amort_ttm_k'], ' 仟元')}`（佔 TTM 毛利 `{na(cap['dep_to_gross_pct'], '%')}`）",
        f"- **CAPEX ÷ 折舊攤銷倍數**：`{na(cap['capex_to_dep_ratio'], ' 倍')}`｜不動產廠房設備 PPE 增幅 `{na(cap['ppe_growth_pct'], '%')}`",
        f"- 近四季 EBITDA 估算：`{na(cap['ebitda_ttm_k'], ' 仟元')}`｜OCF `{na(cap['ocf_ttm_k'], ' 仟元')}`｜FCF `{na(cap['fcf_ttm_k'], ' 仟元')}`",
        "",
        f"*{res.get('disclaimer', DISCLAIMER)}*",
    ]
    return "\n".join(L)


def format_radar_markdown(res: dict[str, Any]) -> str:
    na = lambda v, suf="": "—" if v is None else f"{v}{suf}"
    L = [
        f"# UAnalyze 5.5 開獎夜事件轉折與族群共振榜（月營收 {res.get('rev_month') or '—'} ｜ 季報 {res.get('fin_quarter') or '—'}）",
        "",
        f"## 一、近 12 月常模 Z-Score × 歷年同月濾網月營收轉強榜（共 {res['rev_zscore_total']} 檔，已濾除營建單次交屋與業外陷阱）",
        "| 代號 | 名稱 | 產業 | Z-Score | 歷年同月比 | 單月 YoY | 累計 YoY | 加速差 | 新高 | PE |",
        "| :---: | :--- | :--- | ---: | ---: | ---: | ---: | ---: | :---: | ---: |",
    ]
    for r in res["rev_zscore_top"][:12]:
        L.append(
            f"| {r['code']} | {r['name']} | {r['industry']} | **{r['z_score']:+.2f}** | {na(r['same_month_ratio'], 'x')} "
            f"| {na(r['yoy'], '%')} | {na(r['cum_yoy'], '%')} | {na(r['rev_accel'], '%')} | {'是' if r['is_new_high'] else '—'} | {na(r['pe'])} |"
        )
    if res.get("chain_resonance"):
        L += ["", "### 細分供應鏈集體共振："]
        for c in res["chain_resonance"][:6]:
            tag = "【強共振 >=3 家】" if c["strong_resonance"] else "【聯動 2 家】"
            L.append(f"- **{c['name']}** {tag}（{c['hit_count']}/{c['total_members']} 檔）：{'、'.join(c['stocks'])}")
    if res.get("sector_resonance"):
        L += ["", "### 官方產業集體共振（>=3 家）："]
        for s in res["sector_resonance"][:5]:
            L.append(f"- **{s['name']}**（{s['hit_count']} 檔，均 Z={s['avg_z']:+.2f}）：{'、'.join(s['stocks'])}")

    L += [
        "",
        f"## 二、季報三率雙升 × 費用飛輪真爆發（共 {res['quarterly_true_total']} 檔，本業純度 >= 80%）",
        "| 代號 | 名稱 | 產業 | 季營收 YoY | 毛利 YoY(點) | 營益 YoY(點) | 費用稀釋(點) | 本業純度 | PE |",
        "| :---: | :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for r in res["quarterly_true_top"][:10]:
        L.append(
            f"| {r['code']} | {r['name']} | {r['industry']} | {na(r['rev_q_yoy_pct'], '%')} "
            f"| {na(r['gm_yoy_pp'])} | **{na(r['om_yoy_pp'])}** | {na(r['opex_dilution_pp'])} | {na(r['core_purity_pct'], '%')} | {na(r['pe'])} |"
        )

    if res.get("non_op_trap_isolated_top"):
        L += ["", f"### 業外灌水假低 PE 隔離警示池（全市場共 {res['non_op_trap_isolated_total']} 檔，抽樣前 5 檔）："]
        for t in res["non_op_trap_isolated_top"][:5]:
            L.append(f"- `{t['code']}` {t['name']}（{t['industry']}）：表面 PE {t['pe']} 倍，但本業純度僅 {na(t['core_purity_pct'], '%')} — {t['reason']}")

    L += ["", f"*{res.get('disclaimer', DISCLAIMER)}*"]
    return "\n".join(L)


def format_governance_markdown(res: dict[str, Any]) -> str:
    if res.get("mode") == "stock":
        pl = res.get("pledge")
        L = [
            f"# UAnalyze 5.5 治理質押與事件行事曆｜{res['code']} {res['name']}",
            f"- **董監質押狀態**：**{res['pledge_flag']}**",
        ]
        if pl:
            L.append(
                f"  - 期別 `{pl['ym']}`｜平均設質比例 `{pl['avg_pledge_pct']}%`｜最高個人設質 `{pl['max_pledge_pct']}%`（{pl['max_pledge_role'] or '內部人'}）｜高設質(>=50%)人數 `{pl['high_pledge_count']}`"
            )
        L.append("\n## 近期公司事件（法說會／內部人轉讓／除權息）")
        if res["events"]:
            for e in res["events"]:
                L.append(f"- `{e['event_date']}` [{e['event_type']}] **{e['title']}** — {e['detail']}")
        else:
            L.append("- 近期無已登錄之公開事件。")
        L += ["", f"*{res.get('disclaimer', DISCLAIMER)}*"]
        return "\n".join(L)

    L = [
        f"# UAnalyze 5.5 全市場董監高質押警戒 × 近期法說與轉讓行事曆（{res['asof']}）",
        "",
        f"## 一、董監高質押警戒榜（資料年月 {res.get('pledge_ym') or '尚未同步'}）",
        "| 代號 | 名稱 | 平均設質% | 最高設質% | 最高設質職稱 | 高設質人數(>=50%) |",
        "| :---: | :--- | ---: | ---: | :--- | ---: |",
    ]
    for p in res["high_pledge_alerts"][:12]:
        L.append(
            f"| {p['code']} | {p['name']} | **{p['avg_pledge_pct']}%** | {p['max_pledge_pct']}% "
            f"| {p['max_pledge_role'] or '—'} | {p['high_pledge_count']} |"
        )
    L += ["", "## 二、近期即將召開法說會（未來 30 日）"]
    for e in res["upcoming_conferences"][:12]:
        L.append(f"- `{e['event_date']}` **{e['code']} {e['name']}**｜{e['title']}｜{e['detail'][:90]}")
    if not res["upcoming_conferences"]:
        L.append("- 尚無資料（請執行 `--sync-gov` 同步）。")

    L += ["", "## 三、近 7 日內部人持股轉讓事前申報"]
    for e in res["recent_insider_transfers"][:10]:
        L.append(f"- `{e['event_date']}` **{e['code']} {e['name']}**｜{e['title']}｜{e['detail']}")
    if not res["recent_insider_transfers"]:
        L.append("- 近 7 日無內部人事前轉讓申報紀錄。")

    L += ["", f"*{res.get('disclaimer', DISCLAIMER)}*"]
    return "\n".join(L)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="UAnalyze 5.5 B2：財報深剖 × 開獎夜轉折 × 董監質押與法說行事曆")
    ap.add_argument("--sync-gov", action="store_true", help="同步全市場董監質押、內部人轉讓、法說會與除權息預告")
    ap.add_argument("--radar", action="store_true", help="輸出開獎夜去季節性 Z-Score 與族群共振轉折榜")
    ap.add_argument("--deep", help="查詢指定股票 Stage B 財報結構深剖（存貨×折舊時滯），如 2330")
    ap.add_argument("--fetch", action="store_true", help="搭配 --deep 時先由 MOPS 按需補抓該股精細財報")
    ap.add_argument("--gov", action="store_true", help="查詢全市場或 --code 指定個股之治理質押與行事曆")
    ap.add_argument("--code", help="搭配 --gov 查詢單一股代號")
    ap.add_argument("--format", choices=("markdown", "json"), default="markdown")
    a = ap.parse_args(argv)

    store = Store()
    try:
        if a.sync_gov:
            sync_governance_and_events(store, log=print if a.format == "markdown" else (lambda *_: None))
        if a.deep:
            if a.fetch:
                sync_stock_deep_fin(store, [a.deep], log=print if a.format == "markdown" else (lambda *_: None))
            res = analyze_stock_deep_structure(store, a.deep)
            print(json.dumps(res, ensure_ascii=False, indent=2) if a.format == "json" else format_deep_structure_markdown(res))
        elif a.gov:
            res = query_governance_and_events(store, code=a.code)
            print(json.dumps(res, ensure_ascii=False, indent=2) if a.format == "json" else format_governance_markdown(res))
        else:
            res = compute_earnings_night_radar(store)
            print(json.dumps(res, ensure_ascii=False, indent=2) if a.format == "json" else format_radar_markdown(res))
    finally:
        store.db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
