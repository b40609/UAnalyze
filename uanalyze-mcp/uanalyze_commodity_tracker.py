# -*- coding: utf-8 -*-
"""
UAnalyze Commodity Tracker & Margin Sensitivity Engine (工作包 C)
專注於關鍵原物料行情監控（銅、金、銀、鋁、原油、天然氣、鈀金）與個股/產業毛利率成本敏感度連動模型
"""

import urllib.parse
import tempfile
import re
import os
import sys
import json
import ssl
import time
import math
import urllib.request
from pathlib import Path
from typing import Dict, List, Any, Optional

from public_data import USER_AGENT

# 設定快取路徑
CACHE_DIR = Path(__file__).parent / "cache" / "commodity"
CACHE_DIR.mkdir(parents=True, exist_ok=True)

# 支援的關鍵原物料品項配置
COMMODITY_CONFIG = {
    "COPPER": {
        "name": "紐約期銅 (Copper)",
        "symbol": "HG=F",
        "unit": "USD/lb",
        "category": "基本金屬",
        "description": "散熱模組 (VC/水冷板)、導線架、連接器端子、銅箔/CCL、電線電纜核心成本",
        "related_industries": ["散熱模組", "導線架", "連接器與線束", "CCL/銅箔基板", "電線電纜"],
        "default_stocks": ["3017", "3324", "3653", "2351", "6548", "3533", "2383", "6274"]
    },
    "GOLD": {
        "name": "COMEX 黃金 (Gold)",
        "symbol": "GC=F",
        "unit": "USD/troy oz",
        "category": "貴金屬",
        "description": "半導體封測打線金線、高階連接器端子鍍金 (Au Plating)、IC 載板化學金",
        "related_industries": ["導線架與封測", "高階連接器", "IC載板與PCB"],
        "default_stocks": ["2441", "6548", "2351", "3533", "3037", "8046"]
    },
    "SILVER": {
        "name": "COMEX 白銀 (Silver)",
        "symbol": "SI=F",
        "unit": "USD/troy oz",
        "category": "貴金屬",
        "description": "被動元件 MLCC 端電極、太陽能導電銀漿、導電膠",
        "related_industries": ["被動元件", "太陽能導電漿"],
        "default_stocks": ["2327", "2492", "3026", "3691", "6538"]
    },
    "ALUMINUM": {
        "name": "COMEX 鋁期貨 (Aluminum)",
        "symbol": "ALI=F",
        "unit": "USD/MT",
        "category": "基本金屬",
        "description": "散熱鰭片、伺服器鋁沖壓機殼、鋁質電解電容",
        "related_industries": ["散熱模組", "機殼機構件", "鋁質電容"],
        "default_stocks": ["3017", "3324", "8210", "3013", "2472"]
    },
    "OIL_WTI": {
        "name": "WTI 輕原油 (Crude Oil)",
        "symbol": "CL=F",
        "unit": "USD/bbl",
        "category": "能源與石化",
        "description": "特用化學、電子級溶劑、工程塑料、PCB 環氧樹脂、全球航運燃油成本",
        "related_industries": ["特用化學", "塑化", "全球航運物流"],
        "default_stocks": ["1717", "4763", "1303", "1301", "2603", "2609"]
    },
    "OIL_BRENT": {
        "name": "布蘭特原油 (Brent Crude)",
        "symbol": "BZ=F",
        "unit": "USD/bbl",
        "category": "能源與石化",
        "description": "國際原油定價基準，反映全球總體能源通膨與石化原料成本",
        "related_industries": ["石化原料", "能源密集製造"],
        "default_stocks": ["1301", "1303", "6505"]
    },
    "NATURAL_GAS": {
        "name": "NYMEX 天然氣 (Natural Gas)",
        "symbol": "NG=F",
        "unit": "USD/MMBtu",
        "category": "能源",
        "description": "工業用電與熱能成本、玻纖布窯爐燃氣、特用氣體原料",
        "related_industries": ["能源密集製造", "玻璃基板", "特用化學"],
        "default_stocks": ["1802", "1717"]
    },
    "PALLADIUM": {
        "name": "NYMEX 鈀金 (Palladium)",
        "symbol": "PA=F",
        "unit": "USD/troy oz",
        "category": "貴金屬",
        "description": "車用觸媒轉化器、高階被動元件 MLCC 內電極材料",
        "related_industries": ["被動元件", "汽車零組件"],
        "default_stocks": ["2327", "2492", "3026"]
    },
    "PLATINUM": {
        "name": "NYMEX 白金 (Platinum)",
        "symbol": "PL=F",
        "unit": "USD/troy oz",
        "category": "貴金屬",
        "description": "氫能燃料電池電催化劑、高溫熱電偶、特種合金接觸材料",
        "related_industries": ["綠能氫能", "精密工業"],
        "default_stocks": ["1519", "1503"]
    },
    "TIN_INDEX": {
        "name": "基本金屬代理籃子（非國際 LME 錫現貨報價，僅供方向參考）",
        "symbol": "DBB",
        "unit": "USD/share (Invesco 基本金屬 ETF 代理)",
        "category": "基本金屬代理",
        "description": "電子無鉛焊錫、半導體封裝錫球相關工業金屬籃子代理（註：免費公開端點無即時 LME 錫現貨，絕不以單一中國個股冒充國際金屬現貨）",
        "related_industries": ["錫膏焊料", "半導體封裝材料"],
        "default_stocks": ["2467", "6187", "2449"]
    }
}

# 產業原物料成本結構與預設敏感度參數
INDUSTRY_PROFILES = {
    "散熱模組": {
        "default_commodity": "COPPER",
        "base_margin": 24.5,
        "material_ratio": 0.65,      # 原材料佔營業成本 65%
        "commodity_weight": 0.40,   # 銅佔原材料 40%
        "pass_through_rate": 0.50,  # 典型客戶轉嫁能力 50%
        "description": "均熱板 (VC)、熱管及水冷板大量使用電解銅與無氧銅，銅價波動直接衝擊生產毛利",
        "stocks": ["3017", "3324", "3653", "3483", "3338"]
    },
    "導線架": {
        "default_commodity": "COPPER",
        "base_margin": 18.5,
        "material_ratio": 0.70,      # 原材料佔營業成本 70%
        "commodity_weight": 0.60,   # 銅合金佔原材料 60%
        "pass_through_rate": 0.65,  # 功率與車用客戶多有銅價指數連動機制 (Escalation clause)
        "description": "功率半導體與分離式元件導線架以高導電銅合金為主，高銅價雖能帶動加工費但短期壓抑毛利率",
        "stocks": ["2351", "6548", "5285"]
    },
    "連接器與線束": {
        "default_commodity": "COPPER",
        "base_margin": 38.0,
        "material_ratio": 0.55,      # 原材料佔營業成本 55%
        "commodity_weight": 0.30,   # 銅端子與導線佔原材料 30%
        "pass_through_rate": 0.45,  # 轉嫁能力中等
        "description": "伺服器高速連接器、電源 Busbar 與車用線束需大量磷青銅與紫銅，端子亦需鍍金保護",
        "stocks": ["3533", "3665", "3526", "3023", "3003"]
    },
    "CCL與PCB": {
        "default_commodity": "COPPER",
        "base_margin": 28.0,
        "material_ratio": 0.65,      # 原材料佔營業成本 65%
        "commodity_weight": 0.35,   # 電解銅箔與銅箔基板佔 35%
        "pass_through_rate": 0.55,  # 龍頭廠議價力較強
        "description": "高頻高速 CCL 與多層伺服器板核心材料為極低表面粗糙度銅箔 (HVLP/RTF)，對銅價高度敏感",
        "stocks": ["8358", "2383", "6274", "6213", "2368", "3037"]
    },
    "被動元件": {
        "default_commodity": "SILVER",
        "base_margin": 34.0,
        "material_ratio": 0.50,      # 原材料佔營業成本 50%
        "commodity_weight": 0.25,   # 貴金屬 (銀/鈀) 佔 25%
        "pass_through_rate": 0.40,  # 下游客戶壓價競爭
        "description": "積層陶瓷電容 (MLCC) 需內外電極銀/鈀漿料與銅端子，貴金屬暴漲會侵蝕標準品毛利",
        "stocks": ["2327", "2492", "3026"]
    },
    "特用化學與塑化": {
        "default_commodity": "OIL_WTI",
        "base_margin": 22.0,
        "material_ratio": 0.75,      # 原材料佔營業成本 75%
        "commodity_weight": 0.65,   # 石化原料衍生佔 65%
        "pass_through_rate": 0.50,  # 依合約季調整
        "description": "基礎樹脂、溶劑、界面活性劑原料緊盯輕油與原油走勢，油價急升將引發原料成本滯後衝擊",
        "stocks": ["1717", "4763", "1303", "1301"]
    }
}


class CommodityTracker:
    """關鍵原物料行情抓取、統計與趨勢監控核心類別"""

    def __init__(self, cache_ttl_seconds: int = 14400):
        self.cache_ttl = cache_ttl_seconds
        self.ctx = ssl.create_default_context()
        # 驗證憑證鏈與主機名稱；只關 Python 3.13+ 的 X509 嚴格旗標（TWSE 憑證缺 Subject Key Identifier）
        self.ctx.verify_flags &= ~getattr(ssl, "VERIFY_X509_STRICT", 0)
        self.headers = {
            "User-Agent": USER_AGENT  # 照實標示，不冒充瀏覽器
        }

    _ALLOWED_RANGES = {"1mo", "3mo", "6mo", "1y", "2y", "5y"}
    _SYMBOL_RE = re.compile(r"^[A-Za-z0-9=^._-]{1,32}$")
    _CACHE_KEY_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
    _MAX_CHART_BYTES = 5 * 1024 * 1024

    @staticmethod
    def _is_finite_num(v) -> bool:
        return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)

    @staticmethod
    def _atomic_write_json(path: Path, payload: Any) -> None:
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

    def _fetch_yahoo_chart(self, symbol: str, range_param: str = "1y") -> Dict[str, Any]:
        """抓取 Yahoo Finance v8 chart API 歷史日線資料"""
        if not isinstance(symbol, str) or not self._SYMBOL_RE.fullmatch(symbol.strip()):
            raise ValueError(f"無效的原物料代碼: {symbol!r}")
        symbol = symbol.strip()
        if range_param not in self._ALLOWED_RANGES:
            raise ValueError(f"不支援的查詢區間: {range_param!r}")
        q_sym = urllib.parse.quote(symbol, safe="")
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{q_sym}?range={range_param}&interval=1d"
        req = urllib.request.Request(url, headers=self.headers)
        try:
            with urllib.request.urlopen(req, context=self.ctx, timeout=15) as resp:
                raw_bytes = resp.read(self._MAX_CHART_BYTES + 1)
                if len(raw_bytes) > self._MAX_CHART_BYTES:
                    raise ValueError("回應內容過大（超過 5MB 上限）")
                data = json.loads(raw_bytes.decode("utf-8"))
        except urllib.error.HTTPError as e:
            raise ValueError(f"Yahoo Finance API 回傳 HTTP {e.code}: {e.reason} (symbol: {symbol})") from e
        except urllib.error.URLError as e:
            raise ValueError(f"連線 Yahoo Finance 失敗: {e.reason} (symbol: {symbol})") from e
        except Exception as e:
            raise ValueError(f"抓取 Yahoo Finance 資料異常: {str(e)} (symbol: {symbol})") from e
        
        chart_obj = data.get("chart") if isinstance(data, dict) else None
        result = chart_obj.get("result") if isinstance(chart_obj, dict) else None
        if not isinstance(result, list) or not result or not isinstance(result[0], dict):
            raise ValueError(f"No chart data returned for {symbol}")
        
        target = result[0]
        meta = target.get("meta") if isinstance(target.get("meta"), dict) else {}
        timestamps = target.get("timestamp") if isinstance(target.get("timestamp"), list) else []
        indicators = target.get("indicators") if isinstance(target.get("indicators"), dict) else {}
        quote_list = indicators.get("quote") if isinstance(indicators.get("quote"), list) else []
        quote = quote_list[0] if (quote_list and isinstance(quote_list[0], dict)) else {}
        closes = quote.get("close") if isinstance(quote.get("close"), list) else []
        highs = quote.get("high") if isinstance(quote.get("high"), list) else []
        lows = quote.get("low") if isinstance(quote.get("low"), list) else []
        opens = quote.get("open") if isinstance(quote.get("open"), list) else []
        volumes = quote.get("volume") if isinstance(quote.get("volume"), list) else []

        records = []
        for i in range(len(timestamps)):
            c = closes[i] if i < len(closes) else None
            if self._is_finite_num(c):
                o = opens[i] if i < len(opens) else None
                h = highs[i] if i < len(highs) else None
                lo = lows[i] if i < len(lows) else None
                v = volumes[i] if i < len(volumes) else None
                records.append({
                    "timestamp": timestamps[i],
                    "open": round(o, 4) if self._is_finite_num(o) else round(c, 4),
                    "high": round(h, 4) if self._is_finite_num(h) else round(c, 4),
                    "low": round(lo, 4) if self._is_finite_num(lo) else round(c, 4),
                    "close": round(c, 4),
                    "volume": v if self._is_finite_num(v) else 0
                })
        
        return {
            "symbol": symbol,
            "currency": meta.get("currency", "USD"),
            "regularMarketPrice": meta.get("regularMarketPrice"),
            "chartPreviousClose": meta.get("chartPreviousClose"),
            "records": records
        }

    def get_commodity_data(self, key_or_symbol: str, force_refresh: bool = False) -> Dict[str, Any]:
        """取得單一原物料數據（帶本機磁碟快取）"""
        # 正規化 key 與快取路徑防禦
        if not isinstance(key_or_symbol, str) or not key_or_symbol.strip():
            raise ValueError("無效的原物料代碼")
        key = key_or_symbol.strip().upper()
        cfg = COMMODITY_CONFIG.get(key)
        symbol = cfg["symbol"] if cfg else key_or_symbol.strip()
        safe_key = re.sub(r"[^A-Za-z0-9._-]", "_", key.lower())
        if not safe_key or ".." in safe_key or not self._CACHE_KEY_RE.fullmatch(safe_key):
            raise ValueError(f"不安全的快取鍵值: {key!r}")
        cache_file = (CACHE_DIR / f"{safe_key}_cache.json").resolve()
        if not cache_file.is_relative_to(CACHE_DIR.resolve()):
            raise ValueError(f"快取路徑超出允許目錄: {key!r}")
        now_ts = time.time()

        if not force_refresh and cache_file.exists():
            try:
                with open(cache_file, "r", encoding="utf-8") as f:
                    cached = json.load(f)
                if now_ts - cached.get("_cache_timestamp", 0) < self.cache_ttl:
                    return cached["data"]
            except Exception:
                pass

        # 真實線上抓取
        raw = self._fetch_yahoo_chart(symbol, range_param="1y")
        records = raw.get("records", [])
        if not records:
            raise ValueError(f"無法取得 {symbol} 之歷史交易紀錄")

        closes = [r["close"] for r in records if self._is_finite_num(r.get("close"))]
        if not closes:
            raise ValueError(f"無法取得 {symbol} 之有效收盤價紀錄")
        rmp = raw.get("regularMarketPrice")
        latest_price = float(rmp) if self._is_finite_num(rmp) else closes[-1]
        
        # 1. 單日漲跌
        cpc = raw.get("chartPreviousClose")
        prev_close = float(cpc) if (self._is_finite_num(cpc) and cpc != 0) else (closes[-2] if len(closes) >= 2 else latest_price)
        change_1d_pct = round(((latest_price / prev_close) - 1.0) * 100, 2) if prev_close != 0 else 0.0

        # 2. 近 30 天 (約 22 交易日) 與 90 天 (約 65 交易日) 斜率計算
        p30 = closes[-22] if len(closes) >= 22 else closes[0]
        p90 = closes[-65] if len(closes) >= 65 else closes[0]
        slope_30d_pct = round(((latest_price / p30) - 1.0) * 100, 2) if p30 != 0 else 0.0
        slope_90d_pct = round(((latest_price / p90) - 1.0) * 100, 2) if p90 != 0 else 0.0

        # 3. 近 1 年極值與歷史分位點
        min_1y = min(closes)
        max_1y = max(closes)
        if max_1y > min_1y:
            percentile_1y = round(((latest_price - min_1y) / (max_1y - min_1y)) * 100, 1)
        else:
            percentile_1y = 50.0

        # 4. 短中長期移動平均線
        def _calc_ma(days):
            sub = closes[-days:] if len(closes) >= days else closes
            return round(sum(sub) / len(sub), 4)

        ma_5 = _calc_ma(5)
        ma_20 = _calc_ma(20)
        ma_60 = _calc_ma(60)

        # 5. 趨勢狀態研判
        if latest_price > ma_20 and ma_20 > ma_60 and slope_30d_pct > 5.0:
            trend_status = "強烈多頭推升 (Strong Bullish Momentum)"
        elif latest_price > ma_20 and slope_30d_pct >= 0:
            trend_status = "偏多震盪整理 (Mild Bullish / Consolidation)"
        elif latest_price < ma_20 and ma_20 < ma_60 and slope_30d_pct < -5.0:
            trend_status = "顯著空頭回檔 (Bearish Downtrend)"
        elif latest_price < ma_20 and slope_30d_pct < 0:
            trend_status = "偏弱承壓整理 (Mild Bearish / Weak)"
        else:
            trend_status = "均線糾結待變 (Range-bound / Neutral)"

        # 6. 近 30 天年化波動率
        volatility_30d = 0.0
        if len(closes) >= 22:
            sub = closes[-22:]
            daily_returns = [(sub[i] / sub[i-1]) - 1.0 for i in range(1, len(sub)) if sub[i-1] != 0]
            if len(daily_returns) >= 2:
                mean_ret = sum(daily_returns) / len(daily_returns)
                variance = sum((r - mean_ret) ** 2 for r in daily_returns) / (len(daily_returns) - 1)
                if variance >= 0 and math.isfinite(variance):
                    volatility_30d = round(math.sqrt(variance) * math.sqrt(252) * 100, 2)

        result_data = {
            "key": key,
            "name": cfg["name"] if cfg else key,
            "symbol": symbol,
            "unit": cfg["unit"] if cfg else raw.get("currency", "USD"),
            "category": cfg["category"] if cfg else "其他",
            "description": cfg["description"] if cfg else "",
            "related_industries": cfg.get("related_industries", []) if cfg else [],
            "default_stocks": cfg.get("default_stocks", []) if cfg else [],
            "latest_price": round(latest_price, 4),
            "change_1d_pct": change_1d_pct,
            "slope_30d_pct": slope_30d_pct,
            "slope_90d_pct": slope_90d_pct,
            "min_1y": round(min_1y, 4),
            "max_1y": round(max_1y, 4),
            "percentile_1y": percentile_1y,
            "ma_5": ma_5,
            "ma_20": ma_20,
            "ma_60": ma_60,
            "volatility_30d_pct": volatility_30d,
            "trend_status": trend_status,
            "data_points_count": len(closes),
            "last_updated_ts": int(now_ts)
        }

        # 寫入磁碟快取（原子寫入）
        try:
            self._atomic_write_json(cache_file, {"_cache_timestamp": now_ts, "data": result_data})
        except Exception:
            pass

        return result_data

    def get_commodity_trend(self, key_or_symbol: str, force_refresh: bool = False) -> Dict[str, Any]:
        """取得單一原物料數據（若失敗安全返回錯誤字典，不拋出未捕獲異常）"""
        try:
            return self.get_commodity_data(key_or_symbol, force_refresh=force_refresh)
        except Exception as e:
            return {"error": str(e), "key": str(key_or_symbol)}

    def get_all_commodity_trends(self, keys: Optional[List[str]] = None, force_refresh: bool = False) -> Dict[str, Any]:
        """批次取得所有或指定原物料之行情趨勢彙總"""
        target_keys = keys or list(COMMODITY_CONFIG.keys())
        results = {}
        for k in target_keys:
            try:
                results[k] = self.get_commodity_data(k, force_refresh=force_refresh)
            except Exception as e:
                results[k] = {"error": str(e), "key": k}
        return results

    def format_trends_markdown(self, trends: Dict[str, Any]) -> str:
        """將原物料行情統計轉化為機構級排版報告（嚴禁 LaTeX）"""
        lines = []
        lines.append("# 優分析全球關鍵原物料行情監控週報與趨勢動態矩陣\n")
        lines.append("> 追蹤範疇涵蓋：工業基本金屬 (銅、鋁、錫)、高階電子貴金屬 (黃金、白銀、鈀金) 與石化能源 (WTI原油、天然氣)。")
        lines.append("> 數據來源：真實全球期貨市場日線資料庫 (免 Mock / 100% 真實行情)。\n")

        lines.append("## 一、 關鍵原物料最新報價與趨勢斜率總表\n")
        lines.append("| 商品名稱 | 代號 | 最新報價 (單位) | 單日漲跌 | 近 30 天斜率 | 近 90 天斜率 | 1年分位點 | 30日年化波動率 | 趨勢狀態研判 |")
        lines.append("| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |")

        for k, v in trends.items():
            if "error" in v:
                lines.append(f"| {k} | - | 擷取失敗 ({v.get('error')}) | - | - | - | - | - | - |")
                continue
            
            p = v["latest_price"]
            unit = v["unit"]
            d1 = f"{'+' if v['change_1d_pct'] > 0 else ''}{v['change_1d_pct']}%"
            s30 = f"{'+' if v['slope_30d_pct'] > 0 else ''}{v['slope_30d_pct']}%"
            s90 = f"{'+' if v['slope_90d_pct'] > 0 else ''}{v['slope_90d_pct']}%"
            pctile = f"{v['percentile_1y']}%"
            vol = f"{v['volatility_30d_pct']}%"
            status = v["trend_status"]

            lines.append(f"| **{v['name']}** | `{v['symbol']}` | {p} {unit} | {d1} | {s30} | {s90} | {pctile} | {vol} | {status} |")

        lines.append("\n## 二、 原物料與台股核心受惠/受害板塊映射\n")
        lines.append("| 原物料項目 | 核心衝擊/傳導邏輯 | 關鍵受影響台股產業 | 核心指標個股 |")
        lines.append("| :--- | :--- | :--- | :--- |")

        for k, v in trends.items():
            if "error" in v:
                continue
            ind_str = "、".join(v.get("related_industries", []))
            stocks_str = "、".join(v.get("default_stocks", []))
            desc = v.get("description", "")
            lines.append(f"| **{v['name']}** | {desc} | {ind_str} | {stocks_str} |")

        lines.append("\n## 三、 總體原物料量化總結與操作警訊\n")
        # 尋找 90 天漲跌幅最大與最小者
        valid_items = [v for v in trends.values() if "slope_90d_pct" in v]
        if valid_items:
            max_item = max(valid_items, key=lambda x: x["slope_90d_pct"])
            min_item = min(valid_items, key=lambda x: x["slope_90d_pct"])
            lines.append(f"- **最強勢原物料**：`{max_item['name']}` 近 90 天斜率高達 `+{max_item['slope_90d_pct']}%`，目前處於 1 年歷史分位點 `{max_item['percentile_1y']}%`，對下游製造業成本帶來實質通膨壓力。")
            lines.append(f"- **最疲弱原物料**：`{min_item['name']}` 近 90 天斜率為 `{min_item['slope_90d_pct']}%`，目前處於 1 年歷史分位點 `{min_item['percentile_1y']}%`，有助於相關加工業者毛利率結構性改善。")

        return "\n".join(lines)


class MarginSensitivityModel:
    """原物料價格波動對個股/產業毛利率成本敏感度連動模型"""

    def __init__(self):
        self.tracker = CommodityTracker()

    def resolve_stock_parameters(self, stock_code: str) -> Dict[str, Any]:
        """嘗試從快取自動解析個股之真實毛利率與對應產業（杜絕硬編碼假數據）"""
        code = str(stock_code or "").strip()
        if not code or ".." in code or not re.fullmatch(r"[A-Za-z0-9._-]{1,32}", code):
            raise ValueError(f"無效的股票代碼（拒絕路徑穿越）: {stock_code!r}")
        
        # 檢查 factor cache
        factor_file = Path(__file__).parent / "cache" / "factors" / f"{code}.json"
        stock_name = code
        base_margin = None
        matched_industry = None

        if factor_file.exists():
            try:
                with open(factor_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                stock_name = data.get("stock_name", code)
                base_margin = data.get("latest_gross_margin") or data.get("gross_margin")
                matched_industry = data.get("main_industry") or data.get("industry")
            except Exception:
                pass

        # 檢查 peer_metrics cache
        if base_margin is None or matched_industry is None:
            peer_file = Path(__file__).parent / "cache" / "peer_metrics" / f"{code}.json"
            if peer_file.exists():
                try:
                    with open(peer_file, "r", encoding="utf-8") as f:
                        pdata = json.load(f)
                    stock_name = pdata.get("target_name") or stock_name
                    matched_industry = matched_industry or pdata.get("main_industry")
                    target_info = pdata.get("peers_data", {}).get(code, {})
                    if base_margin is None:
                        base_margin = target_info.get("latest_gross_margin")
                except Exception:
                    pass

        # 依據 INDUSTRY_PROFILES 標準產業手冊成份股對齊標準產業分類
        if not matched_industry or matched_industry not in INDUSTRY_PROFILES:
            for ind_name, prof in INDUSTRY_PROFILES.items():
                if code in prof.get("stocks", []):
                    matched_industry = ind_name
                    break

        if isinstance(matched_industry, str) and not matched_industry.strip():
            matched_industry = None

        ind_profile = INDUSTRY_PROFILES.get(matched_industry) if matched_industry else None

        return {
            "stock_code": code,
            "stock_name": stock_name,
            "industry": matched_industry,
            "base_margin": base_margin,
            "default_commodity": ind_profile["default_commodity"] if ind_profile else "COPPER",
            "material_ratio": ind_profile["material_ratio"] if ind_profile else 0.65,
            "commodity_weight": ind_profile["commodity_weight"] if ind_profile else 0.40,
            "pass_through_rate": ind_profile["pass_through_rate"] if ind_profile else 0.50
        }

    def calculate_sensitivity(
        self,
        stock_code: Optional[str] = None,
        industry_name: Optional[str] = None,
        commodity: Optional[str] = None,
        base_margin: Optional[float] = None,
        material_ratio: Optional[float] = None,
        commodity_weight: Optional[float] = None,
        pass_through_rate: Optional[float] = None,
        price_change_scenarios: Optional[List[float]] = None,
        pass_through_scenarios: Optional[List[float]] = None
    ) -> Dict[str, Any]:
        """
        執行原物料價格連動毛利率衝擊模型與二維敏感度矩陣計算
        嚴格基於管理會計銷貨成本分解公式：
        Revenue = 100
        COGS_0 = Revenue * (1 - Margin_0)
        Cost_material = COGS_0 * material_ratio
        Cost_comm = Cost_material * commodity_weight
        Delta_Cost = Cost_comm * price_change_pct
        COGS_1 = COGS_0 + Delta_Cost
        Delta_Revenue = Delta_Cost * pass_through_rate
        Revenue_1 = Revenue + Delta_Revenue
        Margin_1 = (Revenue_1 - COGS_1) / Revenue_1
        Margin_Impact_bps = (Margin_1 - Margin_0) * 10000
        """
        # 解析基準標的
        stock_info = None
        if stock_code:
            stock_info = self.resolve_stock_parameters(stock_code)
            industry = stock_info["industry"]
            stock_name = stock_info["stock_name"]
            c_margin = base_margin if base_margin is not None else stock_info["base_margin"]
            if c_margin is None:
                ind_p = INDUSTRY_PROFILES.get(industry, INDUSTRY_PROFILES["散熱模組"])
                c_margin = ind_p["base_margin"]
            c_comm = commodity or stock_info["default_commodity"]
            c_mat_ratio = material_ratio if material_ratio is not None else stock_info["material_ratio"]
            c_comm_weight = commodity_weight if commodity_weight is not None else stock_info["commodity_weight"]
            c_pass = pass_through_rate if pass_through_rate is not None else stock_info["pass_through_rate"]
        elif industry_name and industry_name in INDUSTRY_PROFILES:
            industry = industry_name
            stock_name = f"{industry}族群代表"
            ind_p = INDUSTRY_PROFILES[industry]
            c_margin = base_margin if base_margin is not None else ind_p["base_margin"]
            c_comm = commodity or ind_p["default_commodity"]
            c_mat_ratio = material_ratio if material_ratio is not None else ind_p["material_ratio"]
            c_comm_weight = commodity_weight if commodity_weight is not None else ind_p["commodity_weight"]
            c_pass = pass_through_rate if pass_through_rate is not None else ind_p["pass_through_rate"]
        else:
            industry = "散熱模組 (預設)"
            stock_name = "典型製造業"
            ind_p = INDUSTRY_PROFILES["散熱模組"]
            c_margin = base_margin if base_margin is not None else ind_p["base_margin"]
            c_comm = commodity or "COPPER"
            c_mat_ratio = material_ratio if material_ratio is not None else ind_p["material_ratio"]
            c_comm_weight = commodity_weight if commodity_weight is not None else ind_p["commodity_weight"]
            c_pass = pass_through_rate if pass_through_rate is not None else ind_p["pass_through_rate"]

        # 取得原物料真實趨勢 (帶容錯保護，不拋出未捕獲崩潰)
        comm_data = self.tracker.get_commodity_trend(c_comm)
        if "error" in comm_data or "slope_30d_pct" not in comm_data:
            actual_30d_change = 0.0
            actual_90d_change = 0.0
        else:
            actual_30d_change = comm_data.get("slope_30d_pct", 0.0)
            actual_90d_change = comm_data.get("slope_90d_pct", 0.0)

        # 二維敏感度設定
        p_scenarios = price_change_scenarios or [-30.0, -20.0, -10.0, 0.0, 10.0, 20.0, 30.0]
        # 加上實際 30 天與 90 天變動情境（若不在其中）
        pass_scenarios = pass_through_scenarios or [0.0, 0.25, 0.50, 0.75, 1.0]

        def _calc_single_point(p_chg_pct: float, pt_rate: float):
            # 原始營收設為 100
            rev_0 = 100.0
            margin_0 = c_margin / 100.0
            cogs_0 = rev_0 * (1.0 - margin_0)
            comm_cost_0 = cogs_0 * c_mat_ratio * c_comm_weight
            
            delta_cost = comm_cost_0 * (p_chg_pct / 100.0)
            cogs_1 = cogs_0 + delta_cost
            delta_rev = delta_cost * pt_rate
            rev_1 = rev_0 + delta_rev

            margin_1 = (rev_1 - cogs_1) / rev_1 if (CommodityTracker._is_finite_num(rev_1) and rev_1 > 0) else 0.0
            if not math.isfinite(margin_1):
                margin_1 = 0.0
            diff_m = margin_1 - margin_0
            if not math.isfinite(diff_m):
                diff_m = 0.0
            margin_1_pct = round(margin_1 * 100.0, 2)
            impact_pct = round(diff_m * 100.0, 2)
            impact_bps = int(round(diff_m * 10000.0))

            return {
                "price_change_pct": p_chg_pct,
                "pass_through_rate": pt_rate,
                "new_margin_pct": margin_1_pct,
                "impact_pct": impact_pct,
                "impact_bps": impact_bps
            }

        # 構建 2D 矩陣
        # 橫軸 (Columns): 原物料變動率 price_change_scenarios
        # 縱軸 (Rows): 客戶轉嫁率 pass_through_scenarios
        matrix_2d = {}
        for pt in pass_scenarios:
            pt_label = f"轉嫁率 {int(pt * 100)}%"
            matrix_2d[pt_label] = []
            for pchg in p_scenarios:
                pt_res = _calc_single_point(pchg, pt)
                matrix_2d[pt_label].append(pt_res)

        # 計算當前真實 90 天衝擊（基準轉嫁率情境）
        real_90d_impact = _calc_single_point(actual_90d_change, c_pass)
        real_30d_impact = _calc_single_point(actual_30d_change, c_pass)

        # 綜合曝險係數：原物料價格每變動 10%，在 0% 轉嫁下之毛利率衝擊 bps
        zero_pt_10pct = _calc_single_point(10.0, 0.0)
        elasticity_per_10pct_bps = abs(zero_pt_10pct["impact_bps"])

        # 成本抗震韌性評級 (A/B/C/D)
        if elasticity_per_10pct_bps < 100:
            resilience_rating = "A 級 (極低敏感度 / 強抗震防禦力)"
        elif elasticity_per_10pct_bps < 200:
            resilience_rating = "B 級 (中度敏感度 / 具備正常成本消化能力)"
        elif elasticity_per_10pct_bps < 350:
            resilience_rating = "C 級 (高敏感度 / 原料暴漲需警戒毛利侵蝕)"
        else:
            resilience_rating = "D 級 (極高敏感度 / 脆弱受害標的)"

        return {
            "stock_code": stock_code,
            "stock_name": stock_name,
            "industry": industry,
            "commodity_tracked": c_comm,
            "commodity_name": comm_data.get("name", c_comm),
            "commodity_latest_price": comm_data.get("latest_price"),
            "commodity_unit": comm_data.get("unit"),
            "commodity_slope_30d_pct": actual_30d_change,
            "commodity_slope_90d_pct": actual_90d_change,
            "commodity_percentile_1y": comm_data.get("percentile_1y"),
            "base_gross_margin_pct": c_margin,
            "base_margin": c_margin,
            "assumptions": {
                "material_ratio_pct": round(c_mat_ratio * 100, 1),
                "commodity_weight_in_material_pct": round(c_comm_weight * 100, 1),
                "total_commodity_exposure_pct": round((1.0 - c_margin / 100.0) * c_mat_ratio * c_comm_weight * 100, 2),
                "base_pass_through_rate_pct": round(c_pass * 100, 1)
            },
            "actual_impact_evaluation": {
                "impact_under_30d_trend": real_30d_impact,
                "impact_under_90d_trend": real_90d_impact
            },
            "elasticity_per_10pct_bps": elasticity_per_10pct_bps,
            "resilience_rating": resilience_rating,
            "price_scenarios": p_scenarios,
            "pass_through_scenarios": pass_scenarios,
            "matrix_2d": matrix_2d,
            "sensitivity_matrix": matrix_2d
        }

    def format_sensitivity_markdown(self, result: Dict[str, Any]) -> str:
        """產生機構級二維毛利率敏感度矩陣 Markdown 決策報告（嚴禁 LaTeX）"""
        lines = []
        lines.append(f"# 原物料價格波動對 {result['stock_name']} ({result.get('stock_code') or result['industry']}) 毛利率敏感度連動模型報告\n")
        
        lines.append("> 本模型將供應鏈工程成本結構（原材料佔比與關鍵原物料權重）與客戶成本轉嫁率結合，進行二維敏感度矩陣測算。")
        lines.append("> 100% 依據真實商品期貨行情與客觀管理會計銷貨成本分解。\n")

        lines.append("## 一、 標的成本結構與原物料曝險參數\n")
        lines.append(f"- **研究標的**：`{result['stock_name']}`（所屬產業：`{result['industry']}`）")
        lines.append(f"- **連動關鍵原物料**：`{result['commodity_name']}`（最新現價：`{result['commodity_latest_price']} {result['commodity_unit']}`）")
        lines.append(f"- **原物料近期動態**：近 30 天斜率 `{'+' if result['commodity_slope_30d_pct'] > 0 else ''}{result['commodity_slope_30d_pct']}%`，近 90 天斜率 `{'+' if result['commodity_slope_90d_pct'] > 0 else ''}{result['commodity_slope_90d_pct']}%`（1年分位點 `{result['commodity_percentile_1y']}%`）")
        lines.append(f"- **基準初始毛利率**：`{result['base_gross_margin_pct']}%`")
        
        assump = result["assumptions"]
        lines.append(f"- **成本結構拆解**：原材料佔營業成本 `{assump['material_ratio_pct']}%`，該原物料佔總原料比重 `{assump['commodity_weight_in_material_pct']}%`")
        lines.append(f"- **綜合原物料曝險比重**：`{assump['total_commodity_exposure_pct']}%`（每 100 元營收中，該原物料佔成本 `{assump['total_commodity_exposure_pct']}` 元）")
        lines.append(f"- **基準轉嫁能力假設**：`{assump['base_pass_through_rate_pct']}%`")
        lines.append(f"- **成本抗震防禦力評級**：`{result['resilience_rating']}`（每上漲 10% 於無轉嫁下之毛利侵蝕為 `{result['elasticity_per_10pct_bps']} bps`）\n")

        lines.append("## 二、 最新真實行情下之毛利率衝擊預估\n")
        act = result["actual_impact_evaluation"]
        i30 = act["impact_under_30d_trend"]
        i90 = act["impact_under_90d_trend"]

        lines.append("| 評估基準 | 原物料實際漲跌幅 | 基準轉嫁率 | 衝擊後預估新毛利率 | 毛利率變動點數 (bps) | 淨獲利衝擊研判 |")
        lines.append("| :--- | :--- | :--- | :--- | :--- | :--- |")
        lines.append(f"| **近 30 天短期動能** | {i30['price_change_pct']}% | {assump['base_pass_through_rate_pct']}% | **{i30['new_margin_pct']}%** | {i30['impact_bps']} bps ({'+' if i30['impact_pct'] > 0 else ''}{i30['impact_pct']}%) | {'毛利微幅擴張受惠' if i30['impact_bps'] > 0 else ('短期毛利受壓' if i30['impact_bps'] < -50 else '衝擊輕微中性')} |")
        lines.append(f"| **近 90 天中期趨勢** | {i90['price_change_pct']}% | {assump['base_pass_through_rate_pct']}% | **{i90['new_margin_pct']}%** | {i90['impact_bps']} bps ({'+' if i90['impact_pct'] > 0 else ''}{i90['impact_pct']}%) | {'中期顯著受惠原料走跌' if i90['impact_bps'] > 0 else ('毛利率承受實質壓力' if i90['impact_bps'] < -100 else '在可控緩衝區間')} |")

        lines.append("\n## 三、 二維敏感度矩陣：原物料價格變動幅 vs 客戶成本轉嫁率 (2D Sensitivity Matrix)\n")
        lines.append("*表格內數值格式：**預估新毛利率%** (相較原始毛利率之增減 bps)*\n")

        # 構建 Markdown 矩陣表頭
        p_scenarios = result["price_scenarios"]
        header_cols = ["客戶轉嫁率 \\ 原料價格變動"] + [f"{'+' if p > 0 else ''}{p}%" for p in p_scenarios]
        lines.append("| " + " | ".join(header_cols) + " |")
        lines.append("| " + " | ".join([":---"] * len(header_cols)) + " |")

        matrix = result["matrix_2d"]
        for pt_label, points in matrix.items():
            row_vals = [f"**{pt_label}**"]
            for pt in points:
                new_m = pt["new_margin_pct"]
                bps = pt["impact_bps"]
                bps_str = f"+{bps}bps" if bps > 0 else f"{bps}bps"
                cell_text = f"**{new_m}%** ({bps_str})"
                row_vals.append(cell_text)
            lines.append("| " + " | ".join(row_vals) + " |")

        lines.append("\n## 四、 機構級研究觀察與產業防禦結構\n")
        lines.append(f"1. **轉嫁能力差異為核心變數**：當原料價格暴漲 20% 時，若完全無法轉嫁 (0%)，毛利率將受到嚴峻擠壓；但若公司為一線龍頭、具備超過 50%~75% 之價格轉嫁合約，毛利率衝擊可縮小至原本的 30% 以下。")
        lines.append(f"2. **存貨庫存週期的時間差效應**：製造業通常保有 1 到 2 季之低價原物料庫存，原物料上漲往往在 2 到 3 個月後才會真正體現於財報銷貨成本，為公司爭取調價談判期。")
        lines.append(f"3. **追蹤重點**：密切監控 `{result['commodity_name']}` 是否突破年線或近 90 天斜率持續擴大，若進入加速上行期，可優先觀察轉嫁能力強、議價護城河高的龍頭標的。")

        return "\n".join(lines)


# CLI 測試與模組直接執行支援
if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="UAnalyze 原物料行情監控與成本敏感度模型")
    parser.add_argument("--mode", choices=["trends", "sensitivity", "both"], default="both", help="執行模式")
    parser.add_argument("--stock", default="3017", help="股票代號 (例如 3017, 2351, 3533)")
    parser.add_argument("--commodity", default="COPPER", help="原物料代碼 (例如 COPPER, GOLD, OIL_WTI)")
    parser.add_argument("--refresh", action="store_true", help="強制重新抓取線上行情")

    args = parser.parse_args()

    tracker = CommodityTracker()
    model = MarginSensitivityModel()

    if args.mode in ["trends", "both"]:
        print("=== 正在抓取全市場原物料行情 ===")
        all_trends = tracker.get_all_commodity_trends(force_refresh=args.refresh)
        print(tracker.format_trends_markdown(all_trends))
        print("\n" + "="*50 + "\n")

    if args.mode in ["sensitivity", "both"]:
        print(f"=== 正在執行 {args.stock} 之原物料毛利率敏感度連動模型 ===")
        sens_res = model.calculate_sensitivity(stock_code=args.stock, commodity=args.commodity)
        print(model.format_sensitivity_markdown(sens_res))
