"""以 SEC 申報明細的單一業務軸重建單季。排除地區、產品交叉維度。"""
from __future__ import annotations

import datetime as dt
import json
import math
import re
import xml.etree.ElementTree as ET

AXIS = "StatementBusinessSegmentsAxis"
CONTRACT = "RevenueFromContractWithCustomerExcludingAssessedTax"
OTHER = "RevenueNotFromContractWithCustomer"
LABELS = {
    "GOOGL": {"GoogleServicesMember": "Google Services", "GoogleCloudMember": "Google Cloud",
              "AllOtherSegmentsMember": "Other Bets"},
    "AVGO": {"SemiconductorSolutionsMember": "Semiconductor Solutions",
             "InfrastructureSoftwareMember": "Infrastructure Software"},
}


def extract(raw, cik, form, end):
    if b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper():
        raise ValueError("不接受外部實體")
    tree = ET.fromstring(raw)
    for field, expected in (("EntityCentralIndexKey", cik), ("DocumentType", form), ("DocumentPeriodEndDate", end)):
        if tree.findtext("{*}"+field) != expected:
            raise ValueError("SEC 表頭不符 " + field)
    usd = {x.get("id") for x in tree.findall("{*}unit") if x.findtext("{*}measure") == "iso4217:USD"}
    contexts = {}
    for ctx in tree.findall("{*}context"):
        if ctx.findtext(".//{*}identifier") != cik or ctx.find(".//{*}typedMember") is not None:
            continue
        dims = ctx.findall(".//{*}explicitMember")
        if len(dims) > 1 or dims and dims[0].get("dimension", "").split(":")[-1] != AXIS:
            continue
        start = ctx.findtext(".//{*}startDate")
        if start:
            contexts[ctx.get("id")] = (start, ctx.findtext(".//{*}endDate"), dims[0].text.split(":")[-1] if dims else "")
    facts = {}
    for el in tree:
        context = contexts.get(el.get("contextRef"))
        if not context or el.get("unitRef") not in usd:
            continue
        start, stop, member = context
        tag = el.tag.split("}")[-1]
        if tag != CONTRACT and not (tag == OTHER and not member):
            continue
        if not member and tag != OTHER:
            continue
        value = float(el.text)/1e6
        group = facts.setdefault((start, stop), {})
        if not math.isfinite(value) or group.setdefault(member or OTHER, value) != value:
            raise ValueError("同一期間的部門金額衝突")
    return facts


def _quarter(facts, end, nine=None):
    def days(span):
        return (dt.date.fromisoformat(span[1])-dt.date.fromisoformat(span[0])).days
    target = dt.date.fromisoformat(end)
    annual = nine is not None
    def select(offset):
        matches = [(s, row) for s, row in facts.items()
                   if abs((target-dt.date.fromisoformat(s[1])).days - 365*offset) <= 7
                   and (350 <= days(s) <= 380 if annual else 78 <= days(s) <= 102)]
        if len(matches) != 1:
            raise ValueError("無唯一可用的部門期間")
        span, row = matches[0]
        if not offset and span[1] != end:
            raise ValueError("期末不符")
        if not annual:
            return row
        bases = [v for s, v in nine.items() if s[0] == span[0] and 260 <= days(s) <= 285
                 and 80 <= days(span)-days(s) <= 103]
        if len(bases) != 1 or row.keys() != bases[0].keys():
            raise ValueError("年報與前三季起點或部門不一致")
        return {key: v-bases[0][key] for key, v in row.items()}
    return select(0), select(1)


def rows(ticker, current, filing, facts, nine=None):
    end, total = current["latest_end_date"], current["rev_q_usd_m"]
    if not total or total <= 0 or (filing["form"] == "10-K") != (nine is not None):
        raise ValueError("缺單季主表或前三季")
    values, prior = _quarter(facts, end, nine)
    names = LABELS[ticker]
    if set(values)-{OTHER} != set(names) or abs(sum(values.values())-total) > 0.01:
        raise ValueError("部門與其他調節項無法勾稽主表")
    result = []
    for k, name in names.items():
        v, base = values[k], prior.get(k)
        result.append(dict(ticker=ticker, end_date=end, segment=name, axis=AXIS, rev_q=round(v, 2),
                           rev_yoy_pct=round((v/base-1)*100, 1) if base and base > 0 else None,
                           rev_share_pct=round(v/total*100, 1), form=filing["form"],
                           filed=filing["filed"], src=filing["src"]))
    if OTHER in values:
        result.append(dict(ticker=ticker, end_date=end, segment="Non-contract revenue", axis=OTHER,
                           rev_q=round(values[OTHER], 2), rev_yoy_pct=None,
                           rev_share_pct=round(values[OTHER]/total*100, 1), form=filing["form"],
                           filed=filing["filed"], src=filing["src"]))
    return result


def download(http, ticker, cik, current):
    data = json.loads(http.fetch(f"https://data.sec.gov/submissions/CIK{cik}.json", ttl=0)[0])
    if str(data["cik"]).zfill(10) != cik:
        raise ValueError("申報清單與公司不符")
    recent = data["filings"]["recent"]
    filings = []
    for i, form in enumerate(recent["form"]):
        if form not in ("10-Q", "10-K", "10-Q/A", "10-K/A"):
            continue
        filings.append(dict(form=form, end=recent["reportDate"][i], filed=recent["filingDate"][i],
                            accn=recent["accessionNumber"][i], doc=recent["primaryDocument"][i]))
    def at(end):
        f = max((r for r in filings if r["end"] == end), key=lambda r:(r["filed"],r["accn"]))
        if f["form"].endswith("/A"):
            raise ValueError("有更正申報需先核對")
        if not re.fullmatch(r"[\w-]+\.htm", f["doc"]) or not re.fullmatch(r"\d{10}-\d{2}-\d{6}", f["accn"]):
            raise ValueError("申報路徑異常")
        f["src"] = (f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{f['accn'].replace('-', '')}/"
                    f"{f['doc'][:-4]}_htm.xml")
        return f, extract(http.fetch(f["src"], ttl=None)[0], cik, f["form"], end)
    end = current["latest_end_date"]
    f, facts = at(end)
    nine = None
    if f["form"] == "10-K":
        prev = max(r["end"] for r in filings if r["end"] < end and r["form"].startswith("10-Q"))
        if not 80 <= (dt.date.fromisoformat(end)-dt.date.fromisoformat(prev)).days <= 103:
            raise ValueError("缺年報之前的第三季")
        q3, nine = at(prev)
        if q3["filed"] > f["filed"]:
            raise ValueError("前三季版本晚於年報")
        f["src"] += " - " + q3["src"]
    return rows(ticker, current, f, facts, nine)
