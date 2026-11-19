import os
import sys
import json
import ssl
import urllib.request
import urllib.parse
from pathlib import Path

# 讀取 .env 檔案
def load_env():
    env_path = Path(__file__).parent / ".env"
    if not env_path.exists():
        env_path = Path(__file__).parent.parent / ".env"
    
    if env_path.exists():
        with open(env_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    os.environ[k.strip()] = v.strip()

load_env()
TOKEN = os.getenv("UANALYZE_TOKEN", "")

class UAnalyzeClient:
    def __init__(self, token=None):
        self.token = token or TOKEN
        self.ctx = ssl._create_unverified_context()
        self.base_headers = {
            "Accept": "application/json, text/plain, */*",
            "Authorization": f"Bearer {self.token}",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
            "Referer": "https://pro.uanalyze.com.tw/",
            "Origin": "https://pro.uanalyze.com.tw"
        }

    def _get(self, url):
        req = urllib.request.Request(url, headers=self.base_headers, method="GET")
        try:
            with urllib.request.urlopen(req, context=self.ctx, timeout=15) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return {"error": f"HTTP {e.code}: {e.reason}", "url": url}
        except Exception as e:
            return {"error": str(e), "url": url}

    def _get_cronjob(self, endpoint: str, stock_code: str):
        url = f"https://cronjob.uanalyze.com.tw/data_fetch/api/{endpoint}/{stock_code}"
        return self._get(url)

    # 1. 每股評價指標 (含自由現金流、本業EPS、正規化EBITDA、ROE、ROIC)
    def get_per_share_valuation(self, stock_code: str):
        """取得官方折現模型專用每股財務數據"""
        res = self._get_cronjob("PerShareValueForValuationModel", stock_code)
        if "data" not in res or "data" not in res["data"]:
            return {"error": "No valuation data available", "raw": res}
        
        parsed = {}
        for row in res["data"]["data"]:
            title = row.get("row_title_left", "")
            parsed[title] = {k: v for k, v in row.items() if k.startswith("D") or k == "row_title_left"}
        return {
            "stock_code": stock_code,
            "stock_name": res["data"].get("stock_name", ""),
            "metrics": parsed
        }

    # 2. 法人盈餘預估修正動態矩陣 (Consensus EPS Revisions)
    def get_consensus_revisions(self, stock_code: str):
        """取得外資與本土法人 EPS 預估修正歷史與共識矩陣"""
        res = self._get_cronjob("Consensus_EPS_Estimatetable_R0001", stock_code)
        if "data" not in res or "data" not in res["data"]:
            return {"error": "No consensus revision data", "raw": res}
        
        raw_rows = res["data"]["data"]
        # 解析最新的法人預估與共識平均值
        valid_2026 = []
        valid_2027 = []
        valid_2028 = []
        recent_30d_2026 = []
        prior_90d_2026 = []

        import datetime
        now = datetime.datetime.now()
        thirty_days_ago = (now - datetime.timedelta(days=30)).strftime("%Y%m%d")
        ninety_days_ago = (now - datetime.timedelta(days=90)).strftime("%Y%m%d")

        for r in raw_rows:
            d = str(r.get("date", ""))
            v26 = r.get("T_value_2026")
            v27 = r.get("T_value_2027")
            v28 = r.get("T_value_2028")

            try:
                if v26 and float(v26) > 0:
                    val = float(v26)
                    valid_2026.append(val)
                    if d >= thirty_days_ago:
                        recent_30d_2026.append(val)
                    elif d >= ninety_days_ago:
                        prior_90d_2026.append(val)
            except ValueError:
                pass

            try:
                if v27 and float(v27) > 0:
                    valid_2027.append(float(v27))
            except ValueError:
                pass

            try:
                if v28 and float(v28) > 0:
                    valid_2028.append(float(v28))
            except ValueError:
                pass

        avg_2026 = round(sum(valid_2026) / len(valid_2026), 2) if valid_2026 else None
        avg_2027 = round(sum(valid_2027) / len(valid_2027), 2) if valid_2027 else None
        avg_2028 = round(sum(valid_2028) / len(valid_2028), 2) if valid_2028 else None

        # 計算 30 天 vs 90 天共識修正斜率 (Revision Slope)
        recent_avg = sum(recent_30d_2026) / len(recent_30d_2026) if recent_30d_2026 else avg_2026
        prior_avg = sum(prior_90d_2026) / len(prior_90d_2026) if prior_90d_2026 else avg_2026
        
        revision_slope_pct = None
        if recent_avg and prior_avg and prior_avg > 0:
            revision_slope_pct = round(((recent_avg - prior_avg) / prior_avg) * 100, 2)

        return {
            "stock_code": stock_code,
            "stock_name": res["data"].get("stock_name", ""),
            "total_revisions_count": len(raw_rows),
            "consensus_avg_eps_2026": avg_2026,
            "consensus_avg_eps_2027": avg_2027,
            "consensus_avg_eps_2028": avg_2028,
            "revision_slope_30d_vs_90d_pct": revision_slope_pct,
            "recent_revisions": raw_rows[:8]
        }

    # 3. 合約負債 vs 營收能見度 (Contract Liabilities vs Revenue)
    def get_contract_liabilities(self, stock_code: str):
        """取得合約負債（預收款）與每季營收之滾動對照表"""
        res = self._get_cronjob("CurrentContractLiabilitiesVSRevenue", stock_code)
        if "data" not in res or "data" not in res["data"]:
            return {"error": "No contract liabilities data", "raw": res}
        
        data = res["data"]["data"]
        parsed = {}
        for k, v in data.items():
            acc = v.get("ChineseAccount", k)
            unit = v.get("UnitRef", "")
            series = v.get("Data", {})
            parsed[acc] = {"unit": unit, "series": series}

        # 提取最新四季趨勢
        contract_data = {}
        for acc, info in parsed.items():
            raw_s = info.get("series")
            if isinstance(raw_s, dict):
                s = list(raw_s.items())
            elif isinstance(raw_s, list):
                s = raw_s
            else:
                s = []
            if s:
                contract_data[acc] = s[-4:]

        return {
            "stock_code": stock_code,
            "stock_name": res["data"].get("stock_name", ""),
            "latest_4_quarters": contract_data,
            "full_data": parsed
        }

    # 4. 營收與獲利三率趨勢 (Revenue and Margins)
    def get_revenue_and_margins(self, stock_code: str):
        """取得單季營收淨額、毛利率、營業利益率與稅後淨利率"""
        res = self._get_cronjob("RevenueAndMargin", stock_code)
        if "data" not in res or "data" not in res["data"]:
            return {"error": "No margin data", "raw": res}
        
        data = res["data"]["data"]
        parsed = {}
        for k, v in data.items():
            acc = v.get("ChineseAccount", k)
            p_data = v.get("PeriodData") or {}
            items = list(p_data.items()) if isinstance(p_data, dict) else (p_data if isinstance(p_data, list) else [])
            parsed[acc] = items[-4:] if items else []

        return {
            "stock_code": stock_code,
            "stock_name": res["data"].get("stock_name", ""),
            "latest_quarterly_margins": parsed
        }

    # 5. 財報杜邦分析 (DuPont Analysis)
    def get_dupont_analysis(self, stock_code: str):
        """取得 DuPont 三因子拆解（ROE、淨利率、總資產週轉率、權益乘數）"""
        res = self._get_cronjob("DuPontAnalysis", stock_code)
        if "data" not in res or "data" not in res["data"]:
            return {"error": "No dupont data", "raw": res}
        
        data = res["data"]["data"]
        parsed = {}
        for k, v in data.items():
            acc = v.get("ChineseAccount", k)
            p_data = v.get("PeriodData") or v.get("YearData") or {}
            items = list(p_data.items()) if isinstance(p_data, dict) else (p_data if isinstance(p_data, list) else [])
            parsed[acc] = items[-4:] if items else []

        return {
            "stock_code": stock_code,
            "stock_name": res["data"].get("stock_name", ""),
            "latest_dupont_factors": parsed
        }

    # 6. 本益比/淨值比河流圖與歷史位階 (PE Band / PB Band)
    def get_pe_pb_bands(self, stock_code: str):
        """取得個股本益比與淨值比河流圖歷史軌道與中位數"""
        pe_res = self._get_cronjob("PE_Band", stock_code)
        pb_res = self._get_cronjob("PB_Band", stock_code)

        result = {
            "stock_code": stock_code,
            "stock_name": pe_res.get("data", {}).get("stock_name", ""),
            "pe_band": {},
            "pb_band": {}
        }

        if "data" in pe_res and "data" in pe_res["data"]:
            pe_data = pe_res["data"]["data"]
            ref = pe_res["data"].get("refdata", {})
            result["pe_band"]["refdata"] = ref
            ua70039 = pe_data.get("ua70039_cp", {}).get("Data") or {}
            ua70001 = pe_data.get("ua70001_cp", {}).get("Data") or {}
            eps_series = list(ua70039.items()) if isinstance(ua70039, dict) else (ua70039 if isinstance(ua70039, list) else [])
            price_series = list(ua70001.items()) if isinstance(ua70001, dict) else (ua70001 if isinstance(ua70001, list) else [])
            
            result["pe_band"]["latest_eps_month"] = eps_series[-1] if eps_series else None
            result["pe_band"]["latest_month_price"] = price_series[-1] if price_series else None
            
            # 若有當月收盤價與EPS換算，計算當前本益比
            if eps_series and price_series and eps_series[-1][1] and eps_series[-1][1] > 0:
                current_pe = round(price_series[-1][1] / eps_series[-1][1], 2)
                result["pe_band"]["calculated_pe"] = current_pe

        return result

    # 7. 同業比較族群 (Stock Comparison Pool)
    def get_comparison_pool(self, stock_code: str):
        """取得同業比較族群與上下游同儕標的"""
        res = self._get_cronjob("StockComparisonStockPool", stock_code)
        if "data" not in res:
            return {"error": "No comparison pool", "raw": res}
        d = res["data"]
        return {
            "stock_code": stock_code,
            "stock_name": d.get("stock_name", ""),
            "main_industry": d.get("main_industry", ""),
            "peers": d.get("main_industry_peers", []),
            "sub_industries": d.get("sub_industries", [])
        }

    # 8. 崩盤漲跌統計 (TWSE Crash Statistics)
    def get_crash_statistics(self, stock_code: str):
        """取得歷史 4 次重大股災中標的之跌幅與落底反彈表現"""
        res = self._get_cronjob("TWSECrashStatistics", stock_code)
        if "data" not in res or "data" not in res["data"]:
            return {"error": "No crash stats", "raw": res}
        return {
            "stock_code": stock_code,
            "stock_name": res["data"].get("stock_name", ""),
            "data": res["data"]["data"]
        }

    # 9. 機構級兩階段自由現金流折現引擎 (Advanced DCF + 2D Sensitivity Matrix + Reverse DCF)
    def calculate_advanced_dcf(self, base_param: float, growth_1_5: float, growth_6_10: float = 5.0, 
                               discount_rate: float = 10.0, terminal_growth: float = 2.0, 
                               current_price: float = None, is_fcf: bool = False):
        """
        機構級兩階段 DCF 折現模型
        base_param: 每股核心現金流參數（建議採用每股本業EPS或每股自由現金流）
        growth_1_5: 1~5年複合成長率 (%)
        growth_6_10: 6~10年複合成長率 (%)，預設 5%
        discount_rate: 加權平均資金成本 WACC / 折現率 (%)，預設 10%
        terminal_growth: 永續終值成長率 (%)，預設 2%
        current_price: 當前股價（用於計算安全邊際與 Reverse DCF 隱含預期）
        is_fcf: 標註傳入的是否為真實每股自由現金流
        """
        def _calc_single(base, g1_pct, g2_pct, dr_pct, tg_pct):
            r = dr_pct / 100.0
            g1 = g1_pct / 100.0
            g2 = g2_pct / 100.0
            g_term = tg_pct / 100.0

            if r <= g_term:
                r = g_term + 0.005

            pv_1_5 = []
            future_cf = base
            for y in range(1, 6):
                future_cf *= (1 + g1)
                pv_1_5.append(future_cf / ((1 + r) ** y))

            pv_6_10 = []
            for y in range(6, 11):
                future_cf *= (1 + g2)
                pv_6_10.append(future_cf / ((1 + r) ** y))

            terminal_val = (future_cf * (1 + g_term)) / (r - g_term)
            pv_terminal = terminal_val / ((1 + r) ** 10)

            total_pv = sum(pv_1_5) + sum(pv_6_10) + pv_terminal
            return {
                "fair_value": round(total_pv, 2),
                "pv_1_5": round(sum(pv_1_5), 2),
                "pv_6_10": round(sum(pv_6_10), 2),
                "pv_terminal": round(pv_terminal, 2),
                "terminal_share_pct": round((pv_terminal / total_pv) * 100, 2) if total_pv > 0 else 0
            }

        # 1. 基準情境計算
        base_eval = _calc_single(base_param, growth_1_5, growth_6_10, discount_rate, terminal_growth)

        # 2. 構建二維敏感度矩陣 (2D Sensitivity Matrix)
        # 縱軸: WACC (折現率) -1.5% 到 +1.5% (步長 0.5%)
        # 橫軸: 1~5 年成長率 g1 -20% 到 +20% (步長 10%)
        wacc_steps = [
            round(discount_rate - 1.5, 1),
            round(discount_rate - 1.0, 1),
            round(discount_rate - 0.5, 1),
            round(discount_rate, 1),
            round(discount_rate + 0.5, 1),
            round(discount_rate + 1.0, 1),
            round(discount_rate + 1.5, 1)
        ]
        g1_multipliers = [0.8, 0.9, 1.0, 1.1, 1.2]
        g1_steps = [round(growth_1_5 * m, 2) for m in g1_multipliers]

        sensitivity_matrix = {}
        for w in wacc_steps:
            sensitivity_matrix[f"WACC_{w}%"] = {}
            for g in g1_steps:
                eval_res = _calc_single(base_param, g, growth_6_10, w, terminal_growth)
                fv = eval_res["fair_value"]
                upside = round(((fv - current_price) / current_price) * 100, 2) if current_price else None
                sensitivity_matrix[f"WACC_{w}%"][f"g1_{g}%"] = {
                    "fair_value": fv,
                    "upside_pct": upside
                }

        # 3. 隱含預期逆推 (Reverse DCF: 倒推市場目前定價隱含的 5 年複合年成長率)
        implied_g1 = None
        if current_price and current_price > 0 and base_param > 0:
            low, high = -50.0, 150.0
            for _ in range(50):
                mid = (low + high) / 2.0
                res_mid = _calc_single(base_param, mid, growth_6_10, discount_rate, terminal_growth)
                if abs(res_mid["fair_value"] - current_price) < 0.05:
                    implied_g1 = round(mid, 2)
                    break
                elif res_mid["fair_value"] < current_price:
                    low = mid
                else:
                    high = mid
            if implied_g1 is None:
                implied_g1 = round(mid, 2)

        # 4. 評級與風控診斷
        upside_pct = round(((base_eval["fair_value"] - current_price) / current_price) * 100, 2) if current_price else None
        
        rating = "評價中"
        if upside_pct is not None:
            if upside_pct >= 35 and (implied_g1 is not None and implied_g1 < growth_1_5 - 5):
                rating = "強力買進 (Strong Buy) - 市價大幅低估且隱含預期極度悲觀"
            elif upside_pct >= 15:
                rating = "分批布局 (Buy) - 估值合理偏低，具安全邊際"
            elif upside_pct >= -10:
                rating = "中立觀望 (Hold) - 估值已充分反映成長"
            else:
                rating = "逢高調節 (Reduce/Sell) - 市價透支長期成長潛力"

        return {
            "base_param": base_param,
            "parameter_type": "自由現金流 (FCF)" if is_fcf else "本業核心EPS",
            "base_growth_1_5_pct": growth_1_5,
            "base_growth_6_10_pct": growth_6_10,
            "discount_rate_pct": discount_rate,
            "terminal_growth_pct": terminal_growth,
            "fair_value": base_eval["fair_value"],
            "pv_1_5": base_eval["pv_1_5"],
            "pv_6_10": base_eval["pv_6_10"],
            "pv_terminal": base_eval["pv_terminal"],
            "terminal_share_pct": base_eval["terminal_share_pct"],
            "current_price": current_price,
            "upside_potential_pct": upside_pct,
            "implied_market_g1_pct": implied_g1,
            "rating": rating,
            "sensitivity_matrix": sensitivity_matrix
        }

    # 10. 全市場股票池清單 (All Stock Pool)
    def get_stock_pool(self):
        """取得全市場台股代號與名稱清單"""
        res = self._get_cronjob("StockPool", "")
        if "data" not in res:
            return {"error": "Failed to fetch stock pool", "raw": res}
        return res["data"]

    # 11. 財務比率與經營能力（含存銷比、存貨週轉率、存貨週轉天數）
    def get_financial_ratio(self, stock_code: str):
        """取得財務比率（經營能力、獲利能力、償債能力、價值比率等）"""
        res = self._get_cronjob("FinancialRatio", stock_code)
        if "data" not in res or "data" not in res["data"]:
            return {"error": "No financial ratio data", "raw": res}
        
        inner = res["data"]["data"]
        efficiency = inner.get("efficiency_financialratio", {}).get("Child", {})
        profitability = inner.get("profitability_financialratio", {}).get("Child", {})
        
        # 存銷比 (ua90125_xbrl)
        inv_ratio_dict = efficiency.get("ua90125_xbrl", {}).get("PeriodData") or {}
        # 存貨週轉天數 (ua90087_xbrl)
        inv_days_dict = efficiency.get("ua90087_xbrl", {}).get("PeriodData") or {}
        # 存貨週轉率 (ua90082_xbrl)
        inv_turnover_dict = efficiency.get("ua90082_xbrl", {}).get("PeriodData") or {}

        return {
            "stock_code": stock_code,
            "stock_name": res["data"].get("stock_name", ""),
            "inventory_to_sales_ratio": list(inv_ratio_dict.items()),
            "inventory_turnover_days": list(inv_days_dict.items()),
            "inventory_turnover_rate": list(inv_turnover_dict.items()),
            "raw_efficiency": efficiency,
            "raw_profitability": profitability
        }

if __name__ == "__main__":
    c = UAnalyzeClient()
    print("Testing get_per_share_valuation for 2467...")
    res = c.get_per_share_valuation("2467")
    print("Metrics keys:", list(res.get("metrics", {}).keys()))
    
    print("\nTesting advanced DCF for 2467...")
    dcf = c.calculate_advanced_dcf(base_param=4.31, growth_1_5=28.0, current_price=242.0)
    print("Fair value:", dcf["fair_value"])
    print("Implied Market g1:", dcf["implied_market_g1_pct"])
    print("Rating:", dcf["rating"])
    print("Sensitivity (WACC_9.5%):", dcf["sensitivity_matrix"].get("WACC_9.5%"))
