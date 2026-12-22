"""季財報：存貨、合約負債、單季營收與成本、近四季自由現金流（公開資訊觀測站）。

每檔只在有新一季財報時才抓（約 12 個 MOPS 請求、6 秒一個）；已結束的季度在公開資料層永久快取。
用法：python -X utf8 -m holdings.fin_update 6187 2330
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from public_data import PublicData, PublicDataError  # noqa: E402

from .store import Store  # noqa: E402

MOPS_SRC = "公開資訊觀測站 t164sb03／04／05"


def latest_label(pd: PublicData, code: str, market: str) -> str | None:
    snap = pd.income_snapshot(code, market)
    return f"{snap['roc_year'] + 1911}Q{snap['season']}" if "roc_year" in snap else None


def update_code(store: Store, pd: PublicData, code: str, market: str, n: int = 5) -> str:
    label = latest_label(pd, code, market)
    if label is None:
        return "一般業損益表查無（金融保險業或剛上市），略過"
    if store.db.execute("SELECT 1 FROM fin WHERE code=? AND date=? AND fcf_period IS NOT NULL", (code, label)).fetchone():
        return f"{label} 已有"
    qs = pd.quarters(code, n, market)
    rows = [{"code": code, "date": q["label"], "revenue": q["revenue"], "cogs": q["cogs"], "net_parent": q["net_parent"],
             "inventory": q["inventory"], "contract_liab": q["contract_liabilities"], "src": MOPS_SRC} for q in qs]
    if not rows:
        return f"{label} 查無季報明細，略過"
    try:
        f = pd.fcf_ttm(code, market)
    except PublicDataError as e:
        f = {"value": None, "note": str(e)}
    if f.get("value") is not None:
        rows[-1].update(ocf_ttm=f["ocf"], capex_ttm=f["capex"], fcf_ttm=f["value"], fcf_period=f["period"])
    else:
        rows[-1]["fcf_period"] = f"無（{f.get('note', '')}）"
    store.upsert("fin", rows)
    return f"{label} 更新 {len(rows)} 季"


def run(store: Store, holdings, log=print, pd: PublicData | None = None) -> int:
    pd = pd or PublicData()
    n = 0
    for h in holdings:
        if not h.code or h.market not in ("sii", "otc"):
            continue
        try:
            msg = update_code(store, pd, h.code, h.market)
        except PublicDataError as e:
            msg = f"失敗：{e}"
        if "更新" in msg:
            n += 1
            log(f"季財報 {h.code}：{msg}")
    log(f"季財報完成：本次更新 {n} 檔")
    return n


def main(argv=None):
    from types import SimpleNamespace
    codes = argv if argv is not None else sys.argv[1:]
    store = Store()
    names = store.names()
    run(store, [SimpleNamespace(code=c, market=names.get(c, {}).get("market")) for c in codes])


if __name__ == "__main__":
    main()
