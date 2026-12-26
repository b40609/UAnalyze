"""組持股總表與提醒，輸出本機儀表板。

輸出（都在 private/dashboard/，gitignore）：
- data.json：總表、提醒、組合集中度、排程健康狀態
- ops_status.js：排程健康狀態旁路檔（index.html 每次開啟都讀；總表重建失敗時舊頁面仍看得到最新狀態）
- index.html：dashboard.html 模板塞入 data.json
- state.json：上次看到的月營收月份（判斷「新公布」）

用法：python -X utf8 -m holdings.build [--update]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sqlite3
import sys
from pathlib import Path

from . import alerts as al
from . import ops_status
from .analytics import build_action_playbook, compute_portfolio_analytics
from .debate import attach_debates, load_debates
from .metrics import PRICE_DAYS, branch_metrics, chip_metrics, price_metrics, ua_metrics
from .card import build_card
from .os_ui import inject_os_ui
from .portfolio import PRIVATE, has_holdings_csv, load, local_portfolios, other_portfolios, resolve_codes
from .portfolio_review import build_portfolio_review
from .store import Store

HERE = Path(__file__).resolve().parent
OUT = PRIVATE / "dashboard"
UA_DIR = PRIVATE / "ua_data"


def load_ua(ua_dir: Path = UA_DIR) -> tuple[dict, dict]:
    """回傳（最新一次讀取, 前一次讀取），每筆加 _asof。"""
    files = sorted(ua_dir.glob("*.json"))
    snaps = []
    for f in files[-2:]:
        j = json.loads(f.read_text(encoding="utf-8"))
        for v in j["stocks"].values():
            v["_asof"] = j["asof"]
        snaps.append(j["stocks"])
    if not snaps:
        return {}, {}
    return snaps[-1], (snaps[-2] if len(snaps) == 2 else {})


UA_LOGIN_TTL_DAYS = 7
UA_EXPIRY_WARN_HOURS = 48


def _to_local_naive(dt_val: dt.datetime) -> dt.datetime:
    if dt_val.tzinfo is not None and dt_val.utcoffset() is not None:
        return dt_val.astimezone().replace(tzinfo=None)
    return dt_val


def ua_notice(*, now: dt.datetime | None = None, state_path: Path | None = None) -> str | None:
    """優分析同步出問題或即將滿 7 天憑證效期時，在儀表板與推播最上面提示（不讀 cookie，純依 ua_state.json 時間戳）。"""
    f = state_path or (PRIVATE / "data" / "ua_state.json")
    if not f.exists():
        return None
    now_dt = _to_local_naive(now) if now is not None else dt.datetime.now()
    st = json.loads(f.read_text(encoding="utf-8"))
    bu = st.get("blocked_until")
    if bu:
        try:
            if now_dt < _to_local_naive(dt.datetime.fromisoformat(str(bu))):
                return f"優分析同步暫停到 {bu}：{st.get('blocked_reason', '')}（自動恢復，不用處理）"
        except (ValueError, TypeError):
            pass
    if st.get("login_ok") is False:
        auto_rec = st.get("last_auto_relogin")
        if isinstance(auto_rec, dict) and auto_rec.get("ok") is False and auto_rec.get("message"):
            return (
                f"優分析登入已過期（自動代填失敗：{auto_rec.get('reason', 'error')}；{auto_rec['message']}）："
                "請檢查憑證或於 uanalyze-mcp 資料夾執行 python -X utf8 -m holdings.ua_sync --login"
            )
        return "優分析登入已過期：在 uanalyze-mcp 資料夾執行 python -X utf8 -m holdings.ua_sync --login，跳出的視窗登入一次"
    ls = st.get("last_sync") or {}
    if ls.get("error"):
        return f"優分析上次同步沒完成（{ls.get('at', '')}）：{ls['error']}"

    login_at_s = st.get("login_at")
    if login_at_s:
        try:
            login_dt = _to_local_naive(dt.datetime.fromisoformat(str(login_at_s)))
            exp_dt = login_dt + dt.timedelta(days=UA_LOGIN_TTL_DAYS)
            rem_sec = (exp_dt - now_dt).total_seconds()
            if 0 < rem_sec <= UA_EXPIRY_WARN_HOURS * 3600:
                return (
                    f"優分析登入預計於 {exp_dt.strftime('%Y-%m-%d %H:%M')} 滿 7 天到期："
                    "若後續同步未自動續期，請在 uanalyze-mcp 資料夾執行 python -X utf8 -m holdings.ua_sync --login"
                )
            if rem_sec <= 0:
                last_ok_s = st.get("last_ok")
                renewed = False
                if last_ok_s:
                    try:
                        renewed = _to_local_naive(dt.datetime.fromisoformat(str(last_ok_s))) > exp_dt
                    except (ValueError, TypeError):
                        renewed = False
                if not renewed:
                    return (
                        f"優分析登入已滿 7 天（{exp_dt.strftime('%Y-%m-%d %H:%M')}）："
                        "待下輪 02:30 排程驗證單一登入自動續期，若失敗請執行 python -X utf8 -m holdings.ua_sync --login"
                    )
        except (ValueError, TypeError):
            pass
    return None


def build(store: Store | None = None, today: dt.date | None = None, out: Path = OUT,
          ua_dir: Path = UA_DIR, holdings_csv: Path | None = None, holdings=None, title: str = "持股總表",
          nav: list[dict] | None = None, with_cards: bool | None = None) -> dict:
    """holdings 有給（其他人只有比重的持股）就用它，市值欄改放比重、不算損益。"""
    store = store or Store()
    today = today or dt.date.today()
    weights_only = holdings is not None
    local_page = out.resolve().is_relative_to(OUT.resolve())  # 本機儀表板（含子組合頁）才帶排程健康狀態；測試與對外分享用的輸出不帶
    if with_cards is None:
        with_cards = local_page
    if weights_only:
        asof = today.isoformat()
    else:
        holdings, asof = load(holdings_csv)
    missing = resolve_codes(holdings, store.names())
    ua_now, ua_prev = load_ua(ua_dir)
    state_f = out / "state.json"
    state = json.loads(state_f.read_text(encoding="utf-8")) if state_f.exists() else {"revenue": {}}
    key_f = PRIVATE / "data" / "key_branches.json"
    keyall = json.loads(key_f.read_text(encoding="utf-8")) if (key_f.exists() and with_cards) else {"stocks": {}}

    rows = []
    ind_cache: dict = {}
    for h in holdings:
        m: dict = {}
        if h.code:
            px = store.adjusted_prices(h.code, PRICE_DAYS)
            m.update(price_metrics(px))
            ki = keyall["stocks"].get(h.code)
            if ki is not None:
                ki = dict(ki, asof=keyall.get("asof"))
            m.update(branch_metrics(h.code, store, ki, px))
            m.update(chip_metrics(store.series("insti", h.code, 30), store.series("margin", h.code, 30),
                                  store.series("sbl", h.code, 30), store.series("per", h.code, 5),
                                  store.series("tdcc", h.code, 8)))
            rv = store.series("revenue", h.code, 1)
            if rv:
                r = rv[-1]
                seen = state["revenue"].get(h.code)
                m["revenue"] = {"date": r["date"], "revenue": r["revenue"], "yoy": round(r["yoy"] or 0, 1),
                                "cum_yoy": round(r["cum_yoy"] or 0, 1), "industry": r["industry"], "src": r["src"],
                                "new": seen is not None and seen != r["date"]}
                state["revenue"][h.code] = r["date"]
            try:
                from .deep_events import query_governance_and_events
                gov_h = query_governance_and_events(store, code=h.code, today=today)
                fc = gov_h.get("disposition_flag_code")
                if fc and fc != "normal":
                    evs_d = (gov_h.get("dispositions") or {}).get(fc) or gov_h.get("attention_events") or []
                    first_ev = evs_d[0] if evs_d else {}
                    m["disposition"] = {
                        "flag_code": fc,
                        "status": gov_h.get("disposition_status"),
                        "date": first_ev.get("start_date") or first_ev.get("event_date") or today.isoformat(),
                        "src": first_ev.get("src") or "TWSE/TPEx OpenAPI",
                    }
            except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as err:
                # 舊版最小測試資料庫若缺 corporate_events 表時不阻擋總表組裝
                _ = err
        close = (m.get("close") or {}).get("v")
        m.update(ua_metrics(ua_now.get(h.code), ua_prev.get(h.code), close, today))
        card = None
        if h.code and with_cards:
            try:
                # 若呼叫方明確傳入空 ua_dir（例如 share.py --public-only），禁止 build_card 回頭讀本機 UA_DIR
                ua_for_card = ua_now.get(h.code) if ua_now else None
                allow_ua_card = (ua_dir == UA_DIR) or (ua_for_card is not None)
                card = build_card(h.code, store, ua_for_card, m=m, ind_cache=ind_cache, allow_ua=allow_ua_card)
            except Exception as e:  # 體檢卡算不出來不擋總表
                card = {"error": str(e)}
        mv = h.weight if weights_only else h.market_value(close)
        rows.append({"code": h.code, "name": h.name, "market": h.market, "underlying_of": h.underlying_of,
                     "kinds": h.kinds, "shares": h.shares,
                     "mv": round(mv, 4) if weights_only else round(mv),
                     "pnl": round(h.pnl(close)),
                     "cost": round(h.cost()), "pnl_pct": h.pnl_pct(close), "margin_lots": sum(1 for x in h.lots if x.kind == "融資"),
                     "margin_mv": round(sum(((close or x.price) * x.shares) for x in h.lots if x.kind == "融資")),
                     "m": m, "card": card})
    total = sum(r["mv"] for r in rows) or 1
    for r in rows:
        r["weight"] = round(r["mv"] / total * 100, 2)
        r["alerts"] = al.evaluate(r)
    rows.sort(key=lambda r: -r["weight"])

    by_ind: dict[str, float] = {}
    for r in rows:
        ind = (r["m"].get("revenue") or {}).get("industry") or ("興櫃" if r["market"] == "esb" else "未分類")
        by_ind[ind] = by_ind.get(ind, 0) + r["weight"]
    margin_mv = sum(r["margin_mv"] for r in rows)
    portfolio = {
        "total_mv": round(total), "total_pnl": sum(r["pnl"] for r in rows),
        "margin_pct": round(margin_mv / total * 100, 2),
        "top": [{"name": r["name"], "weight": r["weight"]} for r in rows[:3]],
        "industries": sorted(({"industry": k, "weight": round(v, 2)} for k, v in by_ind.items()),
                             key=lambda x: -x["weight"]),
        "checks": [
            {"item": "單一持股超過 30%", "hit": [r["name"] for r in rows if r["weight"] > 30],
             "basis": "方法庫 M2 檢查表第 10 項"},
            {"item": "單一產業超過 50%", "hit": [k for k, v in by_ind.items() if v > 50],
             "basis": "方法庫 M2 檢查表第 10 項；產業別取自月營收 OpenAPI"},
        ],
    }
    all_alerts = [a for r in rows for a in r["alerts"]]
    # 全面大跌的日子（例如崩盤）：單日大跌達 5 檔，或佔全部持股一半以上且至少 3 檔，就合併成一則免得重複洗版
    drops = [a for a in all_alerts if a["rule"] == "big_drop"]
    if len(drops) >= 5 or (len(drops) >= 3 and len(drops) * 2 >= len(rows)):
        all_alerts = [a for a in all_alerts if a["rule"] != "big_drop"]
        all_alerts.insert(0, {"code": None, "name": "全部持股", "rule": "big_drop_many", "level": "change",
                              "text": f"{len(drops)} 檔單日大跌 {abs(al.THRESHOLDS['big_drop_pct'])}% 以上（共 {len(rows)} 檔）",
                              "basis": "、".join(f"{a['name']} {a['text'].replace('單日跌 ', '')}" for a in drops),
                              "date": drops[0]["date"], "src": drops[0]["src"]})
    review = build_portfolio_review(rows, store, mode="weights" if weights_only else "holdings", portfolio_meta=portfolio)
    debates_raw = load_debates() if with_cards else {}
    analytics = compute_portfolio_analytics(rows, store, debates=debates_raw, review=review)
    debates_list = attach_debates(rows, debates_raw, analytics=analytics)
    changes_list = [a for a in all_alerts if a["level"] == "change"]
    playbook = build_action_playbook(rows, analytics, review, changes=changes_list)
    regime_snap, routing_info = None, None
    try:
        from .regime import compute_regime_snapshot
        from .router import route_playbooks
        regime_snap = compute_regime_snapshot(store, today=today, save=False)
        routing_info = route_playbooks(regime_snap)
    except Exception:
        regime_snap, routing_info = None, None
    data = {
        "title": title, "mode": "weights" if weights_only else "holdings", "nav": nav or [],
        "ua_notice": ua_notice() if local_page else None,
        "ops_status": ops_status.load() if local_page else None,
        "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "holdings_asof": asof, "ua_asof": next(iter(ua_now.values()), {}).get("_asof"),
        "last_trading_day": store.latest_date("prices"), "missing_codes": missing,
        "regime": regime_snap, "routing": routing_info,
        "portfolio": portfolio, "analytics": analytics, "debates": debates_list, "playbook": playbook, "review": review, "rows": rows,
        "changes": changes_list,
        "watch": [a for a in all_alerts if a["level"] == "watch"],
        "thresholds": al.THRESHOLDS,
        "pending": [
            "分點：關鍵分點由一年逐日進出自動算出（每週重算），今天的動作只看得到進前 15 大的分點",
            "法人共識：每日盤後同步年度、季度預估與預估日；部分分類與備註採人工讀取",
            *(
                [f"興櫃（{'、'.join(r['name'] for r in rows if r.get('market') == 'esb')}）：沒有法人、融資與本益比資料；日 K 自 2026-11-21 起累積"]
                if any(r.get("market") == "esb" for r in rows) else []
            ),
        ],
    }
    out.mkdir(parents=True, exist_ok=True)
    (out / "data.json").write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    from .charts import load_lwc_vendor_js
    tpl = inject_os_ui((HERE / "dashboard.html").read_text(encoding="utf-8"))
    tpl = tpl.replace("/*__VENDOR_LWC__*/", load_lwc_vendor_js().replace("</script>", "<\\/script>"))
    tpl = tpl.replace(ops_status.SCRIPT_PLACEHOLDER, ops_status.script_tag(out, OUT) if local_page else "")
    if local_page:
        ops_status.write_js()
    payload = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    (out / "index.html").write_text(tpl.replace("/*__DATA__*/null", payload), encoding="utf-8")
    state_f.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    return data


EXIT_HARD_FAILURE = 1  # regime.html 或 research.html 建不出來：推播會讀到昨天的研究資料，這次不該發佈
EXIT_SOFT_FAILURE = 3  # 總表已建好，但有加值步驟失敗（分點、優分析同步、本益比歷史）：照常發佈，排程另外推一則異常


def main(argv=None) -> int:
    """結束碼：0 全部成功；1 研究頁建置失敗（硬失敗）；3 只有分點、優分析同步或本益比歷史失敗（軟失敗）。

    以前這些子步驟的例外都只印一行就回 0，排程全綠、沒有人知道（2026-11-27 審查 F-04）。
    """
    hard: list[str] = []
    soft: list[str] = []
    ap = argparse.ArgumentParser()
    ap.add_argument("--update", action="store_true", help="先跑每日更新再組表（公開資料與分點；優分析已拆為獨立排程 run_ua_sync.ps1）")
    ap.add_argument("--with-ua", action="store_true", help="搭配 --update 時一併執行優分析瀏覽器同步（預設拆離避開看盤與紙上模擬時段）")
    ap.add_argument("--skip-research", action="store_true", help="搭配 --update 時略過 4.0/5.0 全市場季報、多月營收與五維體制增量同步")
    a = ap.parse_args(argv)
    if a.update:
        from .update import run
        updated = run(include_research=not a.skip_research)
        per_errors = (updated or {}).get("per_history_errors") or []
        if per_errors:  # 河流圖歷史缺幾個月不擋總表，但要讓排程知道來源格式可能變了
            soft.append(f"本益比歷史有 {len(per_errors)} 個月份解析失敗（第一筆：{per_errors[0]}）")
        t86_errors = (updated or {}).get("t86_errors") or []
        if t86_errors:  # 單日 T86 修訂失敗保留舊資料不擋總表，但狀態必須可見不可默默吞掉
            soft.append(f"上市法人修訂有 {len(t86_errors)} 個交易日失敗、已保留舊資料（第一筆：{t86_errors[0]}）")
        if has_holdings_csv():
            if a.with_ua:
                try:
                    from .ua_sync import sync as ua_sync  # 選配：手動指定 --with-ua 才內嵌執行；平日改走獨立 run_ua_sync.ps1
                    ua_sync()
                except Exception as e:  # 優分析失敗不擋總表，但要讓排程知道
                    print(f"優分析同步失敗：{e}")
                    soft.append(f"優分析同步失敗：{e}")
            try:
                from .branch_update import run as branch_run
                branch_run()
            except Exception as e:  # 分點來源失敗不擋總表，但要讓排程知道
                print(f"分點更新失敗：{e}")
                soft.append(f"分點更新失敗：{e}")
    others = other_portfolios()
    locals_full = local_portfolios()
    sub_names = [n for n, _ in others] + [n for n, _ in locals_full if n not in {x for x, _ in others}]
    if has_holdings_csv():
        nav = [{"name": "主組合", "href": "../index.html"}] + [{"name": n, "href": f"../{n}/index.html"} for n in sub_names]
        d = build(nav=[{"name": "主組合", "href": "index.html"}] + [{"name": n, "href": f"{n}/index.html"} for n in sub_names])
        print(f"持股 {len(d['rows'])} 檔，今天有變化 {len(d['changes'])} 則，持續狀態 {len(d['watch'])} 則；"
              f"輸出 {OUT / 'index.html'}")
        for name, hs in others:
            o = build(out=OUT / name, holdings=hs, title=f"{name} 持股健檢", nav=nav)
            print(f"{name}：{len(o['rows'])} 檔，輸出 {OUT / name / 'index.html'}")
        for name, csv_p in locals_full:
            if name in {x for x, _ in others}:
                continue
            o = build(out=OUT / name, holdings_csv=csv_p, title=f"{name} 持股總表", nav=nav)
            print(f"{name}（本機完整庫存）：{len(o['rows'])} 檔，輸出 {OUT / name / 'index.html'}")
    else:
        print("未偵測到 private/holdings-*.csv（全市場研究模式）：已完成全市場公開底座更新，略過個人持股總表建置。")
        for name, hs in others:
            o = build(out=OUT / name, holdings=hs, title=f"{name} 持股健檢", nav=[])
            print(f"{name}：{len(o['rows'])} 檔，輸出 {OUT / name / 'index.html'}")
        for name, csv_p in locals_full:
            if name in {x for x, _ in others}:
                continue
            o = build(out=OUT / name, holdings_csv=csv_p, title=f"{name} 持股總表", nav=[])
            print(f"{name}（本機完整庫存）：{len(o['rows'])} 檔，輸出 {OUT / name / 'index.html'}")
    try:
        from .regime import build_regime_html
        st_reg = Store()
        if st_reg.db.execute("SELECT COUNT(*) FROM taiex").fetchone()[0] > 0:
            out_reg = build_regime_html(st_reg)
            print(f"已同步更新 4.0 五維全景體制頁：{out_reg}")
    except Exception as e:
        print(f"4.0 五維全景體制頁更新失敗：{e}")
        hard.append(f"regime.html 更新失敗：{e}")
    try:
        from .workbench import build_research_workbench
        out_r = build_research_workbench()
        print(f"已同步更新 5.0 免持股全市場研究工作檯：{out_r}")
    except Exception as e:  # noqa: BLE001
        print(f"5.0 研究工作檯更新失敗：{e}")
        hard.append(f"research.html 更新失敗：{e}")
    if hard:
        print("BUILD FAILED（硬失敗，這次不該發佈也不該用舊的研究資料推播）：" + "；".join(hard), file=sys.stderr)
        return EXIT_HARD_FAILURE
    if soft:
        print("BUILD PARTIAL（總表已建好，但有步驟失敗）：" + "；".join(soft), file=sys.stderr)
        return EXIT_SOFT_FAILURE
    return 0


if __name__ == "__main__":
    sys.exit(main())
