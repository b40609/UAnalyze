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
import math
import random
import re
import sys
from pathlib import Path
from typing import Any

from .judgement import TAIPEI, intact
from .portfolio import PRIVATE
from .store import Store, plausible_adj_factor

DEFAULT_LEDGER_PATH = PRIVATE / "data" / "thesis_ledger.json"
_LEGACY_LEDGER_PATH = PRIVATE / "thesis_ledger.json"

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
    "trade_id": ("成交序號", "trade_id"),
    "order_id": ("委託書號", "委託單號", "網路單號", "單號", "order_id", "order_no"),
}


class ParsedTradeList(list):
    """繼承原生 list 以維持 100% 向後相容，同時攜帶 CSV 解析階段之被拒列與重複列統計供 fail-closed 閘門攔截。"""

    def __init__(self, items: Any = (), *, rejected_rows: int = 0, duplicate_rows: int = 0) -> None:
        super().__init__(items)
        self.rejected_rows = int(rejected_rows)
        self.duplicate_rows = int(duplicate_rows)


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
        if not math.isfinite(v):
            return None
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


def parse_broker_csv_with_stats(csv_text: str) -> tuple[ParsedTradeList, dict[str, int]]:
    """解析台灣各家券商匯出之對帳單 CSV 文字，回傳 (標準化成交紀錄 ParsedTradeList, {"rejected_rows": ..., "duplicate_rows": ...})。"""
    lines = [ln for ln in csv_text.splitlines() if ln.strip()]
    if not lines:
        empty_res = ParsedTradeList([], rejected_rows=0, duplicate_rows=0)
        return empty_res, {"rejected_rows": 0, "duplicate_rows": 0}

    # 略過券商匯出檔頂部常見之帳號／區間說明列，定位真正包含「代號」與「日期」的表頭列
    header_idx = 0
    for idx, ln in enumerate(lines[:15]):
        if any(k in ln for k in ("代號", "symbol", "code")) and any(k in ln for k in ("日期", "date")):
            header_idx = idx
            break

    reader = csv.reader(io.StringIO("\n".join(lines[header_idx:])))
    raw_headers = next(reader, None)
    if not raw_headers:
        empty_res = ParsedTradeList([], rejected_rows=0, duplicate_rows=0)
        return empty_res, {"rejected_rows": 0, "duplicate_rows": 0}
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
        if canonical in col_map or canonical == "trade_id":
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
    rejected_rows = 0
    duplicate_rows = 0
    seen_fill_keys: set[tuple[Any, ...]] = set()
    max_req_col = max(col_map[k] for k in required)
    _FOOTER_PREFIXES = ("合計", "總計", "小計", "total", "subtotal", "備註", "說明", "注意事項")

    for row_seq, row in enumerate(reader):
        if not row or not any(str(c or "").strip() for c in row):
            continue
        d_cell = str(row[col_map["date"]] if col_map["date"] < len(row) else "").strip()
        c_cell = str(row[col_map["code"]] if col_map["code"] < len(row) else "").strip()
        if d_cell.lower() == headers[col_map["date"]] and c_cell.lower() == headers[col_map["code"]]:
            continue
        first_nonempty = next((str(c or "").strip() for c in row if str(c or "").strip()), "")
        if first_nonempty.lower().startswith(_FOOTER_PREFIXES) and not _parse_any_date(d_cell):
            continue
        if len(row) <= max_req_col:
            rejected_rows += 1
            continue
        d_iso = _parse_any_date(d_cell)
        if not d_iso:
            rejected_rows += 1
            continue
        raw_code = c_cell
        if not raw_code:
            rejected_rows += 1
            continue
        m_c = _CODE_EXTRACT_RE.search(raw_code)
        code = m_c.group(1) if m_c else (raw_code.split()[0] if raw_code.split() else "")
        if not code:
            rejected_rows += 1
            continue
        side = _normalize_side(row[col_map["side"]])
        if not side:
            rejected_rows += 1
            continue
        px = _parse_num(row[col_map["price"]])
        if px is None or px <= 0:
            rejected_rows += 1
            continue

        shares = None
        if "shares" in col_map and col_map["shares"] < len(row):
            shares = _parse_num(row[col_map["shares"]])
        if (shares is None or shares <= 0) and "lots" in col_map and col_map["lots"] < len(row):
            lots_v = _parse_num(row[col_map["lots"]])
            if lots_v is not None and lots_v > 0:
                shares = lots_v * 1000.0
        if shares is None or shares <= 0:
            rejected_rows += 1
            continue
        shares_r = round(abs(float(shares)), 4)
        if shares_r <= 0:
            rejected_rows += 1
            continue

        oid = ""
        if "order_id" in col_map and col_map["order_id"] < len(row):
            oid = str(row[col_map["order_id"]] or "").strip()
        trade_col = col_map.get("trade_id")
        trade_id = row[trade_col].strip() if trade_col is not None and trade_col < len(row) else ""
        if trade_id:
            dup_k = (d_iso, code, side, shares_r, round(px, 4), oid, trade_id)
            if dup_k in seen_fill_keys:
                duplicate_rows += 1
                continue
            seen_fill_keys.add(dup_k)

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
            "order_id": oid,
            "trade_id": trade_id,
        })

    # 依日期與原始成交序號穩定排序；券商若由新到舊匯出（首列日期晚於末列），同日內也反轉原始順序，還原實際成交先後
    desc = len(out) >= 2 and out[0]["date"] > out[-1]["date"]
    out.sort(key=lambda x: (x["date"], -x["seq"] if desc else x["seq"]))
    for i, r in enumerate(out):
        r["ord"] = i
    parsed_list = ParsedTradeList(out, rejected_rows=rejected_rows, duplicate_rows=duplicate_rows)
    return parsed_list, {"rejected_rows": rejected_rows, "duplicate_rows": duplicate_rows}


def parse_broker_csv_text(csv_text: str) -> ParsedTradeList:
    """解析台灣各家券商匯出之對帳單 CSV 文字，回傳標準化時間排序成交紀錄（自帶 rejected_rows / duplicate_rows 屬性）。"""
    return parse_broker_csv_with_stats(csv_text)[0]


def _load_thesis_by_code(ledger_path: Path | None) -> dict[str, list[dict[str, Any]]]:
    if ledger_path is None:
        return {}
    p = Path(ledger_path)
    if not p.exists():
        # 向後相容：若使用預設路徑且新路徑尚無檔案，自動嘗試舊位置 private/thesis_ledger.json
        if p == DEFAULT_LEDGER_PATH and _LEGACY_LEDGER_PATH.exists():
            p = _LEGACY_LEDGER_PATH
        else:
            return {}
    try:
        j = json.loads(p.read_text(encoding="utf-8"))
        entries = j.get("entries") if isinstance(j, dict) else (j if isinstance(j, list) else [])
    except (OSError, json.JSONDecodeError, ValueError):
        return {}
    out: dict[str, list[dict[str, Any]]] = {}
    for e in entries or []:
        if isinstance(e, dict) and e.get("code"):
            group = out.setdefault(str(e["code"]).strip(), [])
            if not intact(e):
                group.append({})  # 無法確認版本，不歸因
                continue
            group.extend(e.get("history") or [])
            group.append(e)
    return out


def _match_thesis(cards, trade_day):
    """成交只精確到日。同日、時間缺漏或最新紀錄並列時不猜歸屬。"""
    candidates = []
    for card in cards:
        raw = card.get("recorded_at") or card.get("created_at") or card.get("date")
        try:
            stamp = dt.datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except ValueError:
            return None, "unknown"
        if stamp.tzinfo is not None:
            stamp = stamp.astimezone(TAIPEI)
        day = stamp.date().isoformat()
        if day == trade_day:
            return None, "unknown"
        if day < trade_day:
            candidates.append((day, stamp.replace(tzinfo=None), len(str(raw)) > 10, card))
    if not candidates:
        return None, "none"
    latest = max(c[0] for c in candidates)
    same_day = [c for c in candidates if c[0] == latest]
    if len(same_day) > 1 and not all(c[2] for c in same_day):
        return None, "unknown"
    last = max(c[1] for c in same_day)
    matches = [c[3] for c in same_day if c[1] == last]
    return (matches[0], "matched") if len(matches) == 1 else (None, "unknown")


def _extract_rule_ids(th: dict[str, Any] | None) -> list[str]:
    if not th:
        return []
    raw = th.get("rule_ids")
    if isinstance(raw, str):
        items = [x.strip() for x in raw.replace("，", ",").split(",")]
    elif isinstance(raw, (list, tuple, set)):
        items = [str(x).strip() for x in raw]
    else:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for it in items:
        if it and it not in seen:
            seen.add(it)
            out.append(it)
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


# ── S-UA-2 交割單統計顯著性檢定、單一時序樣本外驗證與 KOL 宣稱驗算（純標準庫） ──

VERDICT_LEVELS: tuple[str, ...] = (
    "gambling",
    "insufficient",
    "luck_suspected",
    "fragile_edge",
    "statistical_edge",
)

VERDICT_DISPLAY: dict[str, str] = {
    "gambling": "負期望結構（賭博型態）",
    "insufficient": "樣本或完整性不足",
    "luck_suspected": "疑似隨機運氣",
    "fragile_edge": "脆弱優勢",
    "statistical_edge": "具統計顯著正期望",
}

P_VALUE_SEMANTICS_NOTE = (
    "單尾 p 值僅代表「在真實平均每筆損益 <= 0 之虛無假設下，純靠抽樣波動出現至少與觀察值同樣高平均損益之尾端機率」；"
    "嚴禁解讀為「獲利來自運氣的機率」或「真實存在優勢的機率」。"
)

DELIBERATE_OMISSIONS: tuple[str, ...] = (
    "不對單一策略標籤或單一論點子集認證統計優勢（防止多重比較未校正將隨機波動誤判為優勢）",
    "不做班佛定律（Benford's Law）檢驗",
    "不輸出未校準之詐騙機率百分比或信心儀表",
    "不輸出個人化部位比例建議或未來報酬投射",
)

_Z_ALPHA_005 = 1.6449
_Z_POWER_080 = 0.8416
_MAX_BOOTSTRAP_DRAWS = 20_000_000
_WORLD_GDP_TWD_SCALE = 3.5e15
_TW_CODE_RE = re.compile(r"^(00\d{2,4}[A-Za-z]?|[1-9]\d{3,5}[A-Za-z]?)$")


def _sanitize_json_floats(obj: Any) -> Any:
    """遞迴將非有限浮點數（inf / -inf / nan）轉為 None，確保嚴格 JSON 相容。"""
    if isinstance(obj, float) and not math.isfinite(obj):
        return None
    if isinstance(obj, dict):
        return {k: _sanitize_json_floats(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json_floats(x) for x in obj]
    return obj


def _finite_float_list(values: Any, *, label: str = "pnls") -> list[float]:
    out: list[float] = []
    for idx, v in enumerate(values):
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)):
            raise ValueError(f"{label}[{idx}] 必須為有限數值")
        out.append(float(v))
    return out


def _normal_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _z_from_prob(prob: float) -> float:
    lo, hi = -6.0, 6.0
    for _ in range(80):
        mid = (lo + hi) / 2.0
        if _normal_cdf(mid) < prob:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2.0


def _betacf(a: float, b: float, x: float, *, max_iter: int = 200, eps: float = 1e-12) -> float:
    tiny = 1e-30
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < tiny:
        d = tiny
    d = 1.0 / d
    h = d
    for m in range(1, max_iter + 1):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < tiny:
            d = tiny
        c = 1.0 + aa / c
        if abs(c) < tiny:
            c = tiny
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < tiny:
            d = tiny
        c = 1.0 + aa / c
        if abs(c) < tiny:
            c = tiny
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < eps:
            break
    return h


def _reg_incomplete_beta(x: float, a: float, b: float) -> float:
    """正則化不完全 beta 函數 I_x(a, b)（純標準庫 Lentz 連分數展開）。"""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    ln_beta = math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b)
    front = math.exp(ln_beta + a * math.log(x) + b * math.log(1.0 - x))
    if x < (a + 1.0) / (a + b + 2.0):
        return front * _betacf(a, b, x) / a
    return 1.0 - front * _betacf(b, a, 1.0 - x) / b


def _student_t_sf(t_stat: float, df: int) -> float:
    """Student-t 分布單尾存活函數 P(T > t_stat)。"""
    if df <= 0:
        return 1.0
    if t_stat == 0.0:
        return 0.5
    if math.isinf(t_stat):
        return 0.0 if t_stat > 0 else 1.0
    x = df / (df + t_stat * t_stat)
    ib = _reg_incomplete_beta(x, df / 2.0, 0.5)
    return 0.5 * ib if t_stat > 0 else 1.0 - 0.5 * ib


def test_expectancy_significance(
    pnls: list[float],
    *,
    n_bootstrap: int = 5000,
    alpha: float = 0.05,
    seed: int = 1234,
) -> dict[str, Any]:
    """檢定每筆已平倉淨損益期望值是否顯著大於 0（t 檢定 ＋ 置中 Bootstrap 雙重 p < alpha）。"""
    if isinstance(alpha, bool) or not isinstance(alpha, (int, float)) or not (0.0 < float(alpha) < 1.0):
        raise ValueError(f"alpha 必須介於 0 與 1 之間，收到 {alpha!r}")
    if isinstance(n_bootstrap, bool) or not isinstance(n_bootstrap, int) or n_bootstrap < 1:
        raise ValueError(f"n_bootstrap 必須為正整數，收到 {n_bootstrap!r}")
    arr = _finite_float_list(pnls, label="pnls")
    n = len(arr)
    if n == 0:
        return {
            "n": 0, "mean": 0.0, "std": 0.0, "t_stat": 0.0,
            "p_value_t": 1.0, "p_value_bootstrap": 1.0,
            "ci_low": 0.0, "ci_high": 0.0, "is_significant": False,
            "alpha": float(alpha), "p_value_semantics": P_VALUE_SEMANTICS_NOTE,
        }
    mean = math.fsum(arr) / n
    if n < 2:
        return {
            "n": n, "mean": round(mean, 4), "std": 0.0, "t_stat": 0.0,
            "p_value_t": 1.0, "p_value_bootstrap": 1.0,
            "ci_low": round(mean, 4), "ci_high": round(mean, 4), "is_significant": False,
            "alpha": float(alpha), "p_value_semantics": P_VALUE_SEMANTICS_NOTE,
        }

    eff_boot = max(1000, _MAX_BOOTSTRAP_DRAWS // n) if (n * n_bootstrap > _MAX_BOOTSTRAP_DRAWS) else n_bootstrap
    var = math.fsum((v - mean) ** 2 for v in arr) / (n - 1)
    std = math.sqrt(var)
    se = std / math.sqrt(n) if std > 0 else 0.0
    if se > 0:
        t_stat = mean / se
        p_t = _student_t_sf(t_stat, n - 1)
    else:
        t_stat = math.inf if mean > 0 else (-math.inf if mean < 0 else 0.0)
        p_t = 0.0 if mean > 0 else 1.0

    # 置中重抽樣（Shift Method）：將樣本平移至 H0（均值 0）世界後有放回抽樣，並採 (k+1)/(B+1) 修正
    rng = random.Random(seed)
    shifted = [v - mean for v in arr]
    boot_means: list[float] = []
    n_ge_obs = 0
    for _ in range(eff_boot):
        bm0 = math.fsum(rng.choices(shifted, k=n)) / n
        if bm0 >= mean:
            n_ge_obs += 1
        boot_means.append(bm0 + mean)
    boot_means.sort()
    p_boot = (n_ge_obs + 1) / (eff_boot + 1)

    lo_idx = int((alpha / 2.0) * eff_boot)
    hi_idx = min(int((1.0 - alpha / 2.0) * eff_boot), eff_boot - 1)
    ci_low = boot_means[lo_idx]
    ci_high = boot_means[hi_idx]
    is_sig = bool((mean > 0.0) and (p_t < alpha) and (p_boot < alpha))

    return _sanitize_json_floats({
        "n": n,
        "mean": round(mean, 2),
        "std": round(std, 2),
        "t_stat": round(t_stat, 4) if math.isfinite(t_stat) else None,
        "p_value_t": round(p_t, 6),
        "p_value_bootstrap": round(p_boot, 6),
        "ci_low": round(ci_low, 2),
        "ci_high": round(ci_high, 2),
        "is_significant": is_sig,
        "alpha": float(alpha),
        "n_bootstrap_used": eff_boot,
        "p_value_semantics": P_VALUE_SEMANTICS_NOTE,
    })


def required_sample_size_from_pnls(
    pnls: list[float], *, alpha: float = 0.05, power: float = 0.80
) -> int | None:
    """依真實損益樣本變異估算達到單尾 alpha 與檢定力 power 所需之最少交易筆數；期望值 <= 0 時回傳 None。"""
    arr = _finite_float_list(pnls, label="pnls")
    n = len(arr)
    if n < 2:
        return None
    mean = math.fsum(arr) / n
    if mean <= 0.0:
        return None
    var = math.fsum((v - mean) ** 2 for v in arr) / (n - 1)
    std = math.sqrt(var)
    if std == 0.0:
        return 30
    z_a = _Z_ALPHA_005 if abs(alpha - 0.05) <= 1e-12 else _z_from_prob(1.0 - alpha)
    z_p = _Z_POWER_080 if abs(power - 0.80) <= 1e-12 else _z_from_prob(power)
    need = ((z_a + z_p) * std / mean) ** 2
    return max(30, int(math.ceil(need)))


def required_sample_size_binomial(win_rate: float, payoff_ratio: float) -> int | None:
    """僅提供勝率與盈虧比（無逐筆損益離散度）時之二項近似所需樣本數下限；期望 <= 0 回傳 None。"""
    if win_rate <= 0.0 or win_rate >= 1.0 or payoff_ratio <= 0.0 or math.isinf(payoff_ratio):
        return 100
    edge = win_rate * payoff_ratio - (1.0 - win_rate)
    if edge <= 0.0:
        return None
    var = win_rate * ((payoff_ratio - edge) ** 2) + (1.0 - win_rate) * ((-1.0 - edge) ** 2)
    n_req = ((_Z_ALPHA_005 + _Z_POWER_080) * math.sqrt(var) / edge) ** 2
    return max(30, int(math.ceil(n_req)))


def _parse_exit_timestamp(lot: dict[str, Any]) -> tuple[bool, dt.datetime | None, dt.date | None, dt.timedelta | None]:
    """解析平倉時間以檢查完整性與時區一致性：回傳 (是否合法, 比較用無時區時間, 當地日曆日, UTC 偏移)。"""
    raw_t = lot.get("exit_time") if lot.get("exit_time") is not None else lot.get("exit_date")
    if raw_t is None:
        return False, None, None, None
    s = str(raw_t).strip()
    if not s:
        return False, None, None, None
    try:
        if "T" in s or " " in s or "+" in s[10:] or s.endswith("Z"):
            iso_s = s[:-1] + "+00:00" if s.endswith("Z") else s
            dt_obj = dt.datetime.fromisoformat(iso_s)
            offset = dt_obj.utcoffset()
            if offset is not None:
                # 轉為 UTC naive 供跨列排序，同時保留當地日曆日與 offset 檢查是否混用時區基準
                utc_naive = (dt_obj - offset).replace(tzinfo=None)
                return True, utc_naive, dt_obj.date(), offset
            return True, dt_obj, dt_obj.date(), None
        d_obj = dt.date.fromisoformat(s)
        return True, dt.datetime.combine(d_obj, dt.time.min), d_obj, None
    except ValueError:
        return False, None, None, None


def _infer_lot_currency(lot: dict[str, Any]) -> str | None:
    """判定單筆平倉損益幣別；不同幣別或不明幣別在樣本外與期望值裁決中一律 fail-closed。"""
    explicit = str(lot.get("currency") or lot.get("pnl_currency") or "").strip().upper()
    if explicit:
        return None if explicit in ("UNKNOWN", "MIXED", "N/A") else explicit
    code = str(lot.get("code") or "").strip()
    if code and _TW_CODE_RE.fullmatch(code):
        return "TWD"
    return None


def _validate_lots_comparability(
    closed_lots: list[dict[str, Any]],
    *,
    rejected_rows: int = 0,
    duplicate_rows: int = 0,
) -> tuple[bool, str, list[tuple[dt.datetime, dt.date, int, dict[str, Any]]]]:
    """Fail-closed 完整性與可比性守門：檢查被拒列、精確重複列、缺失出場時間、時區混用與幣別不可比。"""
    if rejected_rows > 0 or duplicate_rows > 0:
        parts = []
        if rejected_rows > 0:
            parts.append(f"{rejected_rows} 列被拒絕載入")
        if duplicate_rows > 0:
            parts.append(f"{duplicate_rows} 列疑似精確重複")
        return False, f"資料完整性未通過（{'、'.join(parts)}）", []

    raw_parsed: list[tuple[dt.datetime, dt.date, dt.timedelta | None, int, dict[str, Any]]] = []
    tz_kinds: set[bool] = set()
    distinct_offsets: set[dt.timedelta] = set()
    currencies: set[str] = set()
    unknown_curr = 0

    for idx, lot in enumerate(closed_lots):
        ok_t, ts_key, local_day, offset = _parse_exit_timestamp(lot)
        if not ok_t or ts_key is None or local_day is None:
            return False, "部分平倉紀錄缺少合法出場時間（exit_date / exit_time），依 fail-closed 原則拒算", []
        tz_kinds.add(offset is not None)
        if offset is not None:
            distinct_offsets.add(offset)
        curr = _infer_lot_currency(lot)
        if curr:
            currencies.add(curr)
        else:
            unknown_curr += 1
        if lot.get("reconciliation_required"):
            return False, f"第 {idx + 1} 筆平倉紀錄（{lot.get('code') or '未知'}）含減資待券商對帳，依 fail-closed 原則不認證統計優勢", []
        pnl_v = lot.get("net_pnl_twd") if lot.get("net_pnl_twd") is not None else lot.get("pnl")
        if pnl_v is None or isinstance(pnl_v, bool) or not isinstance(pnl_v, (int, float)) or not math.isfinite(float(pnl_v)):
            return False, f"第 {idx + 1} 筆平倉紀錄缺少有限損益數值，依 fail-closed 原則拒算", []
        raw_parsed.append((ts_key, local_day, offset, idx, lot))

    if len(tz_kinds) > 1:
        return False, "出場時間混用有時區偏移與無時區格式，無法安全建立時序，依 fail-closed 原則拒算", []
    if len(currencies) > 1 or (closed_lots and unknown_curr > 0):
        shown = "、".join(sorted(currencies)) or "未知"
        return False, f"損益幣別不可比或不明（偵測到：{shown}，不明 {unknown_curr} 筆），依 fail-closed 原則拒算", []

    # 若混用多種不同 UTC 偏移（如 +08:00 與 Z），統一以 UTC 物理日期為日曆邊界；單一時區或無偏移維持原日曆日
    use_utc_day = len(distinct_offsets) > 1
    parsed_items: list[tuple[dt.datetime, dt.date, int, dict[str, Any]]] = [
        (ts_k, ts_k.date() if use_utc_day else loc_d, idx_k, lot_k)
        for ts_k, loc_d, _off, idx_k, lot_k in raw_parsed
    ]
    parsed_items.sort(key=lambda x: (x[0], x[2]))
    return True, "", parsed_items


def _aggregate_exit_decisions(
    ordered_items: list[tuple[dt.datetime, dt.date, int, dict[str, Any]]]
) -> list[tuple[dt.datetime, dt.date, int, dict[str, Any]]]:
    """將 FIFO 分批買進配對片段或同日同股拆單賣出合併為「獨立出場決策事件」，防止樣本數 n 被拆單灌水。"""
    if not ordered_items:
        return []
    groups: dict[tuple[Any, ...], list[tuple[dt.datetime, dt.date, int, dict[str, Any]]]] = {}
    for item in ordered_items:
        _ts, exit_day, orig_idx, lot = item
        dec_id = lot.get("decision_id")
        code_s = str(lot.get("code") or "").strip()
        if dec_id is not None and str(dec_id).strip():
            key: tuple[Any, ...] = ("id", str(dec_id).strip())
        elif code_s:
            key = ("code_day", code_s, exit_day)
        else:
            key = ("idx", orig_idx)
        groups.setdefault(key, []).append(item)

    aggregated: list[tuple[dt.datetime, dt.date, int, dict[str, Any]]] = []
    for grp in groups.values():
        if len(grp) == 1:
            ts0, day0, idx0, lot0 = grp[0]
            copied = dict(lot0)
            copied.setdefault("fragment_count", 1)
            aggregated.append((ts0, day0, idx0, copied))
            continue

        pnl_sum = math.fsum(
            float(x[3].get("net_pnl_twd") if x[3].get("net_pnl_twd") is not None else x[3]["pnl"])
            for x in grp
        )
        all_pos_sh = all((x[3].get("shares") or 0) > 0 for x in grp)
        tot_sh = math.fsum(float(x[3]["shares"]) for x in grp) if all_pos_sh else 0.0
        avg_ep: float | None = None
        if all_pos_sh and tot_sh > 0 and all((x[3].get("entry_price") or 0) > 0 for x in grp):
            avg_ep = math.fsum(float(x[3]["shares"]) * float(x[3]["entry_price"]) for x in grp) / tot_sh

        agg_hd: int | None = None
        if all(x[3].get("holding_days") is not None for x in grp):
            hds = [int(x[3]["holding_days"]) for x in grp]
            if all(d == 0 for d in hds):
                agg_hd = 0
            elif all_pos_sh and tot_sh > 0:
                w_hd = math.fsum(float(x[3]["shares"]) * float(x[3]["holding_days"]) for x in grp) / tot_sh
                agg_hd = max(1, int(round(w_hd)))
            else:
                agg_hd = max(1, int(round(sum(hds) / len(hds))))

        last_ts, last_day, _last_idx, last_lot = grp[-1]
        first_idx = grp[0][2]
        merged: dict[str, Any] = {
            "code": str(last_lot.get("code") or "").strip(),
            "exit_date": last_day.isoformat(),
            "_first_fragment_day": grp[0][1],
            "net_pnl_twd": round(pnl_sum, 4),
            "shares": round(tot_sh, 4) if tot_sh > 0 else None,
            "entry_price": round(avg_ep, 4) if avg_ep is not None else None,
            "holding_days": agg_hd,
            "fragment_count": len(grp),
        }
        if last_lot.get("exit_time") is not None:
            merged["exit_time"] = last_lot["exit_time"]
        if last_lot.get("currency") is not None:
            merged["currency"] = last_lot["currency"]
        aggregated.append((last_ts, last_day, first_idx, merged))

    aggregated.sort(key=lambda x: (x[0], x[2]))
    return aggregated


def _summarize_lot_segment(
    lots: list[dict[str, Any]], label: str, *, n_bootstrap: int, alpha: float, seed: int
) -> dict[str, Any]:
    pnls = [float(x.get("net_pnl_twd") if x.get("net_pnl_twd") is not None else x["pnl"]) for x in lots]
    n = len(pnls)
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    gp = math.fsum(wins)
    gl = abs(math.fsum(losses))
    pf = (gp / gl) if gl > 0 else (None if gp > 0 else 0.0)
    sig = test_expectancy_significance(pnls, n_bootstrap=n_bootstrap, alpha=alpha, seed=seed)
    return {
        "label": label,
        "n_trades": n,
        "win_rate_pct": round(len(wins) / n * 100.0, 1) if n else 0.0,
        "expectancy_twd": round(math.fsum(pnls) / n, 2) if n else 0.0,
        "total_pnl_twd": round(math.fsum(pnls), 0),
        "profit_factor": round(pf, 2) if pf is not None else None,
        "p_value_t": sig["p_value_t"],
        "p_value_bootstrap": sig["p_value_bootstrap"],
        "is_significant": sig["is_significant"],
    }


def holdout_validate_closed_lots(
    closed_lots: list[dict[str, Any]],
    *,
    split_ratio: float = 0.7,
    n_bootstrap: int = 3000,
    alpha: float = 0.05,
    seed: int = 1234,
    rejected_rows: int = 0,
    duplicate_rows: int = 0,
) -> dict[str, Any]:
    """依實際平倉時間執行單一切點樣本外驗證（前後各 >= 10 筆、同時間不拆段、兩段顯著且後段衰減 < 50%）。"""
    if not (0.0 < float(split_ratio) < 1.0):
        raise ValueError(f"split_ratio 必須介於 0 與 1 之間，收到 {split_ratio!r}")

    ok_comp, why_not, ordered = _validate_lots_comparability(
        closed_lots, rejected_rows=rejected_rows, duplicate_rows=duplicate_rows
    )
    if not ok_comp:
        return {
            "available": False,
            "unavailable_reason": why_not,
            "edge_persisted": False,
            "degradation": None,
            "in_sample": None,
            "out_sample": None,
            "headline": f"無法執行時序樣本外驗證：{why_not}",
            "notes": [
                "樣本外驗證要求完整平倉時間、單一時區、單一結算幣別與零缺漏樣本，不靜默丟棄問題列。",
            ],
        }

    agg_ordered = _aggregate_exit_decisions(ordered)
    n = len(agg_ordered)
    if n < 20:
        return {
            "available": False,
            "unavailable_reason": f"獨立出場決策僅 {n} 筆（少於 20 筆），切分後無法滿足前後段各至少 10 筆",
            "edge_persisted": False,
            "degradation": None,
            "in_sample": None,
            "out_sample": None,
            "headline": f"獨立出場樣本數不足（{n} 筆 < 20 筆），暫不執行樣本內／樣本外切分。",
            "notes": ["前後段各需至少 10 筆獨立平倉決策，避免極小樣本造成高假陰性與高變異。"],
        }

    target_split = min(max(10, int(n * split_ratio)), n - 10)
    # 嚴禁將同一平倉日曆日（含純日期與帶時刻混用）之多筆交易拆入前後段，防止同一交易日跨段洩漏
    valid_splits = []
    earliest_out_day = agg_ordered[-1][1]
    for i in range(n - 1, 9, -1):
        _, end_day, _, event = agg_ordered[i]
        earliest_out_day = min(earliest_out_day, event.get("_first_fragment_day", end_day))
        if n - i >= 10 and agg_ordered[i - 1][1] < earliest_out_day:
            valid_splits.append(i)
    if not valid_splits:
        return {
            "available": False,
            "unavailable_reason": "缺少可維持前後段各至少 10 筆之嚴格日曆日邊界（多筆同日平倉）",
            "edge_persisted": False,
            "degradation": None,
            "in_sample": None,
            "out_sample": None,
            "headline": "缺少可切分之獨立平倉日邊界，不以檔案列順序冒充時序樣本外驗證。",
            "notes": ["同一平倉日之多筆成交不得拆跨樣本內與樣本外。"],
        }

    split_idx = min(valid_splits, key=lambda i: (abs(i - target_split), i))
    in_lots = [x[3] for x in agg_ordered[:split_idx]]
    out_lots = [x[3] for x in agg_ordered[split_idx:]]

    in_seg = _summarize_lot_segment(in_lots, "樣本內（前段）", n_bootstrap=n_bootstrap, alpha=alpha, seed=seed)
    out_seg = _summarize_lot_segment(out_lots, "樣本外（後段）", n_bootstrap=n_bootstrap, alpha=alpha, seed=seed + 1)

    in_exp = in_seg["expectancy_twd"]
    out_exp = out_seg["expectancy_twd"]
    degradation = ((in_exp - out_exp) / abs(in_exp)) if in_exp != 0 else 1.0
    edge_persisted = bool(
        in_exp > 0.0
        and in_seg["is_significant"]
        and out_exp > 0.0
        and out_seg["is_significant"]
        and degradation < 0.5
    )

    if in_exp <= 0.0:
        headline = "前段樣本內期望值不為正，無既有正期望可供樣本外延續驗證。"
    elif not in_seg["is_significant"]:
        headline = "前段樣本內尚未通過顯著性檢定，即使後段為正亦不可倒推為既有優勢延續。"
    elif edge_persisted:
        headline = "通過單一時序樣本外驗證：前後兩段皆顯著為正，且後段期望值衰減小於 50%。"
    elif out_exp > 0.0 and not out_seg["is_significant"]:
        headline = "後段樣本外帳面雖為正，但未通過單尾顯著性檢定（p >= 0.05），尚無法確認優勢延續。"
    else:
        headline = f"未通過樣本外驗證：後段期望值明顯衰減（衰減率 {degradation * 100.0:.1f}%）或翻負。"

    return _sanitize_json_floats({
        "available": True,
        "unavailable_reason": "",
        "split_index": split_idx,
        "split_boundary_after": str(in_lots[-1].get("exit_time") or in_lots[-1].get("exit_date")),
        "split_boundary_before": str(out_lots[0].get("exit_time") or out_lots[0].get("exit_date")),
        "edge_persisted": edge_persisted,
        "degradation": round(degradation, 4),
        "in_sample": in_seg,
        "out_sample": out_seg,
        "headline": headline,
        "notes": [
            "前提提醒：單一時序切點驗證假設交易規則在檢視後段資料前即已固定；若規則係看完整段歷史後才調整，後段並非真正未知樣本。",
            P_VALUE_SEMANTICS_NOTE,
        ],
    })


def evaluate_trade_edge(
    closed_lots: list[dict[str, Any]],
    *,
    min_trades: int = 30,
    n_bootstrap: int = 5000,
    split_ratio: float = 0.7,
    alpha: float = 0.05,
    seed: int = 1234,
    rejected_rows: int = 0,
    duplicate_rows: int = 0,
) -> dict[str, Any]:
    """對已平倉紀錄執行五級統計顯著性與結構風險裁決（gambling / insufficient / luck_suspected / fragile_edge / statistical_edge）。"""
    ok_comp, why_not, ordered = _validate_lots_comparability(
        closed_lots, rejected_rows=rejected_rows, duplicate_rows=duplicate_rows
    )
    oos = holdout_validate_closed_lots(
        closed_lots,
        split_ratio=split_ratio,
        n_bootstrap=min(n_bootstrap, 3000),
        alpha=alpha,
        seed=seed,
        rejected_rows=rejected_rows,
        duplicate_rows=duplicate_rows,
    )
    if not ok_comp:
        return {
            "level": "insufficient",
            "display_name": VERDICT_DISPLAY["insufficient"],
            "integrity_ok": False,
            "integrity_reason": why_not,
            "raw_closed_lots_count": len(closed_lots),
            "independent_exits_count": 0,
            "aggregated_fragments": 0,
            "headline": f"資料完整性或可比性未通過（{why_not}）：僅供描述性檢視，不認證統計優勢。",
            "required_trades": None,
            "significance": None,
            "out_of_sample": oos,
            "red_flags": [{"code": "integrity_gate_blocked", "severity": "high", "message": why_not}],
            "reasons": [why_not],
            "deliberate_omissions": list(DELIBERATE_OMISSIONS),
        }

    agg_ordered = _aggregate_exit_decisions(ordered)
    raw_lot_cnt = len(closed_lots)
    lots_sorted = [x[3] for x in agg_ordered]
    pnls = [float(x.get("net_pnl_twd") if x.get("net_pnl_twd") is not None else x["pnl"]) for x in lots_sorted]
    n = len(pnls)
    sig = test_expectancy_significance(pnls, n_bootstrap=n_bootstrap, alpha=alpha, seed=seed)

    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    n_wins, n_losses = len(wins), len(losses)
    win_rate = (n_wins / n) if n else 0.0
    loss_rate = (n_losses / n) if n else 0.0
    gp = math.fsum(wins)
    gl = abs(math.fsum(losses))
    avg_win = (gp / n_wins) if n_wins else 0.0
    avg_loss = (gl / n_losses) if n_losses else 0.0
    payoff_ratio = (avg_win / avg_loss) if avg_loss > 0 else (math.inf if avg_win > 0 else 0.0)
    expectancy = sig["mean"]
    top_share = (max(pnls) / gp) if (gp > 0 and pnls) else 0.0

    req_n = None
    if n >= 10 or (n_wins > 0 and n_losses > 0):
        req_n = required_sample_size_from_pnls(pnls, alpha=alpha)
    elif expectancy > 0:
        req_n = required_sample_size_binomial(win_rate, payoff_ratio)
    req_out = max(min_trades, req_n) if (req_n is not None and expectancy > 0) else None

    # 時序唯一性與因果高水位回撤檢查（以日曆日與時間戳確認不存在同日跨股順序歧義）
    exit_days = [x[1] for x in agg_ordered]
    exit_keys = [x[0] for x in agg_ordered]
    seq_unique = len(exit_keys) == len(set(exit_keys)) and len(exit_days) == len(set(exit_days))
    max_consec_losses = 0
    max_dd_pct = 0.0
    dd_pct_reliable = False
    if seq_unique and n > 0:
        streak = 0
        for p in pnls:
            if p < 0:
                streak += 1
                max_consec_losses = max(max_consec_losses, streak)
            else:
                streak = 0
        notional_ok = all(
            (x.get("shares") or 0) > 0 and (x.get("entry_price") or 0) > 0
            for x in lots_sorted
        )
        if notional_ok:
            dd_pct_reliable = True
            eq = 0.0
            peak = 0.0
            run_cap = 0.0
            for lot_i, p in zip(lots_sorted, pnls):
                run_cap = max(run_cap, float(lot_i["shares"]) * float(lot_i["entry_price"]))
                eq += p
                peak = max(peak, eq)
                dd = peak - eq
                denom = run_cap + peak
                if denom > 0:
                    max_dd_pct = max(max_dd_pct, dd / denom)

    red_flags: list[dict[str, str]] = []
    if expectancy < 0:
        red_flags.append({
            "code": "negative_expectancy",
            "severity": "high",
            "message": f"樣本每筆平均淨損益為負（{expectancy:+.2f} 元）。",
        })
    if top_share > 0.50 and n_wins >= 1:
        red_flags.append({
            "code": "concentrated_profit",
            "severity": "high",
            "message": f"單筆最高獲利佔總獲利達 {top_share * 100.0:.1f}%（> 50%），整體正損益高度依賴單一極端交易。",
        })
    if win_rate > 0.70 and payoff_ratio < 0.40 and n_losses > 0:
        red_flags.append({
            "code": "win_small_lose_big",
            "severity": "high",
            "message": f"勝率雖達 {win_rate * 100.0:.1f}%，但平均盈虧比僅 {payoff_ratio:.2f}（< 0.40），屬典型贏小賠大偏態結構。",
        })
    if expectancy > 0 and n_wins > 0 and n_losses > 0 and math.isfinite(payoff_ratio):
        breakeven_payoff = loss_rate / win_rate
        edge_margin = payoff_ratio - breakeven_payoff
        if 0.0 < edge_margin < 0.25 * max(breakeven_payoff, 1e-9):
            red_flags.append({
                "code": "thin_edge_margin",
                "severity": "medium",
                "message": f"盈虧比 {payoff_ratio:.2f} 僅略高於打平門檻 {breakeven_payoff:.2f}（安全邊際 {edge_margin:.2f}），摩擦或勝率微幅波動即可翻負。",
            })
    if dd_pct_reliable and max_dd_pct > 0.50:
        red_flags.append({
            "code": "severe_drawdown",
            "severity": "high",
            "message": f"因果估算最大回撤達 {max_dd_pct * 100.0:.1f}%（> 50%），歷史過程曾發生嚴重本金回吐。",
        })
    if seq_unique and max_consec_losses >= 8:
        red_flags.append({
            "code": "long_losing_streak",
            "severity": "medium",
            "message": f"序列中曾出現連續 {max_consec_losses} 筆虧損。",
        })
    holding_known = [x.get("holding_days") for x in lots_sorted if x.get("holding_days") is not None]
    if n > 0 and len(holding_known) == n:
        intraday_ratio = sum(1 for d in holding_known if d == 0) / n
        if intraday_ratio >= 0.70 and not sig["is_significant"]:
            red_flags.append({
                "code": "intraday_noise",
                "severity": "medium",
                "message": f"當日沖銷佔比達 {intraday_ratio * 100.0:.1f}% 且期望值未達統計顯著，易受高摩擦成本侵蝕。",
            })
    if sig["is_significant"]:
        if not oos.get("available"):
            red_flags.append({
                "code": "oos_unavailable",
                "severity": "medium",
                "message": oos.get("headline") or "缺少可切分之獨立平倉日邊界，尚未完成樣本外驗證。",
            })
        elif not oos.get("edge_persisted"):
            out_s = oos.get("out_sample") or {}
            sev = "high" if (out_s.get("expectancy_twd", 0.0) <= 0.0 or (oos.get("degradation") or 0.0) >= 0.5) else "medium"
            red_flags.append({
                "code": "oos_not_persisted",
                "severity": sev,
                "message": oos.get("headline") or "樣本外區段未能延續顯著正期望或衰減達 50% 以上。",
            })

    high_flags = [f for f in red_flags if f["severity"] == "high"]
    has_thin_margin = any(f["code"] == "thin_edge_margin" for f in red_flags)
    has_oos_issue = (not oos.get("available")) or (not oos.get("edge_persisted"))
    reasons: list[str] = []
    if raw_lot_cnt > n:
        reasons.append(
            f"已將 {raw_lot_cnt} 筆 FIFO 分批成交片段依（標的 × 平倉日）聚合成 {n} 筆獨立出場決策後檢定，防止拆單虛增樣本數。"
        )

    if n < min_trades:
        level = "insufficient"
        if expectancy <= 0:
            headline = f"樣本不足（獨立出場 {n} 筆 < 最低門檻 {min_trades} 筆）：目前每筆平均 {expectancy:+.2f} 元，尚不足以區分方法缺陷或短期波動。"
        else:
            headline = f"樣本不足（獨立出場 {n} 筆，估算至少需 {req_out} 筆）：目前帳面雖為正，但獨立出場次數不足以排除隨機波動。"
        reasons.append(f"目前僅有 {n} 筆獨立出場決策，未達最低統計檢定門檻 {min_trades} 筆。")
    elif expectancy < 0:
        level = "gambling"
        headline = f"負期望結構（獨立出場 {n} 筆，每筆平均 {expectancy:+.2f} 元）：扣除費稅後樣本期望值為負。"
        reasons.append(f"在 {n} 筆獨立出場下，扣費稅後平均每筆損益為 {expectancy:+.2f} 元（95% 信賴區間 [{sig['ci_low']:.2f}, {sig['ci_high']:.2f}]）。")
    elif not sig["is_significant"]:
        level = "luck_suspected"
        headline = (
            f"疑似隨機運氣：帳面平均每筆 {expectancy:+.2f} 元，但未同時通過單尾 t 檢定（p={sig['p_value_t']:.4f}）"
            f"與置中 Bootstrap 檢定（p={sig['p_value_bootstrap']:.4f}，門檻 < {alpha}）。"
        )
        reasons.append("需 t 檢定與置中 Bootstrap 兩者單尾 p 值皆小於 0.05，方可視為反對『平均損益不為正』之統計證據。")
    elif high_flags or has_thin_margin or has_oos_issue:
        level = "fragile_edge"
        headline = "脆弱優勢：全樣本平均損益雖通過雙重顯著性檢定，但存在單筆暴賺集中、偏態風險、過薄邊際，或尚未通過樣本外延續驗證。"
        reasons.append(f"全樣本 t 檢定 p={sig['p_value_t']:.4f}、置中 Bootstrap p={sig['p_value_bootstrap']:.4f}，但結構風險或樣本外驗證觸發警訊。")
    else:
        level = "statistical_edge"
        headline = f"具統計顯著正期望：獨立出場 {n} 筆通過單尾 t 檢定（p={sig['p_value_t']:.4f}）、置中 Bootstrap（p={sig['p_value_bootstrap']:.4f}）與時序樣本外驗證，且無高風險結構警訊。"
        reasons.append("歷史樣本呈現反對『平均損益 <= 0』之統計證據且通過前後段驗證，惟過去統計顯著不代表未來市場結構不變。")

    return _sanitize_json_floats({
        "level": level,
        "display_name": VERDICT_DISPLAY[level],
        "integrity_ok": True,
        "integrity_reason": "",
        "raw_closed_lots_count": raw_lot_cnt,
        "independent_exits_count": n,
        "aggregated_fragments": raw_lot_cnt - n,
        "headline": headline,
        "min_trades_gate": min_trades,
        "required_trades": req_out,
        "top_trade_pnl_share": round(top_share, 4),
        "payoff_ratio": round(payoff_ratio, 4) if math.isfinite(payoff_ratio) else None,
        "max_consecutive_losses": max_consec_losses if seq_unique else None,
        "causal_max_drawdown_pct": round(max_dd_pct * 100.0, 2) if dd_pct_reliable else None,
        "significance": sig,
        "out_of_sample": oos,
        "red_flags": red_flags,
        "reasons": reasons,
        "deliberate_omissions": list(DELIBERATE_OMISSIONS),
    })


def binomial_tail_ge(n: int, k: int, p0: float = 0.5) -> float:
    """二項分布上尾機率 P(X >= k), X ~ Binomial(n, p0)，以正則化不完全 beta 計算避免大樣本組合數溢位。"""
    if isinstance(n, bool) or not isinstance(n, int) or n < 0:
        raise ValueError("n 必須為非負整數")
    if isinstance(k, bool) or not isinstance(k, int):
        raise ValueError("k 必須為整數")
    if isinstance(p0, bool) or not isinstance(p0, (int, float)) or not (0.0 <= float(p0) <= 1.0):
        raise ValueError("p0 必須介於 0 與 1 之間")
    if k <= 0:
        return 1.0
    if k > n or p0 <= 0.0:
        return 0.0
    if p0 >= 1.0:
        return 1.0
    return min(1.0, max(0.0, _reg_incomplete_beta(float(p0), float(k), float(n - k + 1))))


def prob_streak_in_trials(n_trials: int, streak: int, p_win: float = 0.5) -> float:
    """動態規劃精確計算 n_trials 次獨立試驗中出現至少一次連續 streak 勝之機率。"""
    if streak <= 0:
        return 1.0
    if n_trials < streak or p_win <= 0.0:
        return 0.0
    if p_win >= 1.0:
        return 1.0
    q = 1.0 - p_win
    states = [0.0] * streak
    states[0] = 1.0
    achieved = 0.0
    for _ in range(n_trials):
        nxt = [0.0] * streak
        nxt[0] = q * math.fsum(states)
        for j in range(streak - 1):
            nxt[j + 1] += p_win * states[j]
        achieved += p_win * states[streak - 1]
        states = nxt
    return min(1.0, max(0.0, achieved))


def _coerce_opt_float(val: Any, name: str) -> float | None:
    if val is None:
        return None
    if isinstance(val, bool):
        raise ValueError(f"{name} 不可為布林值")
    try:
        fv = float(val.strip()) if isinstance(val, str) else float(val)
    except (TypeError, ValueError) as e:
        raise ValueError(f"{name} 須為有限數值，收到 {val!r}") from e
    if not math.isfinite(fv):
        raise ValueError(f"{name} 須為有限數值，收到 {val!r}")
    return fv


def _coerce_opt_int(val: Any, name: str) -> int | None:
    if val is None:
        return None
    if isinstance(val, bool):
        raise ValueError(f"{name} 不可為布林值")
    if isinstance(val, int):
        return val
    fv = _coerce_opt_float(val, name)
    if fv is None or not fv.is_integer():
        raise ValueError(f"{name} 須為整數，收到 {val!r}")
    return int(fv)


def verify_kol_claim(
    *,
    claimed_win_rate: Any = None,
    claimed_trades: Any = None,
    claimed_winning_months: Any = None,
    total_months: Any = None,
    claimed_monthly_return: Any = None,
    payoff_ratio: Any = None,
    n_candidates_pool: Any = 1000,
    null_win_prob: Any = 0.5,
) -> dict[str, Any]:
    """離線驗算外部高勝率／連勝／高月報酬宣稱之樣本數要求、虛無假設尾端機率與倖存者偏差期望人數。"""
    c_wr = _coerce_opt_float(claimed_win_rate, "claimed_win_rate")
    c_tr = _coerce_opt_int(claimed_trades, "claimed_trades")
    c_wm = _coerce_opt_int(claimed_winning_months, "claimed_winning_months")
    t_mo = _coerce_opt_int(total_months, "total_months")
    c_mr = _coerce_opt_float(claimed_monthly_return, "claimed_monthly_return")
    p_ra = _coerce_opt_float(payoff_ratio, "payoff_ratio")
    pool_n = _coerce_opt_int(1000 if n_candidates_pool is None else n_candidates_pool, "n_candidates_pool")
    null_p = _coerce_opt_float(0.5 if null_win_prob is None else null_win_prob, "null_win_prob")
    assert pool_n is not None and null_p is not None

    if c_wr is not None and not (0.0 <= c_wr <= 1.0):
        raise ValueError("claimed_win_rate 須以 0～1 小數表示（例如 0.9259 代表 92.59%）")
    if not (0.0 <= null_p <= 1.0):
        raise ValueError("null_win_prob 須介於 0 與 1 之間")
    if pool_n < 1:
        raise ValueError("n_candidates_pool 須為正整數")
    if c_mr is not None and c_mr <= -1.0:
        raise ValueError("claimed_monthly_return 須大於 -1.0")
    if p_ra is not None and p_ra < 0.0:
        raise ValueError("payoff_ratio 不可為負數")

    findings: list[str] = []
    luck_prob_wr: float | None = None
    luck_prob_streak: float | None = None
    expected_survivors: float | None = None
    req_trades: int | None = None
    years_world_gdp: float | None = None
    contradiction: str | None = None

    if c_wr is not None:
        if not c_tr or c_tr < 1:
            findings.append(
                f"宣稱勝率 {c_wr * 100.0:.2f}% 但未揭露總交易筆數，缺乏分母無法計算統計尾端機率。"
            )
        else:
            wins = int(round(c_wr * c_tr))
            luck_prob_wr = binomial_tail_ge(c_tr, wins, null_p)
            expected_survivors = pool_n * luck_prob_wr
            findings.append(
                f"宣稱 {c_tr} 筆贏 {wins} 筆（勝率 {c_wr * 100.0:.2f}%）："
                f"在無預測能力虛無假設（單次勝率 {null_p * 100.0:.1f}%）下，尾端機率為 {luck_prob_wr:.6f}；"
                f"若市場上有 {pool_n} 個隨機嘗試者，期望約有 {expected_survivors:.2f} 人純靠隨機波動達成同級紀錄（倖存者偏差）。"
            )

    if c_wm and c_wm > 0:
        t_m = t_mo if (t_mo and t_mo >= c_wm) else c_wm
        luck_prob_streak = prob_streak_in_trials(t_m, c_wm, null_p)
        exp_st = pool_n * luck_prob_streak
        if expected_survivors is None:
            expected_survivors = exp_st
        findings.append(
            f"宣稱於 {t_m} 個月內連續 {c_wm} 個月獲利：虛無假設下出現機率為 {luck_prob_streak:.4%}，"
            f"{pool_n} 人母體中期望達成人數為 {exp_st:.2f} 人。"
        )

    if c_wr is not None and p_ra is not None and p_ra >= 0:
        exp_r = c_wr * p_ra - (1.0 - c_wr)
        if exp_r < -1e-12:
            contradiction = (
                f"宣稱勝率 {c_wr * 100.0:.2f}% 搭配盈虧比 {p_ra:.2f} 之期望值為 {exp_r:+.3f} R（負期望），內部數學自相矛盾。"
            )
            findings.append(contradiction)
        elif exp_r > 1e-12 and p_ra > 0:
            req_trades = required_sample_size_binomial(c_wr, p_ra)
            if c_tr and req_trades and c_tr < req_trades:
                findings.append(
                    f"依二項近似與 80% 檢定力估算，至少需約 {req_trades} 筆獨立交易才較有機會辨識正期望，現有 {c_tr} 筆仍偏少。"
                )

    if c_mr is not None and c_mr > 0:
        years_world_gdp = math.log(_WORLD_GDP_TWD_SCALE / 100_000.0) / (12.0 * math.log(1.0 + c_mr))
        findings.append(
            f"宣稱月報酬 {c_mr * 100.0:.1f}% 若長期無衰減複利外推，10 萬台幣約 {years_world_gdp:.1f} 年即超越全球年度 GDP 量級，顯示該報酬率不可長期線性外推。"
        )

    if not any(x is not None for x in (luck_prob_wr, luck_prob_streak, years_world_gdp, contradiction)):
        verdict = "insufficient_claim_info"
    elif contradiction:
        verdict = "internally_contradictory"
    elif luck_prob_wr is not None and luck_prob_wr >= 0.05:
        verdict = "indistinguishable_from_random"
    elif years_world_gdp is not None and years_world_gdp < 30.0:
        verdict = "unsustainable_extrapolation"
    elif expected_survivors is not None and expected_survivors >= 1.0:
        verdict = "explainable_by_survivorship_bias"
    else:
        verdict = "requires_full_unfiltered_audit"

    return _sanitize_json_floats({
        "verdict": verdict,
        "null_win_prob": null_p,
        "n_candidates_pool": pool_n,
        "luck_prob_win_rate": round(luck_prob_wr, 8) if luck_prob_wr is not None else None,
        "luck_prob_streak": round(luck_prob_streak, 8) if luck_prob_streak is not None else None,
        "expected_survivors": round(expected_survivors, 3) if expected_survivors is not None else None,
        "required_trades_lower_bound": req_trades,
        "years_to_world_gdp_scale": round(years_world_gdp, 2) if years_world_gdp is not None else None,
        "internal_contradiction": contradiction,
        "findings": findings,
        "p_value_semantics": "勝率尾端機率指各筆結果獨立、每筆勝率等於設定值時，在同樣筆數中觀察到至少這麼多次獲勝的機率。",
        "disclaimer": "※ 本驗算僅計算無預測能力虛無假設下之數學尾端機率與母體倖存者偏差期望值，不構成對特定個人之事實認定或投資建議。",
    })


def analyze_trade_records(
    records: list[dict[str, Any]],
    store: Store | None = None,
    *,
    ledger_path: Path | None = DEFAULT_LEDGER_PATH,
    rejected_rows: int | None = None,
    duplicate_rows: int | None = None,
    cross_file_deduped_rows: int = 0,
    n_bootstrap: int = 5000,
) -> dict[str, Any]:
    """對標準化成交紀錄執行 FIFO 配對、分割減資股數調整、同期 0050 對照、論點紀律與五級統計顯著性覆盤。"""
    eff_rejected = int(getattr(records, "rejected_rows", 0) if rejected_rows is None else max(int(rejected_rows), int(getattr(records, "rejected_rows", 0))))
    eff_duplicate = int(getattr(records, "duplicate_rows", 0) if duplicate_rows is None else max(int(duplicate_rows), int(getattr(records, "duplicate_rows", 0))))
    if not records:
        extra_note = f"（{eff_rejected} 列被拒載、{eff_duplicate} 列重複）" if (eff_rejected or eff_duplicate) else ""
        return {
            "ready": False,
            "reason": f"無有效成交紀錄{extra_note}",
            "rejected_rows": eff_rejected,
            "duplicate_rows": eff_duplicate,
        }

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

    def _has_capred_event(code_k: str, d_from: str | None, d_to: str | None) -> bool:
        """區間 (d_from, d_to] 內是否發生減資（公開價格還原係數無法區分彌補虧損減資與現金減資退還股款）。"""
        if not d_from:
            return False
        return any(
            ev_k == "capred" and d_from < ev_d <= (d_to or "9999-12-31")
            for ev_d, ev_k, _ in all_corp_events.get(code_k, [])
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
            matched_th, match = _match_thesis(thesis_map.get(code, []), d_iso)
            unit_cost = (sh * px + fee) / sh
            fifo.setdefault(code, []).append({
                "date": d_iso,
                "last_adj_date": d_iso,
                "name": nm,
                "shares": sh,
                "entry_price": px,
                "unit_cost": unit_cost,
                "has_thesis": matched_th is not None,
                "thesis_match": match,
                "thesis_version": matched_th.get("version", 1) if matched_th else None,
                "thesis_id": str(matched_th.get("id") or "") if matched_th else None,
                "rule_ids": _extract_rule_ids(matched_th),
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
                has_capred = False
                for ev_d, ev_k, ev_f in all_corp_events.get(code, []):
                    if lot["date"] < ev_d <= d_iso:
                        corp_cnt += 1
                        if ev_k == "capred":
                            has_capred = True
                        if ev_k not in ("etf_split", "par_split"):
                            ex_cap_mult *= ev_f
                est_tot_ret = ((unit_net_proceeds * ex_cap_mult / lot["unit_cost"]) - 1.0) * 100.0 if lot["unit_cost"] > 0 else ret_pct
                lot_item: dict[str, Any] = {
                    "code": code,
                    "name": nm or lot.get("name") or "",
                    "entry_date": lot["date"],
                    "exit_date": d_iso,
                    "holding_days": hold_days,
                    "shares": round(matched, 2),
                    "entry_price": round(lot["entry_price"], 2),
                    "exit_price": round(px, 2),
                    "net_pnl_twd": None if has_capred else round(pnl_twd, 0),
                    "ret_pct": None if has_capred else round(ret_pct, 2),
                    "est_total_ret_pct": round(est_tot_ret, 2),
                    "corp_actions_count": corp_cnt,
                    "reconciliation_required": has_capred,
                    "has_thesis": bool(lot["has_thesis"]),
                    "thesis_id": lot.get("thesis_id"),
                    "thesis_version": lot["thesis_version"],
                    "thesis_match": lot["thesis_match"],
                    "rule_ids": list(lot.get("rule_ids") or []),
                    "kill_switch": lot.get("kill_switch"),
                }
                if has_capred:
                    lot_item["unverified_raw_pnl_twd"] = round(pnl_twd, 0)
                    lot_item["reconciliation_note"] = (
                        "持有期間發生減資，公開價格係數無法區分彌補虧損減資與現金減資退還股款，待券商對帳並排除於可靠損益與勝率彙總"
                    )
                closed_lots.append(lot_item)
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
        has_open_capred = any(_has_capred_event(code, x["date"], last_d) for x in q)
        n_open_ev = _share_changing_events(code, q[0]["date"], last_d)
        unr_pnl = (
            None
            if (has_open_capred or last_px is None)
            else round(tot_sh * last_px - tot_cost, 0)
        )
        if unr_pnl is not None:
            unrealized_pnl_total += unr_pnl
        open_item: dict[str, Any] = {
            "code": code,
            "name": q[0].get("name") or (names_db.get(code) or {}).get("name") or "",
            "first_entry_date": q[0]["date"],
            "shares": None if has_open_capred else round(tot_sh, 2),
            "avg_cost": None if has_open_capred else round(avg_cost, 2),
            "latest_price": round(last_px, 2) if last_px is not None else None,
            "latest_date": last_d,
            "unrealized_pnl_twd": unr_pnl,
            "unrealized_ret_pct": (
                None
                if (has_open_capred or not last_px or avg_cost <= 0)
                else round((last_px / avg_cost - 1.0) * 100.0, 2)
            ),
            "reconciliation_required": has_open_capred,
            "has_thesis": any(x["has_thesis"] for x in q),
        }
        if has_open_capred:
            open_item["unadjusted_shares"] = round(tot_sh, 2)
            open_item["corp_actions_since_entry"] = max(1, n_open_ev)
            open_item["share_count_note"] = (
                "持有期間發生減資，公開價格係數無法確認銷除股數與現金退還金額，實際庫存與損益請以券商庫存對帳（已排除於可靠未實現損益彙總）"
            )
        elif n_open_ev:
            open_item["corp_actions_since_entry"] = n_open_ev
            open_item["share_count_note"] = "持有期間有除權息配股，股數未依配股調整，實際庫存與未實現損益請以券商庫存為準"
        open_positions.append(open_item)

    # 為每筆已平倉交易計算真實同期含息 0050 報酬與超額報酬（缺同期基準資料時嚴格為 None，絕不拿絕對報酬冒充超額）
    px50_by_date: dict[str, float] = {}
    for d50, c50 in store.db.execute("SELECT date, close FROM prices WHERE code='0050' AND close>0 ORDER BY date"):
        px50_by_date[str(d50)] = float(c50)
    for d50, c50 in store.db.execute("SELECT date, close FROM market_quotes WHERE code='0050' AND close>0 ORDER BY date"):
        px50_by_date[str(d50)] = float(c50)
    px50_dates = sorted(px50_by_date.keys())
    adj50_events = [
        (str(d_a), float(f_a))
        for d_a, f_a in store.db.execute("SELECT date, factor FROM crash_adj WHERE code='0050' ORDER BY date ASC")
        if plausible_adj_factor(f_a)
    ]

    def _lookup_0050_on_or_before(target_iso: str, max_lag_days: int = 5) -> tuple[str | None, float | None]:
        if not px50_dates or not target_iso:
            return None, None
        import bisect as _bisect

        idx_b = _bisect.bisect_right(px50_dates, target_iso) - 1
        if idx_b < 0:
            return None, None
        d_found = px50_dates[idx_b]
        try:
            gap = (dt.date.fromisoformat(target_iso[:10]) - dt.date.fromisoformat(d_found[:10])).days
        except ValueError:
            return None, None
        if gap < 0 or gap > max_lag_days:
            return None, None
        return d_found, px50_by_date[d_found]

    for lot_c in closed_lots:
        if lot_c.get("reconciliation_required") or lot_c.get("ret_pct") is None:
            lot_c["bm_0050_ret_pct"] = None
            lot_c["excess_ret_pct"] = None
            continue
        en_d = str(lot_c.get("entry_date") or "")[:10]
        ex_d = str(lot_c.get("exit_date") or "")[:10]
        d0_bm, p0_bm = _lookup_0050_on_or_before(en_d)
        d1_bm, p1_bm = _lookup_0050_on_or_before(ex_d)
        # 跨日持有時，出場基準報價日必須嚴格晚於進場基準報價日（防止出場日缺 0050 時退回進場同日報價而算出 0% 假基準）；
        # 當日沖銷（ex_d == en_d）僅於該日真有 0050 報價時成立。
        bm_dates_valid = bool(
            d0_bm and d1_bm and (
                (ex_d > en_d and d1_bm > d0_bm)
                or (ex_d == en_d and d0_bm == en_d and d1_bm == ex_d)
            )
        )
        if bm_dates_valid and p0_bm and p1_bm and p0_bm > 0 and p1_bm > 0:
            m50 = 1.0
            for ev_d, ev_f in adj50_events:
                if d0_bm < ev_d <= d1_bm:
                    m50 *= ev_f
            bm_r = round(((p1_bm * m50) / p0_bm - 1.0) * 100.0, 2)
            lot_c["bm_0050_ret_pct"] = bm_r
            lot_c["excess_ret_pct"] = round(float(lot_c["ret_pct"]) - bm_r, 2)
        else:
            lot_c["bm_0050_ret_pct"] = None
            lot_c["excess_ret_pct"] = None

    verified_closed_lots = [x for x in closed_lots if not x.get("reconciliation_required")]
    unverified_capred_lots = [x for x in closed_lots if x.get("reconciliation_required")]
    rule_evidence_batch = _build_rule_evidence_batch(verified_closed_lots)
    realized_pnl_total = round(sum(float(x["net_pnl_twd"]) for x in verified_closed_lots), 0)
    wins = [x for x in verified_closed_lots if float(x["net_pnl_twd"]) > 0]
    losses = [x for x in verified_closed_lots if float(x["net_pnl_twd"]) <= 0]
    gross_profit = sum(float(x["net_pnl_twd"]) for x in wins)
    gross_loss = abs(sum(float(x["net_pnl_twd"]) for x in losses))
    profit_factor = round(gross_profit / gross_loss, 2) if gross_loss > 0 else (99.0 if gross_profit > 0 else 0.0)

    avg_win_days = round(sum(x["holding_days"] for x in wins) / len(wins), 1) if wins else 0.0
    avg_loss_days = round(sum(x["holding_days"] for x in losses) / len(losses), 1) if losses else 0.0
    disposition_warn = bool(wins and losses and avg_loss_days > avg_win_days * 1.5 and avg_loss_days >= 10)

    # 論點紀律歸因對照（有論點 vs 無論點；僅納入可靠已對帳樣本，且不對子集單獨認證統計優勢防多重比較誤差）
    with_th = [x for x in verified_closed_lots if x["has_thesis"]]
    no_th = [x for x in verified_closed_lots if x["thesis_match"] == "none"]
    discipline_audit = {
        "unknown_thesis_count": len(verified_closed_lots) - len(with_th) - len(no_th),
        "with_thesis_count": len(with_th),
        "with_thesis_win_rate_pct": round(sum(1 for x in with_th if float(x["net_pnl_twd"]) > 0) / len(with_th) * 100.0, 1) if with_th else None,
        "with_thesis_avg_ret_pct": round(sum(float(x["ret_pct"]) for x in with_th) / len(with_th), 2) if with_th else None,
        "without_thesis_count": len(no_th),
        "without_thesis_win_rate_pct": round(sum(1 for x in no_th if float(x["net_pnl_twd"]) > 0) / len(no_th) * 100.0, 1) if no_th else None,
        "without_thesis_avg_ret_pct": round(sum(float(x["ret_pct"]) for x in no_th) / len(no_th), 2) if no_th else None,
        "multi_comparison_note": "子集對照僅供紀律描述統計，刻意不對單一標籤或子集認證統計顯著優勢（防止多重比較未校正誤差）。",
    }

    # 活規則實績歸因（按論點綁定之 rule_ids 彙總，純唯讀描述統計，不自動改寫磁碟規則帳本）
    by_rule: dict[str, list[dict[str, Any]]] = {}
    for lot_v in verified_closed_lots:
        for rid in lot_v.get("rule_ids") or []:
            by_rule.setdefault(str(rid), []).append(lot_v)
    rule_attribution: dict[str, dict[str, Any]] = {}
    for rid, items in sorted(by_rule.items()):
        r_wins = sum(1 for x in items if float(x["net_pnl_twd"]) > 0)
        rule_attribution[rid] = {
            "closed_lots_count": len(items),
            "wins": r_wins,
            "losses": len(items) - r_wins,
            "win_rate_pct": round(r_wins / len(items) * 100.0, 1),
            "avg_ret_pct": round(sum(float(x["ret_pct"]) for x in items) / len(items), 2),
            "realized_net_pnl_twd": round(sum(float(x["net_pnl_twd"]) for x in items), 0),
        }

    stat_verdict = evaluate_trade_edge(
        closed_lots,
        n_bootstrap=n_bootstrap,
        rejected_rows=eff_rejected,
        duplicate_rows=eff_duplicate,
    )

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
        "period": {
            "from": d_start,
            "to": d_end,
            "raw_fills": len(records),
            "rejected_rows": eff_rejected,
            "duplicate_rows": eff_duplicate,
            "cross_file_deduped_rows": int(cross_file_deduped_rows),
        },
        "summary": {
            "closed_lots_count": len(verified_closed_lots),
            "unverified_capred_lots_count": len(unverified_capred_lots),
            "win_rate_pct": round(len(wins) / len(verified_closed_lots) * 100.0, 1) if verified_closed_lots else 0.0,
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
            "verdict_level": stat_verdict["level"],
            "verdict_display": stat_verdict["display_name"],
        },
        "statistical_verdict": stat_verdict,
        "discipline_audit": discipline_audit,
        "rule_attribution": rule_attribution,
        "rule_evidence_batch": rule_evidence_batch,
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
            *(
                [
                    (
                        f"有 {len(unverified_capred_lots)} 筆已平倉與 {sum(1 for o in open_positions if o.get('reconciliation_required'))} 檔未平倉涉及減資事件，"
                        "公開價格還原係數無法區分彌補虧損減資與現金減資退還股款，已標註 reconciliation_required 並排除於可靠損益與勝率彙總，請與券商對帳單核對。"
                    )
                ]
                if (unverified_capred_lots or any(o.get("reconciliation_required") for o in open_positions))
                else []
            ),
            "帳面交割損益（net_pnl_twd）依 CSV 成交紀錄採 FIFO 核算（不含另匯銀行之現金股利與無償配股撥入）；若持有期間有除權息或減資，已於單筆標註 corp_actions_count 並附含權息還原報酬 est_total_ret_pct，基準亦並陳含息與不含息 0050。",
            "若原始 CSV 未提供手續費或證交稅欄位，系統以公定費率 6 折與 0.3%（ETF 為 0.1%）證交稅保守估算並標註 estimated_cost。",
        ],
        "disclaimer": "※ 本模組為個人歷史交割紀錄之客觀唯讀事後覆盤工具，不執行任何交易指令，亦不構成投資建議。",
    }


def _build_rule_evidence_batch(lots: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """將完整未截斷的可靠已平倉批次轉為可餵入 research_lab.record_rule_evidence 之標準實績證據清單。

    嚴格口徑：
    - 僅納入已完成對帳（reconciliation_required=False）且有綁定 rule_ids 之平倉批次。
    - excess_pct 僅在具備真實同期含息 0050 基準時填入超額報酬（excess_ret_pct），缺基準時嚴格為 None，
      絕不把無基準之絕對報酬 ret_pct 冒充為超額報酬。
    """
    out: list[dict[str, Any]] = []
    for lot in lots:
        if lot.get("reconciliation_required"):
            continue
        r_ids = lot.get("rule_ids") or []
        if not r_ids:
            continue
        pnl = lot.get("net_pnl_twd")
        ret = lot.get("ret_pct")
        ex_ret = lot.get("excess_ret_pct")
        if pnl is None:
            continue
        outcome = "win" if float(pnl) > 0 else ("loss" if float(pnl) < 0 else "neutral")
        code = str(lot.get("code") or "")
        entry_d = str(lot.get("entry_date") or "")
        exit_d = str(lot.get("exit_date") or "")
        ex_part = f"、對 0050 超額 {float(ex_ret):+.2f}%" if ex_ret is not None else "、同期基準缺席"
        quote = (
            f"實盤對帳 {code}（{entry_d} 至 {exit_d}，持有 {lot.get('holding_days', 0)} 天）："
            f"淨損益 {float(pnl):+.0f} 元（報酬率 {f'{float(ret):+.2f}%' if ret is not None else '—'}{ex_part}）"
        )
        for rid in r_ids:
            out.append({
                "rule_id": str(rid),
                "outcome": outcome,
                "excess_pct": float(ex_ret) if ex_ret is not None else None,
                "evidence_quote": quote,
                "source": f"trade_review:{code}:{exit_d}",
                "evidence_type": "EXTRACTED",
                "ref_date": exit_d or None,
            })
    return out


def derive_rule_evidence_from_review(review_res: dict[str, Any]) -> list[dict[str, Any]]:
    """純唯讀轉換：從對帳單覆盤結果萃取出可餵入 research_lab.record_rule_evidence 之完整實績證據批次。

    優先讀取完整未截斷的 rule_evidence_batch（不受 closed_lots 顯示 300 筆上限影響）；
    不主動寫入磁碟，由呼叫端顯式核對後送入活規則帳本。
    """
    if not review_res or not review_res.get("ready"):
        return []
    prebuilt = review_res.get("rule_evidence_batch")
    if isinstance(prebuilt, list):
        return [dict(item) for item in prebuilt]
    return _build_rule_evidence_batch(list(reversed(review_res.get("closed_lots") or [])))


def review_csv_files(paths: list[Path], store: Store | None = None, *, ledger_path: Path | None = DEFAULT_LEDGER_PATH) -> dict[str, Any]:
    all_recs: list[dict[str, Any]] = []
    seen_keys: set[tuple] = set()
    prior_id_formats: dict[tuple, set[tuple[bool, bool]]] = {}
    total_rejected = 0
    total_duplicate = 0
    cross_file_deduped = 0
    for f_idx, p in enumerate(paths):
        raw = Path(p).read_bytes()
        recs, st_csv = parse_broker_csv_with_stats(_decode_csv_bytes(raw))
        total_rejected += st_csv["rejected_rows"]
        total_duplicate += st_csv["duplicate_rows"]
        for r in recs:
            r["file_idx"] = f_idx
        per_file_occ: dict[tuple, int] = {}
        file_formats: dict[tuple, set[tuple[bool, bool]]] = {}
        for r in recs:
            base_k = (r["date"], r["code"], r["side"], r["shares"], r["price"])
            id_format = (bool(r["order_id"]), bool(r["trade_id"]))
            previous_formats = prior_id_formats.get(base_k)
            if previous_formats and previous_formats != {id_format}:
                raise ValueError("跨檔重疊成交的識別欄位不一致，請以一致格式重新匯出或分開覆盤。")
            file_formats.setdefault(base_k, set()).add(id_format)
            if r["trade_id"]:
                dedup_k = ("fill", *base_k, r["order_id"], r["trade_id"])
            else:
                base_k = (*base_k, r["order_id"])
                occ = per_file_occ.get(base_k, 0) + 1
                per_file_occ[base_k] = occ
                dedup_k = ("occ", *base_k, occ)
            if dedup_k not in seen_keys:
                seen_keys.add(dedup_k)
                all_recs.append(r)
            else:
                cross_file_deduped += 1
        for key, formats in file_formats.items():
            prior_id_formats.setdefault(key, set()).update(formats)
    all_recs.sort(key=lambda x: (x["date"], x.get("file_idx", 0), x.get("ord", x["seq"])))
    return analyze_trade_records(
        all_recs,
        store=store,
        ledger_path=ledger_path,
        rejected_rows=total_rejected,
        duplicate_rows=total_duplicate,
        cross_file_deduped_rows=cross_file_deduped,
    )


SAMPLE_DEMO_CSV = """成交日期,股票代號,股票名稱,買賣別,成交股數,成交單價,手續費,交易稅
2026/02/10,2330,台積電,買進,1000,1100,940,0
2026/05/18,2330,台積電,賣出,1000,1450,1240,4350
2026/03/05,3017,奇鋐,買進,1000,620,530,0
2026/08/20,3017,奇鋐,賣出,1000,780,667,2340
2026/04/12,2603,長榮,買進,2000,215,368,0
2026/10/15,2603,長榮,賣出,2000,192,328,1152
"""


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="UAnalyze 6.0 個人券商對帳單 CSV 唯讀覆盤與統計顯著性檢定引擎")
    ap.add_argument("files", nargs="*", help="一或多個券商匯出之歷史成交 CSV 檔案路徑")
    ap.add_argument("--sample-demo", action="store_true", help="以內建範例 CSV 示範覆盤輸出結構")
    ap.add_argument("--verify-claim", action="store_true", help="離線驗算外部勝率／連勝／月報酬宣稱之尾端機率與倖存者偏差")
    ap.add_argument("--win-rate", type=float, default=None, help="宣稱勝率（0～1 小數，如 0.9259）")
    ap.add_argument("--trades", type=int, default=None, help="宣稱交易筆數（如 27）")
    ap.add_argument("--winning-months", type=int, default=None, help="宣稱連續獲利月數")
    ap.add_argument("--total-months", type=int, default=None, help="總觀察月數")
    ap.add_argument("--monthly-return", type=float, default=None, help="宣稱月報酬率（0～1 小數，如 0.20）")
    ap.add_argument("--payoff-ratio", type=float, default=None, help="宣稱盈虧比")
    ap.add_argument("--pool-size", type=int, default=1000, help="市場隨機嘗試者母體數（預設 1000）")
    ap.add_argument("--null-win-prob", type=float, default=0.5, help="虛無假設單次勝率（預設 0.5）")
    args = ap.parse_args(argv)

    if args.verify_claim:
        claim_res = verify_kol_claim(
            claimed_win_rate=args.win_rate,
            claimed_trades=args.trades,
            claimed_winning_months=args.winning_months,
            total_months=args.total_months,
            claimed_monthly_return=args.monthly_return,
            payoff_ratio=args.payoff_ratio,
            n_candidates_pool=args.pool_size,
            null_win_prob=args.null_win_prob,
        )
        print(json.dumps(claim_res, ensure_ascii=False, indent=2))
        return 0

    st = Store(readonly=True)
    try:
        if args.sample_demo:
            recs, st_csv = parse_broker_csv_with_stats(SAMPLE_DEMO_CSV)
            res = analyze_trade_records(
                recs,
                store=st,
                rejected_rows=st_csv["rejected_rows"],
                duplicate_rows=st_csv["duplicate_rows"],
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        if not args.files:
            ap.error("請指定至少一個 CSV 檔案路徑，或使用 --sample-demo / --verify-claim")
        res = review_csv_files([Path(p) for p in args.files], store=st)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    finally:
        st.db.close()


if __name__ == "__main__":
    sys.exit(main())
