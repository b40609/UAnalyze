import math
import os
import sys
import json
from pathlib import Path

# 加入當前目錄到 sys.path
sys.path.insert(0, str(Path(__file__).parent))
from uanalyze_client import UAnalyzeClient
from public_client import make_client

def _is_finite_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)

def _safe_pct(val, default="未揭露"):
    if val is None or isinstance(val, bool) or str(val).strip() in ("N/A", "無數據", "None", "-", "無顯著調整"):
        return default
    try:
        n = float(val)
        if not math.isfinite(n):
            return default
        return f"{n:+.2f}%" if n > 0 else f"{n:.2f}%"
    except (ValueError, TypeError):
        return default

def _safe_val(val, unit="", default="未揭露"):
    if val is None or str(val).strip() in ("N/A", "無數據", "None", "-"):
        return default
    return f"{val} {unit}".strip()

from realtime_quote_provider import get_realtime_quote, RealtimePriceGuardError

class UAnalyzeReporter:
    def __init__(self, client=None):
        self.client = client or make_client()

    def _extract_metric(self, metrics: dict, key_substring: str, prefer_year: str = "D2025"):
        if not isinstance(metrics, dict):
            return None
        for k, v in metrics.items():
            if key_substring in k and isinstance(v, dict):
                val = v.get("TTM") if v.get("TTM") is not None else (v.get(prefer_year) or v.get("D2024"))
                if val is not None and not isinstance(val, bool):
                    try:
                        n = float(val)
                        if math.isfinite(n):
                            return n
                    except (ValueError, TypeError):
                        pass
        return None

    def _source_section(self, *results):
        """列出實際資料來源；不再輸出寫死的「官方對帳證明表」。"""
        lines = ["## 資料來源", ""]
        src = getattr(self.client, "data_source", "uanalyze")
        lines.append(f"- 資料層：{'公開資料（TWSE、TPEx OpenAPI 與公開資訊觀測站）' if src == 'public' else '優分析 API'}")
        seen = set()
        for r in results:
            srcs = r.get("sources") if isinstance(r, dict) else None
            if not srcs:
                continue
            for k, v in srcs.items():
                if k != "fetched_at" and v and v not in seen:
                    seen.add(v)
                    lines.append(f"- {k}：{v}（取得時間 {srcs.get('fetched_at', '未記錄')}）")
            if r.get("period"):
                lines.append(f"- 期間：{r['period']}")
        lines.append("- 未提供：法人預估共識、本業 EPS、ROIC（公開資料層尚未支援的欄位一律顯示「未揭露」，不補數字）；自由現金流來自公開資訊觀測站現金流量表（營業活動淨現金流 + 取得不動產、廠房及設備）"
                     if src == "public" else "- 數字未經獨立核對")
        return lines

    def _has_consensus(self, consensus: dict) -> bool:
        avg_2026 = (consensus or {}).get("consensus_avg_eps_2026")
        avg_2027 = (consensus or {}).get("consensus_avg_eps_2027")
        return _is_finite_num(avg_2026) and _is_finite_num(avg_2027) and avg_2026 > 0

    def _resolve_growth(self, custom, consensus, val_data, base_param):
        """回傳 (成長率%, 來源說明)；沒有依據時回 (None, 原因)。不再使用寫死的預設成長率。"""
        if custom is not None and not isinstance(custom, bool):
            try:
                c = float(custom)
                if math.isfinite(c):
                    return round(c, 2), "使用者指定"
            except (ValueError, TypeError):
                pass
        if self._has_consensus(consensus):
            avg_2026 = float(consensus.get("consensus_avg_eps_2026"))
            avg_2027 = float(consensus.get("consensus_avg_eps_2027"))
            raw = ((avg_2027 / avg_2026) - 1.0) * 100
            if math.isfinite(raw):
                return round(min(max(raw, -20.0), 32.0), 2), "法人預估共識 2026→2027（上限 32%、下限 -20%）"
        hist = (val_data or {}).get("eps_ttm_growth_pct")
        if _is_finite_num(hist):
            return round(min(max(float(hist), -20.0), 32.0), 2), "歷史近四季 EPS 年增率（非法人預估；上限 32%、下限 -20%）"
        return None, "沒有法人預估，也算不出歷史 EPS 成長率"

    def _resolve_rating(self, dcf: dict, custom_growth_1_5, consensus: dict) -> tuple[str, bool]:
        """沒有法人預估（且未自行指定成長率）時，不給買賣評級，避免跟體檢卡打架。"""
        if _is_finite_num(custom_growth_1_5) or self._has_consensus(consensus):
            return dcf.get("rating", "評估中"), True
        return "無法人預估，看體檢卡", False

    def _insufficient(self, stock_code, stock_name, reason):
        return (f"## {stock_code} {stock_name}：資料不足，不做估值\n\n- 原因：{reason}\n"
                f"- 可以用 custom_growth_1_5 自行指定成長率後再算。\n")

    def generate_scorecard(self, stock_code: str, custom_growth_1_5: float = None, 
                           custom_discount: float = 10.0, current_price: float = None) -> str:
        """產生量化決策評分卡 (Quantitative Scorecard) - 強制整合台股即時現貨雙源行情"""
        # 即時市價強制校驗防線 (Real-Time Price Guard)
        rt_quote = get_realtime_quote(stock_code) or {}
        real_current_price = rt_quote.get("current_price")
        if not _is_finite_num(real_current_price) or real_current_price <= 0:
            raise RealtimePriceGuardError(f"[PRICE GUARD VIOLATION] 標的 {stock_code} 即時市價無效 ({real_current_price})")
        
        # 若外部指定之市價與真實即時市價偏離 > 10%，強制以即時真實市價為準並標記警報
        price = float(real_current_price)
        price_warning_str = ""
        if _is_finite_num(current_price) and current_price > 0:
            diff_pct = abs(current_price - price) / price * 100
            if diff_pct > 10.0:
                price_warning_str = f"【嚴重警報：外部傳入市價 {current_price} 元與即時現貨價 {price} 元偏離 {diff_pct:.1f}%，已自動校準為最新真實市價！】"
            else:
                price = float(current_price)

        # 1. 抓取真實數據
        val_data = self.client.get_per_share_valuation(stock_code)
        consensus = self.client.get_consensus_revisions(stock_code)
        contracts = self.client.get_contract_liabilities(stock_code)
        margins = self.client.get_revenue_and_margins(stock_code)
        bands = self.client.get_pe_pb_bands(stock_code)

        stock_name = rt_quote.get("stock_name") or val_data.get("stock_name") or consensus.get("stock_name") or stock_code
        metrics = val_data.get("metrics", {})

        # 2. 提取核心估值基數 (優先使用本業核心EPS，若有自由現金流則一併對照)
        core_eps = self._extract_metric(metrics, "本業EPS")
        total_eps = self._extract_metric(metrics, "每股EPS")
        fcf = self._extract_metric(metrics, "自由現金流")
        roe = self._extract_metric(metrics, "ROE")
        roic = self._extract_metric(metrics, "ROIC")

        base_param = core_eps if core_eps is not None else total_eps
        is_fcf = False
        if base_param is None or base_param <= 0:
            return self._insufficient(stock_code, stock_name, "沒有可用的 EPS（或 EPS 小於等於 0），DCF 無法計算")

        growth_1_5, growth_source = self._resolve_growth(custom_growth_1_5, consensus, val_data, base_param)
        if growth_1_5 is None:
            return self._insufficient(stock_code, stock_name, growth_source)

        # 3. 執行機構級兩階段 DCF 估值運算 (含二維敏感度矩陣與 Reverse DCF，以最新真實現價鎖定)
        dcf = self.client.calculate_advanced_dcf(
            base_param=base_param,
            growth_1_5=growth_1_5,
            growth_6_10=5.0,
            discount_rate=custom_discount,
            terminal_growth=2.0,
            current_price=price,
            stock_code=stock_code,
            is_fcf=is_fcf
        )

        # 4. 解析合約負債趨勢
        contract_q = (contracts or {}).get("latest_4_quarters") or {}
        contract_series = contract_q.get("合約負債") or []
        ratio_series = contract_q.get("合約負債佔季營收比重%") or []
        latest_contract = contract_series[-1] if contract_series else ("N/A", "無數據")
        latest_ratio = ratio_series[-1] if ratio_series else ("N/A", "無數據")

        # 5. 解析獲利三率趨勢
        margin_dict = (margins or {}).get("latest_quarterly_margins") or {}
        gm_series = margin_dict.get("毛利率%") or margin_dict.get("毛利率") or []
        om_series = margin_dict.get("營業利益率") or []
        latest_gm = gm_series[-1] if gm_series else ("N/A", "無數據")
        latest_om = om_series[-1] if om_series else ("N/A", "無數據")

        # 6. 編寫標準評分卡
        card = []
        rating_str, has_rating = self._resolve_rating(dcf, custom_growth_1_5, consensus)
        fair_val_str = _safe_val(dcf.get('fair_value'), '元')
        upside_str = _safe_pct(dcf.get('upside_potential_pct'))
        limit_down_str = "【跌停鎖死】" if rt_quote.get("is_limit_down") else ""
        chg_str = _safe_pct(rt_quote.get("change_pct"), default="0.00%")
        card.append(f"# 【量化決策評分卡】{stock_code} {stock_name} ({rating_str})")
        card.append(f"**即時現貨行情**：{price} 元 ({chg_str} {limit_down_str}，報價來源: {rt_quote.get('source')}, 時間: {rt_quote.get('trade_time')})")
        if price_warning_str:
            card.append(f"> **[PRICE GUARD ALERT]** {price_warning_str}")
        if has_rating:
            card.append(f"**模型核心**：正規化自由現金流/本業EPS折現 × 二維敏感度 | **DCF 合理價值**：{fair_val_str} | **潛在空間**：{upside_str}")
        else:
            card.append(f"**評級狀態**：無法人預估，不給買賣評級（請看個股體檢卡 `holdings.card`） | **歷史外推試算價值（僅供參考）**：{fair_val_str}")
        card.append("")

        card.append("---")
        card.append("### 一、 核心財務體質與品質檢驗 (Quality & Fundamentals)")
        card.append(f"- **基礎評價參數 (base_param)**：{base_param} 元（{'本業 EPS' if core_eps is not None else '近四季 EPS（含業外）'}）")
        card.append(f"- **每股本業EPS vs 全部EPS**：本業 {_safe_val(core_eps, '元')} / 全額 {_safe_val(total_eps, '元')} (業外影響程度：{round((total_eps - core_eps), 2) if total_eps and core_eps else '無'} 元)")
        card.append(f"- **每股自由現金流 (FCF/share)**：{_safe_val(fcf, '元')}")
        card.append(f"- **資本回報率**：ROE（{'近四季' if getattr(self.client, 'data_source', '') == 'public' else '年度'}）: {_safe_pct(roe)} | ROIC: {_safe_pct(roic)}")
        card.append(f"- **最新毛利率與營益率**：[{latest_gm[0]}] 毛利率 {_safe_pct(latest_gm[1])} | 營業利益率 {_safe_pct(latest_om[1])}")
        card.append("")
        card.append("---")
        card.append("### 二、 訂單能見度與法人盈餘修正動能 (Momentum & Contract Liabilities)")
        card.append(f"- **合約負債水位**：[{latest_contract[0]}] {_safe_val(latest_contract[1], '千元')} (佔單季營收比重：{_safe_pct(latest_ratio[1])})")
        card.append(f"- **法人共識預估值**：2026E EPS 平均 {_safe_val(consensus.get('consensus_avg_eps_2026'), '元')} | 2027E EPS 平均 {_safe_val(consensus.get('consensus_avg_eps_2027'), '元')}")
        card.append(f"- **法人 30 天 vs 90 天修正斜率**：{_safe_pct(consensus.get('revision_slope_30d_vs_90d_pct'), default='無顯著調整')}")
        card.append("")
        card.append("---")
        card.append("### 三、 機構級兩階段 DCF 估值與逆推市場預期 (Reverse DCF)")
        card.append(f"- **前 1~5 年預期複合成長率**：{growth_1_5}%（來源：{growth_source}） | **後 6~10 年過渡成長率**：5.0%")
        card.append(f"- **折現率 (WACC)**：{custom_discount}% | **永續成長率**：2.0%")
        card.append(f"- **現金流結構拆解**：前5年現值 {_safe_val(dcf.get('pv_1_5'), '元')} | 6~10年現值 {_safe_val(dcf.get('pv_6_10'), '元')} | 終值現值 {_safe_val(dcf.get('pv_terminal'), '元')} (終值佔比: {_safe_pct(dcf.get('terminal_share_pct'))})")
        card.append(f"- **市場隱含預期 (Reverse DCF)**：當前市價 {price} 元隱含未來 5 年複合年成長率為 **{_safe_pct(dcf.get('implied_market_g1_pct'))}**")
        if not has_rating:
            card.append("  ▶ **估值判定**：無法人預估，不以歷史成長率外推給評級（不確定性：高）。改採反推 DCF 對照歷史／同業基準線，完整估值足球場與三版本（白話／標準／專業）請執行 `python -X utf8 -m holdings.card " + stock_code + " --mode all`。")
        elif dcf.get('implied_market_g1_pct') is not None and dcf['implied_market_g1_pct'] < growth_1_5:
            card.append(f"  ▶ **Alpha 機會判定**：市場定價隱含成長率 ({_safe_pct(dcf['implied_market_g1_pct'])}) 低於假設成長率 ({growth_1_5}%，{growth_source})，可能被低估（假設成立才成立）。")
        else:
            card.append(f"  ▶ **風險預警**：市場定價隱含高成長預期，安全邊際相對受限。")
        card.append("")
        card.append("---")
        card.append("### 四、 二維敏感度矩陣 (WACC vs 1~5年複合成長率)")
        sens_matrix = dcf.get("sensitivity_matrix") or {}
        first_row = next(iter(sens_matrix.values()), None) if isinstance(sens_matrix, dict) else None
        if isinstance(first_row, dict) and first_row:
            card.append("| WACC \\ 成長率 | " + " | ".join([k.replace("g1_", "") for k in first_row.keys()]) + " |")
            card.append("| :--- | " + " | ".join([":---:" for _ in range(len(first_row))]) + " |")
            for wacc_label, g_dict in sens_matrix.items():
                if not isinstance(g_dict, dict):
                    continue
                row_str = f"| **{wacc_label.replace('WACC_', '')}** |"
                for g_label, val in g_dict.items():
                    v_dict = val if isinstance(val, dict) else {}
                    row_str += f" {_safe_val(v_dict.get('fair_value'), '元')} ({_safe_pct(v_dict.get('upside_pct'))}) |"
                card.append(row_str)
        else:
            card.append("> 提示：因缺乏核心評價基數，暫無法產出二維敏感度矩陣。")

        card.append("")
        card.append("---")
        card.extend(self._source_section(val_data, contracts, margins))

        return "\n".join(card)

    def generate_institutional_report(self, stock_code: str, custom_growth_1_5: float = None,
                                      custom_discount: float = 10.0, current_price: float = None) -> str:
        """產生買方機構級深度投資備忘錄 (Buy-Side Institutional IC Memo) - 100% 真實數據驅動"""
        # 調取全量 API
        val_data = self.client.get_per_share_valuation(stock_code)
        consensus = self.client.get_consensus_revisions(stock_code)
        contracts = self.client.get_contract_liabilities(stock_code)
        margins = self.client.get_revenue_and_margins(stock_code)
        dupont = self.client.get_dupont_analysis(stock_code)
        bands = self.client.get_pe_pb_bands(stock_code)
        pool = self.client.get_comparison_pool(stock_code)
        crash = self.client.get_crash_statistics(stock_code)

        stock_name = val_data.get("stock_name") or consensus.get("stock_name") or stock_code
        metrics = val_data.get("metrics", {})

        core_eps = self._extract_metric(metrics, "本業EPS")
        total_eps = self._extract_metric(metrics, "每股EPS")
        fcf = self._extract_metric(metrics, "自由現金流")
        ebitda = self._extract_metric(metrics, "EBITDA")
        roe = self._extract_metric(metrics, "ROE")
        roic = self._extract_metric(metrics, "ROIC")
        base_param = core_eps if core_eps is not None else total_eps
        if base_param is None or base_param <= 0:
            return self._insufficient(stock_code, stock_name, "沒有可用的 EPS（或 EPS 小於等於 0），DCF 無法計算")

        # 即時市價強制校驗防線 (Real-Time Price Guard)
        rt_quote = get_realtime_quote(stock_code) or {}
        real_current_price = rt_quote.get("current_price")
        if not _is_finite_num(real_current_price) or real_current_price <= 0:
            raise RealtimePriceGuardError(f"[PRICE GUARD VIOLATION] 標的 {stock_code} 即時市價無效 ({real_current_price})")
        
        # 若外部指定之市價與真實即時市價偏離 > 10%，強制以即時真實市價為準並標記警報
        price = float(real_current_price)
        price_warning_str = ""
        if _is_finite_num(current_price) and current_price > 0:
            diff_pct = abs(current_price - price) / price * 100
            if diff_pct > 10.0:
                price_warning_str = f"【警告：外部傳入市價 {current_price} 元與真實即時市價 {price} 元偏離 {diff_pct:.1f}%，系統強制鎖定真實市價！】"
            else:
                price = float(current_price)

        growth_1_5, growth_source = self._resolve_growth(custom_growth_1_5, consensus, val_data, base_param)
        if growth_1_5 is None:
            return self._insufficient(stock_code, stock_name, growth_source)

        dcf = self.client.calculate_advanced_dcf(
            base_param=base_param,
            growth_1_5=growth_1_5,
            growth_6_10=5.0,
            discount_rate=custom_discount,
            terminal_growth=2.0,
            current_price=price,
            stock_code=stock_code
        )


        memo = []
        rating_str, has_rating = self._resolve_rating(dcf, custom_growth_1_5, consensus)
        fair_val_str = _safe_val(dcf.get('fair_value'), '元')
        upside_str = _safe_pct(dcf.get('upside_potential_pct'))
        limit_down_str = "【跌停鎖死】" if rt_quote.get("is_limit_down") else ""
        chg_str = _safe_pct(rt_quote.get("change_pct"), default="0.00%")
        memo.append(f"# 【買方投委會深度投資備忘錄 (IC Memo)】{stock_code} {stock_name}")
        memo.append(f"**即時現貨行情**：{price} 元 ({chg_str} {limit_down_str}，報價來源: {rt_quote.get('source')}, 時間: {rt_quote.get('trade_time')})")
        if price_warning_str:
            memo.append(f"> **[PRICE GUARD ALERT]** {price_warning_str}")
        if has_rating:
            memo.append(f"**審查機構**：多空對沖基金投審會 | **評級定調**：{rating_str} | **DCF 基準合理價**：{fair_val_str} | **市價折溢價**：{upside_str}")
        else:
            memo.append(f"**審查機構**：多空對沖基金投審會 | **評級定調**：{rating_str} | **歷史外推試算價（僅供參考）**：{fair_val_str}")
        memo.append("")
        memo.append("---")
        memo.append("## 一、 投資論點與核心變更邊界 (Investment Thesis & Falsification Criteria)")
        memo.append(f"1. **核心假說與獲利基底**：{stock_name} 當前估值採用的核心獲利基底為 {_safe_val(base_param, '元/股')}（是否具備護城河與定價權需搭配毛利率趨勢、同業比較與質化研究驗證）。")
        if has_rating:
            memo.append(f"2. **市場隱含預期 vs 實際動能**：市價目前僅反映 {_safe_pct(dcf.get('implied_market_g1_pct'))} 的 5 年年化成長，低於假設成長率 {growth_1_5}%（{growth_source}）。")
        else:
            memo.append(f"2. **市場隱含預期**：市價隱含 5 年年化成長率 {_safe_pct(dcf.get('implied_market_g1_pct'))}（無法人預估，不做估值評級，請看體檢卡）。")
        memo.append("3. **反證證偽條件 (Exit Triggers)**：")
        memo.append("   - 若連續兩季合約負債金額出現 > 15% 衰退且未轉化為營業收入。")
        memo.append("   - 若單季營業利益率跌破近四季低點且同業毛利率未見同步下滑（代表競爭力流失而非產業系統風險）。")
        memo.append("   - 若法人共識連續 3 個月調降未來兩年 EPS 預估逾 10%。")
        memo.append("")
        memo.append("---")
        memo.append("## 二、 財務三表與深度會計稽核 (Forensic Accounting & Quality of Earnings)")
        memo.append(f"- **本業獲利純度**：本業 EPS {_safe_val(core_eps, '元')} / 總體 EPS {_safe_val(total_eps, '元')} (非經常性損益佔比: {round(((total_eps - core_eps) / total_eps)*100, 2) if total_eps and core_eps else 0}%)")
        memo.append(f"- **真實現金造血能力**：每股自由現金流為 {_safe_val(fcf, '元')}，每股 EBITDA 為 {_safe_val(ebitda, '元')}。")
        memo.append(f"- **資本使用效率**：ROE: {_safe_pct(roe)} | ROIC: {_safe_pct(roic)}")
        memo.append("")
        memo.append("### 近四季獲利能力 (Revenue & Margin Trend)")
        for acc, series in ((margins or {}).get("latest_quarterly_margins") or {}).items():
            memo.append(f"- **{acc}**：" + " -> ".join([f"{q}: {val}" for q, val in (series or [])]))
        memo.append("")
        memo.append("### 杜邦分析四因子 (DuPont Analysis)")
        for acc, series in ((dupont or {}).get("latest_dupont_factors") or {}).items():
            memo.append(f"- **{acc}**：" + " -> ".join([f"{q}: {val}" for q, val in (series or [])]))
        memo.append("")
        memo.append("---")
        memo.append("## 三、 訂單能見度與同業競爭態勢 (Contract Liabilities & Cross-Sectional Peers)")
        memo.append("### 合約負債（預收款）滾動四季趨勢")
        for acc, series in ((contracts or {}).get("latest_4_quarters") or {}).items():
            memo.append(f"- **{acc}**：" + " -> ".join([f"{q}: {val}" for q, val in (series or [])]))
        memo.append("")
        memo.append(f"### 所屬產業族群與同儕群體 ({(pool or {}).get('main_industry', '同業')})")
        peer_list = [p if isinstance(p, str) else f"{p.get('stock_code', '')} {p.get('stock_name', '')}" for p in ((pool or {}).get("peers") or [])[:8]]
        memo.append(f"- **核心同儕標的代碼**：" + ", ".join(peer_list))
        memo.append("")
        memo.append("---")
        memo.append("## 四、 二維敏感度矩陣與下檔情境壓力測試 (Stress Testing & Sensitivity)")
        memo.append(f"- **加權平均資金成本 (WACC)**：{custom_discount}% | **永續終值成長率**：2.0%")
        fv = dcf.get("fair_value")
        pv15 = dcf.get("pv_1_5")
        pv610 = dcf.get("pv_6_10")
        pv15_pct = f"{round((pv15 / fv) * 100, 1)}%" if (_is_finite_num(pv15) and _is_finite_num(fv) and fv > 0) else "未揭露"
        pv610_pct = f"{round((pv610 / fv) * 100, 1)}%" if (_is_finite_num(pv610) and _is_finite_num(fv) and fv > 0) else "未揭露"
        memo.append(f"- **前 5 年現金流現值**：{_safe_val(pv15, '元')} ({pv15_pct})")
        memo.append(f"- **6~10 年過渡現值**：{_safe_val(pv610, '元')} ({pv610_pct})")
        memo.append(f"- **永續終值現值**：{_safe_val(dcf.get('pv_terminal'), '元')} ({_safe_pct(dcf.get('terminal_share_pct'))})")
        memo.append("")
        memo.append("### 估值敏感度二維分佈表 (WACC vs 1~5年 CAGR)")
        sens_matrix = dcf.get("sensitivity_matrix") or {}
        first_row = next(iter(sens_matrix.values()), None) if isinstance(sens_matrix, dict) else None
        if isinstance(first_row, dict) and first_row:
            memo.append("| WACC \\ 成長率 | " + " | ".join([k.replace("g1_", "") for k in first_row.keys()]) + " |")
            memo.append("| :--- | " + " | ".join([":---:" for _ in range(len(first_row))]) + " |")
            for wacc_label, g_dict in sens_matrix.items():
                if not isinstance(g_dict, dict):
                    continue
                row_str = f"| **{wacc_label.replace('WACC_', '')}** |"
                for g_label, val in g_dict.items():
                    v_dict = val if isinstance(val, dict) else {}
                    up_raw = v_dict.get('upside_pct')
                    up_cell = f"{up_raw}%" if _is_finite_num(up_raw) else "未揭露"
                    row_str += f" {_safe_val(v_dict.get('fair_value'), '元')} ({up_cell}) |"
                memo.append(row_str)
        else:
            memo.append("> 提示：因缺乏核心評價基數，暫無法產出二維敏感度矩陣。")
        memo.append("")
        memo.append("---")
        memo.extend(self._source_section(val_data, contracts, margins))

        return "\n".join(memo)

if __name__ == "__main__":
    reporter = UAnalyzeReporter()
    print("Testing generate_scorecard for 2467...")
    card = reporter.generate_scorecard("2467")
    print(card[:500])
