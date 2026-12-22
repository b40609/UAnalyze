import tempfile
import re
import math
import os
import sys
import json
import time
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed
from uanalyze_client import UAnalyzeClient
from public_client import make_client

# 確保 Windows 下 stdout 支援 utf-8
if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

# 快取目錄設置
CACHE_DIR = Path(__file__).parent / "cache" / "factors"
CACHE_DIR.mkdir(parents=True, exist_ok=True)
CACHE_TTL_SECONDS = 12 * 3600  # 12 小時快取

# 預設重點關注池（長鞭效應最上游、半導體設備、CoWoS/先進封裝、散熱水冷、伺服器滑軌、PCB載板、重電、電子零組件等）
FOCUS_STOCK_POOL = [
    ("2467", "志聖"),      # CoWoS先進封裝設備龍頭
    ("6187", "萬潤"),      # 點膠/貼合先進封裝設備龍頭
    ("6274", "台燿"),      # 高階 CCL 與 AI 伺服器材料
    ("2449", "京元電"),    # 輝達產能綁定純測試代工龍頭
    ("2330", "台積電"),    # 先進製程與 CoWoS 總霸主
    ("3026", "禾伸堂"),    # 被動元件與車用/工控
    ("3265", "台星科"),    # 封裝與 CPO 矽光子晶圓測試
    ("4542", "科嶠"),      # 先進載板/乾燥設備
    ("4571", "鈞興-KY"),   # 機器人齒輪與智能傳動
    ("2059", "川湖"),      # AI 伺服器導軌全球霸主
    ("3017", "奇鋐"),      # 3D VC 水冷板散熱龍頭
    ("3324", "雙鴻"),      # 液冷散熱模組與水冷板
    ("6669", "緯穎"),      # AI 伺服器白牌製造龍頭
    ("2382", "廣達"),      # AI 整機櫃伺服器巨頭
    ("3653", "健策"),      # 均熱片與 ILS 水冷扣件
    ("1519", "華城"),      # 重電變壓器外銷霸主
    ("1503", "士電"),      # 重電與綠能輸配電
    ("2368", "金像電"),    # 高層數 AI 伺服器 PCB
    ("3037", "欣興"),      # ABF 載板領導廠商
    ("3131", "弘塑"),      # 濕製程與先進封裝設備
    ("3583", "辛耘"),      # 濕製程與再生晶圓
    ("6805", "富世達"),    # 折疊機軸承與液冷快接頭
    ("2929", "淘帝-KY"),   # 轉機/消費評估對照
    ("2314", "台揚"),      # 低軌衛星對照
    ("2726", "雅茗-KY")    # 餐飲轉型對照
]

class UAnalyzeScreener:
    def __init__(self, client=None):
        self.client = client or make_client()
        self.data_source = getattr(self.client, "data_source", "uanalyze")

    def get_stock_pool(self, pool_type: str = "focus") -> list:
        """
        取得篩選目標股票池
        pool_type:
          - 'focus': 精選核心 25 檔強勢龍頭與轉機對照池
          - 'all': 全市場上市櫃普通股 (過濾 4 碼數字)
          - 逗號分隔股票代碼字串，例如 '2467,6187,6274'
        """
        if pool_type == "focus":
            return FOCUS_STOCK_POOL
        elif pool_type == "all":
            if self.data_source == "public":
                raise ValueError("公開資料版禁止以逐檔慢爬（scan_pool）掃描全市場（每檔查 MOPS 10 次約需 30 小時）；全市場篩選請直接呼叫 screen_stocks(..., stock_pool_type='all') 走本機 fin_market 毫秒引擎。")
            raw_pool = self.client.get_stock_pool()
            if isinstance(raw_pool, list):
                result = []
                for item in raw_pool:
                    code = str(item.get("stock_code", "")).strip()
                    name = str(item.get("stock_name", "")).strip()
                    # 篩選 4 碼純數字普通股 (排除權證、債券、特別股等)
                    if len(code) == 4 and code.isdigit():
                        result.append((code, name))
                return result
            return FOCUS_STOCK_POOL
        else:
            # 自訂代碼清單
            codes = [c.strip() for c in pool_type.replace("，", ",").split(",") if c.strip()]
            return [(c, "") for c in codes]

    _SAFE_CODE_RE = re.compile(r"^[A-Za-z0-9._-]{1,32}$")

    @staticmethod
    def _is_finite_num(v) -> bool:
        return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)

    @staticmethod
    def _atomic_write_json(path: Path, payload) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_name, path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def _get_cache_path(self, stock_code: str) -> Path:
        code = str(stock_code or "").strip()
        if not code or ".." in code or not self._SAFE_CODE_RE.fullmatch(code):
            raise ValueError(f"無效的股票代碼（拒絕路徑穿越）: {stock_code!r}")
        d = CACHE_DIR if self.data_source == "uanalyze" else CACHE_DIR.parent / f"factors_{self.data_source}"
        d.mkdir(parents=True, exist_ok=True)
        target = (d / f"{code}.json").resolve()
        if not target.is_relative_to(d.resolve()):
            raise ValueError(f"快取路徑超出允許目錄: {stock_code!r}")
        return target

    def fetch_stock_factors(self, stock_code: str, use_cache: bool = True) -> dict:
        """抓取並解析單一標的之多因子數據（帶本地快取）"""
        cache_path = self._get_cache_path(stock_code)
        now = time.time()

        if use_cache and cache_path.exists():
            try:
                with open(cache_path, "r", encoding="utf-8") as f:
                    cached = json.load(f)
                    if now - cached.get("_cache_time", 0) < CACHE_TTL_SECONDS:
                        return cached
            except Exception:
                pass

        # 0. 即時現貨行情 (Realtime Quote Guard)
        from realtime_quote_provider import get_realtime_quote
        rt_quote = None
        current_price = None
        rt_name = None
        try:
            rt_quote = get_realtime_quote(stock_code)
            current_price = rt_quote.get("current_price")
            rt_name = rt_quote.get("stock_name")
        except Exception:
            pass

        # 1. 抓取合約負債 (Contract Liabilities)
        contracts = self.client.get_contract_liabilities(stock_code)
        contract_series = contracts.get("latest_4_quarters", {}).get("合約負債", [])
        ratio_series = contracts.get("latest_4_quarters", {}).get("合約負債佔季營收比重%", [])
        
        contract_latest_val = None
        contract_prev_val = None
        contract_qoq_growth_pct = None
        latest_contract_quarter = None
        latest_contract_ratio = None

        if len(contract_series) >= 1:
            latest_contract_quarter, contract_latest_val = contract_series[-1]
            if len(contract_series) >= 2:
                _, contract_prev_val = contract_series[-2]
                if contract_prev_val and contract_prev_val > 0 and contract_latest_val is not None:
                    contract_qoq_growth_pct = round(((contract_latest_val - contract_prev_val) / contract_prev_val) * 100, 2)
        
        if ratio_series:
            latest_contract_ratio = ratio_series[-1][1]

        # 2. 抓取法人 EPS 預估修正斜率 (Consensus Revisions)
        consensus = self.client.get_consensus_revisions(stock_code)
        revision_slope_pct = consensus.get("revision_slope_30d_vs_90d_pct")
        avg_2026_eps = consensus.get("consensus_avg_eps_2026")
        avg_2027_eps = consensus.get("consensus_avg_eps_2027")

        # 3. 抓取每股評價指標 (ROE, ROIC, 本業EPS, 自由現金流)
        val_data = self.client.get_per_share_valuation(stock_code)
        stock_name = val_data.get("stock_name") or consensus.get("stock_name") or stock_code
        metrics = val_data.get("metrics", {})

        def _extract(key_sub, default_year="D2025"):
            for k, v in metrics.items():
                if key_sub in k:
                    val = v.get("TTM") if v.get("TTM") is not None else (v.get(default_year) or v.get("D2024"))
                    if val is not None:
                        try:
                            return float(val)
                        except ValueError:
                            pass
            return None

        roe = _extract("ROE")
        roic = _extract("ROIC")
        core_eps = _extract("本業EPS")
        total_eps = _extract("每股EPS")
        fcf = _extract("自由現金流")

        # 4. 抓取存銷比與存貨週轉天數 (Financial Ratio / Inventory Ratios)
        fin_ratio = self.client.get_financial_ratio(stock_code)
        inv_to_sales = fin_ratio.get("inventory_to_sales_ratio", [])
        inv_turnover_days = fin_ratio.get("inventory_turnover_days", [])

        latest_inv_ratio = None
        prev_inv_ratio = None
        inv_ratio_trend = "無數據"
        is_peaked_and_reversing = False

        if len(inv_to_sales) >= 2:
            latest_inv_q, latest_inv_ratio = inv_to_sales[-1]
            prev_inv_q, prev_inv_ratio = inv_to_sales[-2]
            
            # 檢查是否見頂反轉 (加入 5% 顯著性門檻 + YoY 差分去季節性)
            if latest_inv_ratio is not None and prev_inv_ratio is not None:
                diff = round(latest_inv_ratio - prev_inv_ratio, 2)
                
                # 1. 顯著性門檻：下修幅度必須至少達到前期之 5%
                significant_drop = False
                pct_drop = 0.0
                if prev_inv_ratio > 0:
                    pct_drop = (prev_inv_ratio - latest_inv_ratio) / prev_inv_ratio
                    significant_drop = pct_drop >= 0.05

                # 2. YoY 去季節性檢驗：若存在去年同期 (t-4) 數據，必須 YoY 亦呈現下降 (排除 Q3 淡旺季假反轉)
                yoy_confirmed = True
                if len(inv_to_sales) >= 5:
                    prior_year_ratio = inv_to_sales[-5][1]
                    if prior_year_ratio is not None and prior_year_ratio > 0:
                        yoy_confirmed = (latest_inv_ratio < prior_year_ratio)

                # 3. 拐點見頂確認
                if len(inv_to_sales) >= 3:
                    prior2_ratio = inv_to_sales[-3][1]
                    if prev_inv_ratio >= (prior2_ratio or 0) and latest_inv_ratio < prev_inv_ratio and significant_drop and yoy_confirmed:
                        is_peaked_and_reversing = True
                elif latest_inv_ratio < prev_inv_ratio and significant_drop and yoy_confirmed:
                    is_peaked_and_reversing = True

                inv_ratio_trend = f"{prev_inv_ratio} -> {latest_inv_ratio}"
                if is_peaked_and_reversing:
                    inv_ratio_trend += f" (見頂反轉確立, 下修 {round(pct_drop*100, 1)}%)"
                elif diff > 0:
                    inv_ratio_trend += f" (上升 +{diff})"
                else:
                    if not significant_drop:
                        inv_ratio_trend += f" (微降 {diff}, 未達 5% 門檻)"
                    elif not yoy_confirmed:
                        inv_ratio_trend += f" (下降 {round(pct_drop*100, 1)}%，但未低於去年同期，可能是季節性)"
                    else:
                        inv_ratio_trend += f" (下降 {round(pct_drop*100, 1)}%，前一季未見頂，屬連續下降而非反轉)"
        elif len(inv_to_sales) == 1:
            latest_inv_ratio = inv_to_sales[-1][1]
            inv_ratio_trend = f"{latest_inv_ratio}"

        latest_inv_days = inv_turnover_days[-1][1] if inv_turnover_days else None

        # 5. 抓取季度營收與三率趨勢 (營收谷底與翻揚驗證)
        rev_data = self.client.get_revenue_and_margins(stock_code)
        quarterly_rev_list = []
        is_q4_trough_up = False
        trough_quarter = None
        if isinstance(rev_data, dict) and "latest_quarterly_margins" in rev_data:
            rev_series = rev_data["latest_quarterly_margins"].get("營業收入淨額", [])
            if rev_series:
                quarterly_rev_list = rev_series
                for i, (q, val) in enumerate(rev_series):
                    if val is not None:
                        subsequent = [v for _, v in rev_series[i+1:] if v is not None]
                        if subsequent and val < min(subsequent):
                            if "Q4" in q:
                                is_q4_trough_up = True
                                trough_quarter = q
                            elif trough_quarter is None:
                                trough_quarter = q

        # 存銷比變動方向
        inv_ratio_direction = "flat"
        if latest_inv_ratio is not None and prev_inv_ratio is not None:
            if latest_inv_ratio > prev_inv_ratio:
                inv_ratio_direction = "up"
            elif latest_inv_ratio < prev_inv_ratio:
                inv_ratio_direction = "down"

        # 長期 EPS 複合成長率 (2026E -> 2027E)
        eps_longterm_growth_pct = None
        if avg_2026_eps and avg_2027_eps and avg_2026_eps > 0:
            eps_longterm_growth_pct = round(((avg_2027_eps - avg_2026_eps) / avg_2026_eps) * 100, 2)

        factors = {
            "stock_code": stock_code,
            "stock_name": rt_name or stock_name,
            "current_price": current_price,
            "realtime_quote": rt_quote,
            # 合約負債
            "contract_latest_quarter": latest_contract_quarter,
            "contract_latest_val": contract_latest_val,
            "contract_prev_val": contract_prev_val,
            "contract_qoq_growth_pct": contract_qoq_growth_pct,
            "contract_to_revenue_ratio_pct": latest_contract_ratio,
            # 法人動態
            "revision_slope_pct": revision_slope_pct,
            "consensus_avg_eps_2026": avg_2026_eps,
            "consensus_avg_eps_2027": avg_2027_eps,
            "eps_longterm_growth_pct": eps_longterm_growth_pct,
            # 資本回報與獲利
            "roe_pct": roe,
            "roic_pct": roic,
            "core_eps": core_eps,
            "total_eps": total_eps,
            "fcf": fcf,
            # 存銷比
            "latest_inv_ratio": latest_inv_ratio,
            "prev_inv_ratio": prev_inv_ratio,
            "inv_ratio_direction": inv_ratio_direction,
            "is_peaked_and_reversing": is_peaked_and_reversing,
            "inv_ratio_trend": inv_ratio_trend,
            "latest_inv_days": latest_inv_days,
            # 季度營收谷底分析
            "quarterly_revenues": quarterly_rev_list,
            "trough_quarter": trough_quarter,
            "is_q4_trough_up": is_q4_trough_up,
            "_cache_time": now
        }

        # 寫入快取（原子寫入）
        try:
            self._atomic_write_json(cache_path, factors)
        except Exception:
            pass

        return factors

    def scan_pool(self, stock_pool: list, max_workers: int = 8) -> list:
        """平行抓取整個股票池之多因子數據"""
        results = []
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            future_to_code = {
                executor.submit(self.fetch_stock_factors, code): (code, name)
                for code, name in stock_pool
            }
            for future in as_completed(future_to_code):
                code, name = future_to_code[future]
                try:
                    data = future.result()
                    if (not data.get("stock_name") or data.get("stock_name") == code) and name:
                        data["stock_name"] = name
                    results.append(data)
                except Exception as e:
                    results.append({
                        "stock_code": code,
                        "stock_name": name,
                        "error": str(e)
                    })
        return results

    def screen_stocks(self, strategy: str = "custom",
                      min_contract_liabilities_growth_qoq: float = None,
                      min_revision_slope: float = None,
                      min_roe: float = None,
                      min_roic: float = None,
                      require_inventory_reversal: bool = False,
                      inv_trend_direction: str = None,
                      require_eps_growth: bool = False,
                      min_eps_growth_pct: float = None,
                      trough_quarter: str = None,
                      stock_pool_type: str = "focus",
                      max_workers: int = 8) -> dict:
        """
        全市場策略選股掃描核心函數
        
        策略模板 (strategy):
          - 'cheat_tool' (作弊工具 ALT+3): 支援存銷比方向 (up/down/reversing) + EPS 成長 + 營收谷底季度 (如 Q4)
          - 'order_visibility' (訂單能見度 ALT+4): 合約負債季增率 > 15% 且 佔營收比重 > 50%
          - 'roic_growth' (ROIC選股 ALT+5): ROIC > 10% 且 法人30天上修斜率 > 0%
          - 'revenue_flash' (營收快報 ALT+1): 合約負債季增率 > 10% 且 ROE > 12%
          - 'quick_screener' (快速選股表): 綜合評選輸出完整矩陣
          - 'custom' (自訂因子組合): 依傳入門檻過濾
        """
        if strategy == "auto_regime":
            from holdings.router import run_router
            rep = run_router(limit=20)
            rep["strategy"] = "auto_regime"
            rep["strategy_desc"] = "4.0 五維體制動態策略路由（自動選劇本 × 全市場掃描 × 遺珠探針）"
            return rep

        if strategy == "crash_rebound":
            from holdings.crash import compute_crash_ranking
            codes = None
            if stock_pool_type == "focus":
                codes = [c for c, _ in FOCUS_STOCK_POOL]
            elif stock_pool_type != "all":
                codes = [c.strip() for c in stock_pool_type.replace("，", ",").split(",") if c.strip()]
            rep = compute_crash_ranking(codes=codes, strict=False, limit=50 if codes is None else None)
            rep["strategy"] = "crash_rebound"
            rep["strategy_desc"] = "崩盤選股 (ALT+6) - 歷次崩盤低點後 1 年官方還原漲幅排序與林區三條件檢驗"
            return rep

        # 5.0 公開模式全市場掃描與新全市場基本面策略：一律走毫秒級本機 fin_market 兩段式引擎（免慢爬 30 小時）
        fund_strategies = {"three_margins_up", "opex_flywheel", "roic_moat", "revenue_breakout", "forensic_turnaround"}
        if strategy in fund_strategies or (self.data_source == "public" and stock_pool_type == "all"):
            from holdings.fundamentals import screen_market_fundamentals
            mapped = {
                "roic_growth": "roic_moat",
                "revenue_flash": "revenue_breakout",
                "quick_screener": "three_margins_up",
            }.get(strategy, strategy)
            rep = screen_market_fundamentals(
                strategy=mapped,
                min_roe=min_roe,
                min_roic=min_roic,
                min_cl_qoq=min_contract_liabilities_growth_qoq,
                require_inv_reversal=require_inventory_reversal,
                limit=30,
            )
            rep["_mode"] = "fundamentals_full_market"
            return rep

        # 1. 解析策略預設門檻
        strategy_desc = ""
        c_growth = min_contract_liabilities_growth_qoq
        r_slope = min_revision_slope
        r_roe = min_roe
        r_roic = min_roic
        req_reversal = require_inventory_reversal

        if strategy == "cheat_tool":
            strategy_desc = "作弊工具 (ALT+3) - 存銷比動態 ＋ 獲利成長 ＋ 營收谷底轉折"
            if inv_trend_direction is None and not req_reversal and trough_quarter is None:
                # 經典預設：存銷比反轉向下且訂單轉正
                req_reversal = True
                if c_growth is None:
                    c_growth = 0.0
        elif strategy == "order_visibility":
            strategy_desc = "訂單能見度 (ALT+4) - 合約負債爆發 (QoQ > 15%) 且 能見度極高"
            if c_growth is None:
                c_growth = 15.0
        elif strategy == "roic_growth":
            strategy_desc = "ROIC 高回報選股 (ALT+5) - 超額資本報酬率 (ROIC > 10%) ＋ 法人連續上修"
            if r_roic is None:
                r_roic = 10.0
            if r_slope is None:
                r_slope = 0.0
        elif strategy == "revenue_flash":
            strategy_desc = "營收快報 (ALT+1) - 合約負債大幅增長 (QoQ > 10%) ＋ 穩健股東權益回報 (ROE > 12%)"
            if c_growth is None:
                c_growth = 10.0
            if r_roe is None:
                r_roe = 12.0
        elif strategy == "quick_screener":
            strategy_desc = "全市場快速選股綜合表 - 多維因子全景矩陣掃描"
        else:
            strategy_desc = "自訂多因子複合策略"

        # 2. 獲取股票池並平行抓取因子
        pool = self.get_stock_pool(stock_pool_type)
        factors_list = self.scan_pool(pool, max_workers=max_workers)

        # 3. 逐檔過濾與評定
        matched_stocks = []
        for item in factors_list:
            if "error" in item:
                continue

            passed = True
            signals = []

            # 檢驗合約負債季增率
            c_val = item.get("contract_qoq_growth_pct")
            if c_growth is not None:
                if not self._is_finite_num(c_val) or c_val < c_growth:
                    passed = False
                else:
                    signals.append(f"合約負債季增 +{c_val}%")
            elif self._is_finite_num(c_val) and c_val > 0:
                signals.append(f"合約負債季增 +{c_val}%")

            # 檢驗法人 30 天修正斜率
            s_val = item.get("revision_slope_pct")
            if r_slope is not None:
                if not self._is_finite_num(s_val) or s_val < r_slope:
                    passed = False
                else:
                    signals.append(f"法人30天上修 +{s_val}%")
            elif self._is_finite_num(s_val) and s_val > 0:
                signals.append(f"法人30天上修 +{s_val}%")

            # 檢驗 ROE
            roe_val = item.get("roe_pct")
            if r_roe is not None:
                if not self._is_finite_num(roe_val) or roe_val < r_roe:
                    passed = False
                else:
                    signals.append(f"ROE {roe_val}%")

            # 檢驗 ROIC
            roic_val = item.get("roic_pct")
            if r_roic is not None:
                if not self._is_finite_num(roic_val) or roic_val < r_roic:
                    passed = False
                else:
                    signals.append(f"ROIC {roic_val}%")

            # 檢驗存銷比方向 (向上 / 向下)
            inv_dir = item.get("inv_ratio_direction")
            if inv_trend_direction:
                if inv_trend_direction == "up":
                    if inv_dir != "up":
                        passed = False
                    else:
                        signals.append(f"短期存銷比向上 ({item.get('inv_ratio_trend')})")
                elif inv_trend_direction == "down":
                    if inv_dir != "down":
                        passed = False
                    else:
                        signals.append(f"短期存銷比向下 ({item.get('inv_ratio_trend')})")

            # 檢驗 EPS 長期成長性
            eps_g = item.get("eps_longterm_growth_pct")
            if require_eps_growth:
                if not self._is_finite_num(eps_g) or eps_g <= 0:
                    passed = False
                else:
                    signals.append(f"長期EPS成長 +{eps_g}%")
            if min_eps_growth_pct is not None:
                if not self._is_finite_num(eps_g) or eps_g < min_eps_growth_pct:
                    passed = False
                else:
                    signals.append(f"長期EPS成長 +{eps_g}% (門檻: {min_eps_growth_pct}%)")

            # 檢驗營收谷底季度 (如 Q4 谷底後逐季翻揚)
            if trough_quarter:
                if trough_quarter.upper() == "Q4":
                    if not item.get("is_q4_trough_up", False):
                        passed = False
                    else:
                        signals.append("Q4營收谷底確立並逐季翻揚")
                else:
                    t_q = str(item.get("trough_quarter") or "")
                    if trough_quarter.upper() not in t_q:
                        passed = False
                    else:
                        signals.append(f"{trough_quarter}營收谷底翻揚")

            # 檢驗存銷比見頂反轉
            is_rev = item.get("is_peaked_and_reversing", False)
            if req_reversal:
                if not is_rev:
                    passed = False
                else:
                    signals.append("存銷比見頂反轉確立")
            elif is_rev and not inv_trend_direction:
                signals.append("存銷比見頂反轉確立")

            # 綜合評級判定
            rating = "符合條件"
            if item.get("is_q4_trough_up") and inv_dir == "up" and self._is_finite_num(eps_g) and eps_g > 30:
                rating = "擴產備料加速期 (多因子共振)"
            elif is_rev and self._is_finite_num(c_val) and c_val > 10:
                rating = "左側庫存反轉區 (多因子共振)"
            elif self._is_finite_num(roic_val) and roic_val > 15 and self._is_finite_num(s_val) and s_val > 5:
                rating = "獲利與修正動能轉強"
            elif self._is_finite_num(c_val) and c_val > 20:
                rating = "高訂單能見度"

            item["is_matched"] = passed
            item["rating"] = rating
            item["signals"] = "、".join(signals) if signals else "無符合的信號"

            if passed:
                matched_stocks.append(item)

        # 排序：優先依合約負債季增率、長期EPS成長率或法人修正斜率排序（保留 0.0 不被覆蓋為 -999）
        def _sort_num(val):
            return float(val) if self._is_finite_num(val) else -999.0

        matched_stocks.sort(
            key=lambda x: (
                bool(x.get("is_q4_trough_up", False)),
                _sort_num(x.get("eps_longterm_growth_pct")),
                _sort_num(x.get("contract_qoq_growth_pct")),
                _sort_num(x.get("revision_slope_pct"))
            ),
            reverse=True
        )

        # 4. 4.0 門檻彈性梯度與差一項遺珠探針（Seeing like an Agent）
        pert_rules = []
        if c_growth is not None:
            pert_rules.append({"key": "contract_qoq_growth_pct", "label": "合約負債季增率", "op": ">=", "threshold": float(c_growth), "unit": "%"})
        if r_slope is not None:
            pert_rules.append({"key": "revision_slope_pct", "label": "法人30天修正斜率", "op": ">=", "threshold": float(r_slope), "unit": "%"})
        if r_roe is not None:
            pert_rules.append({"key": "roe_pct", "label": "ROE", "op": ">=", "threshold": float(r_roe), "unit": "%"})
        if r_roic is not None:
            pert_rules.append({"key": "roic_pct", "label": "ROIC", "op": ">=", "threshold": float(r_roic), "unit": "%"})
        if min_eps_growth_pct is not None:
            pert_rules.append({"key": "eps_longterm_growth_pct", "label": "長期EPS成長", "op": ">=", "threshold": float(min_eps_growth_pct), "unit": "%"})

        pert_info = None
        valid_factors = [x for x in factors_list if "error" not in x]
        if pert_rules and valid_factors:
            from holdings.ontology import screen_with_perturbation
            pert_info = screen_with_perturbation(
                valid_factors,
                pert_rules,
                code_key="stock_code",
                name_key="stock_name",
                industry_key="industry",
            )

        return {
            "strategy": strategy,
            "strategy_desc": strategy_desc,
            "total_scanned": len(pool),
            "total_valid_data": len(factors_list),
            "matched_count": len(matched_stocks),
            "matched_stocks": matched_stocks,
            "all_scanned_data": factors_list,
            "threshold_ladder": pert_info["ladder"] if pert_info else None,
            "near_misses": pert_info["near_misses"] if pert_info else [],
            "pool_distribution": pert_info["pool_distribution"] if pert_info else {},
        }

    def screen_inventory_turnaround(self, stock_pool_type: str = "focus") -> dict:
        """支援交接指南與快速指令之存銷比轉折選股入口"""
        return self.screen_stocks(strategy="cheat_tool", stock_pool_type=stock_pool_type)

    def generate_markdown_report(self, screen_result: dict) -> str:
        """產出標準化 Markdown 決策矩陣表格（遵守純文字紅線，嚴禁 LaTeX 數學語法）"""
        if screen_result.get("_mode") == "fundamentals_full_market":
            from holdings.fundamentals import format_fundamental_screen_markdown
            return format_fundamental_screen_markdown(screen_result)
        if screen_result.get("strategy") == "auto_regime":
            from holdings.router import format_router_markdown
            return format_router_markdown(screen_result)
        if screen_result.get("strategy") == "crash_rebound":
            from holdings.crash import format_markdown
            return format_markdown(screen_result)
        strategy_desc = screen_result.get("strategy_desc", "")
        total = screen_result.get("total_scanned", 0)
        matched_count = screen_result.get("matched_count", 0)
        matched = screen_result.get("matched_stocks", [])

        lines = []
        lines.append(f"# 【量化策略選股矩陣】{strategy_desc}")
        lines.append(f"**掃描範圍**：股票池共 {total} 檔 | **篩選通過標的**：共 {matched_count} 檔 | **資料來源**：{'公開資料（TWSE、TPEx、MOPS）' if self.data_source == 'public' else '優分析 API'}")
        lad = screen_result.get("threshold_ladder")
        if lad:
            lines.append(
                f"**門檻鬆緊彈性梯度**：{lad['tight']['label']} {lad['tight']['count']} 檔 ｜ "
                f"標準門檻 {lad['standard']['count']} 檔 ｜ {lad['relax']['label']} {lad['relax']['count']} 檔"
            )
        lines.append("")
        lines.append("---")
        lines.append("## 一、 核心策略篩選結果矩陣")
        lines.append("")

        if not matched:
            lines.append("> 提示：在當前嚴苛條件下，無標的完全符合所有門檻。請參考下方差一項遺珠診斷或切換 `auto_regime` 動態路由。")
            lines.append("")
            nms = screen_result.get("near_misses") or []
            if nms:
                lines.append("## 二、 差一項過關之遺珠診斷（Near-Misses）")
                for nm in nms[:6]:
                    note = f" ｜ *提醒：{nm['ontology_note']}*" if nm.get("ontology_note") else ""
                    lines.append(
                        f"- **{nm['code']} {nm['name']}**：已過 {nm['passed_count']}/{nm['total_rules']} 項（{nm['passed_summary']}），僅差 **{nm['failed_rule']}**{note}"
                    )
                lines.append("")
            return "\n".join(lines)

        # 輸出 Markdown 表格
        lines.append("| 股票代號與名稱 | 合約負債季增率 | 合約負債佔營收比重 | 法人30天上修斜率 | ROIC | ROE | 存銷比趨勢 | 決策評級 | 核心量化信號 |")
        lines.append("| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- |")

        for s in matched:
            code_name = f"{s.get('stock_code')} {s.get('stock_name')}"
            
            c_qoq = s.get("contract_qoq_growth_pct")
            c_qoq_str = f"+{c_qoq}%" if c_qoq is not None and c_qoq > 0 else (f"{c_qoq}%" if c_qoq is not None else "無揭露")

            c_ratio = s.get("contract_to_revenue_ratio_pct")
            c_ratio_str = f"{c_ratio}%" if c_ratio is not None else "無揭露"

            slope = s.get("revision_slope_pct")
            slope_str = f"+{slope}%" if slope is not None and slope > 0 else (f"{slope}%" if slope is not None else "無資料")

            roic = s.get("roic_pct")
            roic_str = f"{roic}%" if roic is not None else "無數據"

            roe = s.get("roe_pct")
            roe_str = f"{roe}%" if roe is not None else "無數據"

            inv_trend = s.get("inv_ratio_trend", "無數據")
            rating = s.get("rating", "符合")
            signals = s.get("signals", "正常")

            lines.append(f"| **{code_name}** | {c_qoq_str} | {c_ratio_str} | {slope_str} | {roic_str} | {roe_str} | {inv_trend} | **{rating}** | {signals} |")

        lines.append("")
        lines.append("---")
        lines.append("## 二、 焦點標的深度微觀量化解析")
        lines.append("")

        for s in matched[:5]:
            lines.append(f"### 標的：{s.get('stock_code')} {s.get('stock_name')} ({s.get('rating')})")
            c_val_str = f"{s.get('contract_latest_val')} 千元" if s.get('contract_latest_val') is not None else "無揭露"
            c_qoq_val = f"+{s.get('contract_qoq_growth_pct')}%" if s.get('contract_qoq_growth_pct') is not None and s.get('contract_qoq_growth_pct') > 0 else (f"{s.get('contract_qoq_growth_pct')}%" if s.get('contract_qoq_growth_pct') is not None else "無數據")
            c_ratio_val = f"{s.get('contract_to_revenue_ratio_pct')}%" if s.get('contract_to_revenue_ratio_pct') is not None else "無數據"
            lines.append(f"- **合約負債動能**：最新一季 [{s.get('contract_latest_quarter')}] 水位 {c_val_str} (QoQ: {c_qoq_val})，佔單季營收比重達 {c_ratio_val}。")

            s_slope_val = f"+{s.get('revision_slope_pct')}%" if s.get('revision_slope_pct') is not None and s.get('revision_slope_pct') > 0 else (f"{s.get('revision_slope_pct')}%" if s.get('revision_slope_pct') is not None else "無顯著調整")
            eps26 = f"{s.get('consensus_avg_eps_2026')} 元" if s.get('consensus_avg_eps_2026') is not None else "無機構共識"
            eps27 = f"{s.get('consensus_avg_eps_2027')} 元" if s.get('consensus_avg_eps_2027') is not None else "無機構共識"
            lines.append(f"- **法人共識預估修正**：30 天 vs 90 天共識修正斜率為 {s_slope_val}，2026E 平均 EPS 為 {eps26}，2027E 平均 EPS 為 {eps27}。")

            roe_str = f"{s.get('roe_pct')}%" if s.get('roe_pct') is not None else "無揭露"
            roic_str = f"{s.get('roic_pct')}%" if s.get('roic_pct') is not None else "無揭露"
            core_eps_str = f"{s.get('core_eps')} 元" if s.get('core_eps') is not None else "無揭露"
            fcf_str = f"{s.get('fcf')} 元" if s.get('fcf') is not None else "無揭露"
            lines.append(f"- **資本運用效率**：ROE: {roe_str} | ROIC: {roic_str} | 每股本業核心 EPS: {core_eps_str} | 自由現金流: {fcf_str}。")

            days_str = f"{s.get('latest_inv_days')} 天" if s.get('latest_inv_days') is not None else "無揭露"
            reversal_note = "【觸發左側庫存反轉區（多因子共振）】" if s.get('is_peaked_and_reversing') else "庫存處於平穩通道。"
            lines.append(f"- **短循環存貨結構**：存銷比軌道 {s.get('inv_ratio_trend')}，最新存貨週轉天數 {days_str}。{reversal_note}")
            lines.append("")

        nms = screen_result.get("near_misses") or []
        if nms:
            lines.append("---")
            lines.append("## 三、 差一項過關之遺珠診斷（Near-Misses — 避免機械式過濾誤殺）")
            lines.append("")
            for nm in nms[:6]:
                note = f" ｜ *商業模式提醒：{nm['ontology_note']}*" if nm.get("ontology_note") else ""
                lines.append(
                    f"- **{nm['code']} {nm['name']}**（{nm['business_model']}）：已過 {nm['passed_count']}/{nm['total_rules']} 項（{nm['passed_summary']}），僅差 **{nm['failed_rule']}**{note}"
                )
            lines.append("")

        return "\n".join(lines)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="UAnalyze Screener Engine")
    parser.add_argument("--strategy", type=str, default="cheat_tool", 
                        choices=["auto_regime", "three_margins_up", "opex_flywheel", "roic_moat", "revenue_breakout", "forensic_turnaround",
                                 "cheat_tool", "order_visibility", "roic_growth", "revenue_flash", "quick_screener", "crash_rebound", "custom"],
                        help="選股策略模式")
    parser.add_argument("--pool", type=str, default="focus", help="股票池：focus, all, 或代碼清單如 '2467,6187,6274'")
    parser.add_argument("--min-contract", type=float, default=None, help="合約負債季增率門檻 (百分比)")
    parser.add_argument("--min-slope", type=float, default=None, help="法人30天上修斜率門檻 (百分比)")
    parser.add_argument("--min-roe", type=float, default=None, help="ROE門檻 (百分比)")
    parser.add_argument("--min-roic", type=float, default=None, help="ROIC門檻 (百分比)")
    parser.add_argument("--require-reversal", action="store_true", help="強制要求存銷比見頂反轉")
    parser.add_argument("--format", type=str, default="markdown", choices=["markdown", "json"], help="輸出格式")

    args = parser.parse_args()

    screener = UAnalyzeScreener()
    res = screener.screen_stocks(
        strategy=args.strategy,
        min_contract_liabilities_growth_qoq=args.min_contract,
        min_revision_slope=args.min_slope,
        min_roe=args.min_roe,
        min_roic=args.min_roic,
        require_inventory_reversal=args.require_reversal,
        stock_pool_type=args.pool
    )

    if args.format == "json":
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        report = screener.generate_markdown_report(res)
        print(report)
