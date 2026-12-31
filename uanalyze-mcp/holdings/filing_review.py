"""個股檔案的唯讀財報核對。金額為新台幣仟元，EPS 為元。"""
from __future__ import annotations

import json
import math
from collections import Counter
import re

from .source_tier import TIER_PUBLIC, TIER_UA_DATA, assert_no_private_leak
from .store import Store
from .tsfm_volatility_baseline import forecast_revenue_seasonality_baseline


def _number(v):
    return isinstance(v, (int, float)) and math.isfinite(v)


def _check(row, keys, residual, tol=1):
    if not all(_number(row.get(k)) for k in keys):
        return {"state": "缺欄"}
    gap = residual(*(row[k] for k in keys))
    return {"state": "相符" if abs(gap) <= tol else "差額異常", "gap": gap}


def reconcile(bs, cf, detail):
    assert_no_private_leak([bs, cf, detail])
    q = bs.get("date")
    result = {"period": q, "unit": "TWD thousand", "balance": {"state": "缺欄"},
              "cash_flow": {"state": "缺欄"}, "depreciation": {"state": "缺欄"}}
    if not q or not re.fullmatch(r"\d{4}Q[1-4]", q):
        return result
    for row, name in ((bs, "balance"), (cf, "cash_flow"), (detail, "depreciation")):
        if not row:
            continue
        if row.get("currency", "TWD") != "TWD" or row.get("unit", result["unit"]) != result["unit"]:
            result[name] = {"state": "幣別或單位不符"}
            continue
        if row.get("date") != q or row.get("code") != bs.get("code"):
            result[name] = {"state": "公司或期間不符"}
            continue
        if name == "balance":
            result[name] = _check(bs, ("total_assets", "total_liab", "equity_total"),
                                  lambda a, l, e: a - l - e, 0)
        elif name == "cash_flow":
            year, season = int(q[:4]), int(q[-1])
            expected = f"{year} 全年" if season == 4 else f"{year-1}Q{season+1}～{q}"
            period = str(cf.get("fcf_period") or "")
            if period.split("｜")[0] != expected:
                result[name] = {"state": "期間待核"}
            elif "推定零" in period:
                result[name] = {"state": "資本支出含推定零"}
            elif cf.get("capex_ttm") == 0 and "明列零" not in period:
                result[name] = {"state": "零值來源待核"}
            else:
                result[name] = _check(cf, ("ocf_ttm", "capex_ttm", "fcf_ttm"),
                                      lambda o, c, f: o + c - f)
        elif _number(detail.get("dep_amort_ttm")):
            result[name] = {"state": "有資料", "amount": detail["dep_amort_ttm"]}
    if result["cash_flow"]["state"] == "相符" and _number(detail.get("capex_ttm_abs")):
        if result["depreciation"]["state"] == "有資料":
            if abs(abs(cf["capex_ttm"]) - detail["capex_ttm_abs"]) > 1:
                result["cash_flow"]["state"] = "跨表資本支出不符"
    return result


def revenue_delta(rows):
    """固定預測截止月，排除待驗月。這是用現有資料重估的基線。"""
    if len(rows) < 13:
        return None
    assert_no_private_leak(rows)
    last = rows[-1]
    if any(not re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", str(r.get("date"))) for r in rows):
        return None
    history = [(r["date"], r.get("revenue")) for r in rows[:-1] if r["date"] < last["date"]]
    if not _number(last.get("revenue")) or last["revenue"] < 0 or not all(_number(v) and v > 0 for _, v in history):
        return None
    months = [int(r["date"][:4]) * 12 + int(r["date"][5:7]) for r in rows]
    if any(b != a + 1 for a, b in zip(months, months[1:])):
        return None
    result = forecast_revenue_seasonality_baseline(history, horizon_months=1)
    if not result.get("forecasts"):
        return None
    f = result["forecasts"][0]
    if f["ym"] != last["date"] or not _number(f["p50"]) or f["p50"] <= 0:
        return None
    return {"through": history[-1][0], "period": f["ym"], "baseline": f["p50"],
            "actual": last["revenue"], "delta_pct": round(100 * (last["revenue"] / f["p50"] - 1), 2),
            "outside_interval": not f["p10"] <= last["revenue"] <= f["p90"]}


def _revision(store, code):
    rows = store.db.execute(
        "SELECT asof, curr_year, next_year, eps_curr_y, eps_next_y FROM ua_consensus_history "
        "WHERE code=? AND source_kind='single_consensus' ORDER BY asof DESC LIMIT 2", (code,)
    ).fetchall()
    if len(rows) != 2:
        return None
    current, prior = [{str(r[k + "_year"]): r["eps_" + k + "_y"] for k in ("curr", "next")
                       if str(r[k + "_year"]).isdigit() and _number(r["eps_" + k + "_y"])} for r in rows]
    years = sorted(current.keys() & prior.keys(), reverse=True)
    if not years:
        return None
    year = years[0]
    return {"source_tier": TIER_UA_DATA, "year": year, "from": rows[1]["asof"], "to": rows[0]["asof"],
            "prior": prior[year], "current": current[year], "delta": round(current[year] - prior[year], 3)}


def review(store, code, *, include_ua=False):
    def latest(table):
        return (store.series(table, code, 1) or [{}])[0]

    bs = latest("fin_market")
    cf, detail = latest("fin"), latest("fin_detail")
    result = reconcile(bs, cf, detail)
    result["filed"] = next((r["filed_date"] for r in store.series("fin_filing_dates", code)
                            if r["date"] == result["period"]), None)
    monthly = store.series("revenue", code, 37)
    result["revenue"] = revenue_delta(monthly)
    result["sources"] = {
        name: {"source_tier": TIER_PUBLIC, "period": row.get("date"),
               "source": row.get("src"), "unit": result["unit"],
               "filed": result["filed"] if row.get("date") == result["period"] else None}
        for name, row in (("fin_market", bs), ("fin", cf), ("fin_detail", detail),
                          ("revenue", monthly[-1] if monthly else {}))
    }
    assert_no_private_leak(result)
    if include_ua:
        result["revision"] = _revision(store, code)
    return result


def render(review, *, brief):
    if not review:
        return ""
    summary = (f"{review['period'] or '季別待核'} 資產負債{review['balance']['state']}，"
               f"近四季現金流{review['cash_flow']['state']}，折舊攤銷{review['depreciation']['state']}")
    rev = review["revenue"]
    if brief:
        return "- **財報核對**：" + summary + (f"。{rev['period']} 營收較模型 {rev['delta_pct']:+.1f}%" if rev else "")
    lines = ["## 財報更新與假設核對", f"- {summary}。公開財報上傳日 {review['filed'] or '未取得'}。",
             "- 現金流僅核對營業現金流與帶符號資本支出的加總，未核對完整現金變動表。"]
    for k, title in (("balance", "資產負債"), ("cash_flow", "現金流")):
        if review[k].get("gap"):
            lines.append(f"- {title}差額 {review[k]['gap']:,.1f} 仟元。請核對原始報表。")
    if rev:
        note = "超出原估區間，季節性假設待複核" if rev["outside_interval"] else "落在原估區間內"
        lines.append(f"- {rev['period']} 公開月營收，依截至 {rev['through']} 資料重估基線 "
                     f"{rev['baseline']:,.0f}，實際 {rev['actual']:,.0f} 仟元，偏差 {rev['delta_pct']:+.2f}%。"
                     f"{note}。原因待毛利與費用資料核實。")
    else:
        lines.append("- 月營收資料不足或月份不連續，未計模型偏差。")
    ep = review.get("revision")
    if ep:
        lines.append(f"- 本機共識 {ep['year']} 年 EPS，{ep['from']} 的 {ep['prior']:.3f} 元 → "
                     f"{ep['to']} 的 {ep['current']:.3f} 元，修訂 {ep['delta']:+.3f} 元。")
    elif "revision" in review:
        lines.append("- 缺同一年度的兩期 EPS 快照，未計修訂。")
    return "\n".join(lines)

def coverage(store):
    """最新季全體公司，獨立列出缺欄及通過數，不對個股排序。"""
    period = store.latest_date("fin_market")
    counts = {k: Counter() for k in ("balance", "cash_flow", "depreciation")}
    total = dated = monthly = 0
    for code in store.names():
        rows = store.series("fin_market", code, 1)
        if not rows or rows[0]["date"] != period:
            continue
        report = review(store, code)
        total += 1
        dated += bool(report["filed"])
        monthly += report["revenue"] is not None
        for k, dist in counts.items():
            dist[report[k]["state"]] += 1
    return {"period": period, "companies": total, "with_filing_date": dated,
            "with_monthly_baseline": monthly, "checks": counts}


if __name__ == "__main__":
    db = Store(readonly=True)
    try:
        print(json.dumps(coverage(db), ensure_ascii=False, indent=2))
    finally:
        db.db.close()
