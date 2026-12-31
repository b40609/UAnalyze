"""公開資訊觀測站 t203sb02 整季 iXBRL。只讀取封存檔內的 XML 數值，不解壓到磁碟。"""
from __future__ import annotations

import argparse
import calendar
from collections import Counter
import datetime as dt
from functools import lru_cache
import hashlib
import io
import json
import re
import xml.etree.ElementTree as ET
import zipfile

from public_data import CACHE_DIR, PublicHttp
from .snapshot_provenance import atomic_write_json
from .statement_inputs import Missing

ROOT = CACHE_DIR / "tifrs"
INDEX = "https://mopsov.twse.com.tw/mops/web/t203sb02"
BS = "1100 1170 1180 130X 1600 1755 1760 1XXX 2100 2110 2170 2180 2320 2530 2540 2XXX 3XXX E00100 E00200 E00210 E00212 E00220 E00230 E00240".split()
FLOW = "4000 5000 6900 7900 8200 A20100 A20200 AAAA B02700 BBBB C04500 CCCC DDDD EEEE".split()
FIELDS = set(BS + FLOW)

# 相同的數字代碼在各產業表別意義不同，保留該表的原始代碼。
# 左邊是期末存量，右邊是年初至今流量。
INDUSTRY = {
    "basi": ({"13500", "23500", "12000", "22500"}, {"49010", "61001"}),
    "fh": ({"13500", "23500"}, {"49600", "61000"}),
    "bd": ({"112000", "211100"}, {"401000", "902001"}),
    "ins": ({"14110", "24101"}, {"61100", "41500", "62000"}),
    "mim": ({"1200", "2110"}, {"6100"}),
    "ci": (set(), {"4300"}),
}


def url(period):
    if not re.fullmatch(r"20\d{2}Q[1-4]", period):
        raise Missing("需指定西元年及季別")
    return ("https://mopsov.twse.com.tw/server-java/FileDownLoad?step=9&functionName=show_file2"
            f"&fileName=tifrs-{period}.zip&filePath=/ifrs/{period[:4]}/")


def period_end(period):
    y, m = int(period[:4]), int(period[-1])*3
    return dt.date(y, m, calendar.monthrange(y, m)[1]).isoformat()


TOTALS = {"Assets":"1XXX", "Liabilities":"2XXX", "Equity":"3XXX", "Revenue":"4000",
          "ProfitLoss":"8200", "CashAndCashEquivalents":"1100",
          "PropertyPlantAndEquipment":"1600"}


def parse(raw, code, period, kind="ci"):
    if len(raw) > 32*1024*1024 or b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper():
        raise Missing("文件格式異常")
    root = ET.fromstring(raw)
    units = {u.get("id") for u in root.iterfind(".//{*}unit")
             if u.findtext("{*}measure", "").strip() == "iso4217:TWD"}
    y = int(period[:4])
    end = period_end(period)
    ends = {end:"current", str(y-1)+end[4:]:"prior"}
    contexts = {}
    for c in root.iterfind(".//{*}context"):
        if c.find(".//{*}identifier") is None or c.findtext(".//{*}identifier").strip() != code:
            continue
        if c.find(".//{*}scenario") is not None or c.find(".//{*}segment") is not None:
            continue
        instant = c.findtext(".//{*}instant")
        date = instant or c.findtext(".//{*}endDate")
        if date not in ends:
            continue
        if not instant and c.findtext(".//{*}startDate") != date[:4]+"-01-01":
            continue
        contexts[c.get("id")] = (ends[date], bool(instant))
    out = {"current":{}, "prior":{}}
    stocks, flows = INDUSTRY.get(kind, (set(), set()))
    for tr in root.iterfind(".//{*}tr"):
        if not len(tr):
            continue
        key = (tr[0].text or "").strip()
        special = key in stocks or key in flows
        if not special and kind != "ci" and not key.startswith(("A","B","C","D","E")):
            first = tr.find(".//{*}nonFraction")
            if first is None:
                continue
            key = TOTALS.get(first.get("name", "").split(":")[-1])
        if not special and key not in FIELDS:
            continue
        for fact in tr.iterfind(".//{*}nonFraction"):
            ctx = contexts.get(fact.get("contextRef"))
            if not ctx or ctx[1] != (key in BS or key in stocks) or fact.get("unitRef") not in units:
                continue
            if fact.get("{http://www.w3.org/2001/XMLSchema-instance}nil") in ("true", "1"):
                continue
            value = (fact.text or "").replace(",", "").strip()
            if not re.fullmatch(r"\d+(\.\d+)?", value) or fact.get("sign") not in (None, "-"):
                raise Missing("金額格式異常 " + key)
            scale = int(fact.get("scale", "0"))
            if not 0 <= scale <= 9:
                raise Missing("金額單位異常")
            amt = float(value)*10**(scale-3)*(-1 if fact.get("sign") == "-" else 1)
            row = out[ctx[0]]
            if row.setdefault(key, amt) != amt:
                raise Missing("同一科目值不一致 " + key)
    if not out["current"]:
        raise Missing("無同代號、同期新台幣資料")
    return out


def unpack(period, *, live=False, http=None, root=ROOT):
    http = http or PublicHttp()
    src = url(period)
    path = http._cache_file(src, None)
    if live:
        if period_end(period) > dt.date.today().isoformat():
            raise Missing("財報期末尚未到達")
        page, _ = http.fetch(INDEX, store_cache=False)
        if src.removeprefix("https://mopsov.twse.com.tw").encode() not in page:
            raise Missing("官方索引未列出指定季別")
        data, meta = http.fetch(src, store_cache=False)
    else:
        data = path.read_bytes()
        meta = json.loads(path.with_suffix(".json").read_text("utf8"))
    digest = hashlib.sha256(data).hexdigest()
    if meta.get("url") != src or meta.get("sha256", digest) != digest:
        raise Missing("整批原件來源或雜湊有誤")
    meta["sha256"] = digest
    result = dict(period=period, source=meta, companies={}, errors={})
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        items = {}
        for item in archive.infolist():
            match = re.fullmatch(r"tifrs-fr[012]-m([12])-([a-z]+)-(cr|ir)-(\d{4})-"+period+r"\.html", item.filename)
            if not match:
                continue
            market, kind, group, code = match.groups()
            if code in items and items[code][0] == market:
                raise Missing("同一市場有多版文件 " + code)
            if code not in items or market < items[code][0]:
                items[code] = market, kind, group, item
        for code, (_, kind, group, item) in items.items():
            try:
                if item.file_size > 32*1024*1024:
                    raise Missing("文件過大")
                row = parse(archive.read(item), code, period, kind)
                result["companies"][code] = dict(row, kind=kind, group=group, file=item.filename)
            except (ET.ParseError, ValueError) as exc:
                result["errors"][code] = str(exc)
    if not result["companies"]:
        raise Missing("無可用公司原件")
    if live:
        if root.joinpath(f"{period}.json").is_file():
            old = index(period, root)
            if old["companies"].keys() - result["companies"].keys():
                raise Missing("整季檔缺少既有公司，保留舊版")
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists() or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            path.with_suffix(".part").write_bytes(data)
            path.with_suffix(".part").replace(path)
        atomic_write_json(path.with_suffix(".json"), meta)
    atomic_write_json(root / f"{period}.json", result)
    return len(result["companies"]), Counter(result["errors"].values())

# 櫃買中心證櫃監字第 11500055441 號，2026-09-03 換股。另核對比較欄及期初現金。
PREDECESSORS = {("3718", "2026Q3"): "5371"}


@lru_cache(maxsize=4)
def _read(path, stamp):
    return json.loads(path.read_text("utf8"))


def index(period, root=ROOT):
    url(period)
    path = root / f"{period}.json"
    if not path.is_file():
        return None
    table = _read(path, path.stat().st_mtime_ns)
    if table["period"] != period or table["source"]["url"] != url(period):
        raise Missing("原件期別不符")
    return table


def prior_period(period):
    return str(int(period[:4])-1)+"Q4"


def _checked_cash(row):
    # 空白的投資、籌資或匯率列僅在該份原件的期初、期末與增減總額相符時視為無發生。
    if not {"AAAA","EEEE","E00100","E00200"} <= row.keys():
        raise Missing("現金流量表總額不全")
    if (row["E00200"]-row["E00100"] != row["EEEE"]
            or sum(row.get(k, 0) for k in ("AAAA","BBBB","CCCC","DDDD")) != row["EEEE"]):
        raise Missing("現金流量表各項不符")


def _pick(rows, key, optional=False):
    parts = [r.get(key) for r in rows]
    if None in parts:
        if optional:
            return None
        raise Missing("原件缺必要科目 " + key)
    return sum(x if i != 2 else -x for i, x in enumerate(parts))


def normalized(code, period, *, root=ROOT, summary=None):
    current = index(period, root)
    if not current or code not in current["companies"]:
        return None
    here = current["companies"][code]
    if here["kind"] != "ci":
        raise Missing("金融或異業綜合報表不套用一般業模型")
    notes, sources = [], []

    def source(table, entry):
        info = table["source"]
        sources.append(dict(url=info["url"], file=entry["file"], sha256=info["sha256"],
                            fetched_at=info["fetched_at"]))

    source(current, here)
    b = here["current"]
    rows = [b]
    full = None
    if not period.endswith("Q4"):
        annual = index(prior_period(period), root)
        old = PREDECESSORS.get((code, period), code)
        if not annual or old not in annual["companies"]:
            return None
        full = annual["companies"][old]
        source(annual, full)
        if full["kind"] != here["kind"] or full["group"] != here["group"]:
            raise Missing("原件產業或合併範圍改變，需核對")
        prior, fy = here["prior"], full["current"]
        if b["E00100"] != fy["E00200"] or fy["E00100"] != prior["E00100"]:
            raise Missing("前期財報重列或現金期初未銜接")
        if old != code:
            before = index(str(int(period[:4])-1)+period[4:], root)
            if not before or old not in before["companies"]:
                raise Missing("換股前同期原件尚未核對")
            previous = before["companies"][old]
            if any(k not in prior or prior[k] != previous["current"].get(k)
                   for k in ("4000", "8200", "1XXX", "AAAA", "E00200")):
                raise Missing("換股前比較欄未銜接")
            notes.append(f"依櫃買中心 11500055441 號公告，前期採 {old} 原件，已核對同期比較欄及期初現金。")
            source(before, previous)
        rows.extend((fy, prior))
    if summary is not None:
        verify_company(summary, here, full)
    for row in rows:
        _checked_cash(row)
    if any(k not in row for row in rows for k in ("BBBB","CCCC","DDDD")):
        notes.append("投資、籌資或匯率有未列項，已逐期核對現金增減與期初期末，未列項合計影響為零。")

    def flow(key):
        return _pick(rows, key)

    def subtotal(key):
        return _pick([{key:r.get(key, 0)} for r in rows], key)

    def amount(key):
        return _pick([b], key)

    debt = [b[k] for k in ("2100","2110","2320","2530","2540") if k in b]
    def summed(*keys):
        values = [b[k] for k in keys if k in b]
        return sum(values) if values else None

    if not all(k in b for k in ("1170","2170")):
        notes.append("未分列的交易應收或應付保留在其餘資產負債，不對該項估計週轉變動。")
    start = b["E00100"] if len(rows) == 1 else rows[2]["E00200"]
    adjustment = amount("E00200") - amount("1100")
    if adjustment:
        if b.get("E00210") != b["1100"] or sum(b.get(k,0) for k in ("E00212","E00220","E00230","E00240")) != adjustment:
            raise Missing("現金口徑差額無明細可核對")
        notes.append("已核對現金流量表附列組成差額，以資產負債表現金作預測起點。")
    div = _pick(rows, "C04500", optional=True)
    if div is None:
        notes.append("現金股利未完整分列，未推算歷史值。")
    return dict(code=code, period=period, basis="全年" if len(rows)==1 else "近四季", unit="新台幣仟元",
                revenue=flow("4000"), cost=flow("5000"), operating=flow("6900"),
                pretax=flow("7900"), net=flow("8200"), assets=amount("1XXX"),
                equity=amount("3XXX"), liabilities=amount("2XXX"), cash=amount("1100"),
                ppe=amount("1600"), ar=summed("1170","1180"), inventory=b.get("130X"),
                ap=summed("2170","2180"), debt=sum(debt) if debt else None,
                capex=-flow("B02700"), depreciation=flow("A20100"),
                dividends=-div if div is not None else None,
                cfo=flow("AAAA"), cfi=subtotal("BBBB"), cff=subtotal("CCCC"),
                fx=subtotal("DDDD") if any("DDDD" in r for r in rows) else None,
                cash_start=start, cash_end=amount("E00200"), cash_components=adjustment,
                cash_details={k:b[k] for k in ("E00210","E00212","E00220","E00230","E00240") if k in b},
                notes=notes, sources=sources)

def verify_company(summary, current, annual=None):
    if not current:
        raise Missing("當期原件缺件")
    rows = [current["current"]]
    if not summary["date"].endswith("Q4"):
        if not annual:
            raise Missing("前期年報缺件")
        rows.extend((annual["current"], current["prior"]))
    for r in rows:
        if "8200" not in r or any(k not in r for k in ("1XXX","2XXX","3XXX")):
            raise Missing("綜合損益或資產負債合計不全")
        if r["1XXX"] != r["2XXX"] + r["3XXX"]:
            raise Missing("資產負債不符")
        _checked_cash(r)
    for name, field in (("total_assets","1XXX"),("total_liab","2XXX"),("equity_total","3XXX"),
                        ("revenue_ytd","4000"),("cogs_ytd","5000")):
        if summary.get(name) is not None and field in rows[0] and rows[0][field] != summary[name]:
            raise Missing("公開彙總表與原件不符 " + name)


def coverage(store, *, tax_pct=None):
    """逐家核對原件覆蓋。預測與原件各計一次，輸出只含狀態，不排序公司表現。"""
    from . import statements
    period = store.latest_date("fin_market")
    current = index(period)
    annual = None if period.endswith("Q4") else index(prior_period(period))
    if not current or (not period.endswith("Q4") and not annual):
        raise Missing("缺整季索引，請先執行 --live 或 --rebuild")
    companies = {}
    issues = Counter()
    for code in sorted(store.names()):
        if not re.fullmatch(r"[0-9]{4}", code):
            continue
        rows = store.series("fin_market", code, 1)
        if not rows or rows[0]["date"] != period:
            continue
        first = current["companies"].get(code)
        old_code = PREDECESSORS.get((code, period), code)
        previous = annual["companies"].get(old_code) if annual else None
        detail = dict(filing=first and first["file"], annual=previous and previous["file"],
                      verified=False, forecast=False, sensitivity=False, supplemental=False)
        companies[code] = detail
        try:
            verify_company(rows[0], first, previous)
            if old_code != code:
                normalized(code, period)
            detail["verified"] = True
        except Missing as exc:
            detail["reason"] = str(exc)
            issues[str(exc)] += 1
            continue
        result = statements.report(statements.for_tw, store, code, standard_only=True)
        detail["forecast"] = result["ok"]
        if not result["ok"]:
            detail["reason"] = result["reason"]
            if tax_pct is not None:
                sensitivity = statements.report(statements.for_tw, store, code, standard_only=True, tax_pct=tax_pct)
                detail["sensitivity"] = sensitivity["ok"]
            if not detail["sensitivity"]:
                extra = statements.report(statements.for_tw, store, code)
                if extra["ok"] and extra.get("model"):
                    detail.update(supplemental=True, model=extra["model"], tax_pct=extra["assumptions"]["tax_pct"])
                else:
                    detail["reason"] = extra.get("reason", result["reason"])
                    issues[detail["reason"].split("，差額")[0]] += 1
    archives = [i for i in (current, annual) if i]
    if any(p == period for _, p in PREDECESSORS):
        before = index(str(int(period[:4])-1)+period[4:])
        if before:
            archives.append(before)
    counted = {k:sum(r[k] for r in companies.values()) for k in ("verified","forecast","sensitivity","supplemental")}
    return dict(period=period, count=len(companies), **counted, sensitivity_tax_pct=tax_pct,
                models=Counter(r["model"] for r in companies.values() if r["supplemental"]),
                unresolved=issues, sources=[i["source"] for i in archives],
                companies=companies, disclaimer=statements.DISCLAIMER)


def main(argv=None):
    from .store import Store
    ap = argparse.ArgumentParser(description=__doc__)
    group = ap.add_mutually_exclusive_group()
    group.add_argument("--live", action="store_true", help="由公開資訊觀測站下載整季原件及前期年報")
    group.add_argument("--rebuild", action="store_true", help="離線重建整季數值索引")
    ap.add_argument("--code", help="檢視指定公司的歷史科目與原件出處")
    ap.add_argument("--tax-pct", type=float, help="另驗指定稅率百分比的敏感度，不改預設")
    ap.add_argument("--json", action="store_true", help="列出逐家公司覆蓋狀態")
    args = ap.parse_args(argv)
    if args.tax_pct is not None and not 0 <= args.tax_pct <= 100:
        ap.error("稅率應在 0 至 100 之間")
    st = Store(readonly=True)
    try:
        period = st.latest_date("fin_market")
        if args.live or args.rebuild:
            http = PublicHttp()
            targets = [period]
            if not period.endswith("Q4"):
                targets.append(prior_period(period))
            if any(p == period for _, p in PREDECESSORS):
                targets.append(str(int(period[:4])-1)+period[4:])
            for p in targets:
                unpack(p, live=args.live, http=http)
        if args.code:
            from .statements import DISCLAIMER
            table = index(period)
            if not table or args.code not in table["companies"]:
                ap.error("缺當期原件")
            result = dict(code=args.code, period=period, unit="新台幣仟元", source=table["source"],
                          **table["companies"][args.code], disclaimer=DISCLAIMER)
        else:
            result = coverage(st, tax_pct=args.tax_pct)
            if not args.json:
                result.pop("companies")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return int(not args.code and (not result["count"] or result["verified"] != result["count"]))
    finally:
        st.db.close()


if __name__ == "__main__":
    raise SystemExit(main())
