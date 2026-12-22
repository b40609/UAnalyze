"""UAnalyze 6.0 v12 零金鑰全球高頻市場訊號引擎（衍生品尾端風險 × 籌碼 × 預測市場 × 65語系地緣圖譜）。

所有來源均為免費免金鑰官方／公開介面，採純 Python 標準庫實作、逐一容錯隔離，抓不到時沿用上次實測值並標 cached，從未抓到則不計分：
1. CBOE SKEW Index (`SKEW_History.csv`)：機構尾端崩盤避險定價
2. 台灣期交所 TAIFEX OpenAPI (`/v1/PutCallRatio`)：台指選擇權未平倉 Put/Call Ratio
3. 美國 CFTC COT Socrata API (`gpe5-46if` 金融期貨 TFF)：資產管理人與槓桿基金淨部位
4. Polymarket Gamma + Data API v2 (`gamma-api` / `data-api/v2/prices-history`)：真金白銀總經機率
   （嚴格避開已退役之 Data API v1 與 CLOB prices-history HTTP 410 端點，並處理巢狀 JSON 字串）
5. Kalshi v2 (`api.elections.kalshi.com/trade-api/v2/markets`)：美國 CFTC 監管預測市場
   （支援最新 `volume_24h_fp` / `open_interest_fp` 欄位與 Yes/No 買單價差換算）
6. GDELT Project 2.0 DOC API (`api.gdeltproject.org/api/v2/doc/doc`)：跨 65 種語言全球地緣與供應鏈聲量/情緒突波
   （內建 Content-Type 檢查以防範 GDELT HTTP 200 純文字錯誤陷阱，並遵守 5 秒限流節奏）
"""
from __future__ import annotations

MAX_RESPONSE_BYTES = 10 * 1024 * 1024

import csv
import datetime as dt
import io
import json
import math
import re
import statistics
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from . import snapshot_provenance as prov

PRIVATE_DATA_DIR = Path(__file__).resolve().parents[2] / "private" / "data"
GLOBAL_SIGNALS_FILE = PRIVATE_DATA_DIR / "global_signals_snapshot.json"

USER_AGENT = "UAnalyze/6.0 (+local-research)"

# 免費免金鑰官方端點常數
CBOE_SKEW_CSV_URL = "https://cdn.cboe.com/api/global/us_indices/daily_prices/SKEW_History.csv"
TAIFEX_PUT_CALL_URL = "https://openapi.taifex.com.tw/v1/PutCallRatio"
CFTC_TFF_API_URL = (
    "https://publicreporting.cftc.gov/resource/gpe5-46if.json"
    "?$limit=60&$order=report_date_as_yyyy_mm_dd%20DESC"
    "&$where=market_and_exchange_names%20like%20%27%25E-MINI%20S%26P%20500%25%27"
)
POLYMARKET_GAMMA_EVENTS_URL = (
    "https://gamma-api.polymarket.com/events?active=true&closed=false&limit=50&order=volume&ascending=false"
)
POLYMARKET_DATA_V2_HISTORY_URL = "https://data-api.polymarket.com/v2/prices-history"
# 指定 Fed 利率決議系列。原本的 /markets?status=open&limit=50 只會拿到任意 50 檔（2026-12-22 實測全是運動賽事）
KALSHI_V2_MARKETS_URL = (
    "https://api.elections.kalshi.com/trade-api/v2/events"
    "?series_ticker=KXFEDDECISION&status=open&with_nested_markets=true&limit=10"
)
GDELT_DOC_V2_URL = "https://api.gdeltproject.org/api/v2/doc/doc"

# 各區塊可接受的最大資料年齡（天）：CFTC 週二部位、週五公布，留連假緩衝。
MAX_AGE_DAYS: dict[str, int] = {
    "cboe_skew": 10, "taifex_put_call": 10, "cftc_cot": 18, "prediction_markets": 4, "gdelt_geo_supply": 5,
}

# 程式內建範例值：只供從未同步時顯示結構，status=baseline 一律不計分。
DEFAULT_GLOBAL_SIGNALS: dict[str, Any] = {
    "as_of_date": "2026-12-18",
    "source": "v12_baseline_only",
    "cboe_skew": {
        "latest": 134.5,
        "date": "2026-12-18",
        "zscore_60d": 0.25,
        "status": "baseline",
    },
    "taifex_put_call": {
        "date": "2026-12-18",
        "oi_ratio_pct": 108.4,
        "vol_ratio_pct": 102.1,
        "status": "baseline",
    },
    "cftc_cot": {
        "market": "E-MINI S&P 500",
        "date": "2026-12-15",
        "asset_mgr_net_pct_oi": 14.2,
        "lev_money_net_pct_oi": -6.8,
        "net_zscore": 0.35,
        "status": "baseline",
    },
    "prediction_markets": {
        "us_recession_prob": 0.22,
        "fed_cut_prob": 0.45,
        "tariff_escalation_prob": 0.38,
        "polymarket_markets_parsed": 0,
        "kalshi_markets_parsed": 0,
        "status": "baseline",
    },
    "gdelt_geo_supply": {
        "query": "semiconductor OR taiwan OR tariff OR shipping",
        "vol_latest": 0.85,
        "vol_zscore": 0.40,
        "tone_latest": -1.2,
        "status": "baseline",
    },
}


# ── 一、各來源確定性解析器（純函式，便於 100% 單元測試）─────────────────────

def parse_cboe_skew_csv(raw_bytes: bytes) -> dict[str, Any]:
    """解析 CBOE SKEW_History.csv（欄位 DATE,SKEW），回傳最新值與近 60 日 Z-Score。"""
    text = raw_bytes.decode("utf-8-sig", errors="replace")
    reader = csv.reader(io.StringIO(text))
    pts: list[tuple[str, float]] = []
    for row in reader:
        if len(row) < 2:
            continue
        d_raw = row[0].strip()
        v_raw = row[1].strip()
        if not d_raw or d_raw.upper() == "DATE":
            continue
        try:
            val = float(v_raw)
        except ValueError:
            continue
        # 支援 MM/DD/YYYY 或 YYYY-MM-DD
        if "/" in d_raw and len(d_raw.split("/")) == 3:
            mm, dd, yy = d_raw.split("/")
            if len(yy) == 4:
                try:
                    d_iso = f"{int(yy):04d}-{int(mm):02d}-{int(dd):02d}"
                except ValueError:
                    continue
            else:
                d_iso = d_raw[:10]
        else:
            d_iso = d_raw[:10]
        if math.isfinite(val) and val > 50.0:
            pts.append((d_iso, val))

    if not pts:
        return {"ok": False, "error": "CBOE SKEW CSV 無有效資料列"}

    pts.sort(key=lambda x: x[0])
    latest_date, latest_val = pts[-1]
    window = [v for _, v in pts[-60:]]
    zscore: float | None = None
    if len(window) >= 10:
        mean_v = statistics.mean(window)
        stdev_v = statistics.pstdev(window)
        if stdev_v > 1e-6:
            zscore = (latest_val - mean_v) / stdev_v

    return {
        "ok": True,
        "date": latest_date,
        "latest": round(latest_val, 2),
        "zscore_60d": round(zscore, 3) if zscore is not None else None,
        "sample_count": len(pts),
        "status": "live",
    }


def _to_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val) if math.isfinite(float(val)) else None
    s = str(val).strip().replace(",", "").replace("%", "")
    if not s or s in ("-", "N/A", "null", "None"):
        return None
    try:
        v = float(s)
        return v if math.isfinite(v) else None
    except ValueError:
        return None


def _norm_date(raw: str) -> str:
    s = str(raw or "").strip()
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    if "/" in s:
        parts = s.split("/")
        if len(parts) == 3 and len(parts[0]) == 4:
            try:
                return f"{int(parts[0]):04d}-{int(parts[1]):02d}-{int(parts[2]):02d}"
            except ValueError:
                return s[:10]
    return s[:10]


def parse_taifex_put_call_json(raw_bytes: bytes) -> dict[str, Any]:
    """解析台灣期交所 OpenAPI `/v1/PutCallRatio` JSON 陣列。"""
    try:
        data = json.loads(raw_bytes.decode("utf-8-sig", errors="replace"))
    except ValueError as e:
        return {"ok": False, "error": f"TAIFEX JSON 解析失敗：{e}"}

    if not isinstance(data, list) or not data:
        return {"ok": False, "error": "TAIFEX PutCallRatio 回傳為空陣列"}

    rows: list[tuple[str, float | None, float | None]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        d_iso = _norm_date(item.get("Date") or item.get("日期") or "")
        raw_oi = next((item[k] for k in ("PutCallOIRatio%", "PutCallOIRatio", "買賣權未平倉量比率%") if item.get(k) is not None), None)
        raw_vol = next((item[k] for k in ("PutCallVolumeRatio%", "PutCallVolumeRatio", "買賣權成交量比率%") if item.get(k) is not None), None)
        oi_ratio = _to_float(raw_oi)
        vol_ratio = _to_float(raw_vol)
        if d_iso and (oi_ratio is not None or vol_ratio is not None):
            rows.append((d_iso, oi_ratio, vol_ratio))

    if not rows:
        return {"ok": False, "error": "TAIFEX JSON 缺少有效的 Put/Call Ratio 欄位"}

    rows.sort(key=lambda x: x[0])
    d_latest, oi_latest, vol_latest = rows[-1]
    return {
        "ok": True,
        "date": d_latest,
        "oi_ratio_pct": round(oi_latest, 2) if oi_latest is not None else None,
        "vol_ratio_pct": round(vol_latest, 2) if vol_latest is not None else None,
        "sample_count": len(rows),
        "status": "live",
    }


def parse_cftc_cot_json(raw_bytes: bytes) -> dict[str, Any]:
    """解析 CFTC COT Socrata API（`gpe5-46if` TFF 金融期貨或 `72hh-3qpy` 商品期貨）。"""
    try:
        data = json.loads(raw_bytes.decode("utf-8-sig", errors="replace"))
    except ValueError as e:
        return {"ok": False, "error": f"CFTC COT JSON 解析失敗：{e}"}

    if not isinstance(data, list) or not data:
        return {"ok": False, "error": "CFTC COT 回傳為空"}

    series: list[tuple[str, str, float, float | None, float]] = []
    for row in data:
        if not isinstance(row, dict):
            continue
        d_iso = str(row.get("report_date_as_yyyy_mm_dd") or "")[:10]
        mkt = str(row.get("market_and_exchange_names") or "UNKNOWN").strip()
        oi = _to_float(row.get("open_interest_all"))
        if not d_iso or oi is None or oi <= 0:
            continue

        # 支援 TFF 金融期貨（asset_mgr / lev_money）與 Disaggregated（m_money）
        am_l = _to_float(row.get("asset_mgr_positions_long"))
        am_s = _to_float(row.get("asset_mgr_positions_short"))
        lm_l = _to_float(row.get("lev_money_positions_long"))
        lm_s = _to_float(row.get("lev_money_positions_short"))
        mm_l = _to_float(row.get("m_money_positions_long_all"))
        mm_s = _to_float(row.get("m_money_positions_short_all"))

        if am_l is not None and am_s is not None:
            am_net_pct = (am_l - am_s) / oi * 100.0
            lm_net_pct = ((lm_l - lm_s) / oi * 100.0) if (lm_l is not None and lm_s is not None) else None
            series.append((d_iso, mkt, am_net_pct, lm_net_pct, oi))
        elif mm_l is not None and mm_s is not None:
            mm_net_pct = (mm_l - mm_s) / oi * 100.0
            series.append((d_iso, mkt, mm_net_pct, None, oi))

    if not series:
        return {"ok": False, "error": "CFTC COT 缺少有效部位欄位"}

    # 查詢會同時回傳標準與 MICRO E-mini；兩者混成一條序列時，「最新一筆」與 Z 分數都沒有意義。
    # 只留最新一期未平倉量最大的那個合約。
    d_max = max(x[0] for x in series)
    mkt_latest = max((x for x in series if x[0] == d_max), key=lambda x: x[4])[1]
    series = sorted((x for x in series if x[1] == mkt_latest), key=lambda x: x[0])
    d_latest, _, am_latest, lm_latest, _ = series[-1]
    am_vals = [x[2] for x in series]
    zscore: float | None = None
    if len(am_vals) >= 6:
        stdev_v = statistics.pstdev(am_vals)
        if stdev_v > 1e-6:
            zscore = (am_latest - statistics.mean(am_vals)) / stdev_v

    return {
        "ok": True,
        "market": mkt_latest,
        "date": d_latest,
        "asset_mgr_net_pct_oi": round(am_latest, 2),
        "lev_money_net_pct_oi": round(lm_latest, 2) if lm_latest is not None else None,
        "net_zscore": round(zscore, 3) if zscore is not None else None,
        "sample_count": len(series),
        "status": "live",
    }


def _decode_nested_json_list(val: Any) -> list[Any]:
    """Polymarket Gamma API 的 outcomes / outcomePrices 常為巢狀 JSON 字串，安全解碼。"""
    if isinstance(val, list):
        return val
    if isinstance(val, str):
        s = val.strip()
        if s.startswith("["):
            try:
                parsed = json.loads(s)
                if isinstance(parsed, list):
                    return parsed
            except ValueError:
                return []
    return []


# ── 預測市場題目分類 ─────────────────────────────────────────────────────
# 只採「單次 FOMC 會議決議」的互斥選項（降息／不變／升息各檔），同方向各檔機率相加。
# 下列題型的機率不是「下次會議降息機率」，一律不採用：全年幾次、某日前是否、利率上下限門檻、連續三次決議組合、緊急降息。

_MONTH_NO = {m: i + 1 for i, m in enumerate((
    "january", "february", "march", "april", "may", "june",
    "july", "august", "september", "october", "november", "december"))}
_FED_RE = re.compile(r"\b(fed|fomc|federal reserve)\b", re.I)
_CUT_RE = re.compile(r"\b(cuts?|cutting|decreases?|lowers?|reduces?)\b", re.I)
_HIKE_RE = re.compile(r"\b(hikes?|hiking|increases?|raises?)\b", re.I)
_HOLD_RE = re.compile(r"\b(no change|unchanged|maintains?|holds?|pauses?)\b|(?<![\d.+>])0\s*bps?\b", re.I)
_NOT_SINGLE_MEETING_RE = re.compile(
    r"\bhow many\b|\bbefore\b|\bby\b(?!\s*[>+\d])|\bnext (two|three|four)\b|\bemergency\b"
    r"|\b(cut|hike|pause)-(cut|hike|pause)\b|\bupper bound\b|\b(above|below)\b"
    r"|\b(no|\d+)\b[^?]{0,12}\b(fed )?rate (cuts?|hikes?)\b", re.I)
_NEGATION_RE = re.compile(r"\b(not|won't|avoid|without)\b", re.I)
_OTHER_COUNTRY_RE = re.compile(
    r"\b(uk|britain|germany|france|italy|spain|canada|japan|china|korea|taiwan|india|brazil|mexico|russia|australia"
    r"|europe|european|eurozone|euro area|global|world)\b", re.I)
_US_RE = re.compile(r"\b(us|usa|united states|america)\b|\bu\.s\.", re.I)
_TARIFF_RE = re.compile(r"\b(tariffs?|trade war|export controls?)\b", re.I)
_TARIFF_UP_RE = re.compile(r"\b(impose[sd]?|imposing|raises?|increases?|hikes?|escalat\w+|new|higher|expand\w*|tighten\w*)\b", re.I)
_TARIFF_DOWN_RE = re.compile(
    r"\b(cuts?|lowers?|reduces?|removes?|repeals?|suspend\w*|pauses?|refund\w*|strikes? down|struck down|overturn\w*|ends?|exempt\w*|ease[sd]?|lift\w*)\b", re.I)


def classify_fed_decision(question: str, event_title: str = "", option: str = "") -> tuple[str, str] | None:
    """回傳（會議年月 YYYY-MM, cut／hold／hike）；不是單次會議決議或方向不明就回 None。

    方向只看題目與選項本身，不看事件標題（同一事件底下同時有降息、不變、升息）。
    """
    ctx = f"{event_title} {question}"
    if not _FED_RE.search(ctx) or not re.search(r"\bmeeting\b|\bfed(eral reserve)? decision\b", ctx, re.I):
        return None
    if _NOT_SINGLE_MEETING_RE.search(question) or _NEGATION_RE.search(question):
        return None
    m = re.search(r"\b(" + "|".join(_MONTH_NO) + r")\s+(20\d{2})\b", ctx, re.I)
    if not m:
        return None
    meeting = f"{m.group(2)}-{_MONTH_NO[m.group(1).lower()]:02d}"
    text = question if (_CUT_RE.search(question) or _HIKE_RE.search(question) or _HOLD_RE.search(question)) else option
    # 「Hike rates by 0bps」是 Kalshi 對「維持不變」的寫法，要先於升息判斷
    if _HOLD_RE.search(text):
        return meeting, "hold"
    is_cut, is_hike = bool(_CUT_RE.search(text)), bool(_HIKE_RE.search(text))
    if is_cut == is_hike:
        return None
    return meeting, "cut" if is_cut else "hike"


def classify_single_topic(question: str) -> str | None:
    """衰退（只收美國、排除否定題）與關稅升級（方向不明或降稅／撤銷題不收）。"""
    if _NEGATION_RE.search(question) or re.search(r"\bno\b", question, re.I):
        return None
    if re.search(r"\brecession\b", question, re.I):
        return None if (_OTHER_COUNTRY_RE.search(question) and not _US_RE.search(question)) else "us_recession_prob"
    if _TARIFF_RE.search(question) and _TARIFF_UP_RE.search(question) and not _TARIFF_DOWN_RE.search(question):
        return "tariff_escalation_prob"
    return None


def _aggregate_contracts(
    fed: dict[tuple[str, str], dict[str, list[float]]],
    singles: dict[str, list[tuple[float, float, str]]],
    today: dt.date,
) -> dict[str, Any]:
    """把逐檔合約彙整成主題機率：Fed 取最近一次會議、同方向各檔相加；其他主題取成交量最大的一檔。"""
    probs: dict[str, float] = {}
    basis: dict[str, str] = {}
    this_month = today.strftime("%Y-%m")
    groups = sorted((k for k in fed if k[0] >= this_month), key=lambda k: (k[0], -sum(len(v) for v in fed[k].values())))
    meeting = None
    complete = False
    if groups:
        meeting, grp = groups[0]
        sides = fed[(meeting, grp)]
        sums = {d: sum(sides.get(d) or []) for d in ("cut", "hold", "hike")}
        total = sum(sums.values())
        complete = all(sides.get(d) for d in ("cut", "hold", "hike")) and 0.85 <= total <= 1.15
        for d, v in sums.items():
            if sides.get(d):
                # 三個方向齊全時用總和正規化，消除買賣價差造成的合計不等於 1
                key = f"fed_{d}_prob"
                probs[key] = round(min(1.0, v / total if complete else v), 4)
                basis[key] = f"{meeting} FOMC（{grp or '未命名事件'}）"
    for topic, rows in singles.items():
        p, _vol, q = max(rows, key=lambda x: x[1])
        probs[topic] = round(p, 4)
        basis[topic] = q[:120]
    return {"topic_probs": probs, "topic_basis": basis, "fed_meeting": meeting, "fed_buckets_complete": complete}


def parse_polymarket_events(raw_bytes: bytes, *, today: dt.date | None = None) -> dict[str, Any]:
    """解析 Polymarket Gamma API `/events`（含巢狀 JSON 字串解碼）。"""
    try:
        data = json.loads(raw_bytes.decode("utf-8-sig", errors="replace"))
    except ValueError as e:
        return {"ok": False, "error": f"Polymarket JSON 解析失敗：{e}"}

    if not isinstance(data, list):
        return {"ok": False, "error": "Polymarket Gamma 回傳非陣列格式"}

    fed: dict[tuple[str, str], dict[str, list[float]]] = {}
    singles: dict[str, list[tuple[float, float, str]]] = {}
    matched_markets: list[dict[str, Any]] = []

    for ev in data:
        if not isinstance(ev, dict):
            continue
        ev_title = str(ev.get("title") or "")
        markets = ev.get("markets") if isinstance(ev.get("markets"), list) else [ev]
        for mk in markets:
            if not isinstance(mk, dict) or mk.get("closed") is True:
                continue
            q = str(mk.get("question") or ev_title)
            decision = classify_fed_decision(q, ev_title, str(mk.get("groupItemTitle") or ""))
            topic = f"fed_{decision[1]}_prob" if decision else classify_single_topic(q)
            if not topic:
                continue
            outcomes = _decode_nested_json_list(mk.get("outcomes"))
            prices = _decode_nested_json_list(mk.get("outcomePrices"))
            if not outcomes or not prices or len(outcomes) != len(prices):
                continue
            yes_prob = next((_to_float(pr) for oc, pr in zip(outcomes, prices) if str(oc).strip().lower() == "yes"), None)
            # 沒有 Yes 選項就不知道第一個價格代表什麼，不採用
            if yes_prob is None or not (0.0 <= yes_prob <= 1.0):
                continue
            vol = _to_float(mk.get("volumeNum") or mk.get("volume")) or 0.0
            if decision:
                fed.setdefault((decision[0], ev_title), {}).setdefault(decision[1], []).append(yes_prob)
            else:
                singles.setdefault(topic, []).append((yes_prob, vol, q))
            matched_markets.append({
                "topic": topic,
                "question": q[:120],
                "yes_prob": round(yes_prob, 4),
                "volume": round(vol, 2),
            })

    return {
        "ok": True,
        **_aggregate_contracts(fed, singles, today or dt.date.today()),
        "matched_count": len(matched_markets),
        "sample_markets": matched_markets[:8],
        "status": "live",
    }


def parse_polymarket_v2_history(raw_bytes: bytes) -> list[tuple[int, float]]:
    """解析 Polymarket Data API v2 `/v2/prices-history`（避開已退役 HTTP 410 的 v1/CLOB）。"""
    try:
        data = json.loads(raw_bytes.decode("utf-8-sig", errors="replace"))
    except ValueError:
        return []
    hist = data.get("history") if isinstance(data, dict) else (data if isinstance(data, list) else [])
    out: list[tuple[int, float]] = []
    if isinstance(hist, list):
        for pt in hist:
            if not isinstance(pt, dict):
                continue
            ts = pt.get("t")
            pr = _to_float(pt.get("p"))
            if ts is not None and not isinstance(ts, bool) and pr is not None:
                try:
                    out.append((int(ts), pr))
                except (ValueError, TypeError, OverflowError):
                    continue
    return out


def parse_kalshi_markets(raw_bytes: bytes, *, today: dt.date | None = None) -> dict[str, Any]:
    """解析 Kalshi v2 `/events`（含巢狀 markets）或 `/markets`（支援 `volume_24h_fp` / `open_interest_fp` 與 Yes/No 買價）。"""
    try:
        data = json.loads(raw_bytes.decode("utf-8-sig", errors="replace"))
    except ValueError as e:
        return {"ok": False, "error": f"Kalshi JSON 解析失敗：{e}"}

    markets: Any = data if isinstance(data, list) else None
    if isinstance(data, dict):
        if isinstance(data.get("events"), list):
            markets = [
                {**mk, "_event_title": str(ev.get("title") or ""), "event_ticker": mk.get("event_ticker") or ev.get("event_ticker")}
                for ev in data["events"] if isinstance(ev, dict)
                for mk in (ev.get("markets") if isinstance(ev.get("markets"), list) else []) if isinstance(mk, dict)
            ]
        else:
            markets = data.get("markets")
    if not isinstance(markets, list):
        return {"ok": False, "error": "Kalshi 回傳缺少 events／markets 陣列"}

    fed: dict[tuple[str, str], dict[str, list[float]]] = {}
    singles: dict[str, list[tuple[float, float, str]]] = {}
    matched: list[dict[str, Any]] = []

    for mk in markets:
        if not isinstance(mk, dict):
            continue
        title = str(mk.get("title") or mk.get("subtitle") or mk.get("ticker") or "")
        decision = classify_fed_decision(title, str(mk.get("_event_title") or ""), str(mk.get("yes_sub_title") or ""))
        topic = f"fed_{decision[1]}_prob" if decision else classify_single_topic(title)
        if not topic:
            continue

        # 支援 yes_bid/yes_ask（0~100 分或 0~1 小數）與 yes_bid_dollars / last_price
        yes_bid = _to_float(mk.get("yes_bid_dollars") if mk.get("yes_bid_dollars") is not None else mk.get("yes_bid"))
        no_bid = _to_float(mk.get("no_bid_dollars") if mk.get("no_bid_dollars") is not None else mk.get("no_bid"))
        yes_ask = _to_float(mk.get("yes_ask_dollars") if mk.get("yes_ask_dollars") is not None else mk.get("yes_ask"))
        last_p = _to_float(mk.get("last_price_dollars") if mk.get("last_price_dollars") is not None else mk.get("last_price"))

        def _norm_prob(v: float | None) -> float | None:
            if v is None:
                return None
            if v > 1.0 and v <= 100.0:
                return v / 100.0
            if 0.0 <= v <= 1.0:
                return v
            return None

        yb = _norm_prob(yes_bid)
        ya = _norm_prob(yes_ask)
        nb = _norm_prob(no_bid)
        lp = _norm_prob(last_p)

        if yb is not None and ya is not None:
            prob = (yb + ya) / 2.0
        elif yb is not None and nb is not None:
            # Kalshi 訂單簿僅回傳 Yes 與 No 的 bids：Yes_ask ≈ 1 - No_bid
            prob = (yb + (1.0 - nb)) / 2.0
        elif lp is not None:
            prob = lp
        elif yb is not None:
            prob = yb
        else:
            continue

        prob = max(0.0, min(1.0, prob))
        vol = _to_float(mk.get("volume_24h_fp") or mk.get("volume_24h") or mk.get("volume")) or 0.0
        oi = _to_float(mk.get("open_interest_fp") or mk.get("open_interest")) or 0.0
        if decision:
            fed.setdefault((decision[0], str(mk.get("event_ticker") or "")), {}).setdefault(decision[1], []).append(prob)
        else:
            singles.setdefault(topic, []).append((prob, vol + oi * 0.25, title))
        matched.append({
            "ticker": str(mk.get("ticker") or ""),
            "topic": topic,
            "title": title[:120],
            "prob": round(prob, 4),
            "volume_24h": round(vol, 2),
            "open_interest": round(oi, 2),
        })

    return {
        "ok": True,
        **_aggregate_contracts(fed, singles, today or dt.date.today()),
        "matched_count": len(matched),
        "sample_markets": matched[:8],
        "status": "live",
    }


def parse_gdelt_doc_response(
    raw_bytes: bytes,
    *,
    content_type: str = "",
    mode: str = "TimelineVol",
) -> dict[str, Any]:
    """解析 GDELT Project 2.0 DOC API 回傳（防範 HTTP 200 純文字錯誤訊息陷阱）。"""
    text = raw_bytes.decode("utf-8-sig", errors="replace").strip()
    ct = (content_type or "").lower()
    if ct and ("json" not in ct) and (not text.startswith("{")):
        return {
            "ok": False,
            "error": f"GDELT 回傳非 JSON（Content-Type={content_type!r}）：{text[:120]}",
        }
    if not text.startswith("{"):
        return {"ok": False, "error": f"GDELT 回傳純文字錯誤：{text[:120]}"}

    try:
        payload = json.loads(text)
    except ValueError as e:
        return {"ok": False, "error": f"GDELT JSON 解析失敗：{e}"}

    timeline = payload.get("timeline") if isinstance(payload, dict) else None
    if not isinstance(timeline, list) or not timeline:
        return {"ok": False, "error": "GDELT 回傳缺少 timeline 序列"}

    series_data = timeline[0].get("data") if isinstance(timeline[0], dict) else None
    if not isinstance(series_data, list) or not series_data:
        return {"ok": False, "error": "GDELT timeline[0].data 為空"}

    vals: list[tuple[str, float]] = []
    for pt in series_data:
        if not isinstance(pt, dict):
            continue
        d_raw = str(pt.get("date") or "")[:16]
        v = _to_float(pt.get("value"))
        if v is not None:
            vals.append((d_raw, v))

    if not vals:
        return {"ok": False, "error": "GDELT 序列無有效數值"}

    latest_raw, latest_val = vals[-1]
    m_d = re.match(r"(20\d{2})-?(\d{2})-?(\d{2})", latest_raw)
    latest_date = "-".join(m_d.groups()) if m_d else ""
    nums = [v for _, v in vals]
    zscore: float | None = None
    if len(nums) >= 6:
        stdev_v = statistics.pstdev(nums)
        if stdev_v > 1e-6:
            zscore = (latest_val - statistics.mean(nums)) / stdev_v

    return {
        "ok": True,
        "mode": mode,
        "date": latest_date,
        "latest": round(latest_val, 4),
        "mean": round(statistics.mean(nums), 4),
        "zscore": round(zscore, 3) if zscore is not None else None,
        "sample_count": len(vals),
        "status": "live",
    }


# ── 二、快照載入與多源容錯同步（Sync）────────────────────────────────────────

def load_global_signals_snapshot(
    path: Path = GLOBAL_SIGNALS_FILE,
    overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """載入本機 v12 全球高頻市場訊號快照；若無檔案則回傳內建範例結構（不計分）。"""
    snap = json.loads(json.dumps(DEFAULT_GLOBAL_SIGNALS))
    if path.exists():
        try:
            disk = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(disk, dict):
                snap.update(disk)
        except Exception:
            pass
    if overrides and isinstance(overrides, dict):
        for k, v in overrides.items():
            if v is not None:
                snap[k] = prov.merge_override(snap.get(k), v) if isinstance(v, dict) else v
    return snap


def _http_get(url: str, timeout: float = 10.0) -> tuple[bytes, str]:
    if not str(url).lower().startswith("https://"):
        raise ValueError(f"僅允許 HTTPS 端點：{url!r}")
    # 不可列 text/csv：期交所 OpenAPI 看到它就改回中文欄名 CSV，JSON 解析必失敗（2026-12-22 實測）
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json,*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        ct = str(resp.headers.get("Content-Type") or "")
        data = resp.read(MAX_RESPONSE_BYTES + 1)
        if len(data) > MAX_RESPONSE_BYTES:
            raise ValueError(f"回應超過 {MAX_RESPONSE_BYTES} 位元組上限")
        return data, ct


def _merge_prediction_sources(sources: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """合併各預測市場。Fed 機率只有同一次會議才平均；會議不同時採較近的一次。沒抓到的主題不補值。"""
    block: dict[str, Any] = {
        "date": dt.date.today().isoformat(),
        "status": "live",
        "polymarket_markets_parsed": int((sources.get("polymarket") or {}).get("matched_count") or 0),
        "kalshi_markets_parsed": int((sources.get("kalshi") or {}).get("matched_count") or 0),
    }
    meetings = [r["fed_meeting"] for r in sources.values() if r.get("fed_meeting")]
    nearest = min(meetings) if meetings else None
    block["fed_meeting"] = nearest
    vals: dict[str, list[float]] = {}
    basis: dict[str, list[str]] = {}
    for name, res in sources.items():
        for topic, v in (res.get("topic_probs") or {}).items():
            if topic.startswith("fed_") and res.get("fed_meeting") != nearest:
                continue
            vals.setdefault(topic, []).append(float(v))
            basis.setdefault(topic, []).append(f"{name}: {(res.get('topic_basis') or {}).get(topic, '')}")
    for topic, v in vals.items():
        block[topic] = round(sum(v) / len(v), 4)
    block["basis"] = basis
    return block


def sync_global_signals(
    *,
    out_path: Path = GLOBAL_SIGNALS_FILE,
    timeout: float = 10.0,
    fetcher: Any | None = None,
    gdelt_query: str = "semiconductor OR taiwan OR tariff OR shipping",
    gdelt_sleep_sec: float = 0.0,
) -> dict[str, Any]:
    """同步 6 大免費免金鑰全球高頻市場訊號，各來源完全容錯隔離，失敗的區塊沿用上次實測值並標 cached。"""
    snap = load_global_signals_snapshot(out_path)
    prov.demote_live_to_cached(snap, MAX_AGE_DAYS)
    updated: list[str] = []
    errors: list[str] = []

    def _fetch(name: str, url: str) -> tuple[bytes, str]:
        if fetcher is not None:
            res = fetcher(name, url)
            if isinstance(res, tuple):
                return res[0], str(res[1])
            return res, ""
        return _http_get(url, timeout=timeout)

    # 1. CBOE SKEW
    try:
        raw, _ = _fetch("cboe_skew", CBOE_SKEW_CSV_URL)
        parsed = parse_cboe_skew_csv(raw)
        if parsed.get("ok"):
            snap["cboe_skew"] = parsed
            updated.append("cboe_skew")
        else:
            errors.append(f"cboe_skew: {parsed.get('error')}")
    except Exception as e:
        errors.append(f"cboe_skew: {e}")

    # 2. TAIFEX Put/Call Ratio
    try:
        raw, _ = _fetch("taifex_put_call", TAIFEX_PUT_CALL_URL)
        parsed = parse_taifex_put_call_json(raw)
        if parsed.get("ok"):
            snap["taifex_put_call"] = parsed
            updated.append("taifex_put_call")
        else:
            errors.append(f"taifex_put_call: {parsed.get('error')}")
    except Exception as e:
        errors.append(f"taifex_put_call: {e}")

    # 3. CFTC COT Socrata API
    try:
        raw, _ = _fetch("cftc_cot", CFTC_TFF_API_URL)
        parsed = parse_cftc_cot_json(raw)
        if parsed.get("ok"):
            snap["cftc_cot"] = parsed
            updated.append("cftc_cot")
        else:
            errors.append(f"cftc_cot: {parsed.get('error')}")
    except Exception as e:
        errors.append(f"cftc_cot: {e}")

    # 4. Polymarket Gamma + 5. Kalshi v2（融合真金白銀預測機率）
    parsed_sources: dict[str, dict[str, Any]] = {}
    for name, url, parser in (
        ("polymarket", POLYMARKET_GAMMA_EVENTS_URL, parse_polymarket_events),
        ("kalshi", KALSHI_V2_MARKETS_URL, parse_kalshi_markets),
    ):
        try:
            raw, _ = _fetch(name, url)
            res = parser(raw)
        except Exception as e:
            errors.append(f"{name}: {e}")
            continue
        if not res.get("ok"):
            errors.append(f"{name}: {res.get('error')}")
        elif not res.get("topic_probs"):
            errors.append(f"{name}: 沒有符合的總經合約")
        else:
            parsed_sources[name] = res
            updated.append(name)
    if parsed_sources:
        snap["prediction_markets"] = _merge_prediction_sources(parsed_sources)

    # 6. GDELT Project 2.0 DOC API（Volume + Tone，遵守節流）
    try:
        q_enc = urllib.parse.quote(gdelt_query)
        vol_url = f"{GDELT_DOC_V2_URL}?query={q_enc}&mode=TimelineVol&format=json&timespan=1m"
        raw_vol, ct_vol = _fetch("gdelt_vol", vol_url)
        p_vol = parse_gdelt_doc_response(raw_vol, content_type=ct_vol, mode="TimelineVol")
        if gdelt_sleep_sec > 0 and fetcher is None:
            time.sleep(gdelt_sleep_sec)
        tone_url = f"{GDELT_DOC_V2_URL}?query={q_enc}&mode=TimelineTone&format=json&timespan=1m"
        raw_tone, ct_tone = _fetch("gdelt_tone", tone_url)
        p_tone = parse_gdelt_doc_response(raw_tone, content_type=ct_tone, mode="TimelineTone")
        if p_vol.get("ok"):
            # 聲量與情緒是兩次查詢；情緒沒抓到就留空，不沿用舊值或內建值
            snap["gdelt_geo_supply"] = {
                "query": gdelt_query,
                "date": p_vol["date"],
                "vol_latest": p_vol["latest"],
                "vol_zscore": p_vol["zscore"],
                "tone_latest": p_tone["latest"] if p_tone.get("ok") and p_tone.get("date") == p_vol["date"] else None,
                "status": "live",
            }
            updated.append("gdelt_geo_supply")
        else:
            errors.append(f"gdelt_geo_supply: vol={p_vol.get('error')} | tone={p_tone.get('error')}")
    except Exception as e:
        errors.append(f"gdelt_geo_supply: {e}")

    prov.summarize_sources(snap, MAX_AGE_DAYS, version="v12", baseline_as_of=DEFAULT_GLOBAL_SIGNALS["as_of_date"])
    snap["fetched_at"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds") if updated else None
    snap["updated_providers"] = updated
    snap["errors"] = errors

    if out_path is not None:
        prov.atomic_write_json(out_path, snap)
    return snap


# ── 三、第七柱正交貝氏對數勝算融合（Pillar 7: 衍生品尾端風險與群眾機率）────────

def score_global_signals_pillar(
    signals: dict[str, Any] | None = None,
    macro: dict[str, Any] | None = None,
    *,
    today: dt.date | None = None,
) -> dict[str, Any]:
    """將 v12 全球高頻市場訊號轉化為受限對數勝算（-0.45 ~ +0.45）與尾端風險紅旗。"""
    sig = signals if isinstance(signals, dict) else load_global_signals_snapshot()
    m = macro if isinstance(macro, dict) else {}

    delta = 0.0
    notes: list[str] = []
    tail_flags: list[str] = []

    # 1. VIX 期限結構（VIXCLS / VXVCLS）
    vix = _to_float(m.get("vix"))
    vix3m = _to_float(m.get("vix3m"))
    vix_term_ratio = round(vix / vix3m, 4) if (vix is not None and vix3m is not None and vix3m > 0) else None
    if vix_term_ratio is not None:
        if vix_term_ratio >= 1.05:
            delta -= 0.18
            tail_flags.append(f"VIX 期限結構嚴重倒掛（VIX/VIX3M = {vix_term_ratio:.2f} >= 1.05，近端恐慌）")
            notes.append(f"VIX/VIX3M={vix_term_ratio:.2f} 倒掛")
        elif vix_term_ratio >= 1.00:
            delta -= 0.08
            tail_flags.append(f"VIX 期限結構輕微倒掛（VIX/VIX3M = {vix_term_ratio:.2f}）")
            notes.append(f"VIX/VIX3M={vix_term_ratio:.2f} 警戒")
        elif vix_term_ratio <= 0.88:
            delta += 0.06
            notes.append(f"VIX/VIX3M={vix_term_ratio:.2f} 正價差平穩")

    # 2. CBOE SKEW 尾端避險定價
    skew_blk = prov.usable(sig.get("cboe_skew"), max_age_days=MAX_AGE_DAYS["cboe_skew"], today=today)
    skew_v = _to_float(skew_blk.get("latest"))
    if skew_v is not None:
        if skew_v >= 148.0:
            delta -= 0.10
            tail_flags.append(f"CBOE SKEW 飆升至 {skew_v:.1f}（>= 148，機構大舉買進尾端崩盤避險）")
            notes.append(f"SKEW={skew_v:.1f} 高警戒")
        elif skew_v <= 118.0:
            delta += 0.04
            notes.append(f"SKEW={skew_v:.1f} 低尾端風險")

    # 3. 台灣期交所 TAIFEX TXO Put/Call OI Ratio
    tfx_blk = prov.usable(sig.get("taifex_put_call"), max_age_days=MAX_AGE_DAYS["taifex_put_call"], today=today)
    pc_oi = _to_float(tfx_blk.get("oi_ratio_pct"))
    if pc_oi is not None:
        if pc_oi >= 120.0:
            delta += 0.10
            notes.append(f"TAIFEX P/C OI={pc_oi:.1f}%（法人賣權支撐強）")
        elif pc_oi <= 85.0:
            delta -= 0.12
            tail_flags.append(f"TAIFEX P/C OI 降至 {pc_oi:.1f}%（<= 85%，台指選擇權防禦偏空）")
            notes.append(f"TAIFEX P/C OI={pc_oi:.1f}% 偏空")

    # 4. CFTC COT 機構期貨部位極端值（逆向過熱/洗盤緩衝）
    cot_blk = prov.usable(sig.get("cftc_cot"), max_age_days=MAX_AGE_DAYS["cftc_cot"], today=today)
    cot_z = _to_float(cot_blk.get("net_zscore"))
    if cot_z is not None:
        if cot_z >= 1.8:
            delta -= 0.06
            tail_flags.append(f"CFTC 機構期貨淨多單擁擠（Z={cot_z:+.2f} >= 1.8，防範反轉去槓桿）")
            notes.append(f"COT Z={cot_z:+.2f} 擁擠")
        elif cot_z <= -1.5:
            delta += 0.06
            notes.append(f"COT Z={cot_z:+.2f} 籌碼清洗")

    # 5. Polymarket + Kalshi 真金白銀總經機率
    pm_blk = prov.usable(sig.get("prediction_markets"), max_age_days=MAX_AGE_DAYS["prediction_markets"], today=today)
    rec_p = _to_float(pm_blk.get("us_recession_prob"))
    cut_p = _to_float(pm_blk.get("fed_cut_prob"))
    if rec_p is not None:
        if rec_p >= 0.40:
            delta -= 0.15
            tail_flags.append(f"預測市場美國衰退隱含機率升至 {rec_p*100:.1f}%（>= 40%）")
            notes.append(f"衰退機率 {rec_p*100:.0f}%")
        elif rec_p <= 0.15:
            delta += 0.06
            notes.append(f"衰退機率低({rec_p*100:.0f}%)")
    if cut_p is not None and cut_p >= 0.60:
        delta += 0.05
        notes.append(f"降息機率 {cut_p*100:.0f}%")
    hike_p = _to_float(pm_blk.get("fed_hike_prob"))
    if hike_p is not None and hike_p >= 0.50:
        # 只揭露不計分：沒有回測依據支持升息機率該扣多少
        notes.append(f"升息機率 {hike_p*100:.0f}%（{pm_blk.get('fed_meeting') or '下次會議'}，只揭露不計分）")

    # 6. GDELT 65 語系地緣政治與供應鏈聲量/情緒突波
    gd_blk = prov.usable(sig.get("gdelt_geo_supply"), max_age_days=MAX_AGE_DAYS["gdelt_geo_supply"], today=today)
    gd_z = _to_float(gd_blk.get("vol_zscore"))
    gd_tone = _to_float(gd_blk.get("tone_latest"))
    if gd_z is not None and gd_z >= 2.0 and gd_tone is not None and gd_tone <= -3.0:
        delta -= 0.14
        tail_flags.append(
            f"GDELT 65語系地緣/供應鏈突波（聲量 Z={gd_z:+.2f}、情緒 {gd_tone:+.1f}）"
        )
        notes.append(f"GDELT 地緣衝擊(Z={gd_z:+.1f})")

    delta = max(-0.45, min(0.45, round(delta, 3)))
    cov = prov.coverage_of(sig, MAX_AGE_DAYS, today=today)
    if cov["usable"] == 0 and vix_term_ratio is None:
        sig_label = "資料不足，未計分"
    elif delta >= 0.12:
        sig_label = "尾端風險平穩且籌碼/預測市場偏順風"
    elif delta <= -0.15:
        sig_label = "衍生品尾端避險或地緣/衰退機率亮紅燈"
    else:
        sig_label = "全球衍生品與預測市場訊號中性"

    return {
        "pillar": "7. 衍生品尾端風險與預測市場",
        "delta": delta,
        "signal": sig_label,
        "detail": "；".join(notes) if notes else (
            "各高頻市場訊號落於常態區間" if cov["usable"] else "沒有可用的實測訊號"),
        "vix_term_ratio": vix_term_ratio,
        "tail_risk_flags": tail_flags,
        "signals_source": str(sig.get("source") or "caller_input"),
        "coverage": cov,
    }
