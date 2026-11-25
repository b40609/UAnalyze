"""補齊 crash_adj 缺的分割類還原係數（面額變更、ETF 分割／反分割）。

背景（2026-11-25，路線 C 完整性掃描與路線 B1 盤點）：`crash_adj` 原本只收官方除權息（TWT49U／exDailyQ）與減資
（TWTAUU／revivt），沒有面額變更與 ETF 分割，例如 2327 國巨 2025-08-25 一拆四在 prices 表變成單日 -73.8%，
0050 2025-06-18 一拆四、00631L 2026-03-31 二十二拆一也都沒有係數。

來源：
- 上市面額變更：TWSE change/TWTB8U（官方結構化表）
- ETF 分割／反分割：TWSE split/TWTCAU（官方結構化表）
- 上櫃面額變更：櫃買中心沒有結構化表，見 `sources.TPEX_PAR_CHANGES` 的說明；前收由程式從櫃買個股日成交讀出並驗證。

之後的新事件：`crash.py`、`factor_lab.py` 同步時會一併呼叫 `MarketSource.split_range`，上市與 ETF 會自動進來；
上櫃要補進 `TPEX_PAR_CHANGES`（`data_integrity` 的 limit_breach 會先擋下）。

用法（在 uanalyze-mcp 資料夾）：
  python -X utf8 -m holdings.split_adj              # 只列出會寫入的係數與上櫃驗證結果，不寫入
  python -X utf8 -m holdings.split_adj --update     # 寫入 private/data/market.db 的 crash_adj
"""
from __future__ import annotations

import argparse
import datetime as dt
import sys
from typing import Any

from .sources import MarketSource, PublicDataError
from .store import Store

DEFAULT_START = dt.date(2014, 1, 1)  # TWTB8U／TWTCAU 實測最早事件在 2020、2024，2014 起涵蓋彈性面額制度上路後全部


def collect(src: MarketSource, start: dt.date, end: dt.date, *, include_suspended_capred: bool = True) -> dict[str, Any]:
    checks: list[dict] = []
    rows: list[dict] = []
    errors: list[str] = []
    for mkt in ("sii", "otc"):
        try:
            rows += src.split_range(mkt, start, end, checks=checks)
        except (PublicDataError, ValueError, KeyError) as e:  # 單一市場失敗不擋另一個，錯誤照實列出
            errors.append(f"{mkt} split: {e}")
        if include_suspended_capred:
            try:
                from .sources import SUSPENDED_CAPRED_EVENTS
                for code, ev_mkt, resume, ratio, note in SUSPENDED_CAPRED_EVENTS:
                    if ev_mkt != mkt:
                        continue
                    r_day = dt.date.fromisoformat(resume)
                    if not (start <= r_day <= end) or r_day > src.today:
                        continue
                    row, chk = src._suspended_capred_row(code, mkt, r_day, ratio, note)
                    checks.append(chk)
                    if row:
                        rows.append(row)
            except (PublicDataError, ValueError, KeyError) as e:
                errors.append(f"{mkt} suspended_capred: {e}")
    return {"rows": rows, "checks": checks, "errors": errors}


def refresh_exright(src: MarketSource, start: dt.date, end: dt.date) -> list[dict]:
    """逐年重刷官方除權息表（改用減除股利參考價，覆蓋先前因有償現金增資誤算的係數；舊年份永久快取）。"""
    rows: list[dict] = []
    for y in range(start.year, end.year + 1):
        s = max(start, dt.date(y, 1, 1))
        e = min(end, dt.date(y, 12, 31))
        for mkt in ("sii", "otc"):
            rows += src.exright_range(mkt, s, e)
    return rows


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="補齊 crash_adj 的面額變更、ETF 分割、停牌減資與修正現金增資除權係數")
    ap.add_argument("--update", action="store_true", help="寫入 crash_adj（預設只列出）")
    ap.add_argument("--refresh-ex", action="store_true", help="一併以「減除股利參考價」重刷歷史除權息表（排除有償現金增資灌水）")
    ap.add_argument("--start", default=DEFAULT_START.isoformat())
    a = ap.parse_args(argv)

    src = MarketSource()
    start_d = dt.date.fromisoformat(a.start)
    res = collect(src, start_d, src.today)
    rows, checks, errors = res["rows"], res["checks"], res["errors"]

    print(f"# 分割類與停牌減資還原係數：{len(rows)} 筆")
    for r in sorted(rows, key=lambda x: (x["date"], x["code"])):
        print(f"- {r['date']} {r['code']} {r['kind']} 前收 {r['pre_close']:g} → 參考價 {r['ref_price']:g}，係數 {r['factor']:g}")
    if checks:
        print(f"\n## 官方個股日成交驗證：通過 {sum(1 for c in checks if c['ok'])}／{len(checks)}")
        for c in checks:
            mark = "通過" if c["ok"] else f"未通過（{c['reason']}）"
            print(f"- {c['code']} {c['date']} 比例 {c['ratio']:g}：前收 {c['pre_close']}（{c['pre_date']}）→ 參考價 {c['ref_price']}，"
                  f"首日 {c['first_date']} 收 {c['first_close']}（{c['first_ret_pct']}%）{mark}")
    for e in errors:
        print(f"- 錯誤：{e}")

    ex_rows: list[dict] = []
    if a.refresh_ex:
        ex_rows = refresh_exright(src, dt.date(2007, 1, 1), src.today)
        print(f"\n# 重算官方除權息係數（減除股利參考價口徑）：{len(ex_rows)} 筆")

    if a.update and (rows or ex_rows):
        store = Store()
        n = store.upsert("crash_adj", rows) if rows else 0
        n_ex = store.upsert("crash_adj", ex_rows) if ex_rows else 0
        print(f"\n已寫入 crash_adj：分割／停牌減資 {n} 筆，除權息 {n_ex} 筆")
    elif not a.update:
        print("\n（未寫入；加 --update 才會寫進 crash_adj）")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
