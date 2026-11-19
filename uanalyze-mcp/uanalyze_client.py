import os
import sys
import json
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
        self.base_headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {self.token}",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
        }

    def _get(self, url):
        req = urllib.request.Request(url, headers=self.base_headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return {"error": f"HTTP {e.code}: {e.reason}", "url": url}
        except Exception as e:
            return {"error": str(e), "url": url}

    def get_stock_guide(self, stock_code: str):
        """取得個股 3 階段 20 步深度導航指南"""
        url = f"https://data.uanalyze.com.tw/api/guides/{stock_code}"
        return self._get(url)

    def get_stock_questions(self, stock_code: str):
        """取得個股核心問題與分析"""
        url = f"https://data.uanalyze.com.tw/api/stock-questions?stock_code={stock_code}"
        return self._get(url)

    def get_comparison_pool(self, stock_code: str):
        """取得同業比較族群"""
        url = f"https://cronjob.uanalyze.com.tw/data_fetch/api/StockComparisonStockPool/{stock_code}"
        return self._get(url)

    def calculate_dcf(self, base_param: float, growth_1_5: float, growth_6_10: float, 
                      discount_rate: float = 10.0, terminal_growth: float = 2.0, current_price: float = None):
        """
        優分析兩階段 DCF 折現估值模型
        base_param: 每股參數 (本業EPS或自由現金流)
        growth_1_5: 1~5年複合成長率 (%)
        growth_6_10: 6~10年複合成長率 (%)
        discount_rate: 折現率 / 預期年化報酬率 (%)，預設 10%
        terminal_growth: 永續成長率 (%)，預設 2%
        current_price: 當前股價 (若有提供則計算潛在空間與隱含成長率)
        """
        r = discount_rate / 100.0
        g1 = growth_1_5 / 100.0
        g2 = growth_6_10 / 100.0
        g_term = terminal_growth / 100.0

        # 第 1 到 5 年現金流折現
        present_values = []
        future_eps = base_param
        for year in range(1, 6):
            future_eps = future_eps * (1 + g1)
            pv = future_eps / ((1 + r) ** year)
            present_values.append(pv)

        # 第 6 到 10 年現金流折現
        for year in range(6, 11):
            future_eps = future_eps * (1 + g2)
            pv = future_eps / ((1 + r) ** year)
            present_values.append(pv)

        # 永續終值折現 (Terminal Value)
        # 終值 = 第 10 年現金流 * (1 + 永續成長率) / (折現率 - 永續成長率)
        if r <= g_term:
            r = g_term + 0.01  # 防止除以零或負數
            
        terminal_value = (future_eps * (1 + g_term)) / (r - g_term)
        pv_terminal = terminal_value / ((1 + r) ** 10)

        fair_value = sum(present_values) + pv_terminal
        fair_value = round(fair_value, 2)

        result = {
            "base_param": base_param,
            "growth_1_5_pct": growth_1_5,
            "growth_6_10_pct": growth_6_10,
            "discount_rate_pct": discount_rate,
            "terminal_growth_pct": terminal_growth,
            "fair_value": fair_value,
            "pv_first_10_years": round(sum(present_values), 2),
            "pv_terminal_value": round(pv_terminal, 2)
        }

        if current_price and current_price > 0:
            upside_pct = round(((fair_value - current_price) / current_price) * 100, 2)
            result["current_price"] = current_price
            result["upside_potential_pct"] = upside_pct
            
            # 判斷投資評級
            if upside_pct >= 30:
                result["rating"] = "強力買進 (Strong Buy) - 具大幅安全邊際"
            elif upside_pct >= 15:
                result["rating"] = "分批布局 (Buy) - 估值合理偏低"
            elif upside_pct >= -10:
                result["rating"] = "中立觀望 (Hold) - 估值已充分反映"
            else:
                result["rating"] = "偏高調節 (Reduce/Sell) - 股價透支未來成長"

        return result

if __name__ == "__main__":
    client = UAnalyzeClient()
    print("Testing get_stock_guide for 2449...")
    res = client.get_stock_guide("2449")
    if "data" in res:
        print("Success! Guide stages count:", len(res["data"]["stages"]))
    else:
        print("Response:", res)
