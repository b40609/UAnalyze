"""讀持股清單（private/holdings-*.csv），合併多帳戶，對應股票代號。

CSV 欄位：帳戶,名稱,類別,市價,均價,股數,損益,報酬率%
- 類別：現股、融資、可轉債。
- 可轉債改看標的股（CB_UNDERLYING），轉換價與溢價率另記在 private/ua_data 的 manual 欄。
- 持股清單只在本機，不進 git。
"""
from __future__ import annotations

import csv
import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path

PRIVATE = Path(__file__).resolve().parents[2] / "private"
CB_MAP_FILE = PRIVATE / "cb_map.json"
_CB_SUFFIX_RE = re.compile(r"[一二三四五六七八九十]+$")


def _cb_underlying(name: str, kind: str) -> str | None:
    """可轉債名稱 → 標的股名稱（先查本機 private/cb_map.json，未設定時依台股可轉債尾碼中文期次推導）。"""
    if kind != "可轉債":
        return None
    if CB_MAP_FILE.exists():
        try:
            mp = json.loads(CB_MAP_FILE.read_text(encoding="utf-8"))
            if isinstance(mp, dict) and name in mp:
                return str(mp[name])
        except Exception:
            pass
    stripped = _CB_SUFFIX_RE.sub("", name).strip()
    return stripped if stripped and stripped != name else None


@dataclass
class Lot:
    account: str
    kind: str          # 現股、融資、可轉債
    price: float       # 清單上的市價
    avg: float | None  # 均價（有些配股或零股沒有）
    shares: float      # 股數；可轉債是「張數 × 1000」，與市價相乘即市值
    pnl: float         # 清單上的損益


@dataclass
class Holding:
    name: str                      # 清單上的名稱（去掉 *）
    code: str | None = None
    market: str | None = None      # sii 上市、otc 上櫃
    underlying_of: str | None = None  # 若是可轉債，原本的名稱
    lots: list[Lot] = field(default_factory=list)
    weight: float | None = None    # 只有比重的觀察組合清單：比重 %，沒有股數與成本

    @property
    def shares(self) -> float:
        return sum(lot.shares for lot in self.lots)

    @property
    def kinds(self) -> list[str]:
        return sorted({lot.kind for lot in self.lots})

    def market_value(self, close: float | None) -> float:
        """可轉債沒有標的股價可直接換算，維持清單市價。"""
        total = 0.0
        for lot in self.lots:
            p = lot.price if (lot.kind == "可轉債" or close is None) else close
            total += p * lot.shares
        return total

    def pnl(self, close: float | None) -> float:
        """清單損益 + （最新收盤 − 清單市價）× 股數；可轉債維持清單損益。"""
        total = 0.0
        for lot in self.lots:
            if lot.kind == "可轉債" or close is None:
                total += lot.pnl
            else:
                total += lot.pnl + (close - lot.price) * lot.shares
        return total

    def cost(self) -> float:
        return sum(lot.price * lot.shares - lot.pnl for lot in self.lots)

    def pnl_pct(self, close: float | None) -> float | None:
        """只用有均價的部位算報酬率（配股、零股沒有均價，算進去會失真）。"""
        lots = [x for x in self.lots if x.avg]
        if not lots:
            return None
        cost = sum(x.avg * x.shares for x in lots)
        pnl = sum((x.price if (x.kind == "可轉債" or close is None) else close) * x.shares - x.avg * x.shares for x in lots)
        return round(pnl / cost * 100, 2) if cost else None


def has_holdings_csv(private: Path = PRIVATE) -> bool:
    """本機是否存在個人持股檔（private/holdings-*.csv）。無持股檔時系統仍可完全作為全市場選股與研究工具運作。"""
    return bool(list(private.glob("holdings-*.csv")))


def latest_holdings_csv(private: Path = PRIVATE) -> Path:
    files = sorted(private.glob("holdings-*.csv"))
    if not files:
        raise FileNotFoundError(f"{private} 找不到 holdings-*.csv")
    return files[-1]


def _f(s):
    s = (s or "").replace(",", "").strip()
    if not s:
        return None
    v = float(s)
    return v if math.isfinite(v) else None


def load(path: Path | None = None) -> tuple[list[Holding], str]:
    path = path or latest_holdings_csv()
    by_name: dict[str, Holding] = {}
    with open(path, encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            raw = r["名稱"].strip()
            name = raw.rstrip("*")
            kind = r["類別"].strip()
            under = _cb_underlying(name, kind)
            key = under or name
            h = by_name.setdefault(key, Holding(name=key, underlying_of=name if under else None))
            h.lots.append(Lot(account=r["帳戶"].strip(), kind=kind, price=_f(r["市價"]) or 0,
                              avg=_f(r["均價"]), shares=_f(r["股數"]) or 0, pnl=_f(r["損益"]) or 0))
    return list(by_name.values()), path.stem.replace("holdings-", "")


def load_optional(path: Path | None = None, private: Path = PRIVATE) -> tuple[list[Holding], str | None]:
    """容錯讀取個人持股清單：找不到 holdings-*.csv 時回傳 ([], None) 而非拋出例外。"""
    if path is not None:
        return load(path)
    files = sorted(private.glob("holdings-*.csv"))
    if not files:
        return [], None
    return load(files[-1])


def resolve_codes(holdings: list[Holding], names: dict[str, dict]) -> list[str]:
    """names：{code: {code, market, name}}。回傳對不到的名稱。"""
    by_name = {}
    for c, r in names.items():
        if len(c) == 4 and c.isdigit():  # 普通股優先佔位，避免被同名衍生商品覆蓋
            by_name.setdefault(r["name"].rstrip("*"), r)
    for c, r in names.items():
        if r.get("name"):  # 補入 ETF、特別股、興櫃等獨有名稱
            by_name.setdefault(r["name"].rstrip("*"), r)
    missing = []
    for h in holdings:
        r = names.get(h.name) if h.name in names else by_name.get(h.name)  # 也接受直接寫代號
        if r is None:
            cands = [v for k, v in by_name.items() if k.startswith(h.name) or h.name.startswith(k)]
            r = cands[0] if len(cands) == 1 else None
        if r is None:
            missing.append(h.name)
            continue
        h.code, h.market = r["code"], r["market"]
        if h.name == r["code"]:
            h.name = r["name"].rstrip("*")
    return missing


# ── 其他人的持股（只有比重）、本機完整庫存組合（含股數成本損益，絕不外發）與觀察清單 ──
# private/portfolios/<名稱>.csv，欄位：名稱,比重（比重可空白，空白就平均分配）。
# private/portfolios_local/<名稱>.csv，欄位同主持股 CSV（帳戶,名稱,類別,市價,均價,股數,損益,報酬率%），僅存本機不進 share.py。
# private/watchlist.csv，欄位：名稱（想體檢、但沒持有的股票）。都在 private/，不進 git。
PORTFOLIO_DIR = PRIVATE / "portfolios"
LOCAL_PORTFOLIO_DIR = PRIVATE / "portfolios_local"
WATCHLIST = PRIVATE / "watchlist.csv"


def load_weights(path: Path) -> tuple[list[Holding], str]:
    rows = []
    with open(path, encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            name = (r.get("名稱") or "").strip().rstrip("*")
            if name and name not in [x[0] for x in rows]:
                rows.append((name, _f(r.get("比重"))))
    if not rows:
        return [], path.stem
    rows = [(n, (w if (w is not None and w >= 0.0) else None)) for n, w in rows]
    given = sum(w for _, w in rows if w is not None)
    blank = [n for n, w in rows if w is None]
    rest = max(0.0, 100 - given) / len(blank) if blank else 0.0
    return [Holding(name=n, weight=round(rest if w is None else w, 4)) for n, w in rows], path.stem


def other_portfolios(d: Path = PORTFOLIO_DIR) -> list[tuple[str, list[Holding]]]:
    return [(f.stem, load_weights(f)[0]) for f in sorted(d.glob("*.csv"))] if d.exists() else []


def local_portfolios(d: Path = LOCAL_PORTFOLIO_DIR) -> list[tuple[str, Path]]:
    """本機專屬親友／分帳戶完整庫存組合（含股數、買進均價、損益；與 share.py 物理隔離絕不對外發佈）。"""
    return [(f.stem, f) for f in sorted(d.glob("*.csv"))] if d.exists() else []


def watchlist(path: Path = WATCHLIST) -> list[Holding]:
    return load_weights(path)[0] if path.exists() else []


def universe(names: dict[str, dict], holdings_csv: Path | None = None) -> list[Holding]:
    """每日要抓個股細項資料的清單：主持股（若存在）＋本機完整組合＋其他比重組合＋觀察清單（依代號去重）。"""
    main_hs, _ = load_optional(holdings_csv)
    local_groups = []
    for _, lp in local_portfolios():
        try:
            local_groups.append(load(lp)[0])
        except Exception:
            pass
    groups = [main_hs] + local_groups + [hs for _, hs in other_portfolios()] + [watchlist()]
    out: dict[str, Holding] = {}
    for hs in groups:
        resolve_codes(hs, names)
        for h in hs:
            if h.code and h.code not in out:
                out[h.code] = h
    return list(out.values())
