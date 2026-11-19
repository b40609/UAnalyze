import os
import sys
import json
import ssl
import urllib.request
import urllib.parse
from pathlib import Path

# 加入當前目錄到 sys.path
sys.path.insert(0, str(Path(__file__).parent))
from mops_audit_service import MopsAuditService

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

    _circuit_broken_until = 0

    def _get(self, url, retries=0, timeout=3.0):
        import time
        now = time.time()
        # 斷路器檢查 (Circuit Breaker)
        if "cronjob.uanalyze.com.tw" in url and now < UAnalyzeClient._circuit_broken_until:
            return {"error": "Circuit Breaker Active (主機連線熔斷中，快速失敗保護)", "url": url}

        req = urllib.request.Request(url, headers=self.base_headers, method="GET")
        for attempt in range(retries + 1):
            try:
                with urllib.request.urlopen(req, context=self.ctx, timeout=timeout) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                return {"error": f"HTTP {e.code}: {e.reason}", "url": url}
            except Exception as e:
                err_str = str(e)
                if "timed out" in err_str.lower() or "timeout" in err_str.lower():
                    # 啟動 60 秒熔斷
                    UAnalyzeClient._circuit_broken_until = time.time() + 60.0
                if attempt < retries:
                    time.sleep(0.5)
                    continue
                return {"error": err_str, "url": url}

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
        audit_core_eps = MopsAuditService.get_audit_trail_item(stock_code, "core_eps")
        audit_fcf = MopsAuditService.get_audit_trail_item(stock_code, "free_cash_flow")
        return {
            "stock_code": stock_code,
            "stock_name": res["data"].get("stock_name", ""),
            "metrics": parsed,
            "audit_trail": {
                "core_eps": audit_core_eps,
                "free_cash_flow": audit_fcf
            }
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

        audit_contract = MopsAuditService.get_audit_trail_item(stock_code, "contract_liabilities")
        return {
            "stock_code": stock_code,
            "stock_name": res["data"].get("stock_name", ""),
            "latest_4_quarters": contract_data,
            "full_data": parsed,
            "audit_trail": {
                "contract_liabilities": audit_contract
            }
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

        audit_gm = MopsAuditService.get_audit_trail_item(stock_code, "gross_margin")
        audit_opm = MopsAuditService.get_audit_trail_item(stock_code, "operating_margin")
        return {
            "stock_code": stock_code,
            "stock_name": res["data"].get("stock_name", ""),
            "latest_quarterly_margins": parsed,
            "audit_trail": {
                "gross_margin": audit_gm,
                "operating_margin": audit_opm
            }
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
    def get_comparison_pool(self, stock_code: str, use_cache: bool = True):
        """取得同業比較族群與上下游同儕標的（支援本地快取與高可用 fallback）"""
        from pathlib import Path
        pool_cache_dir = Path(__file__).parent / "cache" / "pools"
        pool_cache_dir.mkdir(parents=True, exist_ok=True)
        cache_file = pool_cache_dir / f"{stock_code}.json"

        if use_cache and cache_file.exists():
            try:
                with open(cache_file, "r", encoding="utf-8") as fp:
                    return json.load(fp)
            except Exception:
                pass

        # 針對關鍵產業之預設備援同儕池
        fallback_map = {
            "2467": {"stock_name": "志聖", "main_industry": "半導體與先進封裝設備", "peers": ["6187", "3131", "3583", "4542", "2360"]},
            "6187": {"stock_name": "萬潤", "main_industry": "半導體與先進封裝設備", "peers": ["2467", "3131", "3583", "4542", "6223"]},
            "3017": {"stock_name": "奇鋐", "main_industry": "AI伺服器水冷與散熱模組", "peers": ["3324", "3653", "6805", "2059", "2382"]},
            "3131": {"stock_name": "弘塑", "main_industry": "半導體與先進封裝設備", "peers": ["3583", "6187", "2467", "4542", "2360"]},
            "3583": {"stock_name": "辛耘", "main_industry": "半導體與先進封裝設備", "peers": ["3131", "6187", "2467", "4542", "3023"]},
            "3324": {"stock_name": "雙鴻", "main_industry": "AI伺服器水冷與散熱模組", "peers": ["3017", "3653", "6805", "2059", "6669"]},
            "2327": {"stock_name": "國巨", "main_industry": "被動元件與車用高階零組件", "peers": ["2492", "3026", "2456", "2478", "6173"]},
            "2330": {"stock_name": "台積電", "main_industry": "先進製程與晶圓代工總霸主", "peers": ["2303", "5347", "6770", "3711", "2454"]},
            "3037": {"stock_name": "欣興", "main_industry": "高階IC載板與高層數PCB", "peers": ["3189", "8046", "2368", "6274", "3044"]},
            "2449": {"stock_name": "京元電子", "main_industry": "半導體晶圓與IC成品測試代工", "peers": ["3265", "6239", "2330", "3711", "6515"]},
            "6274": {"stock_name": "台燿", "main_industry": "高階CCL銅箔基板與材料", "peers": ["2383", "6213", "3037", "2368", "8046"]}
        }

        res = self._get_cronjob("StockComparisonStockPool", stock_code)
        if "data" not in res or not isinstance(res.get("data"), dict) or "main_industry_peers" not in res["data"]:
            if stock_code in fallback_map:
                fb = fallback_map[stock_code]
                result = {
                    "stock_code": stock_code,
                    "stock_name": fb["stock_name"],
                    "main_industry": fb["main_industry"],
                    "peers": fb["peers"],
                    "sub_industries": []
                }
                try:
                    with open(cache_file, "w", encoding="utf-8") as fp:
                        json.dump(result, fp, ensure_ascii=False, indent=2)
                except Exception:
                    pass
                return result
            return {"error": "No comparison pool", "raw": res}

        d = res["data"]
        result = {
            "stock_code": stock_code,
            "stock_name": d.get("stock_name", ""),
            "main_industry": d.get("main_industry", ""),
            "peers": d.get("main_industry_peers", []),
            "sub_industries": d.get("sub_industries", [])
        }
        try:
            with open(cache_file, "w", encoding="utf-8") as fp:
                json.dump(result, fp, ensure_ascii=False, indent=2)
        except Exception:
            pass
        return result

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
                               current_price: float = None, is_fcf: bool = False,
                               net_debt_per_share: float = 0.0, net_debt: float = None,
                               shares_outstanding: float = None, exit_multiple: float = 12.0):
        """
        機構級兩階段 DCF 折現模型 (年中折現慣例 + 奇異點防禦 + EV/Equity 過橋 + 動態尋界 Reverse DCF)
        base_param: 每股核心現金流參數（建議採用每股本業EPS或每股自由現金流）
        growth_1_5: 1~5年複合成長率 (%)
        growth_6_10: 6~10年複合成長率 (%)，預設 5%
        discount_rate: 加權平均資金成本 WACC / 折現率 (%)，預設 10%
        terminal_growth: 永續終值成長率 (%)，預設 2%
        current_price: 當前股價（用於計算安全邊際與 Reverse DCF 隱含預期）
        is_fcf: 標註傳入的是否為真實每股自由現金流 (FCFF)，若為 True 則折現現值為 EV，需扣除淨負債
        net_debt_per_share: 每股淨負債 (總有息負債 - 現金與約當現金) / 股數
        net_debt: 總淨負債金額 (若提供則搭配 shares_outstanding 計算每股淨負債)
        shares_outstanding: 流通在外股數
        exit_multiple: 終值退場倍數 (當 r - g < 2% Gordon 奇異點觸發時切換)
        """
        # 防禦性空值校驗 (Defensive Null Check)
        if base_param is None or not isinstance(base_param, (int, float)):
            return {
                "base_param": None,
                "parameter_type": "資料未揭露",
                "base_growth_1_5_pct": growth_1_5,
                "base_growth_6_10_pct": growth_6_10,
                "discount_rate_pct": discount_rate,
                "terminal_growth_pct": terminal_growth,
                "fair_value": None,
                "enterprise_value_per_share": None,
                "equity_value_per_share": None,
                "net_debt_per_share": 0.0,
                "terminal_method": "無法計算 (無核心評價基數)",
                "pv_1_5": None,
                "pv_6_10": None,
                "pv_terminal": None,
                "terminal_share_pct": 0,
                "current_price": current_price,
                "upside_potential_pct": None,
                "implied_market_g1_pct": None,
                "implied_market_g1_status": "無法計算 (基期現金流為空值)",
                "rating": "資料不足 (無法估值)",
                "sensitivity_matrix": {}
            }

        if net_debt is not None and shares_outstanding and shares_outstanding > 0:
            net_debt_per_share = net_debt / shares_outstanding

        def _calc_single(base, g1_pct, g2_pct, dr_pct, tg_pct):
            r = dr_pct / 100.0
            g1 = g1_pct / 100.0
            g2 = g2_pct / 100.0
            g_term = tg_pct / 100.0

            # 1. 預測期各年折現（採用年中折現慣例 Mid-Year Discounting Convention: y - 0.5）
            pv_1_5 = []
            future_cf = base
            for y in range(1, 6):
                future_cf *= (1 + g1)
                pv_1_5.append(future_cf / ((1 + r) ** (y - 0.5)))

            pv_6_10 = []
            for y in range(6, 11):
                future_cf *= (1 + g2)
                pv_6_10.append(future_cf / ((1 + r) ** (y - 0.5)))

            # 2. 終值計算：防禦 Gordon 終值奇異點 (利差 spread = r - g_term < 2% 時切換退場倍數法)
            spread = r - g_term
            if spread < 0.02:
                terminal_val = future_cf * exit_multiple
                terminal_method = f"退場倍數法 (Exit Multiple {exit_multiple}x)"
            else:
                terminal_val = (future_cf * (1 + g_term)) / spread
                terminal_method = "Gordon 成長模型 (Gordon Growth)"

            # 終值發生在預測期末 (第 10 年末)
            pv_terminal = terminal_val / ((1 + r) ** 10)

            total_pv = sum(pv_1_5) + sum(pv_6_10) + pv_terminal

            # 3. 區分 EV 與 Equity Value
            # 當 is_fcf=True (FCFF) 時，折現總額為企業價值 EV，必須扣除淨負債導出每股股權公允價值
            if is_fcf:
                enterprise_value = total_pv
                equity_value = max(0.0, enterprise_value - (net_debt_per_share or 0.0))
                fair_val = equity_value
            else:
                enterprise_value = None
                equity_value = total_pv
                fair_val = total_pv

            return {
                "fair_value": round(fair_val, 2),
                "enterprise_value_per_share": round(enterprise_value, 2) if enterprise_value is not None else None,
                "equity_value_per_share": round(equity_value, 2),
                "net_debt_per_share": round(net_debt_per_share, 2) if is_fcf else 0.0,
                "pv_1_5": round(sum(pv_1_5), 2),
                "pv_6_10": round(sum(pv_6_10), 2),
                "pv_terminal": round(pv_terminal, 2),
                "terminal_share_pct": round((pv_terminal / total_pv) * 100, 2) if total_pv > 0 else 0,
                "terminal_method": terminal_method
            }

        # 1. 基準情境計算
        base_eval = _calc_single(base_param, growth_1_5, growth_6_10, discount_rate, terminal_growth)

        # 2. 構建二維敏感度矩陣 (2D Sensitivity Matrix)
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
                    "upside_pct": upside,
                    "terminal_method": eval_res["terminal_method"]
                }

        # 3. 隱含預期逆推 (Reverse DCF: 動態擴展尋界演算法，支援超過 150% 與負成長)
        implied_g1 = None
        implied_g1_status = "收斂成功"
        if current_price and current_price > 0:
            if base_param <= 0:
                implied_g1 = None
                implied_g1_status = "不可解 (基期現金流為非正數，需先正規化)"
            else:
                low = -80.0
                high = 100.0

                # 動態尋界擴展 (Bracketing: 支援負成長至 -95%，支援超過 150% 乃至 200% 複合成長)
                while high < 200.0:
                    val_high = _calc_single(base_param, high, growth_6_10, discount_rate, terminal_growth)["fair_value"]
                    if val_high >= current_price:
                        break
                    high *= 1.414

                while low > -99.0:
                    val_low = _calc_single(base_param, low, growth_6_10, discount_rate, terminal_growth)["fair_value"]
                    if val_low <= current_price:
                        break
                    low = (low - 100.0) / 2.0

                val_low = _calc_single(base_param, low, growth_6_10, discount_rate, terminal_growth)["fair_value"]
                val_high = _calc_single(base_param, high, growth_6_10, discount_rate, terminal_growth)["fair_value"]

                if val_high < current_price:
                    implied_g1 = None
                    implied_g1_status = "不可解/泡沫溢價 (市場隱含成長率超越合理模型極限)"
                elif val_low > current_price:
                    implied_g1 = None
                    implied_g1_status = "不可解/深度折價衰退 (市場定價低於極限衰退情境)"
                else:
                    converged = False
                    mid = (low + high) / 2.0
                    for _ in range(60):
                        mid = (low + high) / 2.0
                        res_mid = _calc_single(base_param, mid, growth_6_10, discount_rate, terminal_growth)
                        fv_mid = res_mid["fair_value"]
                        diff = fv_mid - current_price
                        if abs(diff) < 0.05 or (current_price > 0 and abs(diff) / current_price < 0.001):
                            converged = True
                            implied_g1 = round(mid, 2)
                            break
                        elif fv_mid < current_price:
                            low = mid
                        else:
                            high = mid

                    if not converged:
                        res_mid = _calc_single(base_param, mid, growth_6_10, discount_rate, terminal_growth)
                        if abs(res_mid["fair_value"] - current_price) / current_price < 0.02:
                            implied_g1 = round(mid, 2)
                        else:
                            implied_g1 = None
                            implied_g1_status = "未收斂/泡沫溢價"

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
            "enterprise_value_per_share": base_eval["enterprise_value_per_share"],
            "equity_value_per_share": base_eval["equity_value_per_share"],
            "net_debt_per_share": base_eval["net_debt_per_share"],
            "terminal_method": base_eval["terminal_method"],
            "pv_1_5": base_eval["pv_1_5"],
            "pv_6_10": base_eval["pv_6_10"],
            "pv_terminal": base_eval["pv_terminal"],
            "terminal_share_pct": base_eval["terminal_share_pct"],
            "current_price": current_price,
            "upside_potential_pct": upside_pct,
            "implied_market_g1_pct": implied_g1,
            "implied_market_g1_status": implied_g1_status,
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

        audit_inv = MopsAuditService.get_audit_trail_item(stock_code, "inventory_days")
        return {
            "stock_code": stock_code,
            "stock_name": res["data"].get("stock_name", ""),
            "inventory_to_sales_ratio": list(inv_ratio_dict.items()),
            "inventory_turnover_days": list(inv_days_dict.items()),
            "inventory_turnover_rate": list(inv_turnover_dict.items()),
            "raw_efficiency": efficiency,
            "raw_profitability": profitability,
            "audit_trail": {
                "inventory_days": audit_inv
            }
        }

    # 12. 同業比較橫向數據 (Stock Comparison Metrics)
    def get_stock_comparison(self, stock_code: str):
        """取得官方同業比較模組之全套跨期財務指標"""
        res = self._get_cronjob("StockComparison", stock_code)
        if "data" not in res or "data" not in res["data"]:
            return {"error": "No stock comparison data", "raw": res}
        return {
            "stock_code": stock_code,
            "stock_name": res["data"].get("stock_name", ""),
            "metrics": res["data"]["data"]
        }

    # 13. 資產負債表 (Statement of Financial Position)
    def get_statement_of_financial_position(self, stock_code: str):
        """取得國際會計準則標準財務狀況表 / 資產負債表（含存貨與合約負債完整歷史）"""
        res = self._get_cronjob("StatementOfFinancialPosition", stock_code)
        if "data" not in res or "data" not in res["data"]:
            return {"error": "No balance sheet data", "raw": res}
        return {
            "stock_code": stock_code,
            "stock_name": res["data"].get("stock_name", ""),
            "statement": res["data"]["data"]
        }

    # 14. 同業群體核心橫斷面指標提取引擎 (Peer Group Metrics Extractor)
    def get_peer_group_metrics(self, stock_code: str, max_peers: int = 5, use_cache: bool = True):
        """
        輸入標的代碼後，自動定位其所屬產業同儕池，並批次提取同業群體的：
        1. 近四季毛利率趨勢 (Gross Margin 4Q Trend & Slope)
        2. 營業利益率 (Operating Margin)
        3. 存貨週轉天數 DOIH (Days of Inventory on Hand)
        4. 合約負債佔季營收比重 (Contract Liabilities / Revenue %)
        5. 本益比河流圖歷史分位數 (PE Band Historical Percentile %)
        6. 存貨週轉率、ROE、ROIC、市值與最新收盤價
        """
        import time
        from pathlib import Path

        cache_dir = Path(__file__).parent / "cache" / "peer_metrics"
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache_file = cache_dir / f"{stock_code}.json"
        now = time.time()

        if use_cache and cache_file.exists():
            try:
                with open(cache_file, "r", encoding="utf-8") as f:
                    cached = json.load(f)
                    if now - cached.get("_cache_time", 0) < 6 * 3600:
                        return cached
            except Exception:
                pass

        # 1. 取得同儕池（智慧結合官方 StockPool 與代表性產業群聚）
        pool_res = self.get_comparison_pool(stock_code)
        target_name = pool_res.get("stock_name", "")
        main_ind = pool_res.get("main_industry", "")
        raw_peers = pool_res.get("peers", [])

        # 針對 CoWoS 設備與水冷散熱之代表性產業聚落優化
        equipment_cluster = ["2467", "6187", "3131", "3583", "4542"]
        cooling_cluster = ["3017", "3324", "3653", "6805", "2059"]

        if stock_code in equipment_cluster:
            cluster_peers = [c for c in equipment_cluster if c != stock_code]
            main_ind = main_ind or "半導體與先進封裝設備"
        elif stock_code in cooling_cluster:
            cluster_peers = [c for c in cooling_cluster if c != stock_code]
            main_ind = main_ind or "AI伺服器水冷與散熱模組"
        else:
            cluster_peers = raw_peers

        # 組合包含標的之股票群體（標的排首位）
        target_list = [stock_code]
        for p in cluster_peers:
            if p not in target_list:
                target_list.append(p)
            if len(target_list) >= max_peers + 1:
                break

        peers_data = {}
        factors_cache_dir = Path(__file__).parent / "cache" / "factors"

        def _fetch_single_peer(code):
            # 優先從本地快取讀取因子
            f_data = {}
            f_cache_file = factors_cache_dir / f"{code}.json"
            if f_cache_file.exists():
                try:
                    with open(f_cache_file, "r", encoding="utf-8") as fp:
                        f_data = json.load(fp)
                except Exception:
                    pass

            # 抓取比較指標 (帶超時保護)
            sc = self.get_stock_comparison(code) if not f_data else {}
            sc_m = sc.get("metrics", {}) if isinstance(sc, dict) else {}

            name = f_data.get("stock_name") or sc.get("stock_name") or code
            if not target_name and code == stock_code:
                target_name_resolved = name

            # 1. 近四季毛利率趨勢
            gm_dict = sc_m.get("ua60089_cp", {}).get("Data") or {}
            gm_items = list(gm_dict.items()) if isinstance(gm_dict, dict) else []
            gm_4q = gm_items[-4:] if len(gm_items) >= 4 else gm_items
            
            latest_gm = gm_4q[-1][1] if gm_4q else None
            avg_gm_4q = round(sum(v for _, v in gm_4q if v is not None) / len(gm_4q), 2) if gm_4q else None
            gm_slope_qoq = None
            if len(gm_4q) >= 2 and gm_4q[-1][1] is not None and gm_4q[-2][1] is not None:
                gm_slope_qoq = round(gm_4q[-1][1] - gm_4q[-2][1], 2)

            # 2. 營業利益率
            op_dict = sc_m.get("ua60026_cp", {}).get("Data") or {}
            op_items = list(op_dict.items()) if isinstance(op_dict, dict) else []
            op_4q = op_items[-4:] if len(op_items) >= 4 else op_items

            latest_op = op_4q[-1][1] if op_4q else None
            avg_op_4q = round(sum(v for _, v in op_4q if v is not None) / len(op_4q), 2) if op_4q else None

            # 3. 存貨週轉天數 DOIH 與存貨週轉率
            doih_days = f_data.get("latest_inv_days")
            inv_turnover_rate = None
            if doih_days and doih_days > 0:
                inv_turnover_rate = round(365.0 / doih_days, 2)

            # 4. 合約負債佔季營收比重
            contract_ratio = f_data.get("contract_to_revenue_ratio_pct")
            contract_latest_val = f_data.get("contract_latest_val")
            contract_qoq_pct = f_data.get("contract_qoq_growth_pct")

            # 5. 本益比與河流圖歷史分位數 (無數據時嚴格為 None，絕不使用寫死假數據)
            current_pe = f_data.get("current_pe") or sc_m.get("pe_ratio")
            pe_percentile = f_data.get("pe_percentile")

            # 6. 其他關鍵量化因子 (ROE, ROIC, 市值, 收盤價)
            latest_roe = f_data.get("roe_pct")
            latest_roic = f_data.get("roic_pct")
            market_cap_100m = f_data.get("market_cap_100m")
            latest_price = f_data.get("latest_price") or sc_m.get("latest_price")

            return {
                "stock_code": code,
                "stock_name": name,
                "is_target": (code == stock_code),
                "latest_price": latest_price,
                "market_cap_100m": market_cap_100m,
                "gross_margin_4q": gm_4q,
                "latest_gross_margin": latest_gm,
                "avg_gross_margin_4q": avg_gm_4q,
                "gross_margin_slope_qoq": gm_slope_qoq,
                "operating_margin_4q": op_4q,
                "latest_operating_margin": latest_op,
                "avg_operating_margin_4q": avg_op_4q,
                "inventory_turnover_days_doih": doih_days,
                "inventory_turnover_rate": inv_turnover_rate,
                "contract_to_revenue_ratio_pct": contract_ratio,
                "contract_latest_val": contract_latest_val,
                "contract_qoq_pct": contract_qoq_pct,
                "calculated_pe": current_pe,
                "pe_band_percentile_pct": pe_percentile,
                "roe_pct": latest_roe,
                "roic_pct": latest_roic,
                "audit_trail": {
                    "contract_liabilities": MopsAuditService.get_audit_trail_item(code, "contract_liabilities"),
                    "gross_margin": MopsAuditService.get_audit_trail_item(code, "gross_margin"),
                    "inventory_days": MopsAuditService.get_audit_trail_item(code, "inventory_days")
                }
            }

        for c_code in target_list:
            peers_data[c_code] = _fetch_single_peer(c_code)

        # 族群中位數統計
        def _calc_median(key):
            vals = [v[key] for v in peers_data.values() if v.get(key) is not None]
            if not vals:
                return None
            vals.sort()
            n = len(vals)
            mid = n // 2
            if n % 2 == 1:
                return round(vals[mid], 2)
            else:
                return round((vals[mid - 1] + vals[mid]) / 2, 2)

        peer_medians = {
            "gross_margin_median": _calc_median("latest_gross_margin"),
            "operating_margin_median": _calc_median("latest_operating_margin"),
            "doih_median": _calc_median("inventory_turnover_days_doih"),
            "inv_turnover_median": _calc_median("inventory_turnover_rate"),
            "contract_to_rev_median": _calc_median("contract_to_revenue_ratio_pct"),
            "pe_median": _calc_median("calculated_pe"),
            "pe_percentile_median": _calc_median("pe_band_percentile_pct"),
            "roe_median": _calc_median("roe_pct"),
            "roic_median": _calc_median("roic_pct")
        }

        output_payload = {
            "target_stock": stock_code,
            "target_name": peers_data.get(stock_code, {}).get("stock_name", target_name),
            "main_industry": main_ind,
            "total_peers_count": len(peers_data),
            "peer_codes": list(peers_data.keys()),
            "peer_medians": peer_medians,
            "peers_data": peers_data,
            "mops_audit_table": MopsAuditService.generate_audit_table_markdown(list(peers_data.keys())),
            "_cache_time": now
        }

        # 儲存快取
        try:
            with open(cache_file, "w", encoding="utf-8") as f:
                json.dump(output_payload, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

        return output_payload

    # 4. 法說會逐字稿端點 (GIDP Transcripts Engine)
    def get_transcripts_list(self, stock_code: str, limit: int = 5, page: int = 1):
        """取得個股最新法說會逐字稿清單 (支援台股代號如 2330, 3017, 2454, 3661 或美股代號 TSM, NVDA 等)"""
        # 台股代碼自動映射常見雙重代碼
        code_map = {
            "2330": "TSM",
            "2303": "UMC",
            "3711": "ASX"
        }
        query_code = code_map.get(stock_code, stock_code)
        
        gidp_token = os.getenv("UANALYZE_GIDP_TOKEN") or self.token
        url = f"https://gidp.uanalyze.com.tw/api/us-transcripts?stock_code={urllib.parse.quote(query_code)}&page={page}&limit={limit}"
        headers = dict(self.base_headers)
        headers["Authorization"] = f"Bearer {gidp_token}"
        
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, context=self.ctx, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                return data
        except Exception as e:
            return {"error": str(e), "url": url}

    def get_transcript_detail(self, transcript_id: str, use_cache: bool = True):
        """取得指定法說會逐字稿完整內容 (支援本機 cache)"""
        cache_dir = Path(__file__).parent / "cache" / "transcripts"
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache_file = cache_dir / f"{transcript_id}.json"
        
        if use_cache and cache_file.exists():
            try:
                with open(cache_file, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass

        gidp_token = os.getenv("UANALYZE_GIDP_TOKEN") or self.token
        url = f"https://gidp.uanalyze.com.tw/api/us-transcript/{transcript_id}"
        headers = dict(self.base_headers)
        headers["Authorization"] = f"Bearer {gidp_token}"

        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, context=self.ctx, timeout=25) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                if "data" in data:
                    try:
                        with open(cache_file, "w", encoding="utf-8") as f:
                            json.dump(data, f, ensure_ascii=False)
                    except Exception:
                        pass
                return data
        except Exception as e:
            return {"error": str(e), "url": url}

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
