"""每日更新不該被「加值資料的一個月份」拖垮（2026-12-09；100% 離線）。

事故：2026-12-08 18:30 每日更新 exit 10。`build` 在補個股本益比歷史（河流圖用）時，
上櫃個股某個月沒有資料，解析器拿錯表、找不到「日期」欄而丟例外，整個總表沒建出來。

涵蓋：
1. 解析器用欄位認表：該月沒資料回空清單；有資料照常解析；欄位真的對不上（來源改版）才丟錯誤。
2. 屬性：不管兩張表怎麼排、另一張表裡放什麼，只要本益比表在，就只解析本益比表，而且不丟例外。
3. `per_history`：單一月份解析失敗就略過並回報，其餘月份照常寫入；連不上來源的錯誤照舊往上丟。
4. 審查 R1：看不懂的回應一律是 ValueError（屬性測試：任意弄壞的回應只會「回清單」或「丟 ValueError」）；
   壞回應不留在永久快取裡，來源恢復後隔天補得回來；失敗清單真的一路傳到 `build` 的結束碼 3。
"""
from __future__ import annotations

import contextlib
import copy
import datetime as dt
import io
import itertools
import json
import random
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import public_data
from holdings import build as build_mod
from holdings import update as update_mod
from holdings.sources import PER_MONTH_FIELDS, MarketSource, PublicDataError, parse_stock_per_month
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

    def test_unreadable_responses_are_value_errors_not_other_exceptions(self):
        """審查 R1：這些以前會丟 AttributeError，穿過 `per_history` 讓整個每日更新中斷。"""
        ok_fields = ["日期", "本益比", "股價淨值比", "殖利率(%)"]
        cases = {
            "維護頁": b"<html><body>Maintenance</body></html>",
            "截斷的 JSON": b'{"stat": "OK", "fields": ["',
            "不是 UTF-8": b"\xff\xfe\x00",
            "JSON 陣列": b"[]",
            "JSON 字串": b'"maintenance"',
            "JSON 數字": b"503",
            "null": b"null",
            "日期是整數": json.dumps({"stat": "OK", "fields": ok_fields, "data": [[1151201, "10", "2", "3"]]}, ensure_ascii=False).encode(),
            "日期是 null": json.dumps({"stat": "OK", "fields": ok_fields, "data": [[None, "10", "2", "3"]]}, ensure_ascii=False).encode(),
            "日期只有年月": json.dumps({"stat": "OK", "fields": ok_fields, "data": [["115/12", "10", "2", "3"]]}, ensure_ascii=False).encode(),
            "資料列太短": json.dumps({"stat": "OK", "fields": ok_fields, "data": [["115/12/01"]]}, ensure_ascii=False).encode(),
            "資料列不是清單": json.dumps({"stat": "OK", "fields": ok_fields, "data": [5]}, ensure_ascii=False).encode(),
            "資料列是物件": json.dumps({"stat": "OK", "fields": ok_fields, "data": [{"日期": "115/12/01"}]}, ensure_ascii=False).encode(),
            "fields 是物件": json.dumps({"stat": "OK", "fields": {k: 1 for k in ok_fields}, "data": [["115/12/01", "1", "2", "3"]]}, ensure_ascii=False).encode(),
            "fields 是字串": json.dumps({"stat": "OK", "fields": "".join(ok_fields), "data": [["115/12/01", "1", "2", "3"]]}, ensure_ascii=False).encode(),
            "上櫃表的 fields 是字串": json.dumps({"tables": [{"fields": "".join(ok_fields), "data": [["115/12/01", "1", "2", "3"]]}]}, ensure_ascii=False).encode(),
        }
        for label, raw in cases.items():
            with self.subTest(label), self.assertRaises(ValueError):
                parse_stock_per_month(raw, "7792", SRC)

    def test_restructured_tables_are_loud_not_silently_empty(self):
        """審查 R1：來源把 tables 換成別種結構，不能安靜地變成「這個月沒資料」。"""
        row = ["115/12/01", "10", "3", "114", "2", "115/3"]
        for label, tables in {
            "tables 變成物件": {"per": {"fields": PER_FIELDS, "data": [row]}},
            "tables 的元素變成清單": [[row]],
            "tables 夾了不是物件的元素": [{"fields": PER_FIELDS, "data": [row]}, "備註"],
            "tables 變成字串": "見附件",
        }.items():
            raw = json.dumps({"stat": "ok", "tables": tables}, ensure_ascii=False).encode("utf-8")
            with self.subTest(label), self.assertRaises(ValueError):
                parse_stock_per_month(raw, "7792", SRC)

    def test_twse_response_carrying_a_null_tables_key_is_still_parsed(self):
        raw = json.dumps({"stat": "OK", "tables": None, "fields": ["日期", "本益比", "股價淨值比", "殖利率(%)"],
                          "data": [["115年12月01日", "25.1", "6.8", "1.5"]]}, ensure_ascii=False).encode("utf-8")
        self.assertEqual(parse_stock_per_month(raw, "2330", SRC),
                         [{"code": "2330", "date": "2026-12-01", "pe": 25.1, "pb": 6.8, "yield": 1.5, "src": SRC}])

    def test_two_matching_tables_prefers_the_one_with_data(self):
        empty = {"title": "空的", "fields": PER_FIELDS, "data": []}
        raw = _tpex([_row(1)], extra=[empty, DIV_TABLE], per_first=False)
        self.assertEqual(len(parse_stock_per_month(raw, "5309", SRC)), 1)

    def test_property_any_corrupted_response_either_parses_or_raises_value_error(self):
        """屬性測試（固定亂數種子）：把正常回應裡任意一個節點換成任意型別的垃圾，共 1,500 組。

        不變量：只會「回清單」或「丟 ValueError」，不會有別種例外（別種例外會穿過 `per_history` 讓每日更新中斷）；
        回清單時每一筆都有西元日期。
        """
        rng = random.Random(20261209)
        junk = [None, True, 0, 1151201, 3.14, "", "115/12/01", "abc", [], [[]], ["日期"], {}, {"fields": 1}, [1, 2, 3], [None]]
        good_tpex = json.loads(_tpex([_row(1), _row(2), _row(3)]).decode("utf-8"))
        good_twse = {"stat": "OK", "fields": ["日期", "殖利率(%)", "股利年度", "本益比", "股價淨值比", "財報年/季"],
                     "data": [["115年12月01日", "1.50", "114", "25.10", "6.80", "115/3"], ["115年12月02日", "1.50", "114", "25.30", "6.90", "115/3"]]}

        def nodes(obj, path=()):
            yield path
            if isinstance(obj, dict):
                for k, v in obj.items():
                    yield from nodes(v, path + (k,))
            elif isinstance(obj, list):
                for i, v in enumerate(obj):
                    yield from nodes(v, path + (i,))

        outcomes = {"list": 0, "ValueError": 0}
        for case in range(1500):
            doc = copy.deepcopy(good_tpex if case % 2 else good_twse)
            for _ in range(rng.choice([1, 1, 2, 3])):
                path = rng.choice(list(nodes(doc)))
                if not path:
                    doc = rng.choice(junk)
                    break
                parent = doc
                for step in path[:-1]:
                    parent = parent[step]
                if rng.random() < 0.2 and isinstance(parent, (dict, list)):
                    del parent[path[-1]]
                else:
                    parent[path[-1]] = copy.deepcopy(rng.choice(junk))
            raw = json.dumps(doc, ensure_ascii=False).encode("utf-8")
            try:
                got = parse_stock_per_month(raw, "9999", SRC)
            except ValueError:
                outcomes["ValueError"] += 1
                continue
            except Exception as e:  # noqa: BLE001
                self.fail(f"case {case}：丟了 {type(e).__name__}（{e}），回應：{raw.decode('utf-8')[:300]}")
            outcomes["list"] += 1
            self.assertIsInstance(got, list)
            for r in got:
                self.assertRegex(r["date"], r"^\d{4}-\d{2}-\d{2}$", f"case {case}")
        self.assertGreater(outcomes["list"], 100, outcomes)
        self.assertGreater(outcomes["ValueError"], 100, outcomes)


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
        for exc_type in (ValueError, json.JSONDecodeError, UnicodeDecodeError):
            for _ in range(13):
                bad = set(rng.sample(universe, rng.randint(0, len(universe))))

                def behaviour(code, market, m0, bad=bad, exc_type=exc_type):
                    if (code, m0.strftime("%Y-%m")) in bad:
                        if exc_type is json.JSONDecodeError:
                            raise json.JSONDecodeError("壞掉的回應", "<html>", 0)
                        if exc_type is UnicodeDecodeError:
                            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "壞掉的回應")
                        raise ValueError("壞掉的回應")
                    return _good_month(code, market, m0)

                st, _src, _logs, errors, n = self._run(behaviour, holdings=holdings)
                self.assertEqual(n + len(errors), len(universe))
                self.assertEqual(len(errors), len(bad))
                stored = {(r[0], r[1]) for r in st.db.execute("SELECT DISTINCT code, substr(date, 1, 7) FROM per")}
                self.assertEqual(stored, set(universe) - bad)

    def test_programming_errors_are_not_swallowed(self):
        """只略過「回應看不懂」（ValueError）。程式自己的錯（例如屬性打錯）要照樣丟出來，不能被當成缺一個月。"""
        for exc_type in (AttributeError, KeyError, IndexError, TypeError, ZeroDivisionError):
            def behaviour(_code, _market, _m0, exc_type=exc_type):
                raise exc_type("程式錯誤")

            with self.subTest(exc_type.__name__), self.assertRaises(exc_type):
                self._run(behaviour)


class _RunSource(_FakeSource):
    """`update.run` 整趟要用到的最小假來源（其餘資料都回空）。"""

    def day(self, kind, _mkt, _d):
        return [{"code": "7792", "name": "測試股", "close": 50.0, "volume": 1000, "src": "test"}] if kind == "quotes" else []

    def esb(self):
        return []

    def revenue(self):
        return []

    def tdcc(self, _):
        return []

    def stock_month(self, code, _mkt, m0):
        return [{"code": code, "date": m0.isoformat(), "open": 50, "high": 51, "low": 49, "close": 50, "volume": 1000, "src": "test"}]


class TestFailuresReachTheBuildExitCode(unittest.TestCase):
    """審查 R1：以前這一段只檢查原始碼裡有沒有那幾個字，把接線關掉測試照樣綠。現在真的跑。"""

    TODAY = dt.date(2026, 12, 8)

    def test_daily_run_returns_the_failed_months(self):
        def behaviour(code, market, m0):
            if m0.strftime("%Y-%m") in ("2026-03", "2025-07"):
                raise ValueError("個股本益比月表欄位契約不相符")
            return _good_month(code, market, m0)

        holding = _Holding("7792", "otc")
        with mock.patch.object(update_mod, "load_optional", return_value=([holding], "2026-12-08")), \
                mock.patch.object(update_mod, "resolve_codes", return_value=[]), \
                mock.patch.object(update_mod, "universe", return_value=[holding]), \
                mock.patch.object(update_mod, "_recent_trading_days", return_value=[]), \
                mock.patch("holdings.fin_update.run", return_value=None):
            st = Store(":memory:")
            got = update_mod.run(days=2, months=1, today=self.TODAY, store=st, src=_RunSource(behaviour), log=lambda *_: None)
            clean = update_mod.run(days=2, months=1, today=self.TODAY, store=Store(":memory:"), src=_RunSource(_good_month),
                                   log=lambda *_: None)
        self.assertEqual(len(got["per_history_errors"]), 2, got["per_history_errors"])
        self.assertTrue(all(e.startswith("7792 ") for e in got["per_history_errors"]))
        self.assertEqual(st.db.execute("SELECT COUNT(DISTINCT substr(date, 1, 7)) FROM per").fetchone()[0],
                         len(update_mod.month_starts(self.TODAY, 60)) - 2, "其餘月份都要寫進去")
        self.assertEqual(clean["per_history_errors"], [])

    def _build_main(self, argv, update_result, *, research_error: Exception | None = None):
        research = mock.patch("holdings.workbench.build_research_workbench", return_value=Path("research.html"))
        if research_error is not None:
            research = mock.patch("holdings.workbench.build_research_workbench", side_effect=research_error)
        patches = [
            mock.patch.object(build_mod, "Store", lambda *a, **k: Store(":memory:")),
            mock.patch.object(build_mod, "has_holdings_csv", return_value=False),
            mock.patch.object(build_mod, "other_portfolios", return_value=[]),
            mock.patch.object(build_mod, "build", return_value={"rows": [], "changes": [], "watch": []}),
            mock.patch("holdings.update.run", return_value=update_result),
            research,
        ]
        with contextlib.ExitStack() as es, contextlib.redirect_stdout(io.StringIO()) as out, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            for p in patches:
                es.enter_context(p)
            rc = build_mod.main(argv)
        return rc, out.getvalue() + err.getvalue()

    def test_build_reports_soft_failure_when_months_failed(self):
        rc, text = self._build_main(["--update"], {"per_history_errors": ["7792 2026-03：ValueError: 欄位契約不相符", "7792 2025-07：x"]})
        self.assertEqual(rc, build_mod.EXIT_SOFT_FAILURE)
        self.assertIn("BUILD PARTIAL", text)
        self.assertIn("本益比歷史有 2 個月份解析失敗", text)
        self.assertIn("7792 2026-03", text)

    def test_build_stays_green_without_failed_months(self):
        for label, result in {"空清單": {"per_history_errors": []}, "沒有這個鍵": {"codes": 3}, "回傳 None": None}.items():
            with self.subTest(label):
                rc, text = self._build_main(["--update"], result)
                self.assertEqual(rc, 0, text)
                self.assertNotIn("BUILD PARTIAL", text)
        rc, text = self._build_main([], {"per_history_errors": ["不該被讀到"]})
        self.assertEqual(rc, 0, "沒帶 --update 就不會跑更新，也就沒有失敗清單")

    def test_hard_failure_still_wins_over_the_soft_one(self):
        rc, text = self._build_main(["--update"], {"per_history_errors": ["7792 2026-03：x"]}, research_error=RuntimeError("模板壞了"))
        self.assertEqual(rc, build_mod.EXIT_HARD_FAILURE)
        self.assertIn("模板壞了", text)


class _Resp:
    def __init__(self, body: bytes):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self.body


class TestBadResponsesDoNotStayInThePermanentCache(unittest.TestCase):
    """審查 R1：過去月份是永久快取。壞回應留在快取裡，來源恢復後那個月也永遠補不回來，而且每天告警。"""

    MONTH = dt.date(2026, 11, 1)

    def _two_days(self, bodies: list[bytes], market: str = "otc", locked=lambda p: False):
        """同一個過去月份連跑兩天（第二天換一個新的來源物件，快取目錄同一個）。回傳（兩天的錯誤清單, 連網次數, 寫入筆數）。"""
        calls: list[str] = []

        def opener(req, **_kw):
            calls.append(req.full_url)
            return _Resp(bodies[min(len(calls) - 1, len(bodies) - 1)])

        real_unlink = Path.unlink

        def unlink(self_, missing_ok=False):
            if locked(self_):  # 模擬檔案正被別的行程開著：Windows 上刪檔會丟 PermissionError
                raise PermissionError(13, "The process cannot access the file because it is being used by another process")
            return real_unlink(self_, missing_ok=missing_ok)

        with tempfile.TemporaryDirectory() as td, mock.patch.object(Path, "unlink", unlink), \
                mock.patch.dict(public_data.HOST_MIN_INTERVAL, {"www.tpex.org.tw": 0.0, "www.twse.com.tw": 0.0}), \
                mock.patch.object(public_data, "DEFAULT_MIN_INTERVAL", 0.0), \
                mock.patch.object(update_mod, "month_starts", return_value=[self.MONTH]):
            http = public_data.PublicHttp(cache_dir=Path(td), opener=opener)
            http.retry_delays = ()
            st = Store(":memory:")
            errors = []
            for day in (dt.date(2026, 12, 8), dt.date(2026, 12, 9)):
                errs: list[str] = []
                update_mod.per_history(st, MarketSource(http=http, today=day), [_Holding("7792", market)], day, years=1,
                                       log=lambda *_: None, errors=errs)
                errors.append(errs)
            rows = st.db.execute("SELECT COUNT(*) FROM per WHERE code = '7792'").fetchone()[0]
        return errors, len(calls), rows

    def _good(self) -> bytes:
        rows = [[f"115/11/{d:02d}", "15.0", "3.0", "114", "2.0", "115/3"] for d in range(1, 12)]
        return _tpex(rows)

    def test_maintenance_page_is_refetched_the_next_day(self):
        errors, calls, rows = self._two_days([b"<html><body>TPEx Maintenance</body></html>", self._good()])
        self.assertEqual(len(errors[0]), 1, "第一天：那個月解析失敗")
        self.assertEqual(errors[1], [], "第二天：來源恢復了就要補回來")
        self.assertEqual(calls, 2, "壞回應不能留在快取裡，第二天要重新連網")
        self.assertEqual(rows, 11)

    def test_schema_mismatch_is_refetched_too(self):
        renamed = _tpex([["115/11/03", "15.0", "3.0", "114", "2.0", "115/3"]],
                        per_fields=[f if f != "本益比" else "本益比(倍)" for f in PER_FIELDS])
        errors, calls, rows = self._two_days([renamed, self._good()])
        self.assertEqual((len(errors[0]), errors[1], calls, rows), (1, [], 2, 11))

    def test_still_broken_the_next_day_keeps_reporting_without_writing_garbage(self):
        errors, calls, rows = self._two_days([b"[]", b'"maintenance"'])
        self.assertEqual((len(errors[0]), len(errors[1]), calls, rows), (1, 1, 2, 0))

    def test_legitimately_empty_past_month_stays_cached(self):
        """沒資料的月份是正常回應（主 checkout 快取裡有 49 筆）：不算失敗、不清快取、第二天不再連網。"""
        errors, calls, rows = self._two_days([_tpex([]), self._good()])
        self.assertEqual((errors, calls, rows), ([[], []], 1, 0))

    def test_good_past_month_is_fetched_once(self):
        errors, calls, rows = self._two_days([self._good(), b"<html>"])
        self.assertEqual((errors, calls, rows), ([[], []], 1, 11))

    def test_cache_file_locked_while_clearing_does_not_abort_the_run(self):
        """PR #4 審查 R2 非阻擋 1：清壞快取時檔案被鎖住（防毒、另一支排程），刪檔的 OSError 不能穿出去中斷每日更新。
        兩個檔都刪不掉：這個月照樣記成解析失敗、其餘照跑；快取還在，所以第二天不會重新連網，仍然回報同一個月。"""
        errors, calls, rows = self._two_days([b"<html>maintenance</html>", self._good()], locked=lambda p: True)
        self.assertEqual((len(errors[0]), len(errors[1]), calls, rows), (1, 1, 1, 0))

    def test_cache_cleared_when_only_one_of_the_two_files_is_locked(self):
        """內容檔與 meta 檔只要刪掉一個，壞快取就不再命中：第二天重新連網並補回來。"""
        for label, locked in (("meta 檔被鎖", lambda p: p.suffix == ".json"), ("內容檔被鎖", lambda p: p.suffix != ".json")):
            errors, calls, rows = self._two_days([b"<html>maintenance</html>", self._good()], locked=locked)
            self.assertEqual((len(errors[0]), errors[1], calls, rows), (1, [], 2, 11), label)

    def test_invalidate_reports_whether_anything_was_removed(self):
        with tempfile.TemporaryDirectory() as td:
            http = public_data.PublicHttp(cache_dir=Path(td), opener=lambda req, **_kw: _Resp(b'{"ok": 1}'))
            http.retry_delays = ()
            url = "https://www.tpex.org.tw/x?y=1"
            with mock.patch.dict(public_data.HOST_MIN_INTERVAL, {"www.tpex.org.tw": 0.0}), \
                    mock.patch.object(public_data, "DEFAULT_MIN_INTERVAL", 0.0):
                self.assertFalse(http.invalidate(url), "本來就沒有快取")
                http.fetch(url, ttl=None)
                self.assertEqual(len(list(Path(td).iterdir())), 2)
                with mock.patch.object(Path, "unlink", side_effect=PermissionError(13, "locked")):
                    self.assertFalse(http.invalidate(url), "兩個檔都刪不掉")
                self.assertTrue(http.fetch(url, ttl=None)[1]["from_cache"], "刪不掉時快取照舊可用")
                real_unlink = Path.unlink
                for locked_idx, label in ((0, "先刪的那個檔被鎖"), (1, "後刪的那個檔被鎖")):
                    http.fetch(url, ttl=None)
                    self.assertEqual(len(list(Path(td).iterdir())), 2, label)
                    tried: list[Path] = []

                    def unlink(p, *a, _i=locked_idx, _tried=tried, **kw):
                        _tried.append(p)
                        if len(_tried) - 1 == _i:
                            raise PermissionError(13, "locked")
                        return real_unlink(p, *a, **kw)

                    with mock.patch.object(Path, "unlink", unlink):
                        self.assertTrue(http.invalidate(url), f"{label}：另一個刪掉了就算清掉")
                    self.assertEqual((len(tried), len(list(Path(td).iterdir()))), (2, 1), label)
                    self.assertFalse(http.fetch(url, ttl=None)[1]["from_cache"], f"{label}：剩一個檔不能再當成快取")
                self.assertTrue(http.invalidate(url))
                self.assertEqual(list(Path(td).iterdir()), [])


class TestDailyDateAndBlankGuards(unittest.TestCase):
    """日期入口總閘與法人空白不填零防呆（覆蓋上市/上櫃收盤與法人）。"""

    @staticmethod
    def _mk_twse_quotes(date_val: str | None, close: str = "2120.00") -> bytes:
        doc = {
            "stat": "OK",
            "tables": [{
                "title": "每日收盤行情",
                "fields": ["證券代號", "證券名稱", "成交股數", "成交筆數", "成交金額", "開盤價", "最高價", "最低價", "收盤價"],
                "data": [["2330", "台積電", "10,000,000", "5000", "20000000000", close, close, close, close]],
            }],
        }
        if date_val is not None:
            doc["date"] = date_val
        return json.dumps(doc, ensure_ascii=False).encode("utf-8")

    @staticmethod
    def _mk_twse_t86(date_val: str | None, rows: list[list[str]]) -> bytes:
        doc = {
            "stat": "OK",
            "fields": [
                "證券代號", "證券名稱",
                "外陸資買賣超股數(不含外資自營商)", "外資自營商買賣超股數",
                "投信買賣超股數", "自營商買賣超股數", "三大法人買賣超股數",
            ],
            "data": rows,
        }
        if date_val is not None:
            doc["date"] = date_val
        return json.dumps(doc, ensure_ascii=False).encode("utf-8")

    @staticmethod
    def _mk_tpex_quotes(top_date: str | None, table_date: str | None, close: str = "1610.00") -> bytes:
        tab = {
            "title": "上櫃股票行情",
            "fields": ["代號", "名稱", "收盤", "漲跌", "開盤", "最高", "最低", "均價", "成交股數"],
            "data": [["8299", "群聯", close, "0", close, close, close, close, "500,000"]],
        }
        if table_date is not None:
            tab["date"] = table_date
        doc = {"stat": "ok", "tables": [tab]}
        if top_date is not None:
            doc["date"] = top_date
        return json.dumps(doc, ensure_ascii=False).encode("utf-8")

    @staticmethod
    def _mk_tpex_insti(top_date: str | None, table_date: str | None, rows: list[list[str]]) -> bytes:
        fields = ["代號", "名稱"] + ["買進", "賣出", "買賣超股數"] * 7 + ["三大法人買賣超股數合計"]
        tab = {"title": "三大法人買賣明細資訊", "fields": fields, "data": rows}
        if table_date is not None:
            tab["date"] = table_date
        doc = {"stat": "ok", "tables": [tab]}
        if top_date is not None:
            doc["date"] = top_date
        return json.dumps(doc, ensure_ascii=False).encode("utf-8")

    @staticmethod
    def _tpex_insti_row(code: str, name: str, f_net: str, t_net: str, d_net: str, tot_net: str) -> list[str]:
        r = [code, name] + ["0"] * 22
        r[10], r[13], r[22], r[23] = f_net, t_net, d_net, tot_net
        return r

    def _run_day(self, raw: bytes, kind: str, market: str, d: dt.date) -> list[dict]:
        with tempfile.TemporaryDirectory() as td:
            http = public_data.PublicHttp(cache_dir=Path(td), opener=lambda req, **_kw: _Resp(raw))
            http.retry_delays = ()
            with mock.patch.dict(public_data.HOST_MIN_INTERVAL, {"www.twse.com.tw": 0.0, "www.tpex.org.tw": 0.0}), \
                    mock.patch.object(public_data, "DEFAULT_MIN_INTERVAL", 0.0):
                return MarketSource(http=http, today=d).day(kind, market, d)

    def test_previous_day_payload_rejected_for_all_four_sources(self):
        d = dt.date(2026, 12, 24)
        self.assertEqual(self._run_day(self._mk_twse_quotes("20261223"), "quotes", "sii", d), [])
        self.assertEqual(
            self._run_day(self._mk_twse_t86("20261223", [["2330", "台積電", "1,000", "0", "0", "0", "1,000"]]), "insti", "sii", d),
            [],
        )
        self.assertEqual(self._run_day(self._mk_tpex_quotes("20261223", "115/12/23"), "quotes", "otc", d), [])
        self.assertEqual(
            self._run_day(
                self._mk_tpex_insti("20261223", "115/12/23", [self._tpex_insti_row("8299", "群聯", "1,000", "0", "0", "1,000")]),
                "insti", "otc", d,
            ),
            [],
        )

    def test_missing_date_field_rejected_for_sii_and_otc(self):
        d = dt.date(2026, 12, 24)
        self.assertEqual(self._run_day(self._mk_twse_quotes(None), "quotes", "sii", d), [])
        self.assertEqual(
            self._run_day(self._mk_twse_t86(None, [["2330", "台積電", "1,000", "0", "0", "0", "1,000"]]), "insti", "sii", d),
            [],
        )
        # 上櫃缺 table["date"]（就算頂層有 date）或兩者皆缺，一律拒收
        self.assertEqual(self._run_day(self._mk_tpex_quotes("20261223", None), "quotes", "otc", d), [])
        self.assertEqual(self._run_day(self._mk_tpex_quotes("20261224", None), "quotes", "otc", d), [])
        self.assertEqual(self._run_day(self._mk_tpex_quotes(None, None), "quotes", "otc", d), [])
        self.assertEqual(
            self._run_day(
                self._mk_tpex_insti("20261224", None, [self._tpex_insti_row("8299", "群聯", "1,000", "0", "0", "1,000")]),
                "insti", "otc", d,
            ),
            [],
        )

    def test_single_stock_blank_insti_skipped_not_zero_filled(self):
        d = dt.date(2026, 12, 24)
        sii_raw = self._mk_twse_t86("20261224", [
            ["2330", "台積電", "3,000,000", "0", "100,000", "50,000", "3,150,000"],
            ["9998", "測試空白", "10,000", "0", "0", "0", ""],
            ["9997", "測試橫線", "--", "0", "0", "0", "0"],
            ["9995", "測試短列", "10,000", "0", "0", "0"],  # 缺最後一欄
        ])
        sii_rows = self._run_day(sii_raw, "insti", "sii", d)
        self.assertEqual([r["code"] for r in sii_rows], ["2330"])
        self.assertAlmostEqual(sii_rows[0]["foreign"], 3000.0)

        otc_raw = self._mk_tpex_insti("20261224", "115/12/24", [
            self._tpex_insti_row("8299", "群聯", "200,000", "0", "0", "200,000"),
            self._tpex_insti_row("9996", "上櫃空白", "10,000", "0", "0", "--"),
            ["9994", "上櫃短列", "0"],
        ])
        otc_rows = self._run_day(otc_raw, "insti", "otc", d)
        self.assertEqual([r["code"] for r in otc_rows], ["8299"])
        self.assertAlmostEqual(otc_rows[0]["foreign"], 200.0)

    def test_normal_trading_day_and_holiday_or_preopen_responses(self):
        d = dt.date(2026, 12, 24)
        self.assertEqual(len(self._run_day(self._mk_twse_quotes("20261224"), "quotes", "sii", d)), 1)
        self.assertEqual(
            len(self._run_day(self._mk_twse_t86("20261224", [["2330", "台積電", "3,000,000", "0", "0", "0", "3,000,000"]]), "insti", "sii", d)),
            1,
        )
        self.assertEqual(len(self._run_day(self._mk_tpex_quotes("20261224", "115/12/24"), "quotes", "otc", d)), 1)
        self.assertEqual(
            len(self._run_day(self._mk_tpex_insti("20261224", "115/12/24", [self._tpex_insti_row("8299", "群聯", "100,000", "0", "0", "100,000")]), "insti", "otc", d)),
            1,
        )
        # 休市與尚未開盤回應皆安全回空清單
        for holiday_raw, mkt, kind in [
            (json.dumps({"stat": "很抱歉，沒有符合條件的資料!", "type": "ALLBUT0999"}, ensure_ascii=False).encode(), "sii", "quotes"),
            (json.dumps({"stat": "查詢日期大於今日，請重新查詢!"}, ensure_ascii=False).encode(), "sii", "quotes"),
            (json.dumps({"stat": "很抱歉，沒有符合條件的資料!", "total": 0}, ensure_ascii=False).encode(), "sii", "insti"),
            (json.dumps({"stat": "查詢日期大於可查詢最大日期，請重新查詢!", "total": 0}, ensure_ascii=False).encode(), "sii", "insti"),
            (json.dumps({"stat": "ok", "date": "20261225", "tables": [{"date": "115/12/25", "fields": [], "data": []}]}, ensure_ascii=False).encode(), "otc", "quotes"),
            (json.dumps({"stat": "ok", "date": "20261228", "tables": [{"date": "115/12/28", "fields": [], "data": []}]}, ensure_ascii=False).encode(), "otc", "insti"),
        ]:
            self.assertEqual(self._run_day(holiday_raw, kind, mkt, dt.date(2026, 12, 28)), [])

    def test_refresh_names_keeps_prior_day_when_today_returns_stale_date(self):
        """12/28 還沒更新時來源回 12/24：refresh_names 不得寫成 12/28，應回退保留 12/24。"""
        responses = {
            "MI_INDEX?date=20261228": self._mk_twse_quotes("20261224", "2120.00"),
            "dailyQuotes?date=2026/12/28": self._mk_tpex_quotes("20261228", "115/12/28", "1615.00"),
            "MI_INDEX?date=20261225": json.dumps({"stat": "很抱歉，沒有符合條件的資料!"}).encode(),
            "dailyQuotes?date=2026/12/25": json.dumps({"stat": "ok", "date": "20261225", "tables": [{"date": "115/12/25", "data": []}]}).encode(),
            "MI_INDEX?date=20261224": self._mk_twse_quotes("20261224", "2120.00"),
            "dailyQuotes?date=2026/12/24": self._mk_tpex_quotes("20261224", "115/12/24", "1610.00"),
        }
        with tempfile.TemporaryDirectory() as td:
            def fake_open(req, **_kw):
                for pat, body in responses.items():
                    if pat in req.full_url:
                        return _Resp(body)
                raise AssertionError(f"unexpected url: {req.full_url}")

            http = public_data.PublicHttp(cache_dir=Path(td), opener=fake_open)
            http.retry_delays = ()
            st = Store(Path(td) / "t.db")
            try:
                with mock.patch.dict(public_data.HOST_MIN_INTERVAL, {"www.twse.com.tw": 0.0, "www.tpex.org.tw": 0.0}), \
                        mock.patch.object(public_data, "DEFAULT_MIN_INTERVAL", 0.0):
                    src = MarketSource(http=http, today=dt.date(2026, 12, 28))
                    last = update_mod.refresh_names(src, st, dt.date(2026, 12, 28), log=lambda _m: None)
                self.assertEqual(last, dt.date(2026, 12, 24))
                dates = [r[0] for r in st.db.execute("SELECT DISTINCT date FROM market_quotes ORDER BY date")]
                self.assertEqual(dates, ["2026-12-24"])
            finally:
                st.db.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
