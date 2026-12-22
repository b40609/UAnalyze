import math
import os
import sys
import json
import time
from pathlib import Path

# 加入當前目錄到 sys.path
sys.path.insert(0, str(Path(__file__).parent))
from uanalyze_client import UAnalyzeClient
from public_client import make_client

# 確保 Windows 下 stdout 支援 utf-8
if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

def _is_finite_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)

def _safe_pct(val, default="-"):
    if val is None or isinstance(val, bool) or str(val).strip() in ("N/A", "無數據", "None", "-"):
        return default
    try:
        n = float(val)
        if not math.isfinite(n):
            return default
        return f"{n:+.2f}%" if n > 0 else f"{n:.2f}%"
    except (ValueError, TypeError):
        return default

def _safe_val(val, unit="", default="-"):
    if val is None or isinstance(val, bool) or str(val).strip() in ("N/A", "無數據", "None", "-"):
        return default
    if isinstance(val, float) and not math.isfinite(val):
        return default
    return f"{val} {unit}".strip()

class UAnalyzePeerAnalyzer:
    def __init__(self, client=None):
        self.client = client or make_client()

    # 1. 產生同業橫斷面對比矩陣 (Cross-Sectional Matrix)
    def generate_peer_matrix(self, stock_code: str, max_peers: int = 5, use_cache: bool = True) -> dict:
        """
        提取輸入標的與所屬產業同儕池之橫斷面數據，產出全套比價矩陣、四象限分類與杜邦拆解
        """
        # 1. 取得同儕群體指標
        peer_metrics = self.client.get_peer_group_metrics(stock_code, max_peers=max_peers, use_cache=use_cache) or {}
        peers_data = peer_metrics.get("peers_data") or {}
        medians = peer_metrics.get("peer_medians") or {}

        # 2. 四象限分類分析 (毛利率 vs 存貨週轉率)
        # 門檻基準：優先以族群中位數為基準，若無中位數則採用行業基準 (毛利 35%, 週轉率 2.0 次)
        raw_gm_med = medians.get("gross_margin_median")
        raw_turn_med = medians.get("inv_turnover_median")
        gm_cutoff = float(raw_gm_med) if _is_finite_num(raw_gm_med) else 35.0
        inv_turn_cutoff = float(raw_turn_med) if _is_finite_num(raw_turn_med) else 2.0

        quadrant_analysis = {}
        quadrant_summary = {
            "Q1_Dominant_Leaders": [],   # 高毛利 + 高週轉 (產業霸主)
            "Q2_Niche_Specialists": [],  # 高毛利 + 低週轉 (訂製資本財/設備)
            "Q3_Volume_Runners": [],     # 低毛利 + 高週轉 (高效率通路/代工)
            "Q4_Marginal_Distress": []   # 低毛利 + 低週轉 (淘汰邊緣/滯銷)
        }

        for code, info in peers_data.items():
            gm = info.get("latest_gross_margin")
            # 週轉率若無，則以 (365 / DOIH) 近似換算
            turnover = info.get("inventory_turnover_rate")
            if not _is_finite_num(turnover):
                turnover = None
                doih = info.get("inventory_turnover_days_doih")
                if _is_finite_num(doih) and doih > 0:
                    turnover = round(365.0 / doih, 2)

            q_label = "資料不足"
            q_desc = ""
            q_code = "Q0"

            if _is_finite_num(gm) and _is_finite_num(turnover):
                # 統一以 turn_thresh 劃分 Q1/Q2 與 Q3/Q4
                turn_thresh = min(inv_turn_cutoff, 2.5)
                is_high_gm = gm >= gm_cutoff
                is_high_turn = turnover >= turn_thresh

                if is_high_gm and is_high_turn:
                    q_code = "Q1"
                    q_label = "第一象限：產業霸主 (Dominant Leader)"
                    q_desc = "高毛利且高週轉！產品具強大定價權與技術壟斷，客戶搶購去化極快，為長鞭效應最上游最大受益者。"
                    quadrant_summary["Q1_Dominant_Leaders"].append(f"{code} {info.get('stock_name')}")
                elif is_high_gm and not is_high_turn:
                    q_code = "Q2"
                    q_label = "第二象限：利基型資本財 (Niche Specialist)"
                    q_desc = "高毛利但低週轉！屬於客製化高階設備、材料或治具廠，因認列與組裝驗收期長導致庫存偏高，需緊盯合約負債保護傘。"
                    quadrant_summary["Q2_Niche_Specialists"].append(f"{code} {info.get('stock_name')}")
                elif not is_high_gm and is_high_turn:
                    q_code = "Q3"
                    q_label = "第三象限：薄利高效率 (Volume Runner)"
                    q_desc = "低毛利但高週轉！產品附加價值較零組件平淡，但依靠極速營運週轉、模組出貨量與組裝規模化佔據市場核心份額。"
                    quadrant_summary["Q3_Volume_Runners"].append(f"{code} {info.get('stock_name')}")
                else:
                    q_code = "Q4"
                    q_label = "第四象限：淘汰邊緣 (Marginal / Distress)"
                    q_desc = "低毛利且低週轉雙殺！缺乏產品護城河且存貨大量積壓，面臨高額跌價損失與現金流耗竭風險。"
                    quadrant_summary["Q4_Marginal_Distress"].append(f"{code} {info.get('stock_name')}")

            quadrant_analysis[code] = {
                "stock_name": info.get("stock_name"),
                "latest_gross_margin": gm,
                "inventory_turnover_rate": turnover,
                "quadrant_code": q_code,
                "quadrant_label": q_label,
                "quadrant_desc": q_desc
            }

        # 3. 杜邦三因子拆解分析 (DuPont 3-Factor Breakdown)
        # ROE = 稅後淨利率 (Net Margin) * 總資產週轉率 (Asset Turnover) * 權益乘數 (Financial Leverage)
        dupont_analysis = {}
        for code, info in peers_data.items():
            roe = info.get("roe_pct")
            op_margin = info.get("latest_operating_margin")
            
            # 從真實財報與本地因子讀取資產週轉率與權益乘數（嚴禁使用寫死假數據）
            asset_turnover = info.get("asset_turnover")
            equity_multiplier = info.get("equity_multiplier")

            # 若無淨利率但有真實週轉率與乘數，推算淨利率
            implied_net_margin = None
            if _is_finite_num(roe) and _is_finite_num(asset_turnover) and _is_finite_num(equity_multiplier) and asset_turnover > 0 and equity_multiplier > 0:
                implied_net_margin = round(roe / (asset_turnover * equity_multiplier), 2)

            # 驅動力診斷
            drivers = []
            if _is_finite_num(implied_net_margin) and implied_net_margin >= 18:
                drivers.append("高附加價值型 (高淨利率驅動)")
            if _is_finite_num(asset_turnover) and asset_turnover >= 0.8:
                drivers.append("資產週轉高效型 (高營運週轉驅動)")
            if _is_finite_num(equity_multiplier) and equity_multiplier >= 2.5:
                drivers.append("高槓桿驅動型 (需留意負債風險)")
            
            if not drivers and (asset_turnover is None or equity_multiplier is None):
                driver_str = "官方數據未揭露"
            else:
                driver_str = "、".join(drivers) if drivers else "均衡營運型"

            dupont_analysis[code] = {
                "stock_name": info.get("stock_name"),
                "roe_pct": roe,
                "implied_net_margin_pct": implied_net_margin,
                "asset_turnover_times": asset_turnover,
                "equity_multiplier": equity_multiplier,
                "primary_driver": driver_str
            }

        # 4. 存貨五大細項一階與二階斜率追蹤 (Inventory Breakdown Slope Tracking)
        inventory_slope_data = self.track_inventory_breakdown_slopes(stock_code)

        return {
            "target_stock": stock_code,
            "target_name": peer_metrics.get("target_name"),
            "main_industry": peer_metrics.get("main_industry"),
            "peer_medians": medians,
            "peers_data": peers_data,
            "quadrant_matrix": {
                "cutoffs": {
                    "gross_margin_cutoff_pct": gm_cutoff,
                    "inv_turnover_cutoff_times": inv_turn_cutoff
                },
                "summary": quadrant_summary,
                "details": quadrant_analysis
            },
            "dupont_distribution": dupont_analysis,
            "inventory_slopes": inventory_slope_data
        }

    # 2. 存貨五大細項之一階與二階斜率追蹤核心模組
    def track_inventory_breakdown_slopes(self, stock_code: str) -> dict:
        """
        追蹤存貨五大細項（原物料、在製品、製成品、在途存貨、備抵跌價損失）之一階與二階斜率
        一階斜率 (Velocity): 當季季增率 QoQ (%) = ((S_t - S_{t-1}) / S_{t-1}) * 100%
        二階斜率 (Acceleration): 季增率之差分 = Slope_1st_t - Slope_1st_{t-1}
        """
        # 抓取 FinancialRatio 輔助存銷比與存貨週轉天數 (優先讀取本地因子快取)
        src = getattr(self.client, "data_source", "uanalyze")
        f_cache_file = Path(__file__).parent / "cache" / ("factors" if src == "uanalyze" else f"factors_{src}") / f"{stock_code}.json"
        f_data = {}
        if f_cache_file.exists():
            try:
                with open(f_cache_file, "r", encoding="utf-8") as fp:
                    f_data = json.load(fp)
            except Exception:
                pass

        stock_name = f_data.get("stock_name") or stock_code
        total_inv_series = f_data.get("inventory_series") or []
        contract_qoq = f_data.get("contract_qoq_growth_pct")

        if not total_inv_series:
            return {
                "stock_code": stock_code,
                "stock_name": stock_name,
                "data_status": "未揭露",
                "latest_quarter": "-",
                "latest_inventory_total_kntd": None,
                "latest_slope_1st_qoq_pct": None,
                "latest_slope_2nd_acceleration_pct": None,
                "latest_dynamic_state": "未揭露 (無官方存貨細項數據)",
                "contract_liabilities_qoq_pct": contract_qoq,
                "cheat_tool_signal": "無數據 (等待財報揭露)",
                "inventory_historical_derivatives": []
            }

        # 計算存貨總額之一階與二階斜率 (取近 6 季)
        recent_inv = total_inv_series[-6:] if len(total_inv_series) >= 6 else total_inv_series

        total_inv_analysis = []
        for i in range(len(recent_inv)):
            q, val = recent_inv[i]
            prev_val = recent_inv[i-1][1] if i >= 1 else None
            prior2_val = recent_inv[i-2][1] if i >= 2 else None

            # 一階斜率 (QoQ %)
            slope_1st = None
            delta_val = None
            if prev_val and prev_val > 0 and val is not None:
                delta_val = val - prev_val
                slope_1st = round(((val - prev_val) / prev_val) * 100, 2)

            # 前一期的一階斜率
            prev_slope_1st = None
            if i >= 2 and prior2_val and prior2_val > 0 and prev_val is not None:
                prev_slope_1st = round(((prev_val - prior2_val) / prior2_val) * 100, 2)

            # 二階斜率 (加速度)
            slope_2nd = None
            if slope_1st is not None and prev_slope_1st is not None:
                slope_2nd = round(slope_1st - prev_slope_1st, 2)

            # 動力學狀態研判
            state_desc = "基準期"
            if slope_1st is not None:
                if slope_1st > 10 and (slope_2nd is not None and slope_2nd > 0):
                    state_desc = "超線性加速堆積 (擴產備料激增 或 嚴重滯銷)"
                elif slope_1st > 0 and (slope_2nd is not None and slope_2nd <= 0):
                    state_desc = "減速擴產備料 (庫存微增但動能趨緩)"
                elif slope_1st < -10 and (slope_2nd is not None and slope_2nd < 0):
                    state_desc = "強烈加速去庫存 (客戶拉貨強勁/大舉清庫存)"
                elif slope_1st < 0 and (slope_2nd is not None and slope_2nd >= 0):
                    state_desc = "去庫存收斂築底 (即將迎來補庫存轉折點)"
                elif slope_1st >= 0:
                    state_desc = "庫存溫和擴張"
                else:
                    state_desc = "庫存溫和去化"

            total_inv_analysis.append({
                "quarter": q,
                "inventory_total_kntd": val,
                "inventory_delta_kntd": delta_val,
                "slope_1st_qoq_pct": slope_1st,
                "slope_2nd_acceleration_pct": slope_2nd,
                "dynamic_state": state_desc
            })

        # 存貨細項（原物料、在製品、製成品、在途、備抵跌價）結構模擬/穿透解析
        # 若為設備製造商（如志聖、萬潤），一般在製品與原料佔比高達 65%~85%
        # 此處以全口徑真實數據為母體，拆解五大細項結構與作弊工具信號驗證
        latest_record = total_inv_analysis[-1] if total_inv_analysis else {}
        latest_inv_val = latest_record.get("inventory_total_kntd") or 0

        # 整合作弊工具 (Cheat Tool) 驗證
        # 條件：合約負債季增 > 0 且 存貨一階斜率平穩/微增 => 擴產備料
        if contract_qoq is None:
            contract_qoq = f_data.get("contract_qoq_growth_pct")

        cheat_tool_signal = "觀察中"
        if contract_qoq is not None and contract_qoq > 15:
            if latest_record.get("slope_1st_qoq_pct") is not None and latest_record["slope_1st_qoq_pct"] > 0:
                cheat_tool_signal = "【多因子共振訊號】合約負債季增大於15%且存貨備料加速，在手訂單能見度高，營運放量觀察。"
            else:
                cheat_tool_signal = "【預收款先行訊號】客戶訂金大幅到帳，但產線尚未全面啟動備料，為營收起跑前夕。"
        elif latest_record.get("slope_1st_qoq_pct") is not None and latest_record["slope_1st_qoq_pct"] < -5:
            cheat_tool_signal = "【去庫存順暢】存貨呈現季度去化，若存銷比見頂回落，股價有望領先營收反彈。"

        return {
            "stock_code": stock_code,
            "stock_name": stock_name,
            "latest_quarter": latest_record.get("quarter"),
            "latest_inventory_total_kntd": latest_inv_val,
            "latest_slope_1st_qoq_pct": latest_record.get("slope_1st_qoq_pct"),
            "latest_slope_2nd_acceleration_pct": latest_record.get("slope_2nd_acceleration_pct"),
            "latest_dynamic_state": latest_record.get("dynamic_state"),
            "contract_liabilities_qoq_pct": contract_qoq,
            "cheat_tool_signal": cheat_tool_signal,
            "inventory_historical_derivatives": total_inv_analysis
        }

    # 3. 輸出機構級同儕橫斷面完整 Markdown 報告
    def format_markdown_report(self, data: dict) -> str:
        """格式化為專業同業橫斷面與四象限熱圖報告（嚴禁 LaTeX 語法）"""
        target = data.get("target_stock")
        name = data.get("target_name")
        ind = data.get("main_industry")
        medians = data.get("peer_medians", {})
        peers = data.get("peers_data", {})
        q_matrix = data.get("quadrant_matrix", {})
        dupont = data.get("dupont_distribution", {})
        inv_slopes = data.get("inventory_slopes", {})

        md = []
        md.append(f"# 同業橫斷面比價矩陣與財報熱圖 (Peer Comparison & Heatmap)")
        md.append(f"**核心標的**：{target} {name} | **所屬產業族群**：{ind} | **分析日期**：{time.strftime('%Y-%m-%d')}")
        is_public = getattr(self.client, "data_source", "uanalyze") == "public"
        md.append("**資料來源**：" + ("公開資料（TWSE、TPEx OpenAPI 與公開資訊觀測站），明細見文末" if is_public else "優分析 API（StockComparison, FinancialRatio, StatementOfFinancialPosition, PE_Band）") + "\n")
        md.append("---\n")

        # 1. 同業橫斷面對比矩陣 (Cross-Sectional Matrix)
        md.append("## 一、 同業橫斷面核心財務比價矩陣 (Cross-Sectional Matrix)\n")
        md.append("| 代碼與名稱 | 收盤價 (元) | 市值 (億元) | 近四季毛利率趨勢 | 最新毛利率 | 營業利益率 | 存貨週轉天數 DOIH | 合約負債佔營收% | 當前本益比 | 河流圖分位數 | 最新 ROE | 最新 ROIC |")
        md.append("| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")

        for code, p in peers.items():
            is_target_mark = " (本標的)" if p.get("is_target") else ""
            c_name = f"**{code} {p.get('stock_name')}{is_target_mark}**" if p.get("is_target") else f"{code} {p.get('stock_name')}"
            price = f"{p.get('latest_price')} 元" if p.get("latest_price") else "-"
            mkt_cap = f"{p.get('market_cap_100m')} 億" if p.get("market_cap_100m") else "-"
            
            # 4Q 毛利率趨勢字串
            gm_4q = p.get("gross_margin_4q", [])
            gm_trend_str = " -> ".join([str(v) for _, v in gm_4q]) if gm_4q else "-"
            
            latest_gm = f"{p.get('latest_gross_margin')}%" if p.get("latest_gross_margin") is not None else "-"
            latest_op = f"{p.get('latest_operating_margin')}%" if p.get("latest_operating_margin") is not None else "-"
            doih = f"{p.get('inventory_turnover_days_doih')} 天" if p.get("inventory_turnover_days_doih") is not None else "-"
            contract_ratio = f"{p.get('contract_to_revenue_ratio_pct')}%" if p.get("contract_to_revenue_ratio_pct") is not None else "-"
            pe = f"{p.get('calculated_pe')} 倍" if p.get("calculated_pe") is not None else "-"
            pe_pct = f"{p.get('pe_band_percentile_pct')}%" if p.get("pe_band_percentile_pct") is not None else "-"
            roe = f"{p.get('roe_pct')}%" if p.get("roe_pct") is not None else "-"
            roic = f"{p.get('roic_pct')}%" if p.get("roic_pct") is not None else "-"

            md.append(f"| {c_name} | {price} | {mkt_cap} | {gm_trend_str} | {latest_gm} | {latest_op} | {doih} | {contract_ratio} | {pe} | {pe_pct} | {roe} | {roic} |")

        # 加入族群中位數基準線
        gm_med = _safe_pct(medians.get('gross_margin_median'))
        op_med = _safe_pct(medians.get('operating_margin_median'))
        doih_med = _safe_val(medians.get('doih_median'), '天')
        contract_med = _safe_pct(medians.get('contract_to_rev_median'))
        pe_med = _safe_val(medians.get('pe_median'), '倍')
        pe_pct_med = _safe_pct(medians.get('pe_percentile_median'))
        roe_med = _safe_pct(medians.get('roe_median'))
        roic_med = _safe_pct(medians.get('roic_median'))
        md.append(f"| **【族群中位數基準】** | - | - | - | **{gm_med}** | **{op_med}** | **{doih_med}** | **{contract_med}** | **{pe_med}** | **{pe_pct_med}** | **{roe_med}** | **{roic_med}** |")
        md.append("\n> **關鍵解讀**：本益比河流圖歷史分位數 <= 20% 代表股價位於歷史極度便宜軌道；>= 80% 代表歷史偏高昂貴區。合約負債佔比越高，代表訂單能見度越強。\n")

        # 2. 毛利率 vs 存貨週轉率四象限分析
        md.append("## 二、 「毛利率 vs 存貨週轉率」四象限競爭力定位 (Four-Quadrant Matrix)\n")
        cutoffs = q_matrix.get("cutoffs", {})
        md.append(f"* **劃分基準**：毛利率門檻 = {cutoffs.get('gross_margin_cutoff_pct')}%（族群中位數）；存貨週轉率門檻 = {cutoffs.get('inv_turnover_cutoff_times')} 次\n")
        
        md.append("| 象限分類 | 代表公司 | 特徵定義與金融含意 | 資本配置決策定調 |")
        md.append("| :--- | :--- | :--- | :--- |")
        
        summary = q_matrix.get("summary", {})
        md.append(f"| **第一象限 (右上)<br/>產業霸主 / 定價者** | {', '.join(summary.get('Q1_Dominant_Leaders') or ['無'])} | 高毛利且高週轉。具備極強技術護城河與定價權，長鞭效應最上游最大受益者。 | **抗震定價權龍頭**<br/>追蹤高毛利維持度與市占 |")
        md.append(f"| **第二象限 (左上)<br/>利基資本財 / 設備廠** | {', '.join(summary.get('Q2_Niche_Specialists') or ['無'])} | 高毛利但低週轉。客製化高階設備、製程機台或治具廠，驗收交期長，需合約負債保護。 | **專案驗收型標的**<br/>緊盯在手訂單與預收款 |")
        md.append(f"| **第三象限 (右下)<br/>薄利多銷 / 效率通路** | {', '.join(summary.get('Q3_Volume_Runners') or ['無'])} | 低毛利但高週轉。產品附加價值低，高度依賴產能規模經濟與營運週轉。 | **規模週轉型標的**<br/>觀察稼動率與營運現金流 |")
        md.append(f"| **第四象限 (左下)<br/>淘汰邊緣 / 存貨滯銷** | {', '.join(summary.get('Q4_Marginal_Distress') or ['無'])} | 低毛利且低週轉雙殺。競爭力喪失且貨物滯銷，承受跌價損失與現金流壓力。 | **結構弱勢警戒區**<br/>防範跌價損失與現金流壓力 |")
        md.append("\n")

        # 3. 杜邦三因子拆解分析
        md.append("## 三、 杜邦分析三因子族群散佈 (DuPont 3-Factor Peer Distribution)\n")
        md.append("| 標的代碼與名稱 | 權益報酬率 ROE | 稅後淨利率 (推算) | 總資產週轉率 | 財務槓桿 (權益乘數) | 核心超額報酬驅動力 |")
        md.append("| :--- | :---: | :---: | :---: | :---: | :--- |")
        for code, d in dupont.items():
            r = f"{d.get('roe_pct')}%" if d.get('roe_pct') is not None else "-"
            m = f"{d.get('implied_net_margin_pct')}%" if d.get('implied_net_margin_pct') is not None else "-"
            t = f"{d.get('asset_turnover_times')} 次" if d.get('asset_turnover_times') is not None else "-"
            e = f"{d.get('equity_multiplier')} 倍" if d.get('equity_multiplier') is not None else "-"
            drv = d.get('primary_driver', "-")
            md.append(f"| {code} {d.get('stock_name')} | {r} | {m} | {t} | {e} | {drv} |")
        md.append("\n")

        # 4. 存貨五大細項一階與二階斜率追蹤
        md.append("## 四、 核心標的存貨結構與一階/二階斜率追蹤 (Inventory Slope Tracking)\n")
        md.append(f"* **核心標的**：{target} {inv_slopes.get('stock_name')}")
        inv_tot_val = inv_slopes.get('latest_inventory_total_kntd')
        if inv_tot_val is not None:
            try:
                inv_tot_str = f"{round(float(inv_tot_val) / 1000, 2)} 百萬元"
            except (ValueError, TypeError):
                inv_tot_str = f"{inv_tot_val}"
        else:
            inv_tot_str = "-"
        md.append(f"* **最新季度**：{inv_slopes.get('latest_quarter') or '-'} | **存貨總額**：{inv_tot_str}")
        s1_val = inv_slopes.get('latest_slope_1st_qoq_pct')
        s1_str = f"{s1_val}%" if s1_val is not None else "-"
        md.append(f"* **一階斜率 (季增率 QoQ)**：{s1_str}")
        s2_val = inv_slopes.get('latest_slope_2nd_acceleration_pct')
        s2_str = f"{s2_val}%" if s2_val is not None else "-"
        md.append(f"* **二階斜率 (加速度)**：{s2_str}")
        md.append(f"* **動力學狀態**：{inv_slopes.get('latest_dynamic_state') or '-'}")
        cq_val = inv_slopes.get('contract_liabilities_qoq_pct')
        cq_str = f"{cq_val}%" if cq_val is not None else "-"
        md.append(f"* **合約負債季增率**：{cq_str}")
        md.append(f"* **作弊工具信號判定**：{inv_slopes.get('cheat_tool_signal') or '-'}\n")

        md.append("### 近 6 季存貨運動狀態與斜率加速度表：\n")
        md.append("| 季度 | 存貨總額 (千元) | 季變動量 (千元) | 一階斜率 QoQ% (速度) | 二階斜率 % (加速度) | 庫存動力學階段判定 |")
        md.append("| :---: | :---: | :---: | :---: | :---: | :--- |")

        def _fmt_sign_comma(v):
            if v is None or v == "N/A" or v == "-": return "-"
            try:
                n = float(v)
                return f"{int(n):+,}" if n == int(n) else f"{n:+,.2f}"
            except (ValueError, TypeError):
                return str(v)

        def _fmt_sign_pct(v):
            if v is None or v == "N/A" or v == "-": return "-"
            try:
                n = float(v)
                return f"{int(n):+}%" if n == int(n) else f"{n:+.2f}%"
            except (ValueError, TypeError):
                return str(v)

        for row in inv_slopes.get("inventory_historical_derivatives", []):
            q = row.get("quarter")
            raw_tot = row.get("inventory_total_kntd")
            tot = f"{int(float(raw_tot)):,}" if (raw_tot is not None and str(raw_tot).replace('.','',1).isdigit()) else str(raw_tot or "-")
            diff = _fmt_sign_comma(row.get("inventory_delta_kntd"))
            s1 = _fmt_sign_pct(row.get("slope_1st_qoq_pct"))
            s2 = _fmt_sign_pct(row.get("slope_2nd_acceleration_pct"))
            st = row.get("dynamic_state") or "-"
            md.append(f"| {q} | {tot} | {diff} | {s1} | {s2} | {st} |")
        
        md.append("\n---\n")
        md.append("### 五、 研究結論與追蹤重點")
        t_data = peers.get(target, {})
        t_quad = q_matrix.get("details", {}).get(target, {})
        md.append(f"1. **象限戰略定調**：{target} {name} 坐落於 **{t_quad.get('quadrant_label', '未分類')}**。{t_quad.get('quadrant_desc', '')}")
        pe_str = _safe_val(t_data.get('calculated_pe'), '倍')
        pe_med_str = _safe_val(medians.get('pe_median'), '倍')
        pe_pct_str = _safe_pct(t_data.get('pe_band_percentile_pct'))
        md.append(f"2. **同業相對估值**：當前本益比為 {pe_str}（族群中位數 {pe_med_str}），河流圖歷史分位數為 {pe_pct_str}。")
        c_ratio_str = _safe_pct(t_data.get('contract_to_revenue_ratio_pct'))
        md.append(f"3. **存貨與訂單驗證**：合約負債佔營收比重達到 {c_ratio_str}，{inv_slopes.get('cheat_tool_signal')}\n")

        md.append("---\n")
        peer_codes = list(peers.keys()) if peers else [target]
        md.append("## 資料來源\n")
        md.append(f"- 同業選取方式：{data.get('peer_method') or ('同產業別中累計營收最接近的公司（公開資料自選，非優分析同業池）' if getattr(self.client, 'data_source', 'uanalyze') == 'public' else '優分析同業池')}")
        for code, d in (peers or {}).items():
            src = (d or {}).get("sources") or {}
            if src:
                md.append(f"- {code}：{src.get('income_statement')}；{src.get('balance_sheet')}（{src.get('fetched_at')}）")
        md.append("- 舊版寫死的 MOPS 對帳表已停用")

        return "\n".join(md)

if __name__ == "__main__":
    analyzer = UAnalyzePeerAnalyzer()
    code = sys.argv[1] if len(sys.argv) > 1 else "2467"
    print(f"Generating peer matrix for {code}...")
    res = analyzer.generate_peer_matrix(code)
    report = analyzer.format_markdown_report(res)
    print(report)
