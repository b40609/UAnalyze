"""效能閘門：全市場基本面寬表這條路徑的硬預算，超標就回非 0（夜間衝刺階段 D，2026-12-09）。

為什麼要有：選股、同業 PK、策略路由每次呼叫都先要這張寬表，正式資料庫上原本每次重算約 7 秒，
MCP 工具一個呼叫一個行程，所以每問一次就等一次。加了磁碟快取之後第二次起不到 0.1 秒；
這支閘門確保之後的改動不會把它悄悄改回去。

量什麼（同一份資料、同一個量法）：
  冷：關掉快取重算一次的秒數（兩次取小）。
  暖：快取已存在時讀回的秒數（三次取中位數）。
  端到端：`bridge.py` 子行程跑一次 `uanalyze_market_screen` 的秒數，含啟動 python（兩次取小）。
預算：暖 <= 1.0 秒、暖至少比冷快 5 倍、端到端 <= 5.0 秒、冷 <= 30 秒（只擋卡死）。
「快 5 倍」是相對值，機器忙的時候冷暖一起變慢，不會誤判；另外三個絕對值留了十倍以上的餘裕。

用法（在 uanalyze-mcp 資料夾）：
  python -X utf8 perf_gate.py              # 在暫存資料夾造一份全市場規模的合成資料庫來量，完全離線
  python -X utf8 perf_gate.py --db <資料庫檔>   # 量指定的資料庫（會在它旁邊留下 .fund_cache 快取，和平常查詢一樣）
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

WARM_BUDGET_S = 1.0
MIN_SPEEDUP = 5.0
BRIDGE_BUDGET_S = 5.0
COLD_BUDGET_S = 30.0

SYNTH_CODES = 2000
SYNTH_MONTHS = 200
SYNTH_QUARTERS = 44
SYNTH_DAYS = 70


def build_synthetic_db(path: Path, *, codes: int = SYNTH_CODES, months: int = SYNTH_MONTHS,
                       quarters: int = SYNTH_QUARTERS, days: int = SYNTH_DAYS) -> Path:
    """造一份列數與正式庫同量級的資料庫（月營收約 40 萬列、季報約 9 萬列）；數字是固定公式，不用亂數。"""
    from holdings.store import Store

    Store(path).db.close()  # 建好全部資料表
    code_list = [f"{1101 + i:04d}" for i in range(codes)]
    ym = [f"{2010 + (4 + m) // 12:04d}-{(4 + m) % 12 + 1:02d}" for m in range(months)]
    qs = [f"{2016 + q // 4}Q{q % 4 + 1}" for q in range(quarters)]
    day_list = [f"2026-{9 + d // 28:02d}-{d % 28 + 1:02d}" for d in range(days)]
    industries = ("半導體業", "電子零組件業", "電腦及週邊設備業", "其他電子業", "化學工業", "建材營造", "電子通路業")
    con = sqlite3.connect(str(path))
    try:
        con.executemany("INSERT INTO names VALUES (?,?,?)",
                        [(c, "sii" if i % 3 else "otc", f"合成{c}") for i, c in enumerate(code_list)])
        con.executemany(
            "INSERT INTO revenue VALUES (?,?,?,?,?,?,?,?)",
            ((c, m, 1000.0 + (i % 97) * 13 + j * (1 + i % 5) + (j % 12) * 7, float((i + j) % 60 - 15),
              float((i * 3 + j) % 21 - 10), float((i + j * 2) % 50 - 10), industries[i % len(industries)], "synth")
             for i, c in enumerate(code_list) for j, m in enumerate(ym)))
        fm_cols = [r[1] for r in con.execute("PRAGMA table_info(fin_market)")]

        def fm_row(i: int, c: str, k: int, q: str) -> tuple:
            rev = 5000.0 + (i % 211) * 40 + k * (20 + i % 7)
            gross = rev * (0.18 + (i % 23) * 0.01)
            opex = rev * (0.06 + (i % 5) * 0.01)
            op_inc = gross - opex
            non_op = rev * 0.005 * ((i % 9) - 3)
            pretax = op_inc + non_op
            net = pretax * 0.8
            ta = rev * (4.0 + (i % 4))
            row = {
                "code": c, "date": q, "market": "sii" if i % 3 else "otc", "sector_type": "general",
                "revenue_q": rev, "cogs_q": rev - gross, "gross_q": gross, "opex_q": opex, "op_inc_q": op_inc,
                "non_op_q": non_op, "pretax_q": pretax, "net_parent_q": net, "eps_q": round(net / 4000.0, 2),
                "current_assets": ta * 0.5, "non_current_assets": ta * 0.5, "total_assets": ta,
                "current_liab": ta * 0.2, "non_current_liab": ta * 0.1, "total_liab": ta * 0.3,
                "share_capital": 40000.0, "equity_parent": ta * 0.68, "equity_total": ta * 0.7,
                "nav_per_share": round(ta * 0.68 / 4000.0, 2), "src": "synth",
            }
            return tuple(row.get(col) for col in fm_cols)

        con.executemany(f"INSERT INTO fin_market VALUES ({','.join('?' * len(fm_cols))})",
                        (fm_row(i, c, k, q) for i, c in enumerate(code_list) for k, q in enumerate(qs)))
        con.executemany("INSERT INTO per VALUES (?,?,?,?,?,?)",
                        [(c, day_list[-1], 8.0 + i % 30, 1.0 + (i % 40) / 10.0, (i % 60) / 10.0, "synth")
                         for i, c in enumerate(code_list)])
        con.executemany("INSERT INTO insti VALUES (?,?,?,?,?,?,?)",
                        ((c, d, float((i + j) % 400 - 200), float((i * 2 + j) % 90 - 45), 0.0, 0.0, "synth")
                         for i, c in enumerate(code_list) for j, d in enumerate(day_list[-60:])))
        mq_cols = [r[1] for r in con.execute("PRAGMA table_info(market_quotes)")]

        def mq_row(i: int, c: str, j: int, d: str) -> tuple:
            close = 20.0 + (i % 300) + j * 0.1
            row = {"code": c, "date": d, "market": "sii", "open": close, "high": close, "low": close,
                   "close": close, "volume": 1000.0, "src": "synth"}
            return tuple(row.get(col) for col in mq_cols)

        con.executemany(f"INSERT INTO market_quotes VALUES ({','.join('?' * len(mq_cols))})",
                        (mq_row(i, c, j, d) for i, c in enumerate(code_list) for j, d in enumerate(day_list)))
        con.commit()
    finally:
        con.close()
    return path


def measure(db: Path) -> dict[str, float]:
    """量冷、暖、端到端三個數字（秒）。快取寫在資料庫旁邊的 .fund_cache。

    本函式自己只開唯讀連線；端到端那一段的 bridge.py 子行程開的是一般連線（和正式呼叫一樣），
    所以設成關閉時不把 -wal 併回主檔，免得光是量測就改寫資料庫主檔。要量正式資料仍請對複本跑。"""
    from holdings import fundamentals as F
    from holdings.store import Store

    def once(cache: str) -> tuple[float, int]:
        old = os.environ.get("UANALYZE_DISABLE_DISK_CACHE")
        os.environ["UANALYZE_DISABLE_DISK_CACHE"] = "0" if cache == "on" else "1"
        st = Store(db, readonly=True)
        try:
            t0 = time.perf_counter()
            universe, _ = F.compute_market_fundamentals(st)
            return time.perf_counter() - t0, len(universe)
        finally:
            st.db.close()
            if old is None:
                os.environ.pop("UANALYZE_DISABLE_DISK_CACHE", None)
            else:
                os.environ["UANALYZE_DISABLE_DISK_CACHE"] = old

    cold = min(once("off")[0] for _ in range(2))
    once("on")  # 暖機：存下快取
    warm_runs = [once("on") for _ in range(3)]
    warm = statistics.median(t for t, _ in warm_runs)
    env = dict(os.environ, UANALYZE_DB_PATH=str(db), UANALYZE_DISABLE_DISK_CACHE="0",
               UANALYZE_SQLITE_NO_CKPT_ON_CLOSE="1", UANALYZE_DOTENV="0", UANALYZE_WINCRED="0", PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    payload = json.dumps({"tool": "uanalyze_market_screen", "args": {"strategy": "roic_moat", "limit": 20, "format": "json"}})
    bridge_runs = []
    for _ in range(2):
        t0 = time.perf_counter()
        proc = subprocess.run([sys.executable, "-X", "utf8", str(HERE / "bridge.py")], input=payload, text=True,
                              encoding="utf-8", capture_output=True, timeout=300, env=env, check=False)
        bridge_runs.append(time.perf_counter() - t0)
        size = (json.loads(proc.stdout).get("universe_meta") or {}).get("universe_size") if proc.returncode == 0 else None
        if size != warm_runs[0][1]:  # 端到端量到的必須是同一份寬表，不是報錯後的空殼輸出
            raise RuntimeError(f"bridge.py 沒有正常回傳：exit {proc.returncode} 檔數 {size} {proc.stderr[-300:]}")
    return {"cold_s": cold, "warm_s": warm, "bridge_s": min(bridge_runs), "universe": float(warm_runs[0][1])}


def evaluate(m: dict[str, float]) -> list[str]:
    """回傳超標的項目（空清單 = 過關）。"""
    over: list[str] = []
    if m["warm_s"] > WARM_BUDGET_S:
        over.append(f"暖 {m['warm_s']:.3f} 秒 > 預算 {WARM_BUDGET_S} 秒")
    if m["cold_s"] < m["warm_s"] * MIN_SPEEDUP:
        over.append(f"暖只比冷快 {m['cold_s'] / max(m['warm_s'], 1e-9):.1f} 倍 < 預算 {MIN_SPEEDUP} 倍（快取沒有生效？）")
    if m["bridge_s"] > BRIDGE_BUDGET_S:
        over.append(f"端到端 {m['bridge_s']:.2f} 秒 > 預算 {BRIDGE_BUDGET_S} 秒")
    if m["cold_s"] > COLD_BUDGET_S:
        over.append(f"冷 {m['cold_s']:.2f} 秒 > 預算 {COLD_BUDGET_S} 秒")
    return over


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="UAnalyze 效能閘門（全市場基本面寬表）")
    ap.add_argument("--db", help="要量的資料庫檔；不給就造一份合成資料庫")
    a = ap.parse_args(argv)
    with tempfile.TemporaryDirectory() as td:
        if a.db:
            db = Path(a.db)
        else:
            t0 = time.perf_counter()
            db = build_synthetic_db(Path(td) / "market.db")
            print(f"合成資料庫：{SYNTH_CODES} 檔 × 月營收 {SYNTH_MONTHS} 個月、季報 {SYNTH_QUARTERS} 季（造資料 {time.perf_counter() - t0:.1f} 秒）")
        m = measure(db)
    over = evaluate(m)
    print(f"冷 {m['cold_s']:.2f} 秒｜暖 {m['warm_s']:.3f} 秒（快 {m['cold_s'] / max(m['warm_s'], 1e-9):.0f} 倍）｜"
          f"bridge 端到端 {m['bridge_s']:.2f} 秒｜{int(m['universe'])} 檔")
    for line in over:
        print("超標：" + line)
    print("效能閘門：" + ("未過" if over else "通過"))
    return 1 if over else 0


if __name__ == "__main__":
    sys.exit(main())
