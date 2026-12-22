"""UAnalyze 6.0 v15 造市商微結構、Vanna/Charm 與機械資金流引擎（`holdings/dealer_microstructure_engine.py`）。

直接串接並升級專案既有之 `holdings/options_gex.py`（臺指選 TXO GEX 與 Black-Scholes 數學核心），
補齊高階衍生品微結構與非基本面機械資金流定量估算：
1. Closed-form Black-Scholes Vanna（∂Delta/∂σ）：量化 VIX/TWVIX 急降或急升迫使造市商回補/拋售期貨的金額。
2. 既有 TXO Net GEX / Zero-Gamma 翻轉點 / Charm 衰減曝險整合。
3. 槓桿 ETF 尾盤機械再平衡公式：`Rebalance_Flow = AUM * L * (L - 1) * r` 與年化波動率損耗 `0.5 * L * (L - 1) * σ^2`。
4. 市場寬度背離偵測（指數漲幅 vs. 中位數個股報酬、上漲家數比例、站上 50 日均線比例）。
5. 機械資金視窗行事曆（美股四巫日、台指選月結算日、美企財報回購靜默期）。
"""
from __future__ import annotations

import calendar
import datetime as dt
import json
import math
from pathlib import Path
from statistics import NormalDist
from typing import Any

from .options_gex import GEX_SNAPSHOT_PATH, bs_greeks, estimate_time_to_expiry_years, normalize_option_type, parse_txo_expiry_date

_STD_NORMAL = NormalDist()
_MIN_T_YEARS = 1.0 / (365.0 * 24.0)

DEFAULT_MICROSTRUCTURE_INPUT: dict[str, Any] = {
    "as_of_date": "2026-12-18",
    "txo_net_gex_twd_bn": 12.5,
    "txo_zero_gamma_level": 22850.0,
    "txo_spot": 23100.0,
    "txo_charm_txf_contracts": 420.0,
    "vix_level": 17.8,
    "vix_2d_change": -1.2,
    "breadth": {
        "index_return_pct": 0.65,
        "median_stock_return_pct": 0.28,
        "pct_above_50ma": 54.0,
        "advance_ratio_pct": 56.0,
    },
    "leveraged_etfs": [
        {"ticker": "TQQQ", "aum_usd_bn": 24.0, "leverage": 3.0, "daily_return_pct": 0.9, "annual_vol_pct": 24.0},
        {"ticker": "SOXL", "aum_usd_bn": 12.5, "leverage": 3.0, "daily_return_pct": 1.4, "annual_vol_pct": 38.0},
    ],
}


def bs_vanna(
    spot: float,
    strike: float,
    t: float,
    r: float,
    sigma: float,
    q: float = 0.0,
) -> float:
    """Black-Scholes 封閉解 Vanna（∂Delta/∂σ = -e^{-qT} φ(d1) * d2 / σ），回傳每 1% IV 變動之 Delta 變化。"""
    if spot <= 0 or strike <= 0:
        raise ValueError("spot 與 strike 必須為正數")
    t_eff = max(t, _MIN_T_YEARS)
    sigma_eff = max(sigma, 1e-6)
    sqrt_t = math.sqrt(t_eff)
    d1 = (math.log(spot / strike) + (r - q + 0.5 * sigma_eff * sigma_eff) * t_eff) / (sigma_eff * sqrt_t)
    d2 = d1 - sigma_eff * sqrt_t
    disc_q = math.exp(-q * t_eff)
    vanna_per_unit = -disc_q * _STD_NORMAL.pdf(d1) * d2 / sigma_eff
    # 轉為每 1 個百分點（0.01）隱含波動率變動之 Delta 變動
    return vanna_per_unit * 0.01


def compute_option_vanna_charm_flow(
    contracts: list[dict[str, Any]],
    spot: float,
    vix_change_pts: float = -2.0,
    r: float = 0.015,
    multiplier: float = 50.0,
) -> dict[str, float]:
    """依選擇權未平倉清單計算造市商 Vanna 對沖流（因波動率變動）與 Charm 流（因時間衰減）。

    標準造市商假設：造市商做多買權（+1）、賣出賣權（-1）；當客戶持有大量 OTM Put 且波動率下降時，
    造市商原持有的期貨空單對沖需求減少，必須買回期貨形成順風機械買盤。
    """
    if spot <= 0 or not contracts:
        return {"vanna_hedge_notional": 0.0, "charm_hedge_notional": 0.0, "net_gex_per_1pct": 0.0}

    total_vanna_notional = 0.0
    total_charm_notional = 0.0
    total_gex_1pct = 0.0

    for c in contracts:
        try:
            opt_type = normalize_option_type(str(c.get("option_type") or c.get("type") or "call"))
            strike = float(c["strike"])
            t = max(float(c.get("t_years", 14.0 / 365.0)), _MIN_T_YEARS)
            sigma = max(float(c.get("iv", 0.20)), 0.01)
            oi = max(0.0, float(c.get("oi", 0.0)))
        except (KeyError, TypeError, ValueError):
            continue
        if strike <= 0 or oi <= 0:
            continue

        sign = 1.0 if opt_type == "call" else -1.0
        greeks = bs_greeks(spot, strike, t, r, sigma, option_type=opt_type)
        vanna_1pct = bs_vanna(spot, strike, t, r, sigma)

        # GEX per 1% spot move
        total_gex_1pct += sign * greeks["gamma"] * oi * multiplier * (spot * spot) * 0.01
        # Vanna flow when IV moves by vix_change_pts (1 pt ≈ 1% IV)
        # 造市商部位 Delta 變化 ΔDelta_dealer = sign * vanna_1pct * vix_change_pts；對沖需反向操作 -ΔDelta_dealer
        dealer_delta_chg = sign * vanna_1pct * vix_change_pts
        total_vanna_notional += (-dealer_delta_chg) * oi * multiplier * spot
        # Charm flow (1 day decay)
        charm_day = float(greeks.get("charm", 0.0))
        total_charm_notional += (-sign * charm_day) * oi * multiplier * spot

    return {
        "vanna_hedge_notional": round(total_vanna_notional, 2),
        "charm_hedge_notional": round(total_charm_notional, 2),
        "net_gex_per_1pct": round(total_gex_1pct, 2),
    }


def compute_leveraged_etf_rebalance(
    etfs: list[dict[str, Any]],
) -> dict[str, Any]:
    """計算槓桿 ETF 尾盤機械再平衡金額與年化波動率損耗（Volatility Drag）。

    單日尾盤強制再平衡金額 = AUM * L * (L - 1) * r
    年化波動率複利損耗 ≈ 0.5 * L * (L - 1) * σ^2（即使標的指數一年後回到原點仍必然虧損）
    """
    total_rebalance_bn = 0.0
    details: list[dict[str, Any]] = []
    max_drag_pct = 0.0

    for item in etfs or []:
        if not isinstance(item, dict):
            continue
        aum = max(0.0, float(item.get("aum_usd_bn") or 0.0))
        lev = float(item.get("leverage") or 1.0)
        ret = float(item.get("daily_return_pct") or 0.0) / 100.0
        raw_vol = item.get("annual_vol_pct")
        vol = max(0.0, 20.0 if raw_vol is None else float(raw_vol)) / 100.0
        if aum <= 0 or (0.0 <= lev <= 1.0):
            continue

        rebal_bn = aum * lev * (lev - 1.0) * ret
        # 連續複利波動率衰減近似：1 - exp(-0.5 * L * (L - 1) * σ^2)
        drag_pct = (1.0 - math.exp(-0.5 * lev * (lev - 1.0) * (vol * vol))) * 100.0
        total_rebalance_bn += rebal_bn
        max_drag_pct = max(max_drag_pct, drag_pct)
        details.append({
            "ticker": str(item.get("ticker") or "ETF"),
            "leverage": lev,
            "rebalance_flow_usd_bn": round(rebal_bn, 3),
            "annual_vol_drag_pct": round(drag_pct, 2),
        })

    return {
        "total_eod_rebalance_usd_bn": round(total_rebalance_bn, 3),
        "max_annual_vol_drag_pct": round(max_drag_pct, 2),
        "etf_breakdown": details,
    }


def compute_breadth_divergence(
    index_return_pct: float,
    median_stock_return_pct: float,
    pct_above_50ma: float,
    advance_ratio_pct: float,
) -> dict[str, Any]:
    """偵測市場寬度結構性背離（權重股拉指數但多數個股下跌、或站上 50MA 比例過低）。"""
    spread = index_return_pct - median_stock_return_pct
    fragile_rally = (index_return_pct > 0.3 and advance_ratio_pct < 42.0 and median_stock_return_pct < 0.0)
    narrow_breadth = pct_above_50ma < 35.0

    if fragile_rally and narrow_breadth:
        state = "SEVERE_BREADTH_DIVERGENCE"
    elif fragile_rally or narrow_breadth or spread >= 2.0:
        state = "NARROW_TOP_HEAVY"
    elif pct_above_50ma >= 55.0 and advance_ratio_pct >= 55.0:
        state = "HEALTHY_BROAD_PARTICIPATION"
    else:
        state = "NEUTRAL"

    return {
        "index_vs_median_spread_pct": round(spread, 2),
        "pct_above_50ma": round(pct_above_50ma, 1),
        "advance_ratio_pct": round(advance_ratio_pct, 1),
        "fragile_rally_flag": fragile_rally,
        "state": state,
    }


def _nth_weekday(year: int, month: int, weekday: int, nth: int) -> dt.date:
    first_wd, days_in_month = calendar.monthrange(year, month)
    offset = (weekday - first_wd) % 7
    day = 1 + offset + (nth - 1) * 7
    return dt.date(year, month, min(day, days_in_month))


def detect_mechanical_window(as_of: dt.date | str | None = None) -> dict[str, Any]:
    """偵測美股四巫日、台指選月結算與美企財報回購靜默期視窗。"""
    if isinstance(as_of, str):
        try:
            d = dt.date.fromisoformat(as_of[:10])
        except ValueError:
            d = dt.date.today()
    elif isinstance(as_of, dt.date):
        d = as_of
    else:
        d = dt.date.today()

    flags: list[str] = []
    # 美股四巫日（3/6/9/12 月第 3 個週五，前後 2 天內警示）
    if d.month in (3, 6, 9, 12):
        qw = _nth_weekday(d.year, d.month, 4, 3)
        if abs((d - qw).days) <= 2:
            flags.append("US_QUADRUPLE_WITCHING_WINDOW")

    # 台指選月結算日（每月第 3 個週三，前後 1 天內警示）
    txo_exp = _nth_weekday(d.year, d.month, 2, 3)
    if abs((d - txo_exp).days) <= 1:
        flags.append("TXO_MONTHLY_SETTLEMENT_WINDOW")

    # 美股財報前企業回購靜默期（1/4/7/10 月 1–22 日，以及 3/6/9/12 月最後 5 日）
    if (d.month in (1, 4, 7, 10) and 1 <= d.day <= 22) or (d.month in (3, 6, 9, 12) and d.day >= 26):
        flags.append("CORPORATE_BUYBACK_BLACKOUT_WINDOW")

    return {
        "as_of_date": d.isoformat(),
        "mechanical_window_active": bool(flags),
        "active_flags": flags,
    }



TAIFEX_DAILY_OPT_URL = "https://openapi.taifex.com.tw/v1/DailyMarketReportOpt"
_TAIFEX_MAX_BYTES = 25 * 1024 * 1024


def _bs_gamma_txo(S: float, K: float, T: float, r: float, sigma: float) -> float:
    if S <= 0 or K <= 0 or T <= 0 or sigma <= 0:
        return 0.0
    sqrt_t = math.sqrt(T)
    d1 = (math.log(S / K) + (r + 0.5 * sigma * sigma) * T) / (sigma * sqrt_t)
    pdf = math.exp(-0.5 * d1 * d1) / math.sqrt(2.0 * math.pi)
    return pdf / (S * sigma * sqrt_t)


def parse_taifex_txo_lines(
    lines: Any,
    *,
    spot_hint: float | None = None,
    iv_annual: float = 0.18,
    dte_days: int | None = None,
) -> dict[str, Any] | None:
    """串流解析台灣期交所 DailyMarketReportOpt 每行 JSON，計算真實 TXO Net GEX、Black-Scholes Charm 與 Zero-Gamma 水位。"""
    by_expiry: dict[str, dict[float, dict[str, float]]] = {}
    as_of_date = ""
    skipped_unrecognized_cp = 0
    for raw in lines:
        s = raw.decode("utf-8", errors="ignore") if isinstance(raw, (bytes, bytearray)) else str(raw)
        if '"TXO"' not in s:
            continue
        s_clean = s.strip().lstrip("[").rstrip("],").strip()
        if not s_clean.startswith("{") or not s_clean.endswith("}"):
            continue
        try:
            row = json.loads(s_clean)
        except Exception:
            continue
        if str(row.get("Contract") or "").strip().upper() != "TXO":
            continue
        sess = str(row.get("TradingSession") or "").strip()
        if sess and sess != "一般":
            continue
        oi_raw = str(row.get("OpenInterest") or "0").replace(",", "").strip()
        if not oi_raw.isdigit():
            continue
        oi = int(oi_raw)
        if oi <= 0:
            continue
        try:
            strike = float(str(row.get("StrikePrice") or "0").replace(",", "").strip())
        except Exception:
            continue
        if strike <= 0:
            continue
        exp = str(row.get("ContractMonth(Week)") or "").strip()
        if not exp:
            continue
        dt_s = str(row.get("Date") or "").strip()
        if len(dt_s) == 8 and dt_s.isdigit():
            as_of_date = f"{dt_s[:4]}-{dt_s[4:6]}-{dt_s[6:8]}"
        try:
            cp_norm = normalize_option_type(str(row.get("CallPut") or "").strip())
        except ValueError:
            skipped_unrecognized_cp += 1
            continue
        if cp_norm not in ("call", "put"):
            skipped_unrecognized_cp += 1
            continue
        bucket = by_expiry.setdefault(exp, {}).setdefault(strike, {"call_oi": 0.0, "put_oi": 0.0})
        if cp_norm == "call":
            bucket["call_oi"] += float(oi)
        else:
            bucket["put_oi"] += float(oi)

    if not by_expiry:
        return None
    best_exp = max(
        by_expiry.keys(),
        key=lambda e: sum(v["call_oi"] + v["put_oi"] for v in by_expiry[e].values()),
    )
    strikes_map = by_expiry[best_exp]
    if len(strikes_map) < 5:
        return None
    chain = [
        {"strike": k, "call_oi": v["call_oi"], "put_oi": v["put_oi"]}
        for k, v in sorted(strikes_map.items())
    ]
    if spot_hint is None or spot_hint <= 0:
        tot_w = sum(x["call_oi"] + x["put_oi"] for x in chain) or 1.0
        spot = sum(x["strike"] * (x["call_oi"] + x["put_oi"]) for x in chain) / tot_w
    else:
        spot = float(spot_hint)

    # 依契約到期日與 as_of_date 動態計算剩餘時間 T（0DTE 保留盤中極小下限，不再與 1DTE 混同）
    _MIN_T_YEARS = 1.0 / 3650.0
    used_dte_days: float
    if dte_days is not None:
        used_dte_days = max(0.0, float(dte_days))
        T = max(_MIN_T_YEARS, used_dte_days / 365.0)
    else:
        exp_dt = parse_txo_expiry_date(best_exp)
        ref_dt: dt.datetime
        if as_of_date:
            try:
                y_i, m_i, d_i = (int(x) for x in as_of_date.split("-"))
                ref_dt = dt.datetime(y_i, m_i, d_i, 13, 45)
            except Exception:
                ref_dt = dt.datetime.now()
        else:
            ref_dt = dt.datetime.now()
        if exp_dt is not None:
            T = max(_MIN_T_YEARS, float(estimate_time_to_expiry_years(exp_dt, ref_dt)))
            used_dte_days = round(T * 365.0, 2)
        else:
            used_dte_days = 10.0
            T = used_dte_days / 365.0

    sigma = max(0.08, min(0.80, float(iv_annual)))
    r = 0.015
    # TXO 契約乘數 50 元/點；造市商假設做多 Call / 做空 Put 淨 Gamma (每 1% 變動之十億台幣曝險)
    def _net_gex_at(S_val: float) -> float:
        g_sum = 0.0
        for row in chain:
            gm = _bs_gamma_txo(S_val, row["strike"], T, r, sigma)
            g_sum += (row["call_oi"] - row["put_oi"]) * gm * 50.0 * (S_val * S_val) * 0.01 / 1e9
        return g_sum

    net_gex_bn = round(_net_gex_at(spot), 3)

    # Black-Scholes 1 日 Charm 對沖口數（換算為大台 TXF 200 元/點口數）
    charm_delta_pts = 0.0
    for row in chain:
        k_val = row["strike"]
        if row["call_oi"] > 0:
            gc = bs_greeks(spot, k_val, T, r, sigma, "call")
            charm_delta_pts += row["call_oi"] * float(gc.get("charm", 0.0)) * (1.0 / 365.0) * 50.0
        if row["put_oi"] > 0:
            gp = bs_greeks(spot, k_val, T, r, sigma, "put")
            charm_delta_pts -= row["put_oi"] * float(gp.get("charm", 0.0)) * (1.0 / 365.0) * 50.0
    charm_txf_contracts = round(charm_delta_pts / 200.0, 1)

    # 掃描 spot ± 8% 尋找真實穿零點（若未發生正負號翻轉，標記 zero_gamma_crossed=False 並回傳 None）
    grid_s = [spot * (1.0 + step * 0.005) for step in range(-16, 17)]
    grid_g = [_net_gex_at(s_try) for s_try in grid_s]
    zero_gamma: float | None = None
    zero_gamma_crossed = False
    best_dist = float("inf")
    for i in range(len(grid_s) - 1):
        g0, g1 = grid_g[i], grid_g[i + 1]
        if g0 == 0.0:
            cand = grid_s[i]
        elif (g0 > 0.0 and g1 < 0.0) or (g0 < 0.0 and g1 > 0.0):
            frac = abs(g0) / (abs(g0) + abs(g1))
            cand = grid_s[i] + frac * (grid_s[i + 1] - grid_s[i])
        else:
            continue
        zero_gamma_crossed = True
        if abs(cand - spot) < best_dist:
            best_dist = abs(cand - spot)
            zero_gamma = cand
    dist_pct = round(((spot - zero_gamma) / spot) * 100.0, 2) if (zero_gamma is not None and spot > 0) else None
    return {
        "source": "taifex_openapi_live",
        "as_of_date": as_of_date,
        "expiry": best_exp,
        "dte_days_used": round(used_dte_days, 2),
        "iv_annual_used": round(sigma, 4),
        "spot": round(spot, 2),
        "net_gex_twd_bn": net_gex_bn,
        "zero_gamma_level": round(zero_gamma, 1) if zero_gamma is not None else None,
        "zero_gamma_crossed": zero_gamma_crossed,
        "distance_to_zero_gamma_pct": dist_pct,
        "charm_txf_contracts": charm_txf_contracts,
        "strike_count": len(chain),
        "total_oi": int(sum(x["call_oi"] + x["put_oi"] for x in chain)),
        "skipped_unrecognized_cp": skipped_unrecognized_cp,
    }


def fetch_taifex_txo_gex_live(
    *,
    spot_hint: float | None = None,
    iv_annual: float = 0.18,
    timeout: int = 12,
    url: str = TAIFEX_DAILY_OPT_URL,
) -> dict[str, Any] | None:
    """從台灣期交所公開 API 串流抓取最新 TXO 選擇權未平倉並計算 Net GEX（HTTPS 守門 ＋ 25MB 上限）。"""
    import urllib.parse as _up
    import urllib.request as _ur
    parsed = _up.urlparse(str(url or ""))
    if parsed.scheme != "https" or not parsed.netloc:
        return None
    try:
        req = _ur.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"
            },
        )
        with _ur.urlopen(req, timeout=timeout) as resp:
            lines: list[bytes] = []
            read_bytes = 0
            for raw_line in resp:
                read_bytes += len(raw_line)
                if read_bytes > _TAIFEX_MAX_BYTES:
                    break
                if b'"TXO"' in raw_line:
                    lines.append(raw_line)
        return parse_taifex_txo_lines(lines, spot_hint=spot_hint, iv_annual=iv_annual)
    except Exception:
        return None


def load_txo_gex_if_available(path: Path = GEX_SNAPSHOT_PATH) -> dict[str, Any] | None:
    """嘗試讀取本機最新 TXO GEX 快照（兼容 txo_gex_latest.json 與 txo_gex_snapshot.json，並回報解析錯誤）。"""
    candidates = [path]
    if path.name == "txo_gex_latest.json":
        candidates.append(path.with_name("txo_gex_snapshot.json"))
    elif path.name == "txo_gex_snapshot.json":
        candidates.append(path.with_name("txo_gex_latest.json"))
    for cand in candidates:
        if not cand.exists():
            continue
        try:
            data = json.loads(cand.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
            return {"_load_error": "invalid_json_type", "_path": str(cand)}
        except Exception as exc:
            return {"_load_error": f"parse_failed: {exc}", "_path": str(cand)}
    return None


def score_dealer_microstructure(
    inputs: dict[str, Any] | None = None,
    txo_gex_path: Path = GEX_SNAPSHOT_PATH,
) -> dict[str, Any]:
    """整合 TXO GEX、VIX/Vanna 環境、槓桿 ETF 尾盤機械流、市場寬度與行事曆視窗，輸出微結構狀態。"""
    cfg = json.loads(json.dumps(DEFAULT_MICROSTRUCTURE_INPUT))
    if isinstance(inputs, dict):
        cfg.update(inputs)

    # 若本機已有最新 TXO GEX 快照，自動覆寫實測欄位；損毀時明確標記 stale_warning
    txo_live = load_txo_gex_if_available(txo_gex_path)
    txo_source = "baseline"
    txo_load_error: str | None = None
    txo_zero_gamma_crossed = True
    if isinstance(txo_live, dict) and txo_live.get("_load_error"):
        txo_load_error = str(txo_live["_load_error"])
        txo_source = "baseline_fallback_corrupt_snapshot"
    elif isinstance(txo_live, dict) and txo_live.get("net_gex_twd_bn") is not None:
        cfg["txo_net_gex_twd_bn"] = float(txo_live["net_gex_twd_bn"])
        if "zero_gamma_level" in txo_live:
            cfg["txo_zero_gamma_level"] = float(txo_live["zero_gamma_level"]) if txo_live["zero_gamma_level"] is not None else None
        if "zero_gamma_crossed" in txo_live:
            txo_zero_gamma_crossed = bool(txo_live["zero_gamma_crossed"])
        if txo_live.get("spot") is not None:
            cfg["txo_spot"] = float(txo_live["spot"])
        if txo_live.get("charm_txf_contracts") is not None:
            cfg["txo_charm_txf_contracts"] = float(txo_live["charm_txf_contracts"])
        txo_source = "live_options_gex"

    net_gex = float(cfg.get("txo_net_gex_twd_bn", 0.0))
    spot = float(cfg.get("txo_spot", 23000.0))
    raw_zg = cfg.get("txo_zero_gamma_level", 22850.0)
    try:
        _zg_f = float(raw_zg) if raw_zg is not None else None
        zero_gamma = _zg_f if (_zg_f is not None and math.isfinite(_zg_f) and _zg_f > 0) else None
    except Exception:
        zero_gamma = None
    vix = float(cfg.get("vix_level", 17.8))
    vix_2d = float(cfg.get("vix_2d_change", 0.0))

    b = cfg.get("breadth") or DEFAULT_MICROSTRUCTURE_INPUT["breadth"]
    breadth = compute_breadth_divergence(
        float(b.get("index_return_pct", 0.0)),
        float(b.get("median_stock_return_pct", 0.0)),
        float(b.get("pct_above_50ma", 50.0)),
        float(b.get("advance_ratio_pct", 50.0)),
    )
    lev_etf = compute_leveraged_etf_rebalance(cfg.get("leveraged_etfs") or [])
    window = detect_mechanical_window(cfg.get("as_of_date"))

    neg_gamma = (net_gex < 0.0) or (zero_gamma is not None and spot < zero_gamma) or (vix >= 20.0)
    vanna_tailwind = (vix_2d <= -2.0)

    if neg_gamma and (breadth["state"] in ("SEVERE_BREADTH_DIVERGENCE", "NARROW_TOP_HEAVY") or window["mechanical_window_active"]):
        regime = "MECHANICAL_SQUEEZE_TRAP"
        regime_zh = "負Gamma疊加機械流放大期（高波動陷阱警戒）"
        delta = -0.22
    elif neg_gamma:
        regime = "NEGATIVE_GAMMA_AMPLIFIER"
        regime_zh = "負Gamma波動放大環境（造市商順勢避險）"
        delta = -0.14
    elif not neg_gamma and breadth["state"] == "HEALTHY_BROAD_PARTICIPATION":
        regime = "POSITIVE_GAMMA_DAMPENING"
        regime_zh = "正Gamma波動收斂且市場寬度健康"
        delta = 0.08
    else:
        regime = "NEUTRAL"
        regime_zh = "微結構中性平衡"
        delta = 0.0

    return {
        "schema_version": "u6_dealer_microstructure_v15",
        "as_of_date": window["as_of_date"],
        "txo_gex_source": txo_source,
        "txo_load_error": txo_load_error,
        "stale_warning": txo_source != "live_options_gex",
        "microstructure_regime": regime,
        "microstructure_regime_zh": regime_zh,
        "negative_gamma_active": neg_gamma,
        "vanna_tailwind_active": vanna_tailwind,
        "txo_gex": {
            "net_gex_twd_bn": round(net_gex, 2),
            "spot": round(spot, 2),
            "zero_gamma_level": round(zero_gamma, 2) if zero_gamma is not None else None,
            "zero_gamma_crossed": txo_zero_gamma_crossed,
            "distance_to_zero_gamma_pct": round((spot - zero_gamma) / spot * 100.0, 2) if (zero_gamma is not None and spot > 0) else None,
            "charm_txf_contracts": round(float(cfg.get("txo_charm_txf_contracts", 0.0)), 1),
        },
        "vix_context": {
            "vix_level": round(vix, 2),
            "vix_2d_change": round(vix_2d, 2),
        },
        "breadth_divergence": breadth,
        "leveraged_etf_flows": lev_etf,
        "mechanical_window": window,
        "log_odds_delta": round(delta, 4),
    }


def compute_tw_market_breadth_from_store(store: Any) -> dict[str, Any] | None:
    """直接從本機 market.db（prices + taiex）計算真實台股市場寬度（50MA 佔比、上漲家數比、指數 vs 中位數報酬）。"""
    if store is None or not hasattr(store, "db"):
        return None
    try:
        cur = store.db.cursor()
        # 優先選用覆蓋家數最廣之全市場報價表（market_quotes 通常含 2,000+ 檔；無資料時退回 prices）
        src_tbl = "prices"
        best_cnt = 0
        for cand in ("market_quotes", "prices"):
            try:
                cnt_c = cur.execute(
                    f"SELECT COUNT(DISTINCT code) FROM {cand} WHERE close IS NOT NULL AND close > 0"
                ).fetchone()[0]
                if cnt_c > best_cnt:
                    best_cnt = cnt_c
                    src_tbl = cand
            except Exception:
                continue

        # 取得最新 60 個交易日
        dates = [
            r[0]
            for r in cur.execute(
                f"SELECT DISTINCT date FROM {src_tbl} WHERE close IS NOT NULL AND close > 0 ORDER BY date DESC LIMIT 60"
            ).fetchall()
        ]
        if len(dates) < 2:
            return None
        d_latest, d_prev = dates[0], dates[1]
        d_50_cutoff = dates[min(49, len(dates) - 1)]

        # 計算個股最新日報酬與上漲比例
        rows_latest = dict(
            cur.execute(f"SELECT code, close FROM {src_tbl} WHERE date = ? AND close > 0", (d_latest,)).fetchall()
        )
        rows_prev = dict(
            cur.execute(f"SELECT code, close FROM {src_tbl} WHERE date = ? AND close > 0", (d_prev,)).fetchall()
        )
        rets: list[float] = []
        adv = 0
        for code, c_now in rows_latest.items():
            c_old = rows_prev.get(code)
            if c_old and c_old > 0:
                r_pct = (c_now - c_old) / c_old * 100.0
                rets.append(r_pct)
                if r_pct > 0:
                    adv += 1
        if len(rets) < 5:
            return None
        rets.sort()
        median_ret = rets[len(rets) // 2]
        adv_ratio = (adv / len(rets)) * 100.0

        # 計算站上 50MA（或可用區間均線）比例
        ma_rows = cur.execute(
            f"SELECT code, AVG(close) FROM {src_tbl} WHERE date >= ? AND date <= ? AND close > 0 GROUP BY code",
            (d_50_cutoff, d_latest),
        ).fetchall()
        above_ma = 0
        total_ma = 0
        for code, ma_v in ma_rows:
            c_now = rows_latest.get(code)
            if c_now is not None and ma_v and ma_v > 0:
                total_ma += 1
                if c_now >= ma_v:
                    above_ma += 1
        pct_above_50ma = (above_ma / total_ma * 100.0) if total_ma > 0 else 50.0

        # 取得加權指數當日報酬（缺席時以個股平均代替）
        idx_rows = cur.execute(
            "SELECT close FROM taiex WHERE close > 0 ORDER BY date DESC LIMIT 2"
        ).fetchall()
        if len(idx_rows) >= 2 and idx_rows[1][0] > 0:
            idx_ret = (idx_rows[0][0] - idx_rows[1][0]) / idx_rows[1][0] * 100.0
        else:
            idx_ret = sum(rets) / len(rets)

        return {
            "source": "live_market_db",
            "as_of_date": d_latest,
            "sample_stocks": len(rets),
            "index_return_pct": round(idx_ret, 2),
            "median_stock_return_pct": round(median_ret, 2),
            "pct_above_50ma": round(pct_above_50ma, 1),
            "advance_ratio_pct": round(adv_ratio, 1),
        }
    except Exception:
        return None
