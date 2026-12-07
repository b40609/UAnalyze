"""臺指選擇權（TXO）造市商 Gamma 曝險（GEX）與微結構分析引擎（`holdings/options_gex.py`）。

100% 免費官方公開資料（透過 `public_data.PublicHttp` 白名單與節流，零付費 API、零外部依賴）：
1. 期交所 OpenAPI 每日選擇權行情：`https://openapi.taifex.com.tw/v1/DailyMarketReportOpt`
2. 期交所官網免費 TWVIX 日誌：`https://www.taifex.com.tw/file/taifex/Dailydownload/vix/log2data/{YYYYMM}new.txt`
3. 標的現貨價：優先讀取本機 `market.db` 之 `taiex` 最新收盤，缺席時以近月價平 Put-Call Parity 推算。

量化指標（純確定性 Black-Scholes 標準庫實作）：
- Net GEX（億元 / 標的每變動 1%）：正 Gamma（造市商逆勢調節、波動收斂）vs 負 Gamma（造市商順勢避險、波動放大）。
- Zero Gamma Level：Net GEX 翻轉之多空波動臨界點。
- Call Wall / Put Wall：最大買權／賣權未平倉量集中履約價。
- Max Pain（最大痛點）：最近期契約買方總結算內含價值最小之履約價。
- Charm Exposure：時間價值衰退對造市商期貨避險口數之估計影響（換算大台指期約當口數）。

用法（於 uanalyze-mcp/ 執行）：
  python -X utf8 -m holdings.options_gex                     # 讀取本機最新 GEX 紀錄（或未同步時提示）
  python -X utf8 -m holdings.options_gex --update            # 同步期交所官方 TXO + TWVIX 並寫入 market_stats
  python -X utf8 -m holdings.options_gex --update --format json
"""
from __future__ import annotations

import argparse
import calendar
import csv
import datetime as dt
import io
import json
import math
import re
import sys
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from statistics import NormalDist
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from public_data import PublicHttp

from .portfolio import PRIVATE
from .sources import num
from .store import Store

TAIFEX_OPT_DAILY_URL = "https://openapi.taifex.com.tw/v1/DailyMarketReportOpt"
TAIFEX_TWVIX_URL_TMPL = "https://www.taifex.com.tw/file/taifex/Dailydownload/vix/log2data/{yyyymm}new.txt"
GEX_SNAPSHOT_PATH = PRIVATE / "data" / "txo_gex_latest.json"

TAIPEI_TZ = dt.timezone(dt.timedelta(hours=8))
_STD_NORMAL = NormalDist()
_MIN_T_YEARS = 1.0 / (365.0 * 24.0)  # 結算當日極近到期下限（約 1 小時），避免分母為零
_CONTRACT_MONTH_RE = re.compile(r"^(\d{4})(\d{2})(?:([WF])(\d))?$")

TXO_MULTIPLIER = 50.0     # 臺指選擇權一點 NT$50
TXF_MULTIPLIER = 200.0    # 大台指期一點 NT$200
STOCK_OPT_MULTIPLIER = 2000.0
ETF_OPT_MULTIPLIER = 10000.0
RISK_FREE_RATE = 0.015    # 台幣無風險利率近似 1.5%

DISCLAIMER = (
    "免責聲明：本選擇權造市商 Gamma 曝險（GEX）與關鍵履約價水位係依臺灣期貨交易所公開未平倉量"
    "與標準造市商假設進行之客觀數學模型估算，僅供市場波動結構研究參考，不構成任何投資推介或操作建議。"
)


# ── 一、Black-Scholes 與台指選結算日純數學核心 ────────────────────────────────

def normalize_option_type(call_put: str) -> str:
    """將「買權 / 賣權 / C / P / Call / Put」統一轉為 'call' 或 'put'。"""
    s = str(call_put or "").strip().lower()
    if s in ("call", "c", "買權", "買"):
        return "call"
    if s in ("put", "p", "賣權", "賣"):
        return "put"
    raise ValueError(f"不支援的選擇權類型：{call_put!r}")


def _nth_weekday_of_month(year: int, month: int, weekday: int, nth: int) -> dt.date:
    first_wd, days_in_month = calendar.monthrange(year, month)
    offset = (weekday - first_wd) % 7
    day = 1 + offset + (nth - 1) * 7
    if day > days_in_month:
        day = days_in_month - ((days_in_month - (1 + offset)) % 7)
    return dt.date(year, month, day)


def parse_txo_expiry_date(contract_month: str) -> dt.date | None:
    """解析期交所契約月份／週別代碼回傳結算日：YYYYMM（第 3 週三）、YYYYMMW<n>（週三選）、YYYYMMF<n>（週五選）。"""
    m = _CONTRACT_MONTH_RE.match(str(contract_month or "").strip().upper())
    if not m:
        return None
    year, month = int(m.group(1)), int(m.group(2))
    kind = m.group(3)
    nth = int(m.group(4)) if m.group(4) else 3
    if not (1 <= month <= 12):
        return None
    weekday = 4 if kind == "F" else 2  # 週五=4, 週三=2
    return _nth_weekday_of_month(year, month, weekday, nth)


def estimate_time_to_expiry_years(
    expiry: dt.date,
    now: dt.datetime | None = None,
    min_years: float = _MIN_T_YEARS,
) -> float:
    """計算距結算日 13:30（Asia/Taipei）之年化剩餘時間 T，保底 min_years 防 0DTE 除零。"""
    if now is None:
        now_dt = dt.datetime.now(TAIPEI_TZ)
    elif now.tzinfo is None:
        now_dt = now.replace(tzinfo=TAIPEI_TZ)
    else:
        now_dt = now.astimezone(TAIPEI_TZ)
    settlement_dt = dt.datetime.combine(expiry, dt.time(13, 30), tzinfo=TAIPEI_TZ)
    years = (settlement_dt - now_dt).total_seconds() / (365.0 * 86400.0)
    return max(years, min_years)


def bs_price(
    spot: float,
    strike: float,
    t: float,
    r: float,
    sigma: float,
    option_type: str = "call",
    q: float = 0.0,
) -> float:
    """Black-Scholes 歐式選擇權理論價格。"""
    opt = normalize_option_type(option_type)
    if spot <= 0 or strike <= 0:
        raise ValueError("spot 與 strike 必須為正數")
    if t <= 0 or sigma <= 0:
        return max(spot - strike, 0.0) if opt == "call" else max(strike - spot, 0.0)
    sqrt_t = math.sqrt(t)
    d1 = (math.log(spot / strike) + (r - q + 0.5 * sigma * sigma) * t) / (sigma * sqrt_t)
    d2 = d1 - sigma * sqrt_t
    disc_q = math.exp(-q * t)
    disc_r = math.exp(-r * t)
    if opt == "call":
        return spot * disc_q * _STD_NORMAL.cdf(d1) - strike * disc_r * _STD_NORMAL.cdf(d2)
    return strike * disc_r * _STD_NORMAL.cdf(-d2) - spot * disc_q * _STD_NORMAL.cdf(-d1)


def bs_greeks(
    spot: float,
    strike: float,
    t: float,
    r: float,
    sigma: float,
    option_type: str = "call",
    q: float = 0.0,
) -> dict[str, float]:
    """計算 Black-Scholes 理論價與 Greeks（delta, gamma, theta, vega, charm）。"""
    opt = normalize_option_type(option_type)
    if spot <= 0 or strike <= 0:
        raise ValueError("spot 與 strike 必須為正數")
    t_eff = max(t, _MIN_T_YEARS)
    sigma_eff = max(sigma, 1e-6)
    sqrt_t = math.sqrt(t_eff)

    d1 = (math.log(spot / strike) + (r - q + 0.5 * sigma_eff * sigma_eff) * t_eff) / (sigma_eff * sqrt_t)
    d2 = d1 - sigma_eff * sqrt_t
    disc_q = math.exp(-q * t_eff)
    disc_r = math.exp(-r * t_eff)
    pdf_d1 = _STD_NORMAL.pdf(d1)

    gamma = (disc_q * pdf_d1) / (spot * sigma_eff * sqrt_t)
    vega = spot * disc_q * pdf_d1 * sqrt_t * 0.01
    charm_term = disc_q * pdf_d1 * (
        (2.0 * (r - q) * t_eff - d2 * sigma_eff * sqrt_t) / (2.0 * t_eff * sigma_eff * sqrt_t)
    )

    if opt == "call":
        cdf_d1 = _STD_NORMAL.cdf(d1)
        cdf_d2 = _STD_NORMAL.cdf(d2)
        price = spot * disc_q * cdf_d1 - strike * disc_r * cdf_d2
        delta = disc_q * cdf_d1
        theta_ann = (
            -(spot * disc_q * pdf_d1 * sigma_eff) / (2.0 * sqrt_t)
            - r * strike * disc_r * cdf_d2
            + q * spot * disc_q * cdf_d1
        )
        d_delta_d_t = -q * disc_q * cdf_d1 + charm_term
    else:
        cdf_neg_d1 = _STD_NORMAL.cdf(-d1)
        cdf_neg_d2 = _STD_NORMAL.cdf(-d2)
        price = strike * disc_r * cdf_neg_d2 - spot * disc_q * cdf_neg_d1
        delta = disc_q * (_STD_NORMAL.cdf(d1) - 1.0)
        theta_ann = (
            -(spot * disc_q * pdf_d1 * sigma_eff) / (2.0 * sqrt_t)
            + r * strike * disc_r * cdf_neg_d2
            - q * spot * disc_q * cdf_neg_d1
        )
        d_delta_d_t = q * disc_q * cdf_neg_d1 + charm_term

    return {
        "price": price,
        "delta": delta,
        "gamma": gamma,
        "theta": theta_ann / 365.0,
        "vega": vega,
        "charm": -d_delta_d_t / 365.0,
    }


def implied_volatility(
    market_price: float,
    spot: float,
    strike: float,
    t: float,
    r: float,
    option_type: str = "call",
    q: float = 0.0,
    *,
    low_sigma: float = 0.01,
    high_sigma: float = 5.0,
    iterations: int = 40,
) -> float | None:
    """二分法由選擇權市價反推 Black-Scholes 隱含波動率（小數，如 0.22 代表 22%）。"""
    if market_price <= 0 or spot <= 0 or strike <= 0:
        return None
    opt = normalize_option_type(option_type)
    t_eff = max(t, _MIN_T_YEARS)
    intrinsic = (
        max(spot * math.exp(-q * t_eff) - strike * math.exp(-r * t_eff), 0.0)
        if opt == "call"
        else max(strike * math.exp(-r * t_eff) - spot * math.exp(-q * t_eff), 0.0)
    )
    if market_price <= intrinsic + 1e-6:
        return None
    p_low = bs_price(spot, strike, t_eff, r, low_sigma, opt, q)
    p_high = bs_price(spot, strike, t_eff, r, high_sigma, opt, q)
    if market_price < p_low or market_price > p_high:
        return None
    lo, hi = low_sigma, high_sigma
    for _ in range(iterations):
        mid = 0.5 * (lo + hi)
        p_mid = bs_price(spot, strike, t_eff, r, mid, opt, q)
        if abs(p_mid - market_price) < 1e-5:
            return mid
        if p_mid < market_price:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def compute_max_pain(rows: Iterable[Mapping[str, Any]]) -> float | None:
    """計算使 Call + Put 買方總結算內含價值最小之 Max Pain 履約價。"""
    row_list = list(rows)
    if not row_list:
        return None
    strikes = sorted({float(r["strike"]) for r in row_list if (r.get("oi") or 0) > 0})
    if not strikes:
        strikes = sorted({float(r["strike"]) for r in row_list})
    if not strikes:
        return None
    min_pain = float("inf")
    best_strike: float | None = None
    for settle in strikes:
        pain = 0.0
        for r in row_list:
            oi = r.get("oi") or 0
            if oi <= 0:
                continue
            k = float(r["strike"])
            pain += oi * (max(settle - k, 0.0) if r["option_type"] == "call" else max(k - settle, 0.0))
        if pain < min_pain:
            min_pain = pain
            best_strike = settle
    if best_strike is None:
        return None
    return round(best_strike) if best_strike.is_integer() else round(best_strike, 2)


def find_zero_gamma_level(
    spot: float,
    gex_at_spot_fn: Callable[[float], float],
    *,
    band_pct: float = 0.15,
    steps: int = 30,
    int_threshold: float | None = 500.0,
) -> float | None:
    """掃描 spot ±band_pct 區間，線性內插找出距離 spot 最近之 Net GEX = 0 翻轉點。"""
    if spot <= 0 or steps <= 0:
        return None
    low = max(0.5, spot * (1.0 - band_pct))
    high = spot * (1.0 + band_pct)
    step_size = (high - low) / steps
    prev_s = low
    prev_gex = gex_at_spot_fn(prev_s)
    best_cross: float | None = None
    min_dist = float("inf")
    for i in range(1, steps + 1):
        curr_s = low + i * step_size
        curr_gex = gex_at_spot_fn(curr_s)
        if prev_gex * curr_gex <= 0 and (prev_gex != 0 or curr_gex != 0):
            denom = abs(prev_gex) + abs(curr_gex)
            frac = abs(prev_gex) / denom if denom > 0 else 0.5
            cross = prev_s + frac * step_size
            if abs(cross - spot) < min_dist:
                min_dist = abs(cross - spot)
                best_cross = round(cross) if (int_threshold is not None and cross >= int_threshold) else round(cross, 2)
        prev_s, prev_gex = curr_s, curr_gex
    return best_cross


# ── 二、期交所公開資料純函式解析（100% 離線可測） ─────────────────────────────

def _decode_bytes(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "cp950", "big5"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def parse_taifex_opt_daily(
    raw: bytes,
    *,
    contract: str = "TXO",
    target_month: str | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """解析期交所 OpenAPI DailyMarketReportOpt（支援 JSON 陣列與 CSV），回傳 (YYYY-MM-DD, 正規化列)。"""
    text = _decode_bytes(raw).strip()
    if not text:
        return "", []
    if text.startswith(("[", "{")):
        parsed_obj = json.loads(text)
        raw_rows = parsed_obj if isinstance(parsed_obj, list) else parsed_obj.get("data", [])
    else:
        raw_rows = list(csv.DictReader(io.StringIO(text)))

    cid = contract.strip().upper()
    t_month = target_month.strip().upper() if target_month else None
    latest_date = ""
    out: list[dict[str, Any]] = []

    for row in raw_rows:
        if not isinstance(row, dict):
            continue
        row_contract = str(
            row.get("Contract") or row.get("ContractID") or row.get("CommodityID") or ""
        ).strip().upper()
        if cid and row_contract != cid:
            continue
        session = str(row.get("TradingSession", "一般") or "").strip()
        if session not in ("一般", ""):
            continue
        cm = str(row.get("ContractMonth(Week)") or row.get("ContractMonth") or "").strip().upper()
        if t_month and cm != t_month:
            continue

        strike = num(row.get("StrikePrice"))
        oi_f = num(row.get("OpenInterest"))
        if strike is None or strike <= 0 or oi_f is None:
            continue
        try:
            opt_type = normalize_option_type(str(row.get("CallPut") or ""))
        except ValueError:
            continue
        expiry = parse_txo_expiry_date(cm)
        if expiry is None:
            continue

        d_raw = "".join(ch for ch in str(row.get("Date") or "") if ch.isdigit())
        if len(d_raw) == 8:
            d_iso = f"{d_raw[:4]}-{d_raw[4:6]}-{d_raw[6:8]}"
        else:
            d_iso = str(row.get("Date") or "").strip()
        latest_date = max(latest_date, d_iso)

        close_px = num(row.get("Close"))
        settle_px = num(row.get("SettlementPrice"))
        ref_px = close_px if (close_px is not None and close_px > 0) else (settle_px or 0.0)
        vol_f = num(row.get("Volume")) or 0.0

        out.append({
            "date": d_iso,
            "contract": row_contract,
            "contract_month": cm,
            "expiry": expiry,
            "strike": float(strike),
            "option_type": opt_type,
            "oi": max(round(oi_f), 0),
            "volume": max(round(vol_f), 0),
            "price": float(ref_px),
        })

    return latest_date, out


def parse_taifex_twvix(raw: bytes) -> list[dict[str, Any]]:
    """解析期交所官網免費 TWVIX 日誌文字檔（`{YYYYMM}new.txt`），回傳按日排序清單。"""
    text = _decode_bytes(raw)
    by_date: dict[str, dict[str, Any]] = {}
    for line in text.splitlines():
        s = line.strip()
        if not s or not re.match(r"^\d{8}\b", s):
            continue
        parts = re.split(r"\s+", s)
        if len(parts) < 3:
            continue
        d_raw = parts[0]
        v_close = num(parts[2])
        v_avg = num(parts[3]) if len(parts) >= 4 else v_close
        if v_close is None or v_close <= 0:
            continue
        d_iso = f"{d_raw[:4]}-{d_raw[4:6]}-{d_raw[6:8]}"
        by_date[d_iso] = {
            "date": d_iso,
            "twvix": round(float(v_close), 2),
            "avg_twvix": round(float(v_avg), 2) if v_avg is not None else round(float(v_close), 2),
        }
    return [by_date[d] for d in sorted(by_date)]


# ── 三、GEX 核心計算引擎（純函式） ────────────────────────────────────────────

def _infer_spot_from_parity(rows: list[dict[str, Any]]) -> float | None:
    if not rows:
        return None
    nearest_expiry = min(r["expiry"] for r in rows)
    by_strike: dict[float, dict[str, float]] = {}
    for r in rows:
        if r["expiry"] != nearest_expiry or (r.get("price") or 0) <= 0:
            continue
        by_strike.setdefault(r["strike"], {})[r["option_type"]] = float(r["price"])
    best_diff = float("inf")
    inferred: float | None = None
    for strike, pair in by_strike.items():
        if "call" in pair and "put" in pair:
            diff = abs(pair["call"] - pair["put"])
            if diff < best_diff:
                best_diff = diff
                inferred = strike + (pair["call"] - pair["put"])
    return round(inferred, 2) if inferred is not None else None


def _infer_atm_iv_pct(rows: list[dict[str, Any]], spot: float, now_dt: dt.datetime) -> float | None:
    cands = [r for r in rows if (r.get("price") or 0) > 0 and (r.get("strike") or 0) > 0]
    if not cands or spot <= 0:
        return None
    cands.sort(key=lambda r: abs(r["strike"] - spot))
    ivs: list[float] = []
    for r in cands[:6]:
        t_yrs = estimate_time_to_expiry_years(r["expiry"], now=now_dt)
        iv = implied_volatility(float(r["price"]), spot, float(r["strike"]), t_yrs, RISK_FREE_RATE, r["option_type"])
        if iv is not None and 0.03 <= iv <= 3.0:
            ivs.append(iv * 100.0)
    return round(sum(ivs) / len(ivs), 2) if ivs else None


def _compute_net_gex_at_spot(
    rows: list[dict[str, Any]],
    spot: float,
    sigma: float,
    now_dt: dt.datetime,
    *,
    r: float = RISK_FREE_RATE,
    multiplier: float = TXO_MULTIPLIER,
) -> tuple[float, float, float, float]:
    """計算指定點位下之 (net_gex_100m, call_gex_100m, put_gex_100m, charm_txf_lots)。"""
    call_gex = 0.0
    put_gex = 0.0
    charm_delta_val = 0.0
    scale = (spot * spot * 0.01 * multiplier) / 1e8
    for row in rows:
        oi = row.get("oi") or 0
        if oi <= 0:
            continue
        t_yrs = estimate_time_to_expiry_years(row["expiry"], now=now_dt)
        g = bs_greeks(spot, float(row["strike"]), t_yrs, r, sigma, row["option_type"])
        val = oi * g["gamma"] * scale
        if row["option_type"] == "call":
            call_gex += val
            charm_delta_val -= oi * g["charm"]
        else:
            put_gex -= val
            charm_delta_val += oi * g["charm"]
    charm_txf = charm_delta_val * (multiplier / TXF_MULTIPLIER)
    return call_gex + put_gex, call_gex, put_gex, charm_txf


def _is_contract_expired(expiry: dt.date, ref_now: dt.datetime) -> bool:
    """判定台指選／個股選於 ref_now（Asia/Taipei）是否已於結算日 13:30 結算到期。"""
    now_tpe = ref_now.astimezone(TAIPEI_TZ) if ref_now.tzinfo else ref_now.replace(tzinfo=TAIPEI_TZ)
    settlement_dt = dt.datetime.combine(expiry, dt.time(13, 30), tzinfo=TAIPEI_TZ)
    return now_tpe >= settlement_dt


def compute_txo_gex(
    parsed_rows: list[dict[str, Any]],
    *,
    asof_date: str = "",
    spot: float | None = None,
    iv_pct: float | None = None,
    iv_source: str | None = None,
    now_dt: dt.datetime | None = None,
    contract: str = "TXO",
    multiplier: float = TXO_MULTIPLIER,
) -> dict[str, Any]:
    """純確定性計算選擇權造市商 GEX、Zero Gamma、Put/Call Wall、Max Pain 與 Charm。"""
    if not parsed_rows:
        return {"available": False, "error": f"查無有效 {contract} 選擇權履約價資料"}

    date_str = asof_date or max((str(r.get("date") or "") for r in parsed_rows), default="")
    if now_dt is None:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_str):
            d_ref = dt.date.fromisoformat(date_str)
            ref_now = dt.datetime.combine(d_ref, dt.time(13, 45), tzinfo=TAIPEI_TZ)
        else:
            ref_now = dt.datetime.now(TAIPEI_TZ)
    else:
        ref_now = now_dt if now_dt.tzinfo else now_dt.replace(tzinfo=TAIPEI_TZ)

    # 嚴格排除已於 13:30 結算到期之合約，防止 0DTE 到期未平倉量以保底時間扭曲 Net GEX 與體制判定
    active_rows = [r for r in parsed_rows if not _is_contract_expired(r["expiry"], ref_now)]
    expired_excluded = len(parsed_rows) - len(active_rows)
    if not active_rows:
        return {
            "available": False,
            "error": f"{contract} 全部履約價合約皆已於 {ref_now.isoformat()} 前到期結算（剔除 {expired_excluded} 列）",
            "expired_rows_excluded": expired_excluded,
        }

    eff_spot = float(spot) if (spot is not None and spot > 0) else _infer_spot_from_parity(active_rows)
    if eff_spot is None or eff_spot <= 0:
        return {"available": False, "error": f"無法取得或由 Put-Call Parity 推算 {contract} 標的現貨價"}

    nearest_expiry = min(r["expiry"] for r in active_rows)
    nearest_contracts = sorted({r["contract_month"] for r in active_rows if r["expiry"] == nearest_expiry})
    nearest_rows = [r for r in active_rows if r["expiry"] == nearest_expiry]

    if iv_pct is not None and iv_pct > 0:
        eff_iv = float(iv_pct)
        eff_iv_src = iv_source or ("TAIFEX TWVIX" if contract == "TXO" else "指定波動率")
    else:
        eff_iv = _infer_atm_iv_pct(nearest_rows, eff_spot, ref_now)
        eff_iv_src = "價平選擇權市價反推（BS IV）"

    if eff_iv is None or eff_iv <= 0:
        return {"available": False, "error": f"無法取得或反推 {contract} 有效隱含波動率"}
    sigma = eff_iv / 100.0

    net_gex, call_gex, put_gex, charm_txf = _compute_net_gex_at_spot(
        active_rows, eff_spot, sigma, ref_now, multiplier=multiplier
    )
    near_net_gex, _, _, near_charm_txf = _compute_net_gex_at_spot(
        nearest_rows, eff_spot, sigma, ref_now, multiplier=multiplier
    )
    zero_gamma = find_zero_gamma_level(
        eff_spot,
        lambda s: _compute_net_gex_at_spot(active_rows, s, sigma, ref_now, multiplier=multiplier)[0],
        int_threshold=500.0,
    )

    # 彙總各履約價 OI 與 GEX，辨識 Call Wall / Put Wall
    scale = (eff_spot * eff_spot * 0.01 * multiplier) / 1e8
    by_k: dict[int | float, dict[str, Any]] = {}
    total_oi = 0
    for row in active_rows:
        oi = row.get("oi") or 0
        k_f = float(row["strike"])
        k_key: int | float = round(k_f) if k_f.is_integer() else round(k_f, 2)
        slot = by_k.setdefault(k_key, {"strike": k_key, "call_oi": 0, "put_oi": 0, "net_gex_100m": 0.0})
        total_oi += oi
        if oi > 0:
            t_yrs = estimate_time_to_expiry_years(row["expiry"], now=ref_now)
            g = bs_greeks(eff_spot, k_f, t_yrs, RISK_FREE_RATE, sigma, row["option_type"])
            gv = oi * g["gamma"] * scale
            if row["option_type"] == "call":
                slot["call_oi"] += oi
                slot["net_gex_100m"] += gv
            else:
                slot["put_oi"] += oi
                slot["net_gex_100m"] -= gv

    strikes_list = sorted(by_k.values(), key=lambda x: x["strike"])
    call_wall_row = max(strikes_list, key=lambda x: x["call_oi"], default=None)
    put_wall_row = max(strikes_list, key=lambda x: x["put_oi"], default=None)
    call_wall = call_wall_row["strike"] if (call_wall_row and call_wall_row["call_oi"] > 0) else None
    put_wall = put_wall_row["strike"] if (put_wall_row and put_wall_row["put_oi"] > 0) else None
    max_pain = compute_max_pain(nearest_rows)

    if net_gex >= 0:
        regime = "POSITIVE_GAMMA"
        regime_zh = "正 Gamma（波動收斂／區間釘盤體制）"
        hedging_note = "依標準造市商模型，正 Gamma 區間內對沖盤偏向逆勢調節，短線波動度傾向收斂。"
    else:
        regime = "NEGATIVE_GAMMA"
        regime_zh = "負 Gamma（波動放大／順勢發散體制）"
        hedging_note = "依標準造市商模型，負 Gamma 區間內對沖盤偏向順勢調整，價格跌破關鍵 Put Wall 或急拉時波動易放大。"

    dist_zg_pct = round((eff_spot / zero_gamma - 1.0) * 100.0, 2) if (zero_gamma and zero_gamma > 0) else None
    dist_cw_pct = round((call_wall / eff_spot - 1.0) * 100.0, 2) if (call_wall and eff_spot > 0) else None
    dist_pw_pct = round((eff_spot / put_wall - 1.0) * 100.0, 2) if (put_wall and put_wall > 0) else None

    near_strikes = [
        {
            "strike": s["strike"],
            "call_oi": s["call_oi"],
            "put_oi": s["put_oi"],
            "net_gex_100m": round(s["net_gex_100m"], 4),
        }
        for s in strikes_list
        if abs(float(s["strike"]) - eff_spot) <= eff_spot * 0.05
    ]

    days_to_nearest = max((nearest_expiry - ref_now.date()).days, 0)
    return {
        "available": True,
        "date": date_str,
        "contract": contract,
        "source": f"TAIFEX OpenAPI ({contract}) + {eff_iv_src}",
        "spot": round(eff_spot, 2),
        "iv_pct": round(eff_iv, 2),
        "iv_source": eff_iv_src,
        "total_oi": total_oi,
        "expired_rows_excluded": expired_excluded,
        "net_gex_100m": round(net_gex, 4),
        "call_gex_100m": round(call_gex, 4),
        "put_gex_100m": round(put_gex, 4),
        "charm_txf_lots": round(charm_txf, 1),
        "regime": regime,
        "regime_zh": regime_zh,
        "hedging_note": hedging_note,
        "zero_gamma_level": zero_gamma,
        "call_wall": call_wall,
        "put_wall": put_wall,
        "max_pain": max_pain,
        "dist_to_zero_gamma_pct": dist_zg_pct,
        "dist_to_call_wall_pct": dist_cw_pct,
        "dist_to_put_wall_pct": dist_pw_pct,
        "nearest_expiry": {
            "contracts": nearest_contracts,
            "expiry_date": nearest_expiry.isoformat(),
            "days_to_expiry": days_to_nearest,
            "is_settlement_day": days_to_nearest == 0,
            "net_gex_100m": round(near_net_gex, 4),
            "charm_txf_lots": round(near_charm_txf, 1),
            "max_pain": max_pain,
        },
        "near_strikes": near_strikes,
        "disclaimer": DISCLAIMER,
    }


# ── 四、官方公開資料抓取、同步與本機毫秒級讀取 ────────────────────────────────

def fetch_latest_twvix(
    http: PublicHttp | None = None,
    *,
    today: dt.date | None = None,
    months: int = 2,
) -> list[dict[str, Any]]:
    """透過 PublicHttp 抓取期交所官網最近 N 個月免費 TWVIX 日誌（無資料月份靜默跳過）。"""
    http = http or PublicHttp()
    ref = today or dt.date.today()
    y, m = ref.year, ref.month
    all_rows: dict[str, dict[str, Any]] = {}
    for i in range(max(1, months)):
        yyyymm = f"{y:04d}{m:02d}"
        url = TAIFEX_TWVIX_URL_TMPL.format(yyyymm=yyyymm)
        ttl = 6 * 3600 if i == 0 else None
        try:
            raw, _ = http.fetch(url, ttl=ttl)
            for r in parse_taifex_twvix(raw):
                all_rows[r["date"]] = r
        except Exception as err:  # noqa: BLE001
            # 月初或假日當月檔案尚未產生時屬正常現象，退回上月日誌
            _ = err
        y, m = (y, m - 1) if m > 1 else (y - 1, 12)
    return [all_rows[d] for d in sorted(all_rows)]


def fetch_txo_gex(
    store: Store | None = None,
    *,
    http: PublicHttp | None = None,
    contract: str = "TXO",
    target_month: str | None = None,
    spot: float | None = None,
    iv_pct: float | None = None,
    today: dt.date | None = None,
) -> dict[str, Any]:
    """從期交所免費公開端點抓取選擇權未平倉量與 TWVIX，計算完整造市商 GEX 快照。"""
    http = http or PublicHttp()
    raw_opt, _ = http.fetch(TAIFEX_OPT_DAILY_URL, ttl=6 * 3600)
    asof_date, parsed = parse_taifex_opt_daily(raw_opt, contract=contract, target_month=target_month)
    if not parsed:
        return {"available": False, "error": f"期交所 DailyMarketReportOpt 查無 {contract} 有效資料"}

    eff_spot = spot
    if eff_spot is None and contract.upper() == "TXO" and store is not None:
        r_tx = store.db.execute(
            "SELECT close FROM taiex WHERE date<=? AND close>0 ORDER BY date DESC LIMIT 1",
            (asof_date or "9999-12-31",),
        ).fetchone()
        if r_tx is not None:
            eff_spot = float(r_tx["close"])

    eff_iv = iv_pct
    eff_iv_src = None
    eligible_twvix: list[dict[str, Any]] = []
    if eff_iv is None and contract.upper() == "TXO":
        twvix_rows = fetch_latest_twvix(http, today=today, months=2)
        eligible_twvix = [r for r in twvix_rows if not asof_date or r["date"] <= asof_date]
        if eligible_twvix:
            matched = eligible_twvix[-1]
            eff_iv = matched["twvix"]
            eff_iv_src = f"TAIFEX TWVIX ({matched['date']})"

    mult = TXO_MULTIPLIER if contract.upper() == "TXO" else STOCK_OPT_MULTIPLIER
    res = compute_txo_gex(
        parsed,
        asof_date=asof_date,
        spot=eff_spot,
        iv_pct=eff_iv,
        iv_source=eff_iv_src,
        contract=contract.upper(),
        multiplier=mult,
    )
    if eligible_twvix:
        res["twvix_history"] = eligible_twvix[-10:]
    return res


def sync_txo_gex_to_store(
    store: Store,
    *,
    http: PublicHttp | None = None,
    today: dt.date | None = None,
    save_snapshot: bool = False,
    snapshot_path: Path | None = None,
) -> dict[str, Any]:
    """同步最新 TXO GEX 與 TWVIX 並安全合併寫入 `market_stats`（保留既有欄位不覆蓋為 NULL）。"""
    res = fetch_txo_gex(store, http=http, contract="TXO", today=today)
    if not res.get("available"):
        return res

    d_iso = res.get("date")
    if d_iso and re.fullmatch(r"\d{4}-\d{2}-\d{2}", d_iso):
        existing_row = store.db.execute("SELECT * FROM market_stats WHERE date=?", (d_iso,)).fetchone()
        base = dict(existing_row) if existing_row else {"date": d_iso}
        patch = {
            "txo_net_gex_100m": res.get("net_gex_100m"),
            "txo_zero_gamma": res.get("zero_gamma_level"),
            "txo_call_wall": res.get("call_wall"),
            "txo_put_wall": res.get("put_wall"),
            "txo_max_pain": res.get("max_pain"),
            "txo_charm_txf": res.get("charm_txf_lots"),
            "twvix": res.get("iv_pct") if "TWVIX" in str(res.get("iv_source") or "") else None,
        }
        for k, v in patch.items():
            if v is not None:
                base[k] = v
        src_tag = TAIFEX_OPT_DAILY_URL
        if base.get("src") and src_tag not in str(base["src"]):
            base["src"] = f"{base['src']} ; {src_tag}"
        elif not base.get("src"):
            base["src"] = src_tag
        store.upsert("market_stats", [base])

        # 若同時取得多日 TWVIX，一併補齊近幾日 market_stats 的 twvix 欄位（只寫已存在列或新列）
        for tr in (res.get("twvix_history") or [])[-10:]:
            td = tr["date"]
            ex_t = store.db.execute("SELECT * FROM market_stats WHERE date=?", (td,)).fetchone()
            if ex_t:
                row_t = dict(ex_t)
                if row_t.get("twvix") is None:
                    row_t["twvix"] = tr["twvix"]
                    store.upsert("market_stats", [row_t])

    if save_snapshot:
        dest = snapshot_path or GEX_SNAPSHOT_PATH
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
    return res


def load_latest_gex_from_store(store: Store) -> dict[str, Any]:
    """毫秒級自本機 `market_stats`（零連網）讀取最新 TXO 造市商 GEX 與 TWVIX 摘要（對舊 DB 向後相容）。"""
    cols = {r[1] for r in store.db.execute("PRAGMA table_info(market_stats)")}
    if "txo_net_gex_100m" not in cols:
        return {"available": False, "note": "尚未同步 TXO GEX（執行 regime --update 或 options_gex --update）"}
    row = store.db.execute(
        "SELECT date, txo_net_gex_100m, txo_zero_gamma, txo_call_wall, txo_put_wall, "
        "txo_max_pain, txo_charm_txf, twvix FROM market_stats "
        "WHERE txo_net_gex_100m IS NOT NULL ORDER BY date DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return {"available": False, "note": "尚未同步 TXO GEX（執行 regime --update 或 options_gex --update）"}
    d = dict(row)
    net_gex = float(d["txo_net_gex_100m"])
    zg = d.get("txo_zero_gamma")
    cw = d.get("txo_call_wall")
    pw = d.get("txo_put_wall")
    mp = d.get("txo_max_pain")
    charm = d.get("txo_charm_txf")
    twvix = d.get("twvix")

    tx_row = store.db.execute(
        "SELECT close FROM taiex WHERE date<=? AND close>0 ORDER BY date DESC LIMIT 1",
        (d["date"],),
    ).fetchone()
    spot = float(tx_row["close"]) if tx_row else None

    if net_gex >= 0:
        regime = "POSITIVE_GAMMA"
        regime_zh = "正 Gamma（波動收斂／區間釘盤體制）"
    else:
        regime = "NEGATIVE_GAMMA"
        regime_zh = "負 Gamma（波動放大／順勢發散體制）"

    return {
        "available": True,
        "date": d["date"],
        "spot": round(spot, 2) if spot is not None else None,
        "twvix": twvix,
        "net_gex_100m": round(net_gex, 4),
        "regime": regime,
        "regime_zh": regime_zh,
        "zero_gamma_level": zg,
        "call_wall": cw,
        "put_wall": pw,
        "max_pain": mp,
        "charm_txf_lots": charm,
        "dist_to_zero_gamma_pct": round((spot / zg - 1.0) * 100.0, 2) if (spot and zg) else None,
        "source": "TAIFEX OpenAPI (DailyMarketReportOpt) + TWVIX",
    }


def format_gex_markdown(res: dict[str, Any]) -> str:
    if not res.get("available"):
        return f"無法產生選擇權 GEX 報告：{res.get('error') or res.get('note') or '尚無資料'}"
    na = lambda v, suf="": "—" if v is None else f"{v}{suf}"
    L = [
        f"# 臺指選擇權（{res.get('contract', 'TXO')}）造市商 Gamma 曝險報告（{res.get('date') or '—'}）",
        "",
        f"- **Gamma 體制**：**{res.get('regime_zh') or res.get('regime')}**",
        f"- **全市場 Net GEX**：`{res['net_gex_100m']:+.2f}` 億元／每變動 1%（Call GEX `{na(res.get('call_gex_100m'))}`｜Put GEX `{na(res.get('put_gex_100m'))}`）",
        f"- **基準點位與波動率**：現貨 `{na(res.get('spot'))}`｜波動率 `{na(res.get('iv_pct') or res.get('twvix'), '%')}`（{res.get('iv_source') or 'TWVIX'}）",
        f"- **關鍵水位**：Zero Gamma `{na(res.get('zero_gamma_level'))}`（距現貨 `{na(res.get('dist_to_zero_gamma_pct'), '%')}`）｜Call Wall `{na(res.get('call_wall'))}`｜Put Wall `{na(res.get('put_wall'))}`｜Max Pain `{na(res.get('max_pain'))}`",
        f"- **Charm 曝險估算**：約 `{na(res.get('charm_txf_lots'), ' 口大台')}`",
    ]
    if res.get("hedging_note"):
        L.append(f"- **微結構判讀**：{res['hedging_note']}")
    ne = res.get("nearest_expiry")
    if isinstance(ne, dict) and ne.get("expiry_date"):
        L.append(
            f"- **最近期結算契約**：`{', '.join(ne.get('contracts') or [])}`（結算日 {ne['expiry_date']}，剩 {ne['days_to_expiry']} 天，近月 Net GEX `{ne['net_gex_100m']:+.2f}` 億）"
        )
    L += ["", f"*{res.get('disclaimer', DISCLAIMER)}*"]
    return "\n".join(L)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="臺指選擇權（TXO）造市商 Gamma 曝險（GEX）引擎")
    ap.add_argument("--update", action="store_true", help="由期交所免費公開端點同步最新 TXO + TWVIX 並寫入本機資料庫")
    ap.add_argument("--contract", default="TXO", help="選擇權契約代號（預設 TXO）")
    ap.add_argument("--month", default=None, help="選填：指定契約月份／週別（如 202612 或 202612W2）")
    ap.add_argument("--spot", type=float, default=None, help="選填：手動指定標的現貨點位")
    ap.add_argument("--iv", type=float, default=None, help="選填：手動指定隱含波動率 (%%)")
    ap.add_argument("--format", choices=("markdown", "json"), default="markdown")
    a = ap.parse_args(argv)

    store = Store(readonly=not a.update)
    try:
        if a.update and a.contract.upper() == "TXO" and not a.month and a.spot is None and a.iv is None:
            res = sync_txo_gex_to_store(store, save_snapshot=True)
        elif a.update or a.contract.upper() != "TXO" or a.month or a.spot is not None or a.iv is not None:
            res = fetch_txo_gex(store, contract=a.contract, target_month=a.month, spot=a.spot, iv_pct=a.iv)
        else:
            res = load_latest_gex_from_store(store)
    finally:
        store.db.close()

    if a.format == "json":
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(format_gex_markdown(res))
    return 0


if __name__ == "__main__":
    sys.exit(main())
