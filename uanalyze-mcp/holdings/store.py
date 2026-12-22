"""本機 SQLite：公開行情與籌碼的每日資料。預設放在 repo 的 private/data/market.db（gitignore）。"""
from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path
from urllib.parse import quote

# crash_adj 還原係數的合理範圍（讀取端共用）：除權息、減資約 0.05～20；官方分割表到 50（00631L 22 拆 1、00685L 24 拆 1）。
ADJ_FACTOR_MIN = 0.02
ADJ_FACTOR_MAX = 50.0


def plausible_adj_factor(f) -> bool:
    return f is not None and ADJ_FACTOR_MIN <= float(f) <= ADJ_FACTOR_MAX

DEFAULT_DB = Path(os.environ["UANALYZE_DB_PATH"]) if os.environ.get("UANALYZE_DB_PATH") else (Path(__file__).resolve().parents[2] / "private" / "data" / "market.db")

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
    # 4.0/6.0 全景體制與全市場 13+ 年日 K 底座表（全市場每日完整 OHLCV、櫃買指數、大盤信用與衍生品／利率／匯率／VIX、國發會景氣燈號）
    "market_quotes": "code TEXT, date TEXT, market TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL, src TEXT",
    "tpex_index": "date TEXT, open REAL, high REAL, low REAL, close REAL, src TEXT",
    "market_stats": "date TEXT, taiex_turnover REAL, taiex_vol REAL, sii_margin_amt REAL, sii_margin_shares REAL, "
                    "sii_short_shares REAL, otc_margin_amt REAL, otc_margin_shares REAL, "
                    "taifex_foreign_net_oi REAL, taifex_pcr_vol REAL, taifex_pcr_oi REAL, "
                    "usdtwd REAL, us10y REAL, us2y REAL, vix REAL, "
                    "txo_net_gex_100m REAL, txo_zero_gamma REAL, txo_call_wall REAL, txo_put_wall REAL, "
                    "txo_max_pain REAL, txo_charm_txf REAL, twvix REAL, "
                    "sii_dealer_prop_bn REAL, sii_dealer_hedge_bn REAL, "
                    "otc_dealer_prop_bn REAL, otc_dealer_hedge_bn REAL, src TEXT",
    "macro_ndc": "ym TEXT, score INTEGER, light TEXT, lead_idx REAL, lead_notrend REAL, "
                 "coinc_idx REAL, coinc_notrend REAL, lag_idx REAL, lag_notrend REAL, "
                 "export_order_idx REAL, semi_equip_import REAL, mfg_inventory REAL, exports_bn REAL, src TEXT",
    # 5.5 B1：美股關鍵客戶 SEC EDGAR XBRL 單季還原庫（四大 CSP CAPEX 斜率 × 晶片／AI 基建龍頭；金額單位百萬美元）
    "us_sec_facts": "ticker TEXT, end_date TEXT, fiscal_label TEXT, form TEXT, "
                    "rev_q REAL, capex_q REAL, cogs_q REAL, inv_end REAL, inv_fg REAL, "
                    "capex_intensity_pct REAL, inv_to_sales_ratio REAL, filed TEXT, src TEXT",
    # 5.7 候選 1：美股 SEC Presentation Linkbase 部門級營收拆解（如 Data Center / Networking / Cloud；金額單位百萬美元）
    "us_sec_segments": "ticker TEXT, end_date TEXT, segment TEXT, axis TEXT, "
                       "rev_q REAL, rev_yoy_pct REAL, rev_share_pct REAL, form TEXT, filed TEXT, src TEXT",
    # 5.5 B2：個股財報結構深剖（應收帳款、不動產廠房設備、折舊攤銷 TTM、CAPEX 與可選附註存貨三細項；單位仟元）
    "fin_detail": "code TEXT, date TEXT, receivables REAL, ppe REAL, depreciation_ytd REAL, amortization_ytd REAL, "
                  "dep_amort_ttm REAL, capex_ttm_abs REAL, inv_raw REAL, inv_wip REAL, inv_fg REAL, inv_note TEXT, src TEXT",
    # 5.5 B2：全市場董監持股與質押彙總（TWSE t187ap11_L / TPEx mopsfin_t187ap11_O）
    "insider_pledge": "code TEXT, ym TEXT, market TEXT, total_shares REAL, pledged_shares REAL, "
                      "avg_pledge_pct REAL, max_pledge_pct REAL, max_pledge_role TEXT, "
                      "high_pledge_count INTEGER, insider_count INTEGER, src TEXT",
    # 5.5 B2：全市場公司重要事件行事曆（法說會 conference / 內部人事前轉讓申報 insider_transfer / 除權息預告 ex_dividend）
    "corporate_events": "code TEXT, event_date TEXT, event_type TEXT, name TEXT, title TEXT, detail TEXT, extra TEXT, src TEXT",
    # 5.6 選項 C：MOPS 個股逐季實際財報公告日（供 PIT 精準對齊，缺漏時自動退回法定截止日）
    "fin_filing_dates": "code TEXT, date TEXT, filed_date TEXT, src TEXT",
    # 6.0 本機私有：優分析法人共識 EPS 與導航員細產業時序快照表（只增不減，嚴格標記 ua_private_data 絕不外流分享版）
    "ua_consensus_history": "code TEXT, asof TEXT, source_kind TEXT, name TEXT, sub_industry TEXT, "
                            "curr_year TEXT, next_year TEXT, "
                            "eps_curr_y REAL, eps_next_y REAL, g_curr_pct REAL, g_next_pct REAL, cagr_3y_pct REAL, "
                            "est_date TEXT, rev_12m_yoy_pct REAL, inv_qoq_pct REAL, cl_qoq_pct REAL, "
                            "source_tier TEXT, src TEXT",
}
KEYS = {"names": "code", "fetch_log": "kind, market, date", "br_top": "code, date, period, side, rank",
        "br_sum": "code, date, period", "br_daily": "code, branch_id, date",
        "crash_adj": "code, date, kind", "taiex": "date",
        "tpex_index": "date", "market_stats": "date", "macro_ndc": "ym",
        "us_sec_facts": "ticker, end_date", "us_sec_segments": "ticker, end_date, segment", "fin_detail": "code, date",
        "insider_pledge": "code, ym", "corporate_events": "code, event_date, event_type, title",
        "fin_filing_dates": "code, date", "ua_consensus_history": "code, asof, source_kind"}

# sources 的欄位名 → 資料表欄位名
RENAME = {"foreign": "foreign_net"}

# 等鎖秒數：Python 預設 5 秒。2026-11-28 22:30 夜間回補在申報日寫入時，因另一支程式正長時間讀同一個 market.db，
# 等滿 5 秒仍拿不到寫入鎖，直接拋出 `database is locked` 中止。排程與研究批次都可以多等，拉長到 60 秒。
SQLITE_BUSY_TIMEOUT_S = 60.0
# 第一次把既有資料庫轉成 WAL 需要短暫獨佔；有人正在用就先不轉、下次開檔再試，不讓每次開檔都為了轉換等滿 60 秒。
WAL_SWITCH_WAIT_MS = 2000
# 離線測試用：關閉連線時不把 WAL 併回主檔。run_tests.py 會設這個環境變數，
# 測試只是「開正式資料庫來讀」時就不會動到主檔的修改時間；測試真的寫入則會留在 -wal 裡被抓到。
NO_CKPT_ON_CLOSE_ENV = "UANALYZE_SQLITE_NO_CKPT_ON_CLOSE"
# 切換沒成功（有人正在讀）時，隔這麼久才再試，免得長時間寫入的排程每一筆都為了切換多等 2 秒。
WAL_RETRY_EVERY_S = 15.0
# -wal 併回主檔後留在磁碟上的大小上限；沒設的話長時間讀取期間長大的 -wal 不會縮回去。
WAL_SIZE_LIMIT_BYTES = 64 * 1024 * 1024


def db_change_key(path, *, strict: bool = False) -> tuple[int, int, int, int]:
    """資料庫「內容有沒有變」的指紋：主檔與 `-wal` 各自的大小與修改時間。拿來當快取鍵。

    WAL 模式下新寫入先進 `-wal`，主檔要等併回（checkpoint）才變；只看主檔會把過期的快取當成新的。
    空的 `-wal`（0 位元組）和沒有 `-wal` 是同一件事：光是開檔查詢就會生出一個空檔、最後一條連線關閉時又刪掉，
    把它的時間算進來，沒有任何寫入也會讓快取每次都失效。

    先看 `-wal` 再看主檔：兩次查詢之間若剛好併回主檔（checkpoint），拿到的是「有內容的 -wal＋新主檔」，
    這組值從來不是任何一個穩定狀態的指紋，頂多讓快取多失效一次。反過來（先主檔後 -wal）會拿到
    「舊主檔＋沒有 -wal」，那正好是寫入之前那個狀態的指紋，會命中更舊的快取。

    `-wal` 在但查不到檔案資訊（權限、防毒、正在被刪）時，預設當成沒有 `-wal`（既有呼叫端的行為不變）；
    那組值和「還沒有任何未併回寫入」的指紋相同，拿來判斷「可不可以回傳快取」並不安全，
    所以這種用途要傳 strict=True：查不到就丟 OSError，由呼叫端改走重算。"""
    p = Path(path)
    wal = (0, 0)
    try:
        w = p.with_name(p.name + "-wal").stat()
        if w.st_size > 0:
            wal = (int(w.st_size), int(w.st_mtime_ns))
    except FileNotFoundError:
        pass
    except OSError:
        if strict:
            raise
    st = p.stat()
    return (int(st.st_size), int(st.st_mtime_ns), *wal)


def enable_wal(db: sqlite3.Connection) -> str:
    """把檔案資料庫的日誌模式切到 WAL，回傳切換後的模式（`wal`、`delete`、`memory`…）。

    根因（2026-12-07 22:30 全歷史回補 exit 2）：預設的 rollback journal 模式下，寫入方 commit 要拿獨佔鎖，
    只要有任何連線還讀著沒放（長時間回測、沒讀完的游標），就得等；等滿 60 秒直接 `database is locked`。
    WAL 模式下讀取方不擋寫入方、寫入方也不擋讀取方，這一類等待整個消失。模式寫在資料庫檔頭，轉一次永久有效。
    切換失敗（有人正在用、唯讀媒體）不算錯：維持原模式照常運作，下次開檔再試。

    什麼時候切：新建的資料庫一開始就是 WAL；既有的資料庫在「第一次真的要寫入」時才切（見 `Store.upsert`）。
    只是開來讀的行程（MCP 查詢、回測、離線測試讀正式資料庫）不會去改資料庫檔頭。
    """
    try:
        mode = str(db.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        if mode not in ("wal", "memory"):
            waited = int(db.execute("PRAGMA busy_timeout").fetchone()[0])
            db.execute(f"PRAGMA busy_timeout = {WAL_SWITCH_WAIT_MS}")
            try:
                mode = str(db.execute("PRAGMA journal_mode = WAL").fetchone()[0]).lower()
            finally:
                db.execute(f"PRAGMA busy_timeout = {waited}")  # 還原成這條連線原本的等鎖時間
        return mode
    except sqlite3.Error:
        return "unknown"


class Store:
    def __init__(self, path: Path | str = DEFAULT_DB, *, readonly: bool = False,
                 busy_timeout_s: float | None = None):
        self.path = Path(path)
        self.readonly = bool(readonly)
        # 等鎖上限：預設 60 秒；只想「拿得到就用、拿不到就算了」的呼叫端可以給很短的值。
        timeout = SQLITE_BUSY_TIMEOUT_S if busy_timeout_s is None else float(busy_timeout_s)
        if self.readonly and str(path) != ":memory:":
            # 路徑要先做 URI 跳脫：資料夾名稱裡的 # 會把後面的 ?mode=ro 整段變成片段（唯讀失效，還會在上層建出空檔），
            # % 會被當成跳脫字元解碼成別的路徑。
            uri = f"file:{quote(self.path.resolve().as_posix(), safe='/:')}?mode=ro"
            self.db = sqlite3.connect(uri, uri=True, timeout=timeout)
            self.db.row_factory = sqlite3.Row
            self._wal_pending = False
            self._wal_retry_at = 0.0
            self._wal_retry_after_commit = False
            self._mq_has_ohl = self._detect_mq_ohl()
            return
        if str(path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), timeout=timeout)
        self.db.row_factory = sqlite3.Row
        is_file = str(path) != ":memory:"
        if is_file and os.environ.get(NO_CKPT_ON_CLOSE_ENV) == "1" and hasattr(self.db, "setconfig"):
            self.db.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
        existing_tables = {
            r[0] for r in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if is_file:
            self.db.execute(f"PRAGMA journal_size_limit = {WAL_SIZE_LIMIT_BYTES}")  # 只影響這條連線，不改資料庫檔
        # 新建的資料庫直接用 WAL；既有的留到第一次寫入再切（_wal_pending，切成功才清掉）
        self._wal_pending = is_file
        self._wal_retry_at = 0.0
        self._wal_retry_after_commit = False
        if is_file and not existing_tables:
            self._wal_pending = enable_wal(self.db) != "wal"
        created_any = False
        for t, cols in SCHEMA.items():
            if t not in existing_tables:
                key = KEYS.get(t, "code, date")
                self.db.execute(f"CREATE TABLE IF NOT EXISTS {t} ({cols}, PRIMARY KEY ({key}))")
                created_any = True
        # 向後相容升級：舊版 market_quotes 僅含 close/volume，自動補齊 open/high/low 與日期索引
        mq_cols = {r[1] for r in self.db.execute("PRAGMA table_info(market_quotes)")}
        for col_name in ("open", "high", "low"):
            if col_name not in mq_cols:
                self.db.execute(f"ALTER TABLE market_quotes ADD COLUMN {col_name} REAL")
                created_any = True
        uah_cols = {r[1] for r in self.db.execute("PRAGMA table_info(ua_consensus_history)")}
        for col_name in ("curr_year", "next_year"):
            if col_name not in uah_cols:
                self.db.execute(f"ALTER TABLE ua_consensus_history ADD COLUMN {col_name} TEXT")
                created_any = True
        ms_cols = {r[1] for r in self.db.execute("PRAGMA table_info(market_stats)")}
        for col_name in (
            "txo_net_gex_100m", "txo_zero_gamma", "txo_call_wall", "txo_put_wall",
            "txo_max_pain", "txo_charm_txf", "twvix",
            "sii_dealer_prop_bn", "sii_dealer_hedge_bn",
            "otc_dealer_prop_bn", "otc_dealer_hedge_bn",
        ):
            if col_name not in ms_cols:
                self.db.execute(f"ALTER TABLE market_stats ADD COLUMN {col_name} REAL")
                created_any = True
        existing_idx = {
            r[0] for r in self.db.execute("SELECT name FROM sqlite_master WHERE type='index'")
        }
        if "idx_market_quotes_date" not in existing_idx:
            self.db.execute("CREATE INDEX IF NOT EXISTS idx_market_quotes_date ON market_quotes(date)")
            created_any = True
        if created_any:
            self.db.commit()
        self._mq_has_ohl = True

    def _detect_mq_ohl(self) -> bool:
        try:
            cols = {r[1] for r in self.db.execute("PRAGMA table_info(market_quotes)")}
            return {"open", "high", "low"}.issubset(cols)
        except sqlite3.Error:
            return False

    def _try_wal(self, *, after_commit: bool = False) -> None:
        """既有資料庫要寫入時才切 WAL，切成功才算數（`upsert`、`mark` 寫入前與提交後各呼叫一次）。

        - 切換不能在交易中進行，交易中就先跳過，等提交後那一次。
        - 寫入前沒切成（有人正在讀）：這筆寫入提交後馬上再試一次——能提交代表剛剛沒有人擋著，通常就會成功。
        - 提交後還是沒切成：隔 WAL_RETRY_EVERY_S 再試，不讓長時間寫入的排程每一筆都多等。
        """
        if not self._wal_pending or self.db.in_transaction:
            return
        if time.monotonic() < self._wal_retry_at and not (after_commit and self._wal_retry_after_commit):
            return
        self._wal_retry_after_commit = not after_commit
        if enable_wal(self.db) in ("wal", "memory"):
            self._wal_pending = False
        else:
            self._wal_retry_at = time.monotonic() + WAL_RETRY_EVERY_S

    def upsert(self, table: str, rows: list[dict], codes: set[str] | None = None) -> int:
        self._try_wal()
        cols = [c.split()[0] for c in SCHEMA[table].split(",")]
        cols = [c.strip() for c in cols]
        if table == "market_quotes":
            sql = (
                f"INSERT INTO {table} ({','.join(cols)}) VALUES ({','.join('?' * len(cols))}) "
                "ON CONFLICT(code, date) DO UPDATE SET "
                "market=COALESCE(excluded.market, market_quotes.market), "
                "open=COALESCE(excluded.open, market_quotes.open), "
                "high=COALESCE(excluded.high, market_quotes.high), "
                "low=COALESCE(excluded.low, market_quotes.low), "
                "close=COALESCE(excluded.close, market_quotes.close), "
                "volume=COALESCE(excluded.volume, market_quotes.volume), "
                "src=COALESCE(excluded.src, market_quotes.src)"
            )
        else:
            sql = f"INSERT OR REPLACE INTO {table} ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})"
        n = 0
        try:
            for r in rows:
                r = {RENAME.get(k, k): v for k, v in r.items()}
                if codes is not None and r.get("code") not in codes:
                    continue
                self.db.execute(sql, [r.get(c) for c in cols])
                n += 1
            self.db.commit()
        except Exception:
            try:
                self.db.rollback()
            except Exception:
                pass
            raise
        self._try_wal(after_commit=True)
        return n

    def fetched(self, kind: str, market: str, date: str) -> bool:
        return self.db.execute("SELECT 1 FROM fetch_log WHERE kind=? AND market=? AND date=?",
                               (kind, market, date)).fetchone() is not None

    def mark(self, kind: str, market: str, date: str, rows: int, fetched_at: str | None = None):
        """fetched_at 預設為現在時間；呼叫端注入 today 做時間比較時要一併傳入，兩邊才用同一個時鐘。"""
        import datetime as dt
        self._try_wal()
        self.db.execute("INSERT OR REPLACE INTO fetch_log VALUES (?,?,?,?,?)",
                        (kind, market, date, rows, fetched_at or dt.datetime.now().isoformat(timespec="seconds")))
        self.db.commit()
        self._try_wal(after_commit=True)

    def series(self, table: str, code: str, limit: int = 400) -> list[dict]:
        rows = self.db.execute(f"SELECT * FROM {table} WHERE code=? ORDER BY date DESC LIMIT ?", (code, limit))
        return [dict(r) for r in rows][::-1]

    def unified_prices(
        self,
        code: str,
        limit: int = 500,
        *,
        include_crash_prices: bool = True,
        since_date: str | None = None,
        public_quotes_only: bool = False,
    ) -> list[dict]:
        """統一價格查詢底座：優先讀取個人持股詳細日 K（prices），不足時自動合併全市場日收盤（market_quotes／可選 crash_prices）。
        解決非持股 1,960+ 檔股票在體檢卡、流動性與組合沙盒查詢時價格孤島斷裂問題。
        註：查詢「近 52 週」或「近期均線」等連續窗口時應傳 include_crash_prices=False 與 since_date，
        避免歷史崩盤事件關鍵日（如 2008 年）混入近期高低點。
        當 public_quotes_only=True 時（供對外分享版消除持股側通道），一律不讀 prices 表，純用公開全市場表。
        """
        code = str(code).strip()
        px = [] if public_quotes_only else self.series("prices", code, limit)
        if since_date:
            px = [p for p in px if (p.get("date") or "") >= since_date]
        if len(px) >= min(limit, 240):
            # 個股日 K 夠長時不必合併歷史，但仍要補上 market_quotes 比它新的收盤（F-02）：
            # prices 因單月抓取失敗停在幾天前時，總表與分享頁不能拿舊價當今天的價。
            mq_sel = "date, open, high, low, close, volume, src" if self._mq_has_ohl else "date, close, volume, src"
            newer = [dict(r) for r in self.db.execute(
                f"SELECT {mq_sel} FROM market_quotes WHERE code=? AND close>0 AND date>? ORDER BY date",
                (code, px[-1]["date"]),
            )]
            if not newer:
                return px
            for r in newer:
                c = float(r["close"])
                o = float(r["open"]) if (r.get("open") is not None and float(r["open"]) > 0) else c
                h = float(r["high"]) if (r.get("high") is not None and float(r["high"]) > 0) else c
                lo = float(r["low"]) if (r.get("low") is not None and float(r["low"]) > 0) else c
                px.append({
                    "code": code, "date": r["date"],
                    "open": o, "high": max(h, o, c), "low": min(lo, o, c), "close": c, "volume": r["volume"],
                    "src": r["src"] or "market_quotes",
                })
            return px[-limit:] if limit > 0 else px
        by_date: dict[str, dict] = {}
        if include_crash_prices:
            if since_date:
                cur_cp = self.db.execute(
                    "SELECT date, close, src FROM crash_prices WHERE code=? AND close>0 AND date>=? ORDER BY date DESC LIMIT ?",
                    (code, since_date, limit),
                )
            else:
                cur_cp = self.db.execute(
                    "SELECT date, close, src FROM crash_prices WHERE code=? AND close>0 ORDER BY date DESC LIMIT ?",
                    (code, limit),
                )
            for r in cur_cp:
                c = float(r["close"])
                by_date[r["date"]] = {
                    "code": code, "date": r["date"],
                    "open": c, "high": c, "low": c, "close": c, "volume": None,
                    "src": r["src"] or "crash_prices",
                }
        mq_sel = "date, open, high, low, close, volume, src" if self._mq_has_ohl else "date, close, volume, src"
        if since_date:
            cur_mq = self.db.execute(
                f"SELECT {mq_sel} FROM market_quotes WHERE code=? AND close>0 AND date>=? ORDER BY date DESC LIMIT ?",
                (code, since_date, limit),
            )
        else:
            cur_mq = self.db.execute(
                f"SELECT {mq_sel} FROM market_quotes WHERE code=? AND close>0 ORDER BY date DESC LIMIT ?",
                (code, limit),
            )
        for r in cur_mq:
            rd = dict(r)
            c = float(rd["close"])
            o = float(rd["open"]) if (not public_quotes_only and rd.get("open") is not None and float(rd["open"]) > 0) else c
            h = float(rd["high"]) if (not public_quotes_only and rd.get("high") is not None and float(rd["high"]) > 0) else c
            lo = float(rd["low"]) if (not public_quotes_only and rd.get("low") is not None and float(rd["low"]) > 0) else c
            by_date[rd["date"]] = {
                "code": code, "date": rd["date"],
                "open": o, "high": max(h, o, c), "low": min(lo, o, c), "close": c, "volume": rd["volume"],
                "src": rd["src"] or "market_quotes",
            }
        for p in px:
            if p.get("close") is not None:
                by_date[p["date"]] = dict(p)
        merged = [by_date[d] for d in sorted(by_date.keys())]
        return merged[-limit:] if limit > 0 else merged

    def adjusted_prices(
        self,
        code: str,
        limit: int = 500,
        *,
        include_crash_prices: bool = True,
        since_date: str | None = None,
        public_quotes_only: bool = False,
    ) -> list[dict]:
        """回傳附帶官方除權息與減資向前還原價（adj_close / adj_high / adj_low / adj_open）之統一價格序列。

        對齊最新一天真實市價（最新日還原係數 = 1.0），歷史除權息日之前價格除以連乘 factor（pre_close / ref_price），
        消除除權息或減資當日之假破均線、假回撤與分點擇時假暴賠。
        """
        raw = self.unified_prices(
            code,
            limit,
            include_crash_prices=include_crash_prices,
            since_date=since_date,
            public_quotes_only=public_quotes_only,
        )
        if not raw:
            return []
        d_first, d_last = raw[0]["date"], raw[-1]["date"]
        adjs = [
            dict(r) for r in self.db.execute(
                "SELECT date, factor FROM crash_adj WHERE code=? AND date>? AND date<=? ORDER BY date",
                (str(code).strip(), d_first, d_last),
            )
            if plausible_adj_factor(r["factor"])
        ]
        if not adjs:
            out = []
            for p in raw:
                cp = dict(p)
                c = cp.get("close")
                cp["adj_close"] = c
                cp["adj_high"] = cp.get("high") if cp.get("high") is not None else c
                cp["adj_low"] = cp.get("low") if cp.get("low") is not None else c
                cp["adj_open"] = cp.get("open") if cp.get("open") is not None else c
                out.append(cp)
            return out

        # 對每一日 d，計算 (d, d_last] 期間內發生之連乘還原係數 mult_after
        # 因 p_last = p_d_adj * (報酬)，故向前對齊最新價之歷史還原價 p_d_adj = p_d / mult_after
        out = []
        for p in raw:
            d = p["date"]
            mult_after = 1.0
            for ev in adjs:
                if ev["date"] > d:
                    mult_after *= float(ev["factor"])
            cp = dict(p)
            c = cp.get("close")
            cp["adj_close"] = round(c / mult_after, 4) if (c is not None and mult_after > 0) else c
            h = cp.get("high") if cp.get("high") is not None else c
            l = cp.get("low") if cp.get("low") is not None else c
            o = cp.get("open") if cp.get("open") is not None else c
            cp["adj_high"] = round(h / mult_after, 4) if (h is not None and mult_after > 0) else h
            cp["adj_low"] = round(l / mult_after, 4) if (l is not None and mult_after > 0) else l
            cp["adj_open"] = round(o / mult_after, 4) if (o is not None and mult_after > 0) else o
            out.append(cp)
        return out

    def names(self) -> dict[str, dict]:
        return {r["code"]: dict(r) for r in self.db.execute("SELECT * FROM names")}

    def latest_date(self, table: str) -> str | None:
        r = self.db.execute(f"SELECT MAX(date) FROM {table}").fetchone()
        return r[0] if r else None
