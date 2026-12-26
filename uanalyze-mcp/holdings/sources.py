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
import math
import sys
import zipfile
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from public_data import PublicHttp, PublicDataError  # noqa: E402

TWSE = "https://www.twse.com.tw/rwd/zh"
TPEX = "https://www.tpex.org.tw/www/zh-tw"
TDCC_1_5 = "https://opendata.tdcc.com.tw/getOD.ashx?id=1-5"
DATAGOV_NDC_6099 = "https://data.gov.tw/api/v2/rest/dataset/6099"
TAIFEX_OPENAPI = "https://openapi.taifex.com.tw/v1"
UST_YIELD_CSV = (
    "https://home.treasury.gov/resource-center/data-chart-center/interest-rates/"
    "daily-treasury-rates.csv/{year}/all?type=daily_treasury_yield_curve&field_tdr_date_value={year}&page&_format=csv"
)
CBOE_VIX_CSV = "https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv"


def num(s):
    """'1,234' -> 1234.0；'--'、''、None -> None。"""
    if s is None:
        return None
    s = str(s).replace(",", "").replace("+", "").strip()
    if s in ("", "--", "---", "-", "X", "除權息", "除息", "除權"):
        return None
    try:
        v = float(s)
        return v if math.isfinite(v) else None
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
    """TWSE fund/T86：相容 2017-12-18 起 19 欄新版（外資拆兩欄）與 2017-12-15 前 16 欄舊版（單欄外資）。"""
    j = _json(raw)
    if j.get("stat") != "OK":
        return []
    f = j.get("fields") or []
    if "外陸資買賣超股數(不含外資自營商)" in f and "外資自營商買賣超股數" in f:
        foreign_cols = (
            f.index("外陸資買賣超股數(不含外資自營商)"),
            f.index("外資自營商買賣超股數"),
        )
    elif "外資買賣超股數" in f:
        foreign_cols = (f.index("外資買賣超股數"),)
    elif "外陸資買賣超股數" in f:
        foreign_cols = (f.index("外陸資買賣超股數"),)
    else:
        raise ValueError(f"TWSE T86 欄位契約不相符，缺少外資買賣超欄位：{f}")
    i_trust = f.index("投信買賣超股數")
    i_dealer = f.index("自營商買賣超股數")
    i_total = f.index("三大法人買賣超股數")
    req_len = max((*foreign_cols, i_trust, i_dealer, i_total)) + 1
    out = []
    for r in j.get("data") or []:
        if not isinstance(r, (list, tuple)) or len(r) < req_len:
            continue
        f_vals = [num(r[c]) for c in foreign_cols]
        t_val, d_val, tot_val = num(r[i_trust]), num(r[i_dealer]), num(r[i_total])
        if None in (*f_vals, t_val, d_val, tot_val):
            continue
        out.append({"code": r[0].strip(), "date": date, "foreign": sum(f_vals) / 1000,
                    "trust": t_val / 1000, "dealer": d_val / 1000, "total": tot_val / 1000, "src": src})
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
    """回傳 TPEx 回應中第一個含資料列之 table（相容 2015～2017 三大法人將資料放於 tables[1] 之歷史結構）。"""
    j = _json(raw)
    if not isinstance(j, dict):
        return None
    for tab in j.get("tables") or []:
        if isinstance(tab, dict) and tab.get("data"):
            return tab
    return None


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
    """TPEx insti/dailyTrade sect=EW：
    - 2018-01-16 起 24 欄新版（tables[0]，欄位名稱重複，依固定位置取）：
      2-4 外資（不含外資自營商）、5-7 外資自營商、8-10 外資合計、11-13 投信、
      14-16 自營商（自行）、17-19 自營商（避險）、20-22 自營商合計、23 三大法人合計。
    - 2015～2017 16 欄舊版（tables[1]，具名欄位）：
      外資及陸資淨買股數、投信淨買股數、自營淨買股數、三大法人買賣超股數。
    """
    t = _tpex_table(raw)
    if not t:
        return []
    f = t.get("fields") or []
    out = []
    if "外資及陸資淨買股數" in f and "投信淨買股數" in f:
        i_f = f.index("外資及陸資淨買股數")
        i_t = f.index("投信淨買股數")
        i_d = f.index("自營淨買股數") if "自營淨買股數" in f else f.index("自營商淨買股數")
        i_tot = f.index("三大法人買賣超股數") if "三大法人買賣超股數" in f else f.index("三大法人買賣超股數合計")
        req_len = max(i_f, i_t, i_d, i_tot) + 1
        for r in t["data"]:
            if not isinstance(r, (list, tuple)) or len(r) < req_len:
                continue
            vals = (num(r[i_f]), num(r[i_t]), num(r[i_d]), num(r[i_tot]))
            if None in vals:
                continue
            out.append({"code": r[0].strip(), "date": date, "foreign": vals[0] / 1000,
                        "trust": vals[1] / 1000, "dealer": vals[2] / 1000, "total": vals[3] / 1000, "src": src})
        return out
    if len(f) >= 24 or (t["data"] and len(t["data"][0]) >= 24):
        for r in t["data"]:
            if len(r) < 24:
                continue
            vals = (num(r[10]), num(r[13]), num(r[22]), num(r[23]))
            if None in vals:
                continue
            out.append({"code": r[0].strip(), "date": date, "foreign": vals[0] / 1000,
                        "trust": vals[1] / 1000, "dealer": vals[2] / 1000, "total": vals[3] / 1000, "src": src})
        return out
    raise ValueError(f"TPEx 三大法人欄位契約不相符（{len(f)} 欄）：{f}")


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


def _adj_row(
    code: str, iso: str, kind: str, pre: float | None, ref: float | None, src: str,
    *, lo: float = 0.05, hi: float = 20.0,
) -> dict | None:
    if not code or pre is None or ref is None or pre <= 0 or ref <= 0:
        return None
    factor = round(pre / ref, 8)
    # 排除極端異常資料（單次倍數過於離譜，例如 0.01 倍或 100 倍以上）。
    # 除權息、減資用預設 0.05～20；官方分割表（面額變更、ETF 分割）允許到 50（00631L 22 拆 1、00685L 24 拆 1）。
    if not (lo <= factor <= hi):
        return None
    return {"code": code, "date": iso, "kind": kind, "pre_close": pre, "ref_price": ref, "factor": factor, "src": src}


# 官方分割表的係數上下限（`store.ADJ_FACTOR_MIN／MAX` 讀取端同口徑）
SPLIT_FACTOR_LO = 0.02
SPLIT_FACTOR_HI = 50.0


def parse_twse_par_change(raw: bytes, src: str) -> list[dict]:
    """TWSE change/TWTB8U：上市股票變更面額恢復買賣參考價（2014 起，例如 2327 國巨 2025-08-25 一拆四）。"""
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
        except (ValueError, IndexError):
            continue
        row = _adj_row(str(r[i_c]).strip(), iso, "par_split", num(r[i_pre]), num(r[i_ref]), src,
                       lo=SPLIT_FACTOR_LO, hi=SPLIT_FACTOR_HI)
        if row:
            out.append(row)
    return out


def parse_twse_etf_split(raw: bytes, src: str) -> list[dict]:
    """TWSE split/TWTCAU：ETF 分割（反分割）恢復買賣參考價（例如 0050 2025-06-18 一拆四、00631L 2026-03-31 二十二拆一）。"""
    j = _json(raw)
    if j.get("stat") != "OK":
        return []
    f = j.get("fields") or []
    i_d = f.index("恢復買賣日期") if "恢復買賣日期" in f else 0
    i_c = f.index("ETF代號") if "ETF代號" in f else 1
    i_pre = f.index("停止買賣前收盤價格") if "停止買賣前收盤價格" in f else 4
    i_ref = f.index("恢復買賣參考價") if "恢復買賣參考價" in f else 5
    out = []
    for r in j.get("data") or []:
        try:
            iso = _roc_any(r[i_d])
        except (ValueError, IndexError):
            continue
        row = _adj_row(str(r[i_c]).strip(), iso, "etf_split", num(r[i_pre]), num(r[i_ref]), src,
                       lo=SPLIT_FACTOR_LO, hi=SPLIT_FACTOR_HI)
        if row:
            out.append(row)
    return out


# 上櫃股票變更面額（彈性面額，簡稱加註 *）。
# 櫃買中心沒有結構化的面額變更表：2026-11-25 查過 TPEx OpenAPI 全部 225 個端點（只有 tpex_spendi_history
# 暫停／恢復交易，沒有原因與面額欄位，且只留當年）與網站，只有「市場公告」。所以這裡只登記公告的事實
# （新股開始買賣日、舊面額、新面額），停止買賣前收盤價一律由程式從櫃買個股日成交（tradingStock）讀出，
# 參考價 = 前收 × 新面額 ÷ 舊面額，並用恢復買賣首日收盤是否落在漲跌幅內驗證。
# 清單來源：2026-11-24 路線 B1 全面掃描上櫃 * 號股並核實的 13 筆（private/research/route_b1_monthly/outputs/extra_splits.json）。
# 新的上櫃面額變更不會自動進來：data_integrity 的 limit_breach 會擋下，屆時查櫃買公告後補進這裡。
TPEX_PAR_CHANGES: list[tuple[str, str, float, float]] = [
    # (代號, 新股開始買賣日, 舊面額, 新面額)
    ("6548", "2019-09-09", 10.0, 1.0),   # 長科*（台股首家上櫃彈性面額 10 元改 1 元，1 拆 10）
    ("6613", "2022-08-29", 10.0, 5.0),   # 朋億*
    ("6548", "2022-09-05", 1.0, 0.4),    # 長科*（第二次）
    ("5536", "2022-09-19", 10.0, 5.0),   # 聖暉*
    ("3093", "2022-12-12", 10.0, 2.5),   # 港建*
    ("6763", "2024-09-09", 10.0, 1.0),   # 綠界科技*
    ("8932", "2024-09-09", 10.0, 5.0),   # 智通*
    ("5278", "2024-12-09", 10.0, 1.0),   # 尚凡*
    ("5314", "2025-03-31", 10.0, 0.5),   # 世紀*
    ("8932", "2026-03-09", 5.0, 2.5),    # 智通*（第二次）
    ("8937", "2026-04-13", 10.0, 2.5),   # 合騏*
    ("3086", "2026-04-20", 10.0, 1.0),   # 華義*
    ("5904", "2026-08-10", 10.0, 1.0),   # 寶雅*
    ("4747", "2026-08-31", 10.0, 5.0),   # 強生*
]

# 併同長期停止買賣而未收錄於常規減資表（TWTAUU／revivt）的減資恢復買賣事件（2026-11-25 異常跳價全盤點核實）。
# 只登記公告事實（代號、市場、恢復買賣日、減資換股率 new_shares / old_shares、事由）；
# 停止買賣前最後收盤價一律由程式向官方日成交讀出，推算參考價 = 前收 ÷ 換股率，並驗證恢復首日落在漲跌幅內才寫入。
SUSPENDED_CAPRED_EVENTS: list[tuple[str, str, str, float, str]] = [
    # (代號, 市場, 恢復買賣日, 換股率, 備註)
    ("3073", "otc", "2021-02-19", 17099556.0 / 24743895.0, "停牌 6 個月併辦減資彌補虧損 30.89%"),
    ("8101", "sii", "2024-11-19", 0.20, "財報停牌併辦減資彌補虧損 80%"),
]


def parse_twse_exright(raw: bytes, src: str) -> list[dict]:
    """TWSE exRight/TWT49U：除權除息計算結果表。

    優先採用「減除股利參考價」（只扣除現金股利與無償配股，排除需自掏腰包認購之有償現金增資折價），
    避免純現金增資除權日（開盤競價基準維持前收，如 6225、6834）被憑空灌出假暴漲；欄位不存在或無效時退回「除權息參考價」。
    """
    j = _json(raw)
    if j.get("stat") != "OK":
        return []
    f = j.get("fields") or []
    i_d = f.index("資料日期") if "資料日期" in f else 0
    i_c = f.index("股票代號") if "股票代號" in f else 1
    i_pre = f.index("除權息前收盤價") if "除權息前收盤價" in f else 3
    i_ref = f.index("除權息參考價") if "除權息參考價" in f else 4
    i_div_ref = f.index("減除股利參考價") if "減除股利參考價" in f else None
    out = []
    for r in j.get("data") or []:
        try:
            iso = _roc_any(r[i_d])
        except ValueError:
            continue
        div_ref = num(r[i_div_ref]) if (i_div_ref is not None and i_div_ref < len(r)) else None
        ref_val = div_ref if (div_ref is not None and div_ref > 0) else num(r[i_ref])
        row = _adj_row(str(r[i_c]).strip(), iso, "ex", num(r[i_pre]), ref_val, src)
        if row:
            out.append(row)
    return out


def parse_tpex_exright(raw: bytes, src: str) -> list[dict]:
    """TPEx bulletin/exDailyQ：上櫃除權除息歷史表（優先採用「減除股利參考價」，排除有償現金增資灌水）。"""
    t = _tpex_table(raw)
    if not t:
        return []
    f = t.get("fields") or []
    i_d = f.index("除權息日期") if "除權息日期" in f else 0
    i_c = f.index("代號") if "代號" in f else 1
    i_pre = f.index("除權息前收盤價") if "除權息前收盤價" in f else 3
    i_ref = f.index("除權息參考價") if "除權息參考價" in f else 4
    i_div_ref = f.index("減除股利參考價") if "減除股利參考價" in f else None
    out = []
    for r in t.get("data") or []:
        try:
            iso = _roc_any(r[i_d])
        except ValueError:
            continue
        div_ref = num(r[i_div_ref]) if (i_div_ref is not None and i_div_ref < len(r)) else None
        ref_val = div_ref if (div_ref is not None and div_ref > 0) else num(r[i_ref])
        row = _adj_row(str(r[i_c]).strip(), iso, "ex", num(r[i_pre]), ref_val, src)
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


PER_MONTH_FIELDS = ("日期", "本益比", "股價淨值比", "殖利率(%)")


def parse_stock_per_month(raw: bytes, code: str, src: str) -> list[dict]:
    """個股一個月的每日本益比、股價淨值比、殖利率（TWSE BWIBBU 或 TPEx peQryStock）。

    上櫃一次回兩張表：每日本益比表，加一張「股利所屬年度」對照表（永遠有 1 列）。要用欄位認表：
    該月沒有資料時（新掛牌股往前補歷史）第一張是空的，不能因此改拿第二張來解析——
    2026-12-08 每日更新就是這樣在找「日期」欄時中斷的。欄位真的對不上（來源改版）才丟錯誤。

    看不懂的回應一律丟 ValueError（不是 JSON 物件、tables 不是「物件的清單」、欄位或資料列對不上），
    不會丟別種例外，也不會把看不懂當成沒資料。呼叫端（`update.per_history`）只接 ValueError 這一類。
    """
    j = _json(raw)
    if not isinstance(j, dict):
        raise ValueError(f"個股本益比月表回應不是 JSON 物件（{code}）：{type(j).__name__}")
    tabs = j.get("tables")
    if tabs is not None:
        if not isinstance(tabs, list) or not all(isinstance(t, dict) for t in tabs):
            raise ValueError(f"個股本益比月表欄位契約不相符（{code}）：tables 不是物件的清單")
        hits = [t for t in tabs if isinstance(t.get("fields"), list) and all(k in t["fields"] for k in PER_MONTH_FIELDS)]
        if not hits:
            if not any(t.get("data") for t in tabs):
                return []
            raise ValueError(f"個股本益比月表欄位契約不相符（{code}）：{[t.get('fields') for t in tabs]}")
        t = next((t for t in hits if t.get("data")), hits[0])
        f, data = t["fields"], t.get("data") or []
    elif j.get("stat") == "OK":
        f, data = j.get("fields") or [], j.get("data") or []
        if data and (not isinstance(f, list) or any(k not in f for k in PER_MONTH_FIELDS)):
            raise ValueError(f"個股本益比月表欄位契約不相符（{code}）：{f}")
    else:
        return []
    if not data:
        return []
    i_d, i_pe, i_pb, i_y = (f.index(k) for k in PER_MONTH_FIELDS)
    try:
        return [{"code": code, "date": _roc_any(r[i_d]), "pe": num(r[i_pe]), "pb": num(r[i_pb]), "yield": num(r[i_y]),
                 "src": src} for r in data]
    except (AttributeError, IndexError, KeyError, TypeError) as e:
        raise ValueError(f"個股本益比月表資料列看不懂（{code}）：{type(e).__name__}: {e}") from e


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

@contextmanager
def invalidate_bad_report(http, url, *, data=None):
    """解析或驗證失敗只清掉這個請求，避免維護頁變成永久快取。"""
    try:
        yield
    except (ValueError, KeyError, IndexError, TypeError, AttributeError, PublicDataError):
        if hasattr(http, "invalidate"):
            if data is None:
                http.invalidate(url)
            else:
                http.invalidate(url, data=data)
        raise


class MarketSource:
    """包一層 PublicHttp：已過去的日期與月份永久快取，今天的資料快取 12 小時。"""

    def __init__(self, http: PublicHttp | None = None, today: dt.date | None = None):
        self.http = http or PublicHttp()
        self.today = today or dt.date.today()

    def _get(self, url: str, d: dt.date | None, *, force_refresh: bool = False):
        ttl = None if (d is not None and d < self.today) else 12 * 3600
        if force_refresh:
            return self.http.fetch(url, ttl=ttl, force_refresh=True)
        return self.http.fetch(url, ttl=ttl)

    # 過去日期的「沒資料」回應（0 列，或上櫃回了別天的表）要過了這個定案期才算數：目標日後第 3 天 08:00。
    # 在那之前抓到的都可能只是「還沒公布」——跨午夜重跑、隔天早上補抓時交易所延遲或維護都遇過（2026-11-27 審查 F-05）。
    EMPTY_SETTLE_DAYS = 3
    # 還沒定案的空快取，距上次確認不到這麼久就先不重打來源（同一輪排程會查同一個網址好幾次）。
    EMPTY_RECHECK_MIN_SECONDS = 3600

    def _refresh_empty_cache_if_stale(self, url: str, d: dt.date, meta: dict) -> tuple[bytes, dict] | None:
        """「沒資料」的回應不得變成永久快取：目標是今天就清掉快取；目標是過去日期、而且快取是在定案期之前寫的就重抓。

        回傳重抓的結果；不需要重抓（剛從網路抓的、已定案、或一小時內才確認過）回 None。
        """
        if d >= self.today:
            if hasattr(self.http, "invalidate"):
                self.http.invalidate(url)
            return None
        if not meta.get("from_cache"):
            return None  # 這次就是剛從網路抓的，內容即現況
        fetched_at = str(meta.get("fetched_at") or "")
        settled_dt = dt.datetime.combine(d + dt.timedelta(days=self.EMPTY_SETTLE_DAYS), dt.time(8, 0, 0))
        if fetched_at:
            try:
                f_dt = dt.datetime.fromisoformat(fetched_at.replace("Z", "+00:00"))
                if f_dt.tzinfo is not None:
                    f_dt = f_dt.astimezone().replace(tzinfo=None)
            except (ValueError, TypeError):
                f_dt = None
            if f_dt is not None:
                if f_dt >= settled_dt:
                    return None  # 定案期之後確認過仍是空的：真的沒資料（假日、該檔當天沒交易）
                age = (dt.datetime.now() - f_dt).total_seconds()
                if 0 <= age < self.EMPTY_RECHECK_MIN_SECONDS:
                    return None
        return self._get(url, d, force_refresh=True)

    @staticmethod
    def _day_date_matches(raw: bytes, market: str, iso: str) -> bool:
        """入口日期總閘：上市／上櫃回應內日期必須與查詢日相符，缺日期或對不上整批拒收。"""
        try:
            j = _json(raw)
        except (ValueError, UnicodeDecodeError, TypeError):
            return False

        def _eq(val: Any) -> bool:
            try:
                return bool(val) and _date_any(str(val)) == iso
            except ValueError:
                return False

        if market == "sii":
            return isinstance(j, dict) and _eq(j.get("date"))
        if isinstance(j, list):
            dates = [r["Date"] for r in j if isinstance(r, dict) and r.get("Date")]
            return bool(dates) and _eq(dates[0])
        if not isinstance(j, dict):
            return False
        top = j.get("date")
        if top and not _eq(top):
            return False
        t = next((tab for tab in (j.get("tables") or []) if isinstance(tab, dict) and tab.get("data")), None)
        return _eq(t.get("date")) if t is not None else bool(top)

    @staticmethod
    def _tpex_date_matches(raw: bytes, iso: str) -> bool:
        return MarketSource._day_date_matches(raw, "otc", iso)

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

    def day(self, kind: str, market: str, d: dt.date, *, revised: bool = False,
            validate_report: Callable[[bytes], None] | None = None) -> list[dict]:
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
        def parse(raw_bytes: bytes) -> list[dict]:
            # 上市／上櫃回的表日期對不上或缺少日期欄就整批不收（走同一條「不得永久快取」的路）
            if not self._day_date_matches(raw_bytes, market, iso):
                return []
            return parser(raw_bytes, iso, url)

        # 當日重查不讀寫快取，也不能因重查失敗清掉先前的有效版本。
        raw, meta = self.http.fetch(url, store_cache=False) if revised else self._get(url, d)
        if validate_report is not None:
            # 已確認有交易的對帳日不能接受空表。
            with nullcontext() if revised else invalidate_bad_report(self.http, url):
                validate_report(raw)
                rows = parse(raw)
                if not rows:
                    raise ValueError("EMPTY_REPORT")
                return rows
        rows = parse(raw)
        if not rows and not revised:
            refreshed = self._refresh_empty_cache_if_stale(url, d, meta)
            if refreshed is not None:
                rows = parse(refreshed[0])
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
        with invalidate_bad_report(self.http, url):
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

    def tdcc_raw(self, ttl: float | None = 12 * 3600) -> bytes:
        raw, _ = self.http.fetch(TDCC_1_5, ttl=ttl)
        return raw

    def tdcc(self, codes: set[str] | None) -> list[dict]:
        return parse_tdcc(self.tdcc_raw(), codes, TDCC_1_5)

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

    def capred_range(self, market: str, start: dt.date, end: dt.date, checks: list[dict] | None = None) -> list[dict]:
        """區間內全市場官方減資恢復買賣表（TWSE 自 2011-01-01 起提供），並補入併同長期停牌之核實減資事件；已結束區間永久快取。"""
        min_d = dt.date(2011, 1, 1)
        if end < min_d:
            return []
        s = max(start, min_d)
        d = end if end < self.today else None
        if market == "sii":
            url = f"{TWSE}/reducation/TWTAUU?startDate={ymd(s)}&endDate={ymd(end)}&response=json"
            raw, _ = self._get(url, d)
            out = parse_twse_capred(raw, url)
        else:
            url = f"{TPEX}/bulletin/revivt?startDate={slash(s)}&endDate={slash(end)}&response=json"
            raw, _ = self._get(url, d)
            out = parse_tpex_capred(raw, url)
        have = {(r["code"], r["date"]) for r in out}
        for code, mkt, resume, ratio, note in SUSPENDED_CAPRED_EVENTS:
            if mkt != market:
                continue
            r_day = dt.date.fromisoformat(resume)
            if not (s <= r_day <= end) or r_day > self.today or (code, resume) in have:
                continue
            row, chk = self._suspended_capred_row(code, mkt, r_day, ratio, note)
            if checks is not None:
                checks.append(chk)
            if row:
                out.append(row)
        return out

    def _suspended_capred_row(
        self, code: str, mkt: str, r_day: dt.date, keep_ratio: float, note: str,
    ) -> tuple[dict | None, dict]:
        """從官方個股月成交讀出停牌前最後收盤，推算併同長期停牌之減資參考價並驗證恢復首日收盤。"""
        months = []
        m = r_day.replace(day=1)
        for _ in range(9):  # 長期停牌最長可達 6～8 個月
            months.append(m)
            m = (m - dt.timedelta(days=1)).replace(day=1)
        rows: list[dict] = []
        for mf in months:
            try:
                rows += self.stock_month(code, mkt, mf)
            except PublicDataError:
                continue
        rows = sorted((r for r in rows if r.get("close")), key=lambda r: r["date"])
        iso = r_day.isoformat()
        before = [r for r in rows if r["date"] < iso and (r.get("volume") or 0) > 0]
        first = next((r for r in rows if r["date"] >= iso), None)
        chk: dict[str, Any] = {
            "code": code, "date": iso, "ratio": round(keep_ratio, 6), "market_page": mkt, "kind": "capred",
            "pre_date": None, "pre_close": None, "ref_price": None,
            "first_date": None, "first_close": None, "first_ret_pct": None, "ok": False, "reason": "",
        }
        if not before:
            chk["reason"] = "讀不到停牌前的官方收盤"
            return None, chk
        pre = float(before[-1]["close"])
        ref = round(pre / keep_ratio, 4)
        chk.update(pre_date=before[-1]["date"], pre_close=pre, ref_price=ref)
        if first is None:
            chk["reason"] = "讀不到恢復買賣後的官方收盤"
            return None, chk
        ret = (float(first["close"]) / ref - 1.0) * 100.0
        chk.update(first_date=first["date"], first_close=first["close"], first_ret_pct=round(ret, 2))
        if abs(ret) > 10.6:
            chk["reason"] = f"恢復買賣首日相對參考價 {ret:+.2f}%，超出漲跌幅，比例可能不對"
            return None, chk
        src = f"{rows[-1].get('src') or (TWSE if mkt == 'sii' else TPEX)}（{note}，換股率 {keep_ratio:.6f}）"
        row = _adj_row(code, iso, "capred", pre, ref, src)
        chk["ok"] = row is not None
        if row is None:
            chk["reason"] = "係數超出合理範圍"
        return row, chk

    def split_range(self, market: str, start: dt.date, end: dt.date, checks: list[dict] | None = None) -> list[dict]:
        """區間內官方分割類還原係數：上市面額變更（TWTB8U）＋ETF 分割／反分割（TWTCAU）；上櫃面額變更（TPEX_PAR_CHANGES）。

        checks 傳入 list 時，上櫃每筆的驗證結果（前收、參考價、首日收盤、是否通過）會附加進去。
        """
        d = end if end < self.today else None
        if market == "sii":
            out: list[dict] = []
            url = f"{TWSE}/change/TWTB8U?startDate={ymd(start)}&endDate={ymd(end)}&response=json"
            raw, _ = self._get(url, d)
            out += parse_twse_par_change(raw, url)
            url = f"{TWSE}/split/TWTCAU?startDate={ymd(start)}&endDate={ymd(end)}&response=json"
            raw, _ = self._get(url, d)
            out += parse_twse_etf_split(raw, url)
            return out
        out = []
        for code, resume, old_par, new_par in TPEX_PAR_CHANGES:
            r_day = dt.date.fromisoformat(resume)
            if not (start <= r_day <= end) or r_day > self.today:
                continue
            row, chk = self._tpex_par_row(code, r_day, old_par, new_par)
            if checks is not None:
                checks.append(chk)
            if row:
                out.append(row)
        return out

    def _tpex_par_row(self, code: str, r_day: dt.date, old_par: float, new_par: float) -> tuple[dict | None, dict]:
        """從官方個股日成交讀出停止買賣前收盤，推算上櫃面額變更參考價並驗證恢復買賣首日收盤。"""
        months = []
        m = r_day.replace(day=1)
        for _ in range(3):  # 停止買賣期間約 1～2 週，往前看 2 個月足夠
            months.append(m)
            m = (m - dt.timedelta(days=1)).replace(day=1)
        rows: list[dict] = []
        used_mkt = "otc"
        for mkt in ("otc", "sii"):  # 之後轉上市的公司，櫃買個股頁可能查不到
            rows = []
            for mf in months:
                try:
                    rows += self.stock_month(code, mkt, mf)
                except PublicDataError:
                    continue
            if rows:
                used_mkt = mkt
                break
        rows = sorted((r for r in rows if r.get("close")), key=lambda r: r["date"])
        iso = r_day.isoformat()
        before = [r for r in rows if r["date"] < iso and (r.get("volume") or 0) > 0]
        first = next((r for r in rows if r["date"] >= iso), None)
        chk: dict[str, Any] = {"code": code, "date": iso, "ratio": round(old_par / new_par, 6), "market_page": used_mkt,
                               "pre_date": None, "pre_close": None, "ref_price": None,
                               "first_date": None, "first_close": None, "first_ret_pct": None, "ok": False, "reason": ""}
        if not before:
            chk["reason"] = "讀不到停止買賣前的官方收盤"
            return None, chk
        pre = float(before[-1]["close"])
        ref = round(pre * new_par / old_par, 4)
        chk.update(pre_date=before[-1]["date"], pre_close=pre, ref_price=ref)
        if first is None:
            chk["reason"] = "讀不到恢復買賣後的官方收盤"
            return None, chk
        ret = (float(first["close"]) / ref - 1.0) * 100.0
        chk.update(first_date=first["date"], first_close=first["close"], first_ret_pct=round(ret, 2))
        if abs(ret) > 10.6:
            chk["reason"] = f"恢復買賣首日相對參考價 {ret:+.2f}%，超出漲跌幅，比例可能不對"
            return None, chk
        src = (f"{rows[-1].get('src') or TPEX}"
               f"（櫃買公告：面額 {old_par:g} 元改 {new_par:g} 元，參考價 = 前收 × {new_par:g} ÷ {old_par:g}）")
        row = _adj_row(code, iso, "par_split", pre, ref, src, lo=SPLIT_FACTOR_LO, hi=SPLIT_FACTOR_HI)
        chk["ok"] = row is not None
        if row is None:
            chk["reason"] = "係數超出合理範圍"
        return row, chk

    # ── 4.0 全景體制與總經公開來源 ─────────────────────────────────────────

    def tpex_index_month(self, month_first: dt.date) -> list[dict]:
        """TPEx 櫃買指數某月每日開高低收；過去月份永久快取。"""
        done = (month_first.replace(day=28) + dt.timedelta(days=4)).replace(day=1) <= self.today
        d = month_first if done else None
        url = f"{TPEX}/indexInfo/inx?date={slash(month_first)}&response=json"
        raw, _ = self._get(url, d)
        return parse_tpex_index(raw, url)

    def twse_fmtqik_month(self, month_first: dt.date) -> list[dict]:
        """TWSE 市場成交資訊（每日成交金額與股數）；過去月份永久快取。"""
        done = (month_first.replace(day=28) + dt.timedelta(days=4)).replace(day=1) <= self.today
        d = month_first if done else None
        url = f"{TWSE}/afterTrading/FMTQIK?date={ymd(month_first)}&response=json"
        raw, _ = self._get(url, d)
        return parse_twse_fmtqik(raw, url)

    def twse_margin_summary(self, d: dt.date) -> dict | None:
        """TWSE 全市場信用交易統計（MI_MARGN selectType=MS）。"""
        url = f"{TWSE}/marginTrading/MI_MARGN?date={ymd(d)}&selectType=MS&response=json"
        raw, meta = self._get(url, d)
        res = parse_twse_margin_summary(raw, d.isoformat(), url)
        if res is None:
            refreshed = self._refresh_empty_cache_if_stale(url, d, meta)
            if refreshed is not None:
                raw, _ = refreshed
                res = parse_twse_margin_summary(raw, d.isoformat(), url)
        return res

    def tpex_margin_summary(self, d: dt.date) -> dict | None:
        """TPEx 上櫃信用交易合計（margin/balance summary）。"""
        url = f"{TPEX}/margin/balance?date={slash(d)}&response=json"
        iso = d.isoformat()

        def parse(raw_bytes: bytes) -> dict | None:
            if not self._tpex_date_matches(raw_bytes, iso):
                return None
            return parse_tpex_margin_summary(raw_bytes, iso, url)

        raw, meta = self._get(url, d)
        res = parse(raw)
        if res is None:
            refreshed = self._refresh_empty_cache_if_stale(url, d, meta)
            if refreshed is not None:
                res = parse(refreshed[0])
        return res

    def ndc_macro(self) -> list[dict]:
        """國發會景氣指標及燈號（經由政府資料開放平臺 6099 動態取得最新官方 ZIP）。"""
        meta_raw, _ = self.http.fetch(DATAGOV_NDC_6099, ttl=24 * 3600)
        j = _json(meta_raw)
        dists = (j.get("result") or {}).get("distribution") or []
        zip_url = next((d.get("resourceDownloadUrl") for d in dists if d.get("resourceDownloadUrl")), None)
        if not zip_url:
            raise PublicDataError("政府資料開放平臺 6099 查無國發會景氣指標下載連結")
        zraw, _ = self.http.fetch(zip_url, ttl=24 * 3600)
        return parse_ndc_zip(zraw, zip_url)

    def taifex_insti_futures(self) -> list[dict]:
        """期交所 OpenAPI：三大法人臺股期貨（TX）最新外資淨未平倉口數。"""
        url = f"{TAIFEX_OPENAPI}/MarketDataOfMajorInstitutionalTradersDetailsOfFuturesContractsBytheDate"
        raw, _ = self.http.fetch(url, ttl=6 * 3600)
        return parse_taifex_insti_futures(raw, url)

    def taifex_pcr(self) -> list[dict]:
        """期交所 OpenAPI：臺指選擇權 Put/Call 成交量比與未平倉比。"""
        url = f"{TAIFEX_OPENAPI}/PutCallRatio"
        raw, _ = self.http.fetch(url, ttl=6 * 3600)
        return parse_taifex_pcr(raw, url)

    def taifex_fx(self) -> list[dict]:
        """期交所 OpenAPI：每日 USD/NTD 官方外匯收盤價。"""
        url = f"{TAIFEX_OPENAPI}/DailyForeignExchangeRates"
        raw, _ = self.http.fetch(url, ttl=6 * 3600)
        return parse_taifex_fx(raw, url)

    def us_treasury_yields(self, year: int | None = None) -> list[dict]:
        """美國財政部官方每日殖利率曲線 CSV（10Y / 2Y）。"""
        y = year or self.today.year
        url = UST_YIELD_CSV.format(year=y)
        ttl = None if y < self.today.year else 12 * 3600
        raw, _ = self.http.fetch(url, ttl=ttl)
        return parse_us_treasury_csv(raw, url)

    def cboe_vix(self) -> list[dict]:
        """CBOE 官方 VIX 每日歷史 CSV。"""
        raw, _ = self.http.fetch(CBOE_VIX_CSV, ttl=12 * 3600)
        return parse_cboe_vix_csv(raw, CBOE_VIX_CSV)

    def twse_bfi82u(self, d: dt.date) -> dict | None:
        """TWSE 三大法人買賣金額統計表（BFI82U）：取出自營商(自行買賣)與自營商(避險)日淨買賣超（億元）。"""
        url = f"{TWSE}/fund/BFI82U?response=json&dayDate={ymd(d)}"
        raw, meta = self._get(url, d)
        res = parse_twse_bfi82u(raw, d.isoformat(), url)
        if res is None:
            refreshed = self._refresh_empty_cache_if_stale(url, d, meta)
            if refreshed is not None:
                res = parse_twse_bfi82u(refreshed[0], d.isoformat(), url)
        return res

    def tpex_insti_summary(self, d: dt.date) -> dict | None:
        """TPEx 上櫃三大法人買賣金額彙總表：取出自營商(自行買賣)與自營商(避險)日淨買賣超（億元）。"""
        url = f"{TPEX}/insti/summary?type=Daily&date={slash(d)}&response=json"
        iso = d.isoformat()

        def _parse(raw_bytes: bytes) -> dict | None:
            if not self._tpex_date_matches(raw_bytes, iso):
                return None
            return parse_tpex_insti_summary(raw_bytes, iso, url)

        raw, meta = self._get(url, d)
        res = _parse(raw)
        if res is None:
            refreshed = self._refresh_empty_cache_if_stale(url, d, meta)
            if refreshed is not None:
                res = _parse(refreshed[0])
        return res


# ── 解析：4.0 全景體制、總經與情緒公開資料（純函式，離線可測） ───────────────

def _date_any(s: str) -> str:
    """同時支援 YYYY/MM/DD、YYYY-MM-DD、YYYYMMDD、MM/DD/YYYY（美債/CBOE）與民國日期。"""
    t = (s or "").strip().rstrip("*")
    if not t:
        raise ValueError("空白日期")
    if "-" in t and len(t) >= 8 and t[:4].isdigit():
        y, m, d = t.split("-")[:3]
        return f"{int(y):04d}-{int(m):02d}-{int(d):02d}"
    if "/" in t:
        parts = ["".join(ch for ch in x if ch.isdigit()) for x in t.split("/")]
        if len(parts) == 3:
            if len(parts[0]) == 4:
                return f"{int(parts[0]):04d}-{int(parts[1]):02d}-{int(parts[2]):02d}"
            if len(parts[2]) == 4:  # MM/DD/YYYY
                return f"{int(parts[2]):04d}-{int(parts[0]):02d}-{int(parts[1]):02d}"
    return _roc_any(t)


def parse_tpex_index(raw: bytes, src: str) -> list[dict]:
    """TPEx indexInfo/inx：櫃買指數每日開高低收。"""
    t = _tpex_table(raw)
    if not t:
        return []
    out = []
    for r in t.get("data") or []:
        try:
            iso = _date_any(r[0])
        except ValueError:
            continue
        cl = num(r[4])
        if cl is None:
            continue
        out.append({"date": iso, "open": num(r[1]), "high": num(r[2]), "low": num(r[3]), "close": cl, "src": src})
    return out


def parse_twse_fmtqik(raw: bytes, src: str) -> list[dict]:
    """TWSE afterTrading/FMTQIK：每日大盤成交金額（億元）與成交股數（萬股）。"""
    j = _json(raw)
    if j.get("stat") != "OK":
        return []
    out = []
    for r in j.get("data") or []:
        try:
            iso = _roc_any(r[0])
        except ValueError:
            continue
        vol = num(r[1])
        amt = num(r[2])
        out.append({
            "date": iso,
            "taiex_vol": round(vol / 1000.0, 1) if vol is not None else None,  # 換算張數
            "taiex_turnover": round(amt / 1e8, 2) if amt is not None else None,  # 億元
            "taiex_close": num(r[4]),
            "src": src,
        })
    return out


def parse_twse_margin_summary(raw: bytes, date: str, src: str) -> dict | None:
    """TWSE MI_MARGN selectType=MS：上市全市場融資張數、融券張數與融資金額（仟元）。"""
    j = _json(raw)
    if j.get("stat") != "OK":
        return None
    for t in j.get("tables") or []:
        f = t.get("fields") or []
        if "項目" in f and "今日餘額" in f:
            idx_today = f.index("今日餘額")
            res = {"date": date, "sii_margin_shares": None, "sii_short_shares": None,
                   "sii_margin_amt": None, "src": src}
            for r in t.get("data") or []:
                label = str(r[0])
                v = num(r[idx_today])
                if "融資(交易單位)" in label:
                    res["sii_margin_shares"] = v
                elif "融券(交易單位)" in label:
                    res["sii_short_shares"] = v
                elif "融資金額" in label:
                    res["sii_margin_amt"] = v
            if res["sii_margin_amt"] is not None or res["sii_margin_shares"] is not None:
                return res
    return None


def parse_tpex_margin_summary(raw: bytes, date: str, src: str) -> dict | None:
    """TPEx margin/balance：上櫃全市場融資張數與融資金（仟元）。"""
    t = _tpex_table(raw)
    if not t:
        return None
    f = t.get("fields") or []
    idx_bal = f.index("資餘額") if "資餘額" in f else 6
    res = {"date": date, "otc_margin_shares": None, "otc_margin_amt": None, "src": src}
    for srow in t.get("summary") or []:
        label = "".join(str(x) for x in srow[:2])
        if len(srow) > idx_bal:
            v = num(srow[idx_bal])
            if "合計" in label:
                res["otc_margin_shares"] = v
            elif "融資金" in label:
                res["otc_margin_amt"] = v
    if res["otc_margin_amt"] is None and res["otc_margin_shares"] is None:
        return None
    return res


def _decode_csv_bytes(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "cp950", "big5"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def parse_ndc_zip(raw: bytes, src: str) -> list[dict]:
    """解析國發會 6099 官方 ZIP（含景氣指標與燈號、領先／同時／落後構成項目 CSV）。"""
    zf = zipfile.ZipFile(io.BytesIO(raw))
    by_ym: dict[str, dict] = {}

    def _ym(s: str) -> str | None:
        d = "".join(ch for ch in (s or "") if ch.isdigit())
        if len(d) == 6:
            return f"{d[:4]}-{d[4:6]}"
        return None

    def _read_csv(substr: str) -> list[dict]:
        name = next((n for n in zf.namelist() if substr in n and not n.startswith("schema-")), None)
        if not name:
            return []
        text = _decode_csv_bytes(zf.read(name))
        return list(csv.DictReader(io.StringIO(text)))

    for r in _read_csv("景氣指標與燈號"):
        ym = _ym(r.get("Date") or "")
        if not ym:
            continue
        sc = num(r.get("景氣對策信號綜合分數"))
        by_ym[ym] = {
            "ym": ym,
            "score": int(round(sc)) if sc is not None else None,
            "light": (r.get("景氣對策信號") or "").strip() or None,
            "lead_idx": num(r.get("領先指標綜合指數")),
            "lead_notrend": num(r.get("領先指標不含趨勢指數")),
            "coinc_idx": num(r.get("同時指標綜合指數")),
            "coinc_notrend": num(r.get("同時指標不含趨勢指數")),
            "lag_idx": num(r.get("落後指標綜合指數")),
            "lag_notrend": num(r.get("落後指標不含趨勢指數")),
            "export_order_idx": None,
            "semi_equip_import": None,
            "mfg_inventory": None,
            "exports_bn": None,
            "src": src,
        }

    for r in _read_csv("領先指標構成項目"):
        ym = _ym(r.get("Date") or "")
        if ym not in by_ym:
            continue
        for k, v in r.items():
            if "外銷訂單動向指數" in k:
                by_ym[ym]["export_order_idx"] = num(v)
            elif "半導體設備進口" in k:
                by_ym[ym]["semi_equip_import"] = num(v)

    for r in _read_csv("同時指標構成項目"):
        ym = _ym(r.get("Date") or "")
        if ym not in by_ym:
            continue
        for k, v in r.items():
            if "海關出口值" in k:
                by_ym[ym]["exports_bn"] = num(v)

    for r in _read_csv("落後指標構成項目"):
        ym = _ym(r.get("Date") or "")
        if ym not in by_ym:
            continue
        for k, v in r.items():
            if "製造業存貨價值" in k:
                by_ym[ym]["mfg_inventory"] = num(v)

    return [by_ym[k] for k in sorted(by_ym)]


def parse_taifex_insti_futures(raw: bytes, src: str) -> list[dict]:
    """期交所 OpenAPI：取出臺股期貨（TX）外資及陸資淨未平倉口數。"""
    arr = json.loads(raw.decode("utf-8-sig"))
    out = []
    for r in arr:
        if r.get("ContractCode") == "臺股期貨" and r.get("Item") in ("外資", "外資及陸資"):
            try:
                iso = _date_any(r.get("Date") or "")
            except ValueError:
                continue
            out.append({
                "date": iso,
                "taifex_foreign_net_oi": num(r.get("OpenInterest(Net)")),
                "src": src,
            })
    return out


def parse_taifex_pcr(raw: bytes, src: str) -> list[dict]:
    """期交所 OpenAPI：臺指選擇權 Put/Call Ratio。"""
    arr = json.loads(raw.decode("utf-8-sig"))
    out = []
    for r in arr:
        try:
            iso = _date_any(r.get("Date") or "")
        except ValueError:
            continue
        out.append({
            "date": iso,
            "taifex_pcr_vol": num(r.get("PutCallVolumeRatio%")),
            "taifex_pcr_oi": num(r.get("PutCallOIRatio%")),
            "src": src,
        })
    return out


def parse_taifex_fx(raw: bytes, src: str) -> list[dict]:
    """期交所 OpenAPI：USD/NTD 每日外匯收盤價。"""
    arr = json.loads(raw.decode("utf-8-sig"))
    out = []
    for r in arr:
        try:
            iso = _date_any(r.get("Date") or "")
        except ValueError:
            continue
        fx = num(r.get("USD/NTD"))
        if fx is not None:
            out.append({"date": iso, "usdtwd": fx, "src": src})
    return out


def parse_us_treasury_csv(raw: bytes, src: str) -> list[dict]:
    """美國財政部每日殖利率曲線 CSV：取 10 Yr 與 2 Yr。"""
    text = _decode_csv_bytes(raw)
    out = []
    for r in csv.DictReader(io.StringIO(text)):
        try:
            iso = _date_any(r.get("Date") or "")
        except ValueError:
            continue
        y10 = num(r.get("10 Yr"))
        y2 = num(r.get("2 Yr"))
        if y10 is not None or y2 is not None:
            out.append({"date": iso, "us10y": y10, "us2y": y2, "src": src})
    out.sort(key=lambda x: x["date"])
    return out


def parse_cboe_vix_csv(raw: bytes, src: str) -> list[dict]:
    """CBOE VIX 每日歷史 CSV：取收盤 VIX。"""
    text = _decode_csv_bytes(raw)
    out = []
    for r in csv.DictReader(io.StringIO(text)):
        try:
            iso = _date_any(r.get("DATE") or r.get("Date") or "")
        except ValueError:
            continue
        v = num(r.get("CLOSE") or r.get("Close"))
        if v is not None:
            out.append({"date": iso, "vix": round(v, 2), "src": src})
    out.sort(key=lambda x: x["date"])
    return out


def parse_twse_bfi82u(raw: bytes, date: str, src: str) -> dict | None:
    """解析 TWSE fund/BFI82U 三大法人買賣金額統計表：拆出「自營商(自行買賣)」與「自營商(避險)」買賣差額（億元）。"""
    j = _json(raw)
    if j.get("stat") != "OK":
        return None
    fields = j.get("fields") or []
    idx_net = fields.index("買賣差額") if "買賣差額" in fields else 3
    prop_val = None
    hedge_val = None
    for r in j.get("data") or []:
        if len(r) <= idx_net:
            continue
        label = str(r[0]).replace(" ", "").replace("\u3000", "")
        net_ntd = num(r[idx_net])
        if net_ntd is None:
            continue
        net_bn = round(net_ntd / 1e8, 4)
        if "自營商(自行買賣)" in label:
            prop_val = net_bn
        elif "自營商(避險)" in label:
            hedge_val = net_bn
    if prop_val is None and hedge_val is None:
        return None
    return {
        "date": date,
        "sii_dealer_prop_bn": prop_val,
        "sii_dealer_hedge_bn": hedge_val,
        "src": src,
    }


def parse_tpex_insti_summary(raw: bytes, date: str, src: str) -> dict | None:
    """解析 TPEx 上櫃三大法人買賣金額彙總表（相容 RWD tables[0] 與 OpenAPI tpex_3insti_summary 陣列）。"""
    j = json.loads(raw.decode("utf-8-sig"))
    prop_val = None
    hedge_val = None
    resolved_date = date
    if isinstance(j, list):
        for r in j:
            if not isinstance(r, dict):
                continue
            label = str(r.get("Investor") or "").replace(" ", "").replace("\u3000", "")
            net_ntd = num(r.get("Net"))
            if net_ntd is None:
                continue
            if r.get("Date") and not resolved_date:
                try:
                    resolved_date = _date_any(str(r["Date"]))
                except ValueError:
                    pass
            net_bn = round(net_ntd / 1e8, 4)
            if "自營商(自行買賣)" in label:
                prop_val = net_bn
            elif "自營商(避險)" in label:
                hedge_val = net_bn
    elif isinstance(j, dict):
        t = _tpex_table(raw)
        if not t:
            return None
        for r in t.get("data") or []:
            if len(r) < 4:
                continue
            label = str(r[0]).replace(" ", "").replace("\u3000", "")
            net_ntd = num(r[3])
            if net_ntd is None:
                continue
            net_bn = round(net_ntd / 1e8, 4)
            if "自營商(自行買賣)" in label:
                prop_val = net_bn
            elif "自營商(避險)" in label:
                hedge_val = net_bn
    if prop_val is None and hedge_val is None:
        return None
    return {
        "date": resolved_date,
        "otc_dealer_prop_bn": prop_val,
        "otc_dealer_hedge_bn": hedge_val,
        "src": src,
    }


__all__ = [
    "MarketSource", "PublicDataError", "num", "roc_to_iso",
    "parse_twse_taiex", "parse_twse_exright", "parse_tpex_exright",
    "parse_twse_capred", "parse_tpex_capred",
    "parse_tpex_index", "parse_twse_fmtqik",
    "parse_twse_margin_summary", "parse_tpex_margin_summary",
    "parse_twse_bfi82u", "parse_tpex_insti_summary",
    "parse_ndc_zip", "parse_taifex_insti_futures",
    "parse_taifex_pcr", "parse_taifex_fx",
    "parse_us_treasury_csv", "parse_cboe_vix_csv",
]
