"""公開月營收與價格的逐月樣本外對照。只產生研究結果，不回寫正式分數。"""
from __future__ import annotations

import argparse
import bisect
import dataclasses
import hashlib
import json
from pathlib import Path

import numpy as np

from . import sim_engine as sim
from . import trial_ledger as ledger
from .research_lab import spearman_rank_ic
from .store import Store


ROOT = Path(__file__).resolve().parents[2] / "private" / "research" / "rolling_lab"
START = "2015-01-01"
END = "2026-12-31"
TRAIN = 36
RIDGE = 0.01
SPEC = sim.SimSpec(preset="public_revenue_lab", start_date=START, end_date=END,
                   exclude_construction=False, max_industry_weight=1.0)
ARMS = ("rev_yoy", "ridge")
KIND = "rolling_public_revenue"


def _design(panel, t):
    """當期公開資料和近 20 日價格動能。兩組共用完全相同的候選集合。"""
    with np.errstate(divide="ignore", invalid="ignore"):
        momentum = panel.tri[t] / panel.tri[t-20] - 1
    features = np.column_stack((panel.rev_yoy[t], panel.rev_mom[t], momentum))
    ok = (np.isfinite(features).all(axis=1) & np.isfinite(panel.close[t]) & (panel.close[t] > 0)
          & (panel.avg_turnover_20d_m[t] >= SPEC.min_avg_turnover_m))
    return np.flatnonzero(ok), features[ok]


def _label(panel, t, end, idx):
    """訊號次日收盤至下一次訊號次日收盤。缺任一端報價者僅排除訓練與 IC。"""
    a, b = panel.tri[t+1, idx], panel.tri[end, idx]
    ok = (np.isfinite(a) & np.isfinite(b) & (a > 0) & (b > 0)
          & (panel.close[t+1, idx] > 0) & (panel.close[end, idx] > 0))
    y = np.full(len(idx), np.nan)
    y[ok] = b[ok] / a[ok] - 1
    return y


def walk(panel, train=TRAIN):
    start = max(20, bisect.bisect_left(panel.dates, START))
    days = sorted(sim._build_rebalance_schedule(panel.dates, start, len(panel.dates)-1, "monthly"))
    history, records = [], []
    scores = {name: {} for name in ARMS}
    for i, t in enumerate(days):
        idx, x = _design(panel, t)
        end = days[i+1] + 1 if i+1 < len(days) else len(panel.dates)
        complete = end < len(panel.dates)
        y = _label(panel, t, end, idx) if complete else np.full(len(idx), np.nan)
        # 不讓測試期的標籤、平均值或標準差進入當期擬合。
        past = [h for h in history if h[1] < t][-train:]
        if len(past) == train:
            xs = np.concatenate([h[2] for h in past])
            ys = np.concatenate([h[3] for h in past])
            mean, sd = xs.mean(axis=0), xs.std(axis=0)
            sd[sd < 1e-10] = 1
            z = (xs - mean) / sd
            coef = np.linalg.solve(z.T @ z / len(z) + RIDGE * np.eye(z.shape[1]),
                                   z.T @ (ys - ys.mean()) / len(z))
            prediction = (x - mean) / sd @ coef + ys.mean()
            record = {"signal": panel.dates[t], "train_start": panel.dates[past[0][0]],
                      "last_label": panel.dates[past[-1][1]], "training_rows": len(xs),
                      "label_end": panel.dates[end] if complete else None,
                      "eligible": len(idx), "observed": int(np.isfinite(y).sum()),
                      "codes": [panel.codes[j] for j in idx], "coef": coef.tolist(), "ic": {}}
            valid = np.isfinite(y)
            for name, values in zip(ARMS, (x[:, 0], prediction)):
                arr = np.full(len(panel.codes), np.nan)
                arr[idx] = values
                scores[name][t] = arr
                record[name] = values.tolist()
                record["ic"][name] = spearman_rank_ic(values[valid].tolist(), y[valid].tolist())
            records.append(record)
        valid = np.isfinite(y)
        if valid.sum() >= 5:
            history.append((t, end, x[valid], y[valid]))
    return scores, records


def compare(panel):
    scores, records = walk(panel)
    if len(records) < 2 or panel.bm_name != "含息 0050":
        return {"status": "insufficient", "months": len(records), "benchmark": panel.bm_name}, records
    spec = dataclasses.replace(SPEC, start_date=records[0]["signal"])
    results = {}
    for name in ARMS:
        ic = [r["ic"][name] for r in records if r["ic"][name] is not None]
        arm = {"mean_rank_ic": float(np.mean(ic)) if ic else None, "ic_months": len(ic)}
        for cost in (1, 2):
            run = sim._simulate_core(panel, spec, cost_mult=cost, research_scores=scores[name])
            perf = sim._compute_perf_metrics(run["dates"], run["eq_curve"], run["bm_curve"])
            arm[f"cost_{cost}x"] = {k: perf[k] for k in (
                "from_date", "to_date", "cagr_pct", "bm_cagr_pct", "excess_cagr_pp",
                "max_drawdown_pct", "excess_monthly_pvalue", "holdout_check")}
            arm[f"cost_{cost}x"]["annual_turnover_pct"] = run["annualized_one_way_turnover_pct"]
        results[name] = arm
    return {"status": "research_only", "benchmark": panel.bm_name, "months": len(records),
            "results": results, "note": "歷史公開資料重建，未驗證各月原始版本。p 值對基準，非兩組差異檢定。"}, records


def manifest(panel):
    digest = hashlib.sha256(json.dumps([panel.dates, panel.codes, panel.bm_name]).encode())
    for field in ("close", "tri", "daily_ret", "avg_turnover_20d_m", "rev_yoy", "rev_mom", "bm_0050_tri"):
        digest.update(np.ascontiguousarray(getattr(panel, field)).view(np.uint8))
    code = {f: hashlib.sha256(Path(f).read_bytes()).hexdigest()
            for f in (__file__, sim.__file__)}
    return {"spec": dataclasses.asdict(SPEC), "train_months": TRAIN, "ridge": RIDGE,
            "features": ["rev_yoy", "rev_mom", "momentum_20d"], "arms": list(ARMS),
            "label": "next close to next monthly signal + 1", "costs": [1, 2],
            "code": {Path(f).name: v for f, v in code.items()}, "data": digest.hexdigest()}


def execute(panel, register, root=ROOT):
    config = manifest(panel)
    key = ledger.params_hash(config)
    folder = root / key
    log = root / "trials.jsonl"
    audit = ledger.summarize_trials(path=log)
    if audit["exists"] and not audit["chain_ok"]:
        raise ValueError("試驗紀錄驗證失敗")
    params = [(arm, {**config, "arm": arm}) for arm in ARMS]
    registration = folder / "registration.json"
    if register:
        folder.mkdir(parents=True, exist_ok=True)
        if not registration.exists():
            with registration.open("x", encoding="utf-8") as f:
                json.dump(config, f, ensure_ascii=False, indent=2)
        result = ledger.record_trials_once(params, kind=KIND, data_fingerprint=config["data"], path=log)
        return {"registered": key, **result}
    entries, errors = ledger._read_entries(log) if log.exists() else ([], [])
    recorded = {(r["strategy_id"], r["param_hash"]) for r in entries if r["kind"] == KIND}
    if (errors or not registration.exists() or json.loads(registration.read_text("utf-8")) != config
            or any((arm, ledger.params_hash(p)) not in recorded for arm, p in params)):
        raise ValueError("未登記或程式／資料已變動，須先 --register")
    output = folder / "result.json"
    if output.exists():
        return json.loads(output.read_text("utf-8"))["summary"]
    summary, records = compare(panel)
    summary.update(registration=key, distinct_trials=audit["distinct_configs"])
    payload = json.dumps({"summary": summary, "predictions": records}, ensure_ascii=False, allow_nan=False)
    with output.open("x", encoding="utf-8") as f:
        f.write(payload)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--register", action="store_true")
    group.add_argument("--run", action="store_true")
    args = parser.parse_args()
    store = Store(readonly=True)
    try:
        panel = sim.load_market_panel(store, start_date=START, end_date=END, public_only=True,
                                      use_cache=False, lookback_years=1)
    finally:
        store.db.close()
    print(json.dumps(execute(panel, args.register), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
