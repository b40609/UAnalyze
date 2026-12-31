"""SEC 資本支出申報的台股事件窗。預設僅統計本機快取的事件覆蓋。"""
from __future__ import annotations

import argparse
import bisect
from collections import Counter, defaultdict
import datetime as dt
import json
from pathlib import Path
from statistics import mean

import numpy as np

from . import us_supply_chain as sec
from .sim_engine import load_market_panel
from .source_tier import assert_no_private_leak
from .store import Store


# 固定當時已存在的兩份公開名單，避免以今天的成員回填過去。
# 70a79a7 的 US_CUSTOMERS.tw_chains 與 SUPPLY_CHAINS.members。
COOLING = [
    {"ticker": ticker, "known_on": "2026-11-24", "source": "70a79a71b6f84cc3c452367cb25f39434a5cfaeb",
     "members": ["3017", "3324", "3653", "8996", "6805", "2421", "3338", "3483"],
     "peers": ["2059", "2308", "2301", "6781", "3211", "8210", "3013", "6669", "2382", "3231", "2317"]}
    for ticker in ("MSFT", "GOOGL", "AMZN", "META", "NVDA", "AMD")
]


def first_filings(raw, ticker):
    """只採 10-Q/K 初次申報的累計購置科目，不把比較欄、重編或事後差分當新事件。"""
    gaap = json.loads(raw)["facts"]["us-gaap"]
    events = {}
    for tag in sec._CAPEX_TAGS:
        for item in gaap.get(tag, {}).get("units", {}).get("USD", []):
            filed, end = sec._parse_iso(item.get("filed")), sec._parse_iso(item.get("end"))
            if (not filed or not end or not item.get("accn") or not item.get("start")
                    or item.get("form") not in ("10-Q", "10-K") or item.get("val") is None
                    or not 0 <= (filed-end).days <= 90):
                continue
            key = (filed.isoformat(), item["accn"])
            if end not in events or key < events[end]:
                events[end] = key
    return [{"ticker": ticker, "end": end.isoformat(), "filed": filed, "accession": accn}
            for end, (filed, accn) in sorted(events.items())]


def cached_events():
    http = sec.PublicHttp()
    events, missing = [], []
    for ticker, info in sec.US_CUSTOMERS.items():
        url = sec.SEC_FACTS_URL.format(cik=info["cik"])
        path = http._cache_file(url, None)
        rows = first_filings(path.read_bytes(), ticker) if path.exists() else []
        if not rows:
            missing.append(ticker)
        events.extend(rows)
    return events, missing


def reaction_day(days, event):
    """有時分時以台北開盤為界。僅有美國申報日則保守採次一台北日或其後開盤。"""
    filed = dt.date.fromisoformat(event["filed"])
    date = filed + dt.timedelta(days=1)
    if event.get("accepted_at"):
        stamp = dt.datetime.fromisoformat(event["accepted_at"])
        if stamp.tzinfo is None:
            raise ValueError("申報時刻須含時區")
        local = stamp.astimezone(dt.timezone(dt.timedelta(hours=8)))
        date = local.date() + dt.timedelta(days=int(local.hour >= 9))
    return bisect.bisect_left(days, date.isoformat())


def _returns(panel, codes, a, b):
    idx = [panel.code_to_idx.get(c) for c in sorted(codes)]
    if not idx or None in idx:
        return None
    for t in (a, b):
        for arr in (panel.tri, panel.close):
            v = arr[t, idx]
            if not (np.isfinite(v) & (v > 0)).all():
                return None
    return float(np.mean(panel.tri[b, idx] / panel.tri[a, idx] - 1))


def study(panel, events, mapping):
    assert_no_private_leak(mapping)
    excluded = Counter()
    groups = defaultdict(list)
    dates = panel.dates
    for event in events:
        t = reaction_day(dates, event)
        if t < 6 or t+20 >= len(dates):
            excluded["incomplete_window"] += 1
            continue
        groups[t].append(event)
    last_end = -1
    windows = []
    for t, group in sorted(groups.items()):
        members, peers = set(), set()
        for e in group:
            # 成員與對照組均須在視窗開始以前有可追溯的快照。
            versions = [m for m in mapping if m["ticker"] == e["ticker"] and m.get("source")
                        and dt.date.fromisoformat(m["known_on"]) < dt.date.fromisoformat(dates[t-6])]
            if not versions:
                excluded["no_mapping"] += 1
                break
            m = max(versions, key=lambda x: x["known_on"])
            if not m["members"] or not m["peers"] or m.get("valid_until", "9999-12-31") < dates[t]:
                excluded["invalid_mapping"] += 1
                break
            members.update(m["members"])
            peers.update(m["peers"])
        else:
            if t-6 <= last_end:
                excluded["overlap"] += 1
                continue
            item = {"day": dates[t], "filings": group, "members": sorted(members),
                    "peers": sorted(peers - members), "windows": {}}
            for key, a, b in (("pre5", t-6, t-1), ("reaction", t-1, t),
                              ("post5", t, t+5), ("post20", t, t+20)):
                x = _returns(panel, members, a, b)
                y = _returns(panel, peers - members, a, b)
                bm = panel.bm_0050_tri[[a, b]]
                if (x is None or y is None or not (np.isfinite(bm) & (bm > 0)).all()
                        or panel.bm_name != "含息 0050"):
                    excluded["incomplete_prices"] += 1
                    break
                item["windows"][key] = {"vs_peers_pp": (x-y)*100,
                                         "vs_0050_pp": (x-(bm[1]/bm[0]-1))*100}
            else:
                last_end = t+20
                windows.append(item)
    out = {"filings": len(events), "complete_days": len(groups), "independent_windows": len(windows),
           "excluded": dict(excluded), "status": "coverage_only"}
    if len(windows) >= 5:
        out.update(status="descriptive_only", observations=windows, means={
            k: {metric: mean(row["windows"][k][metric] for row in windows)
                for metric in ("vs_peers_pp", "vs_0050_pp")} for k in windows[0]["windows"]})
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    source = ap.add_mutually_exclusive_group()
    source.add_argument("--cooling", action="store_true", help="水冷對伺服器機構件，使用 2026-11-24 已知名單")
    source.add_argument("--mapping", type=Path, help="歷史供應鏈與同業成員快照 JSON")
    opts = ap.parse_args()
    events, missing = cached_events()
    result = {"status": "coverage_only", "missing_cache": missing,
              "cached_filings": dict(Counter(e["ticker"] for e in events))}
    if opts.mapping or opts.cooling:
        mapping = COOLING if opts.cooling else json.loads(opts.mapping.read_text(encoding="utf-8-sig"))
        assert_no_private_leak(mapping)
        codes = sorted({c for m in mapping for c in m["members"] + m["peers"]})
        if not codes or any(not c.isdigit() or len(c) != 4 or c.startswith("0") for c in codes):
            ap.error("需要台股四碼普通股及同業代號")
        store = Store(readonly=True)
        try:
            panel = load_market_panel(store, start_date="2015-01-01", public_only=True, use_cache=False,
                                      include_fundamentals=False, only_codes=tuple(codes), lookback_years=1)
            universe = {m["ticker"] for m in mapping}
            result.update(study(panel, [e for e in events if e["filed"] >= "2015-01-01"
                                        and e["ticker"] in universe], mapping))
            result["sources"] = sorted({m["source"] for m in mapping})
        finally:
            store.db.close()
    else:
        result["reason"] = "未提供歷史供應鏈成員與同業快照，僅列本機 SEC 申報覆蓋。"
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
