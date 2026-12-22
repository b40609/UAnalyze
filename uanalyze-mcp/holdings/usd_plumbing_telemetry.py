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

from . import snapshot_provenance as prov

PRIVATE_DATA_DIR = Path(__file__).resolve().parents[2] / "private" / "data"
USD_PLUMBING_FILE = PRIVATE_DATA_DIR / "usd_plumbing_v15_snapshot.json"

USER_AGENT = "UAnalyze/6.0 (+local-research)"

# 官方免費免金鑰端點
NYFED_SOFR_URL = "https://markets.newyorkfed.org/api/rates/secured/sofr/last/30.json"
NYFED_TGCR_URL = "https://markets.newyorkfed.org/api/rates/secured/tgcr/last/30.json"
NYFED_REPO_SRF_URL = "https://markets.newyorkfed.org/api/rp/repo/all/results/last/10.json"
# 原網址 /api/cbls/... 實測回 HTTP 400；現行端點為 /api/fxs/usdollar/last/N.json（2026-12-22 實測可用）
NYFED_CB_SWAPS_URL = "https://markets.newyorkfed.org/api/fxs/usdollar/last/60.json"
FRED_CSV_TMPL = "https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}"

# 各區塊可接受的最大資料年齡（天）。日頻留連假緩衝；WALCL／貼現窗口為週頻。
MAX_AGE_DAYS: dict[str, int] = {"net_liquidity": 16, "repo_plumbing": 10, "credit_collateral": 10}
NET_LIQ_FIELDS = ("walcl_usd_bn", "tga_usd_bn", "rrp_usd_bn", "net_liquidity_usd_bn", "change_6w_pct", "credit_impulse_2nd_deriv_pct")
REPO_FIELDS = ("sofr_pct", "iorb_pct", "tgcr_pct", "sofr99_pct", "sofr_iorb_bps", "sofr_tail_bps", "sofr_tgcr_bps",
               "srf_takeup_usd_bn", "cb_swap_usd_bn", "discount_window_usd_bn")
# MOVE 指數沒有免金鑰官方來源，不列入預期欄位；只有呼叫端明確提供時才計分。
CREDIT_FIELDS = ("cp_tbill_spread_bps", "hy_oas_bps", "hy_oas_20d_chg_bps", "ig_oas_bps")

# 程式內建範例值：只供從未同步時顯示結構，status=baseline 一律不計分。
DEFAULT_USD_PLUMBING: dict[str, Any] = {
    "as_of_date": "2026-12-18",
    "source": "v15_baseline_only",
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
        payload = json.loads(raw_bytes.decode("utf-8-sig", errors="replace"))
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
        payload = json.loads(raw_bytes.decode("utf-8-sig", errors="replace"))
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
        payload = json.loads(raw_bytes.decode("utf-8-sig", errors="replace"))
    except ValueError as e:
        return {"ok": False, "error": f"NY Fed CB Swaps JSON 解析失敗：{e}"}

    blk = None
    if isinstance(payload, dict):
        blk = payload.get("fxSwaps") if isinstance(payload.get("fxSwaps"), dict) else payload.get("cbls")
    ops = blk.get("operations") if isinstance(blk, dict) else None
    if not isinstance(ops, list) or not ops:
        return {"ok": False, "error": "NY Fed CB Swaps operations 為空"}

    rows: list[tuple[str, str, str, float]] = []
    for op in ops:
        if not isinstance(op, dict):
            continue
        trade_d = str(op.get("tradeDate") or op.get("operationDate") or op.get("settlementDate") or "")[:10]
        amt_raw = _to_float(op.get("amount") if op.get("amount") is not None else op.get("usdAmount"))
        if not trade_d or amt_raw is None:
            continue
        # NY Fed API amount 單位為百萬美元，統一換算為十億美元
        rows.append((trade_d, str(op.get("settlementDate") or trade_d)[:10], str(op.get("maturityDate") or "")[:10], max(0.0, amt_raw / 1e3)))
    if not rows:
        return {"ok": False, "error": "NY Fed CB Swaps 無有效數值"}

    latest_d = max(r[0] for r in rows)
    if any(r[2] for r in rows):
        # 有到期日就算「餘額」：最新交易日當下尚未到期者全部加總，不是只看單日新承作量
        total = sum(amt for trade_d, _settle, mat, amt in rows if trade_d <= latest_d and (not mat or mat > latest_d))
    else:
        total = sum(amt for trade_d, _settle, _mat, amt in rows if trade_d == latest_d)
    return {
        "ok": True,
        "date": latest_d,
        "cb_swap_usd_bn": round(total, 4),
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
    # 淨流動性 = WALCL - TGA - RRP，三項缺一就不能算（不得以固定值代替缺漏項）
    missing = [n for n, p in (("WTREGEN", tga_pts), ("RRPONTSYD", rrp_pts)) if not p]
    if missing:
        return {"ok": False, "error": f"缺少 {'、'.join(missing)}，無法計算淨流動性"}

    # FRED WALCL 與 WTREGEN 單位固定為百萬美元，統一換算為十億美元（USD Bn）；RRPONTSYD 已是十億美元
    def _net_at(ref_iso: str) -> tuple[float, float, float] | None:
        w = prov.value_on_or_before(walcl_pts, ref_iso)
        t = prov.value_on_or_before(tga_pts, ref_iso)
        r = prov.value_on_or_before(rrp_pts, ref_iso)
        if w is None or t is None or r is None:
            return None
        return w[1] / 1000.0, t[1] / 1000.0, r[1]

    walcl_latest_d = walcl_pts[-1][0]
    now = _net_at(walcl_latest_d)
    if now is None:
        return {"ok": False, "error": f"TGA／RRP 沒有 {walcl_latest_d} 前 10 天內的觀測值，日期對不上"}
    walcl_bn, tga_bn, rrp_bn = now
    net_now = walcl_bn - tga_bn - rrp_bn

    # 6 週動量：三項都取 42 天前同一基準日的值（依日期對齊，不依列數）
    ref_day = prov.parse_obs_date(walcl_latest_d)
    prev = _net_at((ref_day - dt.timedelta(days=42)).isoformat()) if ref_day else None
    chg_6w_bn: float | None = None
    chg_6w_pct: float | None = None
    if prev is not None:
        net_6w = prev[0] - prev[1] - prev[2]
        chg_6w_bn = round(net_now - net_6w, 2)
        chg_6w_pct = round(chg_6w_bn / abs(net_6w) * 100.0, 3) if abs(net_6w) > 1e-6 else None

    # 二階信用脈衝（以 WALCL 週頻序列近似；需要 2 × 6 週＋當週，共 13 筆）
    walcl_series = [v / 1000.0 for _, v in walcl_pts]
    impulse = compute_credit_impulse_second_derivative(walcl_series, window=6) if len(walcl_series) >= 13 else None

    return {
        "ok": True,
        "date": walcl_latest_d,
        "walcl_usd_bn": round(walcl_bn, 2),
        "tga_usd_bn": round(tga_bn, 2),
        "rrp_usd_bn": round(rrp_bn, 2),
        "net_liquidity_usd_bn": round(net_now, 2),
        "change_6w_usd_bn": chg_6w_bn,
        "change_6w_pct": chg_6w_pct,
        "credit_impulse_2nd_deriv_pct": impulse,
        "status": "live",
    }


def _rnd(val: float | None, nd: int = 2) -> float | None:
    return None if val is None else round(val, nd)


def score_usd_plumbing(snapshot: dict[str, Any] | None = None, *, today: dt.date | None = None) -> dict[str, Any]:
    """依機構四層壓力門檻評估美元分層清算與全球流動性狀態，輸出可歸因風險分數（0–100）。

    只有實際抓到且未過期的欄位計分。缺資料時最多判為 INSUFFICIENT_DATA，不會判為 NORMAL、也不給加分。
    """
    snap = snapshot if isinstance(snapshot, dict) else load_usd_plumbing_snapshot()

    def _get(blk: str, name: str) -> float | None:
        return prov.field_value(snap.get(blk), name, max_age_days=MAX_AGE_DAYS[blk], today=today)

    _sofr_iorb = _get("repo_plumbing", "sofr_iorb_bps")
    _sofr_tail = _get("repo_plumbing", "sofr_tail_bps")
    _sofr_tgcr = _get("repo_plumbing", "sofr_tgcr_bps")
    _srf = _get("repo_plumbing", "srf_takeup_usd_bn")
    _dw = _get("repo_plumbing", "discount_window_usd_bn")
    _cbs = _get("repo_plumbing", "cb_swap_usd_bn")
    _cp = _get("credit_collateral", "cp_tbill_spread_bps")
    _hy_oas = _get("credit_collateral", "hy_oas_bps")
    _hy_20d = _get("credit_collateral", "hy_oas_20d_chg_bps")
    _move = _get("credit_collateral", "move_index")
    _chg = _get("net_liquidity", "change_6w_pct")
    _imp = _get("net_liquidity", "credit_impulse_2nd_deriv_pct")

    layer_available = {
        "L1_REPO": _sofr_iorb is not None,
        "L2_COLLATERAL_CP": _cp is not None or _move is not None,
        "L3_CREDIT_SPREAD": _hy_oas is not None,
        "L4_NET_LIQUIDITY": _chg is not None,
    }

    # 門檻全部是「越壞越高」，缺值以 0 代入只會少計壓力；是否足以判 NORMAL 由下方覆蓋率決定。
    sofr_iorb, sofr_tail, sofr_tgcr = _sofr_iorb or 0.0, _sofr_tail or 0.0, _sofr_tgcr or 0.0
    srf_bn, dw_bn, cb_swap_bn = _srf or 0.0, _dw or 0.0, _cbs or 0.0
    cp_spread, hy_oas, hy_20d, move = _cp or 0.0, _hy_oas or 0.0, _hy_20d or 0.0, _move or 0.0
    chg_6w_pct, impulse = _chg or 0.0, _imp or 0.0
    coll_mult = compute_collateral_quality_multiplier(_move) if _move is not None else None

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
            "sofr_iorb_bps": _rnd(_sofr_iorb),
            "sofr_tail_bps": _rnd(_sofr_tail),
            "srf_takeup_usd_bn": _rnd(_srf, 3),
            "discount_window_usd_bn": _rnd(_dw),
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
            "move_index": _rnd(_move),
            "collateral_multiplier": coll_mult,
            "cp_tbill_spread_bps": _rnd(_cp),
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
            "hy_oas_bps": _rnd(_hy_oas, 1),
            "hy_oas_20d_chg_bps": _rnd(_hy_20d, 1),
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
            "net_liquidity_usd_bn": _get("net_liquidity", "net_liquidity_usd_bn"),
            "change_6w_pct": _rnd(_chg, 3),
            "credit_impulse_2nd_deriv_pct": _rnd(_imp, 3),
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
    elif sum(layer_available.values()) >= 3 and layer_available["L1_REPO"]:
        regime = "NORMAL"
        regime_zh = "美元清算管道充裕平穩"
    else:
        regime = "INSUFFICIENT_DATA"
        regime_zh = "可用資料不足，無法判定"

    # 換算為可供 Pillar 9 整合之 log-odds 增量（[-0.55, +0.25]）
    if regime == "SYSTEMIC_DRY_UP":
        delta = -0.55
    elif regime == "PLUMBING_STRESS":
        delta = -0.32
    elif regime == "TIGHTENING":
        delta = -0.12
    elif regime == "INSUFFICIENT_DATA":
        delta = 0.0
    else:
        delta = 0.12 if (_chg is not None and _imp is not None and _chg >= 1.0 and _imp >= 0.0) else 0.04

    return {
        "schema_version": "u6_usd_plumbing_v15",
        "as_of_date": snap.get("as_of_date"),
        "source": snap.get("source"),
        "plumbing_regime": regime,
        "plumbing_regime_zh": regime_zh,
        "data_available": regime != "INSUFFICIENT_DATA",
        "layer_available": layer_available,
        "stress_score_0_100": None if regime == "INSUFFICIENT_DATA" else stress_score,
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
    """逐一故障隔離同步 NY Fed 與 FRED 美元管道指標，抓不到的欄位沿用上次實測值並標 cached，從未抓到則不計分。"""
    fetch = fetcher or _fetch_bytes
    snap = load_usd_plumbing_snapshot(out_path) if (out_path and out_path.exists()) else json.loads(json.dumps(DEFAULT_USD_PLUMBING))
    errors: dict[str, str] = {}
    live_sources: list[str] = []
    repo = prov.begin_fields(snap.get("repo_plumbing"))
    cred = prov.begin_fields(snap.get("credit_collateral"))
    netl = prov.begin_fields(snap.get("net_liquidity"))

    # 1. NY Fed SOFR + TGCR + SRF + CB Swaps（每個欄位各自記觀測日）
    def _nyfed(name: str, url: str, parser: Any) -> dict[str, Any]:
        try:
            res = parser(fetch(url, timeout=timeout))
        except Exception as e:
            errors[name] = str(e)
            return {}
        if not res.get("ok"):
            errors[name] = str(res.get("error"))
            return {}
        live_sources.append(name)
        return res

    sofr = _nyfed("nyfed_sofr", NYFED_SOFR_URL, lambda b: parse_nyfed_rates_json(b, "SOFR"))
    tgcr = _nyfed("nyfed_tgcr", NYFED_TGCR_URL, lambda b: parse_nyfed_rates_json(b, "TGCR"))
    srf = _nyfed("nyfed_srf", NYFED_REPO_SRF_URL, parse_nyfed_repo_ops_json)
    cbs = _nyfed("nyfed_cb_swaps", NYFED_CB_SWAPS_URL, parse_nyfed_cb_swaps_json)
    if sofr:
        # 換了新的 SOFR，舊利差就對不上，先清掉再依同日資料重算
        for k in ("sofr_iorb_bps", "sofr_tail_bps", "sofr_tgcr_bps", "sofr99_pct"):
            prov.clear_field(repo, k)
        prov.set_field(repo, "sofr_pct", sofr["rate_pct"], sofr["date"])
        if sofr.get("p99_pct") is not None:
            prov.set_field(repo, "sofr99_pct", sofr["p99_pct"], sofr["date"])
            prov.set_field(repo, "sofr_tail_bps", round((sofr["p99_pct"] - sofr["rate_pct"]) * 100.0, 2), sofr["date"])
    if tgcr:
        prov.set_field(repo, "tgcr_pct", tgcr["rate_pct"], tgcr["date"])
        if sofr and sofr["date"] == tgcr["date"]:
            prov.set_field(repo, "sofr_tgcr_bps", round((sofr["rate_pct"] - tgcr["rate_pct"]) * 100.0, 2), sofr["date"])
    if srf:
        prov.set_field(repo, "srf_takeup_usd_bn", srf["srf_takeup_usd_bn"], srf["date"])
    if cbs:
        prov.set_field(repo, "cb_swap_usd_bn", cbs["cb_swap_usd_bn"], cbs["date"])

    # 2. FRED 關鍵序列（WALCL, WTREGEN, RRPONTSYD, IORB, WLCFLPCL, DCPF3M, DTB3, BAMLH0A0HYM2, BAMLC0A0CM）
    fred_series: dict[str, list[tuple[str, float]]] = {}
    for sid in ("WALCL", "WTREGEN", "RRPONTSYD", "IORB", "WLCFLPCL", "DCPF3M", "DTB3", "BAMLH0A0HYM2", "BAMLC0A0CM"):
        try:
            pts = parse_fred_csv_series(fetch(FRED_CSV_TMPL.format(series_id=sid), timeout=timeout))
        except Exception as e:
            errors[f"fred_{sid}"] = str(e)
            continue
        if pts:
            fred_series[sid] = pts
            live_sources.append(f"fred_{sid}")
        else:
            errors[f"fred_{sid}"] = "無有效觀測值"

    if fred_series.get("WALCL"):
        nl = compute_net_liquidity_metrics(
            fred_series["WALCL"],
            fred_series.get("WTREGEN", []),
            fred_series.get("RRPONTSYD", []),
        )
        if nl.get("ok"):
            netl = prov.begin_fields(None)
            for k in (*NET_LIQ_FIELDS, "change_6w_usd_bn"):
                prov.set_field(netl, k, nl.get(k), nl["date"])
        else:
            errors["net_liquidity"] = str(nl.get("error"))

    if fred_series.get("IORB"):
        # FRED 的 IORB 會先列出未來幾天的生效值，欄位日期最多記到今天
        today_iso = dt.date.today().isoformat()
        cur = prov.value_on_or_before(fred_series["IORB"], today_iso, 30)
        if cur is not None:
            prov.set_field(repo, "iorb_pct", round(cur[1], 4), cur[0])
        # 利差只在兩邊都是這次抓到、且 IORB 取 SOFR 同日（或前 7 天內）生效值時才算
        same = prov.value_on_or_before(fred_series["IORB"], sofr["date"], 7) if sofr else None
        if same is not None:
            prov.set_field(repo, "sofr_iorb_bps", round((sofr["rate_pct"] - same[1]) * 100.0, 2), sofr["date"])
    if fred_series.get("WLCFLPCL"):
        d, v = fred_series["WLCFLPCL"][-1]
        # FRED WLCFLPCL 單位固定為百萬美元，統一換算為十億美元
        prov.set_field(repo, "discount_window_usd_bn", round(v / 1000.0, 3), d)

    if fred_series.get("DCPF3M") and fred_series.get("DTB3"):
        d, cp_v = fred_series["DCPF3M"][-1]
        tbill = prov.value_on_or_before(fred_series["DTB3"], d, 7)
        if tbill is not None:
            prov.set_field(cred, "cp_tbill_spread_bps", round((cp_v - tbill[1]) * 100.0, 2), d)
    if fred_series.get("BAMLH0A0HYM2"):
        hy_pts = fred_series["BAMLH0A0HYM2"]
        d, hy_v = hy_pts[-1]
        prov.clear_field(cred, "hy_oas_20d_chg_bps")
        prov.set_field(cred, "hy_oas_bps", round(hy_v * 100.0, 1), d)  # FRED 單位固定為百分比
        if len(hy_pts) >= 21:
            prov.set_field(cred, "hy_oas_20d_chg_bps", round((hy_v - hy_pts[-21][1]) * 100.0, 1), d)
    if fred_series.get("BAMLC0A0CM"):
        d, v = fred_series["BAMLC0A0CM"][-1]
        prov.set_field(cred, "ig_oas_bps", round(v * 100.0, 1), d)

    snap = {
        "net_liquidity": prov.finish_fields(netl, NET_LIQ_FIELDS, DEFAULT_USD_PLUMBING["net_liquidity"]),
        "repo_plumbing": prov.finish_fields(repo, REPO_FIELDS, DEFAULT_USD_PLUMBING["repo_plumbing"]),
        "credit_collateral": prov.finish_fields(cred, CREDIT_FIELDS, DEFAULT_USD_PLUMBING["credit_collateral"]),
    }
    prov.summarize_sources(snap, MAX_AGE_DAYS, version="v15", baseline_as_of=DEFAULT_USD_PLUMBING["as_of_date"])
    snap["fetched_at"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds") if live_sources else None
    snap["live_sources"] = live_sources
    snap["live_sources_count"] = len(live_sources)
    snap["sync_errors"] = errors

    if out_path is not None:
        prov.atomic_write_json(out_path, snap)
    return snap
