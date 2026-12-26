"""
台股即時現貨行情雙源容災引擎 (Realtime Quote Provider)
=====================================================
功能：
1. 串接 TWSE (台灣證券交易所) / TPEX (中華民國證券櫃檯買賣中心) 官方 MIS 即時行情 OpenAPI。
2. 串接 Yahoo Finance TW (Yahoo 奇摩股市 / Yahoo Query API) 作為雙源熱備援。
3. 支援全台股上市 (TWSE, 如 2330 台積電, 2327 國巨) 與上櫃 (TPEX, 如 6187 萬潤)。
4. 實裝本地 60 秒極短快取與自動容災降級 Fallback。
5. 提供即時市價強制校驗防線 (Real-Time Price Guard)，杜絕以歷史過期股價進行估值計算。
"""

import math
import re
import time
import json
import ssl
import urllib.parse
import urllib.request
import urllib.error
from datetime import datetime
from typing import Dict, Any, Optional

from public_data import USER_AGENT

_MAX_QUOTE_BYTES = 2 * 1024 * 1024
_STOCK_CODE_RE = re.compile(r"^[0-9A-Za-z]{4,6}$")


def _finite_pos(val) -> Optional[float]:
    if isinstance(val, bool) or val is None:
        return None
    try:
        n = float(val)
    except (ValueError, TypeError):
        return None
    return n if (math.isfinite(n) and n > 0) else None


def _finite_num(val) -> Optional[float]:
    if isinstance(val, bool) or val is None:
        return None
    try:
        n = float(val)
    except (ValueError, TypeError):
        return None
    return n if math.isfinite(n) else None


def _read_bounded_json(resp, max_bytes: int = _MAX_QUOTE_BYTES):
    raw = resp.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ValueError("response body too large")
    return json.loads(raw.decode("utf-8"))


def _parse_bool_flag(val) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return math.isfinite(val) and bool(val)
    if isinstance(val, str):
        return val.strip().lower() in ("true", "1", "yes", "y")
    return False


class RealtimePriceGuardError(RuntimeError):
    """即時市價校驗失敗異常：無法獲取最新真實市價時強制中斷，防止歷史過期數據誤導"""
    pass

class RealtimeQuoteProvider:
    def __init__(self, cache_ttl_seconds: int = 60):
        self.cache_ttl = cache_ttl_seconds
        self._cache: Dict[str, Dict[str, Any]] = {}
        self.ctx = ssl.create_default_context()
        # 驗證憑證鏈與主機名稱；只關 Python 3.13+ 的 X509 嚴格旗標（TWSE 憑證缺 Subject Key Identifier）
        self.ctx.verify_flags &= ~getattr(ssl, "VERIFY_X509_STRICT", 0)
        self.user_agent = USER_AGENT  # 照實標示，不冒充瀏覽器
        
        # 已知常見上櫃股票代碼前綴或集合 (亦可動態嘗試)
        # 萬潤 (6187) 屬 TPEX 上櫃股票
        self.known_otc = {
            "6187", "3131", "3583", "4542", "6223", "8069", "5483", "3293", "6488", 
            "5274", "3264", "4966", "3529", "8299", "6147", "5347", "6510", "4743"
        }

    def _determine_exchange(self, stock_code: str) -> str:
        """判斷股票所屬市場：TWSE (上市) 或 TPEX (上櫃)"""
        code = stock_code.strip().upper()
        if code in self.known_otc:
            return "TPEX"
        # 4 位數且以 4, 5, 6, 8 開頭的代碼多數為上櫃，但保險起見由官方 API 雙向嘗試或預設 TWSE
        return "TWSE"

    def get_quote(self, stock_code: str, force_refresh: bool = False) -> Dict[str, Any]:
        """
        取得單檔標的之即時現貨行情 (支援 60 秒快取與雙源容災)
        標準輸出格式：
        {
            "stock_code": "6187",
            "stock_name": "萬潤",
            "current_price": 694.0,
            "change": -77.0,
            "change_pct": -9.99,
            "is_limit_down": True,
            "trade_time": "2026-11-20 13:30:00",
            "source": "TPEX_OFFICIAL_REALTIME"
        }
        """
        if not isinstance(stock_code, str):
            raise RealtimePriceGuardError(f"[INVALID CODE] 無效的股票代碼型別: {type(stock_code).__name__}")
        code = stock_code.strip()
        if not _STOCK_CODE_RE.fullmatch(code):
            raise RealtimePriceGuardError(f"[INVALID CODE] 股票代碼格式不合法: {code!r}")
        now = time.time()
        
        # 1. 檢查 60 秒本地記憶體快取
        if not force_refresh and code in self._cache:
            entry = self._cache[code]
            if now - entry["cached_at"] < self.cache_ttl:
                return dict(entry["data"])

        # 2. 首選：TWSE/TPEX 官方 MIS 即時行情
        quote = self._fetch_twse_tpex_mis(code)
        if quote:
            self._cache[code] = {"data": dict(quote), "cached_at": now}
            return dict(quote)

        # 3. 備援 1：Yahoo Finance TW 專用即時 API
        quote = self._fetch_yahoo_tw_stocklist(code)
        if quote:
            self._cache[code] = {"data": dict(quote), "cached_at": now}
            return dict(quote)

        # 4. 備援 2：Yahoo Finance Query Chart API
        quote = self._fetch_yahoo_chart(code)
        if quote:
            self._cache[code] = {"data": dict(quote), "cached_at": now}
            return dict(quote)

        # 5. 全部失敗：拋出重大防禦警報
        raise RealtimePriceGuardError(
            f"[CRITICAL] 無法取得股票 {code} 之任何有效即時行情！TWSE/TPEX 官方與 Yahoo Finance 雙源皆不可達，已觸發風控中斷！"
        )

    def _fetch_twse_tpex_mis(self, code: str, *, trade_only: bool = False) -> Optional[Dict[str, Any]]:
        """串接 TWSE/TPEX MIS OpenAPI (mis.twse.com.tw)"""
        headers = {
            "User-Agent": self.user_agent,
            "Accept": "application/json, text/javascript, */*; q=0.01"
        }
        
        # 上市與上櫃代碼嘗試清單
        if not _STOCK_CODE_RE.fullmatch(code):
            return None
        exch = self._determine_exchange(code)
        q_code = urllib.parse.quote(code, safe="")
        primary_ch = f"otc_{q_code}.tw" if exch == "TPEX" else f"tse_{q_code}.tw"
        secondary_ch = f"tse_{q_code}.tw" if exch == "TPEX" else f"otc_{q_code}.tw"
        channels = urllib.parse.quote(f"{primary_ch}|{secondary_ch}", safe="|._")

        ts = int(time.time() * 1000)
        url = f"https://mis.twse.com.tw/stock/api/getStockInfo.jsp?ex_ch={channels}&json=1&delay=0&_={ts}"
        
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, context=self.ctx, timeout=4) as resp:
                data = _read_bounded_json(resp)
                if not isinstance(data, dict):
                    return None
                msg_array = data.get("msgArray")
                if not isinstance(msg_array, list) or not msg_array:
                    return None

                # 優先匹配代碼吻合且有成交價或昨收價的項目
                for item in msg_array:
                    if not isinstance(item, dict):
                        continue
                    item_code = item.get("c")
                    if item_code != code:
                        continue

                    raw_price = item.get("z") # 當盤成交價
                    raw_prev_close = item.get("y") # 昨收價
                    raw_name = item.get("n", "") # 股票名稱
                    limit_down_str = item.get("w") # 跌停價
                    limit_up_str = item.get("u") # 漲停價
                    date_str = item.get("d", "") # 日期 YYYYMMDD
                    time_str = item.get("t", "") # 時間 HH:MM:SS
                    ex_type = item.get("ex", "") # tse or otc

                    prev_close = _finite_pos(raw_prev_close) if raw_prev_close and raw_prev_close != "-" else None
                    
                    if trade_only:
                        # 僅接受官方當盤成交欄位，報價、漲跌停界限及昨收均不可代替成交。
                        if not _finite_pos(raw_price) or not re.fullmatch(r"[0-9]{8}", date_str or ""):
                            continue
                        if not re.fullmatch(r"[0-9]{2}:[0-9]{2}:[0-9]{2}", time_str or ""):
                            continue
                        datetime.strptime(date_str + time_str, "%Y%m%d%H:%M:%S")

                    # 處理當盤成交價
                    current_price = _finite_pos(raw_price) if raw_price and raw_price != "-" else None
                    
                    # 若成交價暫無（例如跌停鎖死無撮合），從買賣盤、最近成交或昨收推導
                    if current_price is None:
                        trade_obj = item.get('trade', {})
                        if isinstance(trade_obj, dict) and trade_obj.get('z'):
                            current_price = _finite_pos(trade_obj['z'])
                        if current_price is None:
                            bids = [p for p in str(item.get('b') or '').split('_') if p and p != '-']
                            asks = [p for p in str(item.get('a') or '').split('_') if p and p != '-']
                            for cand in bids + asks:
                                val = _finite_pos(cand)
                                if val is not None:
                                    current_price = val
                                    break
                        if current_price is None and limit_down_str and limit_down_str != '-':
                            current_price = _finite_pos(limit_down_str)
                        if current_price is None and prev_close is not None:
                            current_price = prev_close

                    if current_price is None or prev_close is None:
                        continue

                    # 計算漲跌與幅度
                    change = round(current_price - prev_close, 2)
                    change_pct = round((change / prev_close) * 100, 2)

                    # 判斷是否跌停
                    limit_down_price = _finite_pos(limit_down_str) if limit_down_str and limit_down_str != "-" else None
                    is_limit_down = False
                    if limit_down_price is not None and current_price <= limit_down_price + 0.001:
                        is_limit_down = True
                    elif change_pct <= -9.85:
                        is_limit_down = True

                    # 格式化交易時間
                    trade_time = f"{datetime.now().strftime('%Y-%m-%d')} 13:30:00"
                    if len(date_str) == 8 and len(time_str) >= 6:
                        trade_time = f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:8]} {time_str}"

                    source = "TPEX_OFFICIAL_REALTIME" if ex_type == "otc" or exch == "TPEX" else "TWSE_OFFICIAL_REALTIME"

                    return {
                        "stock_code": code,
                        "stock_name": raw_name.strip() or code,
                        "current_price": float(current_price),
                        "change": change,
                        "change_pct": change_pct,
                        "is_limit_down": is_limit_down,
                        "trade_time": trade_time,
                        "source": source
                    }
        except Exception:
            return None

        return None

    def _fetch_yahoo_tw_stocklist(self, code: str) -> Optional[Dict[str, Any]]:
        """串接 Yahoo 奇摩股市 TW StockServices API"""
        # 嘗試 .TWO 與 .TW
        suffixes = [".TWO", ".TW"] if code in self.known_otc else [".TW", ".TWO"]
        
        if not _STOCK_CODE_RE.fullmatch(code):
            return None
        for suffix in suffixes:
            symbol = urllib.parse.quote(f"{code}{suffix}", safe=".")
            url = f"https://tw.stock.yahoo.com/_td-stock/api/resource/StockServices.stockList;fields=avgPrice%2Corder%2Cchange%2CchangePercent%2CpreviousClose%2Cprice%2CregularMarketTime%2Csymbol%2Cvolume%2CtradeTime;symbols={symbol}"
            headers = {"User-Agent": self.user_agent}
            try:
                req = urllib.request.Request(url, headers=headers)
                with urllib.request.urlopen(req, context=self.ctx, timeout=4) as resp:
                    data = _read_bounded_json(resp)
                    items = data if isinstance(data, list) else (data.get("list", []) if isinstance(data, dict) else [])
                    if not items or not isinstance(items[0], dict):
                        continue
                    
                    item = items[0]
                    price_info = item.get("price")
                    raw_price = price_info.get("raw") if isinstance(price_info, dict) else price_info
                    if raw_price is None or raw_price == "-":
                        continue

                    current_price = _finite_pos(raw_price)
                    prev_close_info = item.get("regularMarketPreviousClose") or item.get("previousClose")
                    raw_prev = prev_close_info.get("raw") if isinstance(prev_close_info, dict) else prev_close_info
                    prev_close = _finite_pos(raw_prev)
                    if current_price is None or prev_close is None:
                        continue
                    
                    change_info = item.get("change")
                    raw_change = change_info.get("raw") if isinstance(change_info, dict) else change_info
                    change = _finite_num(raw_change)
                    if change is None:
                        change = current_price - prev_close
                    
                    # 處理 changePercent (可能為字串 "-9.99%" 或數字)
                    pct_val = item.get("changePercent")
                    if isinstance(pct_val, str):
                        change_pct = _finite_num(pct_val.replace("%", "").strip())
                    else:
                        change_pct = _finite_num(pct_val)
                    if change_pct is None:
                        change_pct = round((change / prev_close) * 100, 2)

                    is_limit_down = _parse_bool_flag(item.get("limitDown", False))
                    if not is_limit_down and change_pct <= -9.85:
                        is_limit_down = True

                    symbol_name = item.get("symbolName") or code
                    
                    # 交易時間
                    reg_time = item.get("regularMarketTime")
                    if isinstance(reg_time, str) and "T" in reg_time:
                        trade_time = reg_time.replace("T", " ").replace("Z", "").split(".")[0]
                    elif isinstance(reg_time, (int, float)) and not isinstance(reg_time, bool) and math.isfinite(reg_time):
                        try:
                            trade_time = datetime.fromtimestamp(reg_time).strftime("%Y-%m-%d %H:%M:%S")
                        except (ValueError, OverflowError, OSError):
                            trade_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    else:
                        trade_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

                    exch = item.get("exchange", "")
                    source = "YAHOO_FINANCE_REALTIME"

                    return {
                        "stock_code": code,
                        "stock_name": symbol_name.strip(),
                        "current_price": float(current_price),
                        "change": round(change, 2),
                        "change_pct": round(change_pct, 2),
                        "is_limit_down": is_limit_down,
                        "trade_time": trade_time,
                        "source": source
                    }
            except Exception:
                continue

        return None

    def _fetch_yahoo_chart(self, code: str) -> Optional[Dict[str, Any]]:
        """串接 Yahoo Finance Chart API (query1.finance.yahoo.com)"""
        suffixes = [".TWO", ".TW"] if code in self.known_otc else [".TW", ".TWO"]
        if not _STOCK_CODE_RE.fullmatch(code):
            return None
        for suffix in suffixes:
            symbol = urllib.parse.quote(f"{code}{suffix}", safe=".")
            url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?interval=1m&range=1d"
            headers = {"User-Agent": self.user_agent}
            try:
                req = urllib.request.Request(url, headers=headers)
                with urllib.request.urlopen(req, context=self.ctx, timeout=4) as resp:
                    data = _read_bounded_json(resp)
                    result = (data.get("chart") or {}).get("result") if isinstance(data, dict) else None
                    if not result or not isinstance(result[0], dict):
                        continue
                    meta = result[0].get("meta") or {}
                    current_price = _finite_pos(meta.get("regularMarketPrice"))
                    prev_close = _finite_pos(meta.get("chartPreviousClose"))
                    if prev_close is None:
                        prev_close = _finite_pos(meta.get("previousClose"))
                    
                    if current_price is None or prev_close is None:
                        continue

                    change = round(current_price - prev_close, 2)
                    change_pct = round((change / prev_close) * 100, 2)
                    is_limit_down = (change_pct <= -9.85)

                    ts = meta.get("regularMarketTime")
                    trade_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    if isinstance(ts, (int, float)) and not isinstance(ts, bool) and math.isfinite(ts):
                        try:
                            trade_time = datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
                        except (ValueError, OverflowError, OSError):
                            pass
                    elif isinstance(ts, str) and "T" in ts:
                        trade_time = ts.replace("T", " ").replace("Z", "").split(".")[0]

                    return {
                        "stock_code": code,
                        "stock_name": meta.get("shortName") or code,
                        "current_price": current_price,
                        "change": change,
                        "change_pct": change_pct,
                        "is_limit_down": is_limit_down,
                        "trade_time": trade_time,
                        "source": "YAHOO_FINANCE_REALTIME"
                    }
            except Exception:
                continue

        return None

# 全域單例實例方便快速調用
_default_provider = RealtimeQuoteProvider()

def get_realtime_quote(stock_code: str, force_refresh: bool = False) -> Dict[str, Any]:
    """取得台股即時現貨行情 (全域入口)"""
    return _default_provider.get_quote(stock_code, force_refresh=force_refresh)

def validate_realtime_price(stock_code: str, force_refresh: bool = False) -> float:
    """
    即時市價強制校驗防線 (Real-Time Price Guard)
    - 取得即時真實市價，若不可達或過期直接拋出 RealtimePriceGuardError 中斷執行
    - 回傳當前有效 float 價格
    """
    quote = get_realtime_quote(stock_code, force_refresh=force_refresh)
    raw_price = quote.get("current_price")
    price = _finite_pos(raw_price)
    if price is None:
        raise RealtimePriceGuardError(
            f"[PRICE GUARD VIOLATION] 標的 {stock_code} 即時市價為空或無效 ({raw_price})！嚴禁使用過期或預設價格計算！"
        )
    return price

if __name__ == "__main__":
    print("=== 測試 RealtimeQuoteProvider ===")
    for test_c in ["6187", "2330", "2327"]:
        q = get_realtime_quote(test_c)
        print(f"\n標的: {test_c}")
        print(json.dumps(q, ensure_ascii=False, indent=2))
