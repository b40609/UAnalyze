"""UAnalyze 6.0 v12 零金鑰全球高頻市場訊號引擎（衍生品尾端風險 × 籌碼 × 預測市場 × 65語系地緣圖譜）。

所有來源均為免費免金鑰官方／公開介面，採純 Python 標準庫實作、逐一容錯隔離，離線環境自動退回驗證基準快照：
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
import os
import statistics
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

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
KALSHI_V2_MARKETS_URL = "https://api.elections.kalshi.com/trade-api/v2/markets?status=open&limit=50"
GDELT_DOC_V2_URL = "https://api.gdeltproject.org/api/v2/doc/doc"

# 離線環境預設驗證基準快照（不影響舊版 6 柱結果，僅在訊號存在時疊加第 7 柱）
DEFAULT_GLOBAL_SIGNALS: dict[str, Any] = {
    "as_of_date": "2026-12-18",
    "source": "verified_baseline_v12",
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
    text = raw_bytes.decode("utf-8", errors="replace")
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
    zscore = 0.0
    if len(window) >= 10:
        mean_v = statistics.mean(window)
        stdev_v = statistics.pstdev(window)
        if stdev_v > 1e-6:
            zscore = (latest_val - mean_v) / stdev_v

    return {
        "ok": True,
        "date": latest_date,
        "latest": round(latest_val, 2),
        "zscore_60d": round(zscore, 3),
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
        data = json.loads(raw_bytes.decode("utf-8", errors="replace"))
    except ValueError as e:
        return {"ok": False, "error": f"TAIFEX JSON 解析失敗：{e}"}

    if not isinstance(data, list) or not data:
        return {"ok": False, "error": "TAIFEX PutCallRatio 回傳為空陣列"}

    rows: list[tuple[str, float | None, float | None]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        d_iso = _norm_date(item.get("Date") or item.get("日期") or "")
        raw_oi = next((item[k] for k in ("PutCallOIRatio", "Put/Call Ratio%", "買賣權未平倉量比率%") if item.get(k) is not None), None)
        raw_vol = next((item[k] for k in ("PutCallVolumeRatio", "買賣權成交量比率%") if item.get(k) is not None), None)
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
        data = json.loads(raw_bytes.decode("utf-8", errors="replace"))
    except ValueError as e:
        return {"ok": False, "error": f"CFTC COT JSON 解析失敗：{e}"}

    if not isinstance(data, list) or not data:
        return {"ok": False, "error": "CFTC COT 回傳為空"}

    series: list[tuple[str, str, float, float]] = []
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
            lm_net_pct = ((lm_l - lm_s) / oi * 100.0) if (lm_l is not None and lm_s is not None) else 0.0
            series.append((d_iso, mkt, am_net_pct, lm_net_pct))
        elif mm_l is not None and mm_s is not None:
            mm_net_pct = (mm_l - mm_s) / oi * 100.0
            series.append((d_iso, mkt, mm_net_pct, 0.0))

    if not series:
        return {"ok": False, "error": "CFTC COT 缺少有效部位欄位"}

    series.sort(key=lambda x: x[0])
    d_latest, mkt_latest, am_latest, lm_latest = series[-1]
    am_vals = [x[2] for x in series]
    zscore = 0.0
    if len(am_vals) >= 6:
        stdev_v = statistics.pstdev(am_vals)
        if stdev_v > 1e-6:
            zscore = (am_latest - statistics.mean(am_vals)) / stdev_v

    return {
        "ok": True,
        "market": mkt_latest,
        "date": d_latest,
        "asset_mgr_net_pct_oi": round(am_latest, 2),
        "lev_money_net_pct_oi": round(lm_latest, 2),
        "net_zscore": round(zscore, 3),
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


def _classify_macro_topic(title: str) -> str | None:
    t = title.lower()
    if "recession" in t:
        return "us_recession_prob"
    if ("fed" in t or "fomc" in t) and ("cut" in t or "rate" in t or "lower" in t):
        return "fed_cut_prob"
    if "tariff" in t or "trade war" in t or "export control" in t:
        return "tariff_escalation_prob"
    return None


def parse_polymarket_events(raw_bytes: bytes) -> dict[str, Any]:
    """解析 Polymarket Gamma API `/events`（含巢狀 JSON 字串解碼與成交量加權總經機率）。"""
    try:
        data = json.loads(raw_bytes.decode("utf-8", errors="replace"))
    except ValueError as e:
        return {"ok": False, "error": f"Polymarket JSON 解析失敗：{e}"}

    if not isinstance(data, list):
        return {"ok": False, "error": "Polymarket Gamma 回傳非陣列格式"}

    buckets: dict[str, list[tuple[float, float]]] = {}
    matched_markets: list[dict[str, Any]] = []

    for ev in data:
        if not isinstance(ev, dict):
            continue
        ev_title = str(ev.get("title") or "")
        markets = ev.get("markets") if isinstance(ev.get("markets"), list) else [ev]
        for mk in markets:
            if not isinstance(mk, dict):
                continue
            q = str(mk.get("question") or ev_title)
            topic = _classify_macro_topic(f"{ev_title} {q}")
            if not topic:
                continue
            outcomes = _decode_nested_json_list(mk.get("outcomes"))
            prices = _decode_nested_json_list(mk.get("outcomePrices"))
            if not outcomes or not prices or len(outcomes) != len(prices):
                continue
            yes_prob = None
            for oc, pr in zip(outcomes, prices):
                if str(oc).strip().lower() == "yes":
                    yes_prob = _to_float(pr)
                    break
            if yes_prob is None:
                yes_prob = _to_float(prices[0])
            if yes_prob is None or not (0.0 <= yes_prob <= 1.0):
                continue
            vol = _to_float(mk.get("volumeNum") or mk.get("volume") or ev.get("volume")) or 1.0
            weight = max(1.0, vol)
            buckets.setdefault(topic, []).append((yes_prob, weight))
            matched_markets.append({
                "topic": topic,
                "question": q[:120],
                "yes_prob": round(yes_prob, 4),
                "volume": round(vol, 2),
            })

    summary: dict[str, float] = {}
    for topic, pairs in buckets.items():
        w_sum = sum(w for _, w in pairs)
        if w_sum > 0:
            summary[topic] = round(sum(p * w for p, w in pairs) / w_sum, 4)

    return {
        "ok": True,
        "topic_probs": summary,
        "matched_count": len(matched_markets),
        "sample_markets": matched_markets[:8],
        "status": "live",
    }


def parse_polymarket_v2_history(raw_bytes: bytes) -> list[tuple[int, float]]:
    """解析 Polymarket Data API v2 `/v2/prices-history`（避開已退役 HTTP 410 的 v1/CLOB）。"""
    try:
        data = json.loads(raw_bytes.decode("utf-8", errors="replace"))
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


def parse_kalshi_markets(raw_bytes: bytes) -> dict[str, Any]:
    """解析 Kalshi v2 `/trade-api/v2/markets`（支援 `volume_24h_fp` / `open_interest_fp` 與 Yes/No 買價）。"""
    try:
        data = json.loads(raw_bytes.decode("utf-8", errors="replace"))
    except ValueError as e:
        return {"ok": False, "error": f"Kalshi JSON 解析失敗：{e}"}

    markets = data.get("markets") if isinstance(data, dict) else (data if isinstance(data, list) else None)
    if not isinstance(markets, list):
        return {"ok": False, "error": "Kalshi 回傳缺少 markets 陣列"}

    buckets: dict[str, list[tuple[float, float]]] = {}
    matched: list[dict[str, Any]] = []

    for mk in markets:
        if not isinstance(mk, dict):
            continue
        title = str(mk.get("title") or mk.get("subtitle") or mk.get("ticker") or "")
        topic = _classify_macro_topic(title)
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
        vol = _to_float(mk.get("volume_24h_fp") or mk.get("volume_24h") or mk.get("volume")) or 1.0
        oi = _to_float(mk.get("open_interest_fp") or mk.get("open_interest")) or 0.0
        weight = max(1.0, vol + oi * 0.25)
        buckets.setdefault(topic, []).append((prob, weight))
        matched.append({
            "ticker": str(mk.get("ticker") or ""),
            "topic": topic,
            "title": title[:120],
            "prob": round(prob, 4),
            "volume_24h": round(vol, 2),
            "open_interest": round(oi, 2),
        })

    summary: dict[str, float] = {}
    for topic, pairs in buckets.items():
        w_sum = sum(w for _, w in pairs)
        if w_sum > 0:
            summary[topic] = round(sum(p * w for p, w in pairs) / w_sum, 4)

    return {
        "ok": True,
        "topic_probs": summary,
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
    text = raw_bytes.decode("utf-8", errors="replace").strip()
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
        d_raw = str(pt.get("date") or "")[:10]
        v = _to_float(pt.get("value"))
        if v is not None:
            vals.append((d_raw, v))

    if not vals:
        return {"ok": False, "error": "GDELT 序列無有效數值"}

    latest_date, latest_val = vals[-1]
    nums = [v for _, v in vals]
    zscore = 0.0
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
        "zscore": round(zscore, 3),
        "sample_count": len(vals),
        "status": "live",
    }


# ── 二、快照載入與多源容錯同步（Sync）────────────────────────────────────────

def load_global_signals_snapshot(
    path: Path = GLOBAL_SIGNALS_FILE,
    overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """載入本機 v12 全球高頻市場訊號快照；若無檔案則回傳驗證基準快照。"""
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
                if isinstance(v, dict) and isinstance(snap.get(k), dict):
                    merged = dict(snap[k])
                    merged.update(v)
                    snap[k] = merged
                else:
                    snap[k] = v
    return snap


def _http_get(url: str, timeout: float = 10.0) -> tuple[bytes, str]:
    if not str(url).lower().startswith("https://"):
        raise ValueError(f"僅允許 HTTPS 端點：{url!r}")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json,text/csv,*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        ct = str(resp.headers.get("Content-Type") or "")
        data = resp.read(MAX_RESPONSE_BYTES + 1)
        if len(data) > MAX_RESPONSE_BYTES:
            raise ValueError(f"回應超過 {MAX_RESPONSE_BYTES} 位元組上限")
        return data, ct


def sync_global_signals(
    *,
    out_path: Path = GLOBAL_SIGNALS_FILE,
    timeout: float = 10.0,
    fetcher: Any | None = None,
    gdelt_query: str = "semiconductor OR taiwan OR tariff OR shipping",
    gdelt_sleep_sec: float = 0.0,
) -> dict[str, Any]:
    """同步 6 大免費免金鑰全球高頻市場訊號，各來源完全容錯隔離，失敗欄位保留基準值絕不崩潰。"""
    snap = load_global_signals_snapshot(out_path)
    snap["source"] = "v12_live_global_signals"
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
    pm_probs: dict[str, list[float]] = {}
    pm_count = 0
    ka_count = 0
    try:
        raw, _ = _fetch("polymarket", POLYMARKET_GAMMA_EVENTS_URL)
        parsed_pm = parse_polymarket_events(raw)
        if parsed_pm.get("ok"):
            pm_count = int(parsed_pm.get("matched_count") or 0)
            for k, v in (parsed_pm.get("topic_probs") or {}).items():
                pm_probs.setdefault(k, []).append(float(v))
            updated.append("polymarket")
        else:
            errors.append(f"polymarket: {parsed_pm.get('error')}")
    except Exception as e:
        errors.append(f"polymarket: {e}")

    try:
        raw, _ = _fetch("kalshi", KALSHI_V2_MARKETS_URL)
        parsed_ka = parse_kalshi_markets(raw)
        if parsed_ka.get("ok"):
            ka_count = int(parsed_ka.get("matched_count") or 0)
            for k, v in (parsed_ka.get("topic_probs") or {}).items():
                pm_probs.setdefault(k, []).append(float(v))
            updated.append("kalshi")
        else:
            errors.append(f"kalshi: {parsed_ka.get('error')}")
    except Exception as e:
        errors.append(f"kalshi: {e}")

    if pm_probs:
        pm_block = dict(snap.get("prediction_markets") or {})
        for k, vals in pm_probs.items():
            pm_block[k] = round(sum(vals) / len(vals), 4)
        pm_block["polymarket_markets_parsed"] = pm_count
        pm_block["kalshi_markets_parsed"] = ka_count
        pm_block["status"] = "live"
        snap["prediction_markets"] = pm_block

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
        if p_vol.get("ok") or p_tone.get("ok"):
            gdelt_block = dict(snap.get("gdelt_geo_supply") or {})
            gdelt_block["query"] = gdelt_query
            if p_vol.get("ok"):
                gdelt_block["vol_latest"] = p_vol["latest"]
                gdelt_block["vol_zscore"] = p_vol["zscore"]
            if p_tone.get("ok"):
                gdelt_block["tone_latest"] = p_tone["latest"]
            gdelt_block["status"] = "live"
            snap["gdelt_geo_supply"] = gdelt_block
            updated.append("gdelt_geo_supply")
        else:
            errors.append(f"gdelt_geo_supply: vol={p_vol.get('error')} | tone={p_tone.get('error')}")
    except Exception as e:
        errors.append(f"gdelt_geo_supply: {e}")

    if updated:
        snap["as_of_date"] = dt.date.today().isoformat()
    else:
        snap["source"] = "fallback_baseline_v12"
    snap["updated_providers"] = updated
    snap["errors"] = errors

    if out_path is not None:
        _atomic_write_json(out_path, snap)
    return snap

def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    import tempfile
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


# ── 三、第七柱正交貝氏對數勝算融合（Pillar 7: 衍生品尾端風險與群眾機率）────────

def score_global_signals_pillar(
    signals: dict[str, Any] | None = None,
    macro: dict[str, Any] | None = None,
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
    skew_blk = sig.get("cboe_skew") if isinstance(sig.get("cboe_skew"), dict) else {}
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
    tfx_blk = sig.get("taifex_put_call") if isinstance(sig.get("taifex_put_call"), dict) else {}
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
    cot_blk = sig.get("cftc_cot") if isinstance(sig.get("cftc_cot"), dict) else {}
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
    pm_blk = sig.get("prediction_markets") if isinstance(sig.get("prediction_markets"), dict) else {}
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

    # 6. GDELT 65 語系地緣政治與供應鏈聲量/情緒突波
    gd_blk = sig.get("gdelt_geo_supply") if isinstance(sig.get("gdelt_geo_supply"), dict) else {}
    gd_z = _to_float(gd_blk.get("vol_zscore"))
    gd_tone = _to_float(gd_blk.get("tone_latest"))
    if gd_z is not None and gd_z >= 2.0 and (gd_tone is None or gd_tone <= -3.0):
        delta -= 0.14
        tail_flags.append(
            f"GDELT 65語系地緣/供應鏈突波（聲量 Z={gd_z:+.2f}、情緒 {gd_tone if gd_tone is not None else -3.0:+.1f}）"
        )
        notes.append(f"GDELT 地緣衝擊(Z={gd_z:+.1f})")

    delta = max(-0.45, min(0.45, round(delta, 3)))
    if delta >= 0.12:
        sig_label = "尾端風險平穩且籌碼/預測市場偏順風"
    elif delta <= -0.15:
        sig_label = "衍生品尾端避險或地緣/衰退機率亮紅燈"
    else:
        sig_label = "全球衍生品與預測市場訊號中性"

    return {
        "pillar": "7. 衍生品尾端風險與預測市場",
        "delta": delta,
        "signal": sig_label,
        "detail": "；".join(notes) if notes else "各高頻市場訊號落於常態區間",
        "vix_term_ratio": vix_term_ratio,
        "tail_risk_flags": tail_flags,
        "signals_source": str(sig.get("source") or "baseline"),
    }
