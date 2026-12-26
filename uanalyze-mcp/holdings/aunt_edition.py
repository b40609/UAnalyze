"""UAnalyze 阿姨版（Aunt Codex Edition）純公開白話包裝層。

設計原則（不動核心量化引擎、零私有資料外流、零買賣喊單）：
1. 查代號（`resolve_stock_query`）：支援中文股名、常見簡稱、部分關鍵字與錯字模糊比對；
   找不到直接回傳 `found=False` 並附相近候選清單，絕不靜默套用體檢卡印出「資料不足的公司」。
2. 資料新鮮度與空庫守護（`check_db_freshness`）：
   - 資料庫為空或資料不足時，直接明講「目前資料庫是空的／資料不足」，絕不讓大盤雷達輸出「穩健多頭」之類誤導結論。
   - 收盤日落後超過容許工作日或上次自動更新失敗（讀取 `private/data/aunt_update_status.json`）時，
     在每次回答頂端強制顯示醒目提醒，並於每份回答固定列出「資料基準日」。
3. 純公開隔離與 ETF 專用處理：
   - 一律以唯讀連線開啟資料庫並透過 `_PublicOnlyStore` 徹底屏蔽 `prices`（個人持股日 K）與 `ua_consensus_history`（優分析私有共識），`include_ua` 永為 False。
   - 偵測 ETF（如 `0050`、`0056`、`00878`、`00919` 等 `00` 開頭代號）時，不套用公司毛利率／營益率／ROIC／F-Score／DCF，改輸出 ETF 專用白話摘要與 ETF 比較口徑。
   - 修正電信三雄（`2412`、`3045`、`4904`）不誤歸類為硬體零組件製造股。
4. 配息透明誠實（`aunt_dividend_info`）：
   - 同時查詢 `corporate_events`（含交易所除息結果）、公司配息公告與交易所殖利率。
   - 分列除息日、公告發放日與實際入帳時間。僅就未核實的期別與欄位說明缺漏，絕不推算。
5. 合規與白話：全面禁止任何買賣喊單與保證獲利，文末必附客觀免責聲明。
"""
from __future__ import annotations

import argparse
import datetime as dt
import difflib
import json
import os
import re
import sqlite3
import sys
import time
import unicodedata
from pathlib import Path
from typing import Any

from .portfolio import PRIVATE
from . import aunt_publish as gate
from .store import DEFAULT_DB, Store

AUNT_DISCLAIMER = (
    "※ 免責聲明：以上內容完全由台灣證交所、櫃買中心、公開資訊觀測站、國發會等公開歷史資料整理，"
    "僅供客觀參考，不構成任何買進、賣出建議或獲利保證；實際投資決定請由您本人獨立判斷。"
)

UPDATE_STATUS_PATH = PRIVATE / "data" / "aunt_update_status.json"
DEFAULT_PUBLIC_DB = PRIVATE / "data" / "aunt_public.db"
MAX_STALE_BUSINESS_DAYS = 3
MAX_BATCH_STOCKS = 30
_BATCH_SPLIT_RE = re.compile(r"[,，、;；\r\n]+")

# 集中式入口端提示尾段：隨工具回傳下發，Kai 改入口端即刻生效，不需常去改阿姨電腦
AUNT_ENTRY_REMINDER = (
    "（入口端規則：保留資料基準日與必要警示，用台灣白話先直接回答所問的項目，再補理由。"
    "只說明實際缺漏的期別和欄位，不能猜測。問到買賣只列正反理由與風險，不替對方下指令也不保證獲利。）"
)

# 台灣長輩與股民常見簡稱／俗稱對照表（僅作第一層快查，之後仍以資料庫 names 表為準）
COMMON_ALIASES: dict[str, str] = {
    "台積電": "2330",
    "台積": "2330",
    "護國神山": "2330",
    "gg": "2330",
    "tsmc": "2330",
    "鴻海": "2317",
    "海公公": "2317",
    "公公": "2317",
    "聯發科": "2454",
    "發哥": "2454",
    "台達電": "2308",
    "台達": "2308",
    "中華電": "2412",
    "中華電信": "2412",
    "台灣大": "3045",
    "遠傳": "4904",
    "中鋼": "2002",
    "聯電": "2303",
    "廣達": "2382",
    "緯創": "3231",
    "技嘉": "2376",
    "華碩": "2357",
    "仁寶": "2324",
    "英業達": "2356",
    "奇鋐": "3017",
    "雙鴻": "3324",
    "富邦金": "2881",
    "國泰金": "2882",
    "玉山金": "2884",
    "元大金": "2885",
    "兆豐金": "2886",
    "中信金": "2891",
    "第一金": "2892",
    "合庫金": "5880",
    "華南金": "2880",
    "開發金": "2883",
    "凱基金": "2883",
    "永豐金": "2890",
    "台新金": "2887",
    "長榮": "2603",
    "陽明": "2609",
    "萬海": "2615",
    "統一": "1216",
    "統一超": "2912",
    "大立光": "3008",
    "日月光": "3711",
    "日月光投控": "3711",
    "台灣50": "0050",
    "元大台灣50": "0050",
    "高股息": "0056",
    "元大高股息": "0056",
    "國泰永續高股息": "00878",
    "永續高股息": "00878",
    "群益台灣精選高息": "00919",
    "復華台灣科技優息": "00929",
    "元大台灣價值高息": "00940",
}

TELECOM_DEFENSIVE_CODES = {"2412", "3045", "4904"}


class _PublicOnlyStore:
    """阿姨版強制唯讀公開視圖：徹底屏蔽個人持股 `prices` 表與優分析私有 `ua_consensus_history` 表。"""

    public_only = True

    def __init__(self, store: Store):
        self._store = store

    def __getattr__(self, name: str) -> Any:
        return getattr(self._store, name)

    def unified_prices(self, code: str, limit: int = 500, **kw: Any) -> list[dict]:
        kw["public_quotes_only"] = True
        return self._store.unified_prices(code, limit, **kw)

    def adjusted_prices(self, code: str, limit: int = 500, **kw: Any) -> list[dict]:
        kw["public_quotes_only"] = True
        return self._store.adjusted_prices(code, limit, **kw)

    def series(self, table: str, code: str, limit: int = 400) -> list[dict]:
        if table in ("prices", "ua_consensus_history"):
            return []
        return self._store.series(table, code, limit)


def open_public_store(db_path: Path | str = DEFAULT_PUBLIC_DB) -> tuple[Store, _PublicOnlyStore]:
    """開啟唯讀公開資料庫；若檔案不存在回傳記憶體空庫（避免偷建空檔）。"""
    p = Path(db_path)
    if str(db_path) != ":memory:" and not p.exists():
        raw = Store(":memory:")
    else:
        raw = Store(p, readonly=(str(db_path) != ":memory:"), busy_timeout_s=1.0)
        if raw.readonly:
            try:
                raw.db.execute("BEGIN")
                raw.db.execute("SELECT count(*) FROM sqlite_master").fetchone()
            except sqlite3.Error:
                raw.db.close()
                raise
    return raw, _PublicOnlyStore(raw)


def is_etf_code(code: str, name: str = "") -> bool:
    c = str(code or "").strip().upper()
    if c.startswith("00") and 4 <= len(c) <= 6:
        return True
    if "ETF" in str(name or "").upper():
        return True
    return False


def _is_primary_tradable_code(code: str) -> bool:
    """優先保留 4 碼普通股（1101~9999）與 00 開頭 ETF（4~6 碼），避開 6 碼權證干擾。"""
    c = str(code or "").strip().upper()
    if len(c) == 4 and c.isdigit() and not c.startswith("0"):
        return True
    if c.startswith("00") and 4 <= len(c) <= 6 and c[:4].isdigit():
        return True
    return False


def _business_days_between(d_old: dt.date, d_new: dt.date) -> int:
    if d_new <= d_old:
        return 0
    days = 0
    cur = d_old + dt.timedelta(days=1)
    while cur <= d_new:
        if cur.weekday() < 5:
            days += 1
        cur += dt.timedelta(days=1)
    return days


def _resolve_status_path(store: Store | _PublicOnlyStore, status_path: Path | None = None) -> Path:
    if status_path is not None:
        return status_path
    env_p = os.environ.get("UANALYZE_AUNT_STATUS_PATH", "").strip()
    if env_p:
        return Path(env_p)
    db_p = getattr(store, "path", None)
    if db_p and str(db_p) != ":memory:":
        sibling = Path(db_p).parent / "aunt_update_status.json"
        return sibling
    return UPDATE_STATUS_PATH


def _load_update_status(status_path: Path | None = None) -> dict[str, Any] | None:
    p = status_path or UPDATE_STATUS_PATH
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def check_db_freshness(
    store: Store | _PublicOnlyStore,
    *,
    today: dt.date | None = None,
    max_stale_business_days: int = MAX_STALE_BUSINESS_DAYS,
    status_path: Path | None = None,
) -> dict[str, Any]:
    """檢查本機公開資料庫是否為空、過期，以及上次盤後自動更新有沒有失敗。"""
    today = today or dt.date.today()
    db = store.db

    def _safe_max(table: str, col: str = "date") -> str | None:
        try:
            r = db.execute(f"SELECT MAX({col}) FROM {table}").fetchone()
            return str(r[0]) if (r and r[0]) else None
        except sqlite3.Error:
            return None

    def _safe_count(table: str) -> int:
        try:
            r = db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
            return int(r[0]) if r else 0
        except sqlite3.Error:
            return 0

    names_cnt = _safe_count("names")
    mq_cnt = _safe_count("market_quotes")
    latest_quote = _safe_max("market_quotes", "date")
    latest_taiex = _safe_max("taiex", "date")
    latest_insti = _safe_max("insti", "date")
    latest_rev = _safe_max("revenue", "date")
    latest_fin = _safe_max("fin_market", "date")
    latest_price_date = latest_quote or latest_taiex

    is_empty = (names_cnt == 0) or (mq_cnt == 0 and latest_taiex is None)
    stale = False
    lag_bdays: int | None = None
    if latest_price_date:
        try:
            d_last = dt.date.fromisoformat(latest_price_date[:10])
            lag_bdays = _business_days_between(d_last, today)
            if lag_bdays > max_stale_business_days:
                stale = True
        except ValueError:
            pass

    upd = _load_update_status(_resolve_status_path(store, status_path))
    if upd and upd.get("error") == "PUBLISHING":
        upd = dict(upd, last_trading_day=latest_quote)
    if upd and upd.get("generation"):
        marker = db.execute("SELECT fetched_at FROM fetch_log WHERE kind='aunt_publish' AND date=?",
                            (latest_quote,)).fetchone()
        if not marker or marker[0] != upd["generation"]:
            upd = {"ok": False, "error": "STATUS_MISMATCH"}
    last_update_failed = bool(upd and upd.get("ok") is False)
    warnings: list[str] = []
    if is_empty:
        warnings.append(
            "目前本機資料庫是空的（沒有台股歷史與基本面資料），請等候伺服器更新後再查詢。"
        )
    elif stale and latest_price_date:
        warnings.append(
            f"資料已過期：目前資料庫收盤日只到 {latest_price_date}（已落後 {lag_bdays} 個工作日），"
            "請等候伺服器更新，避免用舊價格做判斷。"
        )
    quote_notice = None
    if last_update_failed and upd.get("error") == "QUOTE_DATE" and latest_quote and not (is_empty or stale):
        from .trading_calendar import TradingCalendar
        calendar = TradingCalendar.from_store(store)
        gap = (today - dt.date.fromisoformat(latest_quote)).days
        if gap > 0 and not any(calendar.is_trading_day_or_weekday(today - dt.timedelta(days=i))
                               for i in range(gap)):
            upd = dict(upd, market_closed=True)
            last_update_failed = False
        elif not calendar.is_trading_day_or_weekday(today):
            quote_notice = f"上次重建未取得當日行情，沿用 {latest_quote} 的資料。"
    if quote_notice:
        warnings.append(quote_notice)
    elif last_update_failed and upd and upd.get("error") == "PUBLISHING":
        warnings.append("新資料尚未確認發布完成，以下日期以目前讀取的資料庫為準。")
    elif last_update_failed and upd:
        when = upd.get("finished_at") or upd.get("started_at") or "最近一次"
        warnings.append(f"上次自動更新沒有成功（UPDATE_FAILED，{when}），資料可能不是最新的。")

    pending_today_notice = None
    if not is_empty and not stale and latest_price_date and latest_price_date < today.isoformat():
        from .trading_calendar import TradingCalendar
        if TradingCalendar.from_store(store).is_trading_day_or_weekday(today):
            pending_today_notice = f"今天（{today.isoformat()}）盤後資料還沒更新，以下是 {latest_price_date} 的資料。"

    return {
        "today": today.isoformat(),
        "is_empty": is_empty,
        "stale": stale,
        "lag_business_days": lag_bdays,
        "latest_quote_date": latest_quote,
        "latest_taiex_date": latest_taiex,
        "latest_insti_date": latest_insti,
        "latest_revenue_month": latest_rev,
        "latest_fin_quarter": latest_fin,
        "names_count": names_cnt,
        "market_quotes_count": mq_cnt,
        "last_update_status": upd,
        "last_update_failed": last_update_failed,
        "warnings": warnings,
        "pending_today_notice": pending_today_notice,
    }


def _freshness_banner(fresh: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    for w in fresh.get("warnings") or []:
        lines.append(f"> ⚠️ **資料提醒**：{w}")
    if (fresh.get("last_update_status") or {}).get("market_closed"):
        lines.append(f"> ℹ️ **休市提醒**：行情已是最近交易日（{fresh['latest_quote_date']}）的最新資料。")
    if fresh.get("pending_today_notice"):
        lines.append(f"> ℹ️ **尚未更新提醒**：{fresh['pending_today_notice']}")
    date_bits = []
    if fresh.get("latest_quote_date"):
        date_bits.append(f"全市場行情至 `{fresh['latest_quote_date']}`")
    if fresh.get("latest_insti_date"):
        date_bits.append(f"全市場法人至 {fresh['latest_insti_date']}")
    if fresh.get("latest_revenue_month"):
        date_bits.append(f"月營收至 `{fresh['latest_revenue_month']}`")
    if fresh.get("latest_fin_quarter"):
        date_bits.append(f"季報至 `{fresh['latest_fin_quarter']}`")
    if date_bits:
        lines.append(f"- **本機資料基準日**：{' ｜ '.join(date_bits)}")
    else:
        lines.append("- **本機資料基準日**：目前無本機歷史資料")
    return lines


def _uncertain(topic: str) -> str:
    return f"這類股票的{topic}資料不足，我還答不準，先不要用這個判斷。"


def _quote_fact(store, code, day):
    row = store.db.execute("SELECT detail FROM corporate_events WHERE code=? AND event_date=? "
                           "AND event_type='quote_fact'", (code, day)).fetchone()
    return row[0] if row else None


def _trading_reason(store, code, latest, removed):
    if removed:
        return f"交易所公告已於 {removed} 終止上市。"
    if store.db.execute("SELECT 1 FROM corporate_events WHERE code=? AND event_date=? "
                        "AND event_type='otc_status' AND detail='停止交易'", (code, latest)).fetchone():
        return f"櫃買中心 {latest} 列為停止交易，原因及恢復日期請查公告。"
    fact = _quote_fact(store, code, latest)
    if fact and fact.startswith("成交 "):
        return f"{latest} {fact}。"
    if fact == "零成交":
        return f"{latest} 成交 0 股，沒有新的成交價。"
    return "沒有查到確切交易狀態，可能沒有成交、暫停交易或已下市。"


def _lag_warning(store, res, fresh):
    code = res["code"]
    row = store.db.execute("SELECT date,close FROM market_quotes WHERE code=? AND close>0 "
                           "AND (volume IS NULL OR volume>0) ORDER BY date DESC LIMIT 1", (code,)).fetchone()
    latest = fresh.get("latest_quote_date")
    removed = store.db.execute("SELECT MAX(event_date) FROM corporate_events WHERE code=? "
                               "AND event_type='delisted' AND event_date<=?", (code, fresh["today"])).fetchone()[0]
    if removed and row and removed < row["date"]:
        removed = None
    if not removed and row and latest and row["date"] >= latest:
        return None
    kind = _etf_type(code, res["name"]) if is_etf_code(code) else "股票"
    label = f"{code} {res['name']}（{kind}）"
    last = f"{code} 行情 {row['date']}，最近可查收盤 {row['close']} 元" if row else "沒有可核實的收盤紀錄"
    return "\n".join([f"{label} 行情落後或缺漏，{last}。全市場行情至 {latest or '未知'}。",
                      _trading_reason(store, code, latest, removed),
                      _uncertain("近期動向與估值"), *_freshness_banner(fresh), AUNT_DISCLAIMER])


def _company_case(store, code):
    rows = store.series("fin_market", code, 4)
    if (rows and rows[-1].get("sector_type") in {"fh", "bank", "ins", "sec"}) or (
            code.startswith("28") and len(code) == 4):
        return "financial"
    if rows:
        last = rows[-1]
        _, _, ttm = gate.earnings(rows)
        if any((last.get(k) or 0) < 0 for k in ("op_inc_q", "eps_q", "eps_ytd", "net_parent_q")) or (
                ttm is not None and ttm <= 0):
            return "loss"
    return None


def _dividend_audit(store, res, day):
    """True 已核對、False 核對失敗、None 舊版上市資料庫只有原始公告。"""
    mark = store.db.execute("SELECT rows FROM fetch_log WHERE kind='aunt_dividends' AND market=? "
                            "AND date=?", (res["market"], day)).fetchone()
    if mark:
        return mark[0] == 1
    if res["market"] == "otc" or store.db.execute(
            "SELECT 1 FROM crash_adj WHERE code=? AND kind='ex' LIMIT 1", (res["code"],)).fetchone():
        return False
    return None


def _stock_dates(store, code: str, fresh: dict) -> str:
    info = []
    for table, label, latest in (
        ("market_quotes", "行情", "latest_quote_date"), ("insti", "最近一筆法人紀錄", None),
        ("per", "估值", "latest_quote_date"), ("revenue", "營收", "latest_revenue_month"),
        ("fin_market", "季報", "latest_fin_quarter"),
    ):
        if is_etf_code(code) and table in ("fin_market", "revenue", "per"):
            continue
        rows = store.series(table, code, 1)
        stamp = rows[-1]["date"] if rows else None
        lag = "（落後）" if stamp and fresh.get(latest) and stamp < fresh[latest] else ""
        info.append(f"{label} {stamp or '無資料'}{lag}")
    return f"- {code} " + " ｜ ".join(info)


def _etf_type(code: str, name: str) -> str:
    if code.endswith("L") and "正2" in name:
        return "正向兩倍 ETF（目標是單日兩倍，跨日累積不保證兩倍）"
    if code.endswith("R") and "反1" in name:
        return "反向一倍 ETF（目標是單日反向一倍，跨日不保證剛好相反）"
    if code.endswith("L"):
        return "槓桿 ETF（正向倍數只追蹤單日，跨日累積不保證是相同倍數）"
    if code.endswith("R"):
        return "反向 ETF（追蹤單日反向表現，跨日累積不保證剛好相反）"
    return "債券 ETF" if code.endswith(("B", "D")) or "債" in name else "ETF"


ETF_REVENUE = "不能用單一公司的月營收評量整檔基金。"


def _etf_revenue(kind):
    if kind == "債券 ETF":
        return ETF_REVENUE + "發債公司的營收和基金配息是兩回事，應看持債、利率變動和信用風險。"
    return ETF_REVENUE + "可看基金投資的標的、費用與含息報酬，投資海外還要留意匯率。"


def _financial_metrics(rows):
    sector = rows[-1].get("sector_type") if rows else None
    if sector == "fh":
        return ("一般企業的毛利率不適合套在金控上。可看金控的每股盈餘、資本適足性和各子公司的損益。"
                "若有壽險業務，可分開看保險服務損益和投資損益。")
    if sector == "ins":
        return "一般企業的毛利率不適合套在保險業。可看保險服務損益、投資損益和資本適足性。"
    return "一般企業的毛利率不適合套在金融業。可分開看各項業務損益、每股盈餘和資本適足性。"


def _normalize_query(q: str) -> str:
    s = unicodedata.normalize("NFKC", str(q or "")).strip().replace("臺", "台")
    # 移除常見無意義空白與括號
    s = re.sub(r"[\s　\(\)（）\[\]【】]+", "", s)
    return s


def resolve_stock_query(store: Store | _PublicOnlyStore, query: str, *, limit: int = 5) -> dict[str, Any]:
    """把中文股名、簡稱或代號轉成唯一正確的台股代號；找不到時回傳相近候選清單，絕不亂湊。"""
    raw_q = str(query or "").strip()
    q = _normalize_query(raw_q)
    if not q:
        return {"found": False, "query": raw_q, "reason": "請輸入股票名稱或代號（例如「台積電」或「2330」）。", "suggestions": []}

    names_map = store.names()
    if not names_map:
        return {
            "found": False,
            "query": raw_q,
            "db_empty": True,
            "reason": "本機資料庫目前是空的（尚未建立台股清單），無法查詢此股票。",
            "suggestions": [],
        }

    # 建乾淨索引（優先普通股與 ETF，排除 6 碼權證）
    primary: dict[str, dict[str, str]] = {}
    secondary: dict[str, dict[str, str]] = {}
    for code, row in names_map.items():
        clean_name = str(row.get("name") or "").strip().rstrip("*")
        rec = {"code": str(code).strip().upper(), "name": clean_name, "market": str(row.get("market") or "")}
        if _is_primary_tradable_code(rec["code"]):
            primary[rec["code"]] = rec
        else:
            secondary[rec["code"]] = rec

    q_upper = q.upper()
    q_lower = q.lower()

    # 終止上市的原名與代碼優先於現行公司的部分名稱，避免把合併前後當成同一檔。
    old = store.db.execute(
        "SELECT code,name,event_date FROM corporate_events WHERE event_type='delisted' "
        "AND (code=? OR replace(name,'臺','台')=?) AND event_date<=? ORDER BY event_date DESC LIMIT 1",
        (q_upper, q, dt.date.today().isoformat())).fetchone()
    if old and not store.db.execute(
            "SELECT 1 FROM market_quotes WHERE code=? AND date>? AND close>0 LIMIT 1",
            (old[0], old[2])).fetchone():
        return dict(found=True, match_type="delisted", query=raw_q, code=old[0],
                    name=old[1], market="sii", suggestions=[])
    if not q_upper.isdigit():
        matches = [primary[c] for c, short in store.db.execute(
            "SELECT code,detail FROM corporate_events WHERE event_type IN ('sii_names','otc_names') "
            "AND replace(name,'臺','台')=?", (q,)) if c in primary and
            _normalize_query(short).rstrip("*") == _normalize_query(primary[c]["name"])]
        if len(matches) == 1:
            return dict(found=True, match_type="legal_name", query=raw_q, **matches[0], suggestions=[])

    # 1. 常見別名／簡稱直接命中
    alias_code = COMMON_ALIASES.get(q) or COMMON_ALIASES.get(q_lower)
    if alias_code and alias_code in primary:
        return {"found": True, "match_type": "alias", "query": raw_q, **primary[alias_code], "suggestions": []}

    # 2. 精確代號命中
    if q_upper in primary:
        return {"found": True, "match_type": "exact_code", "query": raw_q, **primary[q_upper], "suggestions": []}
    if q_upper in secondary:
        return {"found": True, "match_type": "exact_code_secondary", "query": raw_q, **secondary[q_upper], "suggestions": []}

    # 3. 精確中文名命中（優先普通股／ETF）
    exact_names = [r for r in primary.values() if _normalize_query(r["name"]).lower() == q_lower]
    if len(exact_names) == 1:
        return {"found": True, "match_type": "exact_name", "query": raw_q, **exact_names[0], "suggestions": []}

    # 4. 前綴／包含比對（僅當輸入非純數字時，避免 "233" 亂猜）
    is_digits_only = q_upper.isdigit()
    if not is_digits_only:
        prefix_hits = [r for r in primary.values() if r["name"].replace("臺", "台").lower().startswith(q_lower)]
        if len(prefix_hits) == 1:
            return {"found": True, "match_type": "prefix_name", "query": raw_q, **prefix_hits[0], "suggestions": []}
        contain_hits = [r for r in primary.values() if q_lower in r["name"].replace("臺", "台").lower()
                        or (len(r["name"]) >= 2 and r["name"].replace("臺", "台").lower() in q_lower)]
        if len(contain_hits) == 1:
            # 部分字串也可能是已消滅的公司，缺歷史名單時不能擅自當成現有公司。
            return dict(found=False, query=raw_q, suggestions=contain_hits,
                        reason="只找到名稱相近的股票，請確認代號。")
        if len(prefix_hits) > 1 or len(contain_hits) > 1:
            pool = prefix_hits if prefix_hits else contain_hits
            pool.sort(key=lambda r: (is_etf_code(r["code"]), len(r["name"]), r["code"]))
            return {
                "found": False,
                "ambiguous": True,
                "query": raw_q,
                "reason": f"「{raw_q}」符合多檔股票，請確認您要查的是哪一檔：",
                "suggestions": pool[:limit],
            }

    # 5. 找不到：計算最相近候選（數字代號比對代號、文字比對中文名稱）
    suggestions: list[dict[str, str]] = []
    seen_codes: set[str] = set()
    if is_digits_only:
        if len(q_upper) < 4:
            padded = q_upper.zfill(4)
            if padded in primary and is_etf_code(padded):
                suggestions.append(primary[padded])
                seen_codes.add(padded)
        # 先找前綴重疊（例如 23399 → 2330, 2331, 2332, 2337, 2338）
        for pref_len in (4, 3, 2):
            if len(q_upper) >= pref_len:
                pref = q_upper[:pref_len]
                for c in sorted(primary.keys()):
                    if c.startswith(pref) and c not in seen_codes:
                        suggestions.append(primary[c])
                        seen_codes.add(c)
                        if len(suggestions) >= limit:
                            break
            if len(suggestions) >= limit:
                break
        if len(suggestions) < limit:
            close_codes = difflib.get_close_matches(q_upper, list(primary.keys()), n=limit, cutoff=0.5)
            for c in close_codes:
                if c not in seen_codes:
                    suggestions.append(primary[c])
                    seen_codes.add(c)
    else:
        name_to_recs: dict[str, list[dict[str, str]]] = {}
        for r in primary.values():
            if r["name"]:
                name_to_recs.setdefault(r["name"], []).append(r)
        close_names = difflib.get_close_matches(q, list(name_to_recs.keys()), n=limit, cutoff=0.45)
        for nm in close_names:
            for r in name_to_recs[nm]:
                if r["code"] not in seen_codes:
                    suggestions.append(r)
                    seen_codes.add(r["code"])
        # 補上別名模糊比對（如「台機電」→「台積電」）
        if len(suggestions) < limit:
            close_aliases = difflib.get_close_matches(q, list(COMMON_ALIASES.keys()), n=limit, cutoff=0.5)
            for al in close_aliases:
                c = COMMON_ALIASES[al]
                if c in primary and c not in seen_codes:
                    suggestions.append(primary[c])
                    seen_codes.add(c)

    return {
        "found": False,
        "query": raw_q,
        "reason": f"查不到「{raw_q}」這檔股票或代號，請確認有沒有打錯字或代號。",
        "suggestions": suggestions[:limit],
    }


def _format_not_found(res: dict[str, Any], fresh: dict[str, Any]) -> str:
    if res["query"].isdigit() and len(res["query"]) < 4 and res.get("suggestions"):
        res = dict(res, ambiguous=True, reason="代號位數不足，可能少了開頭的零，請確認下面哪一檔。")
    heading = "名稱符合多檔" if res.get("ambiguous") else "查無此股"
    L = [f"## {heading}：{res.get('query', '')}", ""]
    L.extend(_freshness_banner(fresh))
    L.append("")
    L.append(f"**結果**：{res.get('reason') or '找不到這檔股票。'}")
    sugs = res.get("suggestions") or []
    if sugs:
        L.append("")
        L.append("**您是不是想找下面其中一檔？**")
        for s in sugs:
            mkt = {"sii": "上市", "otc": "上櫃", "esb": "興櫃"}.get(s.get("market", ""), "")
            mkt_s = f"（{mkt}）" if mkt else ""
            L.append(f"- **{s['code']} {s['name']}**{mkt_s}")
    else:
        L.append("- 若確定公司名稱正確，請提供 4 碼或 6 碼數字代號（例如 2330 或 0056）。")
    L += ["", AUNT_DISCLAIMER]
    return "\n".join(L)


def _compute_chip_summary(store: Store | _PublicOnlyStore, code: str) -> dict[str, Any]:
    """整理近 1／5／20 日三大法人（外資、投信、自營商）與集保大戶白話動向。"""
    from .aunt_reconcile import market_days

    days = market_days(store.db)
    market_row = store.db.execute("SELECT market FROM names WHERE code=?", (code,)).fetchone()
    market = market_row[0] if market_row else ""
    audit = dict(store.db.execute("SELECT date,rows FROM fetch_log WHERE kind='aunt_insti' AND market=? "
                                  "ORDER BY date DESC LIMIT 20", (market,)))
    missing = store.db.execute("SELECT 1 FROM fetch_log WHERE kind=? AND market=? AND date>=? LIMIT 1",
                               ("aunt_missing_" + code, market, days[-1] if days else "")).fetchone()
    if not days or missing or any(audit.get(day, 0) <= 0 for day in days):
        return {"has_data": False, "guard": _uncertain("三大法人合計")}
    # 法人日報只列有進出的股票，整份報表已核實後，個股空白日才可計零。
    by_day = {r["date"]: r for r in store.series("insti", code, 25)}
    rows = [by_day.get(day, {"date": day}) for day in reversed(days)]
    tdcc = store.series("tdcc", code, 4)

    def _sum_n(col: str, n: int) -> float:
        return sum(round(float(r.get(col) or 0.0) * 1000) for r in rows[-n:]) / 1000

    # 計算外資連續買超／賣超天數
    streak_dir = 0
    streak_days = 0
    for r in reversed(rows):
        v = float(r.get("foreign_net") or 0.0)
        if v == 0:
            break
        d = 1 if v > 0 else -1
        if streak_dir == 0:
            streak_dir = d
            streak_days = 1
        elif d == streak_dir:
            streak_days += 1
        else:
            break

    tdcc_latest = tdcc[-1] if tdcc else None
    tdcc_prev = tdcc[-2] if len(tdcc) >= 2 else None
    big400_diff = None
    if tdcc_latest and tdcc_prev and tdcc_latest.get("big400_pct") is not None and tdcc_prev.get("big400_pct") is not None:
        big400_diff = round(float(tdcc_latest["big400_pct"]) - float(tdcc_prev["big400_pct"]), 2)

    n_avail = len(rows)
    n5 = min(5, n_avail)
    n20 = min(20, n_avail)
    return {
        "has_data": True,
        "latest_date": rows[-1]["date"],
        "oldest_date": rows[0]["date"],
        "days_available": n_avail,
        "sparse": any(day not in by_day for day in days),
        "n5": n5,
        "n20": n20,
        "foreign_1d": _sum_n("foreign_net", 1),
        "foreign_5d": _sum_n("foreign_net", n5),
        "foreign_20d": _sum_n("foreign_net", n20),
        "trust_1d": _sum_n("trust", 1),
        "dealer_1d": _sum_n("dealer", 1),
        "unlisted_5d": sum(day not in by_day for day in days[:5]),
        "trust_5d": _sum_n("trust", n5),
        "trust_20d": _sum_n("trust", n20),
        "dealer_5d": _sum_n("dealer", n5),
        "dealer_20d": _sum_n("dealer", n20),
        "foreign_streak_dir": "買超" if streak_dir > 0 else ("賣超" if streak_dir < 0 else "持平"),
        "foreign_streak_days": streak_days,
        "tdcc_date": tdcc_latest["date"] if tdcc_latest else None,
        "big400_pct": tdcc_latest.get("big400_pct") if tdcc_latest else None,
        "big400_diff_pp": big400_diff,
    }


def _fmt_lots(val: float | None) -> str:
    if val is None:
        return "無資料"
    if val == 0:
        return "0 張（持平）"
    action = "買超" if val > 0 else "賣超"
    return f"{action} {abs(val):,.0f} 張" if abs(val) >= 1 else f"{action} {abs(val):.3f} 張"


def _market_returns(store, px, code):
    """近 20、60 個交易日含現金股息、不再投資。缺基期或需另調整股數時不猜。"""
    from .aunt_reconcile import market_days

    days = market_days(store.db, 61)
    prices = {r["date"]: r["close"] for r in px if r.get("close")}

    def change(n):
        if len(days) <= n or days[0] not in prices or days[n] not in prices:
            return None
        args = (code, days[n], days[0])
        audited = store.db.execute(
            "SELECT rows FROM fetch_log WHERE kind='aunt_dividends' AND date=? AND market="
            "(SELECT market FROM names WHERE code=?)", (days[0], code)).fetchone()
        if not audited or audited[0] != 1:
            return None
        if store.db.execute("SELECT 1 FROM corporate_events WHERE code=? AND event_date>? AND event_date<=? "
                            "AND event_type='ex_right'", args).fetchone():
            return None
        dividends = {}
        for day, extra in store.db.execute(
                "SELECT event_date,extra FROM corporate_events WHERE code=? AND event_date>? AND event_date<=? "
                "AND event_type='ex_dividend' AND title IN ('證交所除息結果','櫃買中心除息結果')", args):
            data = json.loads(extra)
            if data.get("mixed") or data.get("cash_dividend") is None:
                return None
            dividends[day] = data["cash_dividend"]
        for day, kind in store.db.execute(
                "SELECT date,kind FROM crash_adj WHERE code=? AND date>? AND date<=?", args):
            if kind != "ex" or day not in dividends:
                return None
        return round(((prices[days[0]] + sum(dividends.values())) / prices[days[n]] - 1) * 100, 2)

    return change(20), change(60)


def _etf_profile(store: Store | _PublicOnlyStore, code: str, name: str, fresh: dict[str, Any]) -> str:
    """ETF 專用白話體檢卡（絕不套用公司毛利率／營益率／ROIC／F-Score／DCF）。"""
    px = store.adjusted_prices(code, 260, include_crash_prices=False, public_quotes_only=True)
    chips = _compute_chip_summary(store, code)
    per_rows = store.series("per", code, 5)
    latest_yield = per_rows[-1].get("yield") if per_rows else None

    kind = _etf_type(code, name)
    L = [f"## {code} {name}（ETF 白話重點）", "", _etf_revenue(kind),
         f"- **商品類型**：{kind}（不適用一般公司的毛利率、營益率與本益比公式）"]
    L.extend(_freshness_banner(fresh))
    L.append(_stock_dates(store, code, fresh))

    if px:
        last = px[-1]
        close = float(last["close"])
        closes = [float(r["adj_close"]) for r in px if r.get("adj_close") is not None]
        cutoff = (dt.date.fromisoformat(last["date"]) - dt.timedelta(weeks=52)).isoformat()
        recent_rows = [r for r in px if r["date"] >= cutoff and r.get("close")]
        recent = [float(r["close"]) for r in recent_rows]
        hi_52 = max(recent) if recent else close
        lo_52 = min(recent) if recent else close
        pos_pct = round((close - lo_52) / (hi_52 - lo_52) * 100, 1) if hi_52 > lo_52 else None
        ret_20d, ret_60d = _market_returns(store, px, code)
        ma240 = round(sum(closes[-240:]) / 240, 2) if len(closes) >= 240 else None

        L += [
            "",
            "### 價格與近期走勢",
            f"- **最新收盤價**：**{close:.2f} 元**（日期 `{last['date']}`）",
            f"- **可查收盤區間（{recent_rows[0]['date']} 至 {last['date']}，共 {len(recent)} 筆）**：最低 `{lo_52:.2f}` 元 ～ 最高 `{hi_52:.2f}` 元"
            + (f"（目前位在可查區間的 **{pos_pct}%** 位置）" if pos_pct is not None else ""),
        ]
        from .aunt_reconcile import market_days
        days = market_days(store.db, 6)
        base = next((r["close"] for r in px if len(days) == 6 and r["date"] == days[5]), None)
        if base and days[0] == last["date"]:
            L.append(f"- 近 5 個交易日收盤價漲跌（不含息）{(close / base - 1) * 100:+.2f}%")
        else:
            L.append("- 缺少 5 日前收盤，沒檢查 5 日漲跌。")
        for n, value in ((20, ret_20d), (60, ret_60d)):
            text = f"{value:+.2f}%" if value is not None else "缺基期收盤或完整權息資料，沒檢查"
            L.append(f"- 近 {n} 個交易日含息漲跌（不再投入）{text}")
        if ma240 is not None:
            trend_txt = "在年線（近一年平均價）上方" if close >= ma240 else "在年線（近一年平均價）下方"
            L.append(f"- **長期趨勢位置**：{trend_txt}（參考均價 `{ma240:.2f}` 元）")
        else:
            L.append(f"- 只有 {len(closes)} 筆可用股價，未滿 240 筆，沒檢查年線。")
    else:
        L += ["", "- 目前資料庫查無此 ETF 的歷史收盤價。"]

    L += ["", "### 外資與法人最近在買還是賣"]
    if chips.get("has_data"):
        L.append(f"- **外資（至 `{chips['latest_date']}`）**：最近 1 天 **{_fmt_lots(chips['foreign_1d'])}** ｜ 近 {chips['n5']} 天 **{_fmt_lots(chips['foreign_5d'])}** ｜ 近 {chips['n20']} 天 **{_fmt_lots(chips['foreign_20d'])}**")
        if chips["foreign_streak_days"] >= 2:
            L.append(f"- **外資連續動向**：已連續 **{chips['foreign_streak_days']} 個交易日{chips['foreign_streak_dir']}**")
        L.append(f"- **投信／自營商（近 {chips['n20']} 天）**：投信 {_fmt_lots(chips['trust_20d'])} ｜ 自營商 {_fmt_lots(chips['dealer_20d'])}")
    else:
        L.append(chips.get("guard") or "- 本機查無此 ETF 的三大法人進出資料。")

    L += ["", "### 配息與提醒"]
    if latest_yield is not None and float(latest_yield) > 0:
        L.append(f"- 資料庫交易所殖利率（可能含股票股利）：`{float(latest_yield):.2f}%`（實際配息請以投信當期公告為準）")
    L.append("- 除息日、公告發放日和每單位金額可用配息工具分期查詢。實際入帳依銀行或券商作業。")
    L.append("- **觀察重點**：可觀察標的資產、利率與匯率風險、內扣費用及長期含息總報酬，不要只看單次配息率。")
    L += ["", AUNT_DISCLAIMER]
    return "\n".join(L)


def aunt_find_stock(store: Store | _PublicOnlyStore, query: str) -> str:
    fresh = check_db_freshness(store)
    res = resolve_stock_query(store, query)
    if not res.get("found"):
        return _format_not_found(res, fresh)
    if warning := _lag_warning(store, res, fresh):
        return warning
    mkt = {"sii": "上市", "otc": "上櫃", "esb": "興櫃"}.get(res.get("market", ""), res.get("market", ""))
    kind = _etf_type(res["code"], res["name"]) if is_etf_code(res["code"], res["name"]) else "一般股票"
    L = [
        f"## 找到股票：{res['code']} {res['name']}",
        "",
        *(_freshness_banner(fresh)),
        f"- **正確代號**：`{res['code']}`（{mkt}・{kind}）",
        "",
        AUNT_DISCLAIMER,
    ]
    return "\n".join(L)


def _periods(rows):
    if not rows:
        return "近四季資料不足，無法確認每股盈餘"
    quarter, ytd, ttm = gate.earnings(rows)
    def value(label, number):
        return f"{label} EPS {number:.2f} 元" if number is not None else f"{label}資料不足"
    return f"{rows[-1]['date']} " + "、".join((
        value("單季", quarter), value("累計", ytd), value("近四季", ttm)))


def _revenue_line(store, code):
    rows = store.series("revenue", code, 1)
    if not rows:
        return "缺少月營收資料，沒檢查營收成長。"
    row = rows[-1]

    def growth(key):
        return f"{row[key]:+.2f}%" if row.get(key) is not None else "資料不足"

    month = dt.date.today().isoformat()[:7]
    gap = f" 尚無 {month} 當月數字。" if row["date"] < month else ""
    return f"{row['date']} 單月營收年增{growth('yoy')}，年初至當月累計營收年增{growth('cum_yoy')}。{gap}"


def _factual_profile(store, code, name, fresh, case, chips):
    quote = store.series("market_quotes", code, 1)[-1]
    rows = store.series("fin_market", code, 4)
    lines = [f"## {code} {name} 白話體檢"]
    if case == "financial":
        lines.append(_financial_metrics(rows))
    lines += [*_freshness_banner(fresh), _stock_dates(store, code, fresh),
              f"收盤 {quote['close']} 元（{quote['date']}）"]
    per = store.series("per", code, 1)
    if per and per[-1]["date"] == quote["date"] and (per[-1].get("pe") or 0) > 0:
        lines.append(f"交易所公布本益比 {per[-1]['pe']:.2f} 倍，僅列原值。")
    if rows:
        last = rows[-1]
        quarter = last["date"]
        if fresh.get("latest_fin_quarter") and quarter < fresh["latest_fin_quarter"]:
            lines.append(f"這家公司的財報只到 {quarter}，之後的獲利還答不準。")
        lines.append(_periods(rows))
        if case == "loss":
            if (last.get("op_inc_q") or 0) < 0:
                lines.append(f"{quarter} 單季本業虧損，稅後損益還會受業外項目影響。")
            if (last.get("eps_q") or 0) < 0:
                lines.append(f"{quarter} 單季每股虧損 {abs(last['eps_q']):.2f} 元。")
            lines.append("獲利不穩時，單看本益比無法判斷價格高低。")
    else:
        lines.append(_periods(rows))
    lines.append(_revenue_line(store, code))
    if not case:
        if code in TELECOM_DEFENSIVE_CODES:
            lines.append("電信防禦／穩定現金流內需型")
        from .card import pe_position
        pos = pe_position(store, code) or {}
        if pos.get("insufficient_history"):
            lines.append(f"歷史資料不足（不評貴賤），{pos.get('span_label') or '不足 3 年'}。")
    if chips.get("guard"):
        lines.append(chips["guard"])
    elif chips.get("has_data"):
        lines.append(f"截至 {chips['latest_date']}，近 {chips['n20']} 個交易日合計，"
                     f"外資{_fmt_lots(chips['foreign_20d'])}、投信{_fmt_lots(chips['trust_20d'])}、"
                     f"自營商{_fmt_lots(chips['dealer_20d'])}。")
    return "\n".join([*lines, AUNT_DISCLAIMER])


def aunt_stock_check(store: Store | _PublicOnlyStore, query: str) -> str:
    """阿姨專用白話個股／ETF 綜合體檢（只用公開資料，絕不喊買賣）。"""
    fresh = check_db_freshness(store)
    if fresh["is_empty"]:
        return "\n".join([f"## 無法查詢：{query}", "", *_freshness_banner(fresh), "", AUNT_DISCLAIMER])

    res = resolve_stock_query(store, query)
    if not res.get("found"):
        return _format_not_found(res, fresh)
    if warning := _lag_warning(store, res, fresh):
        return warning

    code, name = res["code"], res["name"]
    if is_etf_code(code, name):
        return _etf_profile(store, code, name, fresh)

    case = _company_case(store, code)
    chips = _compute_chip_summary(store, code)
    if case or chips.get("guard") or chips.get("sparse"):
        return _factual_profile(store, code, name, fresh, case, chips)

    from .card import build_card, market_metrics

    card = build_card(code, store, m=market_metrics(store, code), allow_ua=False)
    pl = card.get("plain") or {}
    fm = card.get("fin_market") or {}
    per_rows = store.series("per", code, 5)
    latest_per = per_rows[-1] if per_rows else {}

    # 修正電信三雄商業模式描述
    bm_label = (card.get("business_model") or {}).get("label") or ""
    if code in TELECOM_DEFENSIVE_CODES:
        bm_label = "電信防禦／穩定現金流內需型"

    L = [f"## {code} {name} 白話體檢摘要", ""]
    L.extend(_freshness_banner(fresh))
    L.append(_stock_dates(store, code, fresh))

    close = card.get("close")
    close_date = card.get("close_date") or "查無資料"
    temp = pl.get("valuation_temp") or "較難估算"
    if latest_per.get("date") != close_date:
        temp = "當日估值資料不足"
    L.append(f"- **最新收盤價**：`{close if close is not None else '查無資料'}` 元（收盤日 `{close_date}`）｜**價位感覺**：`{temp}`")
    if bm_label:
        L.append(f"- **公司類型**：{bm_label}")

    pe_v = latest_per.get("pe")
    pb_v = latest_per.get("pb")
    yld_v = latest_per.get("yield")
    val_bits = []
    if pe_v is not None and float(pe_v) > 0:
        val_bits.append(f"本益比 `{float(pe_v):.1f}` 倍")
    if pb_v is not None and float(pb_v) > 0:
        val_bits.append(f"股價淨值比 `{float(pb_v):.2f}` 倍")
    if yld_v is not None and float(yld_v) > 0:
        val_bits.append(f"交易所殖利率（可能含股票股利） `{float(yld_v):.2f}%`")
    if val_bits:
        L.append(f"- **最近可查估值數字**：{' ｜ '.join(val_bits)}")

    # 明確呈現本益比歷史實際區間與天數／月數（防止不足 3～5 年被誤當成 5 年）
    pe_pos = card.get("pe_pos") or {}
    if latest_per.get("date") != close_date:
        L.append("- 當日估值資料不足，暫不比較歷史位置。")
    elif pe_pos.get("zone"):
        unit = "個月份樣本" if pe_pos.get("sampling") == "monthly" else "個交易日"
        sp = pe_pos.get("span_label") or f"{pe_pos.get('from', '')}～{pe_pos.get('to', '')}"
        if pe_pos.get("insufficient_history"):
            L.append(
                f"- **歷史本益比對照（資料不足 3 年，不評貴賤）**：僅涵蓋 `{pe_pos.get('from')}` ～ `{pe_pos.get('to')}` "
                f"（共 `{pe_pos.get('days')}` {unit}，{sp}），不足以判斷長期貴或便宜。"
            )
        else:
            L.append(
                f"- **歷史本益比對照（{sp}，共 `{pe_pos.get('days')}` {unit}）**：現時 `{pe_pos.get('pe')}` 倍，"
                f"落在第 `{pe_pos.get('pct')}` 百分位（`{pe_pos.get('zone')}`；中位數 `{pe_pos.get('median')}` 倍，10～90 分位 `{pe_pos.get('p10')}`～`{pe_pos.get('p90')}` 倍）。"
            )
    elif pe_pos.get("note"):
        L.append(f"- **歷史本益比對照**：{pe_pos['note']}")

    rows = store.series("fin_market", code, 4)
    L.append("- " + _periods(rows))
    L.append("- " + _revenue_line(store, code))

    L += ["", "### 一句白話總結", pl.get("headline") or card.get("summary") or "目前公開資料尚不足以給出完整總結。"]

    L += ["", "### 五個面向健康燈號"]
    icon = {"good": "🟢 偏佳", "neutral": "🟡 普通", "warn": "🔴 要注意", "na": "⚪ 缺資料"}
    for p in pl.get("pillars") or []:
        # 去掉「分析師預估」這類阿姨沒有優分析就會一直看到的字眼干擾，但保留缺資料誠實說明
        L.append(f"- [{icon.get(p['status'], '⚪')}] **{p['name']}**：{p['text']}")

    L += ["", "### 外資與法人最近動向"]
    if chips.get("has_data"):
        n5, n20 = chips.get("n5", 5), chips.get("n20", 20)
        L.append(
            f"- **外資（至 `{chips['latest_date']}`，庫內近 {chips['days_available']} 交易日）**：近 1 天 **{_fmt_lots(chips['foreign_1d'])}** ｜ "
            f"近 {n5} 天 **{_fmt_lots(chips['foreign_5d'])}** ｜ 近 {n20} 天 **{_fmt_lots(chips['foreign_20d'])}**"
        )
        if chips["foreign_streak_days"] >= 2:
            L.append(f"- **外資連續動作**：已連續 **{chips['foreign_streak_days']} 個交易日{chips['foreign_streak_dir']}**")
        L.append(f"- **投信（近 {n20} 天）**：{_fmt_lots(chips['trust_20d'])} ｜ **自營商（近 {n20} 天）**：{_fmt_lots(chips['dealer_20d'])}")
    else:
        L.append("- 本機查無近期三大法人進出資料。")

    L += ["", "### 好的地方（正方理由）"]
    goods = list(pl.get("good") or [])
    if fm.get("core_purity_pct") is not None and float(fm["core_purity_pct"]) >= 80:
        goods.append(f"獲利主要來自本業（本業獲利佔比 {float(fm['core_purity_pct']):.0f}%，仍須核對業外損益）")
    for g in (goods[:4] or ["目前公開指標中沒有特別突出的亮點。"]):
        L.append(f"- {g}")

    L += ["", "### 要注意的風險（反方提醒）"]
    watches = list(pl.get("watch") or [])
    if fm.get("debt_ratio_pct") is not None and float(fm["debt_ratio_pct"]) >= 60:
        watches.append(f"公司負債比例偏高（約 {float(fm['debt_ratio_pct']):.1f}%），需一併考量產業特性及償債能力")
    if fm.get("core_purity_pct") is not None and 0 <= float(fm["core_purity_pct"]) < 50:
        watches.append(f"獲利有相當比例不是本業賺的（本業獲利佔比僅 {float(fm['core_purity_pct']):.0f}%），要小心一次性業外收入")
    for w in (watches[:4] or ["這裡只列能核對的風險，沒有列出警訊也不能判定安全。"]):
        L.append(f"- {w}")

    ff = card.get("football")
    if ff and ff.get("bars"):
        L += ["", f"### 歷史價格區間參考（目前收盤 {ff['current']} 元）"]
        for b in ff["bars"][:3]:
            if b["id"] == "w52":
                L.append("- 實際可查股價：" + b["note"].removeprefix("近 52 週內 "))
                continue
            L.append(f"- {b['label']}：`{b['low']}` ～ `{b['high']}` 元（中間約 `{b['mid']}` 元）")

    L += [
        "",
        "### 後續可以再觀察什麼（不替您決定買賣）",
        "- 每月 10 號前看新公布的「月營收」有沒有繼續比去年成長。",
        "- 看下一季財報毛利率與本業獲利有沒有明顯掉下來。",
        "- 如果股價跌破近一年平均價（年線）且外資連續大賣，可再核對成交量及基本面變化，單一訊號不足以判定趨勢。",
        "",
        AUNT_DISCLAIMER,
    ]
    return "\n".join(L)


def parse_batch_queries(query: Any, queries: Any = None) -> list[str]:
    """將單一字串（含逗號／頓號／分號／換行）或字串清單拆成保序去重之查詢項目列表。"""
    raw_items: list[str] = []
    if isinstance(queries, (list, tuple)):
        for x in queries:
            if isinstance(x, str):
                for part in _BATCH_SPLIT_RE.split(x):
                    s = part.strip()
                    if s:
                        raw_items.append(s)
    if isinstance(query, str) and query.strip():
        parts = _BATCH_SPLIT_RE.split(query)
        for part in parts:
            s = part.strip()
            if s:
                raw_items.append(s)
    out: list[str] = []
    seen: set[str] = set()
    for s in raw_items:
        k = _normalize_query(s).lower()
        if k and k not in seen:
            seen.add(k)
            out.append(s)
    return out


def _batch_stock_item(store: Store | _PublicOnlyStore, res: dict, fresh: dict[str, Any]) -> tuple[bool, str]:
    """為批次查詢產出單檔精簡白話摘要（結論、資料日期、好壞各一點，嚴格共用既有誠實護欄）。"""
    raw_q = res["query"]
    if not res.get("found"):
        sugs = res.get("suggestions") or []
        sug_s = "、".join(f"{s['code']} {s['name']}" for s in sugs[:2])
        hint = f"（相近：{sug_s}）" if sug_s else ""
        if res.get("ambiguous"):
            return False, f"**{raw_q}**：名稱符合多檔，請確認代號{hint}。"
        return False, f"**❌ {raw_q}**：查不到這檔股票，請確認名稱或代號{hint}。"

    code, name = res["code"], res["name"]
    if _lag_warning(store, res, fresh):
        row = store.db.execute(
            "SELECT date, close FROM market_quotes WHERE code=? AND close>0 AND (volume IS NULL OR volume>0) "
            "ORDER BY date DESC LIMIT 1",
            (code,),
        ).fetchone()
        removed = store.db.execute(
            "SELECT MAX(event_date) FROM corporate_events WHERE code=? AND event_type='delisted' AND event_date<=?",
            (code, fresh["today"]),
        ).fetchone()[0]
        if removed and row and removed < row["date"]:
            removed = None
        last_s = f"最近可查收盤 {row['date']} {row['close']} 元" if row else "查無收盤紀錄"
        reason = "行情落後全市場。" + _trading_reason(store, code, fresh["latest_quote_date"], removed)
        return True, (
            f"**⚠️ {code} {name}**：{reason}（{last_s}），近期動向與估值還答不準。"
        )

    dates_line = _stock_dates(store, code, fresh).lstrip("- ").strip()

    if is_etf_code(code, name):
        px = store.adjusted_prices(code, 260, include_crash_prices=False, public_quotes_only=True)
        close_s = f"{float(px[-1]['close']):.2f} 元（{px[-1]['date']}）" if px else "查無收盤價"
        r20, r60 = _market_returns(store, px, code) if px else (None, None)
        chips = _compute_chip_summary(store, code)
        r_bits = []
        if r20 is not None:
            r_bits.append(f"近 20 交易日含息 {r20:+.2f}%")
        if r60 is not None:
            r_bits.append(f"近 60 交易日含息 {r60:+.2f}%")
        chip_s = f"外資近 {chips['n20']} 日{_fmt_lots(chips['foreign_20d'])}" if chips.get("has_data") else "法人資料待核實"
        good_s = "法人進出只列為交易紀錄，不代表基金好壞"
        watch_s = f"近期波動：{'、'.join(r_bits)}，配息不保證且可能貼息" if r_bits else "ETF 須留意標的波動、內扣費用與配息變動"
        return True, (
            f"**{code} {name}**（{_etf_type(code, name)}）｜收盤 {close_s}\n"
            f"  - 資料日期：{dates_line}\n"
            f"  - 精簡結論：{ETF_REVENUE}公司毛利率／本益比也不適用。{('；'.join(r_bits) + '，') if r_bits else ''}{chip_s}。\n"
            f"  - 說明：{good_s}。\n"
            f"  - 🟡 注意風險：{watch_s}。"
        )

    case = _company_case(store, code)
    chips = _compute_chip_summary(store, code)
    if case or chips.get("guard") or chips.get("sparse"):
        qrow = store.series("market_quotes", code, 1)
        close_s = f"{qrow[-1]['close']} 元（{qrow[-1]['date']}）" if qrow else "查無收盤價"
        fin_rows = store.series("fin_market", code, 4)
        fin_last = fin_rows[-1] if fin_rows else {}
        eps_ytd = fin_last.get("eps_ytd")
        q_label = fin_last.get("date") or "無季報"
        chip_s = (
            f"外資近 {chips['n20']} 日{_fmt_lots(chips['foreign_20d'])}"
            if chips.get("has_data")
            else (chips.get("guard") or "法人資料待核實")
        )
        if case == "financial":
            verdict = f"{_financial_metrics(fin_rows)}{q_label} 累計每股盈餘 {f'{eps_ytd:.2f} 元' if eps_ytd is not None else '無資料'}；{chip_s}。"
            good_s = f"{q_label} 累計每股盈餘 {eps_ytd:.2f} 元" if (eps_ytd is not None and eps_ytd > 0) else "須核對最新金融財報與配息政策"
            watch_s = "金融業受利率、景氣與資本適足性影響，不能只看單一指標"
        elif case == "loss":
            verdict = f"{_periods(fin_rows)}；{chip_s}。"
            good_s = "各期損益分開看，不能用累計值判定單季賺賠"
            watch_s = "獲利不穩，單看本益比無法判斷貴賤"
        else:
            verdict = f"部分籌碼或歷史資料尚待補齊（{chip_s}），以下僅列可核實原值。"
            good_s = f"{q_label} 累計每股盈餘 {eps_ytd:.2f} 元" if (eps_ytd is not None and eps_ytd > 0) else "建議再追蹤後續月營收與季報"
            watch_s = chips.get("guard") or "部分籌碼資料較稀疏，判讀須保守"
        return True, (
            f"**{code} {name}**｜收盤 {close_s}\n"
            f"  - 資料日期：{dates_line}\n"
            f"  - 精簡結論：{verdict}\n"
            f"  - 好的一點：{good_s}。\n"
            f"  - 🟡 注意風險：{watch_s}。"
        )

    from .card import build_card, market_metrics

    card = build_card(code, store, m=market_metrics(store, code), allow_ua=False)
    pl = card.get("plain") or {}
    close = card.get("close")
    close_date = card.get("close_date") or "查無資料"
    pe_pos = card.get("pe_pos") or {}
    temp = "歷史資料不足（不評貴賤）" if pe_pos.get("insufficient_history") else (pl.get("valuation_temp") or "較難估算")
    headline = pl.get("headline") or card.get("summary") or "公開資料尚不足以給出完整總結。"
    goods = list(pl.get("good") or [])
    watches = list(pl.get("watch") or [])
    good_one = goods[0] if goods else "公開指標中暫無特別突出亮點，可持續追蹤月營收。"
    watch_one = watches[0] if watches else "本摘要未檢查所有風險，仍須留意基本面變化。"
    chip_s = f"外資近 {chips['n20']} 日{_fmt_lots(chips['foreign_20d'])}" if chips.get("has_data") else ""
    verdict = f"{headline}" + (f"（{chip_s}）" if chip_s else "")
    return True, (
        f"**{code} {name}**｜收盤 `{close if close is not None else '查無資料'}` 元（{close_date}）｜價位：{temp}\n"
        f"  - 資料日期：{dates_line}\n"
        f"  - 精簡結論：{verdict}\n"
        f"  - 好的一點：{good_one}\n"
        f"  - 🟡 注意風險：{watch_one}"
    )


def aunt_stock_check_batch(store: Store | _PublicOnlyStore, items: list[str]) -> str:
    """一次查詢多檔台股／ETF（最多 30 檔），每檔回傳精簡結論、資料日期、好壞各一點，查不到逐檔標明。"""
    fresh = check_db_freshness(store)
    if fresh["is_empty"]:
        return "\n".join(["## 無法批次查詢", "", *_freshness_banner(fresh), "", AUNT_DISCLAIMER])

    capped = []
    duplicates = []
    originals = {}
    for item in items[:MAX_BATCH_STOCKS]:
        match = resolve_stock_query(store, item)
        code = match.get("code")
        if code and code in originals:
            duplicates.append(f"{item} 與 {originals[code]} 同一檔")
            continue
        if code:
            originals[code] = item
        capped.append(match)
    overflow = items[MAX_BATCH_STOCKS:]
    blocks: list[str] = []
    found_cnt = 0
    miss_cnt = 0
    for idx, match in enumerate(capped, 1):
        ok, text = _batch_stock_item(store, match, fresh)
        if ok:
            found_cnt += 1
        else:
            miss_cnt += 1
        blocks.append(f"{idx}. {text}")

    L = [
        f"## 批次台股白話體檢（本次共查 {len(capped)} 檔：查到 {found_cnt} 檔、查不到 {miss_cnt} 檔）",
        "",
        *_freshness_banner(fresh),
    ]
    if duplicates:
        L.append("重複只算一次：" + "、".join(duplicates))
    if overflow:
        L.append(
            f"> ⚠️ **超過單次 {MAX_BATCH_STOCKS} 檔上限**：本次已先查前 {MAX_BATCH_STOCKS} 檔，"
            f"以下 {len(overflow)} 檔尚未查詢，請分次再問：{'、'.join(overflow)}"
        )
    L += ["", *blocks, "", AUNT_DISCLAIMER]
    return "\n".join(L)


def aunt_chips_check(store: Store | _PublicOnlyStore, query: str) -> str:
    """專門回答「某某股票外資最近在買還是賣？」的白話工具。"""
    fresh = check_db_freshness(store)
    if fresh["is_empty"]:
        return "\n".join([f"## 無法查詢籌碼：{query}", "", *_freshness_banner(fresh), "", AUNT_DISCLAIMER])

    res = resolve_stock_query(store, query)
    if not res.get("found"):
        return _format_not_found(res, fresh)
    if warning := _lag_warning(store, res, fresh):
        chips = _compute_chip_summary(store, res["code"])
        if res.get("match_type") == "delisted":
            return warning
        if not chips.get("has_data"):
            note = "法人日報未核對完整，沒檢查法人進出。"
        else:
            def net(value):
                return _fmt_lots(value) if value else "0 張"

            note = (f"近 {chips['n5']} 個交易日有 {chips['unlisted_5d']} 天日報未列，未列日按零計。"
                    f"按此算法，外資最近一天{net(chips['foreign_1d'])}，"
                    f"這 {chips['n5']} 天合計{net(chips['foreign_5d'])}。未列日沒有個股明細，不能推測交易意向。")
        return warning.replace(AUNT_DISCLAIMER, note + "\n" + AUNT_DISCLAIMER)

    code, name = res["code"], res["name"]
    chips = _compute_chip_summary(store, code)
    L = [f"## {code} {name} 外資與法人買賣動向", ""]
    L.extend(_freshness_banner(fresh))
    L.append(_stock_dates(store, code, fresh))

    if chips.get("guard"):
        return "\n".join([*L, chips["guard"], AUNT_DISCLAIMER])
    if not chips.get("has_data"):
        L += ["", f"**結果**：目前資料庫查不到 `{code} {name}` 的近期外資與法人買賣超資料。", "", AUNT_DISCLAIMER]
        return "\n".join(L)

    L.append("以下是交易淨額，不能直接當成持股變化。")
    if chips.get("big400_pct") is None:
        L.append("缺集保資料，沒檢查大戶持股。")
    if chips.get("sparse"):
        L.append(f"- 依全市場 {chips['oldest_date']} 至 {chips['latest_date']} 交易日計算，"
                 "已核對日報中未列這檔的日期計零，沒有往前補天數。")
    L.append(f"最近一天投信{_fmt_lots(chips['trust_1d'])}、自營商{_fmt_lots(chips['dealer_1d'])}。")
    if chips["days_available"] < 20:
        n = chips["days_available"]
        return "\n".join([*L, f"截至 {chips['latest_date']}，僅有 {n} 筆，未滿 20 個交易日。",
                          f"最近一日外資 {_fmt_lots(chips['foreign_1d'])}", AUNT_DISCLAIMER])
    f5, f20 = chips["foreign_5d"], chips["foreign_20d"]
    if f5 > 0 and f20 > 0:
        verdict = f"外資最近偏**買方**（近 5 天{_fmt_lots(f5)}，近 20 天{_fmt_lots(f20)}）。"
    elif f5 < 0 and f20 < 0:
        verdict = f"外資最近偏**賣方**（近 5 天{_fmt_lots(f5)}，近 20 天{_fmt_lots(f20)}）。"
    elif f5 > 0 and f20 <= 0:
        verdict = f"外資近幾天合計為**買超**（近 5 天{_fmt_lots(f5)}），但看近一個月累計仍是{_fmt_lots(f20)}。"
    elif f5 < 0 and f20 >= 0:
        verdict = f"外資近幾天合計為**賣超**（近 5 天{_fmt_lots(f5)}），但看近一個月累計還是{_fmt_lots(f20)}。"
    else:
        verdict = f"外資近 5 個交易日合計持平，近 20 個交易日{_fmt_lots(f20)}。"

    L += [
        "",
        f"### 一句結論",
        f"{verdict}",
        "",
        f"### 三大法人詳細張數（資料截至 `{chips['latest_date']}`）",
        f"- **外資**：最近 1 天 **{_fmt_lots(chips['foreign_1d'])}** ｜ 近 {chips['n5']} 天 **{_fmt_lots(chips['foreign_5d'])}** ｜ 近 {chips['n20']} 天 **{_fmt_lots(chips['foreign_20d'])}**",
        (f"- **外資連續天數**：最近 20 日內連續 {chips['foreign_streak_days']} 個交易日{chips['foreign_streak_dir']}"
         if chips["foreign_streak_days"] else "- 最近一個交易日外資淨額為零。"),
        f"- **投信**：近 5 天 {_fmt_lots(chips['trust_5d'])} ｜ 近 20 天 {_fmt_lots(chips['trust_20d'])}",
        f"- **自營商**：近 5 天 {_fmt_lots(chips['dealer_5d'])} ｜ 近 20 天 {_fmt_lots(chips['dealer_20d'])}",
    ]
    if chips.get("big400_pct") is not None:
        diff_txt = f"（較上週 {chips['big400_diff_pp']:+.2f} 個百分點）" if chips.get("big400_diff_pp") is not None else ""
        L.append(f"- **集保 400 張以上大戶持股比例**（`{chips['tdcc_date']}`）：`{chips['big400_pct']:.2f}%`{diff_txt}")

    L += ["", AUNT_DISCLAIMER]
    return "\n".join(L)


# 2026-12-26 核對台積電普通股公告。日期依序為除息日與發放日，不能相互推估。
ISSUER_DIVIDENDS = (
    ("2330", "2026-12-10", "7", "2027-01-07", "https://investor.tsmc.com/chinese/dividends"),
    ("2330", "2027-03-11", "9", "2027-04-08", "https://investor.tsmc.com/english/dividends/3q26"),
)


def _historical_etf(store, query, cutoff, today):
    """只供配息查詢以完整代號核對舊公告，不把舊代號放回現行交易名冊。"""
    code = unicodedata.normalize("NFKC", str(query or "")).strip().upper()
    if not re.fullmatch(r"00[A-Z0-9]{2,4}", code):
        return None
    matches = store.db.execute(
        "SELECT DISTINCT event_type,name FROM corporate_events WHERE code=? "
        "AND event_type IN ('etf_pay','otc_etf_pay') AND event_date>=? AND event_date<?",
        (code, cutoff, today)).fetchall()
    if len(matches) != 1:
        return None
    kind, name = matches[0]
    return dict(code=code, name=name or "公告未列簡稱", market="otc" if kind == "otc_etf_pay" else "sii")


def aunt_dividend_info(store: Store | _PublicOnlyStore, query: str) -> str:
    """按期列出除息日、金額和公告發放日，不推算個人入帳時間。"""
    fresh = check_db_freshness(store)
    if fresh["is_empty"]:
        return "\n".join([f"## 無法查詢配息：{query}", "", *_freshness_banner(fresh), "", AUNT_DISCLAIMER])

    today_iso = fresh["today"]
    cutoff = (dt.date.fromisoformat(today_iso) - dt.timedelta(days=730)).isoformat()
    res = resolve_stock_query(store, query)
    historical = not res.get("found")
    if historical:
        match = _historical_etf(store, query, cutoff, today_iso)
        if not match:
            return _format_not_found(res, fresh)
        res = match
    warning = None if historical else _lag_warning(store, res, fresh)
    audited = _dividend_audit(store, res, fresh["latest_quote_date"])
    if warning and (res.get("match_type") == "delisted" or not audited):
        return warning.replace(AUNT_DISCLAIMER, "歷史配息也未核實，不能據此判斷沒有配息。\n" + AUNT_DISCLAIMER)

    code, name = res["code"], res["name"]
    etf = is_etf_code(code, name)
    if audited is False:
        return "\n".join([f"{code} {name}", *_freshness_banner(fresh), _uncertain("配息紀錄"), AUNT_DISCLAIMER])
    # 公司已公告，但交易所短期預告尚未列出的普通股事件。交易所後續公布的金額優先。
    events = {}
    amounts = {}
    payments = {}
    for stock, ex, cash, paid, source in ISSUER_DIVIDENDS:
        if code == stock:
            events[ex] = f"現金股利 {cash} 元（[公司公告]({source})）"
            payments[ex] = paid
    rows = store.db.execute(
        "SELECT event_date,title,extra FROM corporate_events "
        "WHERE code=? AND event_type='ex_dividend' AND event_date>=? "
        "ORDER BY (title IN ('證交所除息結果','櫃買中心除息結果')) ASC", (code, cutoff))
    for row in rows:
        try:
            info = json.loads(row["extra"] or "{}")
            amount = float(info.get("cash_dividend") or 0)
        except (TypeError, ValueError, AttributeError):
            continue
        if info.get("mixed") and not amount:
            events[row["event_date"]] = "同日除權息，" + _uncertain("現金與配股明細")
            continue
        if "cash_dividend" in info and info["cash_dividend"] is None:
            events[row["event_date"]] = _uncertain("現金股利")
            continue
        if 0 < amount < 1e6:
            amounts[row["event_date"]] = amount
            unit = "每單位配息" if etf else "每股現金股利"
            events[row["event_date"]] = f"{unit} {amount:.8f}".rstrip("0").rstrip(".") + " 元"
            if info.get("mixed"):
                shares = info["stock_per_1000"]
                number = f"{shares:.8f}".rstrip("0").rstrip(".")
                events[row["event_date"]] += f"；同日除權，股票股利每千股配 {number} 股"
            elif not etf and row["title"] in ("證交所除息結果", "櫃買中心除息結果"):
                events[row["event_date"]] += "（該筆僅除息，沒有同日配股）"
        elif "（息）" in row["title"]:
            events.setdefault(row["event_date"], "現金金額待確認")
    if etf:
        pay_kind = "otc_etf_pay" if res["market"] == "otc" else "etf_pay"
        for ex, paid, extra in store.db.execute(
                "SELECT event_date,detail,extra FROM corporate_events WHERE code=? AND event_type=? "
                "AND event_date>=?", (code, pay_kind, cutoff)):
            cash = json.loads(extra)["cash"]
            if historical and ex >= today_iso:
                continue
            if ex in amounts and cash is not None and amounts[ex] != cash:
                continue
            # 只有預告日期時不推算金額，也不把未獲日報確認的舊預告算成已配息。
            if cash is None:
                if ex < today_iso and ex not in amounts:
                    continue
                events.setdefault(ex, "每單位配息金額待確認")
            else:
                amount_text = f"{cash:.8f}".rstrip("0").rstrip(".")
                events[ex] = f"每單位配息 {amount_text} 元"
            payments[ex] = paid
    if historical:
        lines = [f"## {code} {name} 歷史配息公告",
                 "現行名冊未列這個代號，以下僅列歷史公告，無法確認目前交易狀態。"]
        for ex, paid in sorted(payments.items(), reverse=True):
            note = "（未核實除息結果）" if ex not in amounts else ""
            lines.append(f"- {ex} 除息，{events[ex]}，公告發放日 {paid}{note}")
        if not payments:
            lines.append("公告與除息結果未能核對，發放日待確認。")
        return "\n".join([*lines, "實際入帳時間依銀行或券商作業。", *_freshness_banner(fresh), AUNT_DISCLAIMER])
    upcoming = sorted(day for day in events if day >= today_iso)
    recent_past = sorted((day for day in events if cutoff <= day < today_iso), reverse=True)

    per_rows = store.series("per", code, 3)
    latest_yield = per_rows[-1].get("yield") if per_rows else None

    L = [f"## {code} {name} 配息與除息查詢", ""]
    if etf and events:
        # 先答已除息、尚待發放的期別，再列下一期與歷史紀錄。
        latest = recent_past[0] if recent_past else None
        focus = latest if latest and payments.get(latest, "") >= today_iso else (upcoming or recent_past)[0]
        if focus in payments:
            paid = payments[focus]
            same = "是同一天" if focus == paid else "不同天"
            L.append(f"除息日和發放日{same}。{focus} 除息，{events[focus]}，公告發放日 **{paid}**。"
                     "實際入帳時間依銀行或券商作業。")
    if warning:
        L[:0] = [*warning.splitlines()[:2], "行情落後不代表沒有配息，以下分開列已核對的紀錄。"]
    L.extend(_freshness_banner(fresh))
    L.append(_stock_dates(store, code, fresh))
    L += ["", "### 1. 下一次除息日（已公告預告）"]
    if upcoming:
        for day in upcoming:
            L.append(f"- 除息日 **{day}**，{events[day]}")
    else:
        L.append("- 目前資料未列下一期除息預告。")

    L += ["", "### 2. 現金股利發放日"]
    pending = [(ex, paid) for ex, paid in payments.items() if paid >= today_iso or ex in recent_past[:1]]
    for ex, paid in sorted(pending):
        L.append(f"- {ex} 除息，公告發放日 **{paid}**，實際入帳時間依銀行或券商作業。")
    missing = [day for day in upcoming + recent_past[:1] if day not in payments]
    if missing or not events:
        periods = "、".join(missing) + " 除息的" if missing else ""
        L.append(f"- **這個我查不到**：{periods}發放日未核實，無法由除息日推算。")
    if etf:
        if missing or not events:
            L.append("- **去哪裡查最準**：請查發行投信官網的配息公告，或券商 App 的股利通知。")
    else:
        L.append("- **去哪裡查最準**：請打開您的**券商 App 股利通知**，或上台灣證交所**公開資訊觀測站（https://mops.twse.com.tw）**搜尋代號查「除權息公告／現金股利發放日」。")

    L += ["", "### 3. 最近查得到的歷史除息紀錄（供參考往年月份）"]
    current = [day for day in recent_past if day[:4] == today_iso[:4]]
    if current and audited:
        L.append(f"- {today_iso[:4]} 年歷史紀錄查到 {len(current)} 次除息，按除息日計算。")
    for day in recent_past:
        payment = f"，公告發放日 {payments[day]}" if etf and day in payments else ""
        L.append(f"- {day} 除息，{events[day]}{payment}")
    if not audited:
        L.append("- 歷史除息日報尚未核對完整，不能據此判斷沒有配息。")
    elif not recent_past:
        L.append("- 近兩年已核對的資料沒有現金除息紀錄，不能據此判定以後是否配息。")

    if not etf:
        rights = store.db.execute(
            "SELECT event_date,extra FROM corporate_events WHERE code=? AND event_type='ex_right' "
            "AND event_date>=? AND event_date<? ORDER BY event_date DESC", (code, cutoff, today_iso))
        separate = False
        for day, extra in rights:
            shares = json.loads(extra)["stock_per_1000"]
            detail = (f"每千股無償配 {shares:.8f}".rstrip("0").rstrip(".") + " 股"
                      if shares else "配股細節請查公告")
            L.append(f"- {day} 單獨除權，{detail}，不計入現金。")
            separate |= day[:4] == today_iso[:4]
        if current and not separate and audited:
            L.append(f"- {today_iso[:4]} 年已核對的資料未見另外一天單獨除權。")

    if warning:
        L.append("行情落後，沒檢查目前殖利率。")
    if not warning and not etf and recent_past and recent_past[0] in amounts:
        price = store.db.execute("SELECT close FROM market_quotes WHERE code=? AND date=? AND close>0",
                                 (code, fresh["latest_quote_date"])).fetchone()[0]
        cash = amounts[recent_past[0]]
        L.append(f"- 最近這一筆現金股利占收盤價 {price:g} 元的 {cash / price:.2%}（單次，未年化）。")
    if not warning and latest_yield is not None and float(latest_yield) > 0:
        L += ["", f"- **資料庫交易所殖利率（可能含股票股利）**：`{float(latest_yield):.2f}%`（以歷史配息推算，不代表未來一定領一樣多）"]

    L += ["", AUNT_DISCLAIMER]
    return "\n".join(L)


def aunt_market_weather(store: Store | _PublicOnlyStore) -> str:
    """白話版大盤天氣：空庫或天數不足直接誠實說明，絕不誤報「穩健多頭」。"""
    fresh = check_db_freshness(store)
    taiex_cnt = 0
    try:
        taiex_cnt = int(store.db.execute("SELECT COUNT(*) FROM taiex").fetchone()[0])
    except sqlite3.Error:
        taiex_cnt = 0

    if fresh["is_empty"] or taiex_cnt < 20:
        L = [
            "## 台股大盤目前狀況（資料不足）",
            "",
            *(_freshness_banner(fresh)),
            "",
            f"**結果**：目前本機大盤指數資料只有 `{taiex_cnt}` 個交易日（至少需要 20 個交易日），**無法判斷現在大盤是多頭還是空頭**。",
            "- 請等資料補齊後再查詢。",
            "",
            AUNT_DISCLAIMER,
        ]
        return "\n".join(L)

    from .regime import compute_regime_snapshot

    snap = compute_regime_snapshot(store, save=False, public_only=True)
    ov = snap.get("synthesis") or {}
    dims = snap.get("dimensions") or {}
    d1 = dims.get("1_macro") or {}
    d2 = dims.get("2_breadth_regime") or {}
    d3 = dims.get("3_leverage_sentiment") or {}

    stress = ov.get("stress_score")
    if stress is None:
        weather = "無法判定"
    elif stress >= 65:
        weather = "⛈️ 風暴警戒（市場震盪劇烈、風險偏高）"
    elif stress >= 45:
        weather = "🌧️ 陰雨偏震（大盤明顯回檔修正、波動較大）"
    elif stress >= 30:
        weather = "⛅ 多雲微震（市場有震盪、留意追高風險）"
    else:
        weather = "☀️ 相對平穩（市場氣氛較正向）"

    taiex_info = d2.get("taiex") or {}
    ndc = d1.get("ndc") or {}
    rates = d1.get("rates") or {}
    vix_info = d3.get("vix") or {}

    L = [
        "## 台股大盤白話天氣報告",
        "",
        *(_freshness_banner(fresh)),
        "",
        f"### 一句結論",
        f"- **目前大盤天氣**：**{weather}**（風險壓力分數 `{stress if stress is not None else '無資料'}` / 100，分數越高代表市場越緊張）",
        "",
        "### 重點數字（全部來自本機公開資料）",
    ]
    if taiex_info.get("last_close") is not None:
        dd = taiex_info.get("drawdown_pct")
        dd_s = f"（離近一年高點已回檔 `{dd:+.1f}%`）" if dd is not None else ""
        L.append(f"- **加權指數**（`{taiex_info.get('last_date') or fresh.get('latest_taiex_date')}`）：收 **{taiex_info['last_close']:,.2f}** 點{dd_s}")
    if ndc.get("light"):
        L.append(f"- **台灣景氣燈號**（國發會 `{ndc.get('ym')}`）：**{ndc['light']}**（`{ndc.get('score')}` 分）")
    if rates.get("us10y_pct") is not None:
        L.append(f"- **美國 10 年期公債利率**（`{rates.get('date')}`）：`{rates['us10y_pct']:.2f}%`（利率越高，對高本益比科技股估值壓力越大）")
    if vix_info.get("close") is not None:
        L.append(f"- **美股恐慌指數 VIX**（{vix_info.get('date') or '日期未提供'}）：`{vix_info['close']:.2f}`（一般超過 25 代表市場明顯恐慌）")

    reasons = ov.get("reasons") or []
    if reasons:
        L += ["", "### 目前盤面為什麼是這個狀態"]
        for r in reasons[:4]:
            L.append(f"- {r.split('（實體獲利尚未轉入衰退）')[0]}")

    L += ["", AUNT_DISCLAIMER]
    return "\n".join(L)


def aunt_compare_stocks(store: Store | _PublicOnlyStore, query_a: str, query_b: str) -> str:
    """白話雙股比較：兩檔皆個股走基本面＋籌碼對照；任一檔為 ETF 走 ETF 價格／漲跌幅／外資對照。"""
    fresh = check_db_freshness(store)
    if fresh["is_empty"]:
        return "\n".join([f"## 無法比較：{query_a} vs {query_b}", "", *_freshness_banner(fresh), "", AUNT_DISCLAIMER])

    ra = resolve_stock_query(store, query_a)
    if not ra.get("found"):
        return _format_not_found(ra, fresh)
    rb = resolve_stock_query(store, query_b)
    if not rb.get("found"):
        return _format_not_found(rb, fresh)

    ca, na = ra["code"], ra["name"]
    cb, nb = rb["code"], rb["name"]
    for res in (ra, rb):
        if warning := _lag_warning(store, res, fresh):
            return warning
    etf_mode = is_etf_code(ca, na) or is_etf_code(cb, nb)

    def _stats(code: str) -> dict[str, Any]:
        px = store.adjusted_prices(code, 260, include_crash_prices=False, public_quotes_only=True)
        close = float(px[-1]["close"]) if px else None
        r20, r60 = _market_returns(store, px, code)
        chips = _compute_chip_summary(store, code)
        per = store.series("per", code, 3)
        lp = per[-1] if per else {}
        rev = store.series("revenue", code, 1)
        lr = rev[-1] if rev else {}
        return {
            "close": close,
            "date": px[-1]["date"] if px else None,
            "r20": r20,
            "r60": r60,
            "guard": chips.get("guard"),
            "f5": chips.get("foreign_5d") if chips.get("n5") == 5 else None,
            "f20": chips.get("foreign_20d") if chips.get("n20") == 20 else None,
            "pe": lp.get("pe"),
            "yield": lp.get("yield"),
            "yoy": lr.get("yoy"),
            "cum_yoy": lr.get("cum_yoy"),
        }

    def _fpct(v: Any, *, signed: bool = True, default: str = "資料不足") -> str:
        if v is None:
            return default
        fv = float(v)
        return f"{fv:+.2f}%" if signed else f"{fv:.1f}%"

    def _fyld(v: Any, default: str = "—") -> str:
        return f"{float(v):.2f}%" if v else default

    def _fpe(v: Any) -> str:
        return f"{float(v):.1f} 倍" if v else "—"

    sa, sb = _stats(ca), _stats(cb)
    L = [f"## 白話比較：{ca} {na} vs {cb} {nb}", ""]
    L.extend(_freshness_banner(fresh))

    L.extend(_stock_dates(store, c, fresh) for c in (ca, cb))
    L.append(f"外資近 5 個交易日：{na} {_fmt_lots(sa['f5'])}、{nb} {_fmt_lots(sb['f5'])}。")
    if sa["f5"] is not None and sb["f5"] is not None:
        L.append(f"兩者外資淨額相差 {abs(sa['f5'] - sb['f5']):,.3f} 張（用未取整數的股數換算）。")
    if sa["guard"] or sb["guard"]:
        L.append(_uncertain("三大法人合計"))
    cases = {c: _company_case(store, c) for c in (ca, cb)}
    if any(cases.values()):
        for code, name, stats in ((ca, na, sa), (cb, nb, sb)):
            L.append(f"- {code} {name} 收盤 {stats['close']} 元（{stats['date']}）")
            fin = store.series("fin_market", code, 1)
            if fin and fin[-1].get("eps_ytd") is not None:
                L.append(f"  {fin[-1]['date']} 累計每股盈餘 {fin[-1]['eps_ytd']:.2f} 元")
            if stats["f20"] is not None:
                L.append(f"  外資近 20 個交易日{_fmt_lots(stats['f20'])}")
        if etf_mode:
            L.append(ETF_REVENUE)
        L.extend(dict.fromkeys(_financial_metrics(store.series("fin_market", c, 1))
                               for c, case in cases.items() if case == "financial"))
        L.append("業務型態或獲利狀況不同，這裡只列各自公布的數字。")
        return "\n".join([*L, AUNT_DISCLAIMER])
    if etf_mode:
        L.append(f"- **提醒**：{ETF_REVENUE}ETF 也不能拿一般公司的毛利率、本益比去硬比。")
        L += [
            "",
            f"| 比較項目 | {ca} {na} | {cb} {nb} |",
            "| :--- | ---: | ---: |",
            f"| 各自最近收盤價 | {sa['close'] if sa['close'] is not None else '—'} 元 | {sb['close'] if sb['close'] is not None else '—'} 元 |",
            f"| 近 20 個交易日含息漲跌 | {_fpct(sa['r20'])} | {_fpct(sb['r20'])} |",
            f"| 近 60 個交易日含息漲跌 | {_fpct(sa['r60'])} | {_fpct(sb['r60'])} |",
            f"| 外資近 20 天買賣 | {_fmt_lots(sa['f20'])} | {_fmt_lots(sb['f20'])} |",
            f"| 交易所殖利率（可能含股票股利） | {_fyld(sa['yield'], '以投信公告為準')} | {_fyld(sb['yield'], '以投信公告為準')} |",
            "",
            "- 含息按現金不再投入計算。缺基期收盤、權息未核實或股數變動時不計算。",
            "- ETF 請先核對追蹤標的、計價幣別與配息政策，各基金承擔的風險可能不同。",
        ]
    else:
        from .fundamentals import compute_stock_fundamental_profile

        pa = compute_stock_fundamental_profile(store, ca)
        pb = compute_stock_fundamental_profile(store, cb)
        la = (pa.get("fundamental_metrics") or {}) if isinstance(pa, dict) else {}
        lb = (pb.get("fundamental_metrics") or {}) if isinstance(pb, dict) else {}
        L += [
            "",
            f"| 比較項目 | {ca} {na} | {cb} {nb} |",
            "| :--- | ---: | ---: |",
            f"| 各自最近收盤價 | {sa['close'] if sa['close'] is not None else '—'} 元 | {sb['close'] if sb['close'] is not None else '—'} 元 |",
            f"| 本益比（需搭配產業與獲利週期解讀） | {_fpe(sa['pe'])} | {_fpe(sb['pe'])} |",
            f"| 交易所殖利率（可能含股票股利） | {_fyld(sa['yield'])} | {_fyld(sb['yield'])} |",
            f"| 各自最近單月營收年增 | {_fpct(sa['yoy'])} | {_fpct(sb['yoy'])} |",
            f"| 各自最近一期累計營收年增 | {_fpct(sa['cum_yoy'])} | {_fpct(sb['cum_yoy'])} |",
            f"| 單季毛利率（賺錢空間） | {_fpct(la.get('gross_margin_q'), signed=False)} | {_fpct(lb.get('gross_margin_q'), signed=False)} |",
            f"| 近四季股東報酬率 ROE | {_fpct(la.get('roe_ttm_pct'), signed=False)} | {_fpct(lb.get('roe_ttm_pct'), signed=False)} |",
            f"| 外資近 20 天動向 | {_fmt_lots(sa['f20'])} | {_fmt_lots(sb['f20'])} |",
        ]

    L += ["", AUNT_DISCLAIMER]
    return "\n".join(L)


def _taipei_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).replace(tzinfo=None)


def aunt_realtime_price(store: Store | _PublicOnlyStore, query: str) -> str:
    """查詢即時／最新官方收盤價（接受中文股名或代號）。"""
    fresh = check_db_freshness(store)
    res = resolve_stock_query(store, query)
    if not res.get("found"):
        return _format_not_found(res, fresh)
    if warning := _lag_warning(store, res, fresh):
        return warning

    code, name = res["code"], res["name"]
    from realtime_quote_provider import RealtimeQuoteProvider

    now = _taipei_now()
    lines = [f"## {code} {name} 股價", "", *_freshness_banner(fresh)]
    quote = None
    if now.weekday() < 5 and now.time() >= dt.time(9):
        quote = RealtimeQuoteProvider()._fetch_twse_tpex_mis(code, trade_only=True)
    if quote:
        when = dt.datetime.fromisoformat(quote["trade_time"])
        if when.date() != now.date() or when > now or when.time() < dt.time(9):
            quote = None
    if quote:
        lines += [
            f"- 官方最新成交價 {quote['current_price']} 元（成交時間 {quote['trade_time']}）",
            f"- 漲跌 {quote['change']:+.2f} 元（{quote['change_pct']:+.2f}%）",
        ]
    else:
        lines.append("- 目前沒有成交資料可供即時報價，以下列最近收盤。")
        row = store.db.execute(
            "SELECT date, close FROM market_quotes WHERE code=? AND close>0 AND date<=? ORDER BY date DESC LIMIT 1",
            (code, now.date().isoformat()),
        ).fetchone()
        if row and fresh.get("latest_quote_date") and row["date"] < fresh["latest_quote_date"]:
            lines.append("- 這檔股票的收盤資料落後全市場。")
        fact = _quote_fact(store, code, row["date"]) if row else None
        if fact and re.fullmatch(r"[+-]?\d+(?:\.\d+)?", fact) and row["close"] > float(fact):
            delta = float(fact)
            lines.append(f"- 依官方價差換算漲跌 {delta:+.2f} 元（{100 * delta / (row['close'] - delta):+.2f}%）")
        else:
            lines.append("- 缺少官方漲跌價差，沒檢查當日漲跌幅。")
        lines.append(f"- 最近可查交易日收盤價 {row['close']} 元（{row['date']}）" if row else "- 查不到最近收盤價。")
    return "\n".join([*lines, "", AUNT_DISCLAIMER])


def aunt_check_data_status(store: Store | _PublicOnlyStore) -> str:
    fresh = check_db_freshness(store)
    L = ["## 本機台股資料庫狀態檢查", ""]
    L.extend(_freshness_banner(fresh))
    L.append(f"- **已收錄台股清單**：`{fresh['names_count']:,}` 筆 ｜ **全市場日行情筆數**：`{fresh['market_quotes_count']:,}` 筆")
    upd = fresh.get("last_update_status")
    if upd:
        st_txt = "成功" if upd.get("ok") else "失敗"
        if upd.get("market_closed"):
            st_txt = "休市，沿用最近交易日資料"
        if upd.get("error") == "PUBLISHING":
            st_txt = "尚未確認發布完成"
        result = upd.get("reconciliation") or {}
        if result.get("pending"):
            st_txt = "部分資料待核對"
            L.append(_uncertain("尚未核對的資料"))
        if otc := result.get("otc_changes"):
            L.append(f"- 上櫃法人逐日核對 {len(otc)} 個交易日，對照來源庫更新 {sum(otc.values())} 筆。")
        audit = result.get("t86_changes") or {}
        if audit:
            L.append(f"- 上市法人逐日核對 {len(audit)} 個交易日，對照來源庫更新 {sum(audit.values())} 筆。")
        L.append(f"- **上次更新紀錄**：{st_txt}（時間 `{upd.get('finished_at') or upd.get('started_at') or '—'}`）")
    else:
        L.append("- **上次自動更新紀錄**：尚未執行過自動更新（目前使用預先打包的精簡公開資料庫）。")
    L += ["", AUNT_DISCLAIMER]
    return "\n".join(L)


def export_public_slim_db(src_db: Path | str, dst_db: Path | str, *, months_daily: int = 15, years_fin: int = 4,
                          include_per: bool = True) -> dict[str, Any]:
    """從正式 market.db（唯讀開啟）匯出阿姨版純公開精簡資料庫。

    嚴格排除：ua_consensus_history（優分析私有）、prices（個人持股日 K）、
    br_daily／br_top／br_sum（券商分點）、crash_prices／factor_prices（長期回測大表）。
    """
    src_p = Path(src_db)
    dst_p = Path(dst_db)
    if dst_p.resolve() in (Path(src_db).resolve(), DEFAULT_DB.resolve()):
        raise ValueError("公開庫不可指向來源或正式庫")
    dst_p.parent.mkdir(parents=True, exist_ok=True)
    if dst_p.exists():
        raise FileExistsError(f"目標檔案已存在，請指定新的輸出路徑：{dst_p}")

    today = dt.date.today()
    cut_daily = (today - dt.timedelta(days=months_daily * 31)).isoformat()
    cut_rev = (today - dt.timedelta(days=years_fin * 366)).strftime("%Y-%m")
    cut_fin_year = str(today.year - years_fin)

    src = sqlite3.connect(src_p.resolve().as_uri() + "?mode=ro", uri=True)
    dst = sqlite3.connect(str(dst_p))
    counts: dict[str, int] = {}
    try:
        src.execute("BEGIN")  # 全部表來自同一份唯讀快照
        for (sql,) in src.execute("SELECT sql FROM sqlite_master WHERE type IN ('table','index') AND sql IS NOT NULL"):
            dst.execute(sql)
        dst.commit()

        rules = {
            "names": ("SELECT * FROM names", ()),
            "taiex": ("SELECT * FROM taiex WHERE date >= ?", ("2020-01-01",)),
            "tpex_index": ("SELECT * FROM tpex_index", ()),
            "market_stats": ("SELECT * FROM market_stats", ()),
            "macro_ndc": ("SELECT * FROM macro_ndc", ()),
            "corporate_events": ("SELECT * FROM corporate_events", ()),
            "insider_pledge": ("SELECT * FROM insider_pledge", ()),
            "tdcc": ("SELECT * FROM tdcc", ()),
            "sbl": ("SELECT * FROM sbl", ()),
            "crash_adj": ("SELECT * FROM crash_adj WHERE date >= ?", ("2024-01-01",)),
            "us_sec_facts": ("SELECT * FROM us_sec_facts", ()),
            "us_sec_segments": ("SELECT * FROM us_sec_segments", ()),
            "trading_calendar": ("SELECT * FROM trading_calendar WHERE date >= ?", ("2024-01-01",)),
            "trading_calendar_months": ("SELECT * FROM trading_calendar_months WHERE ym >= ?", ("2024-01",)),
            "fin_market": ("SELECT * FROM fin_market WHERE date >= ?", (f"{cut_fin_year}Q1",)),
            "fin_filing_dates": ("SELECT * FROM fin_filing_dates WHERE date >= ?", (f"{cut_fin_year}Q1",)),
            "revenue": ("SELECT * FROM revenue WHERE date >= ?", (cut_rev,)),
            "market_quotes": ("SELECT * FROM market_quotes WHERE date >= ?", (cut_daily,)),
            "insti": ("SELECT * FROM insti WHERE date >= ?", (cut_daily,)),
            "margin": ("SELECT * FROM margin WHERE date >= ?", (cut_daily,)),
            "fetch_log": ("SELECT * FROM fetch_log WHERE market IN ('sii','otc') AND "
                          "((kind='mquotes' AND date>=?) OR (kind='per*' AND date>=?))",
                          (cut_daily, str(today.year - 5))),
        }
        if include_per:
            # 離線匯出只收全市場報表。排程另從交易所整張月末表重建，避免個人補抓覆寫全市場列。
            rules["per"] = ("""
                WITH reports AS (
                    SELECT *, CASE WHEN src GLOB '*/BWIBBU_d[?]*' THEN 'sii' ELSE 'otc' END AS market
                    FROM per WHERE src GLOB 'https://www.twse.com.tw/rwd/zh/afterTrading/BWIBBU_d[?]*'
                    OR src GLOB 'https://www.tpex.org.tw/www/zh-tw/afterTrading/peQryDate[?]*'
                )
                SELECT code,date,pe,pb,yield,'market_monthly' FROM reports
                WHERE (market,date) IN (SELECT market,max(date) FROM reports GROUP BY market,substr(date,1,7))
            """, ())
        existing = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        dst.execute("PRAGMA synchronous = OFF")
        dst.execute("PRAGMA journal_mode = MEMORY")
        for tbl, (q, params) in rules.items():
            if tbl not in existing:
                continue
            rows = src.execute(q, params).fetchall()
            if rows:
                qs = ",".join("?" * len(rows[0]))
                dst.executemany(f'INSERT OR REPLACE INTO "{tbl}" VALUES ({qs})', rows)
            counts[tbl] = len(rows)
        dst.commit()
        dst.execute("PRAGMA journal_mode = WAL")
        dst.execute("VACUUM")
    finally:
        dst.close()
        src.close()

    return {
        "ok": True,
        "output_path": str(dst_p),
        "size_mb": round(dst_p.stat().st_size / 1024 / 1024, 2),
        "tables": counts,
    }


def run_aunt_daily_update(
    *,
    days: int = 5,
    status_path: Path | None = None,
    log_path: Path | None = None,
) -> int:
    """阿姨版盤後純公開更新：只抓公開資料（不碰持股、不發佈、不推播），並記錄成敗狀態供下次提問顯示。"""
    st_path = status_path or DEFAULT_PUBLIC_DB.with_name("aunt_update_status.json")
    lg_path = log_path or (PRIVATE / "data" / "aunt_update.log")
    st_path.parent.mkdir(parents=True, exist_ok=True)
    started = dt.datetime.now().isoformat(timespec="seconds")
    logs: list[str] = [f"=== 阿姨版盤後更新開始 {started} ==="]

    def _log(msg: Any) -> None:
        line = str(msg)
        logs.append(line)
        print(line)

    ok = True
    err_msg = ""
    last_td = None
    try:
        from . import update as upd_mod

        if DEFAULT_PUBLIC_DB.resolve() == DEFAULT_DB.resolve():
            raise ValueError("公開庫不可指向正式庫")
        public = Store(DEFAULT_PUBLIC_DB)
        try:
            res = upd_mod.run(days=days, months=1, market_only=True, include_research=True, log=_log, store=public)
        finally:
            public.db.close()
        last_td = res.get("last_trading_day")
        rs = res.get("research_sync") or {}
        sub_errs = rs.get("errors") or []
        if sub_errs:
            # 過濾非關鍵的 SEC 403（未設聯絡 Email 時預期行為）
            real_errs = [e for e in sub_errs if "403" not in str(e)]
            if real_errs:
                ok = False
                err_msg = "；".join(str(x)[:100] for x in real_errs[:3])
    except Exception as e:
        ok = False
        err_msg = f"{type(e).__name__}: {e}"
        _log(f"[ERROR] {err_msg}")

    finished = dt.datetime.now().isoformat(timespec="seconds")
    logs.append(f"=== 結束 {finished}（ok={ok}）===\n")
    try:
        with open(lg_path, "a", encoding="utf-8") as f:
            f.write("\n".join(logs) + "\n")
    except OSError:
        pass

    payload = {
        "ok": ok,
        "started_at": started,
        "finished_at": finished,
        "last_trading_day": last_td,
        "error": None if ok else "UPDATE_FAILED",
    }
    st_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if ok else 1


def rebuild_public_db_atomic(
    src_db: Path | str = DEFAULT_DB,
    dst_db: Path | str = DEFAULT_PUBLIC_DB,
    *,
    reconcile: bool = True,
    months_daily: int = 15,
    years_fin: int = 4,
    status_path: Path | None = None,
    wait_seconds: int = 0,
) -> dict[str, Any]:
    """排程必須對帳。離線匯出測試只能指定獨立目標。"""
    from contextlib import closing
    from tempfile import TemporaryDirectory
    from uuid import uuid4
    from .aunt_reconcile import reconcile_public

    src, dst = Path(src_db).resolve(), Path(dst_db).resolve()
    status = (status_path or dst.with_name("aunt_update_status.json")).resolve()
    if dst in (src, DEFAULT_DB.resolve()) or (not reconcile and dst == DEFAULT_PUBLIC_DB.resolve()):
        raise ValueError("公開庫路徑或模式不允許")
    if len({src, dst, status, dst.with_suffix(".previous.db")}) != 4 or status == DEFAULT_DB.resolve():
        raise ValueError("資料庫與狀態路徑不可重疊")
    dst.parent.mkdir(parents=True, exist_ok=True)
    status.parent.mkdir(parents=True, exist_ok=True)
    with gate.exclusive(dst), TemporaryDirectory(dir=dst.parent, ignore_cleanup_errors=True) as folder:
        tmp = Path(folder) / "next.db"
        staged = status.with_name(f".{status.name}.{uuid4().hex}.tmp")
        start = _taipei_now()
        previous = gate.previous_day(dst)
        record = dict(mode="rebuild_public_db", started_at=start.isoformat(timespec="seconds"),
                      ok=False, last_trading_day=previous, error="UPDATE_FAILED")
        try:
            if reconcile:
                run = gate.wait_upstream(src, start, wait_seconds)
            result = export_public_slim_db(src, tmp, months_daily=months_daily, years_fin=years_fin,
                                           include_per=not reconcile)
            with closing(sqlite3.connect(tmp)) as db:
                db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                db.execute("PRAGMA journal_mode=DELETE")
                day = db.execute("SELECT MAX(date) FROM market_quotes").fetchone()[0]
                if not day or (previous and day < previous):
                    raise ValueError("DATE_REGRESSION")
                if reconcile:
                    if day != start.date().isoformat():
                        raise ValueError("QUOTE_DATE")
                    gate.check_markets(db, day)
                    report = reconcile_public(db, dst.parent / "aunt_reconcile_cache", dst, verify_market=True)
                    gate.check_pending(report)
                    result["reconciliation"] = report
                    result["tables"]["per"] = db.execute("SELECT count(*) FROM per").fetchone()[0]
                if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise ValueError("INTEGRITY_FAILED")
                generation = uuid4().hex
                db.execute("INSERT OR REPLACE INTO fetch_log VALUES('aunt_publish','all',?,1,?)", (day, generation))
                db.commit()
            size = round(tmp.stat().st_size / 1024 / 1024, 2)
            result.update(output_path=str(dst), size_mb=size, latest_quote_date=day)
            success = dict(record, ok=True, error=None, last_trading_day=day, generation=generation,
                           finished_at=_taipei_now().isoformat(timespec="seconds"),
                           reconciliation=result.get("reconciliation"), size_mb=size)
            gate.stage_status(staged, success)
            if dst.exists():
                gate.save_previous(dst, Path(folder) / "previous.db")
            if reconcile and gate.wait_upstream(src, _taipei_now(), 0) != run:
                raise ValueError("UPSTREAM_CHANGED")
            # 換檔前先撤下舊成功狀態。若兩次更名間斷電，讀端只信任符合當前庫的發布識別碼。
            gate.write_status(status, dict(record, error="PUBLISHING", last_trading_day=None))
            gate.replace_file(tmp, dst)
            try:
                gate.replace_file(staged, status)
            except OSError:
                if previous:
                    gate.replace_file(dst.with_suffix(".previous.db"), dst)
                else:
                    gate.replace_file(dst, tmp)
                raise
            return result
        except Exception as exc:
            record.update(finished_at=_taipei_now().isoformat(timespec="seconds"),
                          last_trading_day=gate.previous_day(dst))
            if isinstance(exc, ValueError) and re.fullmatch("[A-Z_]+", str(exc).split(" ")[0]):
                record["error"] = str(exc).split(" ")[0]
            gate.write_status(status, record)
            raise
        finally:
            staged.unlink(missing_ok=True)


def dispatch_aunt_tool(tool_name: str, args: dict[str, Any], *, db_path: Path | str = DEFAULT_PUBLIC_DB) -> dict[str, Any]:
    """供 `aunt_server.js` 與 `aunt_http_mcp.py` 呼叫的純公開白名單工具分派器。"""
    raw_store = None
    try:
        raw_store, pub_store = open_public_store(db_path)
        out_text: str | None = None
        if tool_name == "aunt_find_stock":
            out_text = aunt_find_stock(pub_store, str(args.get("query") or ""))
        elif tool_name == "aunt_stock_check":
            items = parse_batch_queries(args.get("query"), args.get("queries"))
            if len(items) > 1:
                out_text = aunt_stock_check_batch(pub_store, items)
            else:
                out_text = aunt_stock_check(pub_store, items[0] if items else str(args.get("query") or ""))
        elif tool_name == "aunt_chips_check":
            out_text = aunt_chips_check(pub_store, str(args.get("query") or ""))
        elif tool_name == "aunt_dividend_info":
            out_text = aunt_dividend_info(pub_store, str(args.get("query") or ""))
        elif tool_name == "aunt_realtime_price":
            out_text = aunt_realtime_price(pub_store, str(args.get("query") or ""))
        elif tool_name == "aunt_market_weather":
            out_text = aunt_market_weather(pub_store)
        elif tool_name == "aunt_compare_stocks":
            out_text = aunt_compare_stocks(pub_store, str(args.get("stock_a") or ""), str(args.get("stock_b") or ""))
        elif tool_name == "aunt_check_data_status":
            out_text = aunt_check_data_status(pub_store)
        else:
            return {"error": f"阿姨版未開放此工具：{tool_name}"}
        return {"text": f"{out_text}\n\n{AUNT_ENTRY_REMINDER}"}
    except sqlite3.OperationalError:
        return {"error": "資料庫忙線或暫時無法使用（DB_BUSY），請稍後再試。"}
    except Exception:
        return {"error": "查詢失敗（QUERY_FAILED），請稍後再試。"}
    finally:
        if raw_store is not None:
            raw_store.db.close()


def _handle_mcp_stdin() -> int:
    raw = sys.stdin.read().strip()
    if not raw:
        print(json.dumps({"error": "Empty payload"}, ensure_ascii=False))
        return 1
    try:
        payload = json.loads(raw)
        tool_name = str(payload.get("tool") or "")
        args = payload.get("args") if isinstance(payload.get("args"), dict) else {}
    except Exception:
        print(json.dumps({"error": "JSON 解析失敗"}, ensure_ascii=False))
        return 1
    res = dispatch_aunt_tool(tool_name, args)
    print(json.dumps(res, ensure_ascii=False))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="UAnalyze 阿姨版白話工具、精簡公開庫匯出與每日更新入口")
    ap.add_argument("--mcp-stdin", action="store_true", help="由 aunt_server.js 呼叫的標準輸入分派模式")
    ap.add_argument("--daily-update", action="store_true", help="執行阿姨版每日盤後純公開更新並記錄狀態")
    ap.add_argument("--days", type=int, default=5, help="盤後更新回補交易日數（預設 5）")
    ap.add_argument("--export-slim", metavar="OUT_DB", help="從本機正式庫匯出零私有資料之精簡公開資料庫")
    ap.add_argument("--rebuild-public-db", action="store_true", help="原子重建阿姨版純公開副本 private/data/aunt_public.db（供每日盤後排程呼叫）")
    ap.add_argument("--dst-db", default=str(DEFAULT_PUBLIC_DB), help="原子重建目標資料庫路徑")
    ap.add_argument("--src-db", default=str(DEFAULT_DB), help="匯出精簡庫時的來源資料庫路徑")
    ap.add_argument("--check", metavar="QUERY", help="快速白話查詢單一股票（中文名或代號）")
    ap.add_argument("--status", action="store_true", help="檢查本機資料庫日期與上次更新狀態")
    a = ap.parse_args(argv)

    if a.mcp_stdin:
        return _handle_mcp_stdin()
    if a.daily_update:
        return run_aunt_daily_update(days=a.days)
    if a.rebuild_public_db:
        res = rebuild_public_db_atomic(a.src_db, a.dst_db, reconcile=True, wait_seconds=45 * 60)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if a.export_slim:
        res = export_public_slim_db(a.src_db, a.export_slim)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if a.status:
        raw_s, pub_s = open_public_store()
        try:
            print(aunt_check_data_status(pub_s))
        finally:
            raw_s.db.close()
        return 0
    if a.check:
        raw_s, pub_s = open_public_store()
        try:
            print(aunt_stock_check(pub_s, a.check))
        finally:
            raw_s.db.close()
        return 0
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
