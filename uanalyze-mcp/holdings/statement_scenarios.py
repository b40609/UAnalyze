"""特殊產業與不能直接串成近四季的公司。各情境有獨立適用條件，不補歷史缺值。"""
from __future__ import annotations

import math

from . import tifrs
from .source_tier import assert_no_private_leak
from .statement_inputs import Missing, checked


# 核心收益、核心資產、相關負債、稅前損益。保險服務結果與淨投資損益分列。
SECTORS = {
    "basi": ("銀行", "49010", "利息淨收益", "13500", "貼現及放款淨額", "23500", "存款及匯款", "61001"),
    "bills": ("票券", "49010", "利息淨收益", "12000", "公允價值金融資產", "22500", "附買回票債券負債", "61001"),
    "fh": ("金控", "49600", "利息淨收益", "13500", "貼現及放款淨額", "23500", "存款及匯款", "61000"),
    "bd": ("證券", "401000", "經紀手續費收入", "112000", "流動公允價值金融資產", "211100", "短期借款", "902001"),
    "ins": ("保險", "61100", "保險服務結果", "14110", "公允價值金融資產", "24101", "保險合約負債", "62000"),
    "mim": ("異業綜合", "4000", "收入合計", "1200", "應收款項淨額", "2110", "短期借款", "6100"),
    "leasing": ("租賃", "4300", "租賃收入", "1170", "應收帳款淨額", "2100", "短期借款", "7900"),
    "ci": ("一般業", "4000", "營業收入", "1170", "應收與存貨", "2170", "應付帳款", "7900"),
}


def _sum(row, keys):
    values = [row[k] for k in keys if k in row]
    return sum(values) if values else None


def _equal(a, b, label):
    from .statements import _equal
    _equal(a, b, label, tolerance=max(1e-6, abs(b)*1e-12))
    return a-b


def _tax(pretax, net, override, notes):
    if override is not None:
        return override
    if pretax > 0 and 0 <= net <= pretax:
        return 100*(pretax-net)/pretax
    notes.append("基期無可沿用的稅負率，另採 20% 敏感度假設，僅適用正稅前損益。")
    return 20.


def _broader(base, row, params):
    """以原件列報的資產合計涵蓋折舊。保留原始固定資產，不推定每一項都可折舊。"""
    from .statements import forecast
    components = {k:row[k] for k in ("1600", "1755", "1760") if k in row}
    total = sum(components.values())
    if not (0 < base["ppe"] < base["depreciation"] <= total) or min(components.values()) < 0:
        return None
    notes = base["notes"] + [
        "原折舊超過單列固定資產。廣義資產含不動產廠房設備、使用權資產及投資性不動產，"
        "按合計淨額估計折舊強度，未辨識個別可折舊金額。新增投資僅沿用設備購置口徑。"]
    params = dict(params)
    params["tax_pct"] = _tax(base["pretax"], base["net"], params.get("tax_pct"), notes)
    result = forecast(dict(base, ppe=total, asset_components=components, notes=notes), **params)
    result["model"] = "broad_assets"
    return result


def check_links(prev, row):
    """獨立檢查營運資產、投資、資金來源與權益的期初期末變動。"""
    i, b, cf = row["income"], row["balance"], row["cash_flow"]
    da = (b["core_asset"] or 0)-(prev["core_asset"] or 0)
    dl = (b["core_liability"] or 0)-(prev["core_liability"] or 0)
    pairs = {
        "pretax": (i["pretax"], i["core"]+(i["investment_income"] or 0)+i["other"]),
        "net": (i["net"], i["pretax"]-i["tax"]),
        "equity": (b["equity"], prev["equity"]+i["net"]-cf["dividends"]),
        "capital": (b["long_assets"] or 0, (prev["long_assets"] or 0)+cf["net_investment"]),
        "liabilities": (b["liabilities"], prev["liabilities"]+dl),
        "composition": (b["liabilities"], (b["core_liability"] or 0)+b["other_liabilities"]),
        "assets": (b["assets"], b["cash"]+(b["core_asset"] or 0)+(b["long_assets"] or 0)+b["other_assets"]),
        "balance": (b["assets"], b["liabilities"]+b["equity"]),
        "opening": (cf["opening"], prev["cash"]),
        "cash": (b["cash"], cf["opening"]+cf["cfo"]+cf["cfi"]+cf["cff"]+cf["fx"]),
        "closing": (b["cash"], cf["closing"]),
        "operating": (cf["cfo"], i["net"]+(cf["depreciation"] or 0)-da+dl-cf["financing_change"]),
        "investment": (cf["cfi"], -cf["net_investment"]-(cf["depreciation"] or 0)),
        "financing": (cf["cff"], cf["financing_change"]-cf["dividends"]),
        "equipment": (cf["net_investment"], (cf["capex"] or 0)-(cf["depreciation"] or 0)),
        "funding_gap": (row["funding_gap"], max(0.,-b["cash"])),
    }
    return {key:_equal(a,b,key) for key,(a,b) in pairs.items()}


def _current(code, period, here, source, summary, kind, reason, *, years=3, growth=0.,
             margin_shift=0., capex_pct=None, payout_pct=None, tax_pct=None, borrowing=0., rate_pct=None):
    if margin_shift or borrowing or rate_pct is not None or capex_pct is not None:
        raise Missing("本情境僅支援年數、核心活動成長率、配息率及稅率，未套用其他參數")
    if type(years) is not int or not 1 <= years <= 5 or not -100 < checked(growth, "growth") <= 1000:
        raise Missing("期限或成長率無效")
    x = here["current"]
    if kind == "basi" and "13500" not in x and "23500" not in x and "22500" in x:
        kind = "bills"
    label, k, core_name, ka, asset_name, kl, liability_name, kt = SECTORS[kind]
    core, pretax, net = (checked(x.get(v), v) for v in (k, kt, "8200"))
    if summary.get("pretax_ytd") is not None:
        _equal(pretax, summary["pretax_ytd"], "累計稅前損益")
    cash, assets, liabilities, equity = (checked(x.get(v), v) for v in ("1100","1XXX","2XXX","3XXX"))
    _equal(x["E00210"], cash, "資產負債表現金")
    _equal(sum(x.get(v,0) for v in ("E00210","E00212","E00220","E00230","E00240")), x["E00200"], "期末現金組成")
    operating = kind == "ci"
    financing = kind in ("bd", "leasing", "mim")
    ca = _sum(x, ("1170","1180","130X")) if operating else checked(x.get(ka),ka)
    cl = _sum(x, ("2170","2180")) if operating else x.get(kl)
    if not operating and kind != "bd":
        checked(cl, kl)
    inv_income = checked(x.get("41500"), "41500") if kind == "ins" else None
    long_assets = _sum(x, ("1600","1755","1760")) if operating else None
    other_assets = assets-cash-(ca or 0)-(long_assets or 0)
    other_liabilities = liabilities-(cl or 0)
    if min(cash, ca or 0, cl or 0, long_assets or 0, other_assets, other_liabilities) < 0:
        raise Missing("資產或負債分項重疊或餘額異常")
    factor = 4/int(period[-1])
    notes = [reason, "只取同一份當期累計報表。損益按月數等比例年化，未消除季節性或一次性影響。",
             "核心收益與列示的對應資產負債按相同增幅推演。其他損益、其餘資產負債固定，不推演匯率或其他權益調整。",
             "以資產負債表現金起算，現金流量表額外組成維持不變。負現金表示尚未融資的缺口。"]
    tax_pct = _tax(pretax, net, tax_pct, notes)
    div = -x["C04500"] if "C04500" in x else None
    if payout_pct is None:
        if div is not None and div >= 0 and net > 0:
            payout_pct = div/net*100
        else:
            payout_pct = 0.
            notes.append("無可沿用配息率，情境假設不分配現金股利。")
    if not 0 <= checked(tax_pct,"tax") <= 100 or checked(payout_pct,"payout") < 0:
        raise Missing("稅率或配息率無效")
    dep = x.get("A20100")
    purchases = -x["B02700"] if "B02700" in x else None
    if (dep is not None and dep < 0) or (purchases is not None and purchases < 0):
        raise Missing("當期折舊或設備購置方向異常")
    # 金融業資產部位列入營運變動，設備採維持現況假設。缺件不推回歷史支出。
    if operating and dep is not None and purchases is not None and long_assets and dep*factor <= long_assets:
        policy = "observed"
        notes.append("廣義長期資產含設備、使用權及投資性不動產，沿用當期折舊強度和年化設備購置額。")
    else:
        policy = "maintenance"
        notes.append("採維持資產規模情境，設備更新等於折舊。缺折舊明細時只列淨變動，不回填歷史金額。")
    if kind not in ("ci", "mim"):
        notes.append("僅為資產負債與損益連動情境，未模擬監理資本、信用損失或保險精算。")
    if kind == "ins":
        notes.append("保險服務結果隨情境變化，淨投資損益維持年化基期。")
    if core == 0 and growth:
        raise Missing("零基期無法作百分比成長推演")
    base = dict(code=code, period=period, basis="當期累計", unit="新台幣仟元", sources=[source],
                accounts={"core":k, "pretax":kt, "core_asset":ka if not operating else ["1170","1180","130X"],
                          "core_liability":kl if not operating else ["2170","2180"]},
                core=core, investment_income=inv_income, other=pretax-core-(inv_income or 0),
                pretax=pretax, net=net, tax=pretax-net, cash=cash, core_asset=ca, core_liability=cl,
                assets=assets, liabilities=liabilities, equity=equity, other_assets=other_assets,
                other_liabilities=other_liabilities, long_assets=long_assets, dividends=div, capex=purchases,
                depreciation=dep, opening=x["E00100"], closing=x["E00200"], cfo=x["AAAA"],
                cfi=x.get("BBBB"), cff=x.get("CCCC"), fx=x.get("DDDD"))
    assert_no_private_leak(base)
    prev = base
    projections = []
    for y in range(1,years+1):
        scale = (1+growth/100)**y
        income = core*factor*scale
        pretax_y = income+(pretax-core)*factor
        tax = max(pretax_y,0)*tax_pct/100
        profit = pretax_y-tax
        paid = max(profit,0)*payout_pct/100
        a = ca*scale if ca is not None else None
        l = cl*scale if cl is not None else None
        da = (a or 0)-(prev["core_asset"] or 0)
        dl = (l or 0)-(prev["core_liability"] or 0)
        financing_change = dl if financing else 0.
        if policy == "observed":
            depreciation = prev["long_assets"]*(dep*factor/long_assets)
            capex = purchases*factor
        else:
            depreciation = capex = None if dep is None else dep*factor
        investment = (capex or 0)-(depreciation or 0)
        end_long = prev["long_assets"]+investment if long_assets is not None else None
        cfo = profit+(depreciation or 0)-da+dl-financing_change
        cfi, cff = -(capex or 0), financing_change-paid
        closing = prev["cash"]+cfo+cfi+cff
        end_equity = prev["equity"]+profit-paid
        row = dict(year=y, funding_gap=max(-closing,0.),
                   income=dict(core=income, investment_income=inv_income*factor if inv_income is not None else None,
                               other=base["other"]*factor, pretax=pretax_y, tax=tax, net=profit),
                   balance=dict(cash=closing, core_asset=a, long_assets=end_long, other_assets=other_assets,
                                assets=closing+(a or 0)+(end_long or 0)+other_assets,
                                core_liability=l, other_liabilities=other_liabilities,
                                liabilities=(l or 0)+other_liabilities, equity=end_equity),
                   cash_flow=dict(opening=prev["cash"], depreciation=depreciation, capex=capex,
                                  net_investment=investment, financing_change=financing_change,
                                  dividends=paid, cfo=cfo, cfi=cfi, cff=cff, fx=0., closing=closing))
        row["checks"] = check_links(prev,row)
        projections.append(row)
        prev = row["balance"]
        if end_equity <= 0:
            notes.append(f"第 {y} 年權益非正，後續僅為壓力試算。")
    return dict(ok=True, model="current_"+kind, label=label, base=base, notes=notes, years=projections,
                captions=dict(core=core_name, core_asset=asset_name, core_liability=liability_name),
                assumptions=dict(growth=growth, tax_pct=tax_pct, payout_pct=payout_pct,
                                 annualization=factor, investment_policy=policy))


def special(summary, params):
    """依結構選模型。未匹配傳回 None，驗證錯誤直接中止。"""
    from .quality_gate import _is_financial_model
    code, period = summary["code"], summary["date"]
    current = tifrs.index(period)
    if not current or code not in current["companies"]:
        return None
    here = current["companies"][code]
    full = None
    if not period.endswith("Q4"):
        annual = tifrs.index(tifrs.prior_period(period))
        old = tifrs.PREDECESSORS.get((code,period), code)
        if not annual or old not in annual["companies"]:
            return None
        full = annual["companies"][old]
        if old != code:
            return None
    tifrs.verify_company(summary,here,full)
    x, kind = here["current"], here["kind"]
    if kind == "ci" and _is_financial_model(code,None,None):
        if "4300" not in x:
            raise Missing("金融業缺專用科目")
        kind = "leasing"
    expected = {"bank":"basi", "fh":"fh", "sec":"bd", "ins":"ins", "general":"ci", "other":"mim"}
    if expected.get(summary["sector_type"]) != here["kind"] or kind not in SECTORS:
        raise Missing("金融業或一般業報表類型與公開彙總不符")
    if kind != "ci":
        reason = "依產業使用專屬收益及資產負債科目，不推算一般業毛利率。"
    elif full and (full["kind"],full["group"]) != (kind,here["group"]):
        reason = "跨期合併範圍或報表類型改變，未串接前期。"
    elif full and (x["E00100"] != full["current"]["E00200"] or full["current"]["E00100"] != here["prior"]["E00100"]):
        reason = "原件期初現金未銜接，未跨版本差分。"
    else:
        rows = [x,full["current"],here["prior"]] if full else [x]
        if not x.get("1600") or any(not {"5000","B02700","A20100"} <= r.keys() for r in rows):
            reason = "缺固定資產、成本、折舊或設備購置明細，採當期總額情境。"
        else:
            base = tifrs.normalized(code,period,summary=summary)
            if min(base["cost"],base["revenue"]) <= 0 or min(base["capex"],base["depreciation"],base["dividends"] or 0) < 0:
                reason = "跨期推導值方向異常或基期分母非正，採當期總額情境。"
            elif base["depreciation"] > base["ppe"]:
                result = _broader(base,x,params)
                if result:
                    return result
                reason = "折舊超出可核對的資產基礎，停用近四季折舊比例。"
            else:
                return None
    source = dict(current["source"], file=here["file"])
    return _current(code,period,here,source,summary,kind,reason,**params)

def render_current(result):
    b, a, years = result["base"], result["assumptions"], result["years"]
    def fmt(v):
        return "—" if v is None else f"{v:,.2f}"
    lines = [f"## {b['code']} 三表預測｜{result['label']}當期年化情境｜{b['period']}，新台幣仟元",
             f"基期為當期累計，損益年化倍率 {a['annualization']:.4f}。未來每年核心活動成長 {a['growth']:+.2f}%，"
             f"正稅前損益適用稅率 {a['tax_pct']:.2f}%，正淨利配息率 {a['payout_pct']:.2f}%。",
             "以下為條件式試算。破折號表示未列示或不適用。"]
    lines.extend("- "+v for v in result["notes"])
    tables = {
        "income": ("損益表", {"core":"核心收益","investment_income":"淨投資損益","other":"其餘稅前損益",
                              "pretax":"稅前損益","tax":"稅及其他調整","net":"本期淨利"}),
        "balance": ("資產負債表", {"cash":"現金","core_asset":"核心資產","long_assets":"廣義長期資產",
                                  "other_assets":"其餘資產","assets":"資產總額","core_liability":"核心負債",
                                  "other_liabilities":"其餘負債","liabilities":"負債總額","equity":"權益總額"}),
        "cash_flow": ("現金流量表", {"opening":"期初現金","depreciation":"折舊","cfo":"營業現金流","capex":"設備購置",
                                  "cfi":"投資現金流","dividends":"現金股利","cff":"籌資現金流","fx":"匯率影響",
                                  "closing":"期末現金"})}
    for section,(title,fields) in tables.items():
        lines += ["", f"### {title}", "| 科目 | 基期 | "+" | ".join(f"第 {r['year']} 年" for r in years)+" |",
                  "| --- | ---: |"+" ---: |"*len(years)]
        for k,name in fields.items():
            if k=="investment_income" and b[k] is None:
                continue
            values = [b[k]]+[r[section][k] for r in years]
            lines.append("| "+result["captions"].get(k,name)+" | "+" | ".join(map(fmt,values))+" |")
    lines += ["", "三表逐年勾稽相符，未融資缺口依序為 "+"、".join(fmt(r["funding_gap"]) for r in years)+"。",
              "來源為公開資訊觀測站 t203sb02 整批 iXBRL，"+b["sources"][0]["file"]+"。"]
    return "\n".join(lines)
