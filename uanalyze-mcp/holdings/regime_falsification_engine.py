"""UAnalyze 6.0 v15 四層可證偽狀態機與跨層傳導引擎（`holdings/regime_falsification_engine.py`）。

整合 v15 四大底層引擎，輸出可量化、可回測、可證偽的「Pillar 9：全球貨幣管道 × 跨國資金流 × 衍生品微結構狀態機」：
1. 美元分層清算與流動性脈衝（`usd_plumbing_telemetry.py`）
2. 全球壓力分解與多極匯率矩陣（`global_stress_fx_matrix.py`）
3. 鏈上美元穩定幣流動性（`onchain_stablecoin_liquidity.py`）
4. 造市商 GEX/Vanna/Charm 與機械資金流（`dealer_microstructure_engine.py`）

核心設計紀律：
- 零主觀敘事：每一項狀態翻轉均綁定具體數值閾值（`falsification_triggers`），清楚列出目前哪些條件已觸發、哪些未觸發。
- 合規與風控分離：嚴守法規零禁詞，僅輸出客觀流動性壓力等級、波動區間放大係數與狀態驗證清單，不輸出操作指令。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import datetime as dt
import json
from . import snapshot_provenance as prov
from .dealer_microstructure_engine import (
    OPENAPI_GEX_FILENAME,
    compute_tw_market_breadth_from_store,
    score_dealer_microstructure,
)
from .global_stress_fx_matrix import (
    MAX_AGE_DAYS as FX_MAX_AGE,
    GLOBAL_STRESS_FX_FILE,
    load_global_stress_fx_snapshot,
    score_global_stress_fx,
    sync_global_stress_fx,
)
from .onchain_stablecoin_liquidity import (
    MAX_AGE_DAYS as ONCHAIN_MAX_AGE,
    ONCHAIN_STABLECOIN_FILE,
    load_onchain_stablecoin_snapshot,
    score_onchain_liquidity,
    sync_onchain_stablecoins,
)
from .usd_plumbing_telemetry import (
    MAX_AGE_DAYS as PLUMBING_MAX_AGE,
    USD_PLUMBING_FILE,
    load_usd_plumbing_snapshot,
    score_usd_plumbing,
    sync_usd_plumbing_telemetry,
)




# 8 項檢核中目前沒有任何同步來源的兩項；只有呼叫端明確提供才會有值
CHECKS_WITHOUT_SOURCE = ("move_collateral_vol", "yen_carry_unwind")
# 至少要有這麼多項實測值，才有資格說「平穩」
MIN_CHECKS_FOR_NORMAL = 5


def compute_snapshot_freshness(
    plumbing_snap: dict[str, Any] | None,
    fx_snap: dict[str, Any] | None,
    onchain_snap: dict[str, Any] | None,
    today: dt.date | None = None,
) -> dict[str, Any]:
    """逐區塊稽核新鮮度。不看頂層標籤：一個區塊更新，不代表其他區塊也是新的。"""
    ref_day = today or dt.date.today()
    per_source: dict[str, dict[str, Any]] = {}
    ages: list[int] = []
    for name, snap, max_age in (
        ("usd_plumbing", plumbing_snap, PLUMBING_MAX_AGE),
        ("global_stress_fx", fx_snap, FX_MAX_AGE),
        ("onchain_stablecoin", {"total": onchain_snap or {}}, {"total": ONCHAIN_MAX_AGE}),
    ):
        blocks = snap if isinstance(snap, dict) else {}
        cov = prov.coverage_of(blocks, max_age, today=ref_day)
        detail: dict[str, Any] = {}
        for k in max_age:
            blk = blocks.get(k)
            d = prov.observation_date(blk)
            is_builtin = isinstance(blk, dict) and str(blk.get("status") or "").startswith(prov.BASELINE)
            age = (ref_day - d).days if (d is not None and not is_builtin) else None
            if age is not None:
                ages.append(age)
            detail[k] = {"state": cov["states"][k], "date": d.isoformat() if d and not is_builtin else None, "age_days": age,
                         "missing_fields": (blk or {}).get("missing_fields") if isinstance(blk, dict) else None}
        per_source[name] = {"usable": cov["usable"], "total": cov["total"], "stale": cov["usable"] < cov["total"], "blocks": detail}
    return {
        "any_live": any(v["usable"] > 0 for v in per_source.values()),
        "max_age_days": max(ages) if ages else None,
        "stale_warning": any(v["stale"] for v in per_source.values()),
        "per_source": per_source,
    }


def build_falsification_triggers(
    plumbing_score: dict[str, Any],
    fx_score: dict[str, Any],
    onchain_score: dict[str, Any],
    micro_score: dict[str, Any],
) -> list[dict[str, Any]]:
    """建構可證偽狀態翻轉檢核清單（Objective Falsification Triggers）。"""
    att_map = {a["layer"]: a.get("metrics") or {} for a in (plumbing_score.get("attributions") or [])}
    l1 = att_map.get("L1_美元回購與央行清算管道", {})
    l2 = att_map.get("L2_美債抵押品品質與短期商票融資", {})
    l3 = att_map.get("L3_企業信用利差與風險溢價", {})
    l4 = att_map.get("L4_淨流動性6週動量與信用脈衝二階導數", {})

    sofr_iorb = prov.finite(l1.get("sofr_iorb_bps"))
    move = prov.finite(l2.get("move_index"))
    hy_oas = prov.finite(l3.get("hy_oas_bps"))
    chg_6w = prov.finite(l4.get("change_6w_pct"))
    ofr_fsi = prov.finite(fx_score.get("ofr_fsi_total"))
    yen_score = prov.finite((fx_score.get("yen_carry_pressure") or {}).get("unwind_pressure_score"))
    stbl_30d = prov.finite(onchain_score.get("change_30d_pct"))
    vix = prov.finite((micro_score.get("vix_context") or {}).get("vix_level"))
    above_50ma = prov.finite((micro_score.get("breadth_divergence") or {}).get("pct_above_50ma"))
    neg_gamma = micro_score.get("negative_gamma_active")

    def _hit(value: float | None, test: Any) -> bool | None:
        """缺資料回 None（未知），不是 False（未觸發）。"""
        return None if value is None else bool(test(value))

    def _show(value: float | None, nd: int) -> float | None:
        return None if value is None else round(value, nd)

    # 負 Gamma × (VIX>=20 或 50MA<35%)：任一條件已確定不成立就是 False；不確定才是 None
    second: bool | None
    if (vix is not None and vix >= 20.0) or (above_50ma is not None and above_50ma < 35.0):
        second = True
    else:
        second = False if (vix is not None and above_50ma is not None) else None
    if neg_gamma is False or second is False:
        gamma_hit: bool | None = False
    else:
        gamma_hit = True if (neg_gamma and second) else None

    rows = [
        {
            "id": "sofr_iorb_plumbing",
            "metric": "SOFR - IORB 隔夜清算利差",
            "current_value": _show(sofr_iorb, 2),
            "unit": "bps",
            "stress_threshold": ">= 10.0 bps",
            "stress_triggered": _hit(sofr_iorb, lambda v: v >= 10.0),
            "interpretation": "超過 +10 bps 代表銀行間回購管道邊際趨緊，超過 +30 bps 屬系統性清算異常。",
        },
        {
            "id": "move_collateral_vol",
            "metric": "美債波動率 MOVE（抵押品品質）",
            "current_value": _show(move, 2),
            "unit": "pts",
            "stress_threshold": ">= 120.0 pts",
            "stress_triggered": _hit(move, lambda v: v >= 120.0),
            "interpretation": "MOVE 升破 120 會壓縮美債作為回購抵押品的槓桿承載力。",
        },
        {
            "id": "hy_oas_credit",
            "metric": "美國高收益債信用利差（HY OAS）",
            "current_value": _show(hy_oas, 1),
            "unit": "bps",
            "stress_threshold": ">= 500.0 bps",
            "stress_triggered": _hit(hy_oas, lambda v: v >= 500.0),
            "interpretation": "突破 500 bps 代表企業融資成本與違約風險定價明顯惡化。",
        },
        {
            "id": "net_liq_6w_momentum",
            "metric": "美國淨流動性 6 週動量（WALCL-TGA-RRP）",
            "current_value": _show(chg_6w, 2),
            "unit": "%",
            "stress_threshold": "<= -1.5%",
            "stress_triggered": _hit(chg_6w, lambda v: v <= -1.5),
            "interpretation": "6 週淨流動性轉為顯著收縮通常領先風險資產估值壓縮。",
        },
        {
            "id": "ofr_fsi_systemic",
            "metric": "美國財政部 OFR 金融壓力指數（33變數PCA）",
            "current_value": _show(ofr_fsi, 3),
            "unit": "idx",
            "stress_threshold": ">= 2.5",
            "stress_triggered": _hit(ofr_fsi, lambda v: v >= 2.5),
            "interpretation": "0 為長期均值；突破 +2.5 代表跨市場系統性壓力同步升溫。",
        },
        {
            "id": "yen_carry_unwind",
            "metric": "日圓套利平倉壓力分數（美日利差×匯率回撤）",
            "current_value": _show(yen_score, 1),
            "unit": "score",
            "stress_threshold": ">= 60.0",
            "stress_triggered": _hit(yen_score, lambda v: v >= 60.0),
            "interpretation": "高分代表低息日圓融資部位面臨強制去槓桿與外資亞股提款風險。",
        },
        {
            "id": "stablecoin_30d_velocity",
            "metric": "鏈上美元穩定幣 30 日淨鑄造速度",
            "current_value": _show(stbl_30d, 2),
            "unit": "%",
            "stress_threshold": "<= -3.0%",
            "stress_triggered": _hit(stbl_30d, lambda v: v <= -3.0),
            "interpretation": "鏈上美元淨銷毀反映離岸高風險資金邊際撤離與雙重 Beta 壓縮。",
        },
        {
            "id": "dealer_gamma_and_breadth",
            "metric": "微結構負 Gamma 與 50MA 寬度共振",
            "current_value": (
                f"VIX {'無資料' if vix is None else round(vix, 1)} / "
                f"50MA寬度 {'無資料' if above_50ma is None else str(round(above_50ma, 1)) + '%'}"
            ),
            "unit": "state",
            "stress_threshold": "負Gamma 且 (VIX>=20 或 50MA<35%)",
            "stress_triggered": gamma_hit,
            "interpretation": "負 Gamma 疊加狹窄市場寬度會放大單日雙向跳空與機械流甩尾波動。",
        },
    ]
    for r in rows:
        r["available"] = r["stress_triggered"] is not None
        r["has_sync_source"] = r["id"] not in CHECKS_WITHOUT_SOURCE
    return rows


def score_monetary_microstructure_pillar(
    plumbing_snap: dict[str, Any] | None = None,
    fx_snap: dict[str, Any] | None = None,
    onchain_snap: dict[str, Any] | None = None,
    micro_inputs: dict[str, Any] | None = None,
    txo_gex_path: Path | None = None,
    *,
    today: dt.date | None = None,
) -> dict[str, Any]:
    """合成 Pillar 9：全球貨幣管道 × 跨國資金流 × 衍生品微結構狀態機。"""
    # 沒有傳入就讀本機快照（與 load_v15_monetary_microstructure_bundle 相同）；讀不到就是沒有資料
    plumbing_snap = plumbing_snap if isinstance(plumbing_snap, dict) else load_usd_plumbing_snapshot()
    fx_snap = fx_snap if isinstance(fx_snap, dict) else load_global_stress_fx_snapshot()
    onchain_snap = onchain_snap if isinstance(onchain_snap, dict) else load_onchain_stablecoin_snapshot()
    p_score = score_usd_plumbing(plumbing_snap, today=today)
    f_score = score_global_stress_fx(fx_snap, today=today)
    o_score = score_onchain_liquidity(onchain_snap, today=today)
    m_kwargs: dict[str, Any] = {"today": today}
    if txo_gex_path is not None:
        m_kwargs["txo_gex_path"] = txo_gex_path
    m_score = score_dealer_microstructure(micro_inputs, **m_kwargs)

    triggers = build_falsification_triggers(p_score, f_score, o_score, m_score)
    available_count = sum(1 for t in triggers if t["available"])
    triggered_count = sum(1 for t in triggers if t["stress_triggered"])

    # 計算跨層綜合波動率放大乘數（供 v14 HAR-RV 區間參考，不做方向承諾）
    vol_multiplier = 1.0
    if p_score["plumbing_regime"] == "SYSTEMIC_DRY_UP":
        vol_multiplier += 0.45
    elif p_score["plumbing_regime"] == "PLUMBING_STRESS":
        vol_multiplier += 0.25
    elif p_score["plumbing_regime"] == "TIGHTENING":
        vol_multiplier += 0.10

    if m_score["negative_gamma_active"]:
        vol_multiplier += 0.18
    if (f_score.get("yen_carry_pressure") or {}).get("state") == "HIGH_UNWIND_RISK":
        vol_multiplier += 0.15

    vol_multiplier = round(min(2.0, vol_multiplier), 2)

    # 匯總 Pillar 9 log-odds 增量（嚴格限制於 [-0.75, +0.30]，避免壓過基本面與財報證據）
    raw_delta = (
        float(p_score["log_odds_delta"])
        + float(f_score["log_odds_delta"])
        + float(o_score["log_odds_delta"])
        + float(m_score["log_odds_delta"])
    )
    pillar_delta = round(max(-0.75, min(0.30, raw_delta)), 4)

    if triggered_count >= 5 or p_score["plumbing_regime"] == "SYSTEMIC_DRY_UP":
        systemic_state = "SYSTEMIC_DRY_UP"
        systemic_state_zh = "系統性流動性與微結構高度警戒"
    elif triggered_count >= 3 or p_score["plumbing_regime"] == "PLUMBING_STRESS":
        systemic_state = "PLUMBING_STRESS"
        systemic_state_zh = "跨市場資金管道壓力升溫"
    elif triggered_count >= 1 or p_score["plumbing_regime"] == "TIGHTENING":
        systemic_state = "TIGHTENING"
        systemic_state_zh = "邊際流動性趨緊／局部結構分化"
    elif available_count >= MIN_CHECKS_FOR_NORMAL and p_score["data_available"]:
        systemic_state = "NORMAL"
        systemic_state_zh = "全球貨幣管道與微結構平穩"
    else:
        systemic_state = "INSUFFICIENT_DATA"
        systemic_state_zh = f"可用資料不足（{available_count}/{len(triggers)} 項），無法判定是否平穩"
    if available_count < MIN_CHECKS_FOR_NORMAL:
        # 覆蓋不足時，已量到的壓力照扣，但不給任何加分
        pillar_delta = min(0.0, pillar_delta)

    summary = (
        f"{systemic_state_zh}（{available_count}/{len(triggers)} 項有實測值，其中觸發 {triggered_count} 項壓力條件；"
        f"美元管道={p_score['plumbing_regime_zh']}、OFR FSI={f_score['ofr_fsi_total']}、"
        f"日圓套利={f_score['yen_carry_pressure']['state']}、微結構={m_score['microstructure_regime_zh']}）"
    )

    return {
        "schema_version": "u6_regime_falsification_v15",
        "pillar": "9. 全球貨幣管道與衍生品微結構狀態機",
        "delta": pillar_delta,
        "systemic_state": systemic_state,
        "systemic_state_zh": systemic_state_zh,
        "triggered_stress_count": triggered_count,
        "available_checks": available_count,
        "total_falsification_checks": len(triggers),
        "data_available": systemic_state != "INSUFFICIENT_DATA",
        "volatility_band_multiplier": vol_multiplier,
        "direction_prediction_prohibited": True,
        "summary": summary,
        "freshness": compute_snapshot_freshness(plumbing_snap, fx_snap, onchain_snap, today=today),
        "falsification_triggers": triggers,
        "components": {
            "usd_plumbing": p_score,
            "global_stress_fx": f_score,
            "onchain_stablecoin": o_score,
            "dealer_microstructure": m_score,
        },
    }


def _build_live_micro_inputs(base: Path, store: Any = None, today: dt.date | None = None) -> dict[str, Any]:
    """跨層自動串接既有的 global_macro_snapshot（VIX）與 market.db 真實台股寬度。"""
    micro_in: dict[str, Any] = {}
    macro_p = base / "global_macro_snapshot.json"
    if macro_p.exists():
        try:
            mdata = json.loads(macro_p.read_text(encoding="utf-8"))
            # 只採有自己觀測日且未過期的 VIX；舊格式快照可能混有內建值，不採用
            vix_v = prov.field_value(mdata, "vix", max_age_days=10, today=today)
            if vix_v is not None and vix_v > 0:
                micro_in["vix_level"] = vix_v
        except Exception:
            pass
    live_breadth = compute_tw_market_breadth_from_store(store)
    if isinstance(live_breadth, dict):
        micro_in["breadth"] = live_breadth
        micro_in["as_of_date"] = live_breadth["as_of_date"]
    return micro_in


def load_v15_monetary_microstructure_bundle(
    data_dir: Path | None = None,
    store: Any = None,
    *,
    today: dt.date | None = None,
) -> dict[str, Any]:
    """讀取本機已同步之 v15 四模組快照（並自動跨層串接 VIX 與 market.db 真實寬度）並回傳狀態機評估。"""
    base = data_dir or USD_PLUMBING_FILE.parent
    p_snap = load_usd_plumbing_snapshot(base / USD_PLUMBING_FILE.name)
    f_snap = load_global_stress_fx_snapshot(base / GLOBAL_STRESS_FX_FILE.name)
    o_snap = load_onchain_stablecoin_snapshot(base / ONCHAIN_STABLECOIN_FILE.name)
    micro_in = _build_live_micro_inputs(base, store=store, today=today)
    _txo_p = base / "txo_gex_latest.json"  # 載入端會同時檢查同資料夾的其他 GEX 快照，取日期較新者
    pillar9 = score_monetary_microstructure_pillar(p_snap, f_snap, o_snap, micro_in or None, txo_gex_path=_txo_p, today=today)
    return {
        "schema_version": "u6_monetary_plumbing_bundle_v15",
        "snapshots": {
            "usd_plumbing": p_snap,
            "global_stress_fx": f_snap,
            "onchain_stablecoin": o_snap,
            "dealer_microstructure": micro_in or None,
            "txo_gex_path": str(_txo_p),
        },
        "pillar_9": pillar9,
    }


def sync_v15_monetary_microstructure_bundle(
    data_dir: Path | None = None,
    timeout: float = 8.0,
    store: Any = None,
) -> dict[str, Any]:
    """逐一故障隔離同步 v15 全套官方免金鑰資料源並重算狀態機。"""
    base = data_dir or USD_PLUMBING_FILE.parent
    p_snap = sync_usd_plumbing_telemetry(out_path=base / USD_PLUMBING_FILE.name, timeout=timeout)
    f_snap = sync_global_stress_fx(out_path=base / GLOBAL_STRESS_FX_FILE.name, timeout=timeout)
    o_snap = sync_onchain_stablecoins(out_path=base / ONCHAIN_STABLECOIN_FILE.name, timeout=timeout)
    gex_error: str | None = None
    try:
        from .dealer_microstructure_engine import fetch_taifex_txo_gex_live
        _spot_h = None
        if store is not None and hasattr(store, "db"):
            _tr = store.db.execute("SELECT close FROM taiex WHERE close > 0 ORDER BY date DESC LIMIT 1").fetchone()
            if _tr and _tr[0]:
                _spot_h = float(_tr[0])
        _iv_h = 0.18
        _m_in_pre = _build_live_micro_inputs(base, store=None)
        if isinstance(_m_in_pre.get("vix_level"), (int, float)) and _m_in_pre["vix_level"] > 0:
            _iv_h = max(0.08, min(0.80, float(_m_in_pre["vix_level"]) / 100.0))
        _gex_live = fetch_taifex_txo_gex_live(spot_hint=_spot_h, iv_annual=_iv_h, timeout=max(8, int(timeout)))
        if _gex_live:
            # 寫自己的檔，不覆寫 options_gex 的 txo_gex_latest.json
            prov.atomic_write_json(base / OPENAPI_GEX_FILENAME, _gex_live)
        else:
            gex_error = "期交所選擇權資料抓取或解析失敗"
    except Exception as exc:
        gex_error = str(exc)
    micro_in = _build_live_micro_inputs(base, store=store)
    _txo_p = base / "txo_gex_latest.json"  # 載入端會同時檢查同資料夾的其他 GEX 快照，取日期較新者
    pillar9 = score_monetary_microstructure_pillar(p_snap, f_snap, o_snap, micro_in or None, txo_gex_path=_txo_p)
    return {
        "schema_version": "u6_monetary_plumbing_bundle_v15",
        "snapshots": {
            "usd_plumbing": p_snap,
            "global_stress_fx": f_snap,
            "onchain_stablecoin": o_snap,
            "dealer_microstructure": micro_in or None,
            "txo_gex_path": str(_txo_p),
        },
        "txo_gex_error": gex_error,
        "pillar_9": pillar9,
    }
