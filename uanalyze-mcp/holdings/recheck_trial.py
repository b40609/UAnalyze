"""一週試用。獨立合成季報與帳本，沿用正式建卡、改版及核對流程。"""
from __future__ import annotations

import re
from contextlib import closing

from .judgement import number
from .portfolio import PRIVATE
from .research_lab import add_thesis_entry, audit_thesis_ledger, revise_thesis_entry
from .store import Store


def show(cards):
    for i, card in enumerate(cards, 1):
        print(f"{i}. {card['code']} v{card['version']}｜{card['thesis']}｜依據 {card['source_quote']}")
        print(f"   {card['verdict']}｜{card['reason']}")
        for old in card["history"]:
            labels = "、".join(c["label"] for c in old["kill_switches"])
            check = old["last_check"]
            print(f"   原版 v{old['version']}｜{labels}｜改版時 {check['verdict']}，{check['reason']}")
        for ck in card["ks_checks"]:
            value = "缺值" if ck["missing"] else f"{ck['current']}%"
            print(f"   認錯條件 {ck['label']}｜{ck['period']} {value}")


def trial(folder):
    print("論點重驗｜合成季報練習，僅供研究，不構成投資建議。")
    print("可用 A、B、C 區分案例。每個案例從 2026Q1 毛利率 30% 開始。")
    path = folder / "cards.json"
    store = Store(folder / "fixtures.db")
    with closing(store.db):
        for code in "ABC":
            if not store.series("fin_market", code, 1):
                observe(store, code, "2026Q1", 30)
        while True:
            cards = audit_thesis_ledger(store, path=path)["entries"]
            show(cards)
            choice = input("1 建卡　2 新季報　3 修改條件並保留舊版　Enter 離開 > ").strip()
            if not choice:
                return
            try:
                if choice == "3":
                    index = int(input("卡片序號 > "))
                    if not 1 <= index <= len(cards):
                        raise ValueError("請選現有卡片")
                    card = cards[index - 1]
                    result = revise_thesis_entry(store, entry_id=card["id"], expected_version=card["version"],
                                                 kill_switches=ask_rules(), path=path)
                elif choice in ("1", "2"):
                    code = input("案例 A / B / C > ").strip().upper()
                    if code not in ("A", "B", "C"):
                        raise ValueError("請選 A、B 或 C")
                    last = store.series("fin_market", code, 1)[0]
                    if choice == "2":
                        period = input(f"期別（須晚於 {last['date']}，格式 YYYYQn）> ").strip().upper()
                        if not re.fullmatch(r"[0-9]{4}Q[1-4]", period) or period <= last["date"]:
                            raise ValueError("期別無效或重複，保留原紀錄")
                        raw = input("單季毛利率 %（缺值請留白）> ").strip()
                        observe(store, code, period, float(raw) if raw else None)
                        continue
                    margin = last["gross_q"]
                    source = f"合成季報 {last['date']} 毛利率 " + ("缺值" if margin is None else f"{margin}%")
                    print(source)
                    result = add_thesis_entry(store, code=code, thesis=input("原假設 > "),
                                              source_quote=source, kill_switches=ask_rules(), path=path)
                else:
                    raise ValueError("請選 1、2 或 3")
                if not result["ok"]:
                    print(result["error"])
            except ValueError as exc:
                print(f"未寫入。{exc}")


def ask_rules():
    return [{"metric": "gm_lt", "threshold": float(input("單季毛利率低於幾 % 要重看？ > "))}]


def observe(store, code, period, value):
    if value is not None and not number(value):
        raise ValueError("請填有限數值")
    store.upsert("fin_market", [dict(code=code, date=period, market="sii",
                                     revenue_q=100, gross_q=value, src="synthetic")])


if __name__ == "__main__":
    trial(PRIVATE / "recheck_trial")
