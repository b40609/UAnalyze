"""本機 SQLite：公開行情與籌碼的每日資料。預設放在 repo 的 private/data/market.db（gitignore）。"""
from __future__ import annotations

import sqlite3
from pathlib import Path

DEFAULT_DB = Path(__file__).resolve().parents[2] / "private" / "data" / "market.db"

SCHEMA = {
    "prices": "code TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL, src TEXT",
    "insti": "code TEXT, date TEXT, foreign_net REAL, trust REAL, dealer REAL, total REAL, src TEXT",
    "margin": "code TEXT, date TEXT, margin REAL, short REAL, src TEXT",
    "sbl": "code TEXT, date TEXT, sbl_sell REAL, sbl_bal REAL, src TEXT",
    "per": "code TEXT, date TEXT, pe REAL, pb REAL, yield REAL, src TEXT",
    "tdcc": "code TEXT, date TEXT, big400_pct REAL, big1000_pct REAL, holders INTEGER, src TEXT",
    "revenue": "code TEXT, date TEXT, revenue REAL, yoy REAL, mom REAL, cum_yoy REAL, industry TEXT, src TEXT",
    "names": "code TEXT, market TEXT, name TEXT",
    "br_top": "code TEXT, date TEXT, period TEXT, side TEXT, rank INTEGER, branch_id TEXT, name TEXT, buy REAL, sell REAL, net REAL, pct REAL, src TEXT",
    "br_sum": "code TEXT, date TEXT, period TEXT, buy_total REAL, sell_total REAL, buy_cost REAL, sell_cost REAL, src TEXT",
    "br_daily": "code TEXT, branch_id TEXT, date TEXT, buy REAL, sell REAL, src TEXT",
    "fetch_log": "kind TEXT, market TEXT, date TEXT, rows INTEGER, fetched_at TEXT",
    # 季財報（date 是 2026Q3 這種季別；金額單位仟元；revenue 等是單季值，fcf 系列是截至該季的近四季，只有最新一季有）
    "fin": "code TEXT, date TEXT, revenue REAL, cogs REAL, net_parent REAL, inventory REAL, contract_liab REAL, "
           "ocf_ttm REAL, capex_ttm REAL, fcf_ttm REAL, fcf_period TEXT, src TEXT",
    # 5.0 全市場單季財報彙總（MOPS t163sb04 + t163sb05；date 為 2026Q3；*_q 為同年度差分還原之真實單季，*_ytd 為原始累計，單位仟元，EPS 與每股淨值為元）
    "fin_market": "code TEXT, date TEXT, market TEXT, sector_type TEXT, "
                  "revenue_q REAL, cogs_q REAL, gross_q REAL, opex_q REAL, op_inc_q REAL, "
                  "non_op_q REAL, pretax_q REAL, net_parent_q REAL, eps_q REAL, "
                  "revenue_ytd REAL, cogs_ytd REAL, gross_ytd REAL, opex_ytd REAL, op_inc_ytd REAL, "
                  "non_op_ytd REAL, pretax_ytd REAL, net_parent_ytd REAL, eps_ytd REAL, "
                  "current_assets REAL, non_current_assets REAL, total_assets REAL, "
                  "current_liab REAL, non_current_liab REAL, total_liab REAL, "
                  "share_capital REAL, equity_parent REAL, equity_total REAL, nav_per_share REAL, src TEXT",
    # M3 崩盤漲跌統計專用表（全市場關鍵歷史交易日收盤、官方除權息／減資還原係數、加權指數日收盤）
    "crash_prices": "code TEXT, date TEXT, close REAL, src TEXT",
    "crash_adj": "code TEXT, date TEXT, kind TEXT, pre_close REAL, ref_price REAL, factor REAL, src TEXT",
    "taiex": "date TEXT, open REAL, high REAL, low REAL, close REAL, src TEXT",
    # 5.0 Stage 4：Point-in-Time 因子實驗室專用表（法定財報公告日後首個交易日之全市場歷史收盤價）
    "factor_prices": "code TEXT, date TEXT, close REAL, src TEXT",
    # 4.0 全景體制與全市場寬度底座表（全市場每日收盤、櫃買指數、大盤信用與衍生品／利率／匯率／VIX、國發會景氣燈號）
    "market_quotes": "code TEXT, date TEXT, market TEXT, close REAL, volume REAL, src TEXT",
    "tpex_index": "date TEXT, open REAL, high REAL, low REAL, close REAL, src TEXT",
    "market_stats": "date TEXT, taiex_turnover REAL, taiex_vol REAL, sii_margin_amt REAL, sii_margin_shares REAL, "
                    "sii_short_shares REAL, otc_margin_amt REAL, otc_margin_shares REAL, "
                    "taifex_foreign_net_oi REAL, taifex_pcr_vol REAL, taifex_pcr_oi REAL, "
                    "usdtwd REAL, us10y REAL, us2y REAL, vix REAL, src TEXT",
    "macro_ndc": "ym TEXT, score INTEGER, light TEXT, lead_idx REAL, lead_notrend REAL, "
                 "coinc_idx REAL, coinc_notrend REAL, lag_idx REAL, lag_notrend REAL, "
                 "export_order_idx REAL, semi_equip_import REAL, mfg_inventory REAL, exports_bn REAL, src TEXT",
}
KEYS = {"names": "code", "fetch_log": "kind, market, date", "br_top": "code, date, period, side, rank",
        "br_sum": "code, date, period", "br_daily": "code, branch_id, date",
        "crash_adj": "code, date, kind", "taiex": "date",
        "tpex_index": "date", "market_stats": "date", "macro_ndc": "ym"}

# sources 的欄位名 → 資料表欄位名
RENAME = {"foreign": "foreign_net"}


class Store:
    def __init__(self, path: Path | str = DEFAULT_DB):
        self.path = Path(path)
        if str(path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path))
        self.db.row_factory = sqlite3.Row
        for t, cols in SCHEMA.items():
            key = KEYS.get(t, "code, date")
            self.db.execute(f"CREATE TABLE IF NOT EXISTS {t} ({cols}, PRIMARY KEY ({key}))")
        self.db.commit()

    def upsert(self, table: str, rows: list[dict], codes: set[str] | None = None) -> int:
        cols = [c.split()[0] for c in SCHEMA[table].split(",")]
        cols = [c.strip() for c in cols]
        n = 0
        for r in rows:
            r = {RENAME.get(k, k): v for k, v in r.items()}
            if codes is not None and r.get("code") not in codes:
                continue
            self.db.execute(f"INSERT OR REPLACE INTO {table} ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                            [r.get(c) for c in cols])
            n += 1
        self.db.commit()
        return n

    def fetched(self, kind: str, market: str, date: str) -> bool:
        return self.db.execute("SELECT 1 FROM fetch_log WHERE kind=? AND market=? AND date=?",
                               (kind, market, date)).fetchone() is not None

    def mark(self, kind: str, market: str, date: str, rows: int):
        import datetime as dt
        self.db.execute("INSERT OR REPLACE INTO fetch_log VALUES (?,?,?,?,?)",
                        (kind, market, date, rows, dt.datetime.now().isoformat(timespec="seconds")))
        self.db.commit()

    def series(self, table: str, code: str, limit: int = 400) -> list[dict]:
        rows = self.db.execute(f"SELECT * FROM {table} WHERE code=? ORDER BY date DESC LIMIT ?", (code, limit))
        return [dict(r) for r in rows][::-1]

    def names(self) -> dict[str, dict]:
        return {r["code"]: dict(r) for r in self.db.execute("SELECT * FROM names")}

    def latest_date(self, table: str) -> str | None:
        r = self.db.execute(f"SELECT MAX(date) FROM {table}").fetchone()
        return r[0] if r else None
