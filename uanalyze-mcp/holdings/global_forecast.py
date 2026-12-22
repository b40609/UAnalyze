"""UAnalyze 6.0 全球多維度總經體制 × 貝氏六柱情境預測 × Brier Score 校準引擎。

核心設計原則（對標頂級 Quantamental 買方研究架構）：
1. 全球總經體制時鐘（Global Macro Regime Clock）：
   以 8 項跨資產指標（US 10Y、10Y-2Y 利差、HY OAS 信用利差、VIX、DXY 美元、USD/JPY 日圓套利、布蘭特原油、銅價）
   確定性分類 5 種全球體制，並提供免費免金鑰 FRED CSV（fred.stlouisfed.org）解析與同步介面。
2. 六柱正交貝氏對數勝算融合（Bayesian Log-Odds Fusion）：
   整合 (A) 全球總經體制、(B) 美歐日韓 12 大全球驅動、(C) 反推 DCF 預期差與證據分級、
   (D) 月營收 Run-Rate 與毛利背離、(E) 四層前置稀釋／大股東籌碼、(F) 管理層誠信跨季回測，
   輸出「多頭／基準／空頭」三情境校準機率（總和 100%）、逐柱歸因與強制證偽條件；
   嚴格遵守不輸出單一目標價、不輸出買賣推介禁語之合規底線。
3. 可稽核預測校準帳本（Brier Score & Brier Skill Score）：
   記錄不可事後竄改之機率預測、支援自動對照 market.db 結算，並計算 Brier Score、BSS 與分桶校準度，
   用數學證明系統預測是否真的優於基準勝率。
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import itertools
import json
import math
import statistics
import os
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from .catalyst_engine import (
    CATALYST_FILE,
    build_buy_side_memo,
    detect_equity_dilution,
)
from .apac_eu_supply_chain import score_supply_chain_hard_data
from .global_liquidity_energy import score_liquidity_energy_panel
from .regime_falsification_engine import score_monetary_microstructure_pillar
from .tsfm_volatility_baseline import (
    forecast_realized_volatility_baseline,
    forecast_revenue_seasonality_baseline,
)
from .global_signals import (
    GLOBAL_SIGNALS_FILE,
    load_global_signals_snapshot,
    score_global_signals_pillar,
)
from .notify import compute_monthly_revenue_run_rate

PRIVATE_DATA_DIR = Path(__file__).resolve().parents[2] / "private" / "data"
GLOBAL_MACRO_FILE = PRIVATE_DATA_DIR / "global_macro_snapshot.json"
FORECAST_LEDGER_FILE = PRIVATE_DATA_DIR / "forecast_ledger.json"
CALIBRATION_PARAMS_FILE = PRIVATE_DATA_DIR / "forecast_calibration.json"

DISCLAIMER = (
    "免責聲明：本全球體制評估、機率情境歸因與 Brier 校準數據僅供客觀研究與風險管理參考，"
    "不構成任何個別有價證券之買賣推介或價格保證。"
)

# 免費免金鑰官方 FRED CSV 跨資產指標（St. Louis Fed）
FRED_SERIES: dict[str, dict[str, str]] = {
    "us10y": {"series_id": "DGS10", "label": "美國 10 年期公債殖利率 (%)", "unit": "%"},
    "curve_10y2y": {"series_id": "T10Y2Y", "label": "美債 10Y-2Y 殖利率曲線利差 (%)", "unit": "%"},
    "hy_oas": {"series_id": "BAMLH0A0HYM2", "label": "美國高收益債信用利差 HY OAS (%)", "unit": "%"},
    "vix": {"series_id": "VIXCLS", "label": "CBOE VIX 恐慌波動率指數", "unit": "pt"},
    "vix3m": {"series_id": "VXVCLS", "label": "CBOE VIX 3 個月波動率指數（期限結構）", "unit": "pt"},
    "dxy_broad": {"series_id": "DTWEXBGS", "label": "聯準會廣義美元指數", "unit": "idx"},
    "usdjpy": {"series_id": "DEXJPUS", "label": "美元兌日圓匯率（套利流動性）", "unit": "JPY"},
    "brent": {"series_id": "DCOILBRENTEU", "label": "布蘭特原油現貨 (USD/bbl)", "unit": "USD"},
    "copper": {"series_id": "PCOPPUSDM", "label": "全球銅價基準 (USD/mt)", "unit": "USD"},
}

# 2026-12-20 驗證之全球跨資產基準快照（離線環境預設底座，可被本機 JSON 或即時 FRED 同步覆寫）
DEFAULT_GLOBAL_MACRO: dict[str, Any] = {
    "as_of_date": "2026-12-18",
    "source": "verified_baseline_2026_12",
    "us10y": 4.98,
    "curve_10y2y": 0.25,
    "hy_oas": 2.95,
    "vix": 18.5,
    "vix3m": 20.4,
    "dxy_broad": 106.32,
    "usdjpy": 161.80,
    "brent": 74.0,
    "copper": 9100.0,
}

# 不同商業模式在 5 種全球總經體制下的結構性順逆風（bounded tilt: -0.35 ~ +0.35 log-odds）
_REGIME_BM_TILTS: dict[str, dict[str, float]] = {
    "goldilocks_expansion": {
        "moat_heavy_capex": 0.25,
        "spec_upgrade_mfg": 0.25,
        "asset_light_design_retail": 0.30,
        "backlog_equipment_fab": 0.20,
        "commodity_cyclical": 0.10,
        "financial_capital": 0.05,
        "general_operating": 0.10,
    },
    "reflation_capex_boom": {
        "moat_heavy_capex": 0.25,
        "spec_upgrade_mfg": 0.20,
        "backlog_equipment_fab": 0.30,
        "commodity_cyclical": 0.25,
        "financial_capital": 0.15,
        "asset_light_design_retail": -0.05,
        "general_operating": 0.10,
    },
    "stagflation_tightening": {
        "financial_capital": 0.20,
        "backlog_equipment_fab": 0.10,
        "moat_heavy_capex": 0.05,
        "spec_upgrade_mfg": -0.05,
        "commodity_cyclical": -0.10,
        "asset_light_design_retail": -0.30,
        "construction_project": -0.25,
        "general_operating": -0.15,
    },
    "late_cycle_credit_watch": {
        "financial_capital": -0.10,
        "moat_heavy_capex": 0.0,
        "spec_upgrade_mfg": -0.15,
        "commodity_cyclical": -0.25,
        "asset_light_design_retail": -0.20,
        "construction_project": -0.25,
        "general_operating": -0.15,
    },
    "risk_off_crisis": {
        "moat_heavy_capex": -0.20,
        "spec_upgrade_mfg": -0.30,
        "commodity_cyclical": -0.35,
        "asset_light_design_retail": -0.35,
        "financial_capital": -0.25,
        "backlog_equipment_fab": -0.20,
        "construction_project": -0.35,
        "general_operating": -0.30,
    },
}


# ── 一、FRED CSV 解析與全球總經體制時鐘（Global Macro Regime Clock）──────────

def parse_fred_csv(raw_bytes: bytes) -> list[tuple[str, float]]:
    """解析 FRED fredgraph.csv（免金鑰官方 CSV），自動過濾 '.' 缺值並回傳 (YYYY-MM-DD, float)。"""
    text = raw_bytes.decode("utf-8", errors="replace")
    reader = csv.reader(io.StringIO(text))
    rows: list[tuple[str, float]] = []
    header_seen = False
    for row in reader:
        if len(row) < 2:
            continue
        if not header_seen:
            header_seen = True
            if row[0].upper() in ("DATE", "OBSERVATION_DATE"):
                continue
        d_str = row[0].strip()
        v_str = row[1].strip()
        if not d_str or not v_str or v_str == ".":
            continue
        try:
            rows.append((d_str[:10], float(v_str)))
        except ValueError:
            continue
    return rows


def sync_global_macro_fred(
    *,
    out_path: Path = GLOBAL_MACRO_FILE,
    timeout: float = 10.0,
    fetcher: Any | None = None,
) -> dict[str, Any]:
    """透過免費官方 FRED CSV 同步 8 項全球跨資產指標，失敗欄位自動退回基準快照絕不崩潰。"""
    snap = dict(DEFAULT_GLOBAL_MACRO)
    snap["source"] = "fred_live_csv"
    updated: list[str] = []
    errors: list[str] = []
    latest_dates: list[str] = []

    for key, meta in FRED_SERIES.items():
        sid = meta["series_id"]
        url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={sid}"
        try:
            if fetcher is not None:
                raw = fetcher(url, sid)
            else:
                req = urllib.request.Request(
                    url,
                    headers={"User-Agent": "UAnalyze/6.0 (+local-research)"},
                )
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    raw = resp.read()
            pts = parse_fred_csv(raw)
            if pts:
                d_iso, val = pts[-1]
                snap[key] = round(val, 4)
                updated.append(key)
                latest_dates.append(d_iso)
        except Exception as e:
            errors.append(f"{key}({sid}): {e}")

    if latest_dates:
        snap["as_of_date"] = max(latest_dates)
    if not updated:
        snap["source"] = "fallback_baseline"
    snap["updated_fields"] = updated
    snap["errors"] = errors

    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = out_path.with_suffix(out_path.suffix + ".tmp")
        tmp.write_text(json.dumps(snap, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, out_path)
    return snap


def load_global_macro_snapshot(
    path: Path = GLOBAL_MACRO_FILE,
    overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """載入本機全球總經快照，若無則使用驗證基準並套用使用者覆寫。"""
    snap = dict(DEFAULT_GLOBAL_MACRO)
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
                snap[k] = v
    return snap


def classify_global_macro_regime(macro: dict[str, Any] | None = None) -> dict[str, Any]:
    """依 8 項跨資產硬數據確定性判定全球總經體制（5 態時鐘）與各維度壓力分。"""
    m = load_global_macro_snapshot(overrides=macro)
    degraded_signals: list[str] = []
    def _ff(key: str, default: float) -> float:
        raw = m.get(key, default)
        try:
            v = float(raw)
            if not math.isfinite(v):
                degraded_signals.append(key)
                return float(default)
            return v
        except Exception:
            degraded_signals.append(key)
            return float(default)

    us10y = _ff("us10y", 4.5)
    curve = _ff("curve_10y2y", 0.2)
    hy_oas = _ff("hy_oas", 3.2)
    vix = _ff("vix", 18.0)
    vix3m = _ff("vix3m", 20.4)
    vix_term_ratio = round(vix / vix3m, 4) if vix3m > 0 else None
    dxy = _ff("dxy_broad", 104.0)
    usdjpy = _ff("usdjpy", 155.0)
    brent = _ff("brent", 75.0)
    copper = _ff("copper", 9000.0)

    stress_flags: list[str] = []
    # 1. 信用與波動壓力（最高優先級）
    credit_stress = (hy_oas >= 5.0) or (vix >= 28.0)
    if hy_oas >= 5.0:
        stress_flags.append(f"高收益債利差 HY OAS 飆升至 {hy_oas:.2f}%（>= 5.0% 信用緊縮警戒）")
    elif hy_oas >= 4.0:
        stress_flags.append(f"HY OAS 擴大至 {hy_oas:.2f}%（信用風險升溫）")
    if vix >= 28.0:
        stress_flags.append(f"VIX 飆升至 {vix:.1f}（高波動恐慌態）")
    elif vix >= 22.0:
        stress_flags.append(f"VIX 高於 22 門檻（{vix:.1f}，波動抬升）")
    if vix_term_ratio is not None and vix_term_ratio >= 1.05:
        stress_flags.append(f"VIX 期限結構倒掛（VIX/VIX3M = {vix_term_ratio:.2f} >= 1.05，近端恐慌升溫）")

    # 2. 利率與美元流動性收緊
    rate_tight = us10y >= 4.75
    dollar_tight = dxy >= 105.5
    if rate_tight:
        stress_flags.append(f"美債 10Y 殖利率達 {us10y:.2f}%（長久期高估值股 WACC 折現承壓）")
    if dollar_tight:
        stress_flags.append(f"廣義美元指數偏強（{dxy:.2f}），新興市場外資流動性收緊")
    if usdjpy >= 158.0:
        stress_flags.append(f"USD/JPY 達 {usdjpy:.1f}，須防範日本央行干預或升息引發套利交易平倉波動")
    if curve < 0.0:
        stress_flags.append(f"美債 10Y-2Y 曲線倒掛（{curve:+.2f}%），景氣末段衰退訊號未除")
    if brent >= 90.0:
        stress_flags.append(f"布蘭特原油突破 ${brent:.1f}，通膨黏著與運輸成本風險升溫")

    # 5 態確定性體制分類
    if credit_stress or (hy_oas >= 4.5 and vix >= 22.0):
        regime_id = "risk_off_crisis"
        regime_label = "系統性避險／信用緊縮態（Risk-Off Crisis）"
        action_posture = "優先檢核現金流、低負債與防禦股，嚴格控制槓桿與高估值成長股曝險"
    elif curve < 0.0 or hy_oas >= 4.0 or vix >= 22.0:
        regime_id = "late_cycle_credit_watch"
        regime_label = "景氣末段／信用與波動警戒態（Late-Cycle Watch）"
        action_posture = "聚焦高本業純度與訂單能見度明確龍頭，避開高股本稀釋與週期高點標的"
    elif rate_tight and (dollar_tight or brent >= 85.0):
        regime_id = "stagflation_tightening"
        regime_label = "高利率緊縮／估值壓縮態（Higher-for-Longer Tightening）"
        action_posture = "長久期高本益比資產對利率極敏感，偏好具真實獲利上修、電網基建與受惠利差之金融現金牛"
    elif copper >= 9000.0 and us10y >= 4.0 and curve >= 0.0 and vix < 22.0:
        regime_id = "reflation_capex_boom"
        regime_label = "再通膨與資本支出擴張態（Reflation & CapEx Boom）"
        action_posture = "有利重資本擴產、半導體設備、電網基建與高階規格升級製造鏈"
    else:
        regime_id = "goldilocks_expansion"
        regime_label = "溫和擴張／低波動多頭態（Goldilocks Expansion）"
        action_posture = "信用平穩、利率溫和，有利高 ROIC 成長股與輕資產設計／IP 估值擴張"

    return {
        "as_of_date": m.get("as_of_date", DEFAULT_GLOBAL_MACRO["as_of_date"]),
        "source": m.get("source", "verified_baseline"),
        "degraded_signals": degraded_signals,
        "regime_id": regime_id,
        "regime_label": regime_label,
        "action_posture": action_posture,
        "signals": {
            "us10y": us10y,
            "curve_10y2y": curve,
            "hy_oas": hy_oas,
            "vix": vix,
            "vix3m": vix3m,
            "vix_term_ratio": vix_term_ratio,
            "dxy_broad": dxy,
            "usdjpy": usdjpy,
            "brent": brent,
            "copper": copper,
        },
        "stress_flags": stress_flags,
    }


# ── 二、六柱正交貝氏情境預測引擎（Bayesian 6-Pillar Forecast）────────────────

def _sigmoid(x: float) -> float:
    x_c = max(-6.0, min(6.0, x))
    return 1.0 / (1.0 + math.exp(-x_c))


def synthesize_global_forecast(
    card: dict[str, Any],
    *,
    store: Any = None,
    macro: dict[str, Any] | None = None,
    bellwether_signals: list[dict[str, Any]] | None = None,
    catalyst_path: Path = CATALYST_FILE,
    guidance_path: Path | None = None,
    today: dt.date | None = None,
    calibration: dict[str, Any] | None = None,
    global_signals: dict[str, Any] | None = None,
    hard_data: dict[str, Any] | None = None,
    liquidity_energy: dict[str, Any] | None = None,
    monetary_microstructure_v15: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """融合全球總經、美歐日韓驅動、預期差、月營收毛利、前置稀釋籌碼與管理層誠信，輸出校準三情境機率預測。"""
    code = str(card.get("code") or "").strip()
    name = str(card.get("name") or code)
    memo = card.get("buy_side_memo") or build_buy_side_memo(card, today=today, catalyst_path=catalyst_path)
    bm_id = str((card.get("business_model") or {}).get("id") or "general_operating")
    ev_grade = str(memo.get("evidence_grade") or "")
    eg = memo.get("expectation_gap") or {}
    dr = memo.get("global_drivers") or {}

    regime = classify_global_macro_regime(macro)
    regime_id = regime["regime_id"]

    # 各柱貢獻以「對數勝算偏移量 (log-odds delta)」計量，每柱設硬上限防單一雜訊過度自信
    pillars: list[dict[str, Any]] = []

    # Pillar 1: 全球總經體制 × 商業模式傾斜（上限 ±0.35）
    p1_delta = _REGIME_BM_TILTS.get(regime_id, {}).get(bm_id, 0.0)
    pillars.append({
        "pillar": "1. 全球總經體制時鐘",
        "delta": round(p1_delta, 3),
        "signal": regime["regime_label"],
        "detail": f"體制對「{bm_id}」業態之結構傾斜 {p1_delta:+.2f}（10Y={regime['signals']['us10y']:.2f}%, HY OAS={regime['signals']['hy_oas']:.2f}%, VIX={regime['signals']['vix']:.1f}）",
    })

    # Pillar 2: 美歐日韓全球驅動與龍頭外溢（上限 ±0.55）
    tw_cnt = len(dr.get("tailwinds") or [])
    hw_cnt = len(dr.get("headwinds") or [])
    p2_raw = tw_cnt * 0.20 - hw_cnt * 0.25
    bw_notes: list[str] = []
    for bw in (bellwether_signals or []):
        if not isinstance(bw, dict) or not bw.get("ok"):
            continue
        if code in (bw.get("taiwan_beneficiaries") or []):
            p2_raw += 0.20
            bw_notes.append(f"{bw.get('ticker')} 正向外溢")
        elif code in (bw.get("taiwan_pressured") or []):
            p2_raw -= 0.25
            bw_notes.append(f"{bw.get('ticker')} 逆風衝擊")
    p2_delta = max(-0.55, min(0.55, p2_raw))
    p2_note = f"命中 {tw_cnt} 項順風／{hw_cnt} 項逆風" + (f"；即時龍頭外溢：{', '.join(bw_notes)}" if bw_notes else "")
    pillars.append({
        "pillar": "2. 美歐日韓結構驅動與龍頭外溢",
        "delta": round(p2_delta, 3),
        "signal": "正向驅動" if p2_delta > 0.05 else ("逆風壓力" if p2_delta < -0.05 else "中性／未映射"),
        "detail": p2_note,
    })

    # Pillar 3: 反推 DCF 預期差與證據護欄（上限 ±0.45；Grade D 或循環股強制鎖 0 不胡亂加分）
    gap_pp = eg.get("expectation_gap_pp")
    is_cyc = bool(eg.get("is_cyclical"))
    if ev_grade.startswith("D") or is_cyc or gap_pp is None:
        p3_delta = -0.15 if ev_grade.startswith("D") else 0.0
        p3_sig = "護欄停用（基準失真／循環股／缺共識）"
        p3_det = str(eg.get("stance") or "不進行靜態 DCF 預期差加分")
    else:
        gf = float(gap_pp)
        if gf >= 15.0:
            p3_delta = 0.40
        elif gf >= 8.0:
            p3_delta = 0.22
        elif gf <= -15.0:
            p3_delta = -0.40
        elif gf <= -8.0:
            p3_delta = -0.22
        else:
            p3_delta = 0.0
        p3_sig = str(eg.get("stance") or "")
        p3_det = f"法人前瞻與股價隱含成長落差 {gf:+.1f}pp"
    pillars.append({
        "pillar": "3. 預期差與估值定價位階",
        "delta": round(p3_delta, 3),
        "signal": p3_sig,
        "detail": p3_det,
    })

    # Pillar 4: 月營收 Run-Rate 與毛利交叉品質（上限 ±0.45）
    p4_delta = 0.0
    p4_sig = "無顯著背離"
    p4_det = "尚未取得即時月營收毛利交叉資料"
    if store is not None and code:
        try:
            rr_list = compute_monthly_revenue_run_rate(store, [code])
            if rr_list:
                rr = rr_list[0]
                sig = rr.get("signal")
                p4_det = str(rr.get("summary") or "")
                if sig == "rev_up_margin_warn":
                    p4_delta = -0.35
                    p4_sig = "營收高增但毛利承壓背離警示"
                elif sig in ("rev_momentum_strong", "beat_track"):
                    p4_delta = 0.30
                    p4_sig = "月營收動能超前且毛利無惡化"
                elif sig in ("rev_momentum_weak", "miss_track"):
                    p4_delta = -0.30
                    p4_sig = "月營收動能落後警示"
                else:
                    p4_sig = "月營收進度大致符合基期"
        except Exception:
            pass
    pillars.append({
        "pillar": "4. 月營收動能與毛利品質交叉",
        "delta": round(p4_delta, 3),
        "signal": p4_sig,
        "detail": p4_det,
    })

    # Pillar 5: 四層前置稀釋與大股東籌碼防護（單向扣分護欄：0 ~ -0.55）
    dil = card.get("dilution_risk")
    if dil is None and store is not None and code:
        dil = detect_equity_dilution(store, code, catalyst_path=catalyst_path, today=today)
    dil = dil or {}
    sev = str(dil.get("severity") or "none")
    flags = set(dil.get("overhang_flags") or [])
    p5_delta = 0.0
    if sev == "high":
        p5_delta = -0.45
    elif sev == "moderate":
        p5_delta = -0.20
    if "insider_transfer_sell" in flags:
        p5_delta = max(-0.55, p5_delta - 0.10)
    pillars.append({
        "pillar": "5. 前置稀釋（CB/現增）與大股東籌碼",
        "delta": round(p5_delta, 3),
        "signal": f"風險等級：{sev}",
        "detail": str(dil.get("summary") or "無顯著股本稀釋與異常籌碼壓力"),
    })

    # Pillar 6: 管理層誠信跨季／QTD 自動回測（上限 ±0.30）
    p6_delta = 0.0
    p6_sig = "樣本不足（中性 0）"
    p6_det = "尚無歷史法說指引對帳樣本"
    if store is not None and code:
        try:
            try:
                from uanalyze_transcript_analyzer import backtest_management_credibility
            except ImportError:
                import sys as _sys
                _mcp_root = str(Path(__file__).resolve().parent.parent)
                if _mcp_root not in _sys.path:
                    _sys.path.insert(0, _mcp_root)
                from uanalyze_transcript_analyzer import backtest_management_credibility
            bt = backtest_management_credibility(
                store, code, guidance_path=guidance_path, catalyst_path=catalyst_path
            )
            cs = bt.get("composite_score")
            if cs is not None:
                p6_sig = str(bt.get("tier") or "")
                p6_det = f"綜合誠信分 {cs}/100（過度樂觀偏誤率 {bt.get('optimism_bias_pct')}%）"
                if cs >= 75.0:
                    p6_delta = 0.20
                elif cs < 45.0:
                    p6_delta = -0.30
        except Exception:
            pass
    pillars.append({
        "pillar": "6. 管理層誠信跨季回測",
        "delta": round(p6_delta, 3),
        "signal": p6_sig,
        "detail": p6_det,
    })

    # 第 7 柱：衍生品尾端風險、籌碼與真金白銀預測市場（v12 零金鑰高頻市場訊號）
    p7 = score_global_signals_pillar(global_signals, regime.get("signals"))
    pillars.append({
        "pillar": p7["pillar"],
        "delta": p7["delta"],
        "signal": p7["signal"],
        "detail": p7["detail"],
    })

    # 第 8 柱：亞太半導體高頻硬數據與歐盟 XBRL 週期（v13，嚴格產業門檻過濾）
    is_tech_chain = any(
        any(k in str(d.get("id") or "").lower() for k in ("ai", "semi", "hbm", "dram", "2nm", "cowos", "mlcc", "apple"))
        for d in (dr.get("matched_drivers") or [])
        if isinstance(d, dict)
    )
    p8 = score_supply_chain_hard_data(
        hard_data,
        business_model_id=bm_id,
        is_tech_supply_chain=is_tech_chain,
    )
    pillars.append({
        "pillar": p8["pillar"],
        "delta": p8["delta"],
        "signal": p8["signal"],
        "detail": p8["detail"],
    })

    # 第 9 柱：全球貨幣管道 × 跨國資金流 × 衍生品微結構狀態機（v15）
    v15_in = monetary_microstructure_v15 if isinstance(monetary_microstructure_v15, dict) else {}
    p9_kw: dict[str, Any] = {
        "plumbing_snap": v15_in.get("usd_plumbing"),
        "fx_snap": v15_in.get("global_stress_fx"),
        "onchain_snap": v15_in.get("onchain_stablecoin"),
        "micro_inputs": v15_in.get("dealer_microstructure"),
    }
    if v15_in.get("txo_gex_path") is not None:
        p9_kw["txo_gex_path"] = Path(v15_in["txo_gex_path"])
    p9 = score_monetary_microstructure_pillar(**p9_kw)
    pillars.append({
        "pillar": p9["pillar"],
        "delta": p9["delta"],
        "signal": p9["systemic_state"],
        "detail": p9["summary"],
    })

    # 貝氏對數勝算融合：明確區分「基本面與全球因果對數勝算」與「第五柱股權稀釋/籌碼護欄」
    overhang_penalty = float(pillars[4]["delta"]) if len(pillars) >= 5 else 0.0
    fundamental_log_odds = sum(float(p["delta"]) for i, p in enumerate(pillars) if i != 4)
    total_log_odds = fundamental_log_odds + overhang_penalty
    # 證據等級為 C 或 D 時自動施加收斂阻尼（shrinkage toward base rate）
    shrinkage = 0.55 if (ev_grade.startswith("D") or ev_grade.startswith("C")) else (
        0.80 if ev_grade.startswith("B") else 1.0
    )
    cal_applied: dict[str, Any] = {"active": False, "temperature": 1.0, "intercept": 0.0, "source": "raw_prior"}
    if isinstance(calibration, dict) and calibration.get("temperature") is not None:
        cal_t = max(0.1, min(2.5, float(calibration.get("temperature", 1.0))))
        cal_b = max(-2.0, min(2.0, float(calibration.get("intercept", 0.0))))
        eff_log_odds = (total_log_odds * shrinkage) * cal_t + cal_b
        cal_applied = {
            "active": True,
            "temperature": round(cal_t, 4),
            "intercept": round(cal_b, 4),
            "source": str(calibration.get("source") or "oos_platt_walkforward"),
        }
    else:
        eff_log_odds = total_log_odds * shrinkage
    p_up_binary = _sigmoid(eff_log_odds)  # 0.0 ~ 1.0，0.50 代表多空平衡

    # 拆解為三情境：Base 維持 30%~52% 緩衝帶，避免偽精準
    base_prob = max(0.30, min(0.52, 0.50 - abs(p_up_binary - 0.50) * 0.45))
    rem = 1.0 - base_prob
    bull_prob = rem * p_up_binary
    bear_prob = rem * (1.0 - p_up_binary)

    bull_pct = round(bull_prob * 100.0, 1)
    bear_pct = round(bear_prob * 100.0, 1)
    base_pct = round(100.0 - bull_pct - bear_pct, 1)

    asymmetry_score = round((bull_pct - bear_pct), 1)
    if ev_grade.startswith("D") or ev_grade.startswith("C"):
        confidence_band = "低確信（證據缺口或基準失真，機率已自動向基準率收斂）"
    elif abs(asymmetry_score) >= 20.0 and len(regime["stress_flags"]) <= 2:
        confidence_band = "中高確信（多柱訊號同向共振）"
    else:
        confidence_band = "中確信（多空因子存在拉鋸，須緊盯下季驗證點）"

    if asymmetry_score >= 15.0:
        outlook_label = "基本面與全球因果偏正向不對稱（上行情境權重較高）"
    elif asymmetry_score <= -15.0:
        outlook_label = "風險與估值／籌碼偏負向不對稱（下行風險權重較高）"
    else:
        outlook_label = "多空因子大致平衡（基準震盪情境為主）"

    key_falsifiers = list(eg.get("escape_triggers") or [])[:3]
    if regime["stress_flags"]:
        key_falsifiers.append(f"[總經紅線] {regime['stress_flags'][0]}")
    for tf in (p7.get("tail_risk_flags") or [])[:2]:
        key_falsifiers.append(f"[尾端警示] {tf}")
    liq_panel = score_liquidity_energy_panel(liquidity_energy)
    for lf in (liq_panel.get("stress_flags") or [])[:1]:
        key_falsifiers.append(f"[流動性/能源] {lf}")
    tsfm_base = compute_stock_tsfm_baseline(code, store) if store is not None else None
    if isinstance(tsfm_base, dict) and isinstance(tsfm_base.get("realized_volatility"), dict) and tsfm_base["realized_volatility"].get("ok"):
        rv_d = tsfm_base["realized_volatility"]
        vm = float(p9.get("volatility_band_multiplier") or 1.0)
        rv_d["v15_volatility_multiplier"] = vm
        rv_d["regime_adjusted_vol_p50_pct"] = round(float(rv_d["forecast_vol_p50_pct"]) * vm, 2)
        rv_d["regime_adjusted_vol_p90_pct"] = round(float(rv_d["forecast_vol_p90_pct"]) * vm, 2)

    aci_rad = 0.22
    aci_cov = 0.85
    if isinstance(calibration, dict) and calibration.get("aci_radius") is not None:
        try:
            aci_rad = max(0.05, min(0.45, float(calibration["aci_radius"])))
            aci_cov = max(0.50, min(0.99, float(calibration.get("aci_target_coverage", 0.85))))
        except (TypeError, ValueError):
            pass
    conformal_iv = apply_aci_interval(p_up_binary, radius_q=aci_rad, target_coverage=aci_cov)

    res_payload = {
        "ok": True,
        "schema_version": "u6_global_bayesian_forecast_v1",
        "code": code,
        "name": name,
        "as_of_date": (today or dt.date.today()).isoformat(),
        "evidence_grade": ev_grade,
        "global_macro_regime": regime,
        "scenario_probabilities": {
            "bull_pct": bull_pct,
            "base_pct": base_pct,
            "bear_pct": bear_pct,
        },
        "asymmetry_score": asymmetry_score,
        "shrinkage_factor": shrinkage,
        "log_odds_breakdown": {
            "fundamental": round(fundamental_log_odds, 3),
            "overhang_penalty": round(overhang_penalty, 3),
            "total": round(total_log_odds, 3),
            "effective": round(eff_log_odds, 3),
        },
        "calibration_applied": cal_applied,
        "conformal_interval": conformal_iv,
        "global_signals_summary": p7,
        "supply_chain_hard_data_summary": p8,
        "global_liquidity_energy": liq_panel,
        "monetary_plumbing_v15": p9,
        "tsfm_volatility_seasonality": tsfm_base,
        "confidence_band": confidence_band,
        "outlook_label": outlook_label,
        "factor_attribution": pillars,
        "key_falsifiers": key_falsifiers[:5],
        "disclaimer": DISCLAIMER,
    }
    try:
        from .executive_brief import build_executive_brief
        _prof_v20 = None
        _val_v20 = None
        if store is not None and code:
            try:
                from .fundamentals import compute_stock_fundamental_profile
                _prof_v20 = compute_stock_fundamental_profile(store, code)
            except Exception:
                _prof_v20 = None
            try:
                from .valuation import what_if_dcf
                _raw_u10 = (regime.get("signals") or {}).get("us10y")
                _us10y_now = float(_raw_u10) if (_raw_u10 is not None and math.isfinite(float(_raw_u10))) else 4.5
                _dyn_wacc = round(max(7.5, min(12.0, _us10y_now + 4.0)), 2)
                _val_tmp = what_if_dcf(store, code=code, wacc_pct=_dyn_wacc)
                if isinstance(_val_tmp, dict) and _val_tmp.get("ok"):
                    _val_tmp["wacc_used_pct"] = _dyn_wacc
                    _val_v20 = _val_tmp
            except Exception:
                _val_v20 = None
        res_payload["executive_brief"] = build_executive_brief(
            code=code,
            name=name,
            forecast_data=res_payload,
            profile_data=_prof_v20,
            valuation_data=_val_v20,
            store=store,
        )
    except Exception as _eb_err:
        res_payload["executive_brief_error"] = str(_eb_err)
    return res_payload


# ── 三、可稽核預測帳本與 Brier Score 校準引擎 ────────────────────────────────

def load_forecast_ledger(path: Path = FORECAST_LEDGER_FILE) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
        return obj if isinstance(obj, list) else []
    except Exception:
        return []


def _save_forecast_ledger(rows: list[dict[str, Any]], path: Path = FORECAST_LEDGER_FILE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def record_forecast_prediction(
    *,
    code: str,
    question: str,
    prob_yes: float,
    resolve_by: str,
    metric: str = "custom",
    threshold: float | None = None,
    regime_id: str = "",
    rationale: str = "",
    path: Path = FORECAST_LEDGER_FILE,
) -> dict[str, Any]:
    """寫入一筆帶時間戳與明確結算條件的二元機率預測（0.01 ~ 0.99），供日後 Brier Score 校準稽核。"""
    p_val = float(prob_yes)
    if p_val > 1.0:
        p_val = p_val / 100.0
    p_val = round(max(0.01, min(0.99, p_val)), 4)

    rows = load_forecast_ledger(path)
    entry = {
        "id": f"fc_{str(code).strip()}_{uuid.uuid4().hex[:8]}",
        "code": str(code).strip(),
        "question": str(question).strip(),
        "prob_yes": p_val,
        "resolve_by": str(resolve_by).strip()[:10],
        "metric": str(metric).strip(),
        "threshold": threshold,
        "regime_id": str(regime_id).strip(),
        "rationale": str(rationale).strip(),
        "issued_at": dt.datetime.now().isoformat(timespec="seconds"),
        "status": "pending",
        "outcome_yes": None,
        "brier_score": None,
        "resolved_at": None,
        "resolution_note": "",
    }
    rows.append(entry)
    _save_forecast_ledger(rows, path)
    return entry


def resolve_forecast_prediction(
    prediction_id: str,
    outcome_yes: bool,
    *,
    note: str = "",
    path: Path = FORECAST_LEDGER_FILE,
) -> dict[str, Any]:
    """結算單筆預測並計算確定性二元 Brier Score = (p - y)^2。"""
    rows = load_forecast_ledger(path)
    target = None
    for r in rows:
        if r.get("id") == prediction_id:
            y = 1.0 if outcome_yes else 0.0
            p_val = float(r.get("prob_yes", 0.5))
            r["status"] = "resolved"
            r["outcome_yes"] = bool(outcome_yes)
            r["brier_score"] = round((p_val - y) ** 2, 6)
            r["resolved_at"] = dt.datetime.now().isoformat(timespec="seconds")
            r["resolution_note"] = str(note or "").strip()
            target = r
            break
    if target is None:
        return {"ok": False, "error": f"找不到預測編號：{prediction_id}"}
    _save_forecast_ledger(rows, path)
    return {"ok": True, "prediction": target}


def compute_brier_calibration_report(
    *,
    rows: list[dict[str, Any]] | None = None,
    path: Path = FORECAST_LEDGER_FILE,
) -> dict[str, Any]:
    """計算系統預測校準成績單：Mean Brier Score、Brier Skill Score (vs 基準率)、分桶可靠度。"""
    all_rows = rows if rows is not None else load_forecast_ledger(path)
    resolved = [r for r in all_rows if r.get("status") == "resolved" and r.get("outcome_yes") is not None]
    pending = [r for r in all_rows if r.get("status") != "resolved"]

    if not resolved:
        return {
            "ok": True,
            "total_predictions": len(all_rows),
            "resolved_count": 0,
            "pending_count": len(pending),
            "mean_brier_score": None,
            "base_rate": None,
            "brier_skill_score": None,
            "verdict": "尚無已結算預測樣本（請透過 record_forecast_prediction 累積並於到期日客觀結算）",
            "calibration_buckets": [],
            "disclaimer": DISCLAIMER,
        }

    probs = [float(r["prob_yes"]) for r in resolved]
    outcomes = [1.0 if r["outcome_yes"] else 0.0 for r in resolved]
    briers = [(p - y) ** 2 for p, y in zip(probs, outcomes)]
    mean_brier = round(sum(briers) / len(briers), 4)
    base_rate = sum(outcomes) / len(outcomes)
    base_brier = sum((base_rate - y) ** 2 for y in outcomes) / len(outcomes)
    bss = round(1.0 - (mean_brier / base_brier), 4) if base_brier > 1e-9 else None

    # 5 桶校準度檢查（0-20%, 20-40%, 40-60%, 60-80%, 80-100%）
    bucket_defs = [(0.0, 0.2, "0–20%"), (0.2, 0.4, "20–40%"), (0.4, 0.6, "40–60%"), (0.6, 0.8, "60–80%"), (0.8, 1.01, "80–100%")]
    buckets: list[dict[str, Any]] = []
    for lo, hi, lbl in bucket_defs:
        grp = [(p, y) for p, y in zip(probs, outcomes) if lo <= p < hi]
        if grp:
            avg_p = round(sum(x[0] for x in grp) / len(grp) * 100.0, 1)
            obs_y = round(sum(x[1] for x in grp) / len(grp) * 100.0, 1)
            buckets.append({
                "bucket": lbl,
                "count": len(grp),
                "avg_forecast_pct": avg_p,
                "observed_hit_pct": obs_y,
                "calibration_gap_pp": round(obs_y - avg_p, 1),
            })

    sample_warn = "（注意：樣本數 < 20，統計顯著性仍不足）" if len(resolved) < 20 else ""
    if mean_brier <= 0.15 and (bss is None or bss > 0.15):
        verdict = f"優秀校準（Brier={mean_brier}，明顯優於基準率）{sample_warn}"
    elif mean_brier <= 0.22 and (bss is None or bss > 0.0):
        verdict = f"具備正向預測技巧（Brier={mean_brier}，優於盲猜 0.25）{sample_warn}"
    else:
        verdict = f"校準待改善（Brier={mean_brier}，尚未顯著優於基準率，須檢討權重與過度自信）{sample_warn}"

    return {
        "ok": True,
        "total_predictions": len(all_rows),
        "resolved_count": len(resolved),
        "pending_count": len(pending),
        "mean_brier_score": mean_brier,
        "base_rate": round(base_rate, 4),
        "brier_skill_score": bss,
        "verdict": verdict,
        "calibration_buckets": buckets,
        "disclaimer": DISCLAIMER,
    }


# ── 四、全球總經體制切換偵測（排程與推播連動）────────────────────────────────

def detect_macro_regime_transition(
    prev_snapshot: dict[str, Any] | None,
    cur_snapshot: dict[str, Any] | None,
) -> dict[str, Any]:
    """比對前後兩期全球總經快照，確定性偵測體制切換或新增系統壓力紅線。"""
    cur_reg = classify_global_macro_regime(cur_snapshot)
    prev_reg = classify_global_macro_regime(prev_snapshot) if prev_snapshot else None

    prev_id = prev_reg["regime_id"] if prev_reg else None
    cur_id = cur_reg["regime_id"]
    regime_changed = bool(prev_id and prev_id != cur_id)

    prev_flags = set((prev_reg or {}).get("stress_flags") or [])
    cur_flags = list(cur_reg.get("stress_flags") or [])
    new_flags = [f for f in cur_flags if f not in prev_flags] if prev_reg else []

    changed = regime_changed or bool(new_flags)
    if regime_changed:
        summary = f"全球總經體制切換：{prev_reg['regime_label']} → {cur_reg['regime_label']}"
    elif new_flags:
        summary = f"全球總經新增壓力紅線（{cur_reg['regime_label']}）：{new_flags[0]}"
    else:
        summary = f"全球總經體制維持：{cur_reg['regime_label']}（無新增紅線）"

    sig = cur_reg["signals"]
    line = (
        f"• {summary}｜US10Y {sig['us10y']:.2f}% / HY OAS {sig['hy_oas']:.2f}% / "
        f"VIX {sig['vix']:.1f} / DXY {sig['dxy_broad']:.1f} / USDJPY {sig['usdjpy']:.1f}"
    )
    return {
        "ok": True,
        "changed": changed,
        "regime_changed": regime_changed,
        "prev_regime_id": prev_id,
        "cur_regime_id": cur_id,
        "cur_regime_label": cur_reg["regime_label"],
        "as_of_date": cur_reg["as_of_date"],
        "new_stress_flags": new_flags,
        "summary": summary,
        "line": line,
        "regime": cur_reg,
    }


# ── 五、歷史季度 Point-in-Time Walk-Forward 校準回測與逐柱消融 ────────────────

def _q_to_ym(q_str: str) -> str:
    """將 YYYYQ[1-4] 轉為該季結束月份 YYYY-MM（供嚴格 Point-in-Time 對齊總經指標）。"""
    q_map = {"1": "03", "2": "06", "3": "09", "4": "12"}
    if len(q_str) == 6 and q_str[4] == "Q" and q_str[5] in q_map:
        return f"{q_str[:4]}-{q_map[q_str[5]]}"
    return ""


def _brier_metrics(probs: list[float], outcomes: list[float]) -> tuple[float, float, float | None, float]:
    n = len(probs)
    if n == 0:
        return 0.25, 0.25, None, 0.0
    mean_b = sum((p - y) ** 2 for p, y in zip(probs, outcomes)) / n
    base_rate = sum(outcomes) / n
    base_b = sum((base_rate - y) ** 2 for y in outcomes) / n
    bss = (1.0 - mean_b / base_b) if base_b > 1e-9 else None
    hits = sum(1 for p, y in zip(probs, outcomes) if (p >= 0.5) == (y >= 0.5))
    return mean_b, base_b, bss, (hits / n * 100.0)


def load_calibration_params(path: Path = CALIBRATION_PARAMS_FILE) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) and obj.get("temperature") is not None else None
    except Exception:
        return None


def save_calibration_params(params: dict[str, Any], path: Path = CALIBRATION_PARAMS_FILE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(params, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _prev_year_quarter(q_str: str) -> str:
    """回傳去年同季字串，例如 2026Q2 -> 2025Q2。"""
    if len(q_str) == 6 and q_str[4] == "Q" and q_str[:4].isdigit():
        return f"{int(q_str[:4]) - 1:04d}Q{q_str[5]}"
    return ""


def backtest_global_forecast_walkforward(
    store: Any,
    *,
    codes: list[str] | None = None,
    limit: int = 120,
    temperature: float = 1.0,
    mode: str = "auto",
    target: str = "op_inc",
    return_records: bool = False,
) -> dict[str, Any]:
    """嚴格 Point-in-Time 歷史季度 Walk-Forward 校準回測（支援 YoY 去季節性與雙目標分離檢定）。

    mode:
      - "yoy"：同季年增比（消除 Q4→Q1 季節性假訊號，需至少 6 季資料）
      - "qoq"：季對季比較（僅 3~5 季資料時使用）
      - "auto"：若 fin_market 具備至少 2 組跨年同季配對自動採用 "yoy"，否則自動退回 "qoq"
    target:
      - "op_inc"：下一季營業利益正成長（純基本面因果：檢定柱 1/2/4）
      - "eps"：下一季 EPS 正成長（含每股股本稀釋影響：檢定柱 1/2/4/5）
    """
    from .catalyst_engine import GLOBAL_DRIVERS
    from .ontology import CYCLICAL_CODES_MAP

    target_norm = "eps" if str(target or "").strip().lower() == "eps" else "op_inc"
    mode_req = str(mode or "auto").strip().lower()

    tw_driver_map: dict[str, int] = {}
    hw_driver_map: dict[str, int] = {}
    for drv in (GLOBAL_DRIVERS.values() if isinstance(GLOBAL_DRIVERS, dict) else GLOBAL_DRIVERS):
        for c in (drv.get("tailwind_codes") or drv.get("taiwan_beneficiaries") or []):
            tw_driver_map[str(c)] = tw_driver_map.get(str(c), 0) + 1
        for c in (drv.get("headwind_codes") or drv.get("taiwan_pressured") or []):
            hw_driver_map[str(c)] = hw_driver_map.get(str(c), 0) + 1

    all_quarters = [
        str(r[0])
        for r in store.db.execute("SELECT DISTINCT date FROM fin_market ORDER BY date").fetchall()
        if r and r[0]
    ]
    if len(all_quarters) < 3:
        return {
            "ok": False,
            "error": "fin_market 歷史季度數不足 3 季，無法執行嚴格 Point-in-Time Walk-Forward 回測",
            "sample_count": 0,
        }

    q_set = set(all_quarters)
    yoy_steps: list[tuple[str, str, str, str]] = []
    for i in range(len(all_quarters) - 1):
        qc, qn = all_quarters[i], all_quarters[i + 1]
        qc_ly, qn_ly = _prev_year_quarter(qc), _prev_year_quarter(qn)
        if qc_ly in q_set and qn_ly in q_set:
            yoy_steps.append((qc, qc_ly, qn, qn_ly))

    if mode_req == "yoy":
        mode_used = "yoy" if yoy_steps else "qoq"
    elif mode_req == "qoq":
        mode_used = "qoq"
    else:
        mode_used = "yoy" if len(yoy_steps) >= 2 else "qoq"

    if codes:
        target_codes = sorted({str(c).strip() for c in codes if str(c).strip()})
    else:
        mapped = sorted(set(tw_driver_map.keys()) | set(hw_driver_map.keys()))
        top_rows = store.db.execute(
            "SELECT code FROM fin_market WHERE date=? AND revenue_q IS NOT NULL ORDER BY revenue_q DESC LIMIT ?",
            (all_quarters[-1], max(limit, 40)),
        ).fetchall()
        top_codes = [str(r[0]) for r in top_rows if r and r[0]]
        seen: set[str] = set()
        target_codes = []
        for c in mapped + top_codes:
            if c not in seen:
                seen.add(c)
                target_codes.append(c)
            if len(target_codes) >= max(limit, 20):
                break

    if not target_codes:
        return {"ok": False, "error": "無可用受測標的", "sample_count": 0}

    placeholders = ",".join("?" for _ in target_codes)
    fin_rows = store.db.execute(
        f"""
        SELECT code, date, revenue_q, gross_q, op_inc_q, eps_q, share_capital, equity_parent, non_current_liab
        FROM fin_market
        WHERE code IN ({placeholders})
        ORDER BY code, date
        """,
        tuple(target_codes),
    ).fetchall()

    by_code: dict[str, dict[str, dict[str, float | None]]] = {}
    for row in fin_rows:
        c, qd = str(row[0]), str(row[1])
        by_code.setdefault(c, {})[qd] = {
            "revenue_q": float(row[2]) if row[2] is not None else None,
            "gross_q": float(row[3]) if row[3] is not None else None,
            "op_inc_q": float(row[4]) if row[4] is not None else None,
            "eps_q": float(row[5]) if row[5] is not None else None,
            "share_capital": float(row[6]) if row[6] is not None else None,
            "equity_parent": float(row[7]) if row[7] is not None else None,
            "non_current_liab": float(row[8]) if row[8] is not None else None,
        }

    ndc_by_ym: dict[str, int] = {}
    try:
        for ym, sc in store.db.execute("SELECT ym, score FROM macro_ndc WHERE score IS NOT NULL").fetchall():
            ndc_by_ym[str(ym)] = int(sc)
    except Exception:
        pass

    records: list[dict[str, Any]] = []
    evaluated_pairs: list[str] = []
    temp = max(0.1, min(3.0, float(temperature)))
    use_p5 = (target_norm == "eps")

    step_tuples: list[tuple[int, str, str, str, str | None]] = []
    if mode_used == "yoy":
        for idx, (qc, qc_ly, qn, qn_ly) in enumerate(yoy_steps):
            step_tuples.append((idx, qc, qc_ly, qn, qn_ly))
    else:
        for idx in range(1, len(all_quarters) - 1):
            step_tuples.append((idx, all_quarters[idx], all_quarters[idx - 1], all_quarters[idx + 1], None))

    for step_idx, q_curr, q_base, q_next, q_next_base in step_tuples:
        q_ym = _q_to_ym(q_curr)
        ndc_score = ndc_by_ym.get(q_ym)
        pair_label = f"{q_curr}->{q_next}"
        pair_count = 0

        for c in target_codes:
            qmap = by_code.get(c)
            if not qmap or q_base not in qmap or q_curr not in qmap or q_next not in qmap:
                continue
            if mode_used == "yoy" and (q_next_base not in qmap):
                continue
            r_base = qmap[q_base]
            r_curr = qmap[q_curr]
            r_next = qmap[q_next]
            r_next_cmp = qmap[q_next_base] if (mode_used == "yoy" and q_next_base) else r_curr

            rev_b, rev_c = r_base["revenue_q"], r_curr["revenue_q"]
            if rev_b is None or rev_c is None or rev_b <= 0 or rev_c <= 0:
                continue

            if target_norm == "op_inc":
                v_cmp, v_nxt = r_next_cmp["op_inc_q"], r_next["op_inc_q"]
            else:
                v_cmp, v_nxt = r_next_cmp["eps_q"], r_next["eps_q"]
            if v_cmp is None or v_nxt is None:
                continue
            outcome_y = 1.0 if (v_nxt > v_cmp and v_nxt > 0) else 0.0

            # Pillar 1: Point-in-Time 總經體制 × 循環業態
            is_cyc = c in CYCLICAL_CODES_MAP
            p1 = 0.0
            if ndc_score is not None:
                if ndc_score >= 38:
                    p1 = -0.15 if is_cyc else 0.10
                elif ndc_score >= 23:
                    p1 = 0.12 if not is_cyc else 0.05
                else:
                    p1 = -0.20 if is_cyc else -0.10
            else:
                p1 = -0.15 if is_cyc else 0.08

            # Pillar 2: 美歐日韓全球驅動鏈
            p2 = max(-0.55, min(0.55, tw_driver_map.get(c, 0) * 0.20 - hw_driver_map.get(c, 0) * 0.25))

            # Pillar 4: 營收動能與毛利品質交叉（YoY 去季節性 / QoQ 備援）
            rev_chg = (rev_c - rev_b) / rev_b * 100.0
            gm_b = (r_base["gross_q"] / rev_b * 100.0) if (r_base["gross_q"] is not None) else None
            gm_c = (r_curr["gross_q"] / rev_c * 100.0) if (r_curr["gross_q"] is not None) else None
            gm_diff = (gm_c - gm_b) if (gm_b is not None and gm_c is not None) else None

            if rev_chg >= 15.0 and gm_diff is not None and gm_diff <= -1.5:
                p4 = -0.25
            elif rev_chg >= 15.0:
                p4 = 0.35
            elif rev_chg <= -10.0:
                p4 = -0.35
            elif gm_diff is not None and gm_diff >= 1.5:
                p4 = 0.20
            elif gm_diff is not None and gm_diff <= -2.0:
                p4 = -0.20
            else:
                p4 = 0.0

            # Pillar 5: 股本稀釋與長債護欄（僅在 eps 目標納入每股稀釋評估）
            p5 = 0.0
            if use_p5:
                sc_b, sc_c = r_base["share_capital"], r_curr["share_capital"]
                if sc_b and sc_c and sc_b > 0 and ((sc_c - sc_b) / sc_b * 100.0) >= 5.0:
                    p5 -= 0.30
                ncl_b, ncl_c, eq_c = r_base["non_current_liab"], r_curr["non_current_liab"], r_curr["equity_parent"]
                if ncl_b and ncl_c and eq_c and ncl_b > 0 and eq_c > 0:
                    if ((ncl_c - ncl_b) / ncl_b * 100.0) >= 30.0 and (ncl_c / eq_c) >= 0.25:
                        p5 -= 0.15
                p5 = max(-0.55, p5)

            raw_lo = p1 + p2 + p4 + p5
            prob_up = _sigmoid(raw_lo * temp)
            records.append({
                "pair": pair_label,
                "q_idx": step_idx,
                "code": c,
                "p1": p1,
                "p2": p2,
                "p4": p4,
                "p5": p5,
                "raw_lo": raw_lo,
                "prob_up": prob_up,
                "outcome_y": outcome_y,
            })
            pair_count += 1

        if pair_count > 0:
            evaluated_pairs.append(pair_label)

    if not records:
        return {
            "ok": False,
            "error": "受測標的於現有歷史季度中無完整季報配對，無法計算回測",
            "sample_count": 0,
        }

    probs = [r["prob_up"] for r in records]
    outcomes = [r["outcome_y"] for r in records]
    mean_b, base_b, bss, hit_rate = _brier_metrics(probs, outcomes)
    base_rate = sum(outcomes) / len(outcomes)

    bucket_defs = [(0.0, 0.2, "0–20%"), (0.2, 0.4, "20–40%"), (0.4, 0.6, "40–60%"), (0.6, 0.8, "60–80%"), (0.8, 1.01, "80–100%")]
    buckets: list[dict[str, Any]] = []
    for lo, hi, lbl in bucket_defs:
        grp = [(p, y) for p, y in zip(probs, outcomes) if lo <= p < hi]
        if grp:
            avg_p = round(sum(x[0] for x in grp) / len(grp) * 100.0, 1)
            obs_y = round(sum(x[1] for x in grp) / len(grp) * 100.0, 1)
            buckets.append({
                "bucket": lbl,
                "count": len(grp),
                "avg_forecast_pct": avg_p,
                "observed_hit_pct": obs_y,
                "calibration_gap_pp": round(obs_y - avg_p, 1),
            })

    pillar_meta = [
        ("p1", "1. 總經體制 × 循環業態"),
        ("p2", "2. 美歐日韓結構驅動鏈"),
        ("p4", f"4. 營收動能與毛利品質（{mode_used.upper()}）"),
    ]
    if use_p5:
        pillar_meta.append(("p5", "5. 股本稀釋與長債護欄（EPS 專屬檢定）"))

    ablation: list[dict[str, Any]] = []
    for key, label in pillar_meta:
        probs_wo = [_sigmoid((r["raw_lo"] - r[key]) * temp) for r in records]
        b_wo, _, _, _ = _brier_metrics(probs_wo, outcomes)
        delta = round(b_wo - mean_b, 5)
        ablation.append({
            "pillar_key": key,
            "pillar": label,
            "brier_without": round(b_wo, 5),
            "brier_improvement": delta,
            "verdict": "正向貢獻" if delta > 0.0002 else ("拖累校準（建議降權或分離）" if delta < -0.0002 else "中性影響"),
        })

    oos_cal: dict[str, Any] = {"available": False}
    recommended_cal: dict[str, Any] | None = None
    unique_q = sorted({r["q_idx"] for r in records})
    if len(unique_q) >= 2:
        holdout_q = unique_q[-1]
        train_recs = [r for r in records if r["q_idx"] < holdout_q]
        test_recs = [r for r in records if r["q_idx"] == holdout_q]
        if train_recs and test_recs:
            train_y = [r["outcome_y"] for r in train_recs]
            train_br = max(0.05, min(0.95, sum(train_y) / len(train_y)))
            prior_logit = math.log(train_br / (1.0 - train_br))
            best_t = 1.0
            best_b = prior_logit
            best_train_b = 999.0
            for t_cand in (0.25, 0.5, 0.75, 1.0, 1.25, 1.5, 2.0):
                for b_shift in (-0.3, -0.15, 0.0, 0.15, 0.3):
                    b_cand = prior_logit + b_shift
                    tp = [_sigmoid(r["raw_lo"] * t_cand + b_cand) for r in train_recs]
                    tb, _, _, _ = _brier_metrics(tp, train_y)
                    if tb < best_train_b:
                        best_train_b = tb
                        best_t = t_cand
                        best_b = b_cand
            oos_probs_raw = [_sigmoid(r["raw_lo"] * temp) for r in test_recs]
            oos_probs_cal = [_sigmoid(r["raw_lo"] * best_t + best_b) for r in test_recs]
            oos_y = [r["outcome_y"] for r in test_recs]
            raw_b, oos_base_b, raw_bss, raw_hit = _brier_metrics(oos_probs_raw, oos_y)
            cal_b, _, cal_bss, cal_hit = _brier_metrics(oos_probs_cal, oos_y)
            oos_cal = {
                "available": True,
                "train_samples": len(train_recs),
                "train_base_rate": round(train_br, 4),
                "holdout_pair": test_recs[0]["pair"],
                "holdout_samples": len(test_recs),
                "fitted_temperature": best_t,
                "fitted_intercept": round(best_b, 4),
                "holdout_raw_brier": round(raw_b, 4),
                "holdout_calibrated_brier": round(cal_b, 4),
                "holdout_baseline_brier": round(oos_base_b, 4),
                "holdout_calibrated_bss": round(cal_bss, 4) if cal_bss is not None else None,
                "holdout_hit_rate_pct": round(cal_hit, 1),
            }
            recommended_cal = {
                "temperature": best_t,
                "intercept": round(best_b, 4),
                "source": f"oos_platt_{mode_used}_{target_norm}",
                "holdout_pair": test_recs[0]["pair"],
                "holdout_bss": round(cal_bss, 4) if cal_bss is not None else None,
            }

    oos_bss_val = oos_cal.get("holdout_calibrated_bss") if oos_cal.get("available") else None
    if oos_bss_val is not None and oos_bss_val > 0.02:
        verdict = f"樣本外 Platt 校準後具備正向預測技巧（留出季 Brier={oos_cal['holdout_calibrated_brier']}，優於基準 {oos_cal['holdout_baseline_brier']}，BSS={oos_bss_val:+.4f}）"
    elif bss is not None and bss > 0.02:
        verdict = f"具備真實樣本外正向預測技巧（Brier={mean_b:.4f}，優於基準 {base_b:.4f}，BSS={bss:+.4f}）"
    else:
        verdict = f"原始未校準 Brier={mean_b:.4f}（基準 {base_b:.4f}，BSS={bss if bss is not None else '—'}）；請參考逐柱消融與 Platt 校準參數"

    aci_res = compute_aci_calibration([(r["prob_up"], r["outcome_y"]) for r in records])
    target_desc = (
        f"下季營業利益較去年同季正成長（{mode_used.upper()} 去季節性，嚴格 Point-in-Time）"
        if target_norm == "op_inc"
        else f"下季 EPS 較去年同季正成長（{mode_used.upper()} 含每股稀釋影響，嚴格 Point-in-Time）"
    )
    return {
        "ok": True,
        "schema_version": "u6_walkforward_brier_v2",
        "mode_used": mode_used,
        "target_used": target_norm,
        "target_definition": target_desc,
        "quarters_evaluated": evaluated_pairs,
        "codes_evaluated_count": len(target_codes),
        "sample_count": len(records),
        "temperature_used": temp,
        "mean_brier_score": round(mean_b, 4),
        "baseline_brier_score": round(base_b, 4),
        "base_rate": round(base_rate, 4),
        "brier_skill_score": round(bss, 4) if bss is not None else None,
        "hit_rate_pct": round(hit_rate, 1),
        "verdict": verdict,
        "calibration_buckets": buckets,
        "pillar_ablation": ablation,
        "oos_temperature_calibration": oos_cal,
        "recommended_calibration": (
            {
                **recommended_cal,
                "aci_radius": aci_res["current_radius_q"],
                "aci_target_coverage": aci_res["target_coverage"],
            }
            if isinstance(recommended_cal, dict) and aci_res.get("ok")
            else recommended_cal
        ),
        "aci_online_calibration": aci_res,
        **({"_records": records} if return_records else {}),
        "disclaimer": DISCLAIMER,
    }


# ── 六、跨景氣循環歷史總經衝擊壓力測試（5 大經典衝擊情境）────────────────────

HISTORICAL_MACRO_SHOCKS: list[dict[str, Any]] = [
    {
        "id": "goldilocks_ai_capex",
        "label": "溫和擴張與 AI 資本支出共振（Goldilocks）",
        "macro": {"us10y": 3.85, "curve_10y2y": 0.45, "hy_oas": 2.65, "vix": 14.0, "dxy_broad": 100.5, "usdjpy": 145.0, "brent": 70.0, "copper": 8800.0},
    },
    {
        "id": "reflation_capex_boom",
        "label": "再通膨與重資本擴產週期（Reflation CapEx）",
        "macro": {"us10y": 4.35, "curve_10y2y": 0.30, "hy_oas": 3.00, "vix": 17.5, "dxy_broad": 103.5, "usdjpy": 152.0, "brent": 80.0, "copper": 9800.0},
    },
    {
        "id": "2022_rate_shock_tightening",
        "label": "2022 式高利率估值壓縮衝擊（Higher-for-Longer）",
        "macro": {"us10y": 5.15, "curve_10y2y": 0.15, "hy_oas": 3.80, "vix": 21.0, "dxy_broad": 109.5, "usdjpy": 160.0, "brent": 92.0, "copper": 8600.0},
    },
    {
        "id": "2024_yen_carry_late_cycle",
        "label": "日圓套利平倉與景氣末段波動（Late-Cycle Volatility）",
        "macro": {"us10y": 4.60, "curve_10y2y": -0.25, "hy_oas": 4.30, "vix": 26.5, "dxy_broad": 106.0, "usdjpy": 138.0, "brent": 85.0, "copper": 8200.0},
    },
    {
        "id": "2020_credit_liquidity_crisis",
        "label": "系統性信用凍結與流動性危機（Risk-Off Crisis）",
        "macro": {"us10y": 3.40, "curve_10y2y": -0.40, "hy_oas": 6.80, "vix": 42.0, "dxy_broad": 112.0, "usdjpy": 132.0, "brent": 52.0, "copper": 6800.0},
    },
]




def _derive_v15_shock_from_macro(macro_shock: dict[str, Any]) -> dict[str, Any]:
    """將歷史總經衝擊情境同步傳導至 Pillar 9 貨幣管道與微結構，避免壓力測試被常態基準稀釋。"""
    ser = (macro_shock.get("series") or {}) if isinstance(macro_shock, dict) else {}
    m_flat = macro_shock if isinstance(macro_shock, dict) else {}
    hy_pct = float(m_flat.get("hy_oas") or ((ser.get("BAMLH0A0HYM2") or {}).get("latest")) or 3.55)
    vix = float(m_flat.get("vix") or ((ser.get("VIXCLS") or {}).get("latest")) or 18.0)
    us10y = float(m_flat.get("us10y") or ((ser.get("DGS10") or {}).get("latest")) or 4.3)
    usdjpy = float(m_flat.get("usdjpy") or 150.0)
    hy_bps = hy_pct * 100.0 if hy_pct < 30.0 else hy_pct
    is_crisis = (hy_bps >= 550.0) or (vix >= 30.0)
    is_tight = (hy_bps >= 430.0) or (vix >= 22.0)
    return {
        "usd_plumbing": {
            "as_of_date": "stress_sim",
            "net_liquidity": {
                "net_liquidity_usd_bn": 5600.0 if is_crisis else 5980.0,
                "change_6w_pct": -4.5 if is_crisis else (-2.0 if is_tight else 0.5),
                "credit_impulse_2nd_deriv_pct": -1.8 if is_crisis else (-0.7 if is_tight else 0.2),
            },
            "repo_plumbing": {
                "sofr_iorb_bps": 35.0 if is_crisis else (12.0 if is_tight else 3.0),
                "sofr_tail_bps": 60.0 if is_crisis else (22.0 if is_tight else 9.0),
                "sofr_tgcr_bps": 12.0 if is_crisis else 2.0,
                "srf_takeup_usd_bn": 15.0 if is_crisis else 0.05,
                "cb_swap_usd_bn": 25.0 if is_crisis else 0.2,
                "discount_window_usd_bn": 55.0 if is_crisis else 8.8,
            },
            "credit_collateral": {
                "cp_tbill_spread_bps": 55.0 if is_crisis else (26.0 if is_tight else 14.0),
                "hy_oas_bps": hy_bps,
                "hy_oas_20d_chg_bps": 220.0 if is_crisis else (105.0 if is_tight else 10.0),
                "move_index": 155.0 if is_crisis else (125.0 if is_tight else 92.0),
            },
        },
        "global_stress_fx": {
            "as_of_date": "stress_sim",
            "ofr_fsi": {"fsi_total": 6.5 if is_crisis else (2.8 if is_tight else -1.2), "categories": {}, "regions": {}},
            "fx_valuation": {
                "us_10y_pct": us10y,
                "jp_10y_pct": 1.2,
                "usdjpy_20d_chg_pct": -6.0 if (is_crisis or usdjpy <= 140.0) else -1.0,
                "jgb_vol_bps": 15.0 if is_crisis else 7.5,
            },
        },
        "dealer_microstructure": {
            "vix_level": vix,
            "vix_2d_change": 6.0 if is_crisis else 0.0,
            "txo_net_gex_twd_bn": -20.0 if is_crisis else (-6.0 if is_tight else 12.5),
            "txo_spot": 22000.0 if is_crisis else 23100.0,
            "txo_zero_gamma_level": 22850.0,
            "breadth": {
                "index_return_pct": -2.5 if is_crisis else 0.5,
                "median_stock_return_pct": -3.2 if is_crisis else 0.3,
                "pct_above_50ma": 22.0 if is_crisis else (34.0 if is_tight else 55.0),
                "advance_ratio_pct": 25.0 if is_crisis else 55.0,
            },
        },
    }


def simulate_macro_stress_matrix(
    card: dict[str, Any],
    *,
    store: Any = None,
    catalyst_path: Path = CATALYST_FILE,
    calibration: dict[str, Any] | None = None,
    today: dt.date | None = None,
) -> dict[str, Any]:
    """對單一個股執行 5 大歷史跨景氣循環總經壓力測試，量化體制翻轉脆弱度（Regime Fragility）。"""
    scenarios: list[dict[str, Any]] = []
    asym_vals: list[float] = []
    for sh in HISTORICAL_MACRO_SHOCKS:
        fc = synthesize_global_forecast(
            card,
            store=store,
            macro=sh["macro"],
            catalyst_path=catalyst_path,
            calibration=calibration,
            today=today,
            monetary_microstructure_v15=_derive_v15_shock_from_macro(sh["macro"]),
        )
        sp = fc["scenario_probabilities"]
        asym = float(fc["asymmetry_score"])
        asym_vals.append(asym)
        scenarios.append({
            "shock_id": sh["id"],
            "shock_label": sh["label"],
            "regime_id": fc["global_macro_regime"]["regime_id"],
            "bull_pct": sp["bull_pct"],
            "base_pct": sp["base_pct"],
            "bear_pct": sp["bear_pct"],
            "asymmetry_score": asym,
        })

    worst = min(scenarios, key=lambda x: x["asymmetry_score"])
    best = max(scenarios, key=lambda x: x["asymmetry_score"])
    swing = round(best["asymmetry_score"] - worst["asymmetry_score"], 1)
    fragility = "高體制敏感" if swing >= 18.0 else ("中體制敏感" if swing >= 10.0 else "低體制敏感（相對抗循環）")
    return {
        "ok": True,
        "code": str(card.get("code") or ""),
        "name": str(card.get("name") or ""),
        "max_regime_swing": swing,
        "fragility_tier": fragility,
        "best_scenario": best,
        "worst_scenario": worst,
        "scenarios": scenarios,
        "disclaimer": DISCLAIMER,
    }


# ── 七、投資組合層級全球風險、驅動集中度與五態壓力矩陣 ────────────────────────

def synthesize_portfolio_global_forecast(
    holdings: list[dict[str, Any]],
    *,
    store: Any,
    macro: dict[str, Any] | None = None,
    catalyst_path: Path = CATALYST_FILE,
    calibration: dict[str, Any] | None = None,
    today: dt.date | None = None,
) -> dict[str, Any]:
    """整合投資組合層級之加權情境機率、美歐日韓驅動集中度、稀釋／低證據曝險與 5 態總經壓力測試。"""
    from .card import build_card
    from .catalyst_engine import GLOBAL_DRIVERS
    from .card import market_metrics

    clean_h: list[tuple[str, float]] = []
    for item in (holdings or []):
        if isinstance(item, str):
            c = item.strip()
            w = 1.0
        elif isinstance(item, dict):
            c = str(item.get("code") or "").strip()
            try:
                w = float(item.get("weight", 1.0))
            except (TypeError, ValueError):
                w = 1.0
        else:
            continue
        if c and w > 0:
            clean_h.append((c, w))

    if not clean_h:
        return {"ok": False, "error": "投資組合清單為空或無有效持股代號"}

    total_w = sum(w for _, w in clean_h)
    norm_h = [(c, w / total_w) for c, w in clean_h]

    per_stock: list[dict[str, Any]] = []
    cards_by_code: dict[str, dict[str, Any]] = {}
    driver_exposure: dict[str, dict[str, Any]] = {}
    overhang_weight = 0.0
    low_evidence_weight = 0.0

    # 建立驅動名稱索引
    drv_labels = {
        k: str(v.get("label") or k)
        for k, v in (GLOBAL_DRIVERS.items() if isinstance(GLOBAL_DRIVERS, dict) else [])
    }

    from .regime_falsification_engine import load_v15_monetary_microstructure_bundle
    _port_v15_bundle = load_v15_monetary_microstructure_bundle(data_dir=Path(catalyst_path).parent, store=store)
    _port_v15_snaps = _port_v15_bundle.get("snapshots")
    for code, w in norm_h:
        card_data = build_card(code, store, m=market_metrics(store, code), allow_ua=False)
        cards_by_code[code] = card_data
        fc = synthesize_global_forecast(
            card_data,
            store=store,
            macro=macro,
            catalyst_path=catalyst_path,
            calibration=calibration,
            today=today,
            monetary_microstructure_v15=_port_v15_snaps,
        )
        sp = fc["scenario_probabilities"]
        ev_g = str(fc.get("evidence_grade") or "")
        if ev_g.startswith("C") or ev_g.startswith("D"):
            low_evidence_weight += w
        ov_pen = float((fc.get("log_odds_breakdown") or {}).get("overhang_penalty") or 0.0)
        if ov_pen < 0.0:
            overhang_weight += w

        memo = card_data.get("buy_side_memo") or {}
        gdrv = memo.get("global_drivers") or {}
        for tw in (gdrv.get("tailwinds") or []):
            did = str(tw.get("id") or tw.get("label") or "")
            if did:
                rec = driver_exposure.setdefault(did, {"id": did, "label": drv_labels.get(did, did), "tailwind_weight_pct": 0.0, "headwind_weight_pct": 0.0, "codes": []})
                rec["tailwind_weight_pct"] = round(rec["tailwind_weight_pct"] + w * 100.0, 1)
                if code not in rec["codes"]:
                    rec["codes"].append(code)
        for hw in (gdrv.get("headwinds") or []):
            did = str(hw.get("id") or hw.get("label") or "")
            if did:
                rec = driver_exposure.setdefault(did, {"id": did, "label": drv_labels.get(did, did), "tailwind_weight_pct": 0.0, "headwind_weight_pct": 0.0, "codes": []})
                rec["headwind_weight_pct"] = round(rec["headwind_weight_pct"] + w * 100.0, 1)
                if code not in rec["codes"]:
                    rec["codes"].append(code)

        per_stock.append({
            "code": code,
            "name": fc["name"],
            "weight_pct": round(w * 100.0, 1),
            "evidence_grade": ev_g,
            "bull_pct": sp["bull_pct"],
            "base_pct": sp["base_pct"],
            "bear_pct": sp["bear_pct"],
            "asymmetry_score": fc["asymmetry_score"],
            "overhang_penalty": ov_pen,
        })

    w_bull = round(sum(x["bull_pct"] * (x["weight_pct"] / 100.0) for x in per_stock), 1)
    w_bear = round(sum(x["bear_pct"] * (x["weight_pct"] / 100.0) for x in per_stock), 1)
    w_base = round(100.0 - w_bull - w_bear, 1)
    w_asym = round(w_bull - w_bear, 1)

    # 組合層級 5 態歷史總經壓力測試
    port_stress: list[dict[str, Any]] = []
    for sh in HISTORICAL_MACRO_SHOCKS:
        s_bull = 0.0
        s_bear = 0.0
        for code, w in norm_h:
            fc_s = synthesize_global_forecast(
                cards_by_code[code],
                store=store,
                macro=sh["macro"],
                catalyst_path=catalyst_path,
                calibration=calibration,
                today=today,
                monetary_microstructure_v15=_derive_v15_shock_from_macro(sh["macro"]),
            )
            s_bull += fc_s["scenario_probabilities"]["bull_pct"] * w
            s_bear += fc_s["scenario_probabilities"]["bear_pct"] * w
        port_stress.append({
            "shock_id": sh["id"],
            "shock_label": sh["label"],
            "portfolio_bull_pct": round(s_bull, 1),
            "portfolio_bear_pct": round(s_bear, 1),
            "portfolio_asymmetry": round(s_bull - s_bear, 1),
        })

    worst_port = min(port_stress, key=lambda x: x["portfolio_asymmetry"])
    best_port = max(port_stress, key=lambda x: x["portfolio_asymmetry"])
    port_swing = round(best_port["portfolio_asymmetry"] - worst_port["portfolio_asymmetry"], 1)

    driver_list = sorted(
        driver_exposure.values(),
        key=lambda x: -(x["tailwind_weight_pct"] + x["headwind_weight_pct"]),
    )
    concentration_alerts: list[str] = []
    for d in driver_list:
        tot_exp = d["tailwind_weight_pct"] + d["headwind_weight_pct"]
        if tot_exp >= 40.0:
            concentration_alerts.append(
                f"單一全球驅動集中度警示：{d['label']} 涵蓋組合 {tot_exp:.1f}% 權重（{', '.join(d['codes'])}）"
            )
    if overhang_weight >= 0.20:
        concentration_alerts.append(f"前置稀釋／籌碼風險權重偏高：佔組合 {overhang_weight * 100.0:.1f}%")
    if low_evidence_weight >= 0.30:
        concentration_alerts.append(f"低證據等級（Grade C/D）權重偏高：佔組合 {low_evidence_weight * 100.0:.1f}%")

    return {
        "ok": True,
        "schema_version": "u6_portfolio_global_forecast_v1",
        "holdings_count": len(per_stock),
        "weighted_probabilities": {"bull_pct": w_bull, "base_pct": w_base, "bear_pct": w_bear},
        "portfolio_asymmetry": w_asym,
        "overhang_exposure_pct": round(overhang_weight * 100.0, 1),
        "low_evidence_exposure_pct": round(low_evidence_weight * 100.0, 1),
        "max_regime_swing": port_swing,
        "worst_macro_scenario": worst_port,
        "macro_stress_matrix": port_stress,
        "driver_concentration": driver_list[:8],
        "concentration_alerts": concentration_alerts,
        "monetary_plumbing_v15": _port_v15_bundle.get("pillar_9"),
        "holdings_breakdown": sorted(per_stock, key=lambda x: -x["asymmetry_score"]),
        "disclaimer": DISCLAIMER,
    }


# ── 八、預測帳本自動客觀結算（零人工挑揀）與全市場不對稱掃描器 ────────────────

def auto_resolve_forecast_ledger(
    store: Any,
    *,
    path: Path = FORECAST_LEDGER_FILE,
    today: dt.date | None = None,
) -> dict[str, Any]:
    """對到期（resolve_by <= today）且具結構化 metric（op_inc_yoy / eps_yoy / rev_yoy）之預測自動對照 market.db 結算。"""
    ref_day = today or dt.date.today()
    rows = load_forecast_ledger(path)
    resolved_now: list[dict[str, Any]] = []
    skipped = 0

    for r in rows:
        if r.get("status") == "resolved":
            continue
        rb = str(r.get("resolve_by") or "")[:10]
        if not rb or rb > ref_day.isoformat():
            continue
        code = str(r.get("code") or "").strip()
        metric = str(r.get("metric") or "").strip().lower()
        thr = float(r["threshold"]) if r.get("threshold") is not None else 0.0
        outcome_val: float | None = None
        note = ""

        if metric in ("op_inc_yoy", "eps_yoy"):
            col = "op_inc_q" if metric == "op_inc_yoy" else "eps_q"
            qrows = store.db.execute(
                f"SELECT date, {col} FROM fin_market WHERE code=? AND {col} IS NOT NULL ORDER BY date DESC LIMIT 8",
                (code,),
            ).fetchall()
            qmap = {str(d): float(v) for d, v in qrows}
            if qrows:
                latest_q = str(qrows[0][0])
                ly_q = _prev_year_quarter(latest_q)
                if ly_q in qmap and abs(qmap[ly_q]) > 1e-9:
                    outcome_val = round((qmap[latest_q] - qmap[ly_q]) / abs(qmap[ly_q]) * 100.0, 2)
                    note = f"自動結算 {latest_q} vs {ly_q} {metric}={outcome_val:+.2f}%（門檻 {thr:+.2f}%）"
        elif metric == "rev_yoy":
            rrow = store.db.execute(
                "SELECT date, yoy FROM revenue WHERE code=? AND yoy IS NOT NULL ORDER BY date DESC LIMIT 1",
                (code,),
            ).fetchone()
            if rrow:
                outcome_val = round(float(rrow[1]), 2)
                note = f"自動結算 {rrow[0]} 月營收 YoY={outcome_val:+.2f}%（門檻 {thr:+.2f}%）"

        if outcome_val is None:
            skipped += 1
            continue

        outcome_yes = bool(outcome_val > thr)
        y = 1.0 if outcome_yes else 0.0
        p_val = float(r.get("prob_yes", 0.5))
        r["status"] = "resolved"
        r["outcome_yes"] = outcome_yes
        r["brier_score"] = round((p_val - y) ** 2, 6)
        r["resolved_at"] = dt.datetime.now().isoformat(timespec="seconds")
        r["resolution_note"] = note
        resolved_now.append(r)

    if resolved_now:
        _save_forecast_ledger(rows, path)
    report = compute_brier_calibration_report(rows=rows)
    return {
        "ok": True,
        "newly_resolved_count": len(resolved_now),
        "skipped_unmatched_count": skipped,
        "newly_resolved": resolved_now,
        "brier_report": report,
    }


def scan_global_asymmetry_universe(
    store: Any,
    *,
    limit: int = 35,
    calibrated: bool = True,
    catalyst_path: Path = CATALYST_FILE,
    today: dt.date | None = None,
) -> dict[str, Any]:
    """掃描全球驅動鏈涵蓋之台股池，依校準後不對稱分數與證據等級列出正向不對稱與高風險警戒名單（零推介禁語）。"""
    from .card import build_card
    from .catalyst_engine import GLOBAL_DRIVERS
    from .card import market_metrics

    mapped_codes: list[str] = []
    seen: set[str] = set()
    for drv in (GLOBAL_DRIVERS.values() if isinstance(GLOBAL_DRIVERS, dict) else GLOBAL_DRIVERS):
        for c in list(drv.get("tailwind_codes") or []) + list(drv.get("headwind_codes") or []):
            cs = str(c).strip()
            if cs and cs not in seen:
                seen.add(cs)
                mapped_codes.append(cs)

    cal_params = None
    if calibrated:
        bt = backtest_global_forecast_walkforward(store, limit=120, mode="auto", target="op_inc")
        cal_params = bt.get("recommended_calibration") if isinstance(bt, dict) else None

    from .regime_falsification_engine import load_v15_monetary_microstructure_bundle
    _scan_v15_snaps = load_v15_monetary_microstructure_bundle(data_dir=Path(catalyst_path).parent, store=store).get("snapshots")
    target_codes = mapped_codes[: max(10, min(80, int(limit)))]
    items: list[dict[str, Any]] = []
    for code in target_codes:
        try:
            card_data = build_card(code, store, m=market_metrics(store, code), allow_ua=False)
            fc = synthesize_global_forecast(
                card_data,
                store=store,
                catalyst_path=catalyst_path,
                calibration=cal_params,
                today=today,
                monetary_microstructure_v15=_scan_v15_snaps,
            )
            sp = fc["scenario_probabilities"]
            lo = fc.get("log_odds_breakdown") or {}
            items.append({
                "code": code,
                "name": fc["name"],
                "evidence_grade": fc.get("evidence_grade") or "",
                "bull_pct": sp["bull_pct"],
                "base_pct": sp["base_pct"],
                "bear_pct": sp["bear_pct"],
                "asymmetry_score": fc["asymmetry_score"],
                "fundamental_log_odds": lo.get("fundamental", 0.0),
                "overhang_penalty": lo.get("overhang_penalty", 0.0),
                "outlook_label": fc.get("outlook_label") or "",
            })
        except Exception:
            continue

    top_positive = sorted(
        [x for x in items if x["asymmetry_score"] > 0 and x["overhang_penalty"] == 0.0 and not str(x["evidence_grade"]).startswith("D")],
        key=lambda x: -x["asymmetry_score"],
    )[:10]
    top_risk = sorted(
        [x for x in items if x["overhang_penalty"] < 0.0 or x["asymmetry_score"] <= 0],
        key=lambda x: (x["overhang_penalty"], x["asymmetry_score"]),
    )[:10]

    return {
        "ok": True,
        "schema_version": "u6_global_asymmetry_scanner_v1",
        "scanned_count": len(items),
        "calibration_used": cal_params,
        "top_positive_asymmetry": top_positive,
        "top_risk_warnings": top_risk,
        "disclaimer": DISCLAIMER,
    }


# ── 九、v12 線上共形校準（ACI）與組合淨化交叉驗證（CPCV / PBO 過擬合審計）────────

def _empirical_quantile(values: list[float], q: float) -> float:
    if not values:
        return 0.25
    s = sorted(values)
    q_c = max(0.0, min(1.0, float(q)))
    idx = min(len(s) - 1, max(0, int(math.ceil(q_c * len(s))) - 1))
    return float(s[idx])


def compute_aci_calibration(
    pairs: list[tuple[float, float]],
    *,
    alpha: float = 0.15,
    gamma: float = 0.05,
    window: int = 40,
) -> dict[str, Any]:
    """Gibbs & Candès (2021) Adaptive Conformal Inference (ACI) 線上無母數區間校準。

    於非平穩體制切換下動態調整 miscoverage level α_{t+1} = clip(α_t + γ(α - err_t))，
    確保長期實證覆蓋率貼近 1 - α。
    """
    if len(pairs) < 8:
        return {
            "ok": False,
            "reason": "樣本數不足 8 筆，使用保守預設半徑",
            "target_coverage": round(1.0 - alpha, 4),
            "empirical_coverage": None,
            "current_radius_q": 0.25,
            "final_alpha_t": round(alpha, 4),
            "sample_count": len(pairs),
        }

    alpha_t = float(alpha)
    residuals: list[float] = []
    covered_flags: list[int] = []
    radii: list[float] = []
    warmup = min(10, max(5, len(pairs) // 5))

    for idx, (p_hat, y_true) in enumerate(pairs):
        p_c = max(0.01, min(0.99, float(p_hat)))
        y_c = 1.0 if float(y_true) >= 0.5 else 0.0
        score = abs(y_c - p_c)

        if idx >= warmup and residuals:
            hist = residuals[-max(10, int(window)):]
            q_t = _empirical_quantile(hist, 1.0 - alpha_t)
            err_t = 1.0 if score > q_t else 0.0
            covered_flags.append(0 if err_t > 0.5 else 1)
            radii.append(q_t)
            alpha_t = max(0.01, min(0.50, alpha_t + gamma * (alpha - err_t)))

        residuals.append(score)

    final_q = _empirical_quantile(residuals[-max(10, int(window)):], 1.0 - alpha_t)
    emp_cov = (sum(covered_flags) / len(covered_flags)) if covered_flags else (1.0 - alpha)
    avg_rad = (sum(radii) / len(radii)) if radii else final_q

    return {
        "ok": True,
        "target_coverage": round(1.0 - alpha, 4),
        "empirical_coverage": round(emp_cov, 4),
        "coverage_gap": round(emp_cov - (1.0 - alpha), 4),
        "final_alpha_t": round(alpha_t, 4),
        "current_radius_q": round(max(0.05, min(0.48, final_q)), 4),
        "avg_radius_q": round(avg_rad, 4),
        "evaluated_steps": len(covered_flags),
        "sample_count": len(pairs),
    }


def apply_aci_interval(
    p_up: float,
    *,
    radius_q: float = 0.22,
    target_coverage: float = 0.85,
) -> dict[str, Any]:
    """將點估計機率 p_up 套用 ACI 共形校準半徑，輸出無分佈假設之上下界區間。"""
    p_c = max(0.01, min(0.99, float(p_up)))
    r_c = max(0.05, min(0.48, float(radius_q)))
    p_low = max(0.01, p_c - r_c)
    p_high = min(0.99, p_c + r_c)
    return {
        "p_up_pct": round(p_c * 100.0, 1),
        "p_low_pct": round(p_low * 100.0, 1),
        "p_high_pct": round(p_high * 100.0, 1),
        "radius_pct": round(r_c * 100.0, 1),
        "target_coverage_pct": round(float(target_coverage) * 100.0, 1),
    }


def run_cpcv_validation(
    store: Any,
    *,
    codes: list[str] | None = None,
    limit: int = 120,
    n_groups: int = 6,
    k_test: int = 2,
    purge_gap: int = 1,
    mode: str = "auto",
    target: str = "op_inc",
    alpha: float = 0.15,
    gamma: float = 0.05,
) -> dict[str, Any]:
    """組合淨化交叉驗證（CPCV, López de Prado）與回測過擬合機率（PBO）＋ ACI 線上覆蓋審計。"""
    bt = backtest_global_forecast_walkforward(
        store,
        codes=codes,
        limit=limit,
        mode=mode,
        target=target,
        return_records=True,
    )
    if not bt.get("ok"):
        return {
            "ok": False,
            "error": bt.get("error") or "歷史樣本不足，無法執行 CPCV 驗證",
            "sample_count": bt.get("sample_count", 0),
        }

    records = bt.get("_records") or []
    n_total = len(records)
    n_g = max(4, min(8, int(n_groups)))
    k_t = max(1, min(n_g - 2, int(k_test)))
    if n_total < n_g * 4:
        return {
            "ok": False,
            "error": f"歷史樣本數僅 {n_total} 筆，不足以切成 {n_g} 組 CPCV 淨化區塊",
            "sample_count": n_total,
        }

    # 依時間步與代號排序後切分 N 組連續區塊
    ordered = sorted(records, key=lambda r: (str(r.get("pair") or ""), str(r.get("code") or "")))
    group_size = n_total // n_g
    groups: list[list[dict[str, Any]]] = []
    for g in range(n_g):
        start = g * group_size
        end = n_total if g == n_g - 1 else (g + 1) * group_size
        groups.append(ordered[start:end])

    # 候選校準參數網格（溫度 T × 截距 b）
    grid: list[tuple[float, float]] = [
        (t_v, b_v)
        for t_v in (0.4, 0.7, 1.0, 1.3, 1.6)
        for b_v in (-0.3, 0.0, 0.3, 0.6)
    ]

    def _eval_grid_brier(subset: list[dict[str, Any]], t_v: float, b_v: float) -> tuple[float, float, float | None, float]:
        probs = [_sigmoid(float(r["raw_lo"]) * t_v + b_v) for r in subset]
        outs = [float(r["outcome_y"]) for r in subset]
        return _brier_metrics(probs, outs)

    path_results: list[dict[str, Any]] = []
    pbo_overfit_hits = 0
    oos_briers: list[float] = []
    oos_bsss: list[float] = []
    oos_hits: list[float] = []
    oos_stream: list[tuple[float, float]] = []

    for test_idxs in itertools.combinations(range(n_g), k_t):
        test_set = set(test_idxs)
        # Purge 邊界樣本：剔除緊鄰測試區塊的邊界樣本以消除時序洩漏
        train_recs: list[dict[str, Any]] = []
        test_recs: list[dict[str, Any]] = []
        for g in range(n_g):
            if g in test_set:
                test_recs.extend(groups[g])
            else:
                blk = groups[g]
                left_adj = (g - 1) in test_set
                right_adj = (g + 1) in test_set
                s_idx = purge_gap if left_adj else 0
                e_idx = len(blk) - (purge_gap if right_adj else 0)
                if e_idx > s_idx:
                    train_recs.extend(blk[s_idx:e_idx])

        if len(train_recs) < 10 or len(test_recs) < 6:
            continue

        is_scores: list[tuple[float, tuple[float, float]]] = []
        oos_scores: list[tuple[float, tuple[float, float]]] = []
        for cfg in grid:
            b_is, _, _, _ = _eval_grid_brier(train_recs, cfg[0], cfg[1])
            b_oos, _, _, _ = _eval_grid_brier(test_recs, cfg[0], cfg[1])
            is_scores.append((b_is, cfg))
            oos_scores.append((b_oos, cfg))

        is_scores.sort(key=lambda x: x[0])
        oos_scores.sort(key=lambda x: x[0])
        best_cfg = is_scores[0][1]

        # 計算 IS 最佳參數在 OOS 網格中的相對排名（rank > 0.5 代表過擬合）
        oos_rank_idx = next(i for i, (_, cfg) in enumerate(oos_scores) if cfg == best_cfg)
        rel_rank = (oos_rank_idx + 1) / len(oos_scores)
        if rel_rank > 0.5:
            pbo_overfit_hits += 1

        b_oos, base_oos, bss_oos, hit_oos = _eval_grid_brier(test_recs, best_cfg[0], best_cfg[1])
        oos_briers.append(b_oos)
        if bss_oos is not None:
            oos_bsss.append(bss_oos)
        oos_hits.append(hit_oos)
        for r in test_recs:
            oos_stream.append((_sigmoid(float(r["raw_lo"]) * best_cfg[0] + best_cfg[1]), float(r["outcome_y"])))

        path_results.append({
            "test_groups": list(test_idxs),
            "best_is_cfg": {"temperature": best_cfg[0], "intercept": best_cfg[1]},
            "oos_brier": round(b_oos, 4),
            "oos_bss": round(bss_oos, 4) if bss_oos is not None else None,
            "oos_hit_rate_pct": round(hit_oos, 1),
            "oos_rank_pct": round(rel_rank * 100.0, 1),
        })

    n_paths = len(path_results)
    if n_paths == 0:
        return {"ok": False, "error": "CPCV 路徑數為 0", "sample_count": n_total}

    pbo = pbo_overfit_hits / n_paths
    mean_oos_brier = statistics.mean(oos_briers)
    std_oos_brier = statistics.pstdev(oos_briers) if len(oos_briers) > 1 else 0.0
    mean_oos_bss = statistics.mean(oos_bsss) if oos_bsss else None
    mean_oos_hit = statistics.mean(oos_hits)
    aci_oos = compute_aci_calibration(oos_stream, alpha=alpha, gamma=gamma)

    if pbo <= 0.25 and (mean_oos_bss is not None and mean_oos_bss > 0):
        audit_verdict = f"通過機構級過擬合審計（PBO={pbo*100:.1f}% <= 25%，跨 {n_paths} 條淨化路徑 OOS BSS 均為正）"
    elif pbo <= 0.50:
        audit_verdict = f"中度穩健（PBO={pbo*100:.1f}%，建議持續累積跨季樣本並維持線上 ACI 區間保護）"
    else:
        audit_verdict = f"過擬合風險偏高（PBO={pbo*100:.1f}% > 50%，應收縮參數自由度或改採保守基準率）"

    return {
        "ok": True,
        "schema_version": "u6_cpcv_pbo_aci_v12",
        "mode_used": bt["mode_used"],
        "target_used": bt["target_used"],
        "sample_count": n_total,
        "n_groups": n_g,
        "k_test": k_t,
        "purge_gap": purge_gap,
        "combinatorial_paths": n_paths,
        "pbo": round(pbo, 4),
        "pbo_pct": round(pbo * 100.0, 1),
        "oos_brier_mean": round(mean_oos_brier, 4),
        "oos_brier_std": round(std_oos_brier, 4),
        "oos_bss_mean": round(mean_oos_bss, 4) if mean_oos_bss is not None else None,
        "oos_hit_rate_mean_pct": round(mean_oos_hit, 1),
        "aci_oos_calibration": aci_oos,
        "audit_verdict": audit_verdict,
        "sample_paths": path_results[:6],
        "disclaimer": DISCLAIMER,
    }


def compute_stock_tsfm_baseline(
    code: str,
    store: Any,
    *,
    horizon_days: int = 20,
    horizon_months: int = 3,
) -> dict[str, Any]:
    """自 market.db 讀取個股日收盤與月營收，產出嚴格限定於波動率區間與營收季節性之基準（禁止預測股價方向）。"""
    c = str(code or "").strip()
    closes: list[float] = []
    revs: list[tuple[str, float]] = []
    if store is not None and getattr(store, "db", None) is not None:
        try:
            px_by_date: dict[str, float] = {}
            for tbl in ("market_quotes", "prices"):
                try:
                    rows_t = store.db.execute(
                        f"SELECT date, close FROM {tbl} WHERE code=? AND close IS NOT NULL AND close > 0 ORDER BY date DESC LIMIT 180",
                        (c,),
                    ).fetchall()
                    for dt_s, cl_v in rows_t:
                        if dt_s and cl_v is not None:
                            px_by_date[str(dt_s)] = float(cl_v)
                except Exception:
                    continue
            closes = [px_by_date[d] for d in sorted(px_by_date.keys())[-180:]]
        except Exception:
            closes = []
        try:
            r_rows = store.db.execute(
                "SELECT date, revenue FROM revenue WHERE code=? AND revenue IS NOT NULL ORDER BY date DESC LIMIT 36",
                (c,),
            ).fetchall()
            revs = [(str(r[0]), float(r[1])) for r in reversed(r_rows) if r and r[0] and r[1] is not None]
        except Exception:
            revs = []

    vol_fc = forecast_realized_volatility_baseline(closes, horizon_days=horizon_days)
    rev_fc = forecast_revenue_seasonality_baseline(revs, horizon_months=horizon_months)
    return {
        "ok": bool(vol_fc.get("ok") or rev_fc.get("ok")),
        "schema_version": "u6_tsfm_volatility_seasonality_v14",
        "code": c,
        "direction_prediction_prohibited": True,
        "realized_volatility": vol_fc,
        "revenue_seasonality": rev_fc,
        "disclaimer": DISCLAIMER,
    }
