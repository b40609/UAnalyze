"""將同一期官方三表轉為年度流量、期末存量。只讀快取，連網由明確同步入口負責。"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import re
import urllib.parse

from public_data import (MOPS_BALANCE_SHEET, MOPS_CASH_FLOW, MOPS_INCOME_STATEMENT,
                         PublicData, PublicDataError, PublicHttp, parse_balance_sheet,
                         parse_cash_flow, parse_income_statement)
from .us_supply_chain import SEC_FACTS_URL, US_CUSTOMERS, _CAPEX_TAGS, _COGS_TAGS, _REV_TAGS


class Missing(ValueError):
    """原件缺失或口徑不相容，不產生推演。"""


class CachedHttp(PublicHttp):
    def fetch(self, url, data=None, **kwargs):
        body = urllib.parse.urlencode(data).encode("ascii") if data else None
        path = self._cache_file(url, body)
        if not path.exists() or not path.with_suffix(".json").exists():
            raise Missing("缺公開三表原件，需補抓 MOPS")
        meta = json.loads(path.with_suffix(".json").read_text("utf8"))
        if meta.get("url") != url or meta.get("post") != data:
            raise Missing("原件來源或查詢期間不符")
        raw = path.read_bytes()
        if meta.get("sha256") and hashlib.sha256(raw).hexdigest() != meta["sha256"]:
            raise Missing("原件雜湊與下載紀錄不符")
        return raw, meta


def checked(x, field):
    if isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x):
        raise Missing(f"缺有效科目 {field}")
    return x


def _tw_table(pd, url, code, roc, q, sources):
    html, meta = pd._mops_post(url, code, roc, q)
    text = re.sub(r"\s+", "", re.sub("<[^>]*>", "", html))
    if "新台幣仟元" not in text or f"{roc}年第{q}季" not in text:
        raise Missing(f"{roc}Q{q} 期間或幣別無法核對")
    sources.append({"url": url, "year": roc + 1911, "quarter": q, "fetched_at": meta.get("fetched_at")})
    if url == MOPS_BALANCE_SHEET:
        table = parse_balance_sheet(html)
        expected = f"{roc+1911}-{q*3:02d}-" + ("30" if q in (2, 3) else "31")
        if table["columns"][:1] != [expected]:
            raise Missing("資產負債表期末不符")
    elif url == MOPS_CASH_FLOW:
        table = parse_cash_flow(html)
        expected = [f"{y} 全年" if q == 4 else f"{y}-01～{y}-{q*3:02d}" for y in (roc+1911, roc+1910)]
        if table["columns"][:2] != expected:
            raise Missing("現金流量表期間不符")
    else:
        table = parse_income_statement(html, q)
        if q == 4:
            expected = f"{roc}年度{roc-1}年度"
        else:
            periods = [f"{y}年01月01日至{y}年{q*3:02d}月{31 if q == 1 else 30}日" for y in (roc, roc-1)]
            expected = "".join(periods)
        if q == 1 and table["layout"] == "quarter":
            # 部分第一季原件依年度並列累計和單季，僅取兩年度各自的累計欄。
            expected = "".join(f"{period}{year}年第1季" for period, year in zip(periods, (roc, roc-1)))
            if expected not in text:
                raise Missing("第一季累計與單季欄序不符")
            table["items"] = {name: values[::2] for name, values in table["items"].items()}
        elif table["layout"] != {1: "q1", 4: "annual"}.get(q, "quarter") or expected not in text:
            raise Missing("損益表期間不符")
    return table["items"]


def taiwan(code, period, *, hydrate=False, provider=None):
    if not re.fullmatch(r"\d{4}Q[1-4]", period or "") or not re.fullmatch(r"\d{4}", code):
        raise Missing("缺有效台股代號或財報季別")
    y, q = int(period[:4])-1911, int(period[-1])
    pd = provider or PublicData(None if hydrate else CachedHttp())
    sources, notes = [], []
    try:
        bs = _tw_table(pd, MOPS_BALANCE_SHEET, code, y, q, sources)
        inc = _tw_table(pd, MOPS_INCOME_STATEMENT, code, y, q, sources)
        cf = _tw_table(pd, MOPS_CASH_FLOW, code, y, q, sources)
        if q != 4:
            fy = _tw_table(pd, MOPS_INCOME_STATEMENT, code, y-1, 4, sources)
            fc = _tw_table(pd, MOPS_CASH_FLOW, code, y-1, 4, sources)
    except PublicDataError as exc:
        raise Missing("MOPS 三表原件未取得或無法解析") from exc

    def stock(*names):
        return checked(PublicData._pick(bs, names), names[0])

    def flow(*names, cash=False, optional=False):
        rows = cf if cash else inc
        pos = 2 if not cash and q in (2, 3) else 0
        parts = [PublicData._pick(rows, names, pos)]
        if q != 4:
            parts.extend([PublicData._pick(fc if cash else fy, names), PublicData._pick(rows, names, pos+1)])
        if optional and any(v is None for v in parts):
            if not all(v is None for v in parts):
                notes.append(f"{names[0]} 期間不全，歷史值留空。")
            return None
        for v in parts:
            checked(v, names[0])
        return parts[0] if q == 4 else parts[0] + parts[1] - parts[2]

    def cash(*names, optional=False):
        return flow(*names, cash=True, optional=optional)

    def related(main, name):
        return main + (PublicData._pick(bs, (name,)) or 0)

    debt_keys = ("短期借款", "應付短期票券", "一年或一營業週期內到期長期負債", "應付公司債", "長期借款")
    debt = [bs[k][0] for k in debt_keys if k in bs and bs[k][0] is not None]
    div = cash("發放現金股利", "發放現金股利（含現金股利及資本公積）", optional=True)
    fx = cash("匯率變動對現金及約當現金之影響", optional=True)
    data = dict(
        code=code, period=period, basis="全年" if q == 4 else "近四季", unit="新台幣仟元",
        revenue=flow("營業收入合計", "營業收入淨額", "收入合計"),
        cost=flow("營業成本合計", "營業成本"), operating=flow("營業利益（損失）"),
        pretax=flow("稅前淨利（淨損）"), net=flow("本期淨利（淨損）"),
        assets=stock("資產總額"), liabilities=stock("負債總額"), equity=stock("權益總額"),
        cash=stock("現金及約當現金"), ppe=stock("不動產、廠房及設備"),
        ar=related(stock("應收帳款淨額", "應收帳款"), "應收帳款－關係人淨額"),
        inventory=PublicData._pick(bs, ("存貨", "存貨淨額")),
        ap=related(stock("應付帳款", "應付帳款淨額"), "應付帳款－關係人"),
        debt=sum(debt) if debt else None,
        capex=-cash("取得不動產、廠房及設備"), depreciation=cash("折舊費用"),
        dividends=-div if div is not None else None,
        cfo=cash("營業活動之淨現金流入（流出）"), cfi=cash("投資活動之淨現金流入（流出）"),
        cff=cash("籌資活動之淨現金流入（流出）"), fx=fx,
        cash_start=checked(PublicData._pick(cf, ("期初現金及約當現金餘額",)) if q == 4 else
                           PublicData._pick(cf, ("期末現金及約當現金餘額",), 1), "期初現金"),
        cash_end=checked(PublicData._pick(cf, ("期末現金及約當現金餘額",)), "期末現金"),
        sources=sources, notes=notes)
    return data


def us_annual(ticker, raw=None, *, expected_hash=None):
    """同一 accession 的最新 10-K，避開跨年比較欄、重複季度與非美元科目。"""
    cik = US_CUSTOMERS[ticker]["cik"]
    url = SEC_FACTS_URL.format(cik=cik)
    if raw is None:
        raw, _ = CachedHttp().fetch(url)
    digest = hashlib.sha256(raw).hexdigest()
    if expected_hash and digest != expected_hash:
        raise Missing("原件與此次下載不符")
    doc = json.loads(raw)
    if str(doc.get("cik")).zfill(10) != cik:
        raise Missing("SEC 公司識別碼不符")
    gaap = doc["facts"]["us-gaap"]

    def facts(tag):
        return gaap.get(tag, {}).get("units", {}).get("USD", [])

    reports = [(x["end"], x["filed"], x["accn"]) for x in facts("Assets")
               if x.get("form") == "10-K" and x.get("fp") == "FY" and x.get("accn")]
    if not reports:
        raise Missing("缺 SEC 年報")
    end, filed, accn = max(reports)
    if dt.date.fromisoformat(filed) < dt.date.fromisoformat(end):
        raise Missing("年報申報日早於期末")
    if any(x.get("form") == "10-K/A" and x.get("end") == end and x.get("filed", "") >= filed
           for tag in gaap for x in facts(tag)):
        raise Missing("最新年報有更正，須核對版本")
    starts = {x["start"] for x in facts("NetCashProvidedByUsedInOperatingActivities")
              if x.get("accn") == accn and x["end"] == end and x.get("start")
              and 350 <= (dt.date.fromisoformat(end)-dt.date.fromisoformat(x["start"])).days <= 380}
    if len(starts) != 1:
        raise Missing("缺唯一年度起點")
    start = starts.pop()
    prior = (dt.date.fromisoformat(start)-dt.timedelta(days=1)).isoformat()
    tags, notes = [], []

    def get(*names, duration=False, at=end, optional=False):
        for name in names:
            values = {x["val"] for x in facts(name) if x.get("accn") == accn and x.get("end") == at
                      and x.get("filed") == filed and x.get("form") == "10-K"
                      and x.get("start") == (start if duration else None)}
            if len(values) > 1:
                raise Missing(f"同版科目衝突 {name}")
            if values:
                tags.append(name)
                return checked(values.pop(), name) / 1e6
        if not optional:
            raise Missing(f"年報缺 {names[0]}")

    def flow(*names, optional=False):
        return get(*names, duration=True, optional=optional)

    assets = get("Assets")
    equity = get("StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest", "StockholdersEquity")
    liabilities = get("Liabilities", optional=True)
    if liabilities is None:
        liabilities = get("LiabilitiesAndStockholdersEquity") - equity
        notes.append("負債由申報的負債及權益總額扣除權益推導，未獨立核實負債合計。")
    net = flow("ProfitLoss", "NetIncomeLoss")
    tax = flow("IncomeTaxExpenseBenefit")
    pretax = flow("IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
                  optional=True)
    if pretax is None:
        pretax = net + tax
        notes.append("稅前損益由淨利加所得稅推導。")
    if abs(pretax - tax - net) > 1:
        notes.append("稅前損益與淨利間含其他調整，預測採兩者差額的綜合負擔率。")
    cash_tag = "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents"
    debt = get("LongTermDebt", "LongTermDebtNoncurrent", optional=True)
    notes.append("年報現金流含受限現金，預測將受限部分維持不變。借款採申報長期債務口徑。")
    return dict(
        code=ticker, period=end, basis="10-K 全年", unit="百萬美元",
        revenue=flow(*_REV_TAGS), cost=flow(*_COGS_TAGS), operating=flow("OperatingIncomeLoss"),
        pretax=pretax, net=net, assets=assets, equity=equity, liabilities=liabilities,
        cash=get("CashAndCashEquivalentsAtCarryingValue"), ar=get("AccountsReceivableNetCurrent"),
        ap=get("AccountsPayableCurrent", "AccountsPayableTradeCurrent"),
        inventory=get("InventoryNet", optional=True), debt=debt,
        ppe=get("PropertyPlantAndEquipmentNet",
                "PropertyPlantAndEquipmentAndFinanceLeaseRightOfUseAssetAfterAccumulatedDepreciationAndAmortization"),
        depreciation=flow("Depreciation"), capex=flow(*_CAPEX_TAGS),
        dividends=flow("PaymentsOfDividends", "PaymentsOfDividendsCommonStock", optional=True),
        cfo=flow("NetCashProvidedByUsedInOperatingActivities"),
        cfi=flow("NetCashProvidedByUsedInInvestingActivities"),
        cff=flow("NetCashProvidedByUsedInFinancingActivities"),
        fx=flow("EffectOfExchangeRateOnCashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents",
                "EffectOfExchangeRateOnCashCashEquivalentsRestrictedCashAndRestrictedCashEquivalentsIncludingDisposalGroupAndDiscontinuedOperations",
                optional=True),
        cash_start=get(cash_tag, at=prior), cash_end=get(cash_tag), notes=notes,
        sources=[dict(url=url, sha256=digest, accession=accn, filed=filed, start=start, end=end, tags=tags)])
