import sys
import json
import traceback

def handle_request():
    try:
        raw_input = sys.stdin.read().strip()
        if not raw_input:
            print(json.dumps({"error": "Empty input payload"}))
            return

        payload = json.loads(raw_input)
        tool_name = payload.get("tool")
        args = payload.get("args") or {}

        if tool_name == "uanalyze_get_valuation_metrics":
            from public_client import make_client
            c = make_client()
            res = c.get_per_share_valuation(str(args.get("stock_code", "")).strip())
            print(json.dumps(res, ensure_ascii=False))

        elif tool_name == "uanalyze_get_consensus_revisions":
            from public_client import make_client
            c = make_client()
            res = c.get_consensus_revisions(str(args.get("stock_code", "")).strip())
            print(json.dumps(res, ensure_ascii=False))

        elif tool_name == "uanalyze_get_contract_liabilities":
            from public_client import make_client
            c = make_client()
            res = c.get_contract_liabilities(str(args.get("stock_code", "")).strip())
            print(json.dumps(res, ensure_ascii=False))

        elif tool_name == "uanalyze_get_peer_pool":
            from public_client import make_client
            c = make_client()
            res = c.get_comparison_pool(str(args.get("stock_code", "")).strip())
            print(json.dumps(res, ensure_ascii=False))

        elif tool_name == "uanalyze_calculate_dcf":
            from public_client import make_client
            c = make_client()
            base_param = float(args.get("base_param", 0.0))
            growth_1_5 = float(args.get("growth_1_5", 0.0))
            growth_6_10 = float(args.get("growth_6_10", 5.0))
            discount_rate = float(args.get("discount_rate", 10.0))
            terminal_growth = float(args.get("terminal_growth", 2.0))
            current_price = float(args["current_price"]) if args.get("current_price") is not None else None
            is_fcf = bool(args.get("is_fcf", False))
            net_debt_per_share = float(args.get("net_debt_per_share", 0.0))
            stock_code = str(args.get("stock_code", "")).strip() or None
            res = c.calculate_advanced_dcf(
                base_param=base_param,
                growth_1_5=growth_1_5,
                growth_6_10=growth_6_10,
                discount_rate=discount_rate,
                terminal_growth=terminal_growth,
                current_price=current_price,
                is_fcf=is_fcf,
                net_debt_per_share=net_debt_per_share,
                stock_code=stock_code
            )
            print(json.dumps(res, ensure_ascii=False))

        elif tool_name == "uanalyze_get_realtime_quote":
            from realtime_quote_provider import get_realtime_quote
            stock_code = str(args.get("stock_code", "")).strip()
            res = get_realtime_quote(stock_code)
            print(json.dumps(res, ensure_ascii=False))

        elif tool_name == "uanalyze_generate_decision_report":
            from uanalyze_reporter import UAnalyzeReporter
            r = UAnalyzeReporter()
            stock_code = str(args.get("stock_code", "")).strip()
            rep_type = args.get("report_type", "both")
            growth = float(args["growth_1_5"]) if args.get("growth_1_5") is not None else None
            discount = float(args["discount_rate"]) if args.get("discount_rate") is not None else 10.0
            price = float(args["current_price"]) if args.get("current_price") is not None else None
            
            out = []
            if rep_type in ["scorecard", "both"]:
                out.append(r.generate_scorecard(stock_code, custom_growth_1_5=growth, custom_discount=discount, current_price=price))
            if rep_type in ["institutional", "both"]:
                out.append(r.generate_institutional_report(stock_code, custom_growth_1_5=growth, custom_discount=discount, current_price=price))
            print("\n\n" + "\n\n".join(out))

        elif tool_name == "uanalyze_screener":
            from uanalyze_screener import UAnalyzeScreener
            s = UAnalyzeScreener()
            pool_arg = args.get("stock_pool") or args.get("stock_pool_type") or "focus"
            res = s.screen_stocks(
                strategy=args.get("strategy", "cheat_tool"),
                min_contract_liabilities_growth_qoq=args.get("min_contract_liabilities_growth_qoq"),
                min_revision_slope=args.get("min_revision_slope"),
                min_roe=args.get("min_roe"),
                min_roic=args.get("min_roic"),
                require_inventory_reversal=bool(args.get("require_inventory_reversal", False)),
                stock_pool_type=pool_arg
            )
            print(s.generate_markdown_report(res))

        elif tool_name == "uanalyze_stock_card":
            from holdings.card import build_card, fetch_for, market_metrics, to_markdown
            from holdings.store import Store
            code = str(args.get("stock_code", "")).strip()
            mode = str(args.get("mode", "standard")).strip()
            if mode not in ("plain", "standard", "pro"):
                mode = "standard"
            fmt = str(args.get("format", "markdown")).strip()
            store = Store()
            if bool(args.get("fetch", False)):
                fetch_for([code], store, ua=False)
            card = build_card(code, store, m=market_metrics(store, code))
            if fmt == "json":
                print(json.dumps(card, ensure_ascii=False))
            else:
                print(to_markdown(card, mode=mode))

        elif tool_name == "uanalyze_portfolio_review":
            from pathlib import Path
            from holdings.build import OUT
            portfolio_name = str(args.get("portfolio", "default")).strip() or "default"
            fmt = str(args.get("format", "markdown")).strip()
            fp = (OUT / "data.json") if portfolio_name.lower() in ("default", "main", "主組合", "ryan") else (OUT / portfolio_name / "data.json")
            if not fp.exists():
                print(json.dumps({"error": f"找不到組合資料 {fp}，請先執行 python -X utf8 -m holdings.build"}, ensure_ascii=False))
                return
            data = json.loads(fp.read_text(encoding="utf-8"))
            rv = data.get("review") or {}
            if fmt == "json":
                print(json.dumps({"title": data.get("title"), "last_trading_day": data.get("last_trading_day"),
                                  "review": rv, "changes": data.get("changes", [])}, ensure_ascii=False))
            else:
                L = [f"# {data.get('title', portfolio_name)} 組合診斷（行情 {data.get('last_trading_day', '—')}）", "",
                     f"**總評**：{rv.get('headline', '無')}", ""]
                if rv.get("next_steps"):
                    L += ["## 優先行動步驟"] + [f"- {s}" for s in rv["next_steps"]] + [""]
                xray = rv.get("xray") or {}
                if xray:
                    L += ["## 跨持股共振 X 光", f"- {xray.get('summary', '')}",
                          f"- 加權有效獨立押注：{xray.get('enb_weighted')} 檔（等權 {xray.get('enb_equal')} 檔）｜平均相關：{xray.get('avg_corr')}"]
                    for tp in (xray.get("top_pairs") or [])[:5]:
                        L.append(f"  - {tp['a_name']} × {tp['b_name']}：全期相關 {tp['corr']:+.2f}，下跌日相關 {tp.get('tail_corr') if tp.get('tail_corr') is not None else '—'}（同跌 {tp.get('codrop_pct', '—')}%）")
                    L.append("")
                if rv.get("buckets"):
                    L.append("## 四桶行動分診")
                    for b in rv["buckets"]:
                        L.append(f"### {b['label']}（{b['count']} 檔 · {b['weight']}%）")
                        for it in b["items"]:
                            tag = f" [{it['sub_tag']}]" if it.get("sub_tag") else ""
                            L.append(f"- **{it['name']} {it.get('code') or ''}**（{it['weight']}%）{tag}：{it['reason']}")
                        if not b["items"]:
                            L.append("- （無）")
                    L.append("")
                L.append(rv.get("disclaimer", ""))
                print("\n".join(L))

        elif tool_name == "uanalyze_key_branches":
            from holdings.metrics import PRICE_DAYS, branch_metrics, price_metrics
            from holdings.portfolio import PRIVATE
            from holdings.store import Store
            code = str(args.get("stock_code", "")).strip()
            fmt = str(args.get("format", "markdown")).strip()
            store = Store()
            px = store.series("prices", code, PRICE_DAYS)
            key_f = PRIVATE / "data" / "key_branches.json"
            keyall = json.loads(key_f.read_text(encoding="utf-8")) if key_f.exists() else {"stocks": {}}
            ki = keyall.get("stocks", {}).get(code)
            if ki is not None:
                ki = dict(ki, asof=keyall.get("asof"))
            bm = branch_metrics(code, store, ki, px)
            if fmt == "json":
                print(json.dumps({"code": code, **bm}, ensure_ascii=False))
            else:
                nm = (store.names().get(code) or {}).get("name", code)
                c1 = (bm.get("conc_1d") or {}).get("v")
                c20 = (bm.get("conc_20d") or {}).get("v")
                L = [f"# {code} {nm} 關鍵分點與籌碼集中度", "",
                     f"- 1 日集中度：{c1 if c1 is not None else '—'}%｜20 日集中度：{c20 if c20 is not None else '—'}%",
                     f"- 關鍵分點分析基準日：{bm.get('key_asof') or '尚未計算'}", ""]
                kbs = bm.get("key_branches") or []
                if kbs:
                    L += ["| 分點 | 角色 | 型態 | 淨買賣(張) | 買均價 | 賣均價 | 價差% | 擇時% | 佔量% |",
                          "| :--- | :---: | :---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
                    for k in kbs:
                        L.append(f"| {k['name']}{' (外資)' if k.get('foreign') else ''} | {k['role']} | {k['type']} | {k['net']:+,} | {k.get('buy_avg') or '—'} | {k.get('sell_avg') or '—'} | {k.get('spread_pct') if k.get('spread_pct') is not None else '—'}% | {k.get('timing_pct') if k.get('timing_pct') is not None else '—'}% | {k.get('share_pct') or '—'}% |")
                else:
                    L.append("目前本機尚無此股的一年逐日關鍵分點紀錄。")
                print("\n".join(L))

        elif tool_name == "uanalyze_market_screen":
            from holdings.store import Store
            store = Store()
            ind = (args.get("industry") or "").strip() or None
            min_cyoy = args.get("min_cum_yoy")
            max_pe = args.get("max_pe")
            min_yld = args.get("min_yield")
            min_f20 = args.get("min_foreign_20d")
            limit = max(1, min(50, int(args.get("limit", 20))))
            fmt = str(args.get("format", "markdown")).strip()

            rev_date = store.latest_date("revenue")
            per_date = store.latest_date("per")
            if not rev_date or not per_date:
                print(json.dumps({"error": "本機 market.db 尚無全市場月營收或本益比資料"}, ensure_ascii=False))
                return
            sql = "SELECT code, yoy, cum_yoy, industry FROM revenue WHERE date=?"
            params = [rev_date]
            if ind:
                sql += " AND industry LIKE ?"
                params.append(f"%{ind}%")
            rev_rows = [dict(r) for r in store.db.execute(sql, params)]
            per_map = {r["code"]: dict(r) for r in store.db.execute("SELECT code, pe, pb, yield FROM per WHERE date=?", (per_date,))}
            insti_dates = [r[0] for r in store.db.execute("SELECT DISTINCT date FROM insti ORDER BY date DESC LIMIT 20")]
            f20_map = {}
            if insti_dates:
                for r in store.db.execute("SELECT code, SUM(foreign_net) f20 FROM insti WHERE date>=? GROUP BY code", (insti_dates[-1],)):
                    f20_map[r["code"]] = r["f20"] or 0.0
            names = store.names()

            out_rows = []
            for r in rev_rows:
                c = r["code"]
                if len(c) != 4 or not c.isdigit():
                    continue
                pm = per_map.get(c) or {}
                pe, pb, yld = pm.get("pe"), pm.get("pb"), pm.get("yield")
                cyoy = r.get("cum_yoy")
                f20 = f20_map.get(c)
                if min_cyoy is not None and (cyoy is None or cyoy < float(min_cyoy)):
                    continue
                if max_pe is not None and (pe is None or pe <= 0 or pe > float(max_pe)):
                    continue
                if min_yld is not None and (yld is None or yld < float(min_yld)):
                    continue
                if min_f20 is not None and (f20 is None or f20 < float(min_f20)):
                    continue
                out_rows.append({
                    "code": c, "name": (names.get(c) or {}).get("name", c), "industry": r["industry"],
                    "cum_yoy": round(cyoy, 1) if cyoy is not None else None,
                    "yoy": round(r["yoy"], 1) if r.get("yoy") is not None else None,
                    "pe": round(pe, 1) if pe is not None else None,
                    "pb": round(pb, 2) if pb is not None else None,
                    "yield": round(yld, 2) if yld is not None else None,
                    "foreign_20d": round(f20) if f20 is not None else None,
                })
            out_rows.sort(key=lambda x: (x["cum_yoy"] if x["cum_yoy"] is not None else -9999, x["foreign_20d"] or 0), reverse=True)
            out_rows = out_rows[:limit]
            if fmt == "json":
                print(json.dumps({"rev_date": rev_date, "per_date": per_date, "count": len(out_rows), "rows": out_rows}, ensure_ascii=False))
            else:
                L = [f"# 本機全市場公開篩選結果（營收 {rev_date}｜評價 {per_date}｜共 {len(out_rows)} 檔）", "",
                     "| 代號 | 名稱 | 產業 | 累計營收年增 | 本益比 | 淨值比 | 殖利率 | 外資 20 日(張) |",
                     "| :--- | :--- | :--- | ---: | ---: | ---: | ---: | ---: |"]
                for x in out_rows:
                    L.append(f"| {x['code']} | {x['name']} | {x['industry']} | {x['cum_yoy'] if x['cum_yoy'] is not None else '—'}% | {x['pe'] if x['pe'] is not None else '—'} | {x['pb'] if x['pb'] is not None else '—'} | {x['yield'] if x['yield'] is not None else '—'}% | {x['foreign_20d'] if x['foreign_20d'] is not None else '—'} |")
                L += ["", "※ 純屬本機公開市場數據篩選，非買進推薦。"]
                print("\n".join(L))

        elif tool_name == "uanalyze_crash_screen":
            from holdings.crash import compute_crash_ranking, format_markdown, sync_crash_data
            from holdings.store import Store
            store = Store()
            if bool(args.get("update", False)):
                sync_crash_data(store, event_set="all6", log=lambda *_: None)
            ev_set = str(args.get("events", "classic4")).strip()
            if ev_set not in ("classic4", "all6"):
                ev_set = "classic4"
            raw_codes = (args.get("stock_codes") or "").strip()
            codes = [c.strip() for c in raw_codes.replace("，", ",").split(",") if c.strip()] if raw_codes else None
            limit = None if codes else max(1, min(50, int(args.get("limit", 20))))
            min_price = float(args["min_price"]) if args.get("min_price") is not None else None
            rep = compute_crash_ranking(
                store,
                event_set=ev_set,
                codes=codes,
                tech_only=bool(args.get("tech_only", False)),
                deep_only=bool(args.get("deep_only", False)),
                strict=bool(args.get("strict", False)),
                min_price=min_price,
                holdings_only=bool(args.get("holdings_only", False)),
                limit=limit,
            )
            fmt = str(args.get("format", "markdown")).strip()
            if fmt == "json":
                print(json.dumps(rep, ensure_ascii=False))
            else:
                print(format_markdown(rep, show_details=len(codes) if codes else 5))

        elif tool_name == "uanalyze_market_regime":
            from holdings.regime import build_regime_html, compute_regime_snapshot, format_regime_markdown, sync_regime_data
            from holdings.store import Store
            store = Store()
            if bool(args.get("update", False)):
                width_days = int(args.get("width_days", 25))
                sync_regime_data(store, width_days=width_days, log=lambda *_: None)
            snap = compute_regime_snapshot(store, save=True)
            if bool(args.get("html", False)):
                build_regime_html(store)
            fmt = str(args.get("format", "markdown")).strip()
            if fmt == "json":
                print(json.dumps(snap, ensure_ascii=False))
            else:
                print(format_regime_markdown(snap))

        elif tool_name == "uanalyze_strategy_router":
            from holdings.router import format_router_markdown, run_router
            from holdings.store import Store
            store = Store()
            ov = (args.get("override_playbook") or "").strip() or None
            limit = max(1, min(50, int(args.get("limit", 15))))
            res = run_router(store, override_playbook=ov, limit=limit)
            fmt = str(args.get("format", "markdown")).strip()
            if fmt == "json":
                print(json.dumps(res, ensure_ascii=False))
            else:
                print(format_router_markdown(res))

        elif tool_name == "uanalyze_causal_dcf":
            from holdings.card import build_card, market_metrics, to_markdown
            from holdings.store import Store
            code = str(args.get("stock_code", "")).strip()
            store = Store()
            c = build_card(code, store, m=market_metrics(store, code))
            fmt = str(args.get("format", "markdown")).strip()
            if fmt == "json":
                print(json.dumps({
                    "code": c.get("code"), "name": c.get("name"), "industry": c.get("industry"),
                    "close": c.get("close"), "lynch": c.get("lynch"),
                    "business_model": c.get("business_model"), "dcf": c.get("dcf"),
                    "dcf_causal": c.get("dcf_causal"),
                }, ensure_ascii=False))
            else:
                print(to_markdown(c, mode="pro"))

        elif tool_name == "uanalyze_regime_backtest":
            from holdings.backtest import format_backtest_markdown, run_crash_parameter_backtest
            from holdings.store import Store
            rep = run_crash_parameter_backtest(Store())
            fmt = str(args.get("format", "markdown")).strip()
            if fmt == "json":
                print(json.dumps(rep, ensure_ascii=False))
            else:
                print(format_backtest_markdown(rep))

        elif tool_name == "uanalyze_peer_matrix":
            from uanalyze_peer_analyzer import UAnalyzePeerAnalyzer
            analyzer = UAnalyzePeerAnalyzer()
            stock_code = str(args.get("stock_code", "")).strip()
            max_peers = int(args.get("max_peers", 5))
            fmt = args.get("format", "markdown")
            res = analyzer.generate_peer_matrix(stock_code, max_peers=max_peers)
            if fmt == "json":
                print(json.dumps(res, ensure_ascii=False))
            else:
                print(analyzer.format_markdown_report(res))

        elif tool_name == "uanalyze_analyze_transcript":
            from uanalyze_transcript_analyzer import UAnalyzeTranscriptAnalyzer
            analyzer = UAnalyzeTranscriptAnalyzer()
            stock_code = str(args.get("stock_code", "")).strip()
            tid = args.get("transcript_id")
            txt = args.get("custom_text")
            fmt = args.get("format", "markdown")
            res = analyzer.analyze_full_transcript(stock_code, transcript_id=tid, custom_text=txt)
            if fmt == "json":
                print(json.dumps(res, ensure_ascii=False))
            else:
                print(analyzer.format_markdown_report(res))

        elif tool_name == "uanalyze_get_commodity_trends":
            from uanalyze_commodity_tracker import CommodityTracker
            tracker = CommodityTracker()
            comms_raw = args.get("commodities")
            comm_list = [c.strip().upper() for c in comms_raw.split(",")] if comms_raw else None
            refresh = bool(args.get("force_refresh", False))
            fmt = args.get("format", "markdown")
            res = tracker.get_all_commodity_trends(keys=comm_list, force_refresh=refresh)
            if fmt == "json":
                print(json.dumps(res, ensure_ascii=False))
            else:
                print(tracker.format_trends_markdown(res))

        elif tool_name == "uanalyze_calculate_margin_sensitivity":
            from uanalyze_commodity_tracker import MarginSensitivityModel
            model = MarginSensitivityModel()
            stock_code = args.get("stock_code")
            industry_name = args.get("industry_name")
            commodity = args.get("commodity")
            base_margin = float(args["base_margin"]) if args.get("base_margin") is not None else None
            mat_ratio = float(args["material_ratio"]) if args.get("material_ratio") is not None else None
            comm_weight = float(args["commodity_weight"]) if args.get("commodity_weight") is not None else None
            pass_rate = float(args["pass_through_rate"]) if args.get("pass_through_rate") is not None else None
            fmt = args.get("format", "markdown")
            res = model.calculate_sensitivity(
                stock_code=stock_code,
                industry_name=industry_name,
                commodity=commodity,
                base_margin=base_margin,
                material_ratio=mat_ratio,
                commodity_weight=comm_weight,
                pass_through_rate=pass_rate
            )
            if fmt == "json":
                print(json.dumps(res, ensure_ascii=False))
            else:
                print(model.format_sensitivity_markdown(res))

        else:
            print(json.dumps({"error": f"Tool not implemented in bridge: {tool_name}"}))

    except Exception as e:
        err_msg = {
            "error": str(e),
            "traceback": traceback.format_exc()
        }
        print(json.dumps(err_msg, ensure_ascii=False))

if __name__ == "__main__":
    handle_request()
