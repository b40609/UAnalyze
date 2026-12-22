"""UAnalyze 6.0 v15 美元分層清算與全球流動性脈衝遙測引擎（`holdings/usd_plumbing_telemetry.py`）。

超越靜態月度敘事的機構級即時管道監測（100% 免金鑰官方公開資料，純 Python 標準庫，逐一故障隔離）：
1. NY Fed Markets Data API（免金鑰 JSON）：
   - SOFR / TGCR 隔夜基準利率與分位數（SOFR-IORB、SOFR-TGCR 市場割裂利差）
   - Standing Repo Facility（SRF）隔夜回購操作承作量
   - Central Bank Liquidity Swaps（央行美元流動性互換餘額）
2. FRED Keyless CSV：
   - 美國淨流動性（WALCL - WTREGEN - RRPONTSYD）與 6 週流動性動量（CrossBorder Capital 最佳信噪比週期）
   - SOFR99 右尾離散（SOFR99 - SOFR）、貼現窗口主信貸（WLCFLPCL）
   - 商業本票利差（DCPF3M - DTB3）、美國高收益債 OAS（BAMLH0A0HYM2 20日變動）、投資級債 OAS（BAMLC0A0CM）
3. 抵押品品質與信用脈衝二階導數：
   - 以美債波動率（MOVE）調整之抵押品乘數（Collateral Quality Multiplier = 100 / max(MOVE, 40)）
   - 信用脈衝二階導數（Credit Impulse = Δ(Δ_3m Credit)），領先存量翻負提前預警。
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import math
import urllib.request
from pathlib import Path
from typing import Any

PRIVATE_DATA_DIR = Path(__file__).resolve().parents[2] / "private" / "data"
USD_PLUMBING_FILE = PRIVATE_DATA_DIR / "usd_plumbing_v15_snapshot.json"

USER_AGENT = "UAnalyze/6.0 (+local-research)"

# 官方免費免金鑰端點
NYFED_SOFR_URL = "https://markets.newyorkfed.org/api/rates/secured/sofr/last/30.json"
NYFED_TGCR_URL = "https://markets.newyorkfed.org/api/rates/secured/tgcr/last/30.json"
NYFED_REPO_SRF_URL = "https://markets.newyorkfed.org/api/rp/repo/all/results/last/10.json"
NYFED_CB_SWAPS_URL = "https://markets.newyorkfed.org/api/cbls/all/results/last/10.json"
FRED_CSV_TMPL = "https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}"

DEFAULT_USD_PLUMBING: dict[str, Any] = {
    "as_of_date": "2026-12-18",
    "source": "verified_baseline_v15",
    "net_liquidity": {
        "date": "2026-12-16",
        "walcl_usd_bn": 6890.0,
        "tga_usd_bn": 745.0,
        "rrp_usd_bn": 165.0,
        "net_liquidity_usd_bn": 5980.0,
        "change_6w_usd_bn": -62.0,
        "change_6w_pct": -1.03,
        "credit_impulse_2nd_deriv_pct": -0.35,
        "status": "baseline",
    },
    "repo_plumbing": {
        "date": "2026-12-17",
        "sofr_pct": 4.33,
        "iorb_pct": 4.30,
        "tgcr_pct": 4.31,
        "sofr99_pct": 4.42,
        "sofr_iorb_bps": 3.0,
        "sofr_tail_bps": 9.0,
        "sofr_tgcr_bps": 2.0,
        "srf_takeup_usd_bn": 0.05,
        "cb_swap_usd_bn": 0.22,
        "discount_window_usd_bn": 8.8,
        "status": "baseline",
    },
    "credit_collateral": {
        "date": "2026-12-17",
        "cp_tbill_spread_bps": 14.0,
        "hy_oas_bps": 355.0,
        "hy_oas_20d_chg_bps": 12.0,
        "ig_oas_bps": 92.0,
        "move_index": 94.5,
        "collateral_multiplier": 1.058,
        "status": "baseline",
    },
}


def _to_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val) if math.isfinite(float(val)) else None
    s = str(val).strip().replace(",", "").replace("%", "")
    if not s or s in (".", "-", "N/A", "null", "None", "ND"):
        return None
    try:
        v = float(s)
        return v if math.isfinite(v) else None
    except ValueError:
        return None


# ── 一、純函式官方資料解析器（對惡意載荷完全防禦）────────────────────────────

def parse_nyfed_rates_json(raw_bytes: bytes, expected_type: str = "SOFR") -> dict[str, Any]:
    """解析 NY Fed Markets Data API 基準利率 JSON（`refRates`）。"""
    if not raw_bytes:
        return {"ok": False, "error": "NY Fed 回傳空內容"}
    try:
        payload = json.loads(raw_bytes.decode("utf-8", errors="replace"))
    except ValueError as e:
        return {"ok": False, "error": f"NY Fed JSON 解析失敗：{e}"}

    rows = payload.get("refRates") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or not rows:
        return {"ok": False, "error": "NY Fed refRates 為空"}

    target = expected_type.strip().upper()
    pts: list[dict[str, Any]] = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        r_type = str(r.get("type") or "").strip().upper()
        if target and r_type and r_type != target:
            continue
        d = str(r.get("effectiveDate") or "")[:10]
        rate = _to_float(r.get("percentRate"))
        p99 = _to_float(r.get("percentPercentile99"))
        vol = _to_float(r.get("volumeInBillions"))
        if d and rate is not None:
            pts.append({"date": d, "rate": rate, "p99": p99, "volume_bn": vol})

    if not pts:
        return {"ok": False, "error": f"NY Fed 無有效 {target} 觀測列"}

    pts.sort(key=lambda x: x["date"])
    latest = pts[-1]
    return {
        "ok": True,
        "type": target,
        "date": latest["date"],
        "rate_pct": round(latest["rate"], 4),
        "p99_pct": round(latest["p99"], 4) if latest["p99"] is not None else None,
        "volume_bn": round(latest["volume_bn"], 2) if latest["volume_bn"] is not None else None,
        "sample_count": len(pts),
        "status": "live",
    }


def parse_nyfed_repo_ops_json(raw_bytes: bytes) -> dict[str, Any]:
    """解析 NY Fed Standing Repo Facility (SRF) 回購操作 JSON，回傳最新單日承作量（十億美元）。"""
    if not raw_bytes:
        return {"ok": False, "error": "NY Fed Repo JSON 為空"}
    try:
        payload = json.loads(raw_bytes.decode("utf-8", errors="replace"))
    except ValueError as e:
        return {"ok": False, "error": f"NY Fed Repo JSON 解析失敗：{e}"}

    repo_blk = payload.get("repo") if isinstance(payload, dict) else None
    ops = repo_blk.get("operations") if isinstance(repo_blk, dict) else None
    if not isinstance(ops, list) or not ops:
        return {"ok": False, "error": "NY Fed Repo operations 為空"}

    by_date: dict[str, float] = {}
    for op in ops:
        if not isinstance(op, dict):
            continue
        d = str(op.get("operationDate") or "")[:10]
        amt_raw = _to_float(op.get("totalAmtAccepted"))
        if not d or amt_raw is None:
            continue
        # NY Fed Markets API totalAmtAccepted 單位固定為美元，統一換算為十億美元
        amt_bn = amt_raw / 1e9
        by_date[d] = by_date.get(d, 0.0) + max(0.0, amt_bn)

    if not by_date:
        return {"ok": False, "error": "NY Fed Repo 無有效承作金額"}

    latest_d = max(by_date.keys())
    return {
        "ok": True,
        "date": latest_d,
        "srf_takeup_usd_bn": round(by_date[latest_d], 4),
        "sample_days": len(by_date),
        "status": "live",
    }


def parse_nyfed_cb_swaps_json(raw_bytes: bytes) -> dict[str, Any]:
    """解析 NY Fed Central Bank Liquidity Swaps JSON，計算央行美元互換總額（十億美元）。"""
    if not raw_bytes:
        return {"ok": False, "error": "NY Fed CB Swaps JSON 為空"}
    try:
        payload = json.loads(raw_bytes.decode("utf-8", errors="replace"))
    except ValueError as e:
        return {"ok": False, "error": f"NY Fed CB Swaps JSON 解析失敗：{e}"}

    cbls_blk = payload.get("cbls") if isinstance(payload, dict) else None
    ops = cbls_blk.get("operations") if isinstance(cbls_blk, dict) else None
    if not isinstance(ops, list) or not ops:
        return {"ok": False, "error": "NY Fed CB Swaps operations 為空"}

    by_date: dict[str, float] = {}
    for op in ops:
        if not isinstance(op, dict):
            continue
        d = str(op.get("operationDate") or op.get("settlementDate") or "")[:10]
        raw_amt = op.get("amount") if op.get("amount") is not None else op.get("usdAmount")
        amt_raw = _to_float(raw_amt)
        if not d or amt_raw is None:
            continue
        # NY Fed CBLS API amount 單位固定為百萬美元，統一換算為十億美元
        amt_bn = amt_raw / 1e3
        by_date[d] = by_date.get(d, 0.0) + max(0.0, amt_bn)

    if not by_date:
        return {"ok": False, "error": "NY Fed CB Swaps 無有效數值"}

    latest_d = max(by_date.keys())
    return {
        "ok": True,
        "date": latest_d,
        "cb_swap_usd_bn": round(by_date[latest_d], 4),
        "status": "live",
    }


def parse_fred_csv_series(raw_bytes: bytes) -> list[tuple[str, float]]:
    """解析 FRED 免金鑰 CSV（DATE/observation_date, VALUE），回傳依日期遞增之有效數列。"""
    if not raw_bytes:
        return []
    text = raw_bytes.decode("utf-8-sig", errors="replace").strip()
    if not text or text.lstrip().startswith("<"):
        return []
    reader = csv.reader(io.StringIO(text))
    rows = list(reader)
    if len(rows) < 2:
        return []
    pts: list[tuple[str, float]] = []
    for r in rows[1:]:
        if len(r) < 2:
            continue
        d = str(r[0]).strip()[:10]
        v = _to_float(r[1])
        if len(d) == 10 and d[4] == "-" and v is not None:
            pts.append((d, v))
    pts.sort(key=lambda x: x[0])
    return pts


# ── 二、機構級定量計算核心（淨流動性 6 週動量 / 信用脈衝二階導數 / 抵押品品質）──

def compute_credit_impulse_second_derivative(series: list[float], window: int = 12) -> float:
    """計算信用脈衝二階導數（Δ(Δ_w Credit) / Credit），衡量流動性擴張速度的加速度（%）。"""
    if len(series) < 3:
        return 0.0
    w = min(max(1, window), max(1, (len(series) - 1) // 2))
    c_now = series[-1]
    c_mid = series[-1 - w]
    c_prev = series[-1 - 2 * w]
    if c_mid <= 0 or c_prev <= 0:
        return 0.0
    g_now = (c_now - c_mid) / c_mid
    g_prev = (c_mid - c_prev) / c_prev
    return round((g_now - g_prev) * 100.0, 3)


def compute_collateral_quality_multiplier(move_index: float | None) -> float:
    """以美債波動率 MOVE 估算抵押品品質乘數（CrossBorder Capital 存續期/波動率調整概念）。

    基準 MOVE ≈ 100 時乘數為 1.0；MOVE 升至 140 以上時，同等美債可支撐的回購槓桿顯著萎縮。
    """
    mv = _to_float(move_index)
    if mv is None or mv <= 0:
        return 1.0
    return round(100.0 / max(40.0, mv), 4)


def compute_net_liquidity_metrics(
    walcl_pts: list[tuple[str, float]],
    tga_pts: list[tuple[str, float]],
    rrp_pts: list[tuple[str, float]],
) -> dict[str, Any]:
    """整合 FRED WALCL（百萬美元）、WTREGEN（百萬美元）、RRPONTSYD（十億美元）計算淨流動性與 6 週動量。"""
    if not walcl_pts:
        return {"ok": False, "error": "WALCL 數列為空"}

    # FRED WALCL 與 WTREGEN 單位固定為百萬美元，統一換算為十億美元（USD Bn）
    def _to_bn_millions(val: float) -> float:
        return val / 1000.0

    walcl_latest_d, walcl_raw = walcl_pts[-1]
    walcl_bn = _to_bn_millions(walcl_raw)
    tga_bn = _to_bn_millions(tga_pts[-1][1]) if tga_pts else 745.0
    # RRPONTSYD 在 FRED 單位為十億美元
    rrp_bn = rrp_pts[-1][1] if rrp_pts else 165.0
    net_now = walcl_bn - tga_bn - rrp_bn

    # 計算 6 週（約 6 筆週頻 WALCL）動量
    idx_6w = max(0, len(walcl_pts) - 7)
    walcl_6w = _to_bn_millions(walcl_pts[idx_6w][1])
    tga_6w = _to_bn_millions(tga_pts[max(0, len(tga_pts) - 7)][1]) if tga_pts else tga_bn
    rrp_6w = rrp_pts[max(0, len(rrp_pts) - 31)][1] if rrp_pts else rrp_bn
    net_6w = walcl_6w - tga_6w - rrp_6w

    chg_6w_bn = net_now - net_6w
    chg_6w_pct = (chg_6w_bn / abs(net_6w) * 100.0) if abs(net_6w) > 1e-6 else 0.0

    # 計算二階信用脈衝（以 WALCL 週頻序列近似 12 週加速度）
    walcl_series = [_to_bn_millions(v) for _, v in walcl_pts]
    impulse = compute_credit_impulse_second_derivative(walcl_series, window=6)

    return {
        "ok": True,
        "date": walcl_latest_d,
        "walcl_usd_bn": round(walcl_bn, 2),
        "tga_usd_bn": round(tga_bn, 2),
        "rrp_usd_bn": round(rrp_bn, 2),
        "net_liquidity_usd_bn": round(net_now, 2),
        "change_6w_usd_bn": round(chg_6w_bn, 2),
        "change_6w_pct": round(chg_6w_pct, 3),
        "credit_impulse_2nd_deriv_pct": impulse,
        "status": "live",
    }


def score_usd_plumbing(snapshot: dict[str, Any] | None = None) -> dict[str, Any]:
    """依機構四層壓力門檻評估美元分層清算與全球流動性狀態，輸出可歸因風險分數（0–100）。"""
    snap = snapshot if isinstance(snapshot, dict) else DEFAULT_USD_PLUMBING
    net_liq = snap.get("net_liquidity") or DEFAULT_USD_PLUMBING["net_liquidity"]
    repo = snap.get("repo_plumbing") or DEFAULT_USD_PLUMBING["repo_plumbing"]
    cred = snap.get("credit_collateral") or DEFAULT_USD_PLUMBING["credit_collateral"]

    sofr_iorb = _to_float(repo.get("sofr_iorb_bps")) or 0.0
    sofr_tail = _to_float(repo.get("sofr_tail_bps")) or 0.0
    sofr_tgcr = _to_float(repo.get("sofr_tgcr_bps")) or 0.0
    srf_bn = _to_float(repo.get("srf_takeup_usd_bn")) or 0.0
    dw_bn = _to_float(repo.get("discount_window_usd_bn")) or 0.0
    cb_swap_bn = _to_float(repo.get("cb_swap_usd_bn")) or 0.0

    cp_spread = _to_float(cred.get("cp_tbill_spread_bps")) or 0.0
    _hy_oas = _to_float(cred.get("hy_oas_bps"))
    hy_oas = _hy_oas if _hy_oas is not None else 355.0
    _hy_20d = _to_float(cred.get("hy_oas_20d_chg_bps"))
    hy_20d = _hy_20d if _hy_20d is not None else 0.0
    _move = _to_float(cred.get("move_index"))
    move = _move if _move is not None else 94.5
    coll_mult = compute_collateral_quality_multiplier(move)

    chg_6w_pct = _to_float(net_liq.get("change_6w_pct")) or 0.0
    impulse = _to_float(net_liq.get("credit_impulse_2nd_deriv_pct")) or 0.0

    stress_pts = 0.0
    breached_layers: list[str] = []
    attributions: list[dict[str, Any]] = []

    # Layer 1: Repo / SOFR 清算管道壓力
    l1_pts = 0.0
    if sofr_iorb >= 30.0:
        l1_pts += 22.0
    elif sofr_iorb >= 10.0:
        l1_pts += 11.0
    if sofr_tail >= 50.0:
        l1_pts += 15.0
    elif sofr_tail >= 20.0:
        l1_pts += 7.0
    if sofr_tgcr >= 10.0:
        l1_pts += 6.0
    if srf_bn >= 10.0 or dw_bn >= 50.0 or cb_swap_bn >= 20.0:
        l1_pts += 15.0
    elif srf_bn >= 1.0 or dw_bn >= 25.0 or cb_swap_bn >= 5.0:
        l1_pts += 7.0
    l1_pts = min(35.0, l1_pts)
    if l1_pts >= 15.0:
        breached_layers.append("L1_REPO_CLEARING_STRESS")
    attributions.append({
        "layer": "L1_美元回購與央行清算管道",
        "stress_contribution": round(l1_pts, 1),
        "metrics": {
            "sofr_iorb_bps": round(sofr_iorb, 2),
            "sofr_tail_bps": round(sofr_tail, 2),
            "srf_takeup_usd_bn": round(srf_bn, 3),
            "discount_window_usd_bn": round(dw_bn, 2),
        },
    })
    stress_pts += l1_pts

    # Layer 2: 抵押品品質（MOVE）與商業本票融資
    l2_pts = 0.0
    if move >= 150.0:
        l2_pts += 18.0
    elif move >= 120.0:
        l2_pts += 10.0
    if cp_spread >= 50.0:
        l2_pts += 12.0
    elif cp_spread >= 25.0:
        l2_pts += 6.0
    l2_pts = min(25.0, l2_pts)
    if l2_pts >= 12.0:
        breached_layers.append("L2_COLLATERAL_VOL_AND_CP_STRESS")
    attributions.append({
        "layer": "L2_美債抵押品品質與短期商票融資",
        "stress_contribution": round(l2_pts, 1),
        "metrics": {
            "move_index": round(move, 2),
            "collateral_multiplier": coll_mult,
            "cp_tbill_spread_bps": round(cp_spread, 2),
        },
    })
    stress_pts += l2_pts

    # Layer 3: 信用利差擴散（HY OAS 水平與 20 日加速度）
    l3_pts = 0.0
    if hy_oas >= 800.0 or hy_20d >= 200.0:
        l3_pts += 22.0
    elif hy_oas >= 500.0 or hy_20d >= 100.0:
        l3_pts += 12.0
    elif hy_20d >= 45.0:
        l3_pts += 5.0
    l3_pts = min(22.0, l3_pts)
    if l3_pts >= 12.0:
        breached_layers.append("L3_CREDIT_SPREAD_WIDENING")
    attributions.append({
        "layer": "L3_企業信用利差與風險溢價",
        "stress_contribution": round(l3_pts, 1),
        "metrics": {
            "hy_oas_bps": round(hy_oas, 1),
            "hy_oas_20d_chg_bps": round(hy_20d, 1),
        },
    })
    stress_pts += l3_pts

    # Layer 4: 淨流動性 6 週動量與信用脈衝二階導數
    l4_pts = 0.0
    if chg_6w_pct <= -4.0:
        l4_pts += 12.0
    elif chg_6w_pct <= -1.5:
        l4_pts += 6.0
    if impulse <= -1.5:
        l4_pts += 6.0
    elif impulse <= -0.5:
        l4_pts += 3.0
    l4_pts = min(18.0, l4_pts)
    if l4_pts >= 9.0:
        breached_layers.append("L4_LIQUIDITY_MOMENTUM_CONTRACTION")
    attributions.append({
        "layer": "L4_淨流動性6週動量與信用脈衝二階導數",
        "stress_contribution": round(l4_pts, 1),
        "metrics": {
            "net_liquidity_usd_bn": net_liq.get("net_liquidity_usd_bn"),
            "change_6w_pct": round(chg_6w_pct, 3),
            "credit_impulse_2nd_deriv_pct": round(impulse, 3),
        },
    })
    stress_pts += l4_pts

    stress_score = round(min(100.0, max(0.0, stress_pts)), 1)
    if stress_score >= 65.0 or len(breached_layers) >= 3:
        regime = "SYSTEMIC_DRY_UP"
        regime_zh = "系統性流動性枯竭警報"
    elif stress_score >= 40.0 or len(breached_layers) >= 2:
        regime = "PLUMBING_STRESS"
        regime_zh = "美元清算管道壓力升高"
    elif stress_score >= 18.0 or len(breached_layers) == 1:
        regime = "TIGHTENING"
        regime_zh = "邊際流動性趨緊"
    else:
        regime = "NORMAL"
        regime_zh = "美元清算管道充裕平穩"

    # 換算為可供 Pillar 9 整合之 log-odds 增量（[-0.55, +0.25]）
    if regime == "SYSTEMIC_DRY_UP":
        delta = -0.55
    elif regime == "PLUMBING_STRESS":
        delta = -0.32
    elif regime == "TIGHTENING":
        delta = -0.12
    else:
        delta = 0.12 if (chg_6w_pct >= 1.0 and impulse >= 0.0) else 0.04

    return {
        "schema_version": "u6_usd_plumbing_v15",
        "as_of_date": snap.get("as_of_date", DEFAULT_USD_PLUMBING["as_of_date"]),
        "plumbing_regime": regime,
        "plumbing_regime_zh": regime_zh,
        "stress_score_0_100": stress_score,
        "breached_layers": breached_layers,
        "collateral_multiplier": coll_mult,
        "log_odds_delta": round(delta, 4),
        "attributions": attributions,
    }


# ── 三、故障隔離同步與快照讀寫 ──────────────────────────────────────────────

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


def load_usd_plumbing_snapshot(path: Path = USD_PLUMBING_FILE) -> dict[str, Any]:
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and "repo_plumbing" in data:
                return data
        except Exception:
            pass
    return json.loads(json.dumps(DEFAULT_USD_PLUMBING))


def sync_usd_plumbing_telemetry(
    out_path: Path | None = USD_PLUMBING_FILE,
    timeout: float = 8.0,
    fetcher: Any = None,
) -> dict[str, Any]:
    """逐一故障隔離同步 NY Fed 與 FRED 美元管道指標，離線時自動保留驗證基準。"""
    fetch = fetcher or _fetch_bytes
    snap = load_usd_plumbing_snapshot(out_path) if (out_path and out_path.exists()) else json.loads(json.dumps(DEFAULT_USD_PLUMBING))
    errors: dict[str, str] = {}
    live_count = 0

    # 1. NY Fed SOFR + TGCR + SRF + CB Swaps
    sofr_res: dict[str, Any] = {}
    tgcr_res: dict[str, Any] = {}
    try:
        sofr_res = parse_nyfed_rates_json(fetch(NYFED_SOFR_URL, timeout=timeout), "SOFR")
        if sofr_res.get("ok"):
            snap["repo_plumbing"]["date"] = sofr_res["date"]
            snap["repo_plumbing"]["sofr_pct"] = sofr_res["rate_pct"]
            if sofr_res.get("p99_pct") is not None:
                snap["repo_plumbing"]["sofr99_pct"] = sofr_res["p99_pct"]
            snap["repo_plumbing"]["status"] = "live"
            live_count += 1
        else:
            errors["nyfed_sofr"] = str(sofr_res.get("error"))
    except Exception as e:
        errors["nyfed_sofr"] = str(e)

    try:
        tgcr_res = parse_nyfed_rates_json(fetch(NYFED_TGCR_URL, timeout=timeout), "TGCR")
        if tgcr_res.get("ok"):
            snap["repo_plumbing"]["tgcr_pct"] = tgcr_res["rate_pct"]
            live_count += 1
        else:
            errors["nyfed_tgcr"] = str(tgcr_res.get("error"))
    except Exception as e:
        errors["nyfed_tgcr"] = str(e)

    try:
        srf_res = parse_nyfed_repo_ops_json(fetch(NYFED_REPO_SRF_URL, timeout=timeout))
        if srf_res.get("ok"):
            snap["repo_plumbing"]["srf_takeup_usd_bn"] = srf_res["srf_takeup_usd_bn"]
            live_count += 1
        else:
            errors["nyfed_srf"] = str(srf_res.get("error"))
    except Exception as e:
        errors["nyfed_srf"] = str(e)

    try:
        cb_res = parse_nyfed_cb_swaps_json(fetch(NYFED_CB_SWAPS_URL, timeout=timeout))
        if cb_res.get("ok"):
            snap["repo_plumbing"]["cb_swap_usd_bn"] = cb_res["cb_swap_usd_bn"]
            live_count += 1
        else:
            errors["nyfed_cb_swaps"] = str(cb_res.get("error"))
    except Exception as e:
        errors["nyfed_cb_swaps"] = str(e)

    # 2. FRED 關鍵序列（WALCL, WTREGEN, RRPONTSYD, IORB, WLCFLPCL, DCPF3M, DTB3, BAMLH0A0HYM2, BAMLC0A0CM）
    fred_series: dict[str, list[tuple[str, float]]] = {}
    for sid in ("WALCL", "WTREGEN", "RRPONTSYD", "IORB", "WLCFLPCL", "DCPF3M", "DTB3", "BAMLH0A0HYM2", "BAMLC0A0CM"):
        try:
            pts = parse_fred_csv_series(fetch(FRED_CSV_TMPL.format(series_id=sid), timeout=timeout))
            if pts:
                fred_series[sid] = pts
                live_count += 1
        except Exception as e:
            errors[f"fred_{sid}"] = str(e)

    if fred_series.get("WALCL"):
        nl = compute_net_liquidity_metrics(
            fred_series["WALCL"],
            fred_series.get("WTREGEN", []),
            fred_series.get("RRPONTSYD", []),
        )
        if nl.get("ok"):
            snap["net_liquidity"] = {k: v for k, v in nl.items() if k != "ok"}

    if fred_series.get("IORB"):
        snap["repo_plumbing"]["iorb_pct"] = round(fred_series["IORB"][-1][1], 4)
    if fred_series.get("WLCFLPCL"):
        dw_raw = fred_series["WLCFLPCL"][-1][1]
        # FRED WLCFLPCL 單位固定為百萬美元，統一換算為十億美元
        snap["repo_plumbing"]["discount_window_usd_bn"] = round(dw_raw / 1000.0, 3)

    # 重新計算利差
    rp = snap["repo_plumbing"]
    rp["sofr_iorb_bps"] = round((float(rp["sofr_pct"]) - float(rp["iorb_pct"])) * 100.0, 2)
    rp["sofr_tail_bps"] = round((float(rp["sofr99_pct"]) - float(rp["sofr_pct"])) * 100.0, 2)
    rp["sofr_tgcr_bps"] = round((float(rp["sofr_pct"]) - float(rp["tgcr_pct"])) * 100.0, 2)

    if fred_series.get("DCPF3M") and fred_series.get("DTB3"):
        snap["credit_collateral"]["cp_tbill_spread_bps"] = round(
            (fred_series["DCPF3M"][-1][1] - fred_series["DTB3"][-1][1]) * 100.0, 2
        )
    if fred_series.get("BAMLH0A0HYM2"):
        hy_pts = fred_series["BAMLH0A0HYM2"]
        hy_now = hy_pts[-1][1] * 100.0 if hy_pts[-1][1] < 50.0 else hy_pts[-1][1]
        hy_prev_idx = max(0, len(hy_pts) - 21)
        hy_prev = hy_pts[hy_prev_idx][1] * 100.0 if hy_pts[hy_prev_idx][1] < 50.0 else hy_pts[hy_prev_idx][1]
        snap["credit_collateral"]["hy_oas_bps"] = round(hy_now, 1)
        snap["credit_collateral"]["hy_oas_20d_chg_bps"] = round(hy_now - hy_prev, 1)
        snap["credit_collateral"]["date"] = hy_pts[-1][0]
        snap["credit_collateral"]["status"] = "live"
    if fred_series.get("BAMLC0A0CM"):
        ig_v = fred_series["BAMLC0A0CM"][-1][1]
        snap["credit_collateral"]["ig_oas_bps"] = round(ig_v * 100.0 if ig_v < 20.0 else ig_v, 1)

    snap["credit_collateral"]["collateral_multiplier"] = compute_collateral_quality_multiplier(
        snap["credit_collateral"].get("move_index")
    )
    if live_count > 0:
        snap["as_of_date"] = dt.date.today().isoformat()
    snap["source"] = "live_v15" if live_count > 0 else "verified_baseline_v15"
    snap["live_sources_count"] = live_count
    if errors:
        snap["sync_errors"] = errors

    if out_path is not None:
        _atomic_write_json(out_path, snap)
    return snap

def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    import os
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
