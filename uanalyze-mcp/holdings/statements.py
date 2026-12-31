"""台美股三表聯動。分列近四季、廣義資產與當期年化情境，不回寫評分。"""
from __future__ import annotations

import argparse
import json
import math

from . import statement_inputs as inputs
from .source_tier import assert_no_private_leak
from .store import Store
from .quality_gate import _is_financial_model


def _equal(a, b, label, *, tolerance=1e-6):
    if not math.isfinite(a-b) or abs(a-b) > tolerance:
        raise inputs.Missing(f"{label}不符，差額 {a-b:,.6f}")


def check_year(previous, row):
    """從三表各自重算，不能靠補現金或補負債達成平衡。"""
    i, b, c = row["income"], row["balance"], row["cash_flow"]
    b = dict(b, ar=b["ar"] or 0, ap=b["ap"] or 0)
    previous = dict(previous, ar=previous["ar"] or 0, ap=previous["ap"] or 0)
    checks = {
        "gross": (i["gross"], i["revenue"] - i["cost"]),
        "operating": (i["operating"], i["gross"] - i["opex"]),
        "pretax": (i["pretax"], i["operating"] + i["nonop"]),
        "net": (i["net"], i["pretax"] - i["tax"]),
        "fcf": (c["fcf"], c["cfo"] - c["capex"]),
        "funding_gap": (row["funding_gap"], max(0., -b["cash"])),
        "liability_total": (b["liabilities"], b["ap"] + (b["debt"] or 0) + b["other_liabilities"]),
        "working_capital": (c["wc_change"], b["ar"] - previous["ar"]
                            + (b["inventory"] or 0) - (previous["inventory"] or 0)
                            - b["ap"] + previous["ap"]),
        "operating_cash": (c["cfo"], i["net"] + c["depreciation"] - c["wc_change"]),
        "investment": (c["cfi"], -c["capex"]),
        "financing": (c["cff"], c["borrowing"] - c["dividends"]),
        "opening": (c["opening"], previous["cash"]),
        "cash": (b["cash"], c["opening"] + c["cfo"] + c["cfi"] + c["cff"] + c["fx"]),
        "closing": (c["closing"], b["cash"]),
        "ppe": (b["ppe"], previous["ppe"] + c["capex"] - c["depreciation"]),
        "equity": (b["equity"], previous["equity"] + i["net"] - c["dividends"]),
        "liabilities": (b["liabilities"], previous["liabilities"] + b["ap"] - previous["ap"] + c["borrowing"]),
        "assets": (b["assets"], b["cash"] + b["ar"] + (b["inventory"] or 0) + b["ppe"] + b["other_assets"]),
        "balance": (b["assets"], b["liabilities"] + b["equity"]),
    }
    if b["debt"] is not None:
        checks["debt"] = (b["debt"], previous["debt"] + c["borrowing"])
    for k, (actual, expected) in checks.items():
        _equal(actual, expected, k, tolerance=max(1e-6, abs(expected)*1e-12))
    return {k: a-b for k, (a, b) in checks.items()}


def forecast(base, *, years=3, growth=0., margin_shift=0., capex_pct=None,
             payout_pct=None, tax_pct=None, borrowing=0., rate_pct=None):
    assert_no_private_leak(base)
    if not isinstance(years, int) or not 1 <= years <= 5:
        raise inputs.Missing("推演期限需為 1 至 5 年")
    for name in ("revenue", "cost", "operating", "pretax", "net", "cash", "assets", "ar", "ap",
                 "ppe", "liabilities", "equity", "cfo", "cfi", "cff", "cash_start", "cash_end",
                 "depreciation", "capex"):
        if name in ("ar", "ap") and "cash_details" in base and base[name] is None:
            continue
        inputs.checked(base.get(name), name)
    for name in ("inventory", "debt", "dividends", "fx"):
        if base[name] is not None:
            inputs.checked(base[name], name)
    if any((base[k] or 0) < 0 for k in ("assets", "liabilities", "cash", "ar", "ap", "inventory",
                                         "debt", "dividends", "cash_start", "cash_end")):
        raise inputs.Missing("基期餘額或股利方向異常")
    if min(base["cost"], base["revenue"], base["ppe"]) <= 0 or min(base["depreciation"], base["capex"]) < 0:
        raise inputs.Missing("成本、收入、固定資產或資本支出基期無效")
    _equal(base["assets"], base["liabilities"] + base["equity"], "基期資產負債")
    _equal(base["cash_end"] - base["cash_start"],
           base["cfo"] + base["cfi"] + base["cff"] + (base["fx"] or 0), "基期現金變動",
           tolerance=1 if base["unit"] == "新台幣仟元" else 0.001)
    restricted = base["cash_end"] - base["cash"]
    if base["unit"] == "新台幣仟元" and restricted:
        parts = base.get("cash_details", {})
        if parts.get("E00210") != base["cash"] or sum(parts.values()) != base["cash_end"]:
            raise inputs.Missing("現金流期末與資產負債表現金口徑不符")
    elif restricted < 0:
        raise inputs.Missing("現金流期末與資產負債表現金口徑不符")
    notes = list(base["notes"])
    if base["fx"] is None:
        notes.append("未列匯率項，僅在三類現金流可勾稽時採用。")
    if base["inventory"] is None:
        notes.append("存貨未獨立列示，併入其他資產並固定，未推算存貨週轉。")
    if base["debt"] is None:
        notes.append("無可分列借款，併入其他負債並維持不變。")
    if borrowing and (base["debt"] is None or rate_pct is None):
        raise inputs.Missing("債務變動須有期初借款與明確利率")
    if tax_pct is None:
        if base["pretax"] <= 0:
            raise inputs.Missing("非正稅前基期需指定稅率")
        tax_pct = 100 * (1 - base["net"]/base["pretax"])
        if tax_pct < 0:
            tax_pct = 0.
            notes.append("基期為淨稅益，未延續稅益，情境稅率採零。")
    if payout_pct is None:
        if base["dividends"] is None or base["net"] <= 0:
            payout_pct = 0.
            notes.append("無可沿用配息率，假設未來不分配現金股利。")
        else:
            payout_pct = 100 * base["dividends"]/base["net"]
    rev = base["revenue"]
    if capex_pct is None:
        capex_pct = 100 * base["capex"]/rev
    assumptions = dict(growth=growth, margin_shift=margin_shift, capex_pct=capex_pct,
                       payout_pct=payout_pct, tax_pct=tax_pct, borrowing=borrowing, rate_pct=rate_pct)
    for k, v in assumptions.items():
        if k != "rate_pct" or v is not None:
            inputs.checked(v, k)
    if not (-100 < growth <= 1000 and 0 <= tax_pct <= 100 and capex_pct >= 0
            and payout_pct >= 0 and 0 <= (rate_pct or 0) <= 100):
        raise inputs.Missing("無效的增長率、稅率、利率、資本支出或配息率")
    cost_ratio = base["cost"]/rev - margin_shift/100
    if cost_ratio < 0:
        raise inputs.Missing("毛利率不可超過 100%")
    opex_ratio = (rev - base["cost"] - base["operating"] - base["depreciation"])/rev
    dep_rate = base["depreciation"]/base["ppe"]
    other_assets = base["assets"] - base["cash"] - (base["ar"] or 0) - (base["inventory"] or 0) - base["ppe"]
    other_liab = base["liabilities"] - (base["ap"] or 0) - (base["debt"] or 0)
    if min(other_assets, other_liab) < 0 or dep_rate > 1:
        raise inputs.Missing("基期科目可能重複或折舊率異常")
    assumptions.update(depreciation_pct=dep_rate*100, gross_margin_pct=(1-cost_ratio)*100,
                       opex_ex_dep_pct=opex_ratio*100, receivable_days=None if base["ar"] is None else 365*base["ar"]/rev,
                       inventory_days=None if base["inventory"] is None else 365*base["inventory"]/base["cost"],
                       payable_days=None if base["ap"] is None else 365*base["ap"]/base["cost"])
    previous = base
    projections = []
    for year in range(1, years+1):
        sales = rev * (1+growth/100)**year
        depreciation = previous["ppe"] * dep_rate
        cost, opex = sales*cost_ratio, sales*opex_ratio + depreciation
        operating = sales - cost - opex
        nonop = base["pretax"] - base["operating"] - (year-0.5)*borrowing*(rate_pct or 0)/100
        pretax = operating + nonop
        tax = max(0, pretax)*tax_pct/100
        net = pretax - tax
        ar = None if base["ar"] is None else base["ar"] * sales/rev
        inv = None if base["inventory"] is None else base["inventory"] * cost/base["cost"]
        ap = None if base["ap"] is None else base["ap"] * cost/base["cost"]
        wc = ((ar or 0) - (previous["ar"] or 0) + (inv or 0) - (previous["inventory"] or 0)
              - (ap or 0) + (previous["ap"] or 0))
        capex = sales * capex_pct/100
        ppe = previous["ppe"] + capex - depreciation
        dividends = max(0, net)*payout_pct/100
        debt = None if previous["debt"] is None else previous["debt"] + borrowing
        if debt is not None and debt < 0:
            raise inputs.Missing("累計償還金額超過期初借款")
        cfo, cfi, cff = net + depreciation - wc, -capex, borrowing - dividends
        closing = previous["cash"] + cfo + cfi + cff
        assets = closing + (ar or 0) + (inv or 0) + ppe + other_assets
        liabilities = (ap or 0) + (debt or 0) + other_liab
        equity = previous["equity"] + net - dividends
        row = dict(year=year,
                   income=dict(revenue=sales, cost=cost, gross=sales-cost, opex=opex, operating=operating,
                               nonop=nonop, pretax=pretax, tax=tax, net=net),
                   balance=dict(cash=closing, ar=ar, inventory=inv, ppe=ppe, other_assets=other_assets,
                                assets=assets, ap=ap, debt=debt, other_liabilities=other_liab,
                                liabilities=liabilities, equity=equity),
                   cash_flow=dict(opening=previous["cash"], depreciation=depreciation, wc_change=wc,
                                  cfo=cfo, capex=capex, cfi=cfi, borrowing=borrowing, dividends=dividends,
                                  cff=cff, fx=0., closing=closing, fcf=cfo-capex),
                   funding_gap=max(0., -closing))
        row["checks"] = check_year(previous, row)
        projections.append(row)
        previous = row["balance"]
        if closing < 0:
            notes.append(f"第 {year} 年出現資金缺口，不假設有新增融資，後續為未融資情境。")
    return dict(ok=True, base=base, assumptions=assumptions, restricted_cash=restricted,
                years=projections, notes=notes)


def for_tw(store, code, *, hydrate=False, standard_only=False, **params):
    rows = store.series("fin_market", code, 1)
    if not rows:
        raise inputs.Missing("查無當期公開財報")
    bs = rows[0]
    if not standard_only and str(store.path) != ":memory:":
        from .statement_scenarios import special
        matched = special(bs, params)
        if matched is not None:
            return matched
    if bs["sector_type"] in ("bank", "fh", "ins", "sec") or _is_financial_model(code, None, None):
        raise inputs.Missing("金融業不套用一般業三表模型")
    from . import tifrs
    base = tifrs.normalized(code, bs["date"], summary=bs)
    if base is None:
        base = inputs.taiwan(code, bs["date"], hydrate=hydrate)
    for field, key in (("assets", "total_assets"), ("liabilities", "total_liab"), ("equity", "equity_total")):
        if bs[key] is not None:
            _equal(bs[key], base[field], f"公開彙總表與原件 {field}", tolerance=1)
    return forecast(base, **params)


TABLES = {
    "income": ("損益表", {"revenue":"營收", "cost":"營業成本", "gross":"毛利", "opex":"營業費用淨額",
                         "operating":"營業利益", "nonop":"業外淨額", "pretax":"稅前損益",
                         "tax":"稅及其他調整", "net":"合併淨利"}),
    "balance": ("資產負債表", {"cash":"期末現金", "ar":"應收帳款", "inventory":"存貨", "ppe":"固定資產淨額",
                              "other_assets":"其餘資產", "assets":"資產總額", "ap":"應付帳款", "debt":"可分列借款",
                              "other_liabilities":"其餘負債", "liabilities":"負債總額", "equity":"權益總額"}),
    "cash_flow": ("現金流量表", {"opening":"期初現金", "depreciation":"折舊", "wc_change":"營運資金增加",
                              "cfo":"營業現金流", "capex":"資本支出", "cfi":"投資現金流", "borrowing":"淨借款",
                              "dividends":"現金股利", "cff":"籌資現金流", "fx":"匯率影響", "closing":"期末現金",
                              "fcf":"自由現金流"}),
}


def render(result):
    if not result.get("ok"):
        return "## 三表預測\n\n" + result["reason"]
    if result.get("model","").startswith("current_"):
        from .statement_scenarios import render_current
        return render_current(result)
    b, a, years = result["base"], result["assumptions"], result["years"]
    def fmt(x):
        return "—" if x is None else f"{x:,.2f}"
    lines = [f"## {b['code']} 三表預測｜基期 {b['period']} {b['basis']}，單位 {b['unit']}",
             f"每年營收成長 {a['growth']:+.2f}%，毛利率 {a['gross_margin_pct']:.2f}%，"
             f"不含折舊的費用淨額占比 {a['opex_ex_dep_pct']:.2f}%，稅及其他調整率 {a['tax_pct']:.2f}%。",
             f"資本支出占營收 {a['capex_pct']:.2f}%，期初固定資產折舊率 {a['depreciation_pct']:.2f}%，"
             f"正淨利配息率 {a['payout_pct']:.2f}%。",
             "應收按基期營收比，存貨與應付按成本比。其他資產負債與原有業外淨額固定，"
             "新增淨借款按年中發生計息。未推估匯率、併購、庫藏股或其他權益調整。",
             "折舊變動統一在營業費用中調整，以免重複計提。各年為基期末往後連續十二個月。負現金代表未融資缺口。"]
    if result.get("receipt"):
        lines.append(f"SEC 下載時間 {result['receipt']['fetched_at']}，SHA256 {result['receipt']['sha256']}。")
    if a["borrowing"]:
        lines.append(f"每年淨借款 {fmt(a['borrowing'])}，利率 {a['rate_pct']:.2f}%。")
    history = dict(b, gross=b["revenue"]-b["cost"], opex=b["revenue"]-b["cost"]-b["operating"],
                   nonop=b["pretax"]-b["operating"], tax=b["pretax"]-b["net"],
                   opening=b["cash_start"], closing=b["cash_end"], fcf=b["cfo"]-b["capex"],
                   other_assets=years[0]["balance"]["other_assets"],
                   other_liabilities=years[0]["balance"]["other_liabilities"])
    if b.get("cash_components"):
        lines.append(f"現金流量表期末與資產負債表的現金差額為 {fmt(b['cash_components'])}，已核對附列組成。")
    elif result["restricted_cash"]:
        lines.append(f"基期現金流期末高於資產負債表現金 {fmt(result['restricted_cash'])}，"
                     "推演將差額視為受限等項目，僅以資產負債表現金起算。")
    for key, (title, fields) in TABLES.items():
        lines += ["", f"### {title}", "| 科目 | 基期 | " + " | ".join(f"第 {r['year']} 年" for r in years) + " |",
                  "| --- | ---: |" + " ---: |"*len(years)]
        for name, label in fields.items():
            lines.append(f"| {label} | {fmt(history.get(name))} | " + " | ".join(fmt(r[key][name]) for r in years) + " |")
    lines += ["", "各年資產負債、損益、現金、固定資產與權益變動勾稽相符。",
              "各年資金缺口依序為 " + "、".join(fmt(r["funding_gap"]) for r in years) + "。"]
    lines.extend("- " + n for n in result["notes"])
    if b["basis"].startswith("10-K"):
        source = b["sources"][0]
        lines.append(f"來源為 SEC 年報 {source['accession']}，申報日 {source['filed']}。")
    elif b["sources"] and "file" in b["sources"][0]:
        lines.append("來源為公開資訊觀測站 t203sb02 整批 iXBRL，" + "、".join(x["file"] for x in b["sources"]) + "。")
    else:
        lines.append("來源為公開資訊觀測站 t164sb03、04、05。")
    text = "\n".join(lines)
    if result.get("model") == "broad_assets":
        text = text.replace("固定資產","廣義長期資產").replace("三表預測｜","三表預測｜廣義資產情境｜")
    return text


DISCLAIMER = "本資料僅供公開財報研究及情境檢驗，假設不代表實際結果，亦不構成投資建議。"


def report(loader, *args, **kwargs):
    try:
        return loader(*args, **kwargs)
    except inputs.Missing as exc:
        return dict(ok=False, reason=str(exc))
    except (OSError, ValueError, TypeError, KeyError, IndexError, ArithmeticError):
        return dict(ok=False, reason="公開原件缺失、格式或資料驗證異常，未產生預測。")


def for_us(ticker, *, live=False, receipt=None, **params):
    if live:
        from .us_supply_chain import sync_us_sec_customers
        store = Store()
        try:
            sync = sync_us_sec_customers(store, tickers=[ticker], live=True, log=lambda *_: None)
        finally:
            store.db.close()
        if sync["errors"] or not sync["synced"].get(ticker):
            raise inputs.Missing("SEC 即時下載失敗，未採用既有快取推演。")
        receipt = sync["receipts"][ticker]
    result = forecast(inputs.us_annual(ticker, expected_hash=receipt and receipt["sha256"]), **params)
    if receipt:
        result["receipt"] = receipt
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--code", help="台股代號")
    group.add_argument("--ticker", type=str.upper, choices=sorted(inputs.US_CUSTOMERS))
    parser.add_argument("--live", action="store_true", help="先即時下載指定美股 SEC 原件")
    parser.add_argument("--hydrate", action="store_true", help="補抓台股缺少的 MOPS 原件")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--standard-only", action="store_true", help="僅套用原一般業模型，停用補充情境")
    parser.add_argument("--years", type=int, default=3)
    parser.add_argument("--growth", type=float, default=0., help="年營收成長率，單位 %%")
    parser.add_argument("--margin-shift", type=float, default=0., help="相對基期毛利率調整，單位百分點")
    parser.add_argument("--capex-pct", type=float, help="資本支出占營收百分比")
    parser.add_argument("--payout-pct", type=float, help="正淨利配息百分比")
    parser.add_argument("--tax-pct", type=float, help="有效稅率百分比")
    parser.add_argument("--borrowing", type=float, default=0., help="年度淨借款，台幣仟元或百萬美元")
    parser.add_argument("--rate-pct", type=float, help="淨借款利率百分比")
    a = parser.parse_args(argv)
    params = {k:v for k,v in vars(a).items() if k not in ("ticker", "code", "live", "hydrate", "json", "standard_only")}
    if a.ticker:
        if a.hydrate:
            parser.error("--hydrate 僅用於台股")
        result = report(for_us, a.ticker, live=a.live, **params)
    else:
        if a.live:
            parser.error("--live 僅用於美股")
        store = Store(readonly=True)
        try:
            result = report(for_tw, store, a.code, hydrate=a.hydrate, standard_only=a.standard_only, **params)
        finally:
            store.db.close()
    if a.json:
        print(json.dumps(dict(result, disclaimer=DISCLAIMER), ensure_ascii=False, indent=2, allow_nan=False))
    else:
        print(render(result), DISCLAIMER, sep="\n\n")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
