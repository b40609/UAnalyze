"""讀持股清單（private/holdings-*.csv），合併多帳戶，對應股票代號。

CSV 欄位：帳戶,名稱,類別,市價,均價,股數,損益,報酬率%
- 類別：現股、融資、可轉債。
- 可轉債改看標的股（CB_UNDERLYING），轉換價與溢價率另記在 private/ua_data 的 manual 欄。
- 持股清單只在本機，不進 git。
"""
from __future__ import annotations

import csv
from dataclasses import dataclass, field
from pathlib import Path

PRIVATE = Path(__file__).resolve().parents[2] / "private"

# 可轉債名稱 → 標的股名稱（Ryan 2026-11-21：擎亞二看 8096 擎亞）
CB_UNDERLYING = {"擎亞二": "擎亞"}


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


def latest_holdings_csv(private: Path = PRIVATE) -> Path:
    files = sorted(private.glob("holdings-*.csv"))
    if not files:
        raise FileNotFoundError(f"{private} 找不到 holdings-*.csv")
    return files[-1]


def _f(s):
    s = (s or "").replace(",", "").strip()
    return float(s) if s else None


def load(path: Path | None = None) -> tuple[list[Holding], str]:
    path = path or latest_holdings_csv()
    by_name: dict[str, Holding] = {}
    with open(path, encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            raw = r["名稱"].strip()
            name = raw.rstrip("*")
            under = CB_UNDERLYING.get(name)
            key = under or name
            h = by_name.setdefault(key, Holding(name=key, underlying_of=name if under else None))
            h.lots.append(Lot(account=r["帳戶"].strip(), kind=r["類別"].strip(), price=_f(r["市價"]) or 0,
                              avg=_f(r["均價"]), shares=_f(r["股數"]) or 0, pnl=_f(r["損益"]) or 0))
    return list(by_name.values()), path.stem.replace("holdings-", "")


def resolve_codes(holdings: list[Holding], names: dict[str, dict]) -> list[str]:
    """names：{code: {code, market, name}}。回傳對不到的名稱。"""
    by_name = {}
    for c, r in names.items():
        if len(c) == 4 and c.isdigit():  # 只對普通股
            by_name.setdefault(r["name"].rstrip("*"), r)
    missing = []
    for h in holdings:
        r = by_name.get(h.name)
        if r is None:
            cands = [v for k, v in by_name.items() if k.startswith(h.name) or h.name.startswith(k)]
            r = cands[0] if len(cands) == 1 else None
        if r is None:
            missing.append(h.name)
            continue
        h.code, h.market = r["code"], r["market"]
    return missing
