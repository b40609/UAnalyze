"""UAnalyze 6.0 v20：白話決策翻譯層 × 學術論文附註解雙層簡報引擎（Executive Plain-Language Brief）。

設計原則（對應產品框架定案）：
1. 雙層輸出（1.C）：
   - 預設「白話決策版」：一眼看懂便宜或貴、市場怕什麼、三種劇本價位帶、看錯的三條紅線。
   - 選配「學術論文版（附黑話註解）」：完整保留九大支柱、HAR-RV 波動率錐、ACI 覆蓋區間、雙軌 FCF 與美元管道運算，並對每一個論文級術語自動附加白話註解。
2. 三種合規立場並存（2.A + 2.B + 2.C）：
   - (A) 四維紅黃綠燈（估值／獲利／風險／大盤資金）＋ 下檔／現價／正常／樂觀 賠率對稱條
   - (B) 風格適配卡（If-Then：領息防守／價值修復／成長動能／短線波段）
   - (C) 可拆解 0–100 綜合評分（附四維權重與加減分公式，零黑箱）
3. 總經雙軌結合（3.A + 3.B）：
   - (A) 頂部固定「今日資金天氣條」（晴朗／微震／警戒／風暴）
   - (B) 個股專屬「總經傳導翻譯」（只挑真的會打到這支股票的 1–3 條路徑翻成人話）
4. 資料誠實度（4.A）：
   - 頂部「資料完整度進度條（0–100%）」明確列出已涵蓋與缺席資料源、對判斷的影響與補齊方式。

嚴格遵守台灣合規：零買賣推介禁語，100% 確定性純 Python 運算。
"""
from __future__ import annotations

from typing import Any

DISCLAIMER = (
    "免責聲明：本白話決策簡報、四維燈號、風格適配、綜合分數與劇本價位對照皆為客觀財務與機率統計推演，"
    "僅供研究與風險管理參考，不構成任何個別有價證券之買賣推介或價格保證。"
)

# 1.C 論文級黑話白話註解詞典（供 Markdown 附註與網頁工作台 tooltip / inline badge 共用）
JARGON_GLOSSARY: dict[str, dict[str, str]] = {
    "HAR-RV": {
        "term": "HAR-RV 波動率錐",
        "plain": "結合近 5 日、20 日、60 日歷史震盪幅度推估未來一個月的股價波動範圍（只估「會晃多大」，不猜漲跌方向）。",
    },
    "ACI": {
        "term": "ACI 覆蓋區間（Adaptive Conformal Inference）",
        "plain": "把模型過去猜錯的誤差算進去，畫出 85% 信心水準的機率上下界，避免模型過度自信。",
    },
    "Z-score": {
        "term": "去季節性驚喜 Z-score",
        "plain": "扣掉淡旺季（例如夏天飲料旺季、農曆年）後，最新單月營收比正常水準強或弱幾個標準差；> +1.5 代表顯著超預期。",
    },
    "ROIC 校準 FCF": {
        "term": "ROIC 再投資校準雙軌 DCF",
        "plain": "把「帳面賺的 EPS」扣掉公司為了成長必須砸錢蓋廠／買設備的比例（g ÷ ROIC），算出真正能進股東口袋的自由現金流折現值。",
    },
    "SOFR-IORB": {
        "term": "SOFR - IORB 隔夜清算利差",
        "plain": "銀行彼此隔夜借美元的利率減去聯準會存款利率；超過 +10 bps 代表銀行間美元開始變緊，超過 +30 bps 屬流動性異常。",
    },
    "MOVE": {
        "term": "MOVE 美債波動率指數",
        "plain": "債市的恐慌指數。美債是全球金融機構借錢的抵押品，MOVE 衝破 120 代表抵押品不穩、容易逼出強制降槓桿。",
    },
    "HY OAS": {
        "term": "高收益債信用利差（HY OAS）",
        "plain": "體質較弱企業發債比美國公債多付的利息；飆破 500 bps 代表市場開始擔心企業違約與融資緊縮。",
    },
    "OFR FSI": {
        "term": "美國財政部 OFR 金融壓力指數",
        "plain": "彙整全球 33 項股債匯與資金指標的綜合壓力計；0 是長期平均，負數代表平穩，突破 +2.5 代表系統性風暴升溫。",
    },
    "日圓套利平倉": {
        "term": "日圓套利平倉壓力分數",
        "plain": "衡量借低息日圓去買海外資產的資金是否被迫急撤（美日利差 × 日圓急升幅度）；高分時常伴隨外資提款亞股。",
    },
    "Net GEX": {
        "term": "TXO 造市商淨 Gamma（Net GEX）",
        "plain": "選擇權造市商的避險方向；正值代表造市商會高賣低買「幫大盤減震」，負值代表會追漲殺跌「放大單日急漲急殺」。",
    },
    "F-Score": {
        "term": "Piotroski F-Score（財報體質分）",
        "plain": "從獲利、負債下降、毛利改善、不稀釋股本等 7 項指標打分，分數越高代表公司財務體質越健康。",
    },
    "董監設質比": {
        "term": "董監高設質風險",
        "plain": "公司董事或大股東把股票拿去銀行抵押借錢的比例；單人超過 50% 時，若股價大跌容易引發補繳或賣壓。",
    },
}


def _sf(v: Any, default: float | None = None) -> float | None:
    try:
        if v is None or isinstance(v, bool):
            return default
        x = float(v)
        if x != x:  # NaN
            return default
        return x
    except Exception:
        return default


_FIN_SECTOR_TYPES = frozenset({"bank", "fh", "ins", "sec", "financial", "insurance"})
_FIN_INDUSTRY_KW = ("金融", "保險", "銀行", "金控", "證券")


def _is_financial_sector(sector_type: str | None = None, industry: str | None = None) -> bool:
    st = str(sector_type or "").strip().lower()
    if st in _FIN_SECTOR_TYPES:
        return True
    ind = str(industry or "").strip()
    return any(kw in ind for kw in _FIN_INDUSTRY_KW)


def _quarter_from_date(dt_str: Any) -> int:
    s = str(dt_str or "").strip().upper()
    if not s:
        return 4
    if "Q1" in s or s.endswith("-03-31") or s.endswith("-03") or (len(s) == 6 and s.endswith("03")):
        return 1
    if "Q2" in s or s.endswith("-06-30") or s.endswith("-06") or (len(s) == 6 and s.endswith("06")):
        return 2
    if "Q3" in s or s.endswith("-09-30") or s.endswith("-09") or (len(s) == 6 and s.endswith("09")):
        return 3
    return 4


def _annualize_ytd_roe(net_parent_ytd: Any, equity_parent: Any, fin_date: Any) -> float | None:
    ni = _sf(net_parent_ytd)
    eq = _sf(equity_parent)
    if ni is None or eq is None or eq <= 0:
        return None
    q = _quarter_from_date(fin_date)
    return round((ni / eq) * (4.0 / float(q)) * 100.0, 1)


def _extract_pledge_pct_from_text(text: str) -> float | None:
    import re
    if not text or "設質" not in text:
        return None
    m = re.search(r"設質[^0-9]{0,12}(\d+(?:\.\d+)?)\s*%", text)
    if not m:
        m = re.search(r"(\d+(?:\.\d+)?)\s*%", text)
    return _sf(m.group(1)) if m else None


def _build_market_weather_bar(p9: dict[str, Any], macro: dict[str, Any]) -> dict[str, Any]:
    """3.A 頂部固定「今日資金天氣條」。"""
    state = str(p9.get("systemic_state") or "NORMAL").upper()
    trig = int(p9.get("triggered_stress_count") or 0)
    total = int(p9.get("total_falsification_checks") or 8)
    vol_mult = _sf(p9.get("volatility_band_multiplier"), 1.0) or 1.0
    us10y = _sf((macro.get("signals") or {}).get("us10y"))

    if state in ("SYSTEMIC_DRY_UP", "CRISIS", "SEVERE_STRESS") or trig >= 3:
        return {
            "state": "STORM",
            "emoji": "🔴",
            "label": "資金風暴",
            "headline": f"今日資金天氣：風暴警戒 🔴（觸發 {trig}/{total} 項全球壓力紅線，波動放大 {vol_mult:.2f}x）",
            "subline": "全球美元清算或跨市場風險顯著升溫，個股再便宜也容易受大盤去槓桿拖累，宜把風控放第一順位。",
            "triggered_count": trig,
            "total_checks": total,
        }
    if state in ("PLUMBING_STRESS", "TIGHTENING", "ELEVATED_STRESS", "STRESS", "WATCH") or trig >= 1:
        return {
            "state": "CAUTION",
            "emoji": "🟠",
            "label": "資金偏緊",
            "headline": f"今日資金天氣：偏緊微震 🟠（觸發 {trig}/{total} 項壓力紅線，波動放大 {vol_mult:.2f}x）",
            "subline": "全球流動性出現局部壓力，高本益比與高負債股波動會加大，需留意事件視窗震盪。",
            "triggered_count": trig,
            "total_checks": total,
        }
    rate_note = f"美債 10Y 殖利率 {us10y:.2f}% 偏高（壓抑高估值倍數），但" if (us10y and us10y >= 4.5) else ""
    return {
        "state": "CLEAR",
        "emoji": "🟢",
        "label": "晴朗平穩",
        "headline": f"今日資金天氣：晴朗平穩 🟢（觸發 {trig}/{total} 項全球壓力紅線）",
        "subline": f"{rate_note}美元清算管道、金融壓力與日圓套利皆在安全區，沒有系統性流動性風暴，可專注看個股本身基本面。",
        "triggered_count": trig,
        "total_checks": total,
    }


def _build_stock_macro_transmission(
    *,
    fm: dict[str, Any],
    val: dict[str, Any],
    macro: dict[str, Any],
    p9: dict[str, Any],
    sector_type: str,
    industry: str | None = None,
) -> list[dict[str, str]]:
    """3.B 個股專屬「總經傳導翻譯」：只挑真的會打到這支股票的 1–3 條路徑。"""
    links: list[dict[str, str]] = []
    sigs = macro.get("signals") or {}
    us10y = _sf(sigs.get("us10y"))
    dxy = _sf(sigs.get("dxy_broad"))
    usdjpy = _sf(sigs.get("usdjpy"))
    debt_ratio = _sf(fm.get("debt_ratio_pct"))
    pe = _sf(val.get("pe"))
    pb = _sf(val.get("pb"))
    yld = _sf(val.get("yield"))

    is_fin = _is_financial_sector(sector_type, industry)
    # 路徑 1：高利率 × 資本結構（金融保險業豁免一般製造業負債比邏輯，改看利差與債券評價）
    if us10y is not None and us10y >= 4.2:
        if is_fin:
            links.append({
                "channel": "高利率 × 金融業利差與債券部位",
                "impact": "中性雙面（銀行利差受惠、壽險須盯債券評價）",
                "plain_text": (
                    f"美債 10Y 殖利率達 {us10y:.2f}%；金融保險業結構性負債比本就偏高（不適用一般製造業負債警戒），"
                    "重點在於放款淨利差是否受惠，以及海外債券部位的未實現損益與匯兌避險成本。"
                ),
            })
        elif debt_ratio is not None and debt_ratio >= 50.0:
            links.append({
                "channel": "高利率 × 企業負債",
                "impact": "偏負面（需盯緊）",
                "plain_text": (
                    f"目前美債 10Y 殖利率高達 {us10y:.2f}%，而這家公司負債比約 {debt_ratio:.1f}%；"
                    "高利率會墊高海外借貸與再融資成本，市場因此不願在負債降下來前給高本益比。"
                ),
            })

    # 路徑 2：高利率 × 估值久期（低 PE + 高殖利率 = 抗跌；高 PE = 折現殺傷）
    if us10y is not None and us10y >= 4.2 and pe is not None:
        if pe >= 25.0:
            links.append({
                "channel": "高利率 × 高本益比折現",
                "impact": "偏負面（估值敏感）",
                "plain_text": (
                    f"目前本益比 {pe:.1f} 倍偏高，在高利率（{us10y:.2f}%）環境下，市場對未來獲利的折現折扣很重，"
                    "只要單季成長稍慢就容易引發估值下修。"
                ),
            })
        elif pe <= 13.5 and (yld is not None and yld >= 4.0):
            links.append({
                "channel": "低本益比＋高殖利率抗利率緩衝",
                "impact": "偏正面（下檔保護）",
                "plain_text": (
                    f"雖然美債利率偏高（{us10y:.2f}%），但這家公司本益比僅 {pe:.1f} 倍、現金殖利率達 {yld:.2f}%，"
                    "屬於「現在就在賺現金」的低久期資產，受利率衝擊遠小於高本益比科技股。"
                ),
            })

    # 路徑 3：強勢美元 / 匯率傳導
    if dxy is not None and dxy >= 105.0:
        if sector_type in ("semiconductor", "tech_hardware", "electronics"):
            links.append({
                "channel": "強勢美元 × 外銷匯兌",
                "impact": "中性偏多（營收匯兌順風，但防外資提款）",
                "plain_text": f"美元指數偏強（{dxy:.1f}），對美元計價外銷廠有利於毛利與匯兌收益，但同時會收緊外資買盤。",
            })
        else:
            links.append({
                "channel": "強勢美元 × 新興市場匯率與外資動能",
                "impact": "中性微壓",
                "plain_text": f"美元偏強（{dxy:.1f}）使外資對台股傳產／中型股買盤較保守，且海外新興市場營收換算回台幣時須留意匯率波動。",
            })

    # 路徑 4：微結構機械視窗或壓力紅線（只有真的觸發才提）
    dm = (p9.get("components") or {}).get("dealer_microstructure") or {}
    mw = dm.get("mechanical_window") or {}
    if mw.get("mechanical_window_active"):
        flags = ", ".join(mw.get("active_flags") or [])
        links.append({
            "channel": "衍生品機械調倉視窗",
            "impact": "短期雜訊（非基本面）",
            "plain_text": f"近期適逢衍生品結算／機械流視窗（{flags}），大盤尾盤與指數股可能出現非基本面的短期甩尾，無須過度解讀單日震盪。",
        })

    if not links:
        links.append({
            "channel": "總經與個股關聯度低",
            "impact": "中性",
            "plain_text": "目前全球資金與利率環境對這家公司的直接衝擊有限，股價主導權完全回到公司自身的營收與毛利表現。",
        })
    return links[:3]


def _build_forward_eps_proxy(
    *,
    fm: dict[str, Any],
    val: dict[str, Any],
    forecast_data: dict[str, Any],
    store: Any,
    code: str,
) -> dict[str, Any]:
    """免登入量化前瞻獲利推估：用本機已公告月營收 ＋ TSFM 預測月營收 × 歷史淨利率推算前瞻 EPS。"""
    ttm_eps = _sf(fm.get("ttm_eps"))
    ttm_rev = _sf(fm.get("ttm_rev"))
    rev_s = ((forecast_data.get("tsfm_volatility_seasonality") or {}).get("revenue_seasonality") or {})
    fcs = rev_s.get("forecasts") or []
    if not ttm_eps or ttm_eps <= 0 or not ttm_rev or ttm_rev <= 0 or not fcs:
        return {"available": False}

    # 用 TSFM 未來 3 個月 P50 營收加總，對比近四季單季平均營收，推估下季 EPS 動能
    next_3m_rev = sum(_sf(x.get("p50"), 0.0) or 0.0 for x in fcs[:3])
    avg_q_rev = ttm_rev / 4.0
    if next_3m_rev <= 0 or avg_q_rev <= 0:
        return {"available": False}

    rev_scale = next_3m_rev / avg_q_rev
    est_next_q_eps = round((ttm_eps / 4.0) * rev_scale, 2)
    # 推算前瞻 12M EPS：採 75% 歷史基底 ＋ 25% 下季營收縮放權重，並限制在 [0.75x, 1.30x] 防止單季極端值扭曲
    fwd_12m_eps = round(ttm_eps * max(0.75, min(1.30, 0.75 + 0.25 * rev_scale)), 2)
    pe_now = _sf(val.get("pe"))
    price_est = round(ttm_eps * pe_now, 2) if (pe_now and pe_now > 0) else None
    fwd_pe = round(price_est / fwd_12m_eps, 2) if (price_est and fwd_12m_eps > 0) else None
    return {
        "available": True,
        "source": "免登入量化前瞻推估（TSFM 月營收 × 歷史淨利率）",
        "next_3m_rev_p50_bn": round(next_3m_rev / 1e6, 2),
        "est_next_q_eps": est_next_q_eps,
        "forward_12m_eps": fwd_12m_eps,
        "forward_pe": fwd_pe,
    }


def _build_data_completeness(
    *,
    store: Any,
    code: str,
    fm: dict[str, Any],
    val: dict[str, Any],
    rv: dict[str, Any],
    forecast_data: dict[str, Any],
    p9: dict[str, Any],
    forward_proxy: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """4.A 頂部「資料完整度進度條（Data Completeness Bar）」。"""
    ev_g = str(forecast_data.get("evidence_grade") or "")
    has_paid_cons = bool(ev_g and not ev_g.startswith("C") and not ev_g.startswith("D"))
    has_free_fwd = bool((forward_proxy or {}).get("available"))
    pe_ok = (_sf(val.get("pe")) or 0.0) > 0.0
    pb_ok = (_sf(val.get("pb")) or 0.0) > 0.0
    checks = [
        ("季報財報（MOPS）", bool(fm.get("fin_quarter")), 20),
        ("月營收與季節性", bool(rv.get("rev_month")), 15),
        ("日K股價與波動率", bool(((forecast_data.get("tsfm_volatility_seasonality") or {}).get("realized_volatility") or {}).get("ok")), 15),
        ("交易所估值（PE/PB/殖利率）", bool(pe_ok and pb_ok), 15),
        ("籌碼與董監設質", bool(any("設質" in str(a.get("detail") or "") or "籌碼" in str(a.get("pillar") or "") for a in (forecast_data.get("factor_attribution") or []))), 10),
        ("前瞻獲利推估（免費量化／法人共識）", bool(has_paid_cons or has_free_fwd), 10),
        ("即時全球總經／美元管道（非 baseline）", bool((p9.get("freshness") or {}).get("any_live")), 15),
    ]
    covered = [name for name, ok, _ in checks if ok]
    missing = [name for name, ok, _ in checks if not ok]
    score = sum(w for _, ok, w in checks if ok)

    impact_parts: list[str] = []
    if not has_paid_cons and has_free_fwd:
        impact_parts.append("已啟用免費量化前瞻推估替代法人共識（登入優分析可再升級法人共識）")
    elif "前瞻獲利推估（免費量化／法人共識）" in missing:
        impact_parts.append("缺前瞻預估，僅依歷史財報推算")
    if "即時全球總經／美元管道（非 baseline）" in missing:
        impact_parts.append("全球貨幣管道目前使用內建基準快照，建議執行同步取得當日官方數據")
    if "日K股價與波動率" in missing:
        impact_parts.append("缺足夠日收盤價，波動率區間暫停估算")

    return {
        "score_pct": int(score),
        "covered_count": len(covered),
        "total_sources": len(checks),
        "covered": covered,
        "missing": missing,
        "impact_note": "；".join(impact_parts) if impact_parts else "所有核心財報、報價、籌碼與即時總經資料均已齊全。",
        "sync_hint": "可於工作台點擊「同步 v15 官方數據」更新全球總經快照；法人共識需本機登入 UAnalyze 同步。" if missing else "資料皆為最新狀態。",
    }


def _build_four_lights_and_score(
    *,
    fm: dict[str, Any],
    val: dict[str, Any],
    rv: dict[str, Any],
    valuation_data: dict[str, Any] | None,
    forecast_data: dict[str, Any],
    p9: dict[str, Any],
    sector_type: str = "general",
    industry: str | None = None,
    store: Any = None,
    code: str = "",
) -> tuple[list[dict[str, Any]], dict[str, Any], list[str]]:
    """2.A 四維紅黃綠燈 ＋ 2.C 可拆解 0–100 綜合評分 ＋ 市場在怕什麼（最多 3 點）。"""
    pe = _sf(val.get("pe"))
    pb = _sf(val.get("pb"))
    yld = _sf(val.get("yield"))
    roe = _sf(fm.get("roe_ttm_pct"))
    gm_q = _sf(fm.get("gross_margin_q"))
    gm_yoy = _sf(fm.get("gm_yoy_pp"))
    gm_qoq = _sf(fm.get("gm_qoq_pp"))
    om_q = _sf(fm.get("op_margin_q"))
    debt = _sf(fm.get("debt_ratio_pct"))
    f_score = _sf(fm.get("f_score"))
    rev_yoy = _sf(rv.get("yoy"))
    cum_yoy = _sf(rv.get("cum_yoy"))

    rev_dcf = (valuation_data or {}).get("reverse_dcf") or {}
    implied_g1 = _sf(rev_dcf.get("implied_g1_base_pct"))
    dual = ((valuation_data or {}).get("simulation") or {}).get("dual_track_dcf") or {}
    fcf_val = _sf(dual.get("fcf_calibrated_value"))
    price = _sf((valuation_data or {}).get("price"))

    # --- 1. 估值維度 (30%) ---
    v_score = 55.0
    v_notes: list[str] = []
    if pe is not None:
        if pe < 0.0:
            v_score -= 18.0
            v_notes.append(f"本益比為負（{pe:.1f} 倍，近四季虧損）")
        elif pe == 0.0:
            v_score -= 12.0
            v_notes.append("本益比為 0（無有效獲利估值）")
        elif pe <= 12.0:
            v_score += 22.0
            v_notes.append(f"本益比 {pe:.1f} 倍偏低")
        elif pe <= 16.0:
            v_score += 10.0
            v_notes.append(f"本益比 {pe:.1f} 倍合理")
        elif pe < 25.0:
            v_score -= 4.0
            v_notes.append(f"本益比 {pe:.1f} 倍中性偏高")
        else:
            v_score -= 20.0
            v_notes.append(f"本益比 {pe:.1f} 倍偏貴")
    if yld is not None and yld >= 4.0:
        v_score += 10.0
        v_notes.append(f"殖利率 {yld:.2f}% 有下檔緩衝")
    if implied_g1 is not None:
        if implied_g1 <= 2.0:
            v_score += 12.0
            v_notes.append(f"股價隱含 5 年成長僅 {implied_g1:+.1f}%（市場預期極低）")
        elif implied_g1 >= 18.0:
            v_score -= 15.0
            v_notes.append(f"股價已提前反映 {implied_g1:+.1f}% 高成長")
    v_score = max(0.0, min(100.0, round(v_score, 1)))
    if v_score >= 70:
        v_light = ("green", "🟢", "偏便宜")
    elif v_score >= 45:
        v_light = ("yellow", "🟡", "中性合理")
    else:
        v_light = ("red", "🔴", "偏貴／透支")

    # --- 2. 獲利與動能維度 (30%) ---
    e_score = 55.0
    e_notes: list[str] = []
    if roe is not None:
        if roe >= 15.0:
            e_score += 15.0
            e_notes.append(f"ROE {roe:.1f}% 賺錢效率優異")
        elif roe >= 10.0:
            e_score += 6.0
            e_notes.append(f"ROE {roe:.1f}% 穩健")
        elif roe < 5.0:
            e_score -= 15.0
            e_notes.append(f"ROE 僅 {roe:.1f}% 偏低")
    if fm.get("three_margins_up_yoy"):
        e_score += 12.0
        e_notes.append("毛利率／營益率／淨利率較去年同期三率三升")
    elif gm_yoy is not None and gm_yoy < -1.5:
        e_score -= 12.0
        e_notes.append(f"毛利率年減 {gm_yoy:.1f} 個百分點")
    if rev_yoy is not None:
        if rev_yoy >= 15.0:
            e_score += 12.0
            e_notes.append(f"最新單月營收年增 {rev_yoy:+.1f}%")
        elif rev_yoy <= -10.0:
            e_score -= 14.0
            e_notes.append(f"最新單月營收年減 {rev_yoy:+.1f}%")
    if f_score is not None and f_score >= 5:
        e_score += 6.0
        e_notes.append(f"財報體質 F-Score {int(f_score)}/7")
    e_score = max(0.0, min(100.0, round(e_score, 1)))
    if e_score >= 70:
        e_light = ("green", "🟢", "獲利轉強")
    elif e_score >= 45:
        e_light = ("yellow", "🟡", "持平整理")
    else:
        e_light = ("red", "🔴", "動能轉弱")

    # --- 3. 籌碼與財務風險維度 (25%，分數越高代表越安全) ---
    is_fin = _is_financial_sector(sector_type, industry)
    r_score = 78.0
    r_notes: list[str] = []
    fears: list[str] = []
    if debt is not None and debt >= 55.0 and not is_fin:
        pen = 16.0 if debt < 65.0 else 28.0
        r_score -= pen
        r_notes.append(f"負債比 {debt:.1f}% 偏高")
        fears.append(f"借錢擴張與利息負擔：負債比達 {debt:.1f}%，在高利率環境下，市場擔心折舊與利息侵蝕獲利。")
    elif is_fin and debt is not None:
        r_notes.append(f"金融保險業（負債比 {debt:.1f}% 屬行業常態，已豁免製造業門檻）")

    # 檢查董監設質：優先讀本機 insider_pledge 結構化數值，其次從文字精確解析百分比（>= 50% 才扣分）
    max_pledge_val: float | None = None
    if store is not None and getattr(store, "db", None) is not None and code:
        try:
            _pr = store.db.execute(
                "SELECT MAX(max_pledge_pct) FROM insider_pledge WHERE code = ? AND ym = (SELECT MAX(ym) FROM insider_pledge WHERE code = ?)",
                (str(code), str(code)),
            ).fetchone()
            if _pr and _pr[0] is not None:
                max_pledge_val = _sf(_pr[0])
        except Exception:
            max_pledge_val = None
    p5_detail = ""
    for attr in forecast_data.get("factor_attribution") or []:
        if "設質" in str(attr.get("detail") or "") or "5." in str(attr.get("pillar") or ""):
            p5_detail = str(attr.get("detail") or "")
            break
    if max_pledge_val is None and p5_detail:
        max_pledge_val = _extract_pledge_pct_from_text(p5_detail)
    if max_pledge_val is not None and max_pledge_val >= 50.0:
        r_score -= 18.0
        r_notes.append(f"單一董事設質偏高（{max_pledge_val:.1f}%）")
        fears.append(f"大股東籌碼隱憂：董監最高設質達 {max_pledge_val:.1f}%（>= 50%），若股價回檔易衍生潛在補繳或籌碼壓力。")
    if gm_qoq is not None and gm_qoq <= -2.0:
        r_score -= 6.0
        r_notes.append(f"最新單季毛利季減 {gm_qoq:.1f}pp")
        fears.append(f"毛利季節波動與新廠爬坡：最新單季毛利率季減 {abs(gm_qoq):.1f} 個百分點（{gm_q:.1f}%），市場還在驗證淡季毛利能否守穩。")
    if fm.get("non_op_trap"):
        r_score -= 15.0
        r_notes.append("業外獲利佔比偏高")
        fears.append("獲利含金量疑慮：近四季業外收益佔比較高，本業獲利純度需持續檢驗。")
    if not r_notes:
        r_notes.append("負債與籌碼未見顯著紅燈")
    if not fears:
        fears.append("目前財報與籌碼面未出現重大警訊，主要觀察後續營收是否延續成長斜率。")
    r_score = max(0.0, min(100.0, round(r_score, 1)))
    if r_score >= 70:
        r_light = ("green", "🟢", "風險可控")
    elif r_score >= 45:
        r_light = ("yellow", "🟡", "留意負債／籌碼")
    else:
        r_light = ("red", "🔴", "風險偏高")

    # --- 4. 大盤資金環境維度 (15%) ---
    trig = int(p9.get("triggered_stress_count") or 0)
    m_score = max(15.0, min(95.0, 82.0 - trig * 18.0))
    if trig == 0:
        m_light = ("green", "🟢", "資金平穩")
        m_note = "全球美元管道、金融壓力與台股寬度皆在安全區（觸發 0/8 紅線）。"
    elif trig <= 2:
        m_light = ("yellow", "🟡", "局部緊縮")
        m_note = f"全球貨幣與微結構觸發 {trig}/8 項壓力警戒，大盤波動略放大。"
    else:
        m_light = ("red", "🔴", "系統風暴")
        m_note = f"觸發 {trig}/8 項系統性壓力紅線，需防範跨市場去槓桿連坐。"

    four_lights = [
        {"dimension": "估值位階", "status": v_light[0], "emoji": v_light[1], "label": v_light[2], "plain_reason": "；".join(v_notes) or "估值數據有限"},
        {"dimension": "獲利與動能", "status": e_light[0], "emoji": e_light[1], "label": e_light[2], "plain_reason": "；".join(e_notes) or "財報數據有限"},
        {"dimension": "籌碼與財務風險", "status": r_light[0], "emoji": r_light[1], "label": r_light[2], "plain_reason": "；".join(r_notes)},
        {"dimension": "大盤資金環境", "status": m_light[0], "emoji": m_light[1], "label": m_light[2], "plain_reason": m_note},
    ]

    # 2.C 可拆解 0–100 綜合評分（零黑箱）
    breakdown = [
        {"dimension": "估值位階", "weight_pct": 30, "score_0_100": v_score, "contribution": round(v_score * 0.30, 1), "formula_note": "本益比位階 + 殖利率保護 + 現價反推隱含成長折價"},
        {"dimension": "獲利與動能", "weight_pct": 30, "score_0_100": e_score, "contribution": round(e_score * 0.30, 1), "formula_note": "ROE + 三率年增趨勢 + 最新月營收年增 + F-Score"},
        {"dimension": "籌碼與財務安全", "weight_pct": 25, "score_0_100": r_score, "contribution": round(r_score * 0.25, 1), "formula_note": "78 基準分扣除高負債比、董事高設質、毛利季減與業外陷阱"},
        {"dimension": "大盤資金環境", "weight_pct": 15, "score_0_100": m_score, "contribution": round(m_score * 0.15, 1), "formula_note": "82 基準分依 v15 貨幣管道證偽紅線觸發數每項扣 18 分"},
    ]
    # 資料完整性閘門：若同時缺少核心季報財報與交易所估值（PE/PB），拒絕以預設分灌水評級
    insufficient_data = (not bool(fm.get("fin_quarter"))) and (pe is None and pb is None)
    if insufficient_data:
        four_lights[0]["status"], four_lights[0]["emoji"], four_lights[0]["label"] = ("yellow", "🟡", "資料不足")
        four_lights[1]["status"], four_lights[1]["emoji"], four_lights[1]["label"] = ("yellow", "🟡", "資料不足")
        four_lights[2]["status"], four_lights[2]["emoji"], four_lights[2]["label"] = ("yellow", "🟡", "資料不足")
        four_lights[2]["plain_reason"] = "缺少季報與估值數據，無法驗證財務安全"
        total_score = None
        grade = "N/A（核心財報與估值資料不足，暫不評級）"
    else:
        total_score = round(sum(b["contribution"] for b in breakdown), 1)
        if total_score >= 75:
            grade = "A（體質與估值具優勢）"
        elif total_score >= 60:
            grade = "B（體質穩健、留意局部風險）"
        elif total_score >= 45:
            grade = "C（中性觀望、多空因子拉鋸）"
        else:
            grade = "D（風險偏高或估值承壓）"

    composite = {
        "total_0_100": total_score,
        "grade": grade,
        "insufficient_data": insufficient_data,
        "is_black_box": False,
        "breakdown": breakdown,
    }
    return four_lights, composite, fears[:3]


def _build_payoff_band(
    *,
    fm: dict[str, Any],
    val: dict[str, Any],
    valuation_data: dict[str, Any] | None,
    store: Any = None,
    code: str = "",
    peer_median_pe: float | None = None,
) -> dict[str, Any]:
    """2.A 下檔防守區 ← 現價 → 正常修復區 → 樂觀區（動態歷史／同業 PE 錨定 ＋ 強制單調不變量）。"""
    price = _sf((valuation_data or {}).get("price"))
    ttm_eps = _sf(fm.get("ttm_eps"))
    dual = ((valuation_data or {}).get("simulation") or {}).get("dual_track_dcf") or {}
    fcf_val = _sf(dual.get("fcf_calibrated_value"))
    eps_val = _sf(dual.get("eps_track_value"))

    if not price or price <= 0 or not ttm_eps or ttm_eps <= 0:
        return {
            "available": False,
            "basis_note": "缺少最新股價或正值近四季 EPS，無法繪製情境價位對稱條。",
        }

    cur_pe = price / ttm_eps
    # 1) 動態查詢個股近 250 交易日歷史本益比分位數（P20 / P50 / P75）
    hist_pes: list[float] = []
    if store is not None and getattr(store, "db", None) is not None and code:
        try:
            _hrows = store.db.execute(
                "SELECT pe FROM per WHERE code = ? AND pe > 0 AND pe < 200 ORDER BY date DESC LIMIT 250",
                (str(code),),
            ).fetchall()
            hist_pes = sorted(float(r[0]) for r in _hrows if r[0] is not None)
        except Exception:
            hist_pes = []

    def _pct(arr: list[float], q: float) -> float:
        idx = max(0, min(len(arr) - 1, int(round((len(arr) - 1) * q))))
        return arr[idx]

    if len(hist_pes) >= 20:
        p20_pe = _pct(hist_pes, 0.20)
        p50_pe = _pct(hist_pes, 0.50)
        p75_pe = _pct(hist_pes, 0.75)
        anchor_basis = "個股近一年歷史本益比分位數"
    else:
        base_pe = peer_median_pe if (peer_median_pe and 6.0 <= peer_median_pe <= 80.0) else cur_pe
        # 結合現價本益比與同業中位數，避免成熟股固定倍數套在高成長股上失真
        mid_pe = max(8.0, min(80.0, 0.5 * cur_pe + 0.5 * base_pe))
        p20_pe = mid_pe * 0.78
        p50_pe = mid_pe
        p75_pe = mid_pe * 1.18
        anchor_basis = "同業中位數與現價本益比動態錨定"

    # 若同業中位數可用且合理，適度拉向同業均值避免單一年度極端值
    if peer_median_pe and 6.0 <= peer_median_pe <= 80.0 and len(hist_pes) >= 20:
        p50_pe = 0.70 * p50_pe + 0.30 * peer_median_pe

    bear_raw = min(price * 0.94, max(price * 0.72, ttm_eps * p20_pe))
    base_lo_raw = ttm_eps * max(p20_pe * 1.08, p50_pe * 0.94)
    base_hi_raw = ttm_eps * max(p50_pe * 1.06, p75_pe * 0.98)
    bull_raw = ttm_eps * max(p75_pe * 1.12, p50_pe * 1.25)

    # 僅在 DCF 數值落於現價合理倍數區間 [0.45x, 2.5x] 時納入融合，防止極端估值拉垮或爆衝
    if fcf_val and 0.45 * price <= fcf_val <= 2.5 * price:
        base_lo_raw = 0.55 * base_lo_raw + 0.45 * (fcf_val * 0.92)
        base_hi_raw = 0.55 * base_hi_raw + 0.45 * (fcf_val * 1.05)
    if eps_val and 0.55 * price <= eps_val <= 2.8 * price:
        bull_raw = max(bull_raw, 0.5 * bull_raw + 0.5 * (eps_val * 0.92))

    # 強制單調遞增不變量：bear < base_lo <= base_hi < bull，且 bear 嚴格低於現價
    step_min = max(1.0, round(price * 0.03, 1))
    bear = round(min(price * 0.95, bear_raw), 1)
    base_lo = round(max(bear + step_min, base_lo_raw), 1)
    base_hi = round(max(base_lo + step_min, base_hi_raw), 1)
    bull = round(max(base_hi + step_min, bull_raw), 1)

    down_pct = round((bear / price - 1.0) * 100.0, 1)
    up_mid = (base_lo + base_hi) / 2.0
    up_pct = round((up_mid / price - 1.0) * 100.0, 1)
    asym = round(up_pct / max(1.0, abs(down_pct)), 2) if down_pct < 0 else None

    return {
        "available": True,
        "current_price": round(price, 2),
        "bear_price": bear,
        "base_low": base_lo,
        "base_high": base_hi,
        "bull_price": bull,
        "downside_to_bear_pct": down_pct,
        "upside_to_base_mid_pct": up_pct,
        "asymmetry_ratio": asym,
        "anchor_pe_p50": round(p50_pe, 1),
        "basis_note": f"依本機近四季 EPS {ttm_eps:.2f} 元、{anchor_basis}（基準 PE 約 {p50_pe:.1f}x）與 ROIC 校準現金流軌推算之客觀情境對照（非保證價位）。",
    }


def _build_style_fit_cards(
    *,
    fm: dict[str, Any],
    val: dict[str, Any],
    rv: dict[str, Any],
    forecast_data: dict[str, Any],
) -> list[dict[str, str]]:
    """2.B 風格適配卡（If-Then）。"""
    pe = _sf(val.get("pe"))
    yld = _sf(val.get("yield"))
    roe = _sf(fm.get("roe_ttm_pct"))
    rev_yoy = _sf(rv.get("yoy"))
    vol_p50 = _sf((((forecast_data.get("tsfm_volatility_seasonality") or {}).get("realized_volatility") or {}).get("forecast_vol_p50_pct")))

    cards: list[dict[str, str]] = []
    # 1. 領息防守型
    if yld is not None and yld >= 4.2 and (pe is None or pe <= 15.0):
        cards.append({"style": "領息防守型", "fit": "符合", "emoji": "✅", "reason": f"殖利率 {yld:.2f}% 且本益比低，具現金流下檔緩衝。"})
    elif yld is not None and yld >= 3.0:
        cards.append({"style": "領息防守型", "fit": "中性", "emoji": "➖", "reason": f"殖利率 {yld:.2f}% 屬中等，單純領息吸引力普通。"})
    else:
        cards.append({"style": "領息防守型", "fit": "不符合", "emoji": "❌", "reason": "現金殖利率偏低，不適合以領息為主要目的。"})

    # 2. 價值修復型
    if pe is not None and pe <= 13.0 and (roe is not None and roe >= 12.0):
        cards.append({"style": "價值修復型", "fit": "符合", "emoji": "✅", "reason": f"獲利效率佳（ROE {roe:.1f}%）但本益比僅 {pe:.1f} 倍，具評價修復空間。"})
    elif pe is not None and pe <= 18.0:
        cards.append({"style": "價值修復型", "fit": "中性", "emoji": "➖", "reason": f"本益比 {pe:.1f} 倍落於合理帶，折價幅度不大。"})
    else:
        cards.append({"style": "價值修復型", "fit": "不符合", "emoji": "❌", "reason": "目前估值未呈現明顯低估折價。"})

    # 3. 成長爆發型
    if rev_yoy is not None and rev_yoy >= 25.0 and fm.get("three_margins_up_yoy"):
        cards.append({"style": "成長爆發型", "fit": "符合", "emoji": "✅", "reason": f"營收年增 {rev_yoy:+.1f}% 搭配三率三升，具高成長動能。"})
    elif rev_yoy is not None and rev_yoy >= 10.0:
        cards.append({"style": "成長爆發型", "fit": "中性", "emoji": "➖", "reason": f"營收年增 {rev_yoy:+.1f}% 屬穩健擴張，非高速爆發股。"})
    else:
        cards.append({"style": "成長爆發型", "fit": "不符合", "emoji": "❌", "reason": "營收成長斜率平緩，缺乏爆發式題材。"})

    # 4. 短線波段型
    if vol_p50 is not None and vol_p50 >= 32.0:
        cards.append({"style": "短線波段型", "fit": "符合", "emoji": "✅", "reason": f"預估年化波動率 {vol_p50:.1f}% 充沛，適合波段價差操作。"})
    else:
        v_txt = f"預估年化波動率 {vol_p50:.1f}%" if vol_p50 is not None else "股性偏穩"
        cards.append({"style": "短線波段型", "fit": "不符合", "emoji": "❌", "reason": f"{v_txt}、股性偏溫和，缺乏短線急漲催化劑。"})

    return cards


def _build_three_red_lines(
    fm: dict[str, Any],
    forecast_data: dict[str, Any],
    *,
    sector_type: str = "general",
    industry: str | None = None,
) -> list[str]:
    """白話版「看錯的三條紅線」。"""
    lines: list[str] = []
    is_fin = _is_financial_sector(sector_type, industry)
    gm_q = _sf(fm.get("gross_margin_q"))
    if not is_fin and gm_q is not None and gm_q > 5.0:
        floor_gm = round(max(5.0, gm_q - 3.0), 1)
        lines.append(f"毛利率破防：未來單季毛利率跌破 {floor_gm}%（較目前 {gm_q:.1f}% 掉超過 3 個百分點），代表成本轉嫁失靈或新產能折舊拖累。")
    else:
        lines.append("獲利轉弱：近四季 EPS 轉負或年化 ROE 連續兩季明顯下滑。")

    lines.append("營收失速：累計月營收年增率由正轉負，代表擴產或主力市場需求不如預期。")

    debt = _sf(fm.get("debt_ratio_pct"))
    if not is_fin and debt is not None and debt >= 50.0:
        ceil_debt = round(debt + 5.0, 1)
        lines.append(f"財務與籌碼惡化：負債比繼續攀升突破 {ceil_debt}%，或高設質董監出現進一步加押／大額轉讓。")
    else:
        lines.append("籌碼與治理異常：董監設質比例大幅攀升（單人逼近或超過 50%），或大股東出現連續大額申報轉讓。")
    return lines[:3]


def _render_plain_markdown(brief: dict[str, Any]) -> str:
    """產出預設「白話決策版」Markdown。"""
    w = brief["market_weather_bar"]
    dc = brief["data_completeness"]
    pb = brief["payoff_band"]
    sc = brief["composite_score"]

    out = [
        f"## {brief['name']}（{brief['code']}）白話決策簡報",
        f"> **{w['headline']}** — {w['subline']}",
        f"> **資料完整度 {dc['score_pct']}%（{dc['covered_count']}/{dc['total_sources']}）**：已含 {'、'.join(dc['covered'])}｜缺 {'、'.join(dc['missing']) if dc['missing'] else '無'}（{dc['impact_note']}）",
        "",
        f"### 一句話結論",
        f"{brief['one_liner']}",
        "",
        f"### A. 四維燈號與情境價位對稱（綜合評分：**{sc['total_0_100']} / 100**｜{sc['grade']}）" if sc.get("total_0_100") is not None else f"### A. 四維燈號與情境價位對稱（綜合評分：**N/A**｜{sc['grade']}）",
    ]
    for l in brief["four_lights"]:
        out.append(f"- {l['emoji']} **{l['dimension']}（{l['label']}）**：{l['plain_reason']}")

    if pb.get("available"):
        asym_s = f"（基準上檔／悲觀下檔賠率比約 **{pb['asymmetry_ratio']}x**）" if pb.get("asymmetry_ratio") else ""
        out.append(
            f"- **情境價位對照**：悲觀下檔 **{pb['bear_price']} 元**（{pb['downside_to_bear_pct']:+.1f}%） ← "
            f"**現價 {pb['current_price']} 元** → 正常修復 **{pb['base_low']}–{pb['base_high']} 元**（{pb['upside_to_base_mid_pct']:+.1f}%） → 樂觀 **{pb['bull_price']} 元** {asym_s}"
        )

    out.append("")
    out.append("### B. 風格適配（這支適合哪種投資人？）")
    for c in brief["style_fit_cards"]:
        out.append(f"- {c['emoji']} **{c['style']}（{c['fit']}）**：{c['reason']}")

    out.append("")
    out.append("### C. 總經怎麼打到這支股票？（個股傳導翻譯）")
    for t in brief["stock_macro_transmission"]:
        out.append(f"- **{t['channel']}（{t['impact']}）**：{t['plain_text']}")

    out.append("")
    out.append("### 市場在怕什麼 & 看錯的三條紅線")
    for i, f in enumerate(brief["market_fears"], 1):
        out.append(f"- **疑慮 {i}**：{f}")
    for i, rl in enumerate(brief["three_red_lines"], 1):
        out.append(f"- **紅線 {i}**：{rl}")

    out.append("")
    out.append(f"*{DISCLAIMER}*")
    return "\n".join(out)


def _render_academic_annotated_markdown(brief: dict[str, Any], forecast_data: dict[str, Any], valuation_data: dict[str, Any] | None) -> str:
    """產出「學術論文完整版（附每個論文級黑話的白話註解）」。"""
    sp = forecast_data.get("scenario_probabilities") or {}
    ci = forecast_data.get("conformal_interval") or {}
    tsfm = forecast_data.get("tsfm_volatility_seasonality") or {}
    rv_vol = tsfm.get("realized_volatility") or {}
    rev_s = tsfm.get("revenue_seasonality") or {}
    p9 = forecast_data.get("monetary_plumbing_v15") or {}
    sc = brief["composite_score"]

    out = [
        f"## {brief['name']}（{brief['code']}）學術量化拆解版（附黑話註解）",
        "",
        "### 1. 綜合分數可拆解公式（零黑箱）",
        "| 維度 | 權重 | 單項分數 | 貢獻分 | 計算邏輯 |",
        "| :--- | :---: | :---: | :---: | :--- |",
    ]
    for b in sc["breakdown"]:
        out.append(f"| {b['dimension']} | {b['weight_pct']}% | {b['score_0_100']} | {b['contribution']} | {b['formula_note']} |")
    out.append(f"**總分：{sc['total_0_100']} / 100（{sc['grade']}）**" if sc.get("total_0_100") is not None else f"**總分：N/A（{sc['grade']}）**")
    out.append("")

    out.append("### 2. 貝氏九大支柱與 ACI 覆蓋區間")
    out.append(
        f"- 情境機率：多頭 **{sp.get('bull_pct', '—')}%** ／ 基準 **{sp.get('base_pct', '—')}%** ／ 空頭 **{sp.get('bear_pct', '—')}%**；"
        f"ACI 85% 上行機率覆蓋帶：`{ci.get('p_up_pct', '—')}% [{ci.get('p_low_pct', '—')}% – {ci.get('p_high_pct', '—')}%]`"
    )
    out.append(f"  > 💡 *註解（{JARGON_GLOSSARY['ACI']['term']}）*：{JARGON_GLOSSARY['ACI']['plain']}")
    for attr in forecast_data.get("factor_attribution") or []:
        out.append(f"- **{attr.get('pillar')}**（`delta={attr.get('delta')}`）：{attr.get('detail')}")

    out.append("")
    out.append("### 3. 時間序列波動率與季節性基準（TSFM 護欄）")
    if rv_vol.get("ok"):
        out.append(
            f"- **HAR-RV 20 日年化波動率錐**（{rv_vol.get('sample_days')} 日樣本）："
            f"P10 `{rv_vol.get('forecast_vol_p10_pct')}%` ／ P50 `{rv_vol.get('forecast_vol_p50_pct')}%` ／ P90 `{rv_vol.get('forecast_vol_p90_pct')}%`"
        )
        out.append(f"  > 💡 *註解（{JARGON_GLOSSARY['HAR-RV']['term']}）*：{JARGON_GLOSSARY['HAR-RV']['plain']}")
    if rev_s.get("ok"):
        out.append(
            f"- **月營收去季節性驚喜 Z-score**：`{rev_s.get('latest_deseasonalized_surprise_z')}`（最新 {rev_s.get('latest_ym')}）"
        )
        out.append(f"  > 💡 *註解（{JARGON_GLOSSARY['Z-score']['term']}）*：{JARGON_GLOSSARY['Z-score']['plain']}")

    dual = ((valuation_data or {}).get("simulation") or {}).get("dual_track_dcf") or {}
    if dual:
        out.append("")
        out.append("### 4. 雙軌 ROIC 校準現金流折現")
        out.append(
            f"- 純 EPS 軌：`{dual.get('eps_track_value')} 元` ｜ ROIC 校準 FCF 軌：`{dual.get('fcf_calibrated_value')} 元`（ROIC `{dual.get('roic_used_pct')}%`、再投資率 `{dual.get('reinv_rate_1_5_pct')}%`）"
        )
        out.append(f"  > 💡 *註解（{JARGON_GLOSSARY['ROIC 校準 FCF']['term']}）*：{JARGON_GLOSSARY['ROIC 校準 FCF']['plain']}")

    out.append("")
    out.append("### 5. Pillar 9 全球貨幣管道與微結構黑話對照")
    out.append(f"- 狀態：`{p9.get('systemic_state')}`（觸發 `{p9.get('triggered_stress_count', 0)}/{p9.get('total_falsification_checks', 8)}` 項證偽紅線）")
    for key in ("SOFR-IORB", "MOVE", "HY OAS", "OFR FSI", "日圓套利平倉", "Net GEX"):
        g = JARGON_GLOSSARY[key]
        out.append(f"- **{g['term']}**：{g['plain']}")

    out.append("")
    out.append(f"*{DISCLAIMER}*")
    return "\n".join(out)



def _build_cashflow_capex_quality(store: Any, code: str, fm: dict[str, Any]) -> dict[str, Any]:
    """Item 2：真實現金流品質與資本支出週期檢驗（優先讀 fin/fin_detail 真實 OCF/CapEx，無則由 fin_market 資產負債表反推應計品質與擴產轉折）。"""
    if store is None or getattr(store, "db", None) is None:
        return {"available": False}
    cur = store.db.cursor()
    # 1) 優先嘗試讀取 fin_market 近 5 季資產負債表（計算非流動資產擴張斜率與營運資金變動）
    try:
        rows = cur.execute(
            """SELECT date, net_parent_q, current_assets, non_current_assets, total_assets,
                      current_liab, total_liab, equity_parent
               FROM fin_market WHERE code = ? ORDER BY date DESC LIMIT 6""",
            (str(code),),
        ).fetchall()
    except Exception:
        rows = []
    if len(rows) < 2:
        return {"available": False}

    latest = rows[0]
    prev_q = rows[1]
    yoy_row = rows[4] if len(rows) >= 5 else rows[-1]

    nca_now = _sf(latest[3])
    nca_prev_q = _sf(prev_q[3])
    nca_yoy = _sf(yoy_row[3])
    ca_now, cl_now = _sf(latest[2]), _sf(latest[5])
    ca_yoy, cl_yoy = _sf(yoy_row[2]), _sf(yoy_row[5])
    ta_now = _sf(latest[4])
    ttm_ni = _sf(fm.get("ttm_net_parent"))

    nca_yoy_pct = round(((nca_now / nca_yoy) - 1.0) * 100.0, 1) if (nca_now and nca_yoy and nca_yoy > 0) else None
    nca_qoq_pct = round(((nca_now / nca_prev_q) - 1.0) * 100.0, 1) if (nca_now and nca_prev_q and nca_prev_q > 0) else None

    # 營運資金年變動（ΔWC）與 Sloan 應計比率近似（越低代表現金轉換越扎實）
    delta_wc = None
    if None not in (ca_now, cl_now, ca_yoy, cl_yoy):
        delta_wc = (ca_now - cl_now) - (ca_yoy - cl_yoy)
    implied_fcf_proxy = None
    cash_conv_pct = None
    cash_conv_note = "由淨利扣除營運資金變動反推（未含折舊加回，重資產股可能偏低、營運資金回流時可能偏高）"
    if ttm_ni is not None and ttm_ni > 0 and nca_now is not None and nca_yoy is not None:
        net_capex_proxy = max(0.0, nca_now - nca_yoy)
        wc_drag = delta_wc or 0.0
        implied_ocf = ttm_ni - wc_drag
        implied_fcf_proxy = round((implied_ocf - net_capex_proxy) / 1e6, 2)  # 億元（折舊於 ΔNCA 與 OCF 間相消）
        raw_conv = (implied_ocf / ttm_ni) * 100.0
        cash_conv_pct = round(max(-200.0, min(200.0, raw_conv)), 1)

    # 判讀資本支出週期階段（先攔截資產驟降重組／處分，避免誤判成低資本支出收割期）
    if nca_yoy_pct is not None and nca_qoq_pct is not None:
        if nca_yoy_pct <= -25.0:
            capex_phase = "重大資產處分／重分類警示"
            phase_note = f"非流動資產年減達 {nca_yoy_pct:+.1f}%（季變動 {nca_qoq_pct:+.1f}%），可能涉及重大資產處分、分割或會計重分類，須優先查閱財報附註。"
        elif nca_yoy_pct >= 12.0 and nca_qoq_pct <= 1.5:
            capex_phase = "擴產尾聲／準備收割"
            phase_note = f"非流動資產年增 {nca_yoy_pct:+.1f}%，但最新一季已放緩至 {nca_qoq_pct:+.1f}%，顯示資本支出高峰正逐步過去、現金流迎來轉折觀察期。"
        elif nca_yoy_pct >= 12.0:
            capex_phase = "積極擴產投入期"
            phase_note = f"非流動資產年增 {nca_yoy_pct:+.1f}%（季增 {nca_qoq_pct:+.1f}%），仍處重資本投入期，短期自由現金流承壓。"
        elif nca_yoy_pct <= 2.0:
            capex_phase = "低資本支出收割期"
            phase_note = f"非流動資產年增僅 {nca_yoy_pct:+.1f}%，無重大擴廠負擔，盈餘轉換現金能力較高。"
        else:
            capex_phase = "穩健維護擴張"
            phase_note = f"非流動資產年增 {nca_yoy_pct:+.1f}%，資本支出節奏平穩。"
    else:
        capex_phase = "資料不足"
        phase_note = "缺少連續多季非流動資產紀錄。"

    return {
        "available": True,
        "source": "本機 MOPS 資產負債表淨營運資金反推（未含折舊加回）",
        "as_of_quarter": str(latest[0]),
        "capex_phase": capex_phase,
        "non_current_assets_yoy_pct": nca_yoy_pct,
        "non_current_assets_qoq_pct": nca_qoq_pct,
        "implied_cash_conversion_pct": cash_conv_pct,
        "cash_conversion_note": cash_conv_note,
        "implied_fcf_bn": implied_fcf_proxy,
        "plain_summary": phase_note,
    }


def _build_peer_comparison(
    store: Any,
    code: str,
    industry: str | None,
    val: dict[str, Any],
) -> dict[str, Any]:
    """Item 3：同產業橫向比價表（Top 5，含目標股高亮與產業中位數折溢價）。"""
    if store is None or getattr(store, "db", None) is None or not industry:
        return {"available": False}
    cur = store.db.cursor()
    try:
        rev_dt = store.latest_date("revenue")
        per_dt = store.latest_date("per")
        if not rev_dt or not per_dt:
            return {"available": False}
        rows = cur.execute(
            """
            SELECT r.code, COALESCE(n.name, r.code) AS name,
                   p.pe, p.pb, p.yield, r.yoy,
                   fm.net_parent_ytd, fm.equity_parent, fm.total_liab, fm.total_assets,
                   fm.date, fm.sector_type
            FROM revenue r
            LEFT JOIN names n ON n.code = r.code
            LEFT JOIN per p ON p.code = r.code AND p.date = ?
            LEFT JOIN (
                SELECT code, date, sector_type, net_parent_ytd, equity_parent, total_liab, total_assets
                FROM fin_market
                WHERE (code, date) IN (SELECT code, MAX(date) FROM fin_market GROUP BY code)
            ) fm ON fm.code = r.code
            WHERE r.date = ? AND r.industry = ?
            """,
            (per_dt, rev_dt, industry),
        ).fetchall()
    except Exception:
        return {"available": False}

    peers: list[dict[str, Any]] = []
    pes: list[float] = []
    for r in rows:
        c_i, nm_i, pe_i, pb_i, yld_i, yoy_i, ni_i, eq_i, liab_i, ta_i, fdt_i, st_i = r
        pe_f = _sf(pe_i)
        pb_f = _sf(pb_i)
        yld_f = _sf(yld_i)
        yoy_f = _sf(yoy_i)
        roe_ann = _annualize_ytd_roe(ni_i, eq_i, fdt_i)
        debt_f = round((float(liab_i) / float(ta_i)) * 100.0, 1) if (liab_i is not None and ta_i and float(ta_i) > 0) else None
        is_fin_i = _is_financial_sector(st_i, industry)
        if pe_f and 0 < pe_f < 120:
            pes.append(pe_f)
        # 快速客觀體質分（僅用於同業排序）
        q_sc = 50.0
        if pe_f and 0 < pe_f <= 14:
            q_sc += 18.0
        elif pe_f and pe_f <= 20:
            q_sc += 8.0
        if yld_f and yld_f >= 4.0:
            q_sc += 12.0
        if roe_ann is not None and roe_ann >= 12.0:
            q_sc += 12.0
        if yoy_f and yoy_f >= 10.0:
            q_sc += 8.0
        if debt_f is not None and debt_f >= 60.0 and not is_fin_i:
            q_sc -= 10.0
        peers.append({
            "code": str(c_i),
            "name": str(nm_i),
            "pe": round(pe_f, 1) if pe_f is not None else None,
            "pb": round(pb_f, 2) if pb_f is not None else None,
            "yield_pct": round(yld_f, 2) if yld_f is not None else None,
            "rev_yoy_pct": round(yoy_f, 1) if yoy_f is not None else None,
            "roe_ann_pct": roe_ann,
            "roe_ytd_pct": roe_ann,
            "debt_ratio_pct": debt_f,
            "quick_score": round(max(0.0, min(100.0, q_sc)), 1),
            "is_target": str(c_i) == str(code),
        })

    if len(peers) < 2:
        return {"available": False}
    peers.sort(key=lambda x: (x["pe"] is None, -(x["quick_score"] or 0.0)))
    top5 = [p for p in peers if p["is_target"]] + [p for p in peers if not p["is_target"]][:4]
    top5 = top5[:5]

    pes.sort()
    med_pe = round(pes[len(pes) // 2], 1) if pes else None
    cur_pe = _sf(val.get("pe"))
    rel_label = "同業估值對照資料有限"
    if cur_pe and med_pe and med_pe > 0:
        diff_pct = round(((cur_pe / med_pe) - 1.0) * 100.0, 1)
        if diff_pct <= -10.0:
            rel_label = f"較同業中位本益比（{med_pe} 倍）折價 {abs(diff_pct):.1f}%（族群內相對便宜）"
        elif diff_pct >= 15.0:
            rel_label = f"較同業中位本益比（{med_pe} 倍）溢價 {diff_pct:.1f}%（族群內相對偏貴）"
        else:
            rel_label = f"貼近同業中位本益比（{med_pe} 倍，差異 {diff_pct:+.1f}%）"

    return {
        "available": True,
        "industry": industry,
        "peer_count": len(peers),
        "industry_median_pe": med_pe,
        "relative_valuation_label": rel_label,
        "top_peers": top5,
    }


def scan_market_executive_radar(
    store: Any,
    *,
    min_score: float = 70.0,
    max_pe: float = 18.0,
    min_yield: float = 3.0,
    exclude_high_pledge: bool = True,
    limit: int = 20,
) -> dict[str, Any]:
    """Item 4A：全市場 v22 白話快篩雷達（向量化 SQL 掃描全市場 1,900+ 檔台股）。"""
    if store is None or getattr(store, "db", None) is None:
        return {"ok": False, "error": "缺少本機資料庫連線"}
    cur = store.db.cursor()
    per_dt = store.latest_date("per")
    rev_dt = store.latest_date("revenue")
    if not per_dt or not rev_dt:
        return {"ok": False, "error": "缺少 per 或 revenue 最新日期資料"}

    # 串接即時 Pillar 9 大盤資金分，取代寫死 82.0
    p9_trig = 0
    try:
        from .regime_falsification_engine import load_v15_monetary_microstructure_bundle
        _p9_b = load_v15_monetary_microstructure_bundle(store=store)
        p9_trig = int(((_p9_b or {}).get("pillar_9") or {}).get("triggered_stress_count") or 0)
    except Exception:
        p9_trig = 0
    live_m_s = max(15.0, min(95.0, 82.0 - p9_trig * 18.0))

    rows = cur.execute(
        """
        SELECT p.code, COALESCE(n.name, p.code) AS name, COALESCE(r.industry, '其他') AS industry,
               p.pe, p.pb, p.yield, r.yoy, r.cum_yoy,
               fm.gross_q, fm.revenue_q, fm.net_parent_ytd, fm.equity_parent, fm.total_liab, fm.total_assets,
               fm.date, fm.sector_type,
               COALESCE(ip.max_pledge_pct, 0.0) AS max_pledge_pct
        FROM per p
        JOIN revenue r ON r.code = p.code AND r.date = ?
        LEFT JOIN names n ON n.code = p.code
        LEFT JOIN (
            SELECT code, date, sector_type, gross_q, revenue_q, net_parent_ytd, equity_parent, total_liab, total_assets
            FROM fin_market
            WHERE (code, date) IN (SELECT code, MAX(date) FROM fin_market GROUP BY code)
        ) fm ON fm.code = p.code
        LEFT JOIN (
            SELECT code, MAX(max_pledge_pct) AS max_pledge_pct
            FROM insider_pledge
            WHERE ym = (SELECT MAX(ym) FROM insider_pledge)
            GROUP BY code
        ) ip ON ip.code = p.code
        WHERE p.date = ? AND p.pe > 0 AND p.pe <= ? AND COALESCE(p.yield, 0) >= ?
        """,
        (rev_dt, per_dt, float(max_pe), float(min_yield)),
    ).fetchall()

    hits: list[dict[str, Any]] = []
    for row in rows:
        (c, nm, ind, pe, pb, yld, yoy, cum_yoy, gq, rq, ni_ytd, eq_p, liab, ta, fdt, st_i, max_plg) = row
        plg_f = _sf(max_plg, 0.0) or 0.0
        if exclude_high_pledge and plg_f >= 50.0:
            continue
        pe_f = _sf(pe) or 0.0
        yld_f = _sf(yld, 0.0) or 0.0
        yoy_f = _sf(yoy, 0.0) or 0.0
        cum_f = _sf(cum_yoy, 0.0) or 0.0
        roe_ann = _annualize_ytd_roe(ni_ytd, eq_p, fdt)
        debt_f = round((float(liab) / float(ta)) * 100.0, 1) if (liab is not None and ta and float(ta) > 0) else None
        gm_f = round((float(gq) / float(rq)) * 100.0, 1) if (gq is not None and rq and float(rq) > 0) else None
        is_fin_i = _is_financial_sector(st_i, ind)

        # 平滑連續評分曲線（消除 88.6 同分撞車；缺值採對稱中性處理）
        pe_bonus = max(-10.0, min(28.0, (18.0 - pe_f) * 2.5 + 4.0))
        yld_bonus = max(0.0, min(17.0, yld_f * 2.4))
        v_s = max(0.0, min(100.0, 52.0 + pe_bonus + yld_bonus))

        roe_bonus = max(-12.0, min(22.0, (roe_ann - 8.0) * 1.15)) if roe_ann is not None else 0.0
        yoy_bonus = max(-14.0, min(16.0, yoy_f * 0.55))
        cum_bonus = max(-6.0, min(10.0, cum_f * 0.35))
        e_s = max(0.0, min(100.0, 52.0 + roe_bonus + yoy_bonus + cum_bonus))

        if debt_f is None or is_fin_i:
            debt_pen = 0.0
        elif debt_f > 45.0:
            debt_pen = min(26.0, (debt_f - 45.0) * 0.9)
        else:
            debt_pen = 0.0
        plg_pen = min(24.0, max(0.0, plg_f - 10.0) * 0.45)
        r_s = max(0.0, min(100.0, 88.0 - debt_pen - plg_pen))

        tot = round(v_s * 0.30 + e_s * 0.30 + r_s * 0.25 + live_m_s * 0.15, 2)
        if tot < float(min_score):
            continue
        hits.append({
            "code": str(c),
            "name": str(nm),
            "industry": str(ind),
            "score_0_100": tot,
            "pe": round(pe_f, 1),
            "pb": round(_sf(pb, 0.0) or 0.0, 2),
            "yield_pct": round(yld_f, 2),
            "roe_ann_pct": roe_ann,
            "roe_ytd_pct": roe_ann,
            "rev_yoy_pct": round(yoy_f, 1),
            "gross_margin_q_pct": gm_f,
            "debt_ratio_pct": debt_f,
            "max_pledge_pct": round(plg_f, 1),
            "valuation_light": "🟢" if v_s >= 70 else "🟡",
            "risk_light": "🟢" if r_s >= 70 else ("🟡" if r_s >= 45 else "🔴"),
        })

    hits.sort(key=lambda x: (-x["score_0_100"], -(x["roe_ann_pct"] if x["roe_ann_pct"] is not None else -999.0), -x["yield_pct"], x["pe"], x["code"]))
    return {
        "ok": True,
        "schema_version": "u6_executive_radar_v23",
        "as_of_per_date": per_dt,
        "as_of_rev_month": rev_dt,
        "macro_score_used": round(live_m_s, 1),
        "p9_triggered_stress_count": p9_trig,
        "filters": {
            "min_score": min_score,
            "max_pe": max_pe,
            "min_yield": min_yield,
            "exclude_high_pledge": exclude_high_pledge,
        },
        "total_matched": len(hits),
        "items": hits[: max(1, min(100, int(limit)))],
        "disclaimer": DISCLAIMER,
    }


def check_watchlist_red_lines(store: Any, codes: list[str]) -> list[dict[str, Any]]:
    """Item 4B：自選股／持股三條紅線掃描（供 notify.py 盤後異常推播用，零雜訊）。"""
    if store is None or getattr(store, "db", None) is None or not codes:
        return []
    cur = store.db.cursor()
    alerts: list[dict[str, Any]] = []
    for raw_c in codes:
        c = str(raw_c or "").strip()
        if not c:
            continue
        triggers: list[str] = []
        nm_row = cur.execute("SELECT name FROM names WHERE code = ? LIMIT 1", (c,)).fetchone()
        nm = str(nm_row[0]) if nm_row else c
        # 紅線 1：累計營收年增轉負
        rev_row = cur.execute("SELECT date, cum_yoy, yoy, industry FROM revenue WHERE code = ? ORDER BY date DESC LIMIT 1", (c,)).fetchone()
        ind_w = rev_row[3] if rev_row else None
        if rev_row and rev_row[1] is not None and float(rev_row[1]) < 0.0:
            triggers.append(f"累計營收轉負（{rev_row[0]} 累計年增 {float(rev_row[1]):+.1f}%）")
        # 紅線 2：負債比 >= 62%（金融保險業豁免）或毛利率較上季急掉 >= 4pp
        fm_rows = cur.execute(
            "SELECT date, gross_q, revenue_q, total_liab, total_assets, sector_type FROM fin_market WHERE code = ? ORDER BY date DESC LIMIT 2",
            (c,),
        ).fetchall()
        if fm_rows:
            dt0, g0, r0, l0, a0, st0 = fm_rows[0]
            is_fin_w = _is_financial_sector(st0, ind_w)
            if not is_fin_w and l0 is not None and a0 and float(a0) > 0:
                dr = (float(l0) / float(a0)) * 100.0
                if dr >= 62.0:
                    triggers.append(f"負債比觸及紅線（{dt0} 達 {dr:.1f}% >= 62%）")
            if len(fm_rows) >= 2 and g0 is not None and r0 and fm_rows[1][1] is not None and fm_rows[1][2]:
                gm0 = float(g0) / float(r0) * 100.0
                gm1 = float(fm_rows[1][1]) / float(fm_rows[1][2]) * 100.0
                if gm0 - gm1 <= -4.0:
                    triggers.append(f"單季毛利率急降（{dt0} 季減 {gm0 - gm1:.1f}pp 至 {gm0:.1f}%）")
        # 紅線 3：董監高設質 >= 50%
        plg_row = cur.execute(
            "SELECT ym, MAX(max_pledge_pct) FROM insider_pledge WHERE code = ? GROUP BY ym ORDER BY ym DESC LIMIT 1",
            (c,),
        ).fetchone()
        if plg_row and plg_row[1] is not None and float(plg_row[1]) >= 50.0:
            triggers.append(f"董監高設質警戒（{plg_row[0]} 單人最高 {float(plg_row[1]):.1f}%）")
        if triggers:
            alerts.append({"code": c, "name": nm, "triggers": triggers})
    return alerts


def build_executive_brief(
    *,
    code: str,
    name: str,
    forecast_data: dict[str, Any],
    profile_data: dict[str, Any] | None = None,
    valuation_data: dict[str, Any] | None = None,
    store: Any = None,
) -> dict[str, Any]:
    """合成 UAnalyze 6.0 v20 白話決策簡報與學術附註解雙層輸出。"""
    prof = profile_data or {}
    fm = prof.get("fundamental_metrics") or {}
    val = prof.get("valuation") or {}
    rv = prof.get("revenue_metrics") or {}
    macro = forecast_data.get("global_macro_regime") or {}
    p9 = forecast_data.get("monetary_plumbing_v15") or {}
    sector_type = str(fm.get("sector_type") or "general")

    industry = prof.get("industry")
    weather = _build_market_weather_bar(p9, macro)
    transmission = _build_stock_macro_transmission(fm=fm, val=val, macro=macro, p9=p9, sector_type=sector_type, industry=industry)
    forward_proxy = _build_forward_eps_proxy(fm=fm, val=val, forecast_data=forecast_data, store=store, code=code)
    completeness = _build_data_completeness(
        store=store, code=code, fm=fm, val=val, rv=rv, forecast_data=forecast_data, p9=p9, forward_proxy=forward_proxy
    )
    four_lights, composite, fears = _build_four_lights_and_score(
        fm=fm, val=val, rv=rv, valuation_data=valuation_data, forecast_data=forecast_data, p9=p9,
        sector_type=sector_type, industry=industry, store=store, code=code,
    )
    peer_cmp = _build_peer_comparison(store, code, industry, val)
    payoff = _build_payoff_band(
        fm=fm, val=val, valuation_data=valuation_data, store=store, code=code,
        peer_median_pe=_sf(peer_cmp.get("industry_median_pe")) if peer_cmp.get("available") else None,
    )
    style_cards = _build_style_fit_cards(fm=fm, val=val, rv=rv, forecast_data=forecast_data)
    red_lines = _build_three_red_lines(fm, forecast_data, sector_type=sector_type, industry=industry)

    # 組合一句話白話定調
    price_s = f"現價 {payoff['current_price']} 元" if payoff.get("available") else "目前價位"
    v_lbl = four_lights[0]["label"]
    e_lbl = four_lights[1]["label"]
    r_lbl = four_lights[2]["label"]
    yld = _sf(val.get("yield"))
    yld_s = f"、有 {yld:.2f}% 配息保護" if (yld is not None and yld >= 4.0) else ""
    _sc_s = f"綜合評分 {composite['total_0_100']}/100" if composite["total_0_100"] is not None else "核心資料不足暫不評分"
    one_liner = (
        f"以{price_s}來看，{name}（{code}）屬於「估值{v_lbl}、基本面{e_lbl}{yld_s}」，"
        f"{_sc_s}；籌碼與財務面呈現「{r_lbl}」，大盤資金環境為「{weather['label']}」。"
    )

    brief: dict[str, Any] = {
        "schema_version": "u6_executive_brief_v20",
        "code": str(code),
        "name": str(name or code),
        "one_liner": one_liner,
        "market_weather_bar": weather,
        "data_completeness": completeness,
        "four_lights": four_lights,
        "payoff_band": payoff,
        "forward_eps_proxy": forward_proxy,
        "cashflow_capex_quality": _build_cashflow_capex_quality(store, code, fm),
        "peer_comparison": peer_cmp,
        "style_fit_cards": style_cards,
        "composite_score": composite,
        "stock_macro_transmission": transmission,
        "market_fears": fears,
        "three_red_lines": red_lines,
        "jargon_glossary": JARGON_GLOSSARY,
        "disclaimer": DISCLAIMER,
    }
    brief["modes"] = {
        "plain_markdown": _render_plain_markdown(brief),
        "academic_annotated_markdown": _render_academic_annotated_markdown(brief, forecast_data, valuation_data),
    }
    return brief
