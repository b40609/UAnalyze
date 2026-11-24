"""持股總表的公開資料來源：證交所（TWSE）、櫃買中心（TPEx）、集保（TDCC）。

- 一律透過 public_data.PublicHttp：白名單主機、照實 User-Agent、SSL 驗證、同主機節流、快取。
- 解析函式都是純函式（輸入原始位元組，輸出 list[dict]），離線可測。
- 單位統一：股數類換成「張」（1 張 = 1,000 股），價格是元。
- 每列都帶 src（來源網址）。日期一律 YYYY-MM-DD。

端點都在 2026-11-21 實測過（見 docs/持股總表-第一版.md 的「資料來源」）。
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from public_data import PublicHttp, PublicDataError  # noqa: E402

TWSE = "https://www.twse.com.tw/rwd/zh"
TPEX = "https://www.tpex.org.tw/www/zh-tw"
TDCC_1_5 = "https://opendata.tdcc.com.tw/getOD.ashx?id=1-5"


def num(s):
    """'1,234' -> 1234.0；'--'、''、None -> None。"""
    if s is None:
        return None
    s = str(s).replace(",", "").replace("+", "").strip()
    if s in ("", "--", "---", "-", "X", "除權息", "除息", "除權"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def roc_to_iso(s: str) -> str:
    """'115/11/02' -> '2026-11-02'。"""
    y, m, d = ("".join(ch for ch in x if ch.isdigit()) for x in s.strip().split("/"))  # TPEx 有時在日期後加 *（例如新上櫃首日）
    return f"{int(y) + 1911:04d}-{int(m):02d}-{int(d):02d}"


def ymd(d: dt.date) -> str:
    return d.strftime("%Y%m%d")


def slash(d: dt.date) -> str:
    return d.strftime("%Y/%m/%d")


def _json(raw: bytes) -> dict:
    return json.loads(raw.decode("utf-8"))


def _clean_name(s: str) -> str:
    return (s or "").strip()


# ── 解析：TWSE ─────────────────────────────────────────────────────────

def parse_twse_stock_day(raw: bytes, code: str, src: str) -> list[dict]:
    j = _json(raw)
    if j.get("stat") != "OK":
        return []
    out = []
    for r in j.get("data", []):
        out.append({"code": code, "date": roc_to_iso(r[0]), "open": num(r[3]), "high": num(r[4]),
                    "low": num(r[5]), "close": num(r[6]), "volume": (num(r[1]) or 0) / 1000, "src": src})
    return out


def parse_twse_quotes(raw: bytes, date: str, src: str) -> list[dict]:
    """MI_INDEX type=ALLBUT0999：找欄位以「證券代號」開頭的那張表。"""
    j = _json(raw)
    for t in j.get("tables", []):
        f = t.get("fields") or []
        if f[:2] == ["證券代號", "證券名稱"]:
            i = {k: f.index(k) for k in ("成交股數", "開盤價", "最高價", "最低價", "收盤價")}
            return [{"code": r[0].strip(), "name": _clean_name(r[1]), "date": date,
                     "open": num(r[i["開盤價"]]), "high": num(r[i["最高價"]]), "low": num(r[i["最低價"]]),
                     "close": num(r[i["收盤價"]]), "volume": (num(r[i["成交股數"]]) or 0) / 1000, "src": src}
                    for r in t.get("data", [])]
    return []


def parse_twse_t86(raw: bytes, date: str, src: str) -> list[dict]:
    j = _json(raw)
    if j.get("stat") != "OK":
        return []
    f = j["fields"]
    ix = {
        "f1": f.index("外陸資買賣超股數(不含外資自營商)"),
        "f2": f.index("外資自營商買賣超股數"),
        "trust": f.index("投信買賣超股數"),
        "dealer": f.index("自營商買賣超股數"),
        "total": f.index("三大法人買賣超股數"),
    }
    out = []
    for r in j["data"]:
        k = lambda n: (num(r[ix[n]]) or 0) / 1000  # noqa: E731
        out.append({"code": r[0].strip(), "date": date, "foreign": k("f1") + k("f2"), "trust": k("trust"),
                    "dealer": k("dealer"), "total": k("total"), "src": src})
    return out


def parse_twse_margin(raw: bytes, date: str, src: str) -> list[dict]:
    j = _json(raw)
    for t in j.get("tables", []):
        f = t.get("fields") or []
        if f[:2] == ["代號", "名稱"] and f.count("今日餘額") == 2:
            a, b = [i for i, x in enumerate(f) if x == "今日餘額"]
            return [{"code": r[0].strip(), "date": date, "margin": num(r[a]), "short": num(r[b]), "src": src}
                    for r in t.get("data", [])]
    return []


def parse_twse_sbl(raw: bytes, date: str, src: str) -> list[dict]:
    """TWT93U：後半段是借券賣出（單位：股）。欄位名稱前後兩段重複，用位置取：當日賣出 9、當日餘額 12。"""
    j = _json(raw)
    if j.get("stat") != "OK":
        return []
    return [{"code": r[0].strip(), "date": date, "sbl_sell": (num(r[9]) or 0) / 1000,
             "sbl_bal": (num(r[12]) or 0) / 1000, "src": src} for r in j.get("data", [])]


def parse_twse_per(raw: bytes, date: str, src: str) -> list[dict]:
    j = _json(raw)
    if j.get("stat") != "OK":
        return []
    f = j["fields"]
    i_pe, i_pb, i_y = f.index("本益比"), f.index("股價淨值比"), f.index("殖利率(%)")
    return [{"code": r[0].strip(), "date": date, "pe": num(r[i_pe]), "pb": num(r[i_pb]), "yield": num(r[i_y]),
             "src": src} for r in j["data"]]


# ── 解析：TPEx ─────────────────────────────────────────────────────────

def _tpex_table(raw: bytes) -> dict | None:
    j = _json(raw)
    tabs = j.get("tables") or []
    return tabs[0] if tabs and tabs[0].get("data") else None


def parse_tpex_stock_month(raw: bytes, code: str, src: str) -> list[dict]:
    """tradingStock：日期、成交張數、成交仟元、開、高、低、收、漲跌、筆數。"""
    t = _tpex_table(raw)
    if not t:
        return []
    return [{"code": code, "date": roc_to_iso(r[0]), "open": num(r[3]), "high": num(r[4]), "low": num(r[5]),
             "close": num(r[6]), "volume": num(r[1]) or 0, "src": src} for r in t["data"]]


def parse_tpex_quotes(raw: bytes, date: str, src: str) -> list[dict]:
    t = _tpex_table(raw)
    if not t:
        return []
    f = t["fields"]
    i = {k: f.index(k) for k in ("收盤", "開盤", "最高", "最低", "成交股數")}
    return [{"code": r[0].strip(), "name": _clean_name(r[1]), "date": date, "open": num(r[i["開盤"]]),
             "high": num(r[i["最高"]]), "low": num(r[i["最低"]]), "close": num(r[i["收盤"]]),
             "volume": (num(r[i["成交股數"]]) or 0) / 1000, "src": src} for r in t["data"]]


def parse_tpex_insti(raw: bytes, date: str, src: str) -> list[dict]:
    """dailyTrade sect=EW：欄位名稱重複，用位置取。
    2-4 外資（不含外資自營商）、5-7 外資自營商、8-10 外資合計、11-13 投信、
    14-16 自營商（自行）、17-19 自營商（避險）、20-22 自營商合計、23 三大法人合計。"""
    t = _tpex_table(raw)
    if not t:
        return []
    out = []
    for r in t["data"]:
        k = lambda i: (num(r[i]) or 0) / 1000  # noqa: E731
        out.append({"code": r[0].strip(), "date": date, "foreign": k(10), "trust": k(13), "dealer": k(22),
                    "total": k(23), "src": src})
    return out


def parse_tpex_margin(raw: bytes, date: str, src: str) -> list[dict]:
    t = _tpex_table(raw)
    if not t:
        return []
    f = t["fields"]
    a, b = f.index("資餘額"), f.index("券餘額")
    return [{"code": r[0].strip(), "date": date, "margin": num(r[a]), "short": num(r[b]), "src": src}
            for r in t["data"]]


def parse_tpex_sbl(raw: bytes, date: str, src: str) -> list[dict]:
    t = _tpex_table(raw)
    if not t:
        return []
    return [{"code": r[0].strip(), "date": date, "sbl_sell": (num(r[9]) or 0) / 1000,
             "sbl_bal": (num(r[12]) or 0) / 1000, "src": src} for r in t["data"]]


def parse_tpex_per(raw: bytes, date: str, src: str) -> list[dict]:
    t = _tpex_table(raw)
    if not t:
        return []
    f = t["fields"]
    i_pe, i_pb, i_y = f.index("本益比"), f.index("股價淨值比"), f.index("殖利率(%)")
    return [{"code": r[0].strip(), "date": date, "pe": num(r[i_pe]), "pb": num(r[i_pb]), "yield": num(r[i_y]),
             "src": src} for r in t["data"]]


def _roc_any(s: str) -> str:
    """115年11月20日、115/11/20、1070102、980715 → 西元 YYYY-MM-DD。"""
    s = (s or "").strip()
    if "/" in s or "年" in s:
        t = s.replace("年", "/").replace("月", "/").replace("日", "").strip("/")
        parts = ["".join(ch for ch in x if ch.isdigit()) for x in t.split("/")]
        y, m, d = parts[0], parts[1], parts[2]
        return f"{int(y) + 1911:04d}-{int(m):02d}-{int(d):02d}"
    digits = "".join(ch for ch in s if ch.isdigit())
    if len(digits) == 8 and digits.startswith(("19", "20")):
        return f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}"
    if len(digits) in (6, 7):
        y, m, d = digits[:-4], digits[-4:-2], digits[-2:]
        return f"{int(y) + 1911:04d}-{int(m):02d}-{int(d):02d}"
    raise ValueError(f"無法解析民國日期：{s}")


def parse_twse_taiex(raw: bytes, src: str) -> list[dict]:
    """TWSE TAIEX/MI_5MINS_HIST：加權股價指數每日開高低收。"""
    j = _json(raw)
    if j.get("stat") != "OK":
        return []
    out = []
    for r in j.get("data") or []:
        try:
            iso = _roc_any(r[0])
        except ValueError:
            continue
        cl = num(r[4])
        if cl is None:
            continue
        out.append({"date": iso, "open": num(r[1]), "high": num(r[2]), "low": num(r[3]), "close": cl, "src": src})
    return out


def _adj_row(code: str, iso: str, kind: str, pre: float | None, ref: float | None, src: str) -> dict | None:
    if not code or pre is None or ref is None or pre <= 0 or ref <= 0:
        return None
    factor = round(pre / ref, 8)
    # 排除極端異常資料（單次倍數過於離譜，例如 0.01 倍或 100 倍以上）
    if not (0.05 <= factor <= 20.0):
        return None
    return {"code": code, "date": iso, "kind": kind, "pre_close": pre, "ref_price": ref, "factor": factor, "src": src}


def parse_twse_exright(raw: bytes, src: str) -> list[dict]:
    """TWSE exRight/TWT49U：除權除息計算結果表。"""
    j = _json(raw)
    if j.get("stat") != "OK":
        return []
    f = j.get("fields") or []
    i_d = f.index("資料日期") if "資料日期" in f else 0
    i_c = f.index("股票代號") if "股票代號" in f else 1
    i_pre = f.index("除權息前收盤價") if "除權息前收盤價" in f else 3
    i_ref = f.index("除權息參考價") if "除權息參考價" in f else 4
    out = []
    for r in j.get("data") or []:
        try:
            iso = _roc_any(r[i_d])
        except ValueError:
            continue
        row = _adj_row(str(r[i_c]).strip(), iso, "ex", num(r[i_pre]), num(r[i_ref]), src)
        if row:
            out.append(row)
    return out


def parse_tpex_exright(raw: bytes, src: str) -> list[dict]:
    """TPEx bulletin/exDailyQ：上櫃除權除息歷史表。"""
    t = _tpex_table(raw)
    if not t:
        return []
    f = t.get("fields") or []
    i_d = f.index("除權息日期") if "除權息日期" in f else 0
    i_c = f.index("代號") if "代號" in f else 1
    i_pre = f.index("除權息前收盤價") if "除權息前收盤價" in f else 3
    i_ref = f.index("除權息參考價") if "除權息參考價" in f else 4
    out = []
    for r in t.get("data") or []:
        try:
            iso = _roc_any(r[i_d])
        except ValueError:
            continue
        row = _adj_row(str(r[i_c]).strip(), iso, "ex", num(r[i_pre]), num(r[i_ref]), src)
        if row:
            out.append(row)
    return out


def parse_twse_capred(raw: bytes, src: str) -> list[dict]:
    """TWSE reducation/TWTAUU：上市減資恢復買賣參考價表（民國 100 年起提供）。"""
    j = _json(raw)
    if j.get("stat") != "OK":
        return []
    f = j.get("fields") or []
    i_d = f.index("恢復買賣日期") if "恢復買賣日期" in f else 0
    i_c = f.index("股票代號") if "股票代號" in f else 1
    i_pre = f.index("停止買賣前收盤價格") if "停止買賣前收盤價格" in f else 3
    i_ref = f.index("恢復買賣參考價") if "恢復買賣參考價" in f else 4
    out = []
    for r in j.get("data") or []:
        try:
            iso = _roc_any(r[i_d])
        except ValueError:
            continue
        row = _adj_row(str(r[i_c]).strip(), iso, "capred", num(r[i_pre]), num(r[i_ref]), src)
        if row:
            out.append(row)
    return out


def parse_tpex_capred(raw: bytes, src: str) -> list[dict]:
    """TPEx bulletin/revivt：上櫃減資恢復買賣參考價表。"""
    t = _tpex_table(raw)
    if not t:
        return []
    f = t.get("fields") or []
    i_d = f.index("恢復買賣日期") if "恢復買賣日期" in f else 0
    i_c = f.index("股票代號") if "股票代號" in f else 1
    i_pre = f.index("最後交易日之收盤價格") if "最後交易日之收盤價格" in f else 3
    i_ref = f.index("減資恢復買賣開始日參考價格") if "減資恢復買賣開始日參考價格" in f else 4
    out = []
    for r in t.get("data") or []:
        try:
            iso = _roc_any(r[i_d])
        except ValueError:
            continue
        row = _adj_row(str(r[i_c]).strip(), iso, "capred", num(r[i_pre]), num(r[i_ref]), src)
        if row:
            out.append(row)
    return out


def parse_stock_per_month(raw: bytes, code: str, src: str) -> list[dict]:
    """個股一個月的每日本益比、股價淨值比、殖利率（TWSE BWIBBU 或 TPEx peQryStock）。"""
    j = _json(raw)
    if "tables" in j:
        t = _tpex_table(raw) or {}
        f, data = t.get("fields") or [], t.get("data") or []
    elif j.get("stat") == "OK":
        f, data = j["fields"], j.get("data") or []
    else:
        return []
    if not data:
        return []
    i_d, i_pe, i_pb, i_y = f.index("日期"), f.index("本益比"), f.index("股價淨值比"), f.index("殖利率(%)")
    return [{"code": code, "date": _roc_any(r[i_d]), "pe": num(r[i_pe]), "pb": num(r[i_pb]), "yield": num(r[i_y]),
             "src": src} for r in data]


# ── 解析：TDCC 集保股權分散表 ─────────────────────────────────────────

# 持股分級：12～15 是 400 張以上，15 是 1,000 張以上，17 是合計。
BIG_LEVELS = {12, 13, 14, 15}


def parse_tdcc(raw: bytes, codes: set[str] | None, src: str) -> list[dict]:
    text = raw.decode("utf-8-sig")
    agg: dict[tuple, dict] = {}
    for r in csv.DictReader(io.StringIO(text)):
        code = r["證券代號"].strip()
        if codes is not None and code not in codes:
            continue
        d = r["資料日期"].strip()
        key = (code, f"{d[:4]}-{d[4:6]}-{d[6:]}")
        a = agg.setdefault(key, {"code": code, "date": key[1], "big400_pct": 0.0, "big1000_pct": 0.0,
                                 "holders": None, "src": src})
        lv, pct = int(r["持股分級"]), float(r["占集保庫存數比例%"] or 0)
        if lv in BIG_LEVELS:
            a["big400_pct"] += pct
        if lv == 15:
            a["big1000_pct"] = pct
        if lv == 17:
            a["holders"] = int(r["人數"] or 0)
    return [dict(v, big400_pct=round(v["big400_pct"], 2)) for v in agg.values()]


# ── 解析：興櫃（只有當日行情，沒有法人、融資、本益比） ─────────────────

TPEX_ESB = "https://www.tpex.org.tw/openapi/v1/tpex_esb_latest_statistics"


def parse_esb(raw: bytes, src: str) -> list[dict]:
    out = []
    for r in json.loads(raw.decode("utf-8")):
        d = r.get("Date", "")
        if len(d) != 7:
            continue
        iso = f"{int(d[:3]) + 1911:04d}-{d[3:5]}-{d[5:]}"
        out.append({"code": r["SecuritiesCompanyCode"].strip(), "name": r["CompanyName"].strip(), "date": iso,
                    "open": None, "high": num(r.get("Highest")), "low": num(r.get("Lowest")),
                    "close": num(r.get("LatestPrice")), "volume": (num(r.get("TransactionVolume")) or 0) / 1000,
                    "src": src})
    return out


# ── 解析：月營收（OpenAPI t187ap05，單位千元） ──────────────────────────

def parse_revenue(rows: list[dict], src: str) -> list[dict]:
    out = []
    for r in rows:
        ym = r.get("資料年月", "")
        if len(ym) != 5:
            continue
        out.append({"code": r["公司代號"].strip(), "date": f"{int(ym[:3]) + 1911:04d}-{ym[3:]}",
                    "revenue": num(r.get("營業收入-當月營收")), "yoy": num(r.get("營業收入-去年同月增減(%)")),
                    "mom": num(r.get("營業收入-上月比較增減(%)")), "cum_yoy": num(r.get("累計營業收入-前期比較增減(%)")),
                    "industry": (r.get("產業別") or "").strip(), "src": src})
    return out


# ── 抓取 ─────────────────────────────────────────────────────────────

class MarketSource:
    """包一層 PublicHttp：已過去的日期與月份永久快取，今天的資料快取 12 小時。"""

    def __init__(self, http: PublicHttp | None = None, today: dt.date | None = None):
        self.http = http or PublicHttp()
        self.today = today or dt.date.today()

    def _get(self, url: str, d: dt.date | None):
        ttl = None if (d is not None and d < self.today) else 12 * 3600
        return self.http.fetch(url, ttl=ttl)

    def stock_month(self, code: str, market: str, month_first: dt.date) -> list[dict]:
        done = (month_first.replace(day=28) + dt.timedelta(days=4)).replace(day=1) <= self.today
        d = month_first if done else None
        if market == "sii":
            url = f"{TWSE}/afterTrading/STOCK_DAY?date={ymd(month_first)}&stockNo={code}&response=json"
            raw, _ = self._get(url, d)
            return parse_twse_stock_day(raw, code, url)
        url = f"{TPEX}/afterTrading/tradingStock?code={code}&date={slash(month_first)}&response=json"
        raw, _ = self._get(url, d)
        return parse_tpex_stock_month(raw, code, url)

    def day(self, kind: str, market: str, d: dt.date) -> list[dict]:
        iso = d.isoformat()
        if market == "sii":
            url, parser = {
                "quotes": (f"{TWSE}/afterTrading/MI_INDEX?date={ymd(d)}&type=ALLBUT0999&response=json", parse_twse_quotes),
                "insti": (f"{TWSE}/fund/T86?date={ymd(d)}&selectType=ALLBUT0999&response=json", parse_twse_t86),
                "margin": (f"{TWSE}/marginTrading/MI_MARGN?date={ymd(d)}&selectType=ALL&response=json", parse_twse_margin),
                "sbl": (f"{TWSE}/marginTrading/TWT93U?date={ymd(d)}&response=json", parse_twse_sbl),
                "per": (f"{TWSE}/afterTrading/BWIBBU_d?date={ymd(d)}&selectType=ALL&response=json", parse_twse_per),
            }[kind]
        else:
            url, parser = {
                "quotes": (f"{TPEX}/afterTrading/dailyQuotes?date={slash(d)}&response=json", parse_tpex_quotes),
                "insti": (f"{TPEX}/insti/dailyTrade?type=Daily&sect=EW&date={slash(d)}&response=json", parse_tpex_insti),
                "margin": (f"{TPEX}/margin/balance?date={slash(d)}&response=json", parse_tpex_margin),
                "sbl": (f"{TPEX}/margin/sbl?date={slash(d)}&response=json", parse_tpex_sbl),
                "per": (f"{TPEX}/afterTrading/peQryDate?date={slash(d)}&response=json", parse_tpex_per),
            }[kind]
        raw, _ = self._get(url, d)
        rows = parser(raw, iso, url)
        # TPEx 對非交易日會回最近一個交易日的資料；用回應裡的日期核對，對不上就當沒資料。
        if market == "otc" and rows:
            t = _tpex_table(raw)
            if t and t.get("date") and roc_to_iso(t["date"]) != iso:
                return []
        return rows

    def per_month(self, code: str, market: str, month_first: dt.date) -> list[dict]:
        """個股某月的每日本益比（河流圖用）；過去的月份永久快取。"""
        done = (month_first.replace(day=28) + dt.timedelta(days=4)).replace(day=1) <= self.today
        d = month_first if done else None
        if market == "sii":
            url = f"{TWSE}/afterTrading/BWIBBU?date={ymd(month_first)}&stockNo={code}&response=json"
        else:
            url = f"{TPEX}/afterTrading/peQryStock?code={code}&date={slash(month_first)}&response=json"
        raw, _ = self._get(url, d)
        return parse_stock_per_month(raw, code, url)

    def esb(self) -> list[dict]:
        raw, _ = self.http.fetch(TPEX_ESB, ttl=6 * 3600)
        return parse_esb(raw, TPEX_ESB)

    def revenue(self) -> list[dict]:
        from public_data import PublicData
        out = []
        for mkt in ("sii", "otc"):
            rows, meta = PublicData(self.http)._openapi(mkt, "t187ap05")
            out += parse_revenue(rows, meta["url"])
        return out

    def tdcc(self, codes: set[str]) -> list[dict]:
        raw, _ = self.http.fetch(TDCC_1_5, ttl=12 * 3600)
        return parse_tdcc(raw, codes, TDCC_1_5)

    def taiex_month(self, month_first: dt.date) -> list[dict]:
        """TWSE 加權指數某月每日開高低收；過去月份永久快取。"""
        done = (month_first.replace(day=28) + dt.timedelta(days=4)).replace(day=1) <= self.today
        d = month_first if done else None
        url = f"{TWSE}/TAIEX/MI_5MINS_HIST?date={ymd(month_first)}&response=json"
        raw, _ = self._get(url, d)
        return parse_twse_taiex(raw, url)

    def exright_range(self, market: str, start: dt.date, end: dt.date) -> list[dict]:
        """區間內全市場官方除權除息表；已結束區間永久快取。"""
        d = end if end < self.today else None
        if market == "sii":
            url = f"{TWSE}/exRight/TWT49U?startDate={ymd(start)}&endDate={ymd(end)}&response=json"
            raw, _ = self._get(url, d)
            return parse_twse_exright(raw, url)
        url = f"{TPEX}/bulletin/exDailyQ?startDate={slash(start)}&endDate={slash(end)}&response=json"
        raw, _ = self._get(url, d)
        return parse_tpex_exright(raw, url)

    def capred_range(self, market: str, start: dt.date, end: dt.date) -> list[dict]:
        """區間內全市場官方減資恢復買賣表（TWSE 自 2011-01-01 起提供）；已結束區間永久快取。"""
        min_d = dt.date(2011, 1, 1)
        if end < min_d:
            return []
        s = max(start, min_d)
        d = end if end < self.today else None
        if market == "sii":
            url = f"{TWSE}/reducation/TWTAUU?startDate={ymd(s)}&endDate={ymd(end)}&response=json"
            raw, _ = self._get(url, d)
            return parse_twse_capred(raw, url)
        url = f"{TPEX}/bulletin/revivt?startDate={slash(s)}&endDate={slash(end)}&response=json"
        raw, _ = self._get(url, d)
        return parse_tpex_capred(raw, url)


__all__ = ["MarketSource", "PublicDataError", "num", "roc_to_iso",
           "parse_twse_taiex", "parse_twse_exright", "parse_tpex_exright",
           "parse_twse_capred", "parse_tpex_capred"]
