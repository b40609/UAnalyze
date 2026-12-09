"""每日更新不該被「加值資料的一個月份」拖垮（2026-12-09；100% 離線）。

事故：2026-12-08 18:30 每日更新 exit 10。`build` 在補個股本益比歷史（河流圖用）時，
上櫃個股某個月沒有資料，解析器拿錯表、找不到「日期」欄而丟例外，整個總表沒建出來。

涵蓋：
1. 解析器用欄位認表：該月沒資料回空清單；有資料照常解析；欄位真的對不上（來源改版）才丟錯誤。
2. 屬性：不管兩張表怎麼排、另一張表裡放什麼，只要本益比表在，就只解析本益比表，而且不丟例外。
3. `per_history`：單一月份解析失敗就略過並回報，其餘月份照常寫入；連不上來源的錯誤照舊往上丟。
"""
from __future__ import annotations

import datetime as dt
import itertools
import json
import random
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from holdings import update as update_mod
from holdings.sources import PER_MONTH_FIELDS, PublicDataError, parse_stock_per_month
from holdings.store import Store

SRC = "https://example.test/per"
PER_FIELDS = ["日期", "本益比", "殖利率(%)", "股利年度", "股價淨值比", "財報年/季"]
DIV_TABLE = {"title": "", "fields": ["股利所屬年度", "114", "113", "112"], "data": [["每股股利", "3.5", "3.0", "2.5"]]}


def _tpex(per_rows: list[list[str]], *, per_fields: list[str] | None = None, extra: list[dict] | None = None,
          per_first: bool = True) -> bytes:
    per = {"title": "上櫃股票個股本益比、殖利率、股價淨值比(依代碼查詢)", "fields": per_fields or PER_FIELDS, "data": per_rows}
    others = [DIV_TABLE] if extra is None else extra
    tables = [per, *others] if per_first else [*others, per]
    return json.dumps({"tables": tables, "date": "20261201", "stat": "ok"}, ensure_ascii=False).encode("utf-8")


def _row(day: int, pe: str = "18.5", pb: str = "2.10", y: str = "3.20") -> list[str]:
    return [f"115/12/{day:02d}", pe, y, "114", pb, "115/3"]


class TestPerMonthParser(unittest.TestCase):
    def test_month_without_data_returns_empty_instead_of_parsing_the_dividend_table(self):
        """12-08 的事故原樣：本益比表 0 列、股利年度表 1 列（主 checkout 快取裡有 49 筆這種回應）。"""
        self.assertEqual(parse_stock_per_month(_tpex([]), "7792", SRC), [])
        legacy_fields = ["日期", "本益比", "殖利率(%)", "股利年度", "股價淨值比"]  # 2021～2022 的回應少一欄「財報年/季」
        empty_div = {"title": "", "fields": ["股利所屬年度", "", "", ""], "data": [["每股股利", "", "", ""]]}
        self.assertEqual(parse_stock_per_month(_tpex([], per_fields=legacy_fields, extra=[empty_div]), "7792", SRC), [])

    def test_month_with_data_is_parsed_by_field_name(self):
        got = parse_stock_per_month(_tpex([_row(1), _row(2, pe="-", pb="2.12")]), "5309", SRC)
        self.assertEqual(got, [
            {"code": "5309", "date": "2026-12-01", "pe": 18.5, "pb": 2.10, "yield": 3.20, "src": SRC},
            {"code": "5309", "date": "2026-12-02", "pe": None, "pb": 2.12, "yield": 3.20, "src": SRC},
        ])

    def test_twse_shape_still_works(self):
        raw = json.dumps({"stat": "OK", "fields": ["日期", "殖利率(%)", "股利年度", "本益比", "股價淨值比", "財報年/季"],
                          "data": [["115年12月01日", "1.50", "114", "25.10", "6.80", "115/3"]]}, ensure_ascii=False).encode("utf-8")
        self.assertEqual(parse_stock_per_month(raw, "2330", SRC),
                         [{"code": "2330", "date": "2026-12-01", "pe": 25.1, "pb": 6.8, "yield": 1.5, "src": SRC}])
        no_data = json.dumps({"stat": "很抱歉，沒有符合條件的資料!"}, ensure_ascii=False).encode("utf-8")
        self.assertEqual(parse_stock_per_month(no_data, "2330", SRC), [])
        ok_but_empty = json.dumps({"stat": "OK", "fields": [], "data": []}).encode("utf-8")
        self.assertEqual(parse_stock_per_month(ok_but_empty, "2330", SRC), [])

    def test_real_schema_drift_is_loud(self):
        """來源真的改了欄位名稱：不能安靜地回空清單（那樣河流圖會永遠缺資料卻沒人知道）。"""
        renamed = [f if f != "本益比" else "本益比(倍)" for f in PER_FIELDS]
        with self.assertRaises(ValueError) as ctx:
            parse_stock_per_month(_tpex([_row(1)], per_fields=renamed), "5309", SRC)
        self.assertIn("欄位契約不相符", str(ctx.exception))
        twse = json.dumps({"stat": "OK", "fields": ["日期", "PER", "PBR"], "data": [["115年12月01日", "1", "2"]]}, ensure_ascii=False).encode("utf-8")
        with self.assertRaises(ValueError):
            parse_stock_per_month(twse, "2330", SRC)

    def test_property_any_layout_with_the_per_table_present_parses_only_that_table(self):
        """屬性測試（固定亂數種子，可重現）：欄位順序任意、兩張表先後任意、旁邊的表內容任意、資料 0～20 列。

        不變量：回傳筆數等於本益比表的列數；每筆的值等於「依欄位名稱」取出的值；永遠不丟例外。
        """
        rng = random.Random(20261208)
        base = ["日期", "本益比", "殖利率(%)", "股利年度", "股價淨值比", "財報年/季"]
        junk_tables = [
            DIV_TABLE,
            {"title": "", "fields": ["股利所屬年度", "", "", ""], "data": [["x", "", "", ""]]},
            {"title": "說明", "fields": ["備註"], "data": [["資料僅供參考"], ["第二列"]]},
            {"title": "空表", "fields": ["日期", "別的欄位"], "data": []},
            {"title": "只有部分同名欄位", "fields": ["日期", "本益比"], "data": [["115/12/01", "9.9"]]},
        ]
        for case in range(300):
            fields = base[:] if case % 3 else base[:5]
            rng.shuffle(fields)
            n = rng.choice([0, 0, 1, 2, 5, 20])
            rows, want = [], []
            for k in range(n):
                vals = {"日期": f"115/{rng.randint(1, 12):02d}/{k + 1:02d}", "本益比": rng.choice(["-", "12.34", "1,234.5", "0.00"]),
                        "殖利率(%)": rng.choice(["0.00", "3.21", "-"]), "股利年度": "114", "股價淨值比": rng.choice(["1.05", "-", "10.00"]),
                        "財報年/季": "115/3"}
                rows.append([vals[f] for f in fields])
                want.append(vals)
            extra = rng.sample(junk_tables, rng.randint(0, 3))
            raw = _tpex(rows, per_fields=fields, extra=extra, per_first=rng.random() < 0.5)
            got = parse_stock_per_month(raw, "9999", SRC)
            self.assertEqual(len(got), n, f"case {case}：{fields} extra={[t['title'] for t in extra]}")
            for g, w in zip(got, want):
                yy, mm, dd = w["日期"].split("/")
                self.assertEqual(g["date"], f"{int(yy) + 1911:04d}-{mm}-{dd}")
                for key, col in (("pe", "本益比"), ("pb", "股價淨值比"), ("yield", "殖利率(%)")):
                    expect = None if w[col] == "-" else float(w[col].replace(",", ""))
                    self.assertEqual(g[key], expect, f"case {case} {key}")

    def test_needed_fields_constant_matches_what_the_parser_reads(self):
        self.assertEqual(PER_MONTH_FIELDS, ("日期", "本益比", "股價淨值比", "殖利率(%)"))


class _Holding:
    def __init__(self, code: str, market: str):
        self.code, self.market = code, market


class _FakeSource:
    """假的行情來源：指定哪些（代號, 月份）回什麼或丟什麼。"""

    def __init__(self, behaviour):
        self.behaviour = behaviour
        self.calls: list[tuple[str, str]] = []

    def per_month(self, code: str, market: str, month_first: dt.date) -> list[dict]:
        ym = month_first.strftime("%Y-%m")
        self.calls.append((code, ym))
        return self.behaviour(code, market, month_first)


def _good_month(code: str, _market: str, m0: dt.date) -> list[dict]:
    return [{"code": code, "date": m0.replace(day=d).isoformat(), "pe": 10.0 + d, "pb": 1.5, "yield": 3.0, "src": SRC} for d in range(1, 11)]


class TestPerHistoryKeepsGoing(unittest.TestCase):
    TODAY = dt.date(2026, 12, 8)

    def _run(self, behaviour, holdings=None, years: int = 1):
        st = Store(":memory:")
        src = _FakeSource(behaviour)
        logs: list[str] = []
        errors: list[str] = []
        n = update_mod.per_history(st, src, holdings or [_Holding("7792", "otc"), _Holding("2330", "sii")], self.TODAY,
                                   years=years, log=logs.append, errors=errors)
        return st, src, logs, errors, n

    def test_one_unparseable_month_is_skipped_and_reported_while_the_rest_is_written(self):
        def behaviour(code, market, m0):
            if code == "7792" and m0.strftime("%Y-%m") == "2026-03":
                raise ValueError("list.index(x): x not in list")  # 12-08 當時的錯誤訊息
            return _good_month(code, market, m0)

        st, src, logs, errors, n = self._run(behaviour)
        months = len(update_mod.month_starts(self.TODAY, 12))
        self.assertEqual(len(src.calls), months * 2, "失敗之後的月份與下一檔都要繼續抓")
        self.assertEqual(n, months * 2 - 1)
        self.assertEqual(len(errors), 1)
        self.assertIn("7792 2026-03", errors[0])
        self.assertTrue(any("1 個月份解析失敗" in x for x in logs), logs)
        got = {r[0]: r[1] for r in st.db.execute("SELECT code, COUNT(DISTINCT substr(date, 1, 7)) FROM per GROUP BY code")}
        self.assertEqual(got, {"7792": months - 1, "2330": months})

    def test_no_failures_means_no_error_list_and_no_extra_log_line(self):
        _st, _src, logs, errors, _n = self._run(_good_month)
        self.assertEqual(errors, [])
        self.assertEqual(len(logs), 1)

    def test_source_unreachable_still_stops_the_run(self):
        """連不上來源不是「一個月份解析不了」：照舊往上丟，讓每日更新照原本的規則判定失敗。"""
        def behaviour(_code, _market, _m0):
            raise PublicDataError("連不上來源")

        with self.assertRaises(PublicDataError):
            self._run(behaviour)

    def test_property_any_mix_of_failing_months_never_raises_and_accounts_for_every_month(self):
        """屬性測試：任意挑一批（代號, 月份）解析失敗，結果都要滿足「寫入的月份數＋失敗的月份數＝該抓的月份數」。"""
        rng = random.Random(1208)
        holdings = [_Holding("7792", "otc"), _Holding("5309", "otc"), _Holding("2330", "sii")]
        months = [m.strftime("%Y-%m") for m in update_mod.month_starts(self.TODAY, 12)]
        universe = list(itertools.product([h.code for h in holdings], months))
        for exc_type in (ValueError, KeyError, IndexError, TypeError):
            for _ in range(10):
                bad = set(rng.sample(universe, rng.randint(0, len(universe))))

                def behaviour(code, market, m0, bad=bad, exc_type=exc_type):
                    if (code, m0.strftime("%Y-%m")) in bad:
                        raise exc_type("壞掉的回應")
                    return _good_month(code, market, m0)

                st, _src, _logs, errors, n = self._run(behaviour, holdings=holdings)
                self.assertEqual(n + len(errors), len(universe))
                self.assertEqual(len(errors), len(bad))
                stored = {(r[0], r[1]) for r in st.db.execute("SELECT DISTINCT code, substr(date, 1, 7) FROM per")}
                self.assertEqual(stored, set(universe) - bad)

    def test_daily_run_passes_the_failures_up_to_the_build(self):
        """`update.run` 的回傳要帶著失敗清單，`build` 才能把它列成「總表已建好，但有步驟失敗」。"""
        import inspect

        src = inspect.getsource(update_mod.run)
        self.assertIn("errors=per_errors", src)
        self.assertIn('"per_history_errors": per_errors', src)
        from holdings import build as build_mod

        self.assertIn("per_history_errors", inspect.getsource(build_mod.main))


if __name__ == "__main__":
    unittest.main(verbosity=2)
