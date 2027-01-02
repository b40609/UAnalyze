"""UAnalyze 6.0 全球總經體制 × 多柱情境評分 × Brier Score 對帳引擎。

1. 全球總經體制：以 FRED 官方 API 的跨資產指標做規則式分類。每個欄位各自記觀測日與來源；
   內建範例值、日期不明或過期的欄位不參與判定，關鍵欄位不足時回 insufficient_data。
2. 多柱對數勝算加總：各柱為人工設定、有上下限的先驗權重，未經回測驗證；輸出三情境權重、逐柱歸因與證偽條件，
   不輸出單一目標價、不輸出買賣推介禁語。
3. 預測帳本：記錄機率預測並於到期後結算，計算 Brier Score 與 Brier Skill Score。帳本是本機 JSON，不具防竄改能力。
4. 歷史回溯：逐季只用當季已公告的資料與當時有效的驅動名單；校準只能套用到相同柱組合的分數。
"""
from __future__ import annotations

import datetime as dt
import itertools
import json
import math
import re
import statistics
import uuid
from pathlib import Path
from typing import Any

from .judgement import TAIPEI
from . import fred_api
from . import snapshot_provenance as prov
from .catalyst_engine import (
    CATALYST_FILE,
    build_buy_side_memo,
    detect_equity_dilution,
    get_management_credibility,
    load_global_drivers,
)
from .apac_eu_supply_chain import score_supply_chain_hard_data
from .global_liquidity_energy import score_liquidity_energy_panel
from .regime_falsification_engine import score_monetary_microstructure_pillar
from .tsfm_volatility_baseline import (
    forecast_realized_volatility_baseline,
    forecast_revenue_seasonality_baseline,
)
from .global_signals import (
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

# FRED 官方 API 跨資產指標（St. Louis Fed）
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

# 各序列的更新頻率不同：日資料抓到後約 1～8 天內可得，銅價為月資料（以當月 1 日標示，約次月中公布）
MACRO_MAX_AGE_DAYS: dict[str, int] = {
    "us10y": 10, "curve_10y2y": 10, "hy_oas": 10, "vix": 10, "vix3m": 10,
    "dxy_broad": 14, "usdjpy": 14, "brent": 14, "copper": 100,
}

# 內建範例值，只供檢視欄位格式；status=baseline 的欄位一律不參與判定
DEFAULT_GLOBAL_MACRO: dict[str, Any] = {
    "as_of_date": "2026-12-18",
    "source": "baseline_example",
    "status": prov.BASELINE,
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
        "custom_equipment": 0.20,
        "commodity_cyclical": 0.10,
        "financial_capital": 0.05,
        "general_operating": 0.10,
    },
    "reflation_capex_boom": {
        "moat_heavy_capex": 0.25,
        "spec_upgrade_mfg": 0.20,
        "custom_equipment": 0.30,
        "commodity_cyclical": 0.25,
        "financial_capital": 0.15,
        "asset_light_design_retail": -0.05,
        "general_operating": 0.10,
    },
    "stagflation_tightening": {
        "financial_capital": 0.20,
        "custom_equipment": 0.10,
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
        "custom_equipment": -0.20,
        "construction_project": -0.35,
        "general_operating": -0.30,
    },
}


# 視為半導體／科技硬體供應鏈的驅動（第 8 柱產業門檻用）；只看順風映射
TECH_SUPPLY_DRIVER_IDS = frozenset({
    "tsmc_cowos_capex", "hyperscaler_ai_capex", "hbm4_memory_supercycle", "cpo_silicon_photonics",
    "asml_wfe_semicap_cycle", "jp_kr_mlcc_capacity_wall", "apple_edge_ai_vs_bom_squeeze",
})

# 校準參數只能套用到「同一組柱、同一種定義」加總出來的對數勝算
LIVE_PILLAR_SCOPE = "live_9_pillars_v15"


# ── 一、FRED 同步與全球總經體制時鐘（Global Macro Regime Clock）──────────

def _read_json_dict(path: Path) -> dict[str, Any]:
    try:
        obj = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return obj if isinstance(obj, dict) else {}


def sync_global_macro_fred(
    *,
    out_path: Path | None = GLOBAL_MACRO_FILE,
    timeout: float = 10.0,
    fetcher: Any | None = None,
) -> dict[str, Any]:
    """逐一同步 FRED 官方 API（需環境變數 FRED_API_KEY；沒有就缺資料、不計分）。每個欄位記自己的觀測日；抓取失敗的欄位沿用上次的值並標 cached，不拿內建值補。"""
    snap = prov.begin_fields(_read_json_dict(out_path) if out_path is not None else {})
    updated: list[str] = []
    errors: list[str] = []

    for key, meta in FRED_SERIES.items():
        sid = meta["series_id"]
        try:
            raw = fetcher(fred_api.observations_url(sid), sid) if fetcher is not None else fred_api.fetch_observations(sid, timeout)
            pts = fred_api.parse_observations(raw)
            if not pts:
                errors.append(f"{key}({sid}): 沒有可解析的觀測值")
                continue
            d_iso, val = pts[-1]
            prov.set_field(snap, key, round(val, 4), d_iso)
            if snap["field_status"].get(key) == prov.LIVE:
                updated.append(key)
            else:
                errors.append(f"{key}({sid}): 觀測日格式無法辨識（{d_iso}）")
        except Exception as e:
            errors.append(f"{key}({sid}): {e}")

    snap = prov.finish_fields(snap, FRED_SERIES, DEFAULT_GLOBAL_MACRO)
    snap["source"] = {
        prov.LIVE: "fred_live_api", prov.PARTIAL: "fred_partial_live", prov.CACHED: "fred_cached",
    }.get(str(snap.get("status")), "fallback_baseline")
    if isinstance(snap.get("field_dates"), dict):
        snap["as_of_date"] = min(snap["field_dates"].values())
        snap["newest_observation_date"] = max(snap["field_dates"].values())
    snap["updated_fields"] = updated
    snap["errors"] = errors
    if out_path is not None:
        prov.atomic_write_json(out_path, snap)
    return snap


def load_global_macro_snapshot(
    path: Path = GLOBAL_MACRO_FILE,
    overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """載入本機總經快照。

    overrides 帶有 status（完整快照，或 status=override 的情境假設）時整份取代，不與本機快照混用；
    沒有 status 的零散欄位才疊在本機快照上，並標記為呼叫端指定。
    沒有逐欄日期的舊格式檔案無法判斷哪些是內建值，標為 legacy_undated，不參與判定。
    """
    if isinstance(overrides, dict) and overrides.get("status"):
        return dict(overrides)
    snap = _read_json_dict(path) if path.exists() else {}
    if not snap:
        snap = dict(DEFAULT_GLOBAL_MACRO)
    elif not snap.get("status"):
        snap["status"] = "legacy_undated"
    if overrides:
        chosen = {k: v for k, v in overrides.items() if v is not None}
        snap = {**snap, **chosen, "override_fields": sorted(k for k in chosen if k in FRED_SERIES)}
    return snap


def _macro_value(m: dict[str, Any], key: str, today: dt.date | None) -> float | None:
    if key in (m.get("override_fields") or []):
        return prov.finite(m.get(key))
    return prov.field_value(m, key, max_age_days=MACRO_MAX_AGE_DAYS[key], today=today)


def _macro_same_day(m: dict[str, Any], k1: str, k2: str) -> bool:
    """兩個欄位能不能相除：都由呼叫端指定，或觀測日相同。"""
    ov = m.get("override_fields") or []
    if m.get("status") == prov.OVERRIDE or (k1 in ov and k2 in ov):
        return True
    dates = m.get("field_dates") or {}
    return k1 not in ov and k2 not in ov and bool(dates.get(k1)) and dates.get(k1) == dates.get(k2)


def _any_true(*conds: bool | None) -> bool | None:
    """三值 OR：有一個成立就成立；沒有成立但有未知就是未知。"""
    if any(c is True for c in conds):
        return True
    return None if any(c is None for c in conds) else False


def _cmp(value: float | None, test: Any) -> bool | None:
    return None if value is None else bool(test(value))


def classify_global_macro_regime(macro: dict[str, Any] | None = None, *, today: dt.date | None = None) -> dict[str, Any]:
    """規則式判定總經體制。只用有觀測日且未過期（或呼叫端指定）的欄位；缺少會改變結論的欄位時回 insufficient_data。"""
    m = load_global_macro_snapshot(overrides=macro)
    val = {k: _macro_value(m, k, today) for k in FRED_SERIES}
    degraded_signals = [k for k, v in val.items() if v is None]
    us10y, curve, hy_oas, vix, vix3m = (val[k] for k in ("us10y", "curve_10y2y", "hy_oas", "vix", "vix3m"))
    dxy, usdjpy, brent, copper = (val[k] for k in ("dxy_broad", "usdjpy", "brent", "copper"))
    vix_term_ratio = (
        round(vix / vix3m, 4)
        if vix is not None and vix3m is not None and vix3m > 0 and _macro_same_day(m, "vix", "vix3m")
        else None
    )

    stress_flags: list[str] = []
    # 1. 信用與波動壓力（最高優先級）
    if hy_oas is not None and hy_oas >= 5.0:
        stress_flags.append(f"高收益債利差 HY OAS 飆升至 {hy_oas:.2f}%（>= 5.0% 信用緊縮警戒）")
    elif hy_oas is not None and hy_oas >= 4.0:
        stress_flags.append(f"HY OAS 擴大至 {hy_oas:.2f}%（信用風險升溫）")
    if vix is not None and vix >= 28.0:
        stress_flags.append(f"VIX 飆升至 {vix:.1f}（高波動恐慌態）")
    elif vix is not None and vix >= 22.0:
        stress_flags.append(f"VIX 高於 22 門檻（{vix:.1f}，波動抬升）")
    if vix_term_ratio is not None and vix_term_ratio >= 1.05:
        stress_flags.append(f"VIX 期限結構倒掛（VIX/VIX3M = {vix_term_ratio:.2f} >= 1.05，近端恐慌升溫）")

    # 2. 利率與美元流動性收緊
    rate_tight = _cmp(us10y, lambda v: v >= 4.75)
    dollar_tight = _cmp(dxy, lambda v: v >= 105.5)
    if rate_tight:
        stress_flags.append(f"美債 10Y 殖利率達 {us10y:.2f}%（長久期高估值股 WACC 折現承壓）")
    if dollar_tight:
        stress_flags.append(f"廣義美元指數偏強（{dxy:.2f}），新興市場外資流動性收緊")
    if usdjpy is not None and usdjpy >= 158.0:
        stress_flags.append(f"USD/JPY 達 {usdjpy:.1f}，須防範日本央行干預或升息引發套利交易平倉波動")
    if curve is not None and curve < 0.0:
        stress_flags.append(f"美債 10Y-2Y 曲線倒掛（{curve:+.2f}%），景氣末段衰退訊號未除")
    if brent is not None and brent >= 90.0:
        stress_flags.append(f"布蘭特原油突破 ${brent:.1f}，通膨黏著與運輸成本風險升溫")

    # 分類（依優先順序逐層排除；某一層無法確定時，後面較寬鬆的結論也不能下）
    risk_off = _any_true(_cmp(hy_oas, lambda v: v >= 5.0), _cmp(vix, lambda v: v >= 28.0),
                         (hy_oas >= 4.5 and vix >= 22.0) if (hy_oas is not None and vix is not None) else False)
    late_cycle = _any_true(_cmp(curve, lambda v: v < 0.0), _cmp(hy_oas, lambda v: v >= 4.0), _cmp(vix, lambda v: v >= 22.0))
    tight_partner = _any_true(dollar_tight, _cmp(brent, lambda v: v >= 85.0))
    tightening = False if (rate_tight is False or tight_partner is False) else (True if rate_tight and tight_partner else None)
    reflation: bool | None
    if us10y is not None and us10y < 4.0:
        reflation = False
    else:
        reflation = None if us10y is None else _cmp(copper, lambda v: v >= 9000.0)

    if risk_off:
        regime_id = "risk_off_crisis"
        regime_label = "系統性避險／信用緊縮態（Risk-Off Crisis）"
        action_posture = "優先檢核現金流、低負債與防禦股，嚴格控制槓桿與高估值成長股曝險"
    elif risk_off is False and late_cycle:
        regime_id = "late_cycle_credit_watch"
        regime_label = "景氣末段／信用與波動警戒態（Late-Cycle Watch）"
        action_posture = "聚焦高本業純度與訂單能見度明確龍頭，避開高股本稀釋與週期高點標的"
    elif risk_off is False and late_cycle is False and tightening:
        regime_id = "stagflation_tightening"
        regime_label = "高利率緊縮／估值壓縮態（Higher-for-Longer Tightening）"
        action_posture = "長久期高本益比資產對利率極敏感，偏好具真實獲利上修、電網基建與受惠利差之金融現金牛"
    elif risk_off is False and late_cycle is False and tightening is False and reflation:
        regime_id = "reflation_capex_boom"
        regime_label = "再通膨與資本支出擴張態（Reflation & CapEx Boom）"
        action_posture = "有利重資本擴產、半導體設備、電網基建與高階規格升級製造鏈"
    elif risk_off is False and late_cycle is False and tightening is False and reflation is False:
        regime_id = "goldilocks_expansion"
        regime_label = "溫和擴張／低波動多頭態（Goldilocks Expansion）"
        action_posture = "信用平穩、利率溫和，有利高 ROIC 成長股與輕資產設計／IP 估值擴張"
    else:
        regime_id = "insufficient_data"
        regime_label = f"總經資料不足，無法判定體制（缺或過期：{'、'.join(degraded_signals)}）"
        action_posture = "先同步總經資料（sync_global_macro_fred）再判讀；體制柱不計分"

    return {
        "as_of_date": m.get("as_of_date"),
        "source": m.get("source", "caller_input"),
        "data_available": regime_id != "insufficient_data",
        "degraded_signals": degraded_signals,
        "field_dates": m.get("field_dates"),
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


def _fmt_sig(value: float | None, nd: int = 2, suffix: str = "") -> str:
    return "無資料" if value is None else f"{value:.{nd}f}{suffix}"


# ── 二、多柱對數勝算情境評分 ────────────────────────────────────────────────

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
    today: dt.date | None = None,
    calibration: dict[str, Any] | None = None,
    global_signals: dict[str, Any] | None = None,
    hard_data: dict[str, Any] | None = None,
    liquidity_energy: dict[str, Any] | None = None,
    monetary_microstructure_v15: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """加總全球總經、結構驅動、預期差、月營收毛利與稀釋籌碼等各柱的先驗對數勝算，輸出三情境權重。

    calibration 必須帶 pillar_scope 且等於 LIVE_PILLAR_SCOPE 才會套用；歷史回溯只檢定其中幾柱，
    它擬合出的參數不能套到九柱加總的分數上。
    """
    ref_day = today or dt.date.today()
    code = str(card.get("code") or "").strip()
    name = str(card.get("name") or code)
    memo = card.get("buy_side_memo") or build_buy_side_memo(card, today=today, catalyst_path=catalyst_path)
    bm_id = str((card.get("business_model") or {}).get("id") or "general_operating")
    ev_grade = str(memo.get("evidence_grade") or "")
    eg = memo.get("expectation_gap") or {}
    dr = memo.get("global_drivers") or {}

    regime = classify_global_macro_regime(macro, today=ref_day)
    regime_id = regime["regime_id"]
    r_sig = regime["signals"]
    data_gaps: list[str] = [] if regime["data_available"] else ["總經體制"]

    # 各柱貢獻以「對數勝算偏移量 (log-odds delta)」計量，每柱設硬上限防單一雜訊過度自信
    pillars: list[dict[str, Any]] = []

    # Pillar 1: 全球總經體制 × 商業模式傾斜（上限 ±0.35）
    p1_delta = _REGIME_BM_TILTS.get(regime_id, {}).get(bm_id, 0.0)
    pillars.append({
        "pillar": "1. 全球總經體制時鐘",
        "delta": round(p1_delta, 3),
        "signal": regime["regime_label"],
        "detail": f"體制對「{bm_id}」業態之結構傾斜 {p1_delta:+.2f}（10Y={_fmt_sig(r_sig['us10y'], 2, '%')}, HY OAS={_fmt_sig(r_sig['hy_oas'], 2, '%')}, VIX={_fmt_sig(r_sig['vix'], 1)}）",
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
                # 月營收於次月 10 日前公告：最新月份的月底距今超過 75 天，代表至少漏了一期
                rev_state = prov.block_state({"status": prov.LIVE, "month": rr.get("latest_month")}, max_age_days=75, today=ref_day)
                if rev_state != "ok":
                    p4_sig = "月營收資料過舊，不計分"
                    p4_det = f"最新月營收只到 {rr.get('latest_month')}，不代表目前動能"
                    data_gaps.append("月營收動能")
                elif sig == "rev_up_margin_warn":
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

    # Pillar 6: 管理層指引兌現紀錄。逐季自動對帳模組尚未併入，帳本多為人工登錄、樣本少，只揭露不計分
    cred = get_management_credibility(code, path=catalyst_path) if code else {}
    pillars.append({
        "pillar": "6. 管理層指引兌現紀錄",
        "delta": 0.0,
        "signal": "只揭露不計分",
        "detail": str(cred.get("label") or "尚無歷史法說指引對帳樣本"),
    })

    # 第 7 柱：衍生品尾端風險、籌碼與真金白銀預測市場（v12 零金鑰高頻市場訊號）
    vix_pair = {"vix": r_sig["vix"], "vix3m": r_sig["vix3m"]} if r_sig["vix_term_ratio"] is not None else {}
    p7 = score_global_signals_pillar(global_signals, vix_pair, today=ref_day)
    if p7["coverage"]["usable"] == 0 and not vix_pair:
        data_gaps.append("衍生品與預測市場")
    pillars.append({
        "pillar": p7["pillar"],
        "delta": p7["delta"],
        "signal": p7["signal"],
        "detail": p7["detail"],
    })

    # 第 8 柱：亞太半導體高頻硬數據與歐盟 XBRL 週期（v13，嚴格產業門檻過濾）
    is_tech_chain = any(str(d.get("driver_id") or "") in TECH_SUPPLY_DRIVER_IDS for d in (dr.get("tailwinds") or []) if isinstance(d, dict))
    p8 = score_supply_chain_hard_data(
        hard_data,
        business_model_id=bm_id,
        is_tech_supply_chain=is_tech_chain,
        today=ref_day,
    )
    if p8["applicable"] and not p8["data_available"]:
        data_gaps.append("亞太硬數據")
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
    p9 = score_monetary_microstructure_pillar(**p9_kw, today=ref_day)
    if not p9["data_available"]:
        data_gaps.append("貨幣管道與微結構")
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
    eff_log_odds = total_log_odds * shrinkage
    cal_usable = isinstance(calibration, dict) and calibration.get("pillar_scope") == LIVE_PILLAR_SCOPE
    if cal_usable and prov.finite(calibration.get("temperature")) is not None:
        cal_t = max(0.1, min(2.5, float(calibration["temperature"])))
        cal_b = max(-2.0, min(2.0, prov.finite(calibration.get("intercept")) or 0.0))
        eff_log_odds = eff_log_odds * cal_t + cal_b
        cal_applied = {
            "active": True,
            "temperature": round(cal_t, 4),
            "intercept": round(cal_b, 4),
            "source": str(calibration.get("source") or "caller_calibration"),
        }
    elif isinstance(calibration, dict) and calibration:
        cal_applied["rejected_reason"] = (
            f"校準參數的柱組合為 {calibration.get('pillar_scope') or '未標示'}，與目前九柱（{LIVE_PILLAR_SCOPE}）不同，不套用"
        )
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
    if len(data_gaps) >= 2:
        confidence_band = f"低確信（{len(data_gaps)} 柱沒有可用實測資料：{'、'.join(data_gaps)}）"
    elif ev_grade.startswith("D") or ev_grade.startswith("C"):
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
    liq_panel = score_liquidity_energy_panel(liquidity_energy, today=ref_day)
    for lf in (liq_panel.get("stress_flags") or [])[:1]:
        key_falsifiers.append(f"[流動性/能源] {lf}")
    tsfm_base = compute_stock_tsfm_baseline(code, store, today=ref_day) if store is not None else None
    if isinstance(tsfm_base, dict) and isinstance(tsfm_base.get("realized_volatility"), dict) and tsfm_base["realized_volatility"].get("ok"):
        rv_d = tsfm_base["realized_volatility"]
        vm = float(p9.get("volatility_band_multiplier") or 1.0)
        rv_d["v15_volatility_multiplier"] = vm
        rv_d["regime_adjusted_vol_p50_pct"] = round(float(rv_d["forecast_vol_p50_pct"]) * vm, 2)
        rv_d["regime_adjusted_vol_p90_pct"] = round(float(rv_d["forecast_vol_p90_pct"]) * vm, 2)

    # 沒有同一組柱的實證半徑，就不宣稱任何覆蓋率
    aci_rad = prov.finite(calibration.get("aci_radius")) if cal_usable else None
    aci_cov = prov.finite(calibration.get("aci_target_coverage")) if cal_usable else None
    if aci_rad is not None and aci_cov is not None:
        conformal_iv = {"available": True, **apply_aci_interval(p_up_binary, radius_q=aci_rad, target_coverage=aci_cov)}
    else:
        conformal_iv = {
            "available": False,
            "p_up_pct": round(p_up_binary * 100.0, 1),
            "p_low_pct": None,
            "p_high_pct": None,
            "target_coverage_pct": None,
            "note": "尚無九柱分數的歷史覆蓋率校準，不提供區間",
        }

    return {
        "ok": True,
        "schema_version": "u6_global_bayesian_forecast_v1",
        "code": code,
        "name": name,
        "as_of_date": ref_day.isoformat(),
        "evidence_grade": ev_grade,
        "data_gaps": data_gaps,
        "weights_note": "各柱權重為人工先驗，未經九柱合併的歷史回測驗證；三情境數字是權重換算，不是實證勝率",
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


# ── 三、預測帳本與 Brier Score 校準引擎 ────────────────────────────────

def load_forecast_ledger(path: Path = FORECAST_LEDGER_FILE, *, for_write: bool = False) -> list[dict[str, Any]]:
    """讀預測帳本。檔案存在但讀不出來時：唯讀回空清單，寫入情境直接報錯，避免下一次寫入把帳本蓋掉。"""
    if not path.exists():
        return []
    try:
        obj = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(obj, list):
            raise ValueError("最外層不是清單")
        return obj
    except (OSError, ValueError) as exc:
        if for_write:
            raise ValueError(f"{path.name} 無法讀取（{exc}），拒絕覆寫；請先修復或移開該檔") from exc
        return []


def _save_forecast_ledger(rows: list[dict[str, Any]], path: Path = FORECAST_LEDGER_FILE) -> None:
    prov.atomic_write_json(path, rows)


def record_forecast_prediction(
    *,
    code: str,
    question: str,
    prob_yes: float,
    resolve_by: str,
    metric: str = "custom",
    threshold: float | None = None,
    comparator: str = "gt",
    regime_id: str = "",
    rationale: str = "",
    target_period: str | None = None,
    path: Path = FORECAST_LEDGER_FILE,
) -> dict[str, Any]:
    """寫入一筆帶時間戳與明確結算條件的二元機率預測（0.01 ~ 0.99）。

    target_period 指定要用哪一期結算（季報 YYYYQn、月營收 YYYY-MM）；不指定時由 auto_resolve 依法定公告期限推定。
    comparator 支援 gt（>）、ge（>=）、lt（<）、le（<=），預設 gt 維持既有行為相容。
    """
    p_val = float(prob_yes)
    if p_val > 1.0:
        p_val = p_val / 100.0
    p_val = round(max(0.01, min(0.99, p_val)), 4)

    cmp_norm = str(comparator or "gt").strip().lower()
    if cmp_norm not in ("gt", "ge", "lt", "le"):
        raise ValueError(f"不支援的比較運算子 comparator={comparator!r}（僅接受 gt/ge/lt/le）")

    rows = load_forecast_ledger(path, for_write=True)
    entry = {
        "id": f"fc_{str(code).strip()}_{uuid.uuid4().hex[:8]}",
        "code": str(code).strip(),
        "question": str(question).strip(),
        "prob_yes": p_val,
        "resolve_by": str(resolve_by).strip()[:10],
        "metric": str(metric).strip(),
        "threshold": threshold,
        "comparator": cmp_norm,
        "target_period": str(target_period).strip() if target_period else None,
        "regime_id": str(regime_id).strip(),
        "rationale": str(rationale).strip(),
        "issued_at": dt.datetime.now(TAIPEI).isoformat(timespec="seconds"),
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
    rows = load_forecast_ledger(path, for_write=True)
    target = None
    for r in rows:
        if r.get("id") == prediction_id:
            if r.get("status") == "resolved":
                return {"ok": False, "error": f"{prediction_id} 已於 {r.get('resolved_at')} 結算，不重複結算"}
            if str(r.get("metric")).strip().lower() in ("rev_yoy", "cum_rev_yoy", "eps_yoy", "op_inc_yoy"):
                return {"ok": False, "error": "結構化預測請依公告期別自動核對，不能手動計分"}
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
    if bss is None:
        verdict = f"Brier={mean_brier}；已結算結果全為同一方向，無法與基準率比較{sample_warn}"
    elif mean_brier <= 0.15 and bss > 0.15:
        verdict = f"優秀校準（Brier={mean_brier}，明顯優於基準率）{sample_warn}"
    elif mean_brier <= 0.22 and bss > 0.0:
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
    *,
    today: dt.date | None = None,
) -> dict[str, Any]:
    """比對前後兩期全球總經快照，偵測體制切換或新增壓力紅線。任一期資料不足時不宣稱切換。"""
    cur_reg = classify_global_macro_regime(cur_snapshot, today=today)
    prev_reg: dict[str, Any] | None = None
    if prev_snapshot:
        # 前一期的新鮮度以它自己的最新觀測日為準，不用今天去判它過期
        prev_day = prov.parse_obs_date(prev_snapshot.get("newest_observation_date") or prev_snapshot.get("as_of_date"))
        prev_reg = classify_global_macro_regime(prev_snapshot, today=prev_day or today)

    prev_id = prev_reg["regime_id"] if prev_reg else None
    cur_id = cur_reg["regime_id"]
    comparable = bool(prev_reg and prev_reg["data_available"] and cur_reg["data_available"])
    regime_changed = bool(comparable and prev_id != cur_id)

    # 同一條紅線只是數字變動不算新增：比對括號與數字以外的文字
    def _flag_key(flag: str) -> str:
        return re.sub(r"[\d.+%$-]+", "", flag.split("（")[0])

    prev_keys = {_flag_key(f) for f in ((prev_reg or {}).get("stress_flags") or [])}
    cur_flags = list(cur_reg.get("stress_flags") or [])
    new_flags = [f for f in cur_flags if _flag_key(f) not in prev_keys] if prev_reg else []

    changed = regime_changed or bool(new_flags)
    if regime_changed:
        summary = f"全球總經體制切換：{prev_reg['regime_label']} → {cur_reg['regime_label']}"
    elif new_flags:
        summary = f"全球總經新增壓力紅線（{cur_reg['regime_label']}）：{new_flags[0]}"
    elif not cur_reg["data_available"]:
        summary = cur_reg["regime_label"]
    else:
        summary = f"全球總經體制維持：{cur_reg['regime_label']}（無新增紅線）"

    sig = cur_reg["signals"]
    line = (
        f"• {summary}｜US10Y {_fmt_sig(sig['us10y'], 2, '%')} / HY OAS {_fmt_sig(sig['hy_oas'], 2, '%')} / "
        f"VIX {_fmt_sig(sig['vix'], 1)} / DXY {_fmt_sig(sig['dxy_broad'], 1)} / USDJPY {_fmt_sig(sig['usdjpy'], 1)}"
    )
    return {
        "ok": True,
        "changed": changed,
        "regime_changed": regime_changed,
        "comparable": comparable,
        "prev_regime_id": prev_id,
        "cur_regime_id": cur_id,
        "cur_regime_label": cur_reg["regime_label"],
        "as_of_date": cur_reg["as_of_date"],
        "new_stress_flags": new_flags,
        "summary": summary,
        "line": line,
        "regime": cur_reg,
    }


# ── 五、逐季歷史回溯（只用當季已公告資料）與逐柱消融 ──────────────────────────

def _q_to_ym(q_str: str) -> str:
    """將 YYYYQ[1-4] 轉為該季結束月份 YYYY-MM（供嚴格 Point-in-Time 對齊總經指標）。"""
    q_map = {"1": "03", "2": "06", "3": "09", "4": "12"}
    if len(q_str) == 6 and q_str[4] == "Q" and q_str[5] in q_map:
        return f"{q_str[:4]}-{q_map[q_str[5]]}"
    return ""


def _next_quarter(q_str: str) -> str:
    y, q = int(q_str[:4]), int(q_str[5])
    return f"{y + 1:04d}Q1" if q == 4 else f"{y:04d}Q{q + 1}"


def _is_quarter(q_str: str) -> bool:
    return len(q_str) == 6 and q_str[:4].isdigit() and q_str[4] == "Q" and q_str[5] in "1234"


def quarter_available_on(q_str: str) -> dt.date:
    """季報最晚公告日（證券交易法第 36 條：Q1～Q3 終了後 45 日內、年度終了後 3 個月內）。

    用法定期限當「可得日」：提早公告的公司實際上更早可得，因此只會少用資料，不會提早用到。
    金融保險等特殊業別另有期限，未個別處理。
    """
    y, q = int(q_str[:4]), int(q_str[5])
    return {1: dt.date(y, 5, 15), 2: dt.date(y, 8, 14), 3: dt.date(y, 11, 14), 4: dt.date(y + 1, 3, 31)}[q]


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
    prov.atomic_write_json(path, params)


def _prev_year_quarter(q_str: str) -> str:
    """回傳去年同季字串，例如 2026Q2 -> 2025Q2。"""
    if len(q_str) == 6 and q_str[4] == "Q" and q_str[:4].isdigit():
        return f"{int(q_str[:4]) - 1:04d}Q{q_str[5]}"
    return ""


_CAL_GRID: tuple[tuple[float, float], ...] = tuple(
    (t, b) for t in (0.25, 0.5, 0.75, 1.0, 1.25, 1.5, 2.0) for b in (-0.3, -0.15, 0.0, 0.15, 0.3)
)


def _fit_platt_grid(train: list[dict[str, Any]]) -> tuple[float, float, float]:
    """在訓練樣本上以格點搜尋溫度與截距（截距以訓練期基準率為中心）。回傳（溫度、截距、訓練期基準率）。"""
    ys = [r["outcome_y"] for r in train]
    base = max(0.05, min(0.95, sum(ys) / len(ys)))
    prior_logit = math.log(base / (1.0 - base))
    best = (999.0, 1.0, prior_logit)
    for t_cand, shift in _CAL_GRID:
        b_cand = prior_logit + shift
        score = _brier_metrics([_sigmoid(r["raw_lo"] * t_cand + b_cand) for r in train], ys)[0]
        if score < best[0]:
            best = (score, t_cand, b_cand)
    return best[1], best[2], base


def _drivers_known_on(drivers: dict[str, dict[str, Any]], day: dt.date) -> tuple[dict[str, int], dict[str, int], list[str]]:
    """只取 day 當天已經存在且未到期的驅動；名單沒有建立日就無法證明當時已知，一律不用。"""
    tw: dict[str, int] = {}
    hw: dict[str, int] = {}
    used: list[str] = []
    for did, drv in drivers.items():
        start, end = prov.parse_obs_date(drv.get("as_of_date")), prov.parse_obs_date(drv.get("expires_at"))
        if start is None or start > day or (end is not None and end < day):
            continue
        used.append(str(did))
        for c in drv.get("tailwind_codes") or []:
            tw[str(c)] = tw.get(str(c), 0) + 1
        for c in drv.get("headwind_codes") or []:
            hw[str(c)] = hw.get(str(c), 0) + 1
    return tw, hw, used


def backtest_global_forecast_walkforward(
    store: Any,
    *,
    codes: list[str] | None = None,
    limit: int = 120,
    temperature: float = 1.0,
    mode: str = "auto",
    target: str = "op_inc",
    return_records: bool = False,
    drivers: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """逐季歷史回溯：站在 q 季財報的法定公告期限當天，只用當時已知資料預測 q+1 季是否成長。

    防前視：
      - 驅動名單只在該日落在名單建立日與到期日之間才計分（事後寫的受惠名單不能回頭替歷史加分）。
      - 股池逐季以「當季」營收排名重選，不用最新一季的排名回推。
      - 只配對日曆上真正相鄰的季度；缺季不會被當成下一季。
      - 校準逐季向前擬合，每一季只用更早季度的樣本。
    仍然存在的限制見回傳的 limitations。

    mode:
      - "yoy"：同季年增比（消除 Q4→Q1 季節性假訊號，需至少 6 季資料）
      - "qoq"：季對季比較（僅 3~5 季資料時使用）
      - "auto"：至少 2 組跨年同季配對採用 "yoy"，否則 "qoq"
    target:
      - "op_inc"：下一季營業利益正成長（檢定柱 1/2/4）
      - "eps"：下一季 EPS 正成長（檢定柱 1/2/4/5）
    """
    from .ontology import CYCLICAL_CODES_MAP

    target_norm = "eps" if str(target or "").strip().lower() == "eps" else "op_inc"
    mode_req = str(mode or "auto").strip().lower()
    drv_all = drivers if drivers is not None else load_global_drivers(include_expired=True)

    all_quarters = sorted({
        str(r[0])
        for r in store.db.execute("SELECT DISTINCT date FROM fin_market").fetchall()
        if r and r[0] and _is_quarter(str(r[0]))
    })
    if len(all_quarters) < 3:
        return {
            "ok": False,
            "error": "fin_market 歷史季度數不足 3 季，無法逐季回溯",
            "sample_count": 0,
        }

    q_set = set(all_quarters)
    yoy_steps: list[tuple[str, str, str, str | None]] = []
    qoq_steps: list[tuple[str, str, str, str | None]] = []
    skipped_gaps: list[str] = []
    for qc in all_quarters[:-1]:
        qn = _next_quarter(qc)
        if qn not in q_set:
            skipped_gaps.append(f"{qc}->{qn}")
            continue
        qc_ly, qn_ly = _prev_year_quarter(qc), _prev_year_quarter(qn)
        if qc_ly in q_set and qn_ly in q_set:
            yoy_steps.append((qc, qc_ly, qn, qn_ly))
        prevs = [q for q in all_quarters if _next_quarter(q) == qc]
        if prevs:
            qoq_steps.append((qc, prevs[0], qn, None))

    mode_note = ""
    if mode_req == "qoq":
        mode_used = "qoq"
    elif mode_req == "yoy":
        mode_used = "yoy" if yoy_steps else "qoq"
        if not yoy_steps:
            mode_note = "沒有跨年同季配對，改用季對季（未去季節性）"
    else:
        mode_used = "yoy" if len(yoy_steps) >= 2 else "qoq"
    steps = yoy_steps if mode_used == "yoy" else qoq_steps

    fixed_codes = sorted({str(c).strip() for c in (codes or []) if str(c).strip()})
    n_top = max(int(limit), 20)

    def _universe(q: str) -> list[str]:
        if fixed_codes:
            return fixed_codes
        return [
            str(r[0])
            for r in store.db.execute(
                "SELECT code FROM fin_market WHERE date=? AND revenue_q IS NOT NULL ORDER BY revenue_q DESC, code LIMIT ?",
                (q, n_top),
            ).fetchall()
            if r and r[0]
        ]

    cols = ("revenue_q", "gross_q", "op_inc_q", "eps_q", "share_capital", "equity_parent", "non_current_liab")

    def _quarter_rows(q: str) -> dict[str, dict[str, float | None]]:
        rows = store.db.execute(f"SELECT code, {', '.join(cols)} FROM fin_market WHERE date=?", (q,)).fetchall()
        return {str(r[0]): {k: (float(v) if v is not None else None) for k, v in zip(cols, r[1:])} for r in rows}

    by_q: dict[str, dict[str, dict[str, float | None]]] = {}
    for step in steps:
        for q in step:
            if q and q not in by_q:
                by_q[q] = _quarter_rows(q)

    ndc_by_ym: dict[str, int] = {}
    try:
        for ym, sc in store.db.execute("SELECT ym, score FROM macro_ndc WHERE score IS NOT NULL").fetchall():
            ndc_by_ym[str(ym)] = int(sc)
    except Exception:
        pass

    records: list[dict[str, Any]] = []
    evaluated_pairs: list[str] = []
    info_dates: dict[str, str] = {}
    drivers_used: dict[str, list[str]] = {}
    seen_codes: set[str] = set()
    dropped = {"no_base_quarter": 0, "no_next_quarter": 0, "missing_fields": 0}
    ndc_missing: list[str] = []
    temp = max(0.1, min(3.0, float(temperature)))
    use_p5 = (target_norm == "eps")

    for step_idx, (q_curr, q_base, q_next, q_next_base) in enumerate(steps):
        info_day = quarter_available_on(q_curr)
        tw_map, hw_map, used_ids = _drivers_known_on(drv_all, info_day)
        ndc_score = ndc_by_ym.get(_q_to_ym(q_curr))
        pair_label = f"{q_curr}->{q_next}"
        if ndc_score is None:
            ndc_missing.append(q_curr)
        pair_count = 0

        for c in _universe(q_curr):
            r_curr = by_q[q_curr].get(c)
            r_base = by_q[q_base].get(c)
            r_next = by_q[q_next].get(c)
            r_next_cmp = by_q[q_next_base].get(c) if q_next_base else r_curr
            if r_curr is None or r_base is None or r_next_cmp is None:
                dropped["no_base_quarter"] += 1
                continue
            if r_next is None:
                # 下一季沒有財報（下市、併購或資料庫缺漏）；結果未知，只能剔除並揭露檔數
                dropped["no_next_quarter"] += 1
                continue

            rev_b, rev_c = r_base["revenue_q"], r_curr["revenue_q"]
            tgt_col = "op_inc_q" if target_norm == "op_inc" else "eps_q"
            v_cmp, v_nxt = r_next_cmp[tgt_col], r_next[tgt_col]
            if rev_b is None or rev_c is None or rev_b <= 0 or rev_c <= 0 or v_cmp is None or v_nxt is None:
                dropped["missing_fields"] += 1
                continue
            outcome_y = 1.0 if (v_nxt > v_cmp and v_nxt > 0) else 0.0

            # 柱 1：國發會景氣分數 × 循環業態（季底月份的分數於次月底前公布，早於季報期限）；缺分數就不計分
            is_cyc = c in CYCLICAL_CODES_MAP
            p1 = 0.0
            if ndc_score is not None:
                if ndc_score >= 38:
                    p1 = -0.15 if is_cyc else 0.10
                elif ndc_score >= 23:
                    p1 = 0.12 if not is_cyc else 0.05
                else:
                    p1 = -0.20 if is_cyc else -0.10

            # 柱 2：當時已建立的驅動名單
            p2 = max(-0.55, min(0.55, tw_map.get(c, 0) * 0.20 - hw_map.get(c, 0) * 0.25))

            # 柱 4：營收動能與毛利品質交叉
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

            # 柱 5：股本膨脹與長債（只用於 EPS 目標）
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
            records.append({
                "pair": pair_label,
                "quarter": q_curr,
                "q_idx": step_idx,
                "code": c,
                "p1": p1,
                "p2": p2,
                "p4": p4,
                "p5": p5,
                "raw_lo": raw_lo,
                "prob_up": _sigmoid(raw_lo * temp),
                "outcome_y": outcome_y,
            })
            seen_codes.add(c)
            pair_count += 1

        if pair_count > 0:
            evaluated_pairs.append(pair_label)
            info_dates[pair_label] = info_day.isoformat()
            drivers_used[pair_label] = used_ids

    if not records:
        return {
            "ok": False,
            "error": "受測標的於現有歷史季度中無完整且相鄰的季報配對，無法回溯",
            "sample_count": 0,
            "dropped_counts": dropped,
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
        pillar_meta.append(("p5", "5. 股本膨脹與長債（EPS 專屬檢定）"))

    ablation: list[dict[str, Any]] = []
    for key, label in pillar_meta:
        n_active = sum(1 for r in records if r[key] != 0.0)
        probs_wo = [_sigmoid((r["raw_lo"] - r[key]) * temp) for r in records]
        b_wo, _, _, _ = _brier_metrics(probs_wo, outcomes)
        delta = round(b_wo - mean_b, 5)
        ablation.append({
            "pillar_key": key,
            "pillar": label,
            "active_samples": n_active,
            "brier_without": round(b_wo, 5),
            "brier_improvement": delta,
            "verdict": (
                "未檢定（整段歷史沒有任何樣本計分）" if n_active == 0
                else "正向貢獻" if delta > 0.0002
                else "拖累校準（建議降權或分離）" if delta < -0.0002
                else "中性影響"
            ),
        })

    # 逐季向前校準：第 k 季只用第 k 季之前的樣本擬合。q 季的答案是 q+1 季財報，在預測 q+1 季的那一天已公告。
    pillar_scope = f"walkforward_{'_'.join(k for k, _ in pillar_meta)}_{mode_used}_{target_norm}"
    by_step: dict[int, list[dict[str, Any]]] = {}
    for r in records:
        by_step.setdefault(r["q_idx"], []).append(r)
    ordered_steps = sorted(by_step)
    wf_stream: list[tuple[float, float]] = []
    wf_groups: list[str] = []
    oos_cal: dict[str, Any] = {"available": False}
    walkforward_oos: dict[str, Any] = {"available": False}
    recommended_cal: dict[str, Any] | None = None
    for pos in range(1, len(ordered_steps)):
        train = [r for st in ordered_steps[:pos] for r in by_step[st]]
        test = by_step[ordered_steps[pos]]
        t_fit, b_fit, train_br = _fit_platt_grid(train)
        ys = [r["outcome_y"] for r in test]
        cal_p = [_sigmoid(r["raw_lo"] * t_fit + b_fit) for r in test]
        wf_stream.extend(zip(cal_p, ys))
        wf_groups.extend([test[0]["pair"]] * len(test))
        if pos == len(ordered_steps) - 1:
            raw_b, oos_base_b, _, _ = _brier_metrics([r["prob_up"] for r in test], ys)
            cal_b, _, cal_bss, cal_hit = _brier_metrics(cal_p, ys)
            oos_cal = {
                "available": True,
                "train_samples": len(train),
                "train_base_rate": round(train_br, 4),
                "holdout_pair": test[0]["pair"],
                "holdout_samples": len(test),
                "fitted_temperature": t_fit,
                "fitted_intercept": round(b_fit, 4),
                "holdout_raw_brier": round(raw_b, 4),
                "holdout_calibrated_brier": round(cal_b, 4),
                "holdout_baseline_brier": round(oos_base_b, 4),
                "holdout_calibrated_bss": round(cal_bss, 4) if cal_bss is not None else None,
                "holdout_hit_rate_pct": round(cal_hit, 1),
            }
    aci_res = compute_aci_calibration(wf_stream, groups=wf_groups)
    if wf_stream:
        wf_b, wf_base, wf_bss, wf_hit = _brier_metrics([p for p, _ in wf_stream], [y for _, y in wf_stream])
        walkforward_oos = {
            "available": True,
            "quarters": len(set(wf_groups)),
            "samples": len(wf_stream),
            "brier": round(wf_b, 4),
            "baseline_brier": round(wf_base, 4),
            "bss": round(wf_bss, 4) if wf_bss is not None else None,
            "hit_rate_pct": round(wf_hit, 1),
        }
        t_all, b_all, _ = _fit_platt_grid(records)
        recommended_cal = {
            "temperature": t_all,
            "intercept": round(b_all, 4),
            "source": f"platt_walkforward_{mode_used}_{target_norm}",
            "pillar_scope": pillar_scope,
            "applies_to_live_forecast": pillar_scope == LIVE_PILLAR_SCOPE,
            "walkforward_quarters": walkforward_oos["quarters"],
            "walkforward_bss": walkforward_oos["bss"],
        }
        if aci_res.get("ok"):
            recommended_cal["aci_radius"] = aci_res["current_radius_q"]
            recommended_cal["aci_target_coverage"] = aci_res["target_coverage"]

    if walkforward_oos["available"] and walkforward_oos["bss"] is not None:
        few = "；季數少，季內個股高度相關，不足以下結論" if walkforward_oos["quarters"] < 8 else ""
        better = "優於" if walkforward_oos["bss"] > 0.02 else "未優於"
        verdict = (
            f"逐季向前校準 {walkforward_oos['quarters']} 季：Brier={walkforward_oos['brier']}，{better}同期基準率 "
            f"{walkforward_oos['baseline_brier']}（BSS={walkforward_oos['bss']:+.4f}）{few}"
        )
    else:
        verdict = f"只有單一季度，沒有樣本外檢定；原始分數 Brier={mean_b:.4f}（基準 {base_b:.4f}）"

    limitations = [
        "財報數字取自資料庫現值，若公司事後重編，會用到重編後的數字",
        "股池只含資料庫現有公司，已下市且未收錄者不在內",
        "柱權重與門檻是人工先驗，寫的時候已看過近年市況，歷史回溯不等於事前樣本外",
        "循環股分類為目前名單，未逐季還原",
    ]
    if fixed_codes:
        limitations.insert(0, "股池由呼叫端指定，可能有事後挑選偏差")
    if ndc_missing:
        limitations.append(f"{len(ndc_missing)} 季沒有國發會景氣分數，柱 1 不計分")
    if not any(drivers_used.values()):
        limitations.append("所有歷史季度都早於驅動名單建立日，柱 2 未受檢定")

    target_desc = (
        "下季營業利益" if target_norm == "op_inc" else "下季 EPS（含每股稀釋影響）"
    ) + ("較去年同季成長且為正（YoY）" if mode_used == "yoy" else "較本季成長且為正（QoQ，未去季節性）")
    return {
        "ok": True,
        "schema_version": "u6_walkforward_brier_v3",
        "mode_used": mode_used,
        "mode_note": mode_note,
        "target_used": target_norm,
        "target_definition": target_desc,
        "pillar_scope": pillar_scope,
        "quarters_evaluated": evaluated_pairs,
        "information_dates": info_dates,
        "drivers_used_by_pair": drivers_used,
        "skipped_quarter_gaps": skipped_gaps,
        "universe_rule": "caller_codes" if fixed_codes else f"top_{n_top}_revenue_of_each_quarter",
        "codes_evaluated_count": len(seen_codes),
        "dropped_counts": dropped,
        "sample_count": len(records),
        "temperature_used": temp,
        "mean_brier_score": round(mean_b, 4),
        "baseline_brier_score": round(base_b, 4),
        "base_rate": round(base_rate, 4),
        "brier_skill_score": round(bss, 4) if bss is not None else None,
        "hit_rate_pct": round(hit_rate, 1),
        "verdict": verdict,
        "limitations": limitations,
        "calibration_buckets": buckets,
        "pillar_ablation": ablation,
        "oos_temperature_calibration": oos_cal,
        "walkforward_oos": walkforward_oos,
        "recommended_calibration": recommended_cal,
        "aci_online_calibration": aci_res,
        **({"_records": records} if return_records else {}),
        "disclaimer": DISCLAIMER,
    }


# ── 六、總經假設情境壓力測試（5 組人工設定情境）──────────────────────────────

STRESS_NOTE = "情境數值為人工設定的假設組合，命名取其風格，不是該年份的歷史實際值"

HISTORICAL_MACRO_SHOCKS: list[dict[str, Any]] = [
    {
        "id": "goldilocks_ai_capex",
        "label": "溫和擴張與 AI 資本支出共振（Goldilocks）",
        "macro": {"status": prov.OVERRIDE, "source": "stress_assumption", "us10y": 3.85, "curve_10y2y": 0.45, "hy_oas": 2.65, "vix": 14.0, "dxy_broad": 100.5, "usdjpy": 145.0, "brent": 70.0, "copper": 8800.0},
    },
    {
        "id": "reflation_capex_boom",
        "label": "再通膨與重資本擴產週期（Reflation CapEx）",
        "macro": {"status": prov.OVERRIDE, "source": "stress_assumption", "us10y": 4.35, "curve_10y2y": 0.30, "hy_oas": 3.00, "vix": 17.5, "dxy_broad": 103.5, "usdjpy": 152.0, "brent": 80.0, "copper": 9800.0},
    },
    {
        "id": "2022_rate_shock_tightening",
        "label": "2022 式高利率估值壓縮衝擊（Higher-for-Longer）",
        "macro": {"status": prov.OVERRIDE, "source": "stress_assumption", "us10y": 5.15, "curve_10y2y": 0.15, "hy_oas": 3.80, "vix": 21.0, "dxy_broad": 109.5, "usdjpy": 160.0, "brent": 92.0, "copper": 8600.0},
    },
    {
        "id": "2024_yen_carry_late_cycle",
        "label": "日圓套利平倉與景氣末段波動（Late-Cycle Volatility）",
        "macro": {"status": prov.OVERRIDE, "source": "stress_assumption", "us10y": 4.60, "curve_10y2y": -0.25, "hy_oas": 4.30, "vix": 26.5, "dxy_broad": 106.0, "usdjpy": 138.0, "brent": 85.0, "copper": 8200.0},
    },
    {
        "id": "2020_credit_liquidity_crisis",
        "label": "系統性信用凍結與流動性危機（Risk-Off Crisis）",
        "macro": {"status": prov.OVERRIDE, "source": "stress_assumption", "us10y": 3.40, "curve_10y2y": -0.40, "hy_oas": 6.80, "vix": 42.0, "dxy_broad": 112.0, "usdjpy": 132.0, "brent": 52.0, "copper": 6800.0},
    },
]


def _derive_v15_shock_from_macro(macro_shock: dict[str, Any]) -> dict[str, Any]:
    """把假設情境對應到第 9 柱的輸入（同樣是人工設定值），並切斷與本機即時快照的混用。"""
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
        # 情境沒有假設穩定幣數字：給空值，不讓評分去讀本機的真實快照
        "onchain_stablecoin": {},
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
    """對單一個股套用 5 組假設總經情境，比較評分的擺盪幅度。"""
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
        "assumption_note": STRESS_NOTE,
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
    _port_v15_bundle = load_v15_monetary_microstructure_bundle(data_dir=Path(catalyst_path).parent, store=store, today=today)
    _port_v15_snaps = _port_v15_bundle.get("snapshots")
    for code, w in norm_h:
        card_data = build_card(code, store, m=market_metrics(store, code), allow_ua=False)
        if not card_data.get("buy_side_memo"):
            card_data["buy_side_memo"] = build_buy_side_memo(card_data, today=today, catalyst_path=catalyst_path)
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
            did = str(tw.get("driver_id") or tw.get("label") or "")
            if did:
                rec = driver_exposure.setdefault(did, {"id": did, "label": drv_labels.get(did, did), "tailwind_weight_pct": 0.0, "headwind_weight_pct": 0.0, "codes": []})
                rec["tailwind_weight_pct"] = round(rec["tailwind_weight_pct"] + w * 100.0, 1)
                if code not in rec["codes"]:
                    rec["codes"].append(code)
        for hw in (gdrv.get("headwinds") or []):
            did = str(hw.get("driver_id") or hw.get("label") or "")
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

    # 組合層級 5 組假設總經情境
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
        "stress_assumption_note": STRESS_NOTE,
        "driver_concentration": driver_list[:8],
        "concentration_alerts": concentration_alerts,
        "monetary_plumbing_v15": _port_v15_bundle.get("pillar_9"),
        "holdings_breakdown": sorted(per_stock, key=lambda x: -x["asymmetry_score"]),
        "disclaimer": DISCLAIMER,
    }


# ── 八、預測帳本自動客觀結算（零人工挑揀）與全市場不對稱掃描器 ────────────────

def _month_available_on(ym: str) -> dt.date | None:
    """月營收法定公告期限：次月 10 日（證券交易法第 36 條）。"""
    m = re.fullmatch(r"(\d{4})-(\d{2})", str(ym or ""))
    if not m or not 1 <= int(m.group(2)) <= 12:
        return None
    y, mo = int(m.group(1)), int(m.group(2))
    return dt.date(y + 1, 1, 10) if mo == 12 else dt.date(y, mo + 1, 10)


def _pick_settlement_period(
    periods: list[str], available_on: Any, issued: dt.date | None, due: dt.date | None, explicit: str | None,
) -> str | None:
    """選出要用哪一期結算：呼叫端指定的優先；否則取公告期限落在（發出日, 到期日] 之間最晚的一期。

    發出預測時就已經公告的期別不能拿來結算（等於用已知答案替自己打分）。
    """
    if explicit:
        periods = [p for p in periods if p == explicit]
    if issued is None or due is None:
        return None
    ok = [q for q in periods if (d := available_on(q)) is not None and issued < d <= due]
    return max(ok) if ok else None


def auto_resolve_forecast_ledger(
    store: Any,
    *,
    path: Path = FORECAST_LEDGER_FILE,
    today: dt.date | None = None,
) -> dict[str, Any]:
    """對到期（resolve_by <= today）且具結構化 metric（op_inc_yoy / eps_yoy / rev_yoy / cum_rev_yoy）之預測自動對照 market.db 結算。"""
    ref_day = today or dt.datetime.now(TAIPEI).date()
    rows = load_forecast_ledger(path, for_write=True)
    resolved_now: list[dict[str, Any]] = []
    skipped = 0
    skipped_reasons: dict[str, str] = {}

    for r in rows:
        if r.get("status") == "resolved":
            continue
        rb = str(r.get("resolve_by") or "")[:10]
        if not rb or rb > ref_day.isoformat():
            continue
        code = str(r.get("code") or "").strip()
        metric = str(r.get("metric") or "").strip().lower()
        thr = float(r["threshold"]) if r.get("threshold") is not None else 0.0
        try:
            stamp = dt.datetime.fromisoformat(str(r.get("issued_at")).replace("Z", "+00:00"))
            issued = (stamp.astimezone(TAIPEI) if stamp.tzinfo else stamp).date()
            due = dt.date.fromisoformat(rb)
        except ValueError:
            issued = due = None
        explicit = str(r.get("target_period") or "").strip() or None
        outcome_val: float | None = None
        note = ""
        reason = "metric 不支援自動結算"

        if metric in ("op_inc_yoy", "eps_yoy"):
            col = "op_inc_q" if metric == "op_inc_yoy" else "eps_q"
            qmap = {
                str(d): float(v)
                for d, v in store.db.execute(
                    f"SELECT date, {col} FROM fin_market WHERE code=? AND {col} IS NOT NULL", (code,)
                ).fetchall()
                if _is_quarter(str(d))
            }
            filed = {q: date for q, date in store.db.execute(
                "SELECT date, filed_date FROM fin_filing_dates WHERE code=?", (code,)
            ) if date and date.strip()}

            def available(q):
                return prov.parse_obs_date(filed[q]) if q in filed else quarter_available_on(q)

            tgt = _pick_settlement_period(sorted(qmap), available, issued, due, explicit)
            ly_q = _prev_year_quarter(tgt) if tgt else ""
            if tgt is None:
                reason = "發出日到到期日之間沒有新公告的季報可供結算"
            elif ly_q not in qmap or abs(qmap[ly_q]) <= 1e-9:
                reason = f"{tgt} 缺去年同季基期"
            else:
                outcome_val = round((qmap[tgt] - qmap[ly_q]) / abs(qmap[ly_q]) * 100.0, 2)
                basis = "實際申報日" if tgt in filed else "推定可得日"
                note = f"自動結算（{basis} {available(tgt)}）{tgt} vs {ly_q} {metric}={outcome_val:+.2f}%（門檻 {thr:+.2f}%）"
        elif metric == "rev_yoy":
            ymap = {
                str(d): float(v)
                for d, v in store.db.execute("SELECT date, yoy FROM revenue WHERE code=? AND yoy IS NOT NULL", (code,)).fetchall()
            }
            tgt = _pick_settlement_period(sorted(ymap), _month_available_on, issued, due, explicit)
            if tgt is None:
                reason = "發出日到到期日之間沒有新公告的月營收可供結算"
            else:
                outcome_val = round(ymap[tgt], 2)
                note = f"自動結算（推定可得日 {_month_available_on(tgt)}）{tgt} 單月營收 YoY={outcome_val:+.2f}%（門檻 {thr:+.2f}%）"
        elif metric == "cum_rev_yoy":
            ymap = {
                str(d): float(v)
                for d, v in store.db.execute(
                    "SELECT date, cum_yoy FROM revenue WHERE code=? AND cum_yoy IS NOT NULL", (code,)
                ).fetchall()
            }
            tgt = _pick_settlement_period(sorted(ymap), _month_available_on, issued, due, explicit)
            if tgt is None:
                reason = "發出日到到期日之間沒有新公告的累計月營收可供結算"
            else:
                outcome_val = ymap[tgt]
                note = f"自動結算（推定可得日 {_month_available_on(tgt)}）{tgt} 累計月營收 YoY={outcome_val:+.2f}%（門檻 {thr:+.2f}%）"

        if outcome_val is None:
            skipped += 1
            skipped_reasons[str(r.get("id") or "")] = reason
            continue

        cmp_op = str(r.get("comparator") or "gt").strip().lower()
        cmp_sym = {"gt": ">", "ge": ">=", "lt": "<", "le": "<="}.get(cmp_op, ">")
        if cmp_op == "ge":
            outcome_yes = bool(outcome_val >= thr)
        elif cmp_op == "lt":
            outcome_yes = bool(outcome_val < thr)
        elif cmp_op == "le":
            outcome_yes = bool(outcome_val <= thr)
        else:
            outcome_yes = bool(outcome_val > thr)
        note = f"{note}［條件 {outcome_val:+.2f}% {cmp_sym} {thr:+.2f}%］"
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
        "skipped_reasons": skipped_reasons,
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
    """掃描全球驅動鏈涵蓋之台股池，依評分不對稱與證據等級列出正向與高風險名單（零推介禁語）。

    calibrated=True 只會套用本機存檔且柱組合相符的校準；歷史回溯的校準只涵蓋部分柱，不會被套用。
    """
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

    saved_cal = load_calibration_params() if calibrated else None
    cal_params = saved_cal if (saved_cal or {}).get("pillar_scope") == LIVE_PILLAR_SCOPE else None

    from .regime_falsification_engine import load_v15_monetary_microstructure_bundle
    _scan_v15_snaps = load_v15_monetary_microstructure_bundle(data_dir=Path(catalyst_path).parent, store=store, today=today).get("snapshots")
    target_codes = mapped_codes[: max(10, min(80, int(limit)))]
    items: list[dict[str, Any]] = []
    failed: dict[str, str] = {}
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
        except Exception as exc:
            failed[code] = f"{type(exc).__name__}: {exc}"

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
        "failed_codes": failed,
        "calibration_used": cal_params,
        "top_positive_asymmetry": top_positive,
        "top_risk_warnings": top_risk,
        "disclaimer": DISCLAIMER,
    }


# ── 九、共形校準（ACI）與組合淨化交叉驗證（CPCV / PBO）──────────────────────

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
    groups: list[str] | None = None,
    window_groups: int = 4,
) -> dict[str, Any]:
    """Gibbs & Candès (2021) Adaptive Conformal Inference：alpha_t+1 = alpha_t + gamma ×（alpha - err_t）。

    groups 為每一筆所屬的時間批次（例如季度，需依時間排序）。同一季各公司的結果同時揭曉，
    所以整季用同一個半徑、整季結束後才更新一次；逐筆更新等於用同季其他公司的答案調整自己的區間。
    沒有 groups 時每一筆視為獨立的時間點。
    """
    def _fail(reason: str) -> dict[str, Any]:
        return {
            "ok": False,
            "reason": reason,
            "target_coverage": round(1.0 - alpha, 4),
            "empirical_coverage": None,
            "current_radius_q": None,
            "final_alpha_t": round(alpha, 4),
            "sample_count": len(pairs),
        }

    if groups is not None and len(groups) != len(pairs):
        raise ValueError("groups 長度必須與 pairs 相同")
    if len(pairs) < 8:
        return _fail("樣本數不足 8 筆，不提供區間")

    scores = [abs((1.0 if float(y) >= 0.5 else 0.0) - max(0.01, min(0.99, float(p)))) for p, y in pairs]
    batches: list[list[float]] = []
    if groups is None:
        batches = [[v] for v in scores]
        warmup = min(10, max(5, len(pairs) // 5))
        hist_len = max(10, int(window))
    else:
        last: str | None = None
        for g, v in zip(groups, scores):
            if not batches or g != last:
                batches.append([])
                last = g
            batches[-1].append(v)
        warmup = 1
        hist_len = max(1, int(window_groups))
        if len(batches) < 3:
            return _fail(f"只有 {len(batches)} 個時間批次，少於 3 批，不提供區間")

    def _hist(upto: int) -> list[float]:
        return [v for b in batches[max(0, upto - hist_len):upto] for v in b]

    alpha_t = float(alpha)
    covered = evaluated = 0
    radii: list[float] = []
    for idx, batch in enumerate(batches):
        if idx < warmup:
            continue
        q_t = _empirical_quantile(_hist(idx), 1.0 - alpha_t)
        misses = sum(1 for v in batch if v > q_t)
        covered += len(batch) - misses
        evaluated += len(batch)
        radii.append(q_t)
        alpha_t = max(0.01, min(0.50, alpha_t + gamma * (alpha - misses / len(batch))))

    if not evaluated:
        return _fail("暖機後沒有可評估的樣本，不提供區間")
    final_q = _empirical_quantile(_hist(len(batches)), 1.0 - alpha_t)
    emp_cov = covered / evaluated
    return {
        "ok": True,
        "target_coverage": round(1.0 - alpha, 4),
        "empirical_coverage": round(emp_cov, 4),
        "coverage_gap": round(emp_cov - (1.0 - alpha), 4),
        "final_alpha_t": round(alpha_t, 4),
        "current_radius_q": round(min(1.0, final_q), 4),
        "avg_radius_q": round(sum(radii) / len(radii), 4),
        "evaluated_steps": evaluated,
        "evaluated_batches": len(radii),
        "sample_count": len(pairs),
    }


def apply_aci_interval(
    p_up: float,
    *,
    radius_q: float,
    target_coverage: float,
) -> dict[str, Any]:
    """把點估計機率加減共形半徑。

    區間涵蓋的對象是「實際結果（0 或 1）」，不是真實機率的信賴區間；上下界含到 0 或 1 才代表該結果落在預測集合內。
    半徑與目標覆蓋率必須來自同一次實證校準，本函式不提供預設值。
    """
    p_c = max(0.01, min(0.99, float(p_up)))
    r_c = max(0.0, min(1.0, float(radius_q)))
    p_low = max(0.0, p_c - r_c)
    p_high = min(1.0, p_c + r_c)
    return {
        "p_up_pct": round(p_c * 100.0, 1),
        "p_low_pct": round(p_low * 100.0, 1),
        "p_high_pct": round(p_high * 100.0, 1),
        "radius_pct": round(r_c * 100.0, 1),
        "target_coverage_pct": round(float(target_coverage) * 100.0, 1),
        "outcomes_in_set": [lbl for lbl, inside in (("down", p_low <= 0.0), ("up", p_high >= 1.0)) if inside],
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
    drivers: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """組合淨化交叉驗證（CPCV, López de Prado）與回測過擬合機率（PBO）。

    切組、淨化都以「整季」為單位：同一季的公司共用同一段時間的標籤，拆到訓練與測試兩邊就是洩漏。
    每個測試季前後各剔除 purge_gap 季（至少 1 季），因為 q 季的標籤就是 q+1 季的特徵。
    """
    bt = backtest_global_forecast_walkforward(
        store,
        codes=codes,
        limit=limit,
        mode=mode,
        target=target,
        return_records=True,
        drivers=drivers,
    )
    if not bt.get("ok"):
        return {
            "ok": False,
            "error": bt.get("error") or "歷史樣本不足，無法執行 CPCV 驗證",
            "sample_count": bt.get("sample_count", 0),
        }

    records = bt.get("_records") or []
    n_total = len(records)
    by_quarter: dict[int, list[dict[str, Any]]] = {}
    for r in records:
        by_quarter.setdefault(int(r["q_idx"]), []).append(r)
    q_ids = sorted(by_quarter)
    n_q = len(q_ids)
    n_g = min(max(4, min(8, int(n_groups))), n_q)
    gap = max(1, int(purge_gap))
    if n_q < 6:
        return {
            "ok": False,
            "error": f"只有 {n_q} 個可評估季度；整季切組並淨化前後各 {gap} 季至少需要 6 季",
            "sample_count": n_total,
            "quarters": n_q,
        }
    k_t = max(1, min(n_g - 2, int(k_test)))

    # 連續季度切成 n_g 組，組的大小最多差 1 季
    sizes = [n_q // n_g + (1 if g < n_q % n_g else 0) for g in range(n_g)]
    groups: list[list[int]] = []
    pos = 0
    for size in sizes:
        groups.append(q_ids[pos:pos + size])
        pos += size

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
    skipped_paths = 0
    oos_briers: list[float] = []
    oos_bsss: list[float] = []
    oos_hits: list[float] = []
    oos_probs: dict[tuple[int, str], list[float]] = {}

    for test_idxs in itertools.combinations(range(n_g), k_t):
        test_q = {q for g in test_idxs for q in groups[g]}
        purged_q = {q for q in q_ids if q not in test_q and any(abs(q - tq) <= gap for tq in test_q)}
        train_q = [q for q in q_ids if q not in test_q and q not in purged_q]
        train_recs = [r for q in train_q for r in by_quarter[q]]
        test_recs = [r for q in sorted(test_q) for r in by_quarter[q]]
        if len(train_q) < 2 or len(train_recs) < 10 or len(test_recs) < 6:
            skipped_paths += 1
            continue

        is_scores = sorted((_eval_grid_brier(train_recs, *cfg)[0], cfg) for cfg in grid)
        best_cfg = is_scores[0][1]
        oos_scores = sorted((_eval_grid_brier(test_recs, *cfg)[0], cfg) for cfg in grid)

        # 樣本內最佳參數在樣本外的相對排名；落在後半段算一次過擬合
        rel_rank = (next(i for i, (_, cfg) in enumerate(oos_scores) if cfg == best_cfg) + 1) / len(oos_scores)
        if rel_rank > 0.5:
            pbo_overfit_hits += 1

        b_oos, _, bss_oos, hit_oos = _eval_grid_brier(test_recs, *best_cfg)
        oos_briers.append(b_oos)
        if bss_oos is not None:
            oos_bsss.append(bss_oos)
        oos_hits.append(hit_oos)
        for r in test_recs:
            oos_probs.setdefault((int(r["q_idx"]), str(r["code"])), []).append(
                _sigmoid(float(r["raw_lo"]) * best_cfg[0] + best_cfg[1])
            )

        path_results.append({
            "test_groups": list(test_idxs),
            "test_quarters": [by_quarter[q][0]["quarter"] for q in sorted(test_q)],
            "purged_quarters": [by_quarter[q][0]["quarter"] for q in sorted(purged_q)],
            "train_quarters": [by_quarter[q][0]["quarter"] for q in train_q],
            "best_is_cfg": {"temperature": best_cfg[0], "intercept": best_cfg[1]},
            "oos_brier": round(b_oos, 4),
            "oos_bss": round(bss_oos, 4) if bss_oos is not None else None,
            "oos_hit_rate_pct": round(hit_oos, 1),
            "oos_rank_pct": round(rel_rank * 100.0, 1),
        })

    n_paths = len(path_results)
    if n_paths < 4:
        return {
            "ok": False,
            "error": f"淨化後只剩 {n_paths} 條可用路徑（略過 {skipped_paths} 條），不足以估計過擬合機率",
            "sample_count": n_total,
            "quarters": n_q,
        }

    pbo = pbo_overfit_hits / n_paths
    mean_oos_brier = statistics.mean(oos_briers)
    std_oos_brier = statistics.pstdev(oos_briers) if len(oos_briers) > 1 else 0.0
    mean_oos_bss = statistics.mean(oos_bsss) if oos_bsss else None
    mean_oos_hit = statistics.mean(oos_hits)

    # 每筆樣本會出現在多條路徑：先對路徑平均成一筆，再依季度順序整季校準
    outcome_of = {(int(r["q_idx"]), str(r["code"])): float(r["outcome_y"]) for r in records}
    keys = sorted(oos_probs)
    aci_oos = compute_aci_calibration(
        [(statistics.mean(oos_probs[k]), outcome_of[k]) for k in keys],
        alpha=alpha, gamma=gamma, groups=[str(k[0]) for k in keys],
    )
    aci_oos["note"] = "交叉驗證的樣本外機率含以較晚季度訓練的路徑，不等於即時上線的覆蓋率"

    pos_bss = sum(1 for v in oos_bsss if v > 0)
    bss_txt = f"平均 BSS={mean_oos_bss:+.4f}，{pos_bss}/{len(oos_bsss)} 條為正" if mean_oos_bss is not None else "BSS 無法計算"
    if pbo <= 0.25 and (mean_oos_bss is not None and mean_oos_bss > 0):
        audit_verdict = f"過擬合跡象低（PBO={pbo*100:.1f}% <= 25%，{n_paths} 條路徑，{bss_txt}）"
    elif pbo <= 0.50:
        audit_verdict = f"無法排除過擬合（PBO={pbo*100:.1f}%，{n_paths} 條路徑，{bss_txt}）"
    else:
        audit_verdict = f"過擬合風險偏高（PBO={pbo*100:.1f}% > 50%，{n_paths} 條路徑，{bss_txt}）"

    return {
        "ok": True,
        "schema_version": "u6_cpcv_pbo_aci_v13",
        "mode_used": bt["mode_used"],
        "target_used": bt["target_used"],
        "sample_count": n_total,
        "quarters": n_q,
        "n_groups": n_g,
        "k_test": k_t,
        "purge_gap": gap,
        "purge_unit": "quarter",
        "combinatorial_paths": n_paths,
        "skipped_paths": skipped_paths,
        "unique_oos_samples": len(keys),
        "pbo": round(pbo, 4),
        "pbo_pct": round(pbo * 100.0, 1),
        "oos_brier_mean": round(mean_oos_brier, 4),
        "oos_brier_std": round(std_oos_brier, 4),
        "oos_bss_mean": round(mean_oos_bss, 4) if mean_oos_bss is not None else None,
        "oos_hit_rate_mean_pct": round(mean_oos_hit, 1),
        "aci_oos_calibration": aci_oos,
        "audit_verdict": audit_verdict,
        "scope_note": "只檢定溫度與截距兩個校準參數，不涵蓋人工設定的柱權重",
        "limitations": bt["limitations"],
        "sample_paths": path_results[:6],
        "disclaimer": DISCLAIMER,
    }


def compute_stock_tsfm_baseline(
    code: str,
    store: Any,
    *,
    horizon_days: int = 20,
    horizon_months: int = 3,
    today: dt.date | None = None,
) -> dict[str, Any]:
    """自 market.db 讀取個股日收盤與月營收，產出嚴格限定於波動率區間與營收季節性之基準（禁止預測股價方向）。"""
    c = str(code or "").strip()
    closes: list[float] = []
    revs: list[tuple[str, float]] = []
    price_as_of: str | None = None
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
            px_dates = sorted(px_by_date)[-180:]
            closes = [px_by_date[d] for d in px_dates]
            price_as_of = px_dates[-1] if px_dates else None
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
    px_day = prov.parse_obs_date(price_as_of)
    price_age = ((today or dt.date.today()) - px_day).days if px_day else None
    return {
        "ok": bool(vol_fc.get("ok") or rev_fc.get("ok")),
        "schema_version": "u6_tsfm_volatility_seasonality_v14",
        "code": c,
        "direction_prediction_prohibited": True,
        "price_as_of": price_as_of,
        "price_stale": price_age is None or price_age > 10,
        "revenue_as_of": revs[-1][0] if revs else None,
        "realized_volatility": vol_fc,
        "revenue_seasonality": rev_fc,
        "disclaimer": DISCLAIMER,
    }
