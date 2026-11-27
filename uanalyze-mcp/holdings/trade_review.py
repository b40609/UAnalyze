"""UAnalyze 6.0 個人券商真實對帳單 CSV 唯讀覆盤引擎（`trade_review.py`）× 論點時光機紀律對帳。

設計鐵律：
1. 100% 本機唯讀分析，嚴禁任何實盤下單 API 或券商帳密連線（嚴守個人安全紅線）。
2. 自動辨識台灣主流券商匯出之歷史成交／對帳單 CSV（UTF-8 / UTF-8-SIG / CP950 / Big5 編碼，支援民國與西元日期、股數與張數自動識別）。
3. 採用標準 FIFO（先進先出）批次配對：
   - 精確計算已實現淨損益（扣除手續費與證交稅）、總摩擦成本佔比（Cost Drag）、勝率、賺賠比（Profit Factor）。
   - 診斷行為金融偏誤「處置效應（Disposition Effect）」：比較獲利單平均持有天數 vs 虧損單平均持有天數。
   - 結合本機 `market_quotes` 最新收盤計算未實現損益，並與同期間含息 `0050` 買進持有報酬對照。
4. 獨家串聯 `Thesis Ledger`（論點時光機）：
   - 自動核對每筆進場前或進場當週是否已在論點帳本立下明確研究論點與證偽條件（Kill Switch），
     量化比較「有預先論點之紀律交易」vs「無紀錄之計畫外交易」真實勝率與平均報酬差異。
5. 嚴格標記個人私有層級，對外加密分享頁（`share.py`）100% 隔離不外流。

用法（於 uanalyze-mcp/ 執行）：
  python -X utf8 -m holdings.trade_review path/to/broker_trades.csv
  python -X utf8 -m holdings.trade_review --sample-demo
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import io
import json
import re
import sys
from pathlib import Path
from typing import Any

from .portfolio import PRIVATE
from .store import Store, plausible_adj_factor

DEFAULT_LEDGER_PATH = PRIVATE / "thesis_ledger.json"

_CODE_EXTRACT_RE = re.compile(r"(?<!\d)(00\d{2,4}[A-Za-z]?|[1-9]\d{3})(?!\d)")

_COL_ALIASES = {
    "date": ("成交日期", "交易日期", "日期", "交割日期", "trade_date", "date"),
    "code": ("股票代號", "證券代號", "商品代號", "標的代號", "代號", "股票名稱/代號", "code", "symbol"),
    "name": ("股票名稱", "證券名稱", "商品名稱", "名稱", "name"),
    "side": ("買賣別", "交易類別", "買賣", "方向", "委託類別", "種類", "side", "action"),
    "shares": ("成交股數", "股數", "交易股數", "shares", "qty_shares"),
    "lots": ("成交張數", "張數", "lots"),
    "price": ("成交單價", "成交價", "單價", "價格", "均價", "price"),
    "fee": ("手續費", "費用", "fee", "commission"),
    "tax": ("交易稅", "證交稅", "稅款", "tax"),
    "net_amt": ("淨收付", "淨收付金額", "應收付金額", "交割金額", "net_amount"),
}


def _decode_csv_bytes(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "cp950", "big5"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _parse_any_date(s: str) -> str | None:
    t = str(s or "").strip()
    if not t:
        return None
    t_clean = t.split()[0].replace("年", "/").replace("月", "/").replace("日", "").replace("-", "/").strip("/")
    if "/" in t_clean:
        parts = ["".join(ch for ch in p if ch.isdigit()) for p in t_clean.split("/")]
        if len(parts) >= 3 and all(parts[:3]):
            y, m, d = int(parts[0]), int(parts[1]), int(parts[2])
            if y < 1911:
                y += 1911
            try:
                return dt.date(y, m, d).isoformat()
            except ValueError:
                return None
    digits = "".join(ch for ch in t_clean if ch.isdigit())
    if len(digits) == 8 and digits.startswith(("19", "20")):
        try:
            return dt.date(int(digits[:4]), int(digits[4:6]), int(digits[6:8])).isoformat()
        except ValueError:
            return None
    if len(digits) in (6, 7):
        y = int(digits[:-4]) + 1911
        m, d = int(digits[-4:-2]), int(digits[-2:])
        try:
            return dt.date(y, m, d).isoformat()
        except ValueError:
            return None
    return None


def _parse_num(s: Any) -> float | None:
    if s is None:
        return None
    txt = str(s).strip().replace(",", "").replace("$", "").replace("NT", "").replace("元", "").strip()
    if txt in ("", "-", "--", "N/A"):
        return None
    neg = txt.startswith("(") and txt.endswith(")")
    txt = txt.strip("()")
    try:
        v = float(txt)
        return -v if neg else v
    except ValueError:
        return None


def _normalize_side(s: str) -> str | None:
    """回傳 BUY／SELL（現股與融資）或 SHORT_SELL／SHORT_COVER（融券、借券放空與回補，不納入現股 FIFO）。"""
    t = str(s or "").strip().upper()
    if not t:
        return None
    if any(k in t for k in ("融券", "借券", "券賣", "券買", "SHORT", "COVER")):
        if "賣" in t or ("SHORT" in t and "COVER" not in t):
            return "SHORT_SELL"
        return "SHORT_COVER"
    if any(k in t for k in ("賣", "售", "SELL")) or t in ("S", "-1"):
        return "SELL"
    if any(k in t for k in ("買", "購", "BUY")) or t in ("B", "1", "+1"):
        return "BUY"
    return None


def parse_broker_csv_text(csv_text: str) -> list[dict[str, Any]]:
    """解析台灣各家券商匯出之對帳單 CSV 文字，回傳標準化時間排序成交紀錄。"""
    lines = [ln for ln in csv_text.splitlines() if ln.strip()]
    if not lines:
        return []

    # 略過券商匯出檔頂部常見之帳號／區間說明列，定位真正包含「代號」與「日期」的表頭列
    header_idx = 0
    for idx, ln in enumerate(lines[:15]):
        if any(k in ln for k in ("代號", "symbol", "code")) and any(k in ln for k in ("日期", "date")):
            header_idx = idx
            break

    reader = csv.reader(io.StringIO("\n".join(lines[header_idx:])))
    raw_headers = next(reader, None)
    if not raw_headers:
        return []
    headers = [str(h or "").strip().lower() for h in raw_headers]

    col_map: dict[str, int] = {}
    used_cols: set[int] = set()
    _PRICE_EXCLUDE = ("金", "額", "total", "amount", "value", "net")
    for canonical, aliases in _COL_ALIASES.items():
        al_lowers = [a.lower() for a in aliases]
        # 第一輪：完全相等優先（防止「成交價金」搶配「成交價」）
        for al_l in al_lowers:
            for idx, h in enumerate(headers):
                if idx not in used_cols and h == al_l:
                    col_map[canonical] = idx
                    used_cols.add(idx)
                    break
            if canonical in col_map:
                break
        if canonical in col_map:
            continue
        # 第二輪：子字串退路（單價欄明確排除含「金／額」之總金額欄）
        for al_l in al_lowers:
            for idx, h in enumerate(headers):
                if idx in used_cols:
                    continue
                if canonical == "price" and any(ex in h for ex in _PRICE_EXCLUDE):
                    continue
                if al_l in h:
                    col_map[canonical] = idx
                    used_cols.add(idx)
                    break
            if canonical in col_map:
                break

    required = ("date", "code", "side", "price")
    missing = [k for k in required if k not in col_map]
    if missing:
        raise ValueError(
            f"對帳單 CSV 缺少必要欄位 {missing}（共偵測到 {len(raw_headers)} 欄，請確認包含交易日期、股票代號、買賣別、股數與成交單價）"
        )

    out: list[dict[str, Any]] = []
    for row_seq, row in enumerate(reader):
        if not row or len(row) <= max(col_map[k] for k in required):
            continue
        d_iso = _parse_any_date(row[col_map["date"]])
        if not d_iso:
            continue
        raw_code = str(row[col_map["code"]] or "").strip()
        m_c = _CODE_EXTRACT_RE.search(raw_code)
        code = m_c.group(1) if m_c else raw_code.split()[0]
        if not code:
            continue
        side = _normalize_side(row[col_map["side"]])
        if not side:
            continue
        px = _parse_num(row[col_map["price"]])
        if px is None or px <= 0:
            continue

        shares = None
        if "shares" in col_map and col_map["shares"] < len(row):
            shares = _parse_num(row[col_map["shares"]])
        if (shares is None or shares <= 0) and "lots" in col_map and col_map["lots"] < len(row):
            lots_v = _parse_num(row[col_map["lots"]])
            if lots_v is not None and lots_v > 0:
                shares = lots_v * 1000.0
        if shares is None or shares <= 0:
            continue
        shares_r = round(abs(float(shares)), 4)
        if shares_r <= 0:
            continue

        gross = shares_r * px
        fee = _parse_num(row[col_map["fee"]]) if ("fee" in col_map and col_map["fee"] < len(row)) else None
        tax = _parse_num(row[col_map["tax"]]) if ("tax" in col_map and col_map["tax"] < len(row)) else None
        est_cost = False
        if fee is None:
            fee = max(20.0, round(gross * 0.001425 * 0.6))
            est_cost = True
        else:
            fee = abs(fee)
        if tax is None:
            tax_rate = 0.001 if code.startswith("00") else 0.003
            tax = round(gross * tax_rate) if side == "SELL" else 0.0
            est_cost = True
        else:
            tax = abs(tax)

        name = ""
        if "name" in col_map and col_map["name"] < len(row):
            name = str(row[col_map["name"]] or "").strip()

        out.append({
            "seq": row_seq,
            "date": d_iso,
            "code": code,
            "name": name,
            "side": side,
            "shares": shares_r,
            "price": round(px, 4),
            "fee": round(fee, 2),
            "tax": round(tax, 2),
            "estimated_cost": est_cost,
        })

    # 依日期與原始成交序號穩定排序；券商若由新到舊匯出（首列日期晚於末列），同日內也反轉原始順序，還原實際成交先後
    desc = len(out) >= 2 and out[0]["date"] > out[-1]["date"]
    out.sort(key=lambda x: (x["date"], -x["seq"] if desc else x["seq"]))
    for i, r in enumerate(out):
        r["ord"] = i
    return out


def _load_thesis_by_code(ledger_path: Path | None) -> dict[str, list[dict[str, Any]]]:
    if ledger_path is None or not Path(ledger_path).exists():
        return {}
    try:
        j = json.loads(Path(ledger_path).read_text(encoding="utf-8"))
        entries = j.get("entries") if isinstance(j, dict) else (j if isinstance(j, list) else [])
    except Exception:
        return {}
    out: dict[str, list[dict[str, Any]]] = {}
    for e in entries or []:
        if isinstance(e, dict) and e.get("code"):
            out.setdefault(str(e["code"]).strip(), []).append(e)
    return out


def _extract_kill_switch(th: dict[str, Any] | None) -> Any:
    if not th:
        return None
    ks = th.get("kill_switches")
    if isinstance(ks, list) and ks:
        return "；".join(str(x.get("label") or x) if isinstance(x, dict) else str(x) for x in ks)
    return th.get("kill_switch") or th.get("falsifier") or None


def _apply_share_splits_up_to(
    q: list[dict[str, Any]],
    evs: list[tuple[str, float]],
    up_to_date: str | None,
) -> None:
    """套用區間內發生之股票分割／面額變更／減資換股因子，維持總取得成本（shares * unit_cost）精確守恆。"""
    if not q or not evs or not up_to_date:
        return
    for lot in q:
        last_d = lot.get("last_adj_date") or lot["date"]
        for ev_d, fac in evs:
            if last_d < ev_d <= up_to_date and fac > 0:
                lot["shares"] *= fac
                lot["unit_cost"] /= fac
                lot["entry_price"] /= fac
                last_d = ev_d
        lot["last_adj_date"] = last_d


def analyze_trade_records(
    records: list[dict[str, Any]],
    store: Store | None = None,
    *,
    ledger_path: Path | None = DEFAULT_LEDGER_PATH,
) -> dict[str, Any]:
    """對標準化成交紀錄執行 FIFO 配對、分割減資股數調整、同期 0050 對照與論點紀律覆盤。"""
    if not records:
        return {"ready": False, "reason": "無有效成交紀錄"}

    store = store or Store(readonly=True)
    names_db = store.names()
    thesis_map = _load_thesis_by_code(ledger_path)

    # 僅對純股票分割／面額變更（etf_split, par_split）自動放大庫存股數；減資（capred）與除權息（ex）不亂乘股數防現金減資產生小數幽靈股，改以 all_corp_events 計算含權息總報酬
    split_events: dict[str, list[tuple[str, float]]] = {}
    all_corp_events: dict[str, list[tuple[str, str, float]]] = {}
    for c_adj, d_adj, k_adj, f_adj in store.db.execute(
        "SELECT code, date, kind, factor FROM crash_adj ORDER BY date ASC"
    ):
        if plausible_adj_factor(f_adj):
            c_s, d_s, k_s, f_v = str(c_adj), str(d_adj), str(k_adj or ""), float(f_adj)
            all_corp_events.setdefault(c_s, []).append((d_s, k_s, f_v))
            if k_s in ("etf_split", "par_split"):
                split_events.setdefault(c_s, []).append((d_s, f_v))

    # FIFO 庫存佇列：code -> list of {date, shares, cost_per_share, has_thesis, thesis_summary}
    fifo: dict[str, list[dict[str, Any]]] = {}
    closed_lots: list[dict[str, Any]] = []
    unmatched_sells: list[dict[str, Any]] = []
    total_fee = 0.0
    total_tax = 0.0
    total_gross_turnover = 0.0
    first_buy_date: dict[str, str] = {}

    def _share_changing_events(code_k: str, d_from: str | None, d_to: str | None) -> int:
        """區間 (d_from, d_to] 內會改變實際股數、但本模組未調整股數的公司事件（除權息配股、減資）次數。"""
        if not d_from:
            return 0
        return sum(
            1
            for ev_d, ev_k, _ in all_corp_events.get(code_k, [])
            if ev_k in ("ex", "capred") and d_from < ev_d <= (d_to or "9999-12-31")
        )

    short_excluded: list[dict[str, Any]] = []
    for rec in records:
        if rec["side"] not in ("BUY", "SELL"):
            short_excluded.append({"code": rec["code"], "date": rec["date"], "side": rec["side"], "shares": rec["shares"]})
            continue
        code = rec["code"]
        d_iso = rec["date"]
        sh = float(rec["shares"])
        px = float(rec["price"])
        fee = float(rec["fee"])
        tax = float(rec["tax"])
        total_fee += fee
        total_tax += tax
        total_gross_turnover += sh * px
        nm = rec.get("name") or (names_db.get(code) or {}).get("name") or ""

        if rec["side"] == "BUY":
            first_buy_date.setdefault(code, d_iso)
            # 嚴格檢查買進當日或之前（th_d <= d_iso）是否已在 Thesis Ledger 登記論點，防止事後補寫灌水紀律勝率
            matched_th = None
            for th in thesis_map.get(code, []):
                th_d = str(th.get("created_at") or th.get("date") or "")[:10]
                if th_d and len(th_d) == 10 and th_d <= d_iso:
                    matched_th = th
            unit_cost = (sh * px + fee) / sh
            fifo.setdefault(code, []).append({
                "date": d_iso,
                "last_adj_date": d_iso,
                "name": nm,
                "shares": sh,
                "entry_price": px,
                "unit_cost": unit_cost,
                "has_thesis": matched_th is not None,
                "kill_switch": _extract_kill_switch(matched_th),
            })
        else:
            rem = sh
            q = fifo.get(code, [])
            _apply_share_splits_up_to(q, split_events.get(code, []), d_iso)
            unit_net_proceeds = (sh * px - fee - tax) / sh
            while rem > 1e-6 and q:
                lot = q[0]
                matched = min(rem, lot["shares"])
                pnl_twd = matched * (unit_net_proceeds - lot["unit_cost"])
                cost_basis = matched * lot["unit_cost"]
                ret_pct = (pnl_twd / cost_basis * 100.0) if cost_basis > 0 else 0.0
                hold_days = max(0, (dt.date.fromisoformat(d_iso) - dt.date.fromisoformat(lot["date"])).days)
                ex_cap_mult = 1.0
                corp_cnt = 0
                for ev_d, ev_k, ev_f in all_corp_events.get(code, []):
                    if lot["date"] < ev_d <= d_iso:
                        corp_cnt += 1
                        if ev_k not in ("etf_split", "par_split"):
                            ex_cap_mult *= ev_f
                est_tot_ret = ((unit_net_proceeds * ex_cap_mult / lot["unit_cost"]) - 1.0) * 100.0 if lot["unit_cost"] > 0 else ret_pct
                closed_lots.append({
                    "code": code,
                    "name": nm or lot.get("name") or "",
                    "entry_date": lot["date"],
                    "exit_date": d_iso,
                    "holding_days": hold_days,
                    "shares": round(matched, 2),
                    "entry_price": round(lot["entry_price"], 2),
                    "exit_price": round(px, 2),
                    "net_pnl_twd": round(pnl_twd, 0),
                    "ret_pct": round(ret_pct, 2),
                    "est_total_ret_pct": round(est_tot_ret, 2),
                    "corp_actions_count": corp_cnt,
                    "has_thesis": bool(lot["has_thesis"]),
                    "kill_switch": lot.get("kill_switch"),
                })
                lot["shares"] -= matched
                rem -= matched
                if lot["shares"] <= 1e-6:
                    q.pop(0)
            if rem > 1e-6:
                n_ev = _share_changing_events(code, first_buy_date.get(code), d_iso)
                unmatched_sells.append({
                    "code": code,
                    "name": nm,
                    "sell_date": d_iso,
                    "unmatched_shares": round(rem, 2),
                    "sell_price": round(px, 2),
                    "corp_actions_in_window": n_ev,
                    "note": (
                        f"區間內有 {n_ev} 次除權息或減資，差額股數可能來自無償配股，也可能是匯入區間前的舊庫存；"
                        "本報告未依配股、減資調整股數，請以券商庫存核對（已單獨列出，不計入區間配對損益）"
                        if n_ev
                        else "匯入區間前即持有之舊庫存賣出（已單獨列出，不計入區間配對損益防失真）"
                    ),
                })

    # 未平倉剩餘庫存對照 market_quotes 最新收盤價
    open_positions: list[dict[str, Any]] = []
    unrealized_pnl_total = 0.0
    for code, q in sorted(fifo.items()):
        if not any(x["shares"] > 1e-6 for x in q):
            continue
        row_px = store.db.execute(
            "SELECT date, close FROM market_quotes WHERE code=? AND close>0 ORDER BY date DESC LIMIT 1",
            (code,),
        ).fetchone()
        if not row_px:
            row_px = store.db.execute(
                "SELECT date, close FROM prices WHERE code=? AND close>0 ORDER BY date DESC LIMIT 1",
                (code,),
            ).fetchone()
        last_px = float(row_px[1]) if row_px else None
        last_d = str(row_px[0]) if row_px else None
        _apply_share_splits_up_to(q, split_events.get(code, []), last_d)
        tot_sh = sum(x["shares"] for x in q)
        if tot_sh <= 1e-6:
            continue
        tot_cost = sum(x["shares"] * x["unit_cost"] for x in q)
        avg_cost = tot_cost / tot_sh
        unr_pnl = round(tot_sh * last_px - tot_cost, 0) if last_px is not None else None
        if unr_pnl is not None:
            unrealized_pnl_total += unr_pnl
        open_positions.append({
            "code": code,
            "name": q[0].get("name") or (names_db.get(code) or {}).get("name") or "",
            "first_entry_date": q[0]["date"],
            "shares": round(tot_sh, 2),
            "avg_cost": round(avg_cost, 2),
            "latest_price": round(last_px, 2) if last_px is not None else None,
            "latest_date": last_d,
            "unrealized_pnl_twd": unr_pnl,
            "unrealized_ret_pct": round((last_px / avg_cost - 1.0) * 100.0, 2) if (last_px and avg_cost > 0) else None,
            "has_thesis": any(x["has_thesis"] for x in q),
            **(
                {
                    "corp_actions_since_entry": n_open_ev,
                    "share_count_note": "持有期間有除權息或減資，股數未依配股、減資調整，實際庫存與未實現損益請以券商庫存為準",
                }
                if (n_open_ev := _share_changing_events(code, q[0]["date"], last_d))
                else {}
            ),
        })

    realized_pnl_total = round(sum(x["net_pnl_twd"] for x in closed_lots), 0)
    wins = [x for x in closed_lots if x["net_pnl_twd"] > 0]
    losses = [x for x in closed_lots if x["net_pnl_twd"] <= 0]
    gross_profit = sum(x["net_pnl_twd"] for x in wins)
    gross_loss = abs(sum(x["net_pnl_twd"] for x in losses))
    profit_factor = round(gross_profit / gross_loss, 2) if gross_loss > 0 else (99.0 if gross_profit > 0 else 0.0)

    avg_win_days = round(sum(x["holding_days"] for x in wins) / len(wins), 1) if wins else 0.0
    avg_loss_days = round(sum(x["holding_days"] for x in losses) / len(losses), 1) if losses else 0.0
    disposition_warn = bool(wins and losses and avg_loss_days > avg_win_days * 1.5 and avg_loss_days >= 10)

    # 論點紀律歸因對照（有論點 vs 無論點）
    with_th = [x for x in closed_lots if x["has_thesis"]]
    no_th = [x for x in closed_lots if not x["has_thesis"]]
    discipline_audit = {
        "with_thesis_count": len(with_th),
        "with_thesis_win_rate_pct": round(sum(1 for x in with_th if x["net_pnl_twd"] > 0) / len(with_th) * 100.0, 1) if with_th else None,
        "with_thesis_avg_ret_pct": round(sum(x["ret_pct"] for x in with_th) / len(with_th), 2) if with_th else None,
        "without_thesis_count": len(no_th),
        "without_thesis_win_rate_pct": round(sum(1 for x in no_th if x["net_pnl_twd"] > 0) / len(no_th) * 100.0, 1) if no_th else None,
        "without_thesis_avg_ret_pct": round(sum(x["ret_pct"] for x in no_th) / len(no_th), 2) if no_th else None,
    }

    # 同期含息 0050 買進持有基準報酬
    d_start = records[0]["date"]
    d_end = records[-1]["date"]
    bm_0050_ret_pct = None
    px50 = [
        dict(r)
        for r in store.db.execute(
            "SELECT date, close FROM market_quotes WHERE code='0050' AND date>=? AND date<=? AND close>0 ORDER BY date",
            (d_start, d_end),
        )
    ]
    if len(px50) < 2:
        px50 = [
            dict(r)
            for r in store.db.execute(
                "SELECT date, close FROM prices WHERE code='0050' AND date>=? AND date<=? AND close>0 ORDER BY date",
                (d_start, d_end),
            )
        ]
    bm_0050_price_ret_pct = None
    if len(px50) >= 2:
        mult = 1.0
        split_50 = 1.0
        for fac, k50 in store.db.execute(
            "SELECT factor, kind FROM crash_adj WHERE code='0050' AND date>? AND date<=?",
            (px50[0]["date"], px50[-1]["date"]),
        ):
            if plausible_adj_factor(fac):
                mult *= float(fac)
                if str(k50 or "") in ("etf_split", "par_split"):
                    split_50 *= float(fac)
        bm_0050_ret_pct = round((float(px50[-1]["close"]) * mult / float(px50[0]["close"]) - 1.0) * 100.0, 2)
        bm_0050_price_ret_pct = round((float(px50[-1]["close"]) * split_50 / float(px50[0]["close"]) - 1.0) * 100.0, 2)

    return {
        "ready": True,
        "period": {"from": d_start, "to": d_end, "raw_fills": len(records)},
        "summary": {
            "closed_lots_count": len(closed_lots),
            "win_rate_pct": round(len(wins) / len(closed_lots) * 100.0, 1) if closed_lots else 0.0,
            "profit_factor": profit_factor,
            "realized_net_pnl_twd": realized_pnl_total,
            "unrealized_pnl_twd": round(unrealized_pnl_total, 0),
            "total_fee_twd": round(total_fee, 0),
            "total_tax_twd": round(total_tax, 0),
            "friction_cost_twd": round(total_fee + total_tax, 0),
            "friction_to_turnover_bps": round((total_fee + total_tax) / total_gross_turnover * 10000.0, 1) if total_gross_turnover > 0 else 0.0,
            "avg_win_holding_days": avg_win_days,
            "avg_loss_holding_days": avg_loss_days,
            "disposition_effect_flag": disposition_warn,
            "disposition_note": (
                f"警示：虧損部位平均抱 {avg_loss_days} 天，明顯長於獲利部位之 {avg_win_days} 天（典型處置效應：太早結利、凹單抱虧）。"
                if disposition_warn
                else "持有天數結構正常（未出現明顯凹單長抱虧損而過早結利之失衡）。"
            ),
            "same_period_0050_ret_pct": bm_0050_ret_pct,
            "same_period_0050_price_ret_pct": bm_0050_price_ret_pct,
        },
        "discipline_audit": discipline_audit,
        "open_positions": open_positions,
        "closed_lots": list(reversed(closed_lots[-300:])),
        "unmatched_prior_sells": unmatched_sells,
        "excluded_short_trades": short_excluded,
        "limitations": [
            *(
                [f"有 {len(short_excluded)} 筆融券或借券（放空、回補）成交不納入現股 FIFO 損益，請另行核對。"]
                if short_excluded
                else []
            ),
            "帳面交割損益（net_pnl_twd）依 CSV 成交紀錄採 FIFO 核算（不含另匯銀行之現金股利與無償配股撥入）；若持有期間有除權息或減資，已於單筆標註 corp_actions_count 並附含權息還原報酬 est_total_ret_pct，基準亦並陳含息與不含息 0050。",
            "若原始 CSV 未提供手續費或證交稅欄位，系統以公定費率 6 折與 0.3%（ETF 為 0.1%）證交稅保守估算並標註 estimated_cost。",
        ],
        "disclaimer": "※ 本模組為個人歷史交割紀錄之客觀唯讀事後覆盤工具，不執行任何交易指令，亦不構成投資建議。",
    }


def review_csv_files(paths: list[Path], store: Store | None = None, *, ledger_path: Path | None = DEFAULT_LEDGER_PATH) -> dict[str, Any]:
    all_recs: list[dict[str, Any]] = []
    seen_keys: set[tuple] = set()
    for f_idx, p in enumerate(paths):
        raw = Path(p).read_bytes()
        recs = parse_broker_csv_text(_decode_csv_bytes(raw))
        for r in recs:
            r["file_idx"] = f_idx
        per_file_occ: dict[tuple, int] = {}
        for r in recs:
            base_k = (r["date"], r["code"], r["side"], r["shares"], r["price"])
            occ = per_file_occ.get(base_k, 0) + 1
            per_file_occ[base_k] = occ
            dedup_k = (*base_k, occ)
            if dedup_k not in seen_keys:
                seen_keys.add(dedup_k)
                all_recs.append(r)
    all_recs.sort(key=lambda x: (x["date"], x.get("file_idx", 0), x.get("ord", x["seq"])))
    return analyze_trade_records(all_recs, store=store, ledger_path=ledger_path)


SAMPLE_DEMO_CSV = """成交日期,股票代號,股票名稱,買賣別,成交股數,成交單價,手續費,交易稅
2026/02/10,2330,台積電,買進,1000,1100,940,0
2026/05/18,2330,台積電,賣出,1000,1450,1240,4350
2026/03/05,3017,奇鋐,買進,1000,620,530,0
2026/08/20,3017,奇鋐,賣出,1000,780,667,2340
2026/04/12,2603,長榮,買進,2000,215,368,0
2026/10/15,2603,長榮,賣出,2000,192,328,1152
"""


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="UAnalyze 6.0 個人券商對帳單 CSV 唯讀覆盤引擎")
    ap.add_argument("files", nargs="*", help="一或多個券商匯出之歷史成交 CSV 檔案路徑")
    ap.add_argument("--sample-demo", action="store_true", help="以內建範例 CSV 示範覆盤輸出結構")
    args = ap.parse_args(argv)

    st = Store(readonly=True)
    if args.sample_demo:
        recs = parse_broker_csv_text(SAMPLE_DEMO_CSV)
        res = analyze_trade_records(recs, store=st)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if not args.files:
        ap.error("請指定至少一個 CSV 檔案路徑，或使用 --sample-demo")
    res = review_csv_files([Path(p) for p in args.files], store=st)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
