"""本機論點卡的條件、版本與唯讀重驗。"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import sys

TAIPEI = dt.timezone(dt.timedelta(hours=8))

# 顯示名稱、快照欄位、期別欄位、單位、資料來源
METRICS = {
    "cum_yoy_lt": ("累計營收年增", "cum_yoy", "rev_month", "%", "revenue"),
    "yoy_lt": ("單月營收年增", "yoy", "rev_month", "%", "revenue"),
    "gm_lt": ("單季毛利率", "gross_margin_q", "fin_quarter", "%", "fin_market"),
    "om_lt": ("單季營益率", "op_margin_q", "fin_quarter", "%", "fin_market"),
    "core_purity_lt": ("本業獲利純度", "core_purity_pct", "fin_quarter", "%", "fin_market"),
    "f_score_lt": ("F-Score", "f_score", "fin_quarter", "分", "fin_market"),
    "pe_gt": ("本益比", "pe", "pe_date", "倍", "per"),
    "pb_gt": ("淨值比", "pb", "per_date", "倍", "per"),
    "price_drawdown_gt": ("股價回落幅度", "price", "price_date", "%", "quotes"),
}


def fingerprint(entry):
    # 僅用於偵測意外改寫，非簽章。
    fields = {k: v for k, v in entry.items() if k != "fingerprint"}
    raw = json.dumps(fields, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf8")).hexdigest()


def intact(entry):
    if "version" not in entry and "fingerprint" not in entry:
        return True  # 舊卡
    return entry.get("fingerprint") == fingerprint(entry)


def number(value):
    return type(value) in (int, float) and abs(value) <= sys.float_info.max


def condition(rule):
    if not isinstance(rule, dict) or not isinstance(rule.get("metric"), str):
        raise ValueError("條件需指定 metric 與 threshold")
    key, limit = rule["metric"], rule.get("threshold")
    if key not in METRICS or not number(limit):
        raise ValueError("不支援的指標或門檻不是有限數值")
    name, _, _, unit, _ = METRICS[key]
    op = "<" if key.endswith("_lt") else ">"
    if key == "price_drawdown_gt":
        op, limit = ">=", abs(limit)
    return {"metric": key, "threshold": limit, "unit": unit, "operator": op,
            "label": f"{name} {op} {limit}{unit}"}


def normalize(rules):
    if not isinstance(rules, list) or not rules:
        raise ValueError("請明確指定至少一項認錯條件，例如 gm_lt=25")
    result = [condition(rule) for rule in rules]
    if len({r["metric"] for r in result}) != len(result):
        raise ValueError("同一指標請只指定一個門檻")
    return result


def require_changed_conditions(previous, rules):
    """比對正規化後的指標與門檻，忽略順序和顯示文字。"""
    proposed = normalize(rules)
    if not isinstance(previous, list):
        return
    try:
        # 舊範本可能重複列出相同條件，逐條解析後再去重。
        prior = [condition(rule) for rule in previous]
    except ValueError:
        return  # 只有文字等無法比對的舊條件，允許以有效規則修訂。
    if ({(r["metric"], r["threshold"]) for r in proposed}
            == {(r["metric"], r["threshold"]) for r in prior}):
        raise ValueError("條件與現有版本相同，未建立新版本")


def snapshot(ctx):
    return {**ctx["fm"], **ctx["rv"], **{k: ctx.get(k) for k in
            ("price", "price_date", "pe", "pb", "per_date", "pe_date")}}


def check(rule, before, now):
    try:
        ck = condition(rule)
    except ValueError:
        return dict(metric=None, label="條件無法核對", threshold=None, unit="", current=None,
                    period=None, previous_period=None, source=None, triggered=False, missing=True, new=False)
    metric = ck["metric"]
    _, field, date, _, source = METRICS[metric]
    value = now.get(field)
    period, prior = now.get(date), before.get(date)
    # 同一期可能只有部分指標可用。舊卡即使留了期別，缺值的指標仍無有效基準。
    if field in before and not number(before[field]):
        prior = None
    if metric == "pe_gt" and now.get("per_date") != period:
        source = "quotes/ttm_eps"
    if metric == "price_drawdown_gt":
        base = before.get("price")
        value = (round((1 - value / base) * 100, 1)
                 if number(value) and number(base) and base > 0 and value > 0 else None)
    missing = not number(value) or not period or bool(prior and period < prior)
    limit = ck["threshold"]
    hit = False
    if not missing:
        hit = {"<": value < limit, ">": value > limit, ">=": value >= limit}[ck["operator"]]
    return dict(ck, current=value if number(value) else None, period=period, previous_period=prior,
                source=source, triggered=hit, missing=missing, new=not missing and (not prior or period > prior))


def recheck(entry, ctx):
    before = entry.get("entry_snapshot") or {}
    now = snapshot(ctx) if ctx else {}
    rules = entry.get("kill_switches")
    checks = [check(r, before, now) for r in rules] if isinstance(rules, list) else []
    missing = [c["label"] for c in checks if c["missing"]]
    fresh = [c for c in checks if c["new"]]
    hits = [c for c in fresh if c["triggered"]]
    new = bool(fresh)
    verdict, code = "證據不足", "insufficient"
    if not intact(entry):
        reason = "原判斷或版本紀錄已變動，請核對備份"
        checks, new = [], False
    elif not checks:
        reason = "缺少已確認的條件"
    elif missing:
        reason = "需補齊有效數值與期別：" + "、".join(missing)
    elif not new:
        reason = "尚無較建卡時更新的相關期別"
    elif hits:
        verdict, code = "要重看", "falsified"
        reason = "；".join(f"{c['period']} {c['label']}（實際 {c['current']}{c['unit']}）" for c in hits)
    else:
        verdict, code = "仍成立", "intact"
        reason = f"{len(fresh)} 項新資料均未觸發條件"
    version = entry.get("version", 1)
    # 不含執行時間或無關指標，同一筆輸入重播時前端可直接去重。
    event_id = fingerprint({"id": entry.get("id"), "code": entry.get("code"),
                            "version": version, "checks": checks}) if new else None
    return {"version": version, "event_id": event_id, "verdict": verdict, "verdict_code": code,
            "reason": reason, "ks_checks": checks, "has_new_evidence": new,
            "triggered_count": len(hits) if code == "falsified" else 0}
