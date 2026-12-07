"""公開免費資料源 Schema 金絲雀探針（Contract Canary，`holdings/contract_canary.py`）。

設計目的（對應 S-UA-1，零觸碰保留期 7 鎖檔）：
- UAnalyze 仰賴免金鑰公開端點（TWSE FMTQIK、TPEx、證交所電子書、MOPS 法說行事曆、TDCC 集保、Nasdaq 指數成分、SEC EDGAR）。
- 部分上游若改欄位名稱或欄序，單純呼叫解析器可能靜默回空陣列或錯位數值，等到夜間全量排程才爆錯。
- 本模組對 7 大公開資料源建立顯式欄位契約（Contract Assertion）＋ 真實生產解析器煙霧驗證 ＋ 破壞突變自檢（Mutation Self-Test）：
  1. 預設 `--offline`（100% 離線，0 網路請求）：驗證全部 7 組黃金樣本通過本機生產解析器，且 7 組欄位漂移突變樣本 100% 拋出 `ContractDriftError`（驗證探針本身不假綠燈；注意離線模式不連外網，偵測上游即時改版需跑 `--live`）。
  2. 選配 `--live`（唯讀單發實網探測，涵蓋全部 7 組生產真實端點）：透過 `PublicHttp` 白名單與節流對公開端點發送最小單發請求，絕不存取 `*.uanalyze.com.tw`。

用法（於 uanalyze-mcp/ 執行）：
  python -X utf8 -m holdings.contract_canary
  python -X utf8 -m holdings.contract_canary --json
  python -X utf8 -m holdings.contract_canary --live --only twse_fmtqik,tdcc_csv
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import gzip
import io
import json
import sys
from typing import Any, Callable

from public_data import (
    MOPS_CONFERENCE_CALENDAR,
    PublicDataError,
    PublicHttp,
    TWSE_EBOOK_FILING_URL,
    decode_html,
    parse_twse_ebook_filing_dates,
)

from .deep_events import (
    TPEX_DISPOSITION,
    TWSE_DISPOSITION,
    parse_mops_conferences,
    parse_tpex_disposition,
    parse_twse_disposition,
)
from .options_gex import (
    TAIFEX_OPT_DAILY_URL,
    TAIFEX_TWVIX_URL_TMPL,
    parse_taifex_opt_daily,
    parse_taifex_twvix,
)
from .sources import (
    TDCC_1_5,
    TPEX,
    TWSE,
    parse_tdcc,
    parse_tpex_quotes,
    parse_twse_bfi82u,
    parse_twse_fmtqik,
    slash,
    ymd,
)
from .tdcc_archive import extract_tdcc_date
from .trading_calendar import fmtqik_url
from .us_universe import NASDAQ_WEIGHTING_URL, SEC_INDEX_URL, parse_nasdaq_weighting, parse_sec_master


class ContractDriftError(RuntimeError):
    """上游公開資料端點回應結構、表頭或欄位順序與本系統解析契約不符。"""


def verify_twse_fmtqik_contract(raw: bytes, *, src: str = "canary://twse_fmtqik") -> dict[str, Any]:
    try:
        j = json.loads(raw.decode("utf-8"))
    except Exception as e:  # noqa: BLE001
        raise ContractDriftError(f"twse_fmtqik 非合法 JSON：{e}") from e
    if j.get("stat") != "OK":
        raise ContractDriftError(f"twse_fmtqik stat 非 OK：{j.get('stat')!r}")
    fields = j.get("fields")
    if not isinstance(fields, list) or len(fields) < 5:
        raise ContractDriftError(f"twse_fmtqik fields 長度不足 5：{fields!r}")
    # parse_twse_fmtqik 以位置索引 r[0]=日期, r[1]=成交股數, r[2]=成交金額, r[4]=加權指數，必須鎖死欄序契約
    expected_pos = ((0, "日期"), (1, "成交股數"), (2, "成交金額"), (4, "發行量加權股價指數"))
    for idx, kw in expected_pos:
        if kw not in str(fields[idx]):
            raise ContractDriftError(f"twse_fmtqik fields[{idx}] 預期含 {kw!r}，實得 {fields[idx]!r}")
    rows = parse_twse_fmtqik(raw, src)
    if not rows or rows[0].get("taiex_close") is None:
        raise ContractDriftError("twse_fmtqik 生產解析器解出 0 筆或無效收盤指數")
    return {"probe": "twse_fmtqik", "ok": True, "rows": len(rows), "sample_date": rows[-1]["date"]}


def verify_tpex_quotes_contract(raw: bytes, *, date: str = "2026-11-28", src: str = "canary://tpex_quotes") -> dict[str, Any]:
    try:
        j = json.loads(raw.decode("utf-8"))
    except Exception as e:  # noqa: BLE001
        raise ContractDriftError(f"tpex_quotes 非合法 JSON：{e}") from e
    tabs = j.get("tables")
    if not isinstance(tabs, list) or not tabs or not isinstance(tabs[0], dict):
        raise ContractDriftError("tpex_quotes 缺少 tables[0] 物件")
    fields = tabs[0].get("fields") or []
    for req in ("代號", "名稱", "收盤", "開盤", "最高", "最低", "成交股數"):
        if not any(req in str(f) for f in fields):
            raise ContractDriftError(f"tpex_quotes tables[0].fields 缺少欄位 {req!r}：{fields!r}")
    rows = parse_tpex_quotes(raw, date, src)
    if not rows or not rows[0].get("code"):
        raise ContractDriftError("tpex_quotes 生產解析器解出 0 筆有效行情")
    return {"probe": "tpex_quotes", "ok": True, "rows": len(rows), "sample_code": rows[0]["code"]}


def verify_twse_ebook_contract(raw: bytes, *, code: str = "2330", src: str = TWSE_EBOOK_FILING_URL) -> dict[str, Any]:
    html_text = decode_html(raw)
    for req in ("證券代號", "資料年度", "資料細節說明", "上傳日期"):
        if req not in html_text:
            raise ContractDriftError(f"mops_ebook_filing 缺少必要表頭 {req!r}")
    rows = parse_twse_ebook_filing_dates(html_text, code, src=src)
    if not rows:
        raise ContractDriftError(f"mops_ebook_filing 代號 {code} 解析出 0 筆上傳日")
    return {"probe": "mops_ebook_filing", "ok": True, "rows": len(rows), "sample_quarter": rows[-1]["date"]}


def verify_mops_conference_contract(raw: bytes, *, market: str = "sii", src: str = MOPS_CONFERENCE_CALENDAR) -> dict[str, Any]:
    html_text = decode_html(raw)
    if "查無" in html_text or "沒有符合" in html_text:
        raise ContractDriftError("mops_conference 回傳查無資料（探針需以有法說會之月份驗證欄位結構）")
    for req in ("公司代號", "公司名稱", "召開法人說明會日期"):
        if req not in html_text:
            raise ContractDriftError(f"mops_conference 缺少必要表頭 {req!r}")
    rows = parse_mops_conferences(html_text, market, src)
    if not rows:
        raise ContractDriftError("mops_conference 生產解析器解出 0 場法說會")
    return {"probe": "mops_conference", "ok": True, "rows": len(rows), "sample_code": rows[0]["code"]}


def verify_tdcc_csv_contract(raw: bytes, *, src: str = TDCC_1_5) -> dict[str, Any]:
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as e:
        raise ContractDriftError(f"tdcc_csv UTF-8 解碼失敗：{e}") from e
    reader = csv.DictReader(io.StringIO(text))
    headers = set(reader.fieldnames or [])
    req_cols = {"資料日期", "證券代號", "持股分級", "人數", "占集保庫存數比例%"}
    missing = sorted(req_cols - headers)
    if missing:
        raise ContractDriftError(f"tdcc_csv 缺少必要表頭欄位：{missing}")
    try:
        d_iso = extract_tdcc_date(raw)
        rows = parse_tdcc(raw, None, src)
    except Exception as e:  # noqa: BLE001
        raise ContractDriftError(f"tdcc_csv 生產解析器異常：{e}") from e
    if not rows:
        raise ContractDriftError("tdcc_csv 解析出 0 筆股權分散紀錄")
    return {"probe": "tdcc_csv", "ok": True, "rows": len(rows), "data_date": d_iso}


def verify_nasdaq_weighting_contract(raw: bytes) -> dict[str, Any]:
    try:
        j = json.loads(raw.decode("utf-8"))
    except Exception as e:  # noqa: BLE001
        raise ContractDriftError(f"nasdaq_index 非合法 JSON：{e}") from e
    aa = j.get("aaData")
    if not isinstance(aa, list) or not aa or not isinstance(aa[0], dict):
        raise ContractDriftError("nasdaq_index 缺少非空 aaData 陣列")
    if "Symbol" not in aa[0] or "Name" not in aa[0]:
        raise ContractDriftError(f"nasdaq_index aaData[0] 缺少 Symbol/Name：{list(aa[0].keys())}")
    rows = parse_nasdaq_weighting(raw)
    if not rows:
        raise ContractDriftError("nasdaq_index parse_nasdaq_weighting 解出 0 檔成分股")
    return {"probe": "nasdaq_index", "ok": True, "rows": len(rows), "sample_symbol": rows[0][0]}


def verify_sec_master_contract(raw: bytes) -> dict[str, Any]:
    text = raw.decode("latin-1", errors="replace")
    if "CIK|Company Name|Form Type|Date Filed|Filename" not in text or "\n-----" not in text:
        raise ContractDriftError("sec_edgar_master 缺少標準五欄管線表頭或分隔線")
    rows = parse_sec_master(text)
    if not rows:
        raise ContractDriftError("sec_edgar_master 解出 0 筆 10-K/10-Q 申報紀錄")
    return {"probe": "sec_edgar_master", "ok": True, "rows": len(rows), "sample_form": rows[0]["form"]}


def verify_taifex_opt_daily_contract(raw: bytes) -> dict[str, Any]:
    try:
        j = json.loads(raw.decode("utf-8-sig"))
    except Exception as e:
        raise ContractDriftError(f"taifex_opt_daily 非合法 JSON：{e}") from e
    if not isinstance(j, list) or not j or not isinstance(j[0], dict):
        raise ContractDriftError("taifex_opt_daily 缺少非空物件陣列")
    req_keys = ("Date", "Contract", "ContractMonth(Week)", "StrikePrice", "CallPut", "OpenInterest")
    missing = [k for k in req_keys if k not in j[0]]
    if missing:
        raise ContractDriftError(f"taifex_opt_daily 缺少必要欄位：{missing}")
    d_iso, rows = parse_taifex_opt_daily(raw, contract="TXO")
    if not rows:
        raise ContractDriftError("taifex_opt_daily 生產解析器解出 0 筆有效 TXO 履約價")
    return {"probe": "taifex_opt_daily", "ok": True, "rows": len(rows), "data_date": d_iso}


def verify_taifex_twvix_contract(raw: bytes) -> dict[str, Any]:
    rows = parse_taifex_twvix(raw)
    if not rows or not (rows[-1].get("twvix") or 0) > 0:
        raise ContractDriftError("taifex_twvix 解析出 0 筆有效 TWVIX 日收盤")
    return {"probe": "taifex_twvix", "ok": True, "rows": len(rows), "latest_date": rows[-1]["date"], "twvix": rows[-1]["twvix"]}


def verify_twse_bfi82u_contract(raw: bytes, *, date: str = "2026-12-04", src: str = "canary://twse_bfi82u") -> dict[str, Any]:
    try:
        j = json.loads(raw.decode("utf-8"))
    except Exception as e:
        raise ContractDriftError(f"twse_bfi82u 非合法 JSON：{e}") from e
    if j.get("stat") != "OK":
        raise ContractDriftError(f"twse_bfi82u stat 非 OK：{j.get('stat')!r}")
    fields = j.get("fields") or []
    if "單位名稱" not in fields or "買賣差額" not in fields:
        raise ContractDriftError(f"twse_bfi82u fields 缺少單位名稱／買賣差額：{fields!r}")
    parsed = parse_twse_bfi82u(raw, date, src)
    if not parsed or parsed.get("sii_dealer_prop_bn") is None or parsed.get("sii_dealer_hedge_bn") is None:
        raise ContractDriftError("twse_bfi82u 未同時解出自營商(自行買賣)與自營商(避險)")
    return {"probe": "twse_bfi82u", "ok": True, "prop_bn": parsed["sii_dealer_prop_bn"], "hedge_bn": parsed["sii_dealer_hedge_bn"]}


def verify_twse_punish_contract(raw: bytes, *, src: str = TWSE_DISPOSITION) -> dict[str, Any]:
    try:
        j = json.loads(raw.decode("utf-8-sig"))
    except Exception as e:
        raise ContractDriftError(f"twse_punish 非合法 JSON：{e}") from e
    if not isinstance(j, list):
        raise ContractDriftError("twse_punish 回傳非陣列")
    if j:
        req = ("Code", "Name", "DispositionPeriod", "ReasonsOfDisposition")
        missing = [k for k in req if not isinstance(j[0], dict) or k not in j[0]]
        if missing:
            raise ContractDriftError(f"twse_punish 缺少必要欄位：{missing}")
    rows = parse_twse_disposition(raw, src)
    if j and any(str(r.get("Code") or "").strip() for r in j if isinstance(r, dict)) and not rows:
        raise ContractDriftError("twse_punish 生產解析器解出 0 筆有效處置股")
    return {"probe": "twse_punish", "ok": True, "rows": len(rows)}


def verify_tpex_disposal_contract(raw: bytes, *, src: str = TPEX_DISPOSITION) -> dict[str, Any]:
    try:
        j = json.loads(raw.decode("utf-8-sig"))
    except Exception as e:
        raise ContractDriftError(f"tpex_disposal 非合法 JSON：{e}") from e
    if not isinstance(j, list):
        raise ContractDriftError("tpex_disposal 回傳非陣列")
    if j:
        req = ("SecuritiesCompanyCode", "CompanyName", "DispositionPeriod", "DisposalCondition")
        missing = [k for k in req if not isinstance(j[0], dict) or k not in j[0]]
        if missing:
            raise ContractDriftError(f"tpex_disposal 缺少必要欄位：{missing}")
    rows = parse_tpex_disposition(raw, src, market="otc")
    if j and any(str(r.get("SecuritiesCompanyCode") or "").strip() for r in j if isinstance(r, dict)) and not rows:
        raise ContractDriftError("tpex_disposal 生產解析器解出 0 筆有效處置股")
    return {"probe": "tpex_disposal", "ok": True, "rows": len(rows)}


# ── 離線黃金樣本與結構漂移突變樣本（100% 離線自檢） ────────────────────────

OFFLINE_FIXTURES: dict[str, tuple[Callable[[bytes], dict[str, Any]], bytes, bytes]] = {
    "twse_fmtqik": (
        verify_twse_fmtqik_contract,
        json.dumps({
            "stat": "OK",
            "fields": ["日期", "成交股數", "成交金額", "成交筆數", "發行量加權股價指數", "漲跌點數"],
            "data": [["115/11/28", "6,500,000,000", "380,000,000,000", "2,400,000", "22,500.50", "+120.30"]],
        }, ensure_ascii=False).encode("utf-8"),
        # 突變：官方在索引 4 前插入新欄位導致加權指數移位
        json.dumps({
            "stat": "OK",
            "fields": ["日期", "成交股數", "成交金額", "成交筆數", "外資成交比重", "發行量加權股價指數"],
            "data": [["115/11/28", "6,500,000,000", "380,000,000,000", "2,400,000", "35.2", "22,500.50"]],
        }, ensure_ascii=False).encode("utf-8"),
    ),
    "tpex_quotes": (
        verify_tpex_quotes_contract,
        json.dumps({
            "tables": [{
                "fields": ["代號", "名稱", "收盤", "漲跌", "開盤", "最高", "最低", "成交股數"],
                "data": [["6187", "萬潤", "420.00", "+5.00", "415.00", "425.00", "412.00", "3,250,000"]],
            }],
        }, ensure_ascii=False).encode("utf-8"),
        # 突變：「收盤」改名「最後成交價」
        json.dumps({
            "tables": [{
                "fields": ["代號", "名稱", "最後成交價", "漲跌", "開盤", "最高", "最低", "成交股數"],
                "data": [["6187", "萬潤", "420.00", "+5.00", "415.00", "425.00", "412.00", "3,250,000"]],
            }],
        }, ensure_ascii=False).encode("utf-8"),
    ),
    "mops_ebook_filing": (
        verify_twse_ebook_contract,
        (
            "<table><tr><th>證券代號</th><th>資料年度</th><th>資料類型</th><th>資料細節說明</th><th>上傳日期</th></tr>"
            "<tr><td>2330</td><td>115 年 第三季</td><td>財務報告書</td><td>IFRSs合併財報</td><td>115/11/13 13:47:09</td></tr></table>"
        ).encode("utf-8"),
        # 突變：缺少「上傳日期」表頭
        (
            "<table><tr><th>證券代號</th><th>資料年度</th><th>資料類型</th><th>資料細節說明</th><th>公告時間</th></tr>"
            "<tr><td>2330</td><td>115 年 第三季</td><td>財務報告書</td><td>IFRSs合併財報</td><td>115/11/13 13:47:09</td></tr></table>"
        ).encode("utf-8"),
    ),
    "mops_conference": (
        verify_mops_conference_contract,
        (
            "<table><tr><th>公司代號</th><th>公司名稱</th><th>召開法人說明會日期</th><th>召開法人說明會時間</th>"
            "<th>召開法人說明會地點</th><th>法人說明會擇要訊息</th><th>中文檔案</th></tr>"
            "<tr><td>2330</td><td>台積電</td><td>115/12/15</td><td>14:00</td><td>線上法說會</td><td>營運報告</td><td>待上傳</td></tr></table>"
        ).encode("utf-8"),
        # 突變：表頭改名
        "<table><tr><th>股票代碼</th><th>簡稱</th><th>會議日期</th></tr></table>".encode("utf-8"),
    ),
    "tdcc_csv": (
        verify_tdcc_csv_contract,
        (
            "資料日期,證券代號,持股分級,人數,股數,占集保庫存數比例%\n"
            "20261127,2330,15,1520,22500000000,86.75\n"
            "20261127,2330,17,1420000,25930000000,100.00\n"
        ).encode("utf-8-sig"),
        # 突變：「占集保庫存數比例%」改為「占發行股數比例」
        (
            "資料日期,證券代號,持股分級,人數,股數,占發行股數比例\n"
            "20261127,2330,15,1520,22500000000,86.75\n"
        ).encode("utf-8-sig"),
    ),
    "nasdaq_index": (
        verify_nasdaq_weighting_contract,
        json.dumps({"aaData": [{"Symbol": "NVDA", "Name": "NVIDIA Corporation"}]}, ensure_ascii=False).encode("utf-8"),
        json.dumps({"aaData": [{"ticker": "NVDA", "company": "NVIDIA Corporation"}]}, ensure_ascii=False).encode("utf-8"),
    ),
    "sec_edgar_master": (
        verify_sec_master_contract,
        (
            "CIK|Company Name|Form Type|Date Filed|Filename\n"
            "--------------------------------------------------------------------------------\n"
            "1045810|NVIDIA CORP|10-Q|20260826|edgar/data/1045810/0001045810-26-000123.txt\n"
        ).encode("latin-1"),
        (
            "CIK|Entity|Form|Filed|Path\n"
            "1045810|NVIDIA CORP|10-Q|20260826|edgar/data/1045810/0001045810-26-000123.txt\n"
        ).encode("latin-1"),
    ),
    "taifex_opt_daily": (
        verify_taifex_opt_daily_contract,
        json.dumps([{
            "Date": "20261204", "Contract": "TXO", "ContractMonth(Week)": "202612",
            "StrikePrice": "23000", "CallPut": "買權", "Close": "420",
            "SettlementPrice": "420", "OpenInterest": "12500", "Volume": "3200", "TradingSession": "一般",
        }], ensure_ascii=False).encode("utf-8"),
        # 突變：StrikePrice 改名 ExercisePrice
        json.dumps([{
            "Date": "20261204", "Contract": "TXO", "ContractMonth(Week)": "202612",
            "ExercisePrice": "23000", "CallPut": "買權", "OpenInterest": "12500",
        }], ensure_ascii=False).encode("utf-8"),
    ),
    "taifex_twvix": (
        verify_taifex_twvix_contract,
        "交易日期\t時間\t臺指選擇權波動率指數\t收盤前1分鐘平均\n--------\t----\t----\t----\n20261204\t13450000\t22.45\t22.40\n".encode(),
        "交易日期\t時間\t指數\n--------\t----\t----\nINVALID_ROW\n".encode(),
    ),
    "twse_bfi82u": (
        verify_twse_bfi82u_contract,
        json.dumps({
            "stat": "OK",
            "fields": ["單位名稱", "買進金額", "賣出金額", "買賣差額"],
            "data": [
                ["自營商(自行買賣)", "8,100,000,000", "10,800,000,000", "-2,700,000,000"],
                ["自營商(避險)", "2,500,000,000", "4,600,000,000", "-2,100,000,000"],
            ],
        }, ensure_ascii=False).encode("utf-8"),
        # 突變：自營商未拆自行／避險
        json.dumps({
            "stat": "OK",
            "fields": ["單位名稱", "買進金額", "賣出金額", "買賣差額"],
            "data": [["自營商合計", "10,600,000,000", "15,400,000,000", "-4,800,000,000"]],
        }, ensure_ascii=False).encode("utf-8"),
    ),
    "twse_punish": (
        verify_twse_punish_contract,
        json.dumps([{
            "Date": "1151203", "Code": "2313", "Name": "華通",
            "DispositionPeriod": "115/12/04～115/12/10", "ReasonsOfDisposition": "連續三次",
            "DispositionMeasures": "第一次處置", "Detail": "每五分鐘撮合一次，單筆10張或累積30張預收",
        }], ensure_ascii=False).encode("utf-8"),
        json.dumps([{
            "Date": "1151203", "Code": "2313", "Name": "華通",
            "PunishRange": "115/12/04～115/12/10", "Reason": "連續三次",
        }], ensure_ascii=False).encode("utf-8"),
    ),
    "tpex_disposal": (
        verify_tpex_disposal_contract,
        json.dumps([{
            "Date": "1151204", "SecuritiesCompanyCode": "3441", "CompanyName": "聯一光",
            "DispositionPeriod": "1151207~1151215", "DispositionReasons": "連續5個營業日",
            "DisposalCondition": "每二十分鐘撮合一次，所有委託收取全部價金",
        }], ensure_ascii=False).encode("utf-8"),
        json.dumps([{
            "Date": "1151204", "SecuritiesCompanyCode": "3441", "CompanyName": "聯一光",
            "Range": "1151207~1151215",
        }], ensure_ascii=False).encode("utf-8"),
    ),
}


def run_offline_canary(only: set[str] | None = None) -> dict[str, Any]:
    """100% 離線執行全部公開資料契約探針（正向黃金樣本通過 ＋ 負向結構漂移突變必攔截）。"""
    results: list[dict[str, Any]] = []
    failures: list[str] = []
    for name, (fn, good_raw, mutated_raw) in OFFLINE_FIXTURES.items():
        if only and name not in only:
            continue
        try:
            info = fn(good_raw)
        except Exception as e:  # noqa: BLE001
            failures.append(f"{name} 正向樣本失敗：{e}")
            results.append({"probe": name, "ok": False, "mutation_caught": False, "error": str(e)})
            continue
        caught = False
        try:
            fn(mutated_raw)
        except ContractDriftError:
            caught = True
        except Exception as e:  # noqa: BLE001
            failures.append(f"{name} 突變樣本未拋 ContractDriftError（實拋 {type(e).__name__}: {e}）")
        if not caught:
            failures.append(f"{name} 結構漂移突變未被攔截（假綠燈風險）")
        results.append({**info, "ok": caught, "mutation_caught": caught})
    return {
        "mode": "offline",
        "ok": len(failures) == 0 and len(results) > 0,
        "total": len(results),
        "passed": sum(1 for r in results if r["ok"]),
        "failures": failures,
        "probes": results,
    }


def _recent_weekday(d: dt.date) -> dt.date:
    cur = d - dt.timedelta(days=1)
    while cur.weekday() >= 5:
        cur -= dt.timedelta(days=1)
    return cur


def run_live_canary(*, http: PublicHttp | None = None, only: set[str] | None = None, today: dt.date | None = None) -> dict[str, Any]:
    """選配單發實網契約探測（涵蓋全部 7 組生產真實端點，走 PublicHttp 白名單與節流，絕不碰 *.uanalyze.com.tw）。"""
    http = http or PublicHttp()
    today = today or dt.date.today()
    prev_month = (today.replace(day=1) - dt.timedelta(days=1)).replace(day=1)
    prev_bday = _recent_weekday(today)
    first_bday = prev_month
    while first_bday.weekday() >= 5:
        first_bday += dt.timedelta(days=1)
    roc_y = today.year - 1911
    prev_q_dt = prev_month
    sec_q = ((prev_q_dt.month - 1) // 3) + 1
    if sec_q == 1:
        sec_y, sec_q = prev_q_dt.year - 1, 4
    else:
        sec_y, sec_q = prev_q_dt.year, sec_q - 1
    sec_url = SEC_INDEX_URL.format(year=sec_y, q=sec_q)

    live_specs: list[tuple[str, Callable[[], dict[str, Any]]]] = [
        (
            "twse_fmtqik",
            lambda: verify_twse_fmtqik_contract(http.fetch(fmtqik_url(prev_month))[0], src=fmtqik_url(prev_month)),
        ),
        (
            "tpex_quotes",
            lambda: verify_tpex_quotes_contract(
                http.fetch(f"{TPEX}/afterTrading/dailyQuotes?date={slash(prev_bday)}&response=json")[0],
                date=prev_bday.isoformat(),
            ),
        ),
        (
            "mops_ebook_filing",
            lambda: verify_twse_ebook_contract(
                http.fetch(f"{TWSE_EBOOK_FILING_URL}?step=1&colorchg=1&co_id=2330&year={roc_y - 1}&seamon=&mtype=A")[0],
                code="2330",
            ),
        ),
        (
            "mops_conference",
            lambda: verify_mops_conference_contract(
                http.fetch(
                    MOPS_CONFERENCE_CALENDAR,
                    data={"encodeURIComponent": 1, "step": 1, "firstin": 1, "off": 1, "TYPEK": "sii", "year": roc_y, "month": f"{today.month:02d}"},
                )[0]
            ),
        ),
        (
            "tdcc_csv",
            lambda: verify_tdcc_csv_contract(http.fetch(TDCC_1_5)[0]),
        ),
        (
            "nasdaq_index",
            lambda: verify_nasdaq_weighting_contract(
                http.fetch(
                    NASDAQ_WEIGHTING_URL,
                    data={"id": "NDX", "tradeDate": f"{first_bday.isoformat()}T00:00:00.000", "timeOfDay": "SOD"},
                )[0]
            ),
        ),
        (
            "sec_edgar_master",
            lambda: verify_sec_master_contract(gzip.decompress(http.fetch(sec_url)[0])),
        ),
        (
            "taifex_opt_daily",
            lambda: verify_taifex_opt_daily_contract(http.fetch(TAIFEX_OPT_DAILY_URL)[0]),
        ),
        (
            "taifex_twvix",
            lambda: verify_taifex_twvix_contract(
                http.fetch(TAIFEX_TWVIX_URL_TMPL.format(yyyymm=f"{prev_bday.year:04d}{prev_bday.month:02d}"))[0]
            ),
        ),
        (
            "twse_bfi82u",
            lambda: verify_twse_bfi82u_contract(
                http.fetch(f"{TWSE}/fund/BFI82U?response=json&dayDate={ymd(prev_bday)}")[0],
                date=prev_bday.isoformat(),
            ),
        ),
        (
            "twse_punish",
            lambda: verify_twse_punish_contract(http.fetch(TWSE_DISPOSITION)[0]),
        ),
        (
            "tpex_disposal",
            lambda: verify_tpex_disposal_contract(http.fetch(TPEX_DISPOSITION)[0]),
        ),
    ]
    results: list[dict[str, Any]] = []
    failures: list[str] = []
    for name, runner in live_specs:
        if only and name not in only:
            continue
        try:
            info = runner()
            results.append(info)
        except (ContractDriftError, PublicDataError, Exception) as e:  # noqa: BLE001
            failures.append(f"{name}: {e}")
            results.append({"probe": name, "ok": False, "error": str(e)})
    return {
        "mode": "live",
        "ok": len(failures) == 0 and len(results) > 0,
        "total": len(results),
        "passed": sum(1 for r in results if r.get("ok")),
        "failures": failures,
        "probes": results,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="公開免費資料源 Schema 金絲雀探針（預設 100% 離線）")
    ap.add_argument("--live", action="store_true", help="對公開白名單端點執行單發實網探測（預設關閉）")
    ap.add_argument("--only", default="", help="僅執行指定探針（逗號分隔，如 twse_fmtqik,tdcc_csv）")
    ap.add_argument("--json", action="store_true", help="輸出 JSON 格式")
    args = ap.parse_args(argv)

    only_set = {x.strip() for x in args.only.split(",") if x.strip()} or None
    rep = run_live_canary(only=only_set) if args.live else run_offline_canary(only=only_set)
    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
    else:
        status = "PASS" if rep["ok"] else "FAIL"
        print(f"[Contract Canary / {rep['mode']}] {status}：{rep['passed']}/{rep['total']} 項通過")
        for f in rep["failures"]:
            print(f"  - 失敗：{f}")
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
