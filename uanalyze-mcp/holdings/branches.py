"""券商分點：富邦 e01（MoneyDJ）公開頁面，只抓持股，個人低頻讀取（同主機 3 秒一次）。

兩種頁面
- 前 15 大買賣超：/z/zc/zco/zco_{code}_{n}.djhtm，n = 1 近一日、2 近五日、3 近十日、4 近 20 日、
  5 近 40 日、6 近 60 日、7 近 120 日、8 近 240 日。附合計買超、賣超張數與平均成本。
- 單一分點在單一檔的逐日買進、賣出張數：/z/zc/zco/zco0/zco0.djhtm?A={code}&BHID=..&b=..&C=1&D=起&E=迄&ver=V3

關鍵分點怎麼找（find_key_branches）
權證小哥的做法是「買在相對低點、賣在相對高點，買賣均價差 20% 以上，而且量夠大」。這裡把它量化，並補兩件事：
1. 用逐日買賣張數乘當日均價（(高+低+收)/3 估計），算每個分點的買均價、賣均價、已實現加未實現損益。
2. 擇時能力：分點淨買超之後 20 個交易日的股價報酬，用淨買超張數加權平均（買對方向為正）。
3. 排除隔日沖型：大買之後隔天賣掉大半的比例高的分點，另外標成「隔日沖型」。
分數只是排序參考，每個數字都附計算依據，不構成買賣建議。
"""
from __future__ import annotations

import datetime as dt
import html as _html
import json
import math
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from public_data import PublicHttp  # noqa: E402

from .sources import num  # noqa: E402

E01 = "https://fubon-ebrokerdj.fbs.com.tw"
PERIODS = {1: "1d", 2: "5d", 3: "10d", 4: "20d", 5: "40d", 6: "60d", 7: "120d", 8: "240d"}
BROKER_PATTERNS_PATH = Path(__file__).resolve().parent / "broker_patterns.json"

_PATTERNS_CACHE: dict | None = None
_PATTERNS_LOOKUP: dict[str, dict] = {}
_PATTERNS_NORM_LOOKUP: dict[str, dict] = {}


def normalize_broker_name(s: str) -> str:
    """將台股分點常見寫法（全半形、連字號、證券商全名等）正規化以利性格資料庫比對。"""
    if not s:
        return ""
    t = str(s).strip()
    t = re.sub(r"[\s\-－—_]+", "", t)
    t = t.replace("證券", "").replace("總公司", "")
    if t.startswith(("美商", "港商", "新加坡商")):
        t = t.replace("商", "", 1)
    if t.startswith("群益金鼎"):
        t = "群益" + t[4:]
    if t.startswith("華南永昌"):
        t = "華南" + t[4:]
    if t.startswith("國泰綜合"):
        t = "國泰" + t[4:]
    if t.startswith(("臺灣企銀", "台灣企銀")):
        t = "台企銀" + t[4:]
    if t.startswith(("台灣摩根士丹利", "摩根士丹利")):
        t = "台灣摩根"
    if t.startswith(("美商摩根大通", "摩根大通")):
        t = "摩根大通"
    if "台中港" in t:
        t = t.replace("台中港", "中港")
    return t


def load_broker_patterns(*, reload: bool = False) -> dict:
    """載入內建 122 家台灣券商分點交易性格資料庫（純本機 JSON，零連網）。"""
    global _PATTERNS_CACHE, _PATTERNS_LOOKUP, _PATTERNS_NORM_LOOKUP
    if _PATTERNS_CACHE is not None and not reload:
        return _PATTERNS_CACHE
    if not BROKER_PATTERNS_PATH.exists():
        _PATTERNS_CACHE = {"brokers": []}
        _PATTERNS_LOOKUP = {}
        _PATTERNS_NORM_LOOKUP = {}
        return _PATTERNS_CACHE
    data = json.loads(BROKER_PATTERNS_PATH.read_text(encoding="utf-8"))
    lookup: dict[str, dict] = {}
    norm_lookup: dict[str, dict] = {}
    for b in data.get("brokers") or []:
        nm = b.get("name") or ""
        if not nm:
            continue
        lookup[nm] = b
        norm_lookup[normalize_broker_name(nm)] = b
        for alias in b.get("aliases") or []:
            lookup[alias] = b
            norm_lookup[normalize_broker_name(alias)] = b
    _PATTERNS_CACHE = data
    _PATTERNS_LOOKUP = lookup
    _PATTERNS_NORM_LOOKUP = norm_lookup
    return _PATTERNS_CACHE


def get_broker_profile(broker_name: str) -> dict | None:
    """查詢單一券商分點性格設定（精準／別名／正規化比對）；未收錄回傳 None。"""
    if not broker_name:
        return None
    load_broker_patterns()
    name = str(broker_name).strip()
    if name in _PATTERNS_LOOKUP:
        return _PATTERNS_LOOKUP[name]
    norm = normalize_broker_name(name)
    return _PATTERNS_NORM_LOOKUP.get(norm)


def tag_broker(broker_name: str) -> list[str]:
    """回傳分點交易性格標籤清單（如 ['當沖', '隔日沖']）；未收錄回傳空清單。"""
    prof = get_broker_profile(broker_name)
    return list(prof.get("patterns") or []) if prof else []


def analyze_branch_styles(
    branch_list: list[dict],
    *,
    side: str = "buy",
    period_volume_lots: float | None = None,
) -> dict:
    """統計買超或賣超前 N 大分點群的交易性格張數、佔比與客觀微結構風險提醒（零買賣禁語）。"""
    total_net = sum(abs(float(b.get("net") or 0.0)) for b in branch_list)
    style_lots: dict[str, float] = {
        "當沖": 0.0, "隔日沖": 0.0, "短線": 0.0,
        "波段": 0.0, "散戶": 0.0, "避險造市": 0.0, "未分類": 0.0,
    }
    tagged: list[dict] = []
    overnight_brokers: list[str] = []
    retail_brokers: list[str] = []
    position_brokers: list[str] = []
    hedging_brokers: list[str] = []

    for b in branch_list:
        broker = str(b.get("name") or b.get("broker") or "").strip()
        net = abs(float(b.get("net") or 0.0))
        prof = get_broker_profile(broker)
        patterns = list(prof.get("patterns") or []) if prof else []
        row = dict(b)
        row["name"] = broker
        row["patterns"] = patterns
        row["tier"] = prof.get("tier", "統計歸納級") if prof else "未收錄"
        row["market_feature"] = prof.get("market_feature", "") if prof else ""
        tagged.append(row)

        if patterns:
            for p in patterns:
                if p in style_lots:
                    style_lots[p] += net
            if "隔日沖" in patterns:
                overnight_brokers.append(broker)
            if "散戶" in patterns:
                retail_brokers.append(broker)
            if "波段" in patterns:
                position_brokers.append(broker)
            if "避險造市" in patterns:
                hedging_brokers.append(broker)
        else:
            style_lots["未分類"] += net

    style_pct = {
        k: round(v / total_net * 100.0, 1) if total_net > 0 else 0.0
        for k, v in style_lots.items()
    }
    vol_ratio = (
        round(style_lots["隔日沖"] / period_volume_lots * 100.0, 1)
        if (period_volume_lots and period_volume_lots > 0)
        else None
    )

    alerts: list[str] = []
    if side == "buy" and total_net > 0:
        ov_pct = style_pct["隔日沖"]
        top1_core_ov = bool(
            tagged
            and "隔日沖" in (tagged[0].get("patterns") or [])
            and tagged[0].get("tier") == "核心指標級"
            and abs(float(tagged[0].get("net") or 0.0)) / total_net >= 0.20
        )
        if ov_pct >= 30.0 or (vol_ratio is not None and vol_ratio >= 8.0) or top1_core_ov:
            names_s = "、".join(overnight_brokers[:3]) or "隔日沖分點"
            v_msg = f"（佔當日成交量約 {vol_ratio}%）" if vol_ratio is not None else ""
            alerts.append(
                f"隔日沖倒貨預警：買超前列含知名隔日沖分點（{names_s}），"
                f"佔買超前 15 大達 {ov_pct}%{v_msg}，須留意次日開盤短線獲利了結賣壓。"
            )
        if retail_brokers and (style_pct["散戶"] >= 5.0 or (tagged and "散戶" in (tagged[0].get("patterns") or []))):
            alerts.append(
                f"散戶集散地偏熱：買超前列出現散戶指標分點（{'、'.join(retail_brokers[:3])}，佔 {style_pct['散戶']}%），籌碼趨向分散。"
            )
        if hedging_brokers and style_pct["避險造市"] >= 5.0:
            alerts.append(
                f"權證避險盤干擾：買超包含權證造市席位（{'、'.join(hedging_brokers[:3])}，佔 {style_pct['避險造市']}%），多屬衍生品 Delta 對沖單，非純基本面方向流量。"
            )
        if style_pct["波段"] >= 35.0:
            alerts.append(
                f"波段主力集中：買超前列以波段分點（{'、'.join(position_brokers[:3])}）為主，佔比達 {style_pct['波段']}%。"
            )
    elif side == "sell" and total_net > 0:
        if retail_brokers and style_pct["散戶"] >= 5.0:
            alerts.append(
                f"散戶指標賣超：散戶集散地（{'、'.join(retail_brokers[:3])}，佔賣超 {style_pct['散戶']}%）出現明顯減碼，可對照買方承接結構觀察浮額沉澱情形。"
            )
        if style_pct["波段"] >= 35.0:
            alerts.append(
                f"波段分點調節：賣超前列中波段分點（{'、'.join(position_brokers[:3])}）佔比達 {style_pct['波段']}%。"
            )

    return {
        "side": side,
        "total_net_lots": round(total_net, 1),
        "style_lots": {k: round(v, 1) for k, v in style_lots.items()},
        "style_pct": style_pct,
        "overnight_vol_ratio_pct": vol_ratio,
        "overnight_brokers": overnight_brokers[:5],
        "retail_brokers": retail_brokers[:5],
        "position_brokers": position_brokers[:5],
        "hedging_brokers": hedging_brokers[:5],
        "alerts": alerts,
        "tagged": tagged,
    }


def analyze_top_branch_styles(
    buy_rows: list[dict],
    sell_rows: list[dict],
    *,
    volume_lots: float | None = None,
) -> dict:
    """同時剖析買超與賣超前 15 大分點之交易性格佔比與風險提醒。"""
    buy_res = analyze_branch_styles(buy_rows, side="buy", period_volume_lots=volume_lots)
    sell_res = analyze_branch_styles(sell_rows, side="sell", period_volume_lots=volume_lots)
    return {
        "buy": buy_res,
        "sell": sell_res,
        "overnight_buy_pct": buy_res["style_pct"]["隔日沖"],
        "overnight_vol_ratio_pct": buy_res["overnight_vol_ratio_pct"],
        "overnight_brokers": buy_res["overnight_brokers"],
        "position_buy_pct": buy_res["style_pct"]["波段"],
        "retail_buy_pct": buy_res["style_pct"]["散戶"],
        "hedging_buy_pct": buy_res["style_pct"]["避險造市"],
        "alerts": buy_res["alerts"] + sell_res["alerts"],
    }


def _decode(raw: bytes) -> str:
    return raw.decode("cp950", "replace")


def _cells(tr: str) -> list[str]:
    return re.findall(r"<td[^>]*>(.*?)</td>", tr, flags=re.S | re.I)


def _text(cell: str) -> str:
    return _html.unescape(re.sub(r"<[^>]+>", "", cell)).strip()


def _bid(cell: str) -> str | None:
    m = re.search(r"[?&]b=([0-9A-Za-z]+)", cell)
    return m.group(1) if m else None


def parse_top(raw: bytes, code: str, date: str, period: str, src: str) -> tuple[list[dict], dict | None]:
    """回傳（前 15 大列, 合計）。每列：side buy/sell、rank、branch_id、name、buy、sell、net、pct。"""
    t = _decode(raw)
    rows, summary = [], {}
    rank = 0
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", t, flags=re.S | re.I):
        c = _cells(tr)
        if len(c) == 10 and "zco0" in c[0] + c[5]:
            rank += 1
            for side, off in (("buy", 0), ("sell", 5)):
                bid = _bid(c[off])
                if not bid:
                    continue
                rows.append({"code": code, "date": date, "period": period, "side": side, "rank": rank,
                             "branch_id": bid, "name": _text(c[off]), "buy": num(_text(c[off + 1])),
                             "sell": num(_text(c[off + 2])), "net": num(_text(c[off + 3])),
                             "pct": num(_text(c[off + 4]).rstrip("%")), "src": src})
        elif len(c) == 4:
            k1, v1, k2, v2 = (_text(x) for x in c)
            if k1 == "合計買超張數":
                summary.update(buy_total=num(v1), sell_total=num(v2))
            elif k1 == "平均買超成本":
                summary.update(buy_cost=num(v1), sell_cost=num(v2))
    if summary:
        summary.update(code=code, date=date, period=period, src=src)
    return rows, (summary or None)


def parse_daily(raw: bytes, code: str, branch_id: str, src: str) -> list[dict]:
    t = _decode(raw)
    out = []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", t, flags=re.S | re.I):
        c = [_text(x) for x in _cells(tr)]
        if len(c) == 5 and re.fullmatch(r"\d{4}/\d{2}/\d{2}", c[0]):
            out.append({"code": code, "branch_id": branch_id, "date": c[0].replace("/", "-"),
                        "buy": num(c[1]) or 0, "sell": num(c[2]) or 0, "src": src})
    return out


class BranchSource:
    def __init__(self, http: PublicHttp | None = None, today: dt.date | None = None):
        self.http = http or PublicHttp()
        self.today = today or dt.date.today()

    def top(self, code: str, n: int, date: str):
        url = f"{E01}/z/zc/zco/zco_{code}_{n}.djhtm"
        raw, _ = self.http.fetch(url, ttl=6 * 3600)
        return parse_top(raw, code, date, PERIODS[n], url)

    def daily(self, code: str, branch_id: str, start: dt.date, end: dt.date):
        url = (f"{E01}/z/zc/zco/zco0/zco0.djhtm?A={code}&BHID={branch_id}&b={branch_id}&C=1"
               f"&D={start.isoformat()}&E={end.isoformat()}&ver=V3")
        raw, _ = self.http.fetch(url, ttl=None if end < self.today else 6 * 3600)
        return parse_daily(raw, code, branch_id, url)


# ── 關鍵分點分析（純計算） ───────────────────────────────────────────

def est_price(p: dict) -> float:
    """當日成交均價的估計：(高 + 低 + 收) / 3；缺高低時用收盤。"""
    h, l, c = p.get("high"), p.get("low"), p["close"]
    return (h + l + c) / 3 if h and l else c


def analyze_branch(daily: list[dict], prices: list[dict], horizon: int = 20) -> dict | None:
    """daily：單一分點逐日 {date,buy,sell}；prices：該股日 K（含 high/low/close/volume）。"""
    px = {p["date"]: p for p in prices if p.get("close")}
    dates = [p["date"] for p in prices if p.get("close")]
    idx = {d: i for i, d in enumerate(dates)}
    rows = [r for r in daily if r["date"] in px]
    if not rows:
        return None
    rows.sort(key=lambda r: r["date"])
    B = sum(r["buy"] for r in rows)
    S = sum(r["sell"] for r in rows)
    if B + S == 0:
        return None
    buy_amt = sum(r["buy"] * est_price(px[r["date"]]) for r in rows)
    sell_amt = sum(r["sell"] * est_price(px[r["date"]]) for r in rows)
    last = px[dates[-1]]["close"]
    pnl = (sell_amt - buy_amt + (B - S) * last) * 1000  # 元（1 張 = 1000 股）
    gross = (buy_amt + sell_amt) / 2 * 1000
    first_i = idx[rows[0]["date"]]
    vol = sum(p.get("volume") or 0 for p in prices[first_i:])
    # 擇時：淨買超後 horizon 日報酬，以淨買超張數加權（優先採用除權息減資還原價 adj_close，避免除息日假暴賠）
    num_, den = 0.0, 0.0
    for r in rows:
        i = idx[r["date"]]
        if i + horizon < len(dates):
            net = r["buy"] - r["sell"]
            p0_obj, p1_obj = px[dates[i]], px[dates[i + horizon]]
            c0 = p0_obj["adj_close"] if p0_obj.get("adj_close") is not None else p0_obj["close"]
            c1 = p1_obj["adj_close"] if p1_obj.get("adj_close") is not None else p1_obj["close"]
            fwd = (c1 / c0 - 1) if c0 > 0 else 0.0
            num_ += net * fwd
            den += abs(net)
    timing = num_ / den * 100 if den else None
    # 隔日沖：當日淨買超 >= 該分點平均每日成交（買＋賣），隔天「淨賣超」>= 當日淨買超的 70%
    # （隔日沖分點天天大進大出，平均值本身就大，門檻設 1 倍；看淨賣超才不會把天天雙向進出的外資券商誤判）
    byd = {r["date"]: r for r in rows}
    avg_day = (B + S) / max(1, len(rows))
    big, flip = 0, 0
    for r in rows:
        net = r["buy"] - r["sell"]
        if net > 0 and net >= avg_day:
            i = idx[r["date"]]
            if i + 1 < len(dates):
                big += 1
                nxt = byd.get(dates[i + 1])
                if nxt and nxt["sell"] - nxt["buy"] >= 0.7 * net:
                    flip += 1
    return {
        "days": len(rows), "buy": round(B), "sell": round(S), "net": round(B - S),
        "buy_avg": round(buy_amt / B, 2) if B else None, "sell_avg": round(sell_amt / S, 2) if S else None,
        "spread_pct": round((sell_amt / S) / (buy_amt / B) * 100 - 100, 1) if B and S else None,
        "pnl": round(pnl), "ret_pct": round(pnl / gross * 100, 1) if gross else None,
        "share_pct": round((B + S) / (2 * vol) * 100, 2) if vol else None,
        "timing_pct": round(timing, 2) if timing is not None else None,
        "flip_ratio": round(flip / big, 2) if big >= 3 else None, "big_buys": big,
        "first": rows[0]["date"], "last": rows[-1]["date"],
    }


def classify(a: dict) -> str:
    if a.get("flip_ratio") is not None and a["flip_ratio"] >= 0.5:
        return "隔日沖型"
    if (a.get("spread_pct") or 0) >= 20 and min(a["buy"], a["sell"]) > 0 and (a.get("share_pct") or 0) >= 0.5:
        return "低買高賣"
    if a["net"] > 0 and (a.get("timing_pct") or 0) > 0:
        return "波段吸籌"
    if a["net"] < 0 and (a.get("timing_pct") or 0) > 0:
        return "高檔調節"
    return "一般"


def score(a: dict) -> float:
    """排序分數：損益佔交易額（最多 ±100）× 量的權重 ＋ 擇時；隔日沖型扣分。"""
    ret = max(-100.0, min(100.0, a.get("ret_pct") or 0))
    w = math.sqrt(min(a.get("share_pct") or 0, 10) / 10)  # 量越大越可信，10% 封頂
    s = ret * w + (a.get("timing_pct") or 0) * 2 * w
    if (a.get("spread_pct") or 0) >= 20:
        s += 10 * w  # 權證小哥的兩成價差門檻
    if classify(a) == "隔日沖型":
        s -= 30
    return round(s, 2)


FOREIGN_WORDS = ("美商", "新加坡商", "港商", "英商", "法商", "德商", "瑞士商", "日商", "摩根", "高盛", "瑞銀", "花旗",
                 "美林", "麥格理", "野村", "大和", "法銀", "德意志", "匯豐", "巴克萊", "瑞信", "里昂", "星展")


def is_foreign(name: str) -> bool:
    """外資券商替多家法人下單，不是單一主力；另外標出來。"""
    return any(w in name for w in FOREIGN_WORDS)


def find_key_branches(by_branch: dict[str, list[dict]], names: dict[str, str], prices: list[dict],
                      top_n: int = 5, min_share: float = 0.3) -> list[dict]:
    out = []
    for bid, daily in by_branch.items():
        a = analyze_branch(daily, prices)
        if not a or (a.get("share_pct") or 0) < min_share:
            continue
        name = names.get(bid, bid)
        prof = get_broker_profile(name)
        a.update(
            branch_id=bid,
            name=name,
            type=classify(a),
            score=score(a),
            foreign=is_foreign(name),
            known_patterns=list(prof.get("patterns") or []) if prof else [],
            known_tier=prof.get("tier") if prof else None,
        )
        out.append(a)
    out.sort(key=lambda x: -x["score"])
    key = [x for x in out if x["type"] != "隔日沖型" and x["score"] > 0][:top_n]
    flips = [x for x in out if x["type"] == "隔日沖型"][:3]
    for x in key:
        x["role"] = "關鍵"
    for x in flips:
        x["role"] = "隔日沖"
    return key + flips


def concentration(summary: dict | None, volume_lots: float | None) -> float | None:
    """權證小哥的籌碼集中度：(前 15 大買超合計 − 前 15 大賣超合計) ÷ 期間成交量。"""
    if not summary or not volume_lots or summary.get("buy_total") is None:
        return None
    return round((summary["buy_total"] - (summary.get("sell_total") or 0)) / volume_lots * 100, 2)


def dumps(o) -> str:
    return json.dumps(o, ensure_ascii=False)
