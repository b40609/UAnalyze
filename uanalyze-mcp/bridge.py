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
            from uanalyze_client import UAnalyzeClient
            c = UAnalyzeClient()
            res = c.get_per_share_valuation(str(args.get("stock_code", "")).strip())
            print(json.dumps(res, ensure_ascii=False))

        elif tool_name == "uanalyze_get_consensus_revisions":
            from uanalyze_client import UAnalyzeClient
            c = UAnalyzeClient()
            res = c.get_consensus_revisions(str(args.get("stock_code", "")).strip())
            print(json.dumps(res, ensure_ascii=False))

        elif tool_name == "uanalyze_get_contract_liabilities":
            from uanalyze_client import UAnalyzeClient
            c = UAnalyzeClient()
            res = c.get_contract_liabilities(str(args.get("stock_code", "")).strip())
            print(json.dumps(res, ensure_ascii=False))

        elif tool_name == "uanalyze_get_peer_pool":
            from uanalyze_client import UAnalyzeClient
            c = UAnalyzeClient()
            res = c.get_comparison_pool(str(args.get("stock_code", "")).strip())
            print(json.dumps(res, ensure_ascii=False))

        elif tool_name == "uanalyze_calculate_dcf":
            from uanalyze_client import UAnalyzeClient
            c = UAnalyzeClient()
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
            res = s.screen_stocks(
                strategy=args.get("strategy", "cheat_tool"),
                min_contract_liabilities_growth_qoq=args.get("min_contract_liabilities_growth_qoq"),
                min_revision_slope=args.get("min_revision_slope"),
                min_roe=args.get("min_roe"),
                min_roic=args.get("min_roic"),
                require_inventory_reversal=bool(args.get("require_inventory_reversal", False)),
                stock_pool_type=args.get("stock_pool_type", "focus")
            )
            print(s.generate_markdown_report(res))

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
