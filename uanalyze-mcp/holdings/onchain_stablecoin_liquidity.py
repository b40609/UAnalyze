"""UAnalyze 6.0 v15 鏈上美元穩定幣與雙重 Beta 流動性追蹤器（`holdings/onchain_stablecoin_liquidity.py`）。

100% 免費免金鑰官方端點（DefiLlama `stablecoins.llama.fi`），純 Python 標準庫實作：
- 追蹤全網美元錨定穩定幣（USDT / USDC / USDe / USDS / PYUSD / RLUSD 等）總市值、7日/30日淨鑄造與銷毀速度（Mint/Burn Velocity）
- 量化穩定幣儲備對美國商業銀行低成本活存的邊際抽水比例（對應 GENIUS Act 100% 美債儲備框架下之銀行核心資本率壓力估算）
- 偵測穩定幣脫錨（Off-Peg）壓力與鏈上/傳統市場 24/7 雙重 Beta 清算放大風險。
"""
from __future__ import annotations

import datetime as dt
import json
import math
import urllib.request
from pathlib import Path
from typing import Any

from . import snapshot_provenance as prov

PRIVATE_DATA_DIR = Path(__file__).resolve().parents[2] / "private" / "data"
ONCHAIN_STABLECOIN_FILE = PRIVATE_DATA_DIR / "onchain_stablecoin_v15_snapshot.json"

USER_AGENT = "UAnalyze/6.0 (+local-research)"
DEFILLAMA_STABLECOINS_URL = "https://stablecoins.llama.fi/stablecoins?includePrices=true"

MAX_AGE_DAYS = 5
# 計算 7／30 日變動時，「前期也有數字」的幣種至少要占現值的比例；不足就不算，避免用不同樣本相減
MIN_PRIOR_COVERAGE = 0.95

# 程式內建範例值：只供從未同步時顯示結構，status=baseline 一律不計分。
DEFAULT_ONCHAIN_STABLECOIN: dict[str, Any] = {
    "as_of_date": "2026-12-20",
    "source": "v15_baseline_only",
    "total_usd_stablecoin_bn": 277.52,
    "change_7d_usd_bn": -1.45,
    "change_7d_pct": -0.52,
    "change_30d_usd_bn": -2.89,
    "change_30d_pct": -1.03,
    "usdt_dominance_pct": 61.26,
    "max_top5_depeg_bps": 14.0,
    "top_issuers": [
        {"symbol": "USDT", "mcap_bn": 170.01, "price": 0.9998, "depeg_bps": 2.0},
        {"symbol": "USDC", "mcap_bn": 69.31, "price": 1.0000, "depeg_bps": 0.0},
        {"symbol": "USDe", "mcap_bn": 4.76, "price": 0.9996, "depeg_bps": 4.0},
        {"symbol": "USDS", "mcap_bn": 4.48, "price": 1.0001, "depeg_bps": 1.0},
        {"symbol": "RLUSD", "mcap_bn": 3.07, "price": 1.0000, "depeg_bps": 0.0},
    ],
    "status": "baseline",
}


def _to_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val) if math.isfinite(float(val)) else None
    try:
        v = float(str(val).strip().replace(",", ""))
        return v if math.isfinite(v) else None
    except ValueError:
        return None


def parse_defillama_stablecoins_json(raw_bytes: bytes) -> dict[str, Any]:
    """解析 DefiLlama `stablecoins.llama.fi/stablecoins?includePrices=true` JSON。"""
    if not raw_bytes:
        return {"ok": False, "error": "DefiLlama Stablecoins 回傳空內容"}
    try:
        payload = json.loads(raw_bytes.decode("utf-8-sig", errors="replace"))
    except ValueError as e:
        return {"ok": False, "error": f"DefiLlama JSON 解析失敗：{e}"}

    assets = payload.get("peggedAssets") if isinstance(payload, dict) else None
    if not isinstance(assets, list) or not assets:
        return {"ok": False, "error": "DefiLlama peggedAssets 為空"}

    usd_items: list[dict[str, Any]] = []
    total_now = 0.0
    # 每個期間各自累計「現值、前期」兩邊都有數字的幣種
    pair_7d = [0.0, 0.0]
    pair_30d = [0.0, 0.0]
    usdt_mcap = 0.0

    for a in assets:
        if not isinstance(a, dict):
            continue
        peg_type = str(a.get("pegType") or "").strip().lower()
        if peg_type and peg_type != "peggedusd":
            continue
        circ_d = a.get("circulating") if isinstance(a.get("circulating"), dict) else {}
        circ_w_d = a.get("circulatingPrevWeek") if isinstance(a.get("circulatingPrevWeek"), dict) else {}
        circ_m_d = a.get("circulatingPrevMonth") if isinstance(a.get("circulatingPrevMonth"), dict) else {}
        circ = circ_d.get("peggedUSD")
        circ_w = circ_w_d.get("peggedUSD")
        circ_m = circ_m_d.get("peggedUSD")
        mcap = _to_float(circ)
        if mcap is None or mcap <= 0:
            continue
        mcap_bn = mcap / 1e9
        _w = _to_float(circ_w)
        _m = _to_float(circ_m)
        for pair, prior in ((pair_7d, _w), (pair_30d, _m)):
            if prior is not None and prior > 0:
                pair[0] += mcap_bn
                pair[1] += prior / 1e9
        price = _to_float(a.get("price"))
        depeg_bps = min(50000.0, abs(price - 1.0) * 10000.0) if (price is not None and price > 0) else None
        sym = str(a.get("symbol") or a.get("name") or "UNKNOWN").strip()

        total_now += mcap_bn
        if sym.upper() == "USDT":
            usdt_mcap += mcap_bn
        usd_items.append({
            "symbol": sym,
            "mcap_bn": round(mcap_bn, 3),
            "price": round(price, 5) if price is not None else None,
            "depeg_bps": round(depeg_bps, 1) if depeg_bps is not None else None,
        })

    if total_now <= 0:
        return {"ok": False, "error": "DefiLlama 無有效美元穩定幣市值"}

    usd_items.sort(key=lambda x: x["mcap_bn"], reverse=True)
    top5 = usd_items[:5]
    known_depeg = [x["depeg_bps"] for x in top5 if x["depeg_bps"] is not None]
    max_depeg = max(known_depeg) if known_depeg else None

    def _change(pair: list[float]) -> tuple[float | None, float | None]:
        if pair[1] <= 0 or pair[0] / total_now < MIN_PRIOR_COVERAGE:
            return None, None
        diff = pair[0] - pair[1]
        return round(diff, 2), round(diff / pair[1] * 100.0, 2)

    chg_7d_bn, chg_7d_pct = _change(pair_7d)
    chg_30d_bn, chg_30d_pct = _change(pair_30d)
    usdt_dom = (usdt_mcap / total_now * 100.0) if total_now > 0 else 0.0

    return {
        "ok": True,
        "as_of_date": dt.date.today().isoformat(),
        "total_usd_stablecoin_bn": round(total_now, 2),
        "change_7d_usd_bn": chg_7d_bn,
        "change_7d_pct": chg_7d_pct,
        "change_30d_usd_bn": chg_30d_bn,
        "change_30d_pct": chg_30d_pct,
        "prior_coverage_pct": {"7d": round(pair_7d[0] / total_now * 100.0, 1), "30d": round(pair_30d[0] / total_now * 100.0, 1)},
        "top5_price_missing": [x["symbol"] for x in top5 if x["price"] is None],
        "usdt_dominance_pct": round(usdt_dom, 2),
        "max_top5_depeg_bps": round(max_depeg, 1) if max_depeg is not None else None,
        "top_issuers": top5,
        "status": "live",
    }


def compute_deposit_drain_metrics(
    stablecoin_mcap_bn: float,
    us_commercial_bank_deposits_bn: float = 17800.0,
) -> dict[str, float]:
    """估算美元穩定幣占美國商業銀行存款比例及對應核心資本壓力區間（bp）。"""
    if us_commercial_bank_deposits_bn <= 0 or stablecoin_mcap_bn < 0:
        return {"deposit_share_pct": 0.0, "est_tier1_pressure_bps_low": 0.0, "est_tier1_pressure_bps_high": 0.0}
    share_pct = (stablecoin_mcap_bn / us_commercial_bank_deposits_bn) * 100.0
    # 每 1% 活存轉出約壓縮 10–15 bps 核心資本率
    return {
        "deposit_share_pct": round(share_pct, 3),
        "est_tier1_pressure_bps_low": round(share_pct * 10.0, 2),
        "est_tier1_pressure_bps_high": round(share_pct * 15.0, 2),
    }


def score_onchain_liquidity(snapshot: dict[str, Any] | None = None, *, today: dt.date | None = None) -> dict[str, Any]:
    """評估鏈上美元穩定幣流動性擴張/收縮與雙重 Beta 風險放大狀態（內建值與過期資料不計分）。"""
    raw = snapshot if isinstance(snapshot, dict) else load_onchain_stablecoin_snapshot()
    snap = prov.usable(raw, max_age_days=MAX_AGE_DAYS, today=today)
    mcap = _to_float(snap.get("total_usd_stablecoin_bn"))
    chg_7d = _to_float(snap.get("change_7d_pct"))
    chg_30d = _to_float(snap.get("change_30d_pct"))
    max_depeg = _to_float(snap.get("max_top5_depeg_bps"))
    drain = compute_deposit_drain_metrics(mcap) if mcap is not None else None

    if max_depeg is not None and max_depeg >= 100.0:
        regime = "DEPEG_STRESS"
        regime_zh = "主流穩定幣脫錨警戒"
        delta = -0.25
        dual_beta_flag = True
    elif (chg_30d is not None and chg_30d <= -3.0) or (chg_7d is not None and chg_7d <= -1.5):
        regime = "CONTRACTION"
        regime_zh = "鏈上美元淨銷毀收縮"
        delta = -0.10
        dual_beta_flag = True
    elif None in (chg_30d, chg_7d, max_depeg):
        regime = "NO_DATA"
        regime_zh = "鏈上資料不足，無法判定"
        delta = 0.0
        dual_beta_flag = False
    elif chg_30d >= 3.0 and chg_7d >= 0.5:
        regime = "EXPANSION"
        regime_zh = "鏈上美元淨鑄造擴張"
        delta = 0.08
        dual_beta_flag = False
    else:
        regime = "NEUTRAL"
        regime_zh = "鏈上美元存量平穩"
        delta = 0.0
        dual_beta_flag = False

    return {
        "schema_version": "u6_onchain_stablecoin_v15",
        "as_of_date": raw.get("as_of_date"),
        "source": raw.get("source"),
        "data_available": regime != "NO_DATA",
        "onchain_regime": regime,
        "onchain_regime_zh": regime_zh,
        "total_usd_stablecoin_bn": round(mcap, 2) if mcap is not None else None,
        "change_7d_pct": round(chg_7d, 2) if chg_7d is not None else None,
        "change_30d_pct": round(chg_30d, 2) if chg_30d is not None else None,
        "max_top5_depeg_bps": round(max_depeg, 1) if max_depeg is not None else None,
        "deposit_drain": drain,
        "dual_beta_amplification_flag": dual_beta_flag,
        "log_odds_delta": round(delta, 4),
    }


MAX_RESPONSE_BYTES = 10 * 1024 * 1024  # 10 MB 單次回應上限，防止異常端點造成記憶體耗盡


def _fetch_bytes(url: str, timeout: float = 8.0) -> bytes:
    if not str(url).lower().startswith("https://"):
        raise ValueError(f"僅允許 HTTPS 官方端點：{url!r}")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read(MAX_RESPONSE_BYTES + 1)
        if len(data) > MAX_RESPONSE_BYTES:
            raise ValueError(f"回應超過 {MAX_RESPONSE_BYTES} 位元組上限")
        return data


def load_onchain_stablecoin_snapshot(path: Path = ONCHAIN_STABLECOIN_FILE) -> dict[str, Any]:
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and "total_usd_stablecoin_bn" in data:
                return data
        except Exception:
            pass
    return json.loads(json.dumps(DEFAULT_ONCHAIN_STABLECOIN))


def sync_onchain_stablecoins(
    out_path: Path | None = ONCHAIN_STABLECOIN_FILE,
    timeout: float = 8.0,
    fetcher: Any = None,
) -> dict[str, Any]:
    """同步 DefiLlama 免金鑰穩定幣數據，失敗時沿用上次實測值並標 cached；從未抓到則不計分。"""
    fetch = fetcher or _fetch_bytes
    snap = load_onchain_stablecoin_snapshot(out_path) if (out_path and out_path.exists()) else json.loads(json.dumps(DEFAULT_ONCHAIN_STABLECOIN))
    snap.pop("sync_error", None)
    if snap.get("status") == prov.LIVE:
        snap["status"], snap["source"] = prov.CACHED, "v15_cached"
    try:
        res = parse_defillama_stablecoins_json(fetch(DEFILLAMA_STABLECOINS_URL, timeout=timeout))
        if res.get("ok"):
            snap = {k: v for k, v in res.items() if k != "ok"}
            snap["source"] = "v15_live"
        else:
            snap["sync_error"] = str(res.get("error"))
    except Exception as e:
        snap["sync_error"] = str(e)

    if out_path is not None:
        prov.atomic_write_json(out_path, snap)
    return snap
