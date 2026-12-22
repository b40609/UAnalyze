import os
import re
import sys
import json
import math
import tempfile
import traceback
from pathlib import Path

def _parse_bool(val, default: bool = False) -> bool:
    """安全解析布林參數，避免字串 'false' 被 Python bool('false') 誤判為 True。"""
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return val != 0
    s = str(val).strip().lower()
    if s in ("true", "1", "yes", "y", "on"):
        return True
    if s in ("false", "0", "no", "n", "off", ""):
        return False
    return default


def _parse_int(val, default: int, lo: int | None = None, hi: int | None = None) -> int:
    try:
        n = int(val)
    except (TypeError, ValueError):
        n = default
    if lo is not None:
        n = max(lo, n)
    if hi is not None:
        n = min(hi, n)
    return n


def _sanitize_portfolio_slug(val) -> str:
    s = str(val or "").strip()
    if not s or ".." in s or "/" in s or "\\" in s or ":" in s:
        return ""
    if not re.fullmatch(r"[A-Za-z0-9_\u4e00-\u9fff-]+", s):
        return ""
    return s


def _safe_str(val) -> str:
    if val is None or isinstance(val, (bool, list, dict, tuple, set, bytes)):
        return ""
    return str(val).strip()


def _sanitize_json_obj(obj, _seen=None):
    from decimal import Decimal
    if _seen is None:
        _seen = set()
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, Decimal):
        f = float(obj)
        return f if math.isfinite(f) else None
    if isinstance(obj, bytes):
        return obj.decode("utf-8", errors="replace")
    if isinstance(obj, dict):
        oid = id(obj)
        if oid in _seen:
            return "<circular>"
        _seen.add(oid)
        try:
            out = {}
            for k, v in obj.items():
                sk = k if isinstance(k, (str, int, float, bool)) or k is None else str(k)
                out[sk] = _sanitize_json_obj(v, _seen)
            return out
        finally:
            _seen.discard(oid)
    if isinstance(obj, (list, tuple, set)):
        oid = id(obj)
        if oid in _seen:
            return "<circular>"
        _seen.add(oid)
        try:
            return [_sanitize_json_obj(v, _seen) for v in obj]
        finally:
            _seen.discard(oid)
    return obj


def _safe_json_dumps(obj, **kwargs) -> str:
    kwargs.setdefault("ensure_ascii", False)
    try:
        return json.dumps(obj, allow_nan=False, **kwargs)
    except ValueError:
        return json.dumps(_sanitize_json_obj(obj), allow_nan=False, **kwargs)


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_name = None
    try:
        with tempfile.NamedTemporaryFile(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp", delete=False) as tf:
            tmp_name = tf.name
            tf.write(text.encode("utf-8"))
            tf.flush()
            os.fsync(tf.fileno())
        os.replace(tmp_name, path)
    finally:
        if tmp_name and os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _resolve_safe_report_pdf(raw_pdf_out: str, rep_root: Path) -> Path:
    """嚴格驗證 pdf_out 僅允許輸出至 private/reports/ 目錄下之 .pdf 檔（跨平台攔截 Windows 磁碟機路徑與目錄跳脫）。""" 
    s = str(raw_pdf_out or "").strip()
    if re.match(r"^[A-Za-z]:", s) or s.startswith("\\\\") or ".." in Path(s.replace("\\", "/")).parts:
        raise ValueError("pdf_out 僅允許輸出至 private/reports/ 目錄下之 .pdf 檔案")
    cand = Path(s)
    if cand.is_absolute():
        resolved = cand.resolve()
    elif len(cand.parts) > 1:
        resolved = (rep_root / cand).resolve()
    else:
        resolved = (rep_root / cand.name).resolve()
    if resolved.suffix.lower() != ".pdf" or not resolved.is_relative_to(rep_root.resolve()):
        raise ValueError("pdf_out 僅允許輸出至 private/reports/ 目錄下之 .pdf 檔案")
    return resolved


def handle_request():
    try:
        raw_input = sys.stdin.read().strip()
        if not raw_input:
            print(_safe_json_dumps({"error": "Empty input payload"}))
            return

        payload = json.loads(raw_input)
        if not isinstance(payload, dict):
            print(_safe_json_dumps({"error": "Input payload must be a JSON object"}))
            return
        tool_name = payload.get("tool")
        raw_args = payload.get("args")
        if raw_args is None:
            args = {}
        elif isinstance(raw_args, dict):
            args = raw_args
        else:
            print(_safe_json_dumps({"error": "Input args must be a JSON object"}))
            return

        if tool_name == "uanalyze_get_valuation_metrics":
            from public_client import make_client
            c = make_client()
            res = c.get_per_share_valuation(str(args.get("stock_code", "")).strip())
            print(_safe_json_dumps(res, ensure_ascii=False))

        elif tool_name == "uanalyze_get_consensus_revisions":
            from public_client import make_client
            c = make_client()
            res = c.get_consensus_revisions(str(args.get("stock_code", "")).strip())
            print(_safe_json_dumps(res, ensure_ascii=False))

        elif tool_name == "uanalyze_get_contract_liabilities":
            from public_client import make_client
            c = make_client()
            res = c.get_contract_liabilities(str(args.get("stock_code", "")).strip())
            print(_safe_json_dumps(res, ensure_ascii=False))

        elif tool_name == "uanalyze_get_peer_pool":
            from public_client import make_client
            c = make_client()
            res = c.get_comparison_pool(str(args.get("stock_code", "")).strip())
            print(_safe_json_dumps(res, ensure_ascii=False))

        elif tool_name == "uanalyze_calculate_dcf":
            from public_client import make_client
            c = make_client()
            base_param = float(args.get("base_param", 0.0))
            growth_1_5 = float(args.get("growth_1_5", 0.0))
            growth_6_10 = float(args.get("growth_6_10", 5.0))
            discount_rate = float(args.get("discount_rate", 10.0))
            terminal_growth = float(args.get("terminal_growth", 2.0))
            current_price = float(args["current_price"]) if args.get("current_price") is not None else None
            is_fcf = _parse_bool(args.get("is_fcf"), False)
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
            print(_safe_json_dumps(res, ensure_ascii=False))

        elif tool_name == "uanalyze_get_realtime_quote":
            from realtime_quote_provider import get_realtime_quote
            stock_code = str(args.get("stock_code", "")).strip()
            res = get_realtime_quote(stock_code)
            print(_safe_json_dumps(res, ensure_ascii=False))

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
            # 收斂舊版 25 檔寫死池：未指定 stock_pool 時預設自動轉接全市場 'all'（走 5.0 本機 fin_market 毫秒引擎）
            pool_arg = args.get("stock_pool") or args.get("stock_pool_type") or "all"
            res = s.screen_stocks(
                strategy=args.get("strategy", "auto_regime"),
                min_contract_liabilities_growth_qoq=args.get("min_contract_liabilities_growth_qoq"),
                min_revision_slope=args.get("min_revision_slope"),
                min_roe=args.get("min_roe"),
                min_roic=args.get("min_roic"),
                require_inventory_reversal=_parse_bool(args.get("require_inventory_reversal"), False),
                stock_pool_type=pool_arg
            )
            print(s.generate_markdown_report(res))

        elif tool_name == "uanalyze_stock_card":
            from holdings.card import build_card, fetch_for, market_metrics, to_markdown
            from holdings.store import Store
            code = str(args.get("stock_code", "")).strip()
            mode = str(args.get("mode", "standard")).strip()
            if mode not in ("plain", "standard", "pro", "memo"):
                mode = "standard"
            fmt = str(args.get("format", "markdown")).strip()
            store = Store()
            if _parse_bool(args.get("fetch"), False):
                fetch_for([code], store, ua=False)
            card = build_card(code, store, m=market_metrics(store, code))
            if fmt == "json":
                print(_safe_json_dumps(card, ensure_ascii=False))
            else:
                print(to_markdown(card, mode=mode))

        elif tool_name == "uanalyze_portfolio_review":
            from holdings.build import OUT
            portfolio_name = _safe_str(args.get("portfolio")) or "default"
            fmt = _safe_str(args.get("format")) or "markdown"
            if portfolio_name.lower() in ("default", "main", "主組合", "ryan"):
                fp = OUT / "data.json"
            else:
                slug = _sanitize_portfolio_slug(portfolio_name)
                if not slug:
                    print(_safe_json_dumps({"error": "無效的組合名稱"}))
                    return
                fp = OUT / slug / "data.json"
            if fp.is_symlink() or not fp.resolve().is_relative_to(OUT.resolve()) or not fp.is_file():
                print(_safe_json_dumps({"error": f"找不到組合資料（{portfolio_name}），請先執行 python -X utf8 -m holdings.build"}))
                return
            data = json.loads(fp.read_text(encoding="utf-8"))
            rv = data.get("review") or {}
            if fmt == "json":
                print(_safe_json_dumps({"title": data.get("title"), "last_trading_day": data.get("last_trading_day"),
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
            from holdings.metrics import PRICE_DAYS, branch_metrics
            from holdings.portfolio import PRIVATE
            from holdings.store import Store
            code = str(args.get("stock_code", "")).strip()
            fmt = str(args.get("format", "markdown")).strip()
            store = Store()
            px = store.adjusted_prices(code, PRICE_DAYS)
            key_f = PRIVATE / "data" / "key_branches.json"
            keyall = json.loads(key_f.read_text(encoding="utf-8")) if key_f.exists() else {"stocks": {}}
            ki = keyall.get("stocks", {}).get(code)
            if ki is not None:
                ki = dict(ki, asof=keyall.get("asof"))
            bm = branch_metrics(code, store, ki, px)
            if fmt == "json":
                print(_safe_json_dumps({"code": code, **bm}, ensure_ascii=False))
            else:
                nm = (store.names().get(code) or {}).get("name", code)
                c1 = (bm.get("conc_1d") or {}).get("v")
                c20 = (bm.get("conc_20d") or {}).get("v")
                L = [f"# {code} {nm} 關鍵分點與籌碼集中度", "",
                     f"- 1 日集中度：{c1 if c1 is not None else '—'}%｜20 日集中度：{c20 if c20 is not None else '—'}%",
                     f"- 關鍵分點分析基準日：{bm.get('key_asof') or '尚未計算'}", ""]
                bstyle = bm.get("branch_style")
                if isinstance(bstyle, dict):
                    L.append(
                        f"## 分點交易性格剖析（{bstyle.get('date') or '—'} 買超前 15 大，122 家性格庫）"
                    )
                    L.append(
                        f"- 隔日沖 `{bstyle.get('overnight_buy_pct', 0)}%`（佔當日成交量 `{bstyle.get('overnight_vol_ratio_pct') if bstyle.get('overnight_vol_ratio_pct') is not None else '—'}%`）｜"
                        f"波段 `{bstyle.get('position_buy_pct', 0)}%`｜散戶 `{bstyle.get('retail_buy_pct', 0)}%`｜避險造市 `{bstyle.get('hedging_buy_pct', 0)}%`"
                    )
                    for al_msg in (bstyle.get("alerts") or []):
                        L.append(f"- **微結構警示**：{al_msg}")
                    L.append("")
                kbs = bm.get("key_branches") or []
                if kbs:
                    L += ["| 分點 | 角色 | 型態 | 性格標籤 | 淨買賣(張) | 買均價 | 賣均價 | 價差% | 擇時% | 佔量% |",
                          "| :--- | :---: | :---: | :--- | ---: | ---: | ---: | ---: | ---: | ---: |"]
                    for k in kbs:
                        tags_s = "/".join(k.get("known_patterns") or []) or "—"
                        L.append(f"| {k['name']}{' (外資)' if k.get('foreign') else ''} | {k['role']} | {k['type']} | {tags_s} | {k['net']:+,} | {k.get('buy_avg') or '—'} | {k.get('sell_avg') or '—'} | {k.get('spread_pct') if k.get('spread_pct') is not None else '—'}% | {k.get('timing_pct') if k.get('timing_pct') is not None else '—'}% | {k.get('share_pct') or '—'}% |")
                else:
                    L.append("目前本機尚無此股的一年逐日關鍵分點紀錄。")
                print("\n".join(L))

        elif tool_name == "uanalyze_market_screen":
            from holdings.fundamentals import format_fundamental_screen_markdown, screen_market_fundamentals
            from holdings.store import Store
            store = Store()
            limit = max(1, min(50, int(args.get("limit", 20))))
            fmt = str(args.get("format", "markdown")).strip()
            res = screen_market_fundamentals(
                store,
                strategy=str(args.get("strategy") or "custom").strip(),
                industry=_safe_str(args.get("industry")) or None,
                theme=_safe_str(args.get("theme")) or None,
                min_cum_yoy=float(args["min_cum_yoy"]) if args.get("min_cum_yoy") is not None else None,
                min_yoy=float(args["min_yoy"]) if args.get("min_yoy") is not None else None,
                min_gross_margin=float(args["min_gross_margin"]) if args.get("min_gross_margin") is not None else None,
                min_op_margin=float(args["min_op_margin"]) if args.get("min_op_margin") is not None else None,
                min_roe=float(args["min_roe"]) if args.get("min_roe") is not None else None,
                min_roic=float(args["min_roic"]) if args.get("min_roic") is not None else None,
                min_fscore=int(args["min_fscore"]) if args.get("min_fscore") is not None else None,
                min_core_purity=float(args["min_core_purity"]) if args.get("min_core_purity") is not None else None,
                max_debt_ratio=float(args["max_debt_ratio"]) if args.get("max_debt_ratio") is not None else None,
                max_pe=float(args["max_pe"]) if args.get("max_pe") is not None else None,
                max_pb=float(args["max_pb"]) if args.get("max_pb") is not None else None,
                min_yield=float(args["min_yield"]) if args.get("min_yield") is not None else None,
                min_foreign_20d=float(args["min_foreign_20d"]) if args.get("min_foreign_20d") is not None else None,
                exclude_non_op_trap=_parse_bool(args.get("exclude_non_op_trap"), False),
                exclude_cyclical_peak=_parse_bool(args.get("exclude_cyclical_peak"), False),
                exclude_construction=_parse_bool(args.get("exclude_construction"), True),
                revenue_new_high=_parse_bool(args.get("revenue_new_high"), False),
                limit=limit,
            )
            if fmt == "json":
                print(_safe_json_dumps(res, ensure_ascii=False))
            else:
                print(format_fundamental_screen_markdown(res))

        elif tool_name == "uanalyze_fundamental_profile":
            from holdings.fundamentals import compute_stock_fundamental_profile, format_stock_profile_markdown
            from holdings.store import Store
            code = str(args.get("stock_code", "")).strip()
            fmt = str(args.get("format", "markdown")).strip()
            prof = compute_stock_fundamental_profile(Store(), code)
            if fmt == "json":
                print(_safe_json_dumps(prof, ensure_ascii=False))
            else:
                print(format_stock_profile_markdown(prof))

        elif tool_name == "uanalyze_peer_pk":
            from holdings.peers import compare_peers, format_peer_pk_markdown, list_supply_chains
            from holdings.store import Store
            fmt = str(args.get("format", "markdown")).strip()
            if _parse_bool(args.get("list_chains"), False):
                chains = list_supply_chains()
                if fmt == "json":
                    print(_safe_json_dumps(chains, ensure_ascii=False))
                else:
                    lines = ["# UAnalyze 5.0 內建台股 16 條細分產業鏈圖譜", ""]
                    for ch in chains:
                        lines.append(f"- **{ch['name']}** (`{ch['id']}`，{ch['member_count']} 檔)：{', '.join(ch['codes'])} ｜ 週期風險：{ch['cyclical_risk']}")
                    print("\n".join(lines))
                return
            raw_codes = _safe_str(args.get("stock_codes"))
            codes_list = [c.strip() for c in raw_codes.replace("，", ",").split(",") if c.strip()] if raw_codes else None
            res = compare_peers(
                Store(),
                query=_safe_str(args.get("query")) or None,
                codes=codes_list,
                max_peers=max(2, min(12, int(args.get("max_peers", 8)))),
            )
            if fmt == "json":
                print(_safe_json_dumps(res, ensure_ascii=False))
            else:
                print(format_peer_pk_markdown(res))

        elif tool_name == "uanalyze_valuation_sandbox":
            from holdings.valuation import format_sandbox_markdown, what_if_dcf
            from holdings.store import Store
            fmt = str(args.get("format", "markdown")).strip()
            res = what_if_dcf(
                Store(),
                code=str(args.get("stock_code") or args.get("code") or "").strip(),
                rev_cagr_pct=float(args["rev_cagr_pct"]) if args.get("rev_cagr_pct") is not None else None,
                delta_gm_pp=float(args.get("delta_gm_pp", 0.0)),
                delta_opex_pp=float(args.get("delta_opex_pp", 0.0)),
                wacc_pct=float(args.get("wacc_pct", 10.0)),
                g2_pct=float(args.get("g2_pct", 2.0)),
                gt_pct=float(args.get("gt_pct", 2.0)),
                custom_price=float(args["custom_price"]) if args.get("custom_price") is not None else None,
                custom_base_eps=float(args["custom_base_eps"]) if args.get("custom_base_eps") is not None else None,
            )
            if fmt == "json":
                print(_safe_json_dumps(res, ensure_ascii=False))
            else:
                print(format_sandbox_markdown(res))

        elif tool_name == "uanalyze_segment_valuation":
            from holdings.valuation import format_segment_markdown, two_segment_valuation
            fmt = str(args.get("format", "markdown")).strip()
            res = two_segment_valuation(
                name=str(args.get("name", "雙業務分段標的")),
                current_price=float(args["current_price"]) if args.get("current_price") is not None else None,
                legacy_eps=float(args.get("legacy_eps", 0.0)),
                legacy_pe=float(args.get("legacy_pe", 12.0)),
                new_biz_eps=float(args.get("new_biz_eps", 0.0)),
                new_biz_growth_5y_pct=float(args.get("new_biz_growth_5y_pct", 25.0)),
                new_biz_pe=float(args["new_biz_pe"]) if args.get("new_biz_pe") is not None else None,
                wacc_pct=float(args.get("wacc_pct", 10.0)),
                g2_pct=float(args.get("g2_pct", 5.0)),
                gt_pct=float(args.get("gt_pct", 2.0)),
                current_market_share_pct=float(args["current_market_share_pct"]) if args.get("current_market_share_pct") is not None else None,
                tam_ceiling_share_pct=float(args["tam_ceiling_share_pct"]) if args.get("tam_ceiling_share_pct") is not None else None,
                historical_blended_pe=float(args["historical_blended_pe"]) if args.get("historical_blended_pe") is not None else None,
            )
            if fmt == "json":
                print(_safe_json_dumps(res, ensure_ascii=False))
            else:
                print(format_segment_markdown(res))

        elif tool_name == "uanalyze_stock_debate":
            from holdings.research_lab import format_debate_markdown, stock_debate
            from holdings.store import Store
            fmt = str(args.get("format", "markdown")).strip()
            res = stock_debate(Store(), str(args.get("stock_code", "")).strip())
            if fmt == "json":
                print(_safe_json_dumps(res, ensure_ascii=False))
            else:
                print(format_debate_markdown(res))

        elif tool_name == "uanalyze_full_dossier":
            from holdings.dossier import REPORTS_ROOT, _sanitize_slug, compile_portfolio_dossier, compile_stock_dossier
            from holdings.store import Store
            mode = str(args.get("mode", "stock")).strip().lower()
            style = str(args.get("style", "brief")).strip().lower()
            fmt = str(args.get("format", "markdown")).strip().lower()
            include_ua = _parse_bool(args.get("include_ua"), True)
            hydrate = _parse_bool(args.get("hydrate"), False)
            render_html = _parse_bool(args.get("render_html"), True)
            pdf_p = None
            raw_pdf_out = str(args.get("pdf_out") or "").strip()
            if raw_pdf_out:
                pdf_p = _resolve_safe_report_pdf(raw_pdf_out, REPORTS_ROOT)
            if mode == "portfolio":
                raw_csv_path = str(args.get("csv_path") or "").strip()
                csv_p = None
                if raw_csv_path:
                    cand = Path(raw_csv_path)
                    if cand.is_symlink() or cand.suffix.lower() != ".csv" or ".env" in cand.name.lower() or not cand.is_file():
                        raise ValueError("csv_path 僅允許讀取既有之標準實體 .csv 檔案")
                    csv_p = cand
                raw_port_name = str(args.get("portfolio_name") or "").strip() or None
                if raw_port_name is not None:
                    _sanitize_slug(raw_port_name)
                top_n = _parse_int(args.get("top_n"), 10, 1, 25)
                raw_cash = args.get("cash_target_pct", 20.0)
                try:
                    cash_target_pct = float(20.0 if raw_cash is None else raw_cash)
                except (TypeError, ValueError) as exc:
                    raise ValueError("cash_target_pct 必須為有效數值") from exc
                if not math.isfinite(cash_target_pct):
                    raise ValueError("cash_target_pct 必須為有限數值")
                cash_target_pct = max(0.0, min(95.0, cash_target_pct))
                store = Store(readonly=not hydrate)
                try:
                    res = compile_portfolio_dossier(
                        holdings_csv=csv_p,
                        csv_text=str(args.get("csv_text") or "").strip() or None,
                        portfolio_name=raw_port_name,
                        cash_target_pct=cash_target_pct,
                        top_n=top_n,
                        store=store,
                        include_ua=include_ua,
                        hydrate=hydrate,
                        render_html=render_html,
                        style=style,
                        pdf_out=pdf_p,
                    )
                finally:
                    store.db.close()
                if fmt == "json":
                    slim = {k: v for k, v in res.items() if k not in ("rows", "top_dossiers", "markdown")}
                    print(_safe_json_dumps(slim, ensure_ascii=False))
                else:
                    print(res["markdown"])
            else:
                code = str(args.get("stock_code", "")).strip()
                if not code:
                    raise ValueError("mode='stock' 時必須提供 stock_code")
                store = Store(readonly=not hydrate)
                try:
                    res = compile_stock_dossier(
                        code,
                        store=store,
                        include_ua=include_ua,
                        hydrate=hydrate,
                        render_html=render_html,
                        style=style,
                        pdf_out=pdf_p,
                    )
                finally:
                    store.db.close()
                if fmt == "json":
                    slim = {k: v for k, v in res.items() if k != "markdown"}
                    print(_safe_json_dumps(slim, ensure_ascii=False))
                else:
                    print(res["markdown"])

        elif tool_name == "uanalyze_head_to_head":
            from holdings.research_lab import format_h2h_markdown, head_to_head_debate
            from holdings.store import Store
            fmt = str(args.get("format", "markdown")).strip()
            res = head_to_head_debate(Store(), str(args.get("stock_a", "")).strip(), str(args.get("stock_b", "")).strip())
            if fmt == "json":
                print(_safe_json_dumps(res, ensure_ascii=False))
            else:
                print(format_h2h_markdown(res))

        elif tool_name == "uanalyze_devils_advocate":
            from holdings.research_lab import devils_advocate, format_devils_advocate_markdown
            from holdings.store import Store
            fmt = str(args.get("format", "markdown")).strip()
            res = devils_advocate(
                Store(),
                str(args.get("stock_code", "")).strip(),
                str(args.get("user_thesis", "")),
                stance=str(args.get("stance", "bull")),
            )
            if fmt == "json":
                print(_safe_json_dumps(res, ensure_ascii=False))
            else:
                print(format_devils_advocate_markdown(res))

        elif tool_name == "uanalyze_thesis_ledger":
            from holdings.research_lab import (
                add_living_rule,
                add_thesis_entry,
                audit_living_rules,
                audit_thesis_ledger,
                delete_thesis_entry,
                format_ledger_markdown,
                format_living_rules_markdown,
                record_rule_evidence,
                revive_living_rule,
            )
            from holdings.store import Store
            action = str(args.get("action", "audit")).strip().lower()
            fmt = str(args.get("format", "markdown")).strip()
            if action == "rules_audit":
                res = audit_living_rules()
                print(_safe_json_dumps(res, ensure_ascii=False) if fmt == "json" else format_living_rules_markdown(res))
            elif action == "rule_add":
                res = add_living_rule(
                    name=str(args.get("rule_name") or "").strip(),
                    rule_text=str(args.get("rule_text") or "").strip(),
                    source_quote=str(args.get("source_quote") or "").strip(),
                    category=str(args.get("category") or "screening").strip(),
                    evidence_type=str(args.get("evidence_type") or "INFERRED").strip(),
                    confidence=float(args["confidence"]) if args.get("confidence") is not None else 0.6,
                    rule_id=str(args.get("rule_id") or "").strip() or None,
                )
                print(_safe_json_dumps(res, ensure_ascii=False))
            elif action == "rule_evidence":
                res = record_rule_evidence(
                    str(args.get("rule_id") or "").strip(),
                    outcome=str(args.get("outcome") or "neutral").strip(),
                    excess_pct=float(args["excess_pct"]) if args.get("excess_pct") is not None else None,
                    rolling_ic=float(args["rolling_ic"]) if args.get("rolling_ic") is not None else None,
                    rolling_sharpe=float(args["rolling_sharpe"]) if args.get("rolling_sharpe") is not None else None,
                    evidence_quote=str(args.get("source_quote") or "").strip(),
                    evidence_type=str(args.get("evidence_type") or "EXTRACTED").strip(),
                    source="mcp_thesis_ledger",
                )
                print(_safe_json_dumps(res, ensure_ascii=False))
            elif action == "rule_revive":
                res = revive_living_rule(
                    str(args.get("rule_id") or "").strip(),
                    reason=str(args.get("reason") or "").strip(),
                )
                print(_safe_json_dumps(res, ensure_ascii=False))
            elif action == "add":
                store = Store()
                res = add_thesis_entry(
                    store,
                    code=str(args.get("stock_code", "")).strip(),
                    thesis=str(args.get("thesis", "")),
                    stance=str(args.get("stance", "bull")),
                    notes=str(args.get("notes", "")),
                    source_quote=str(args.get("source_quote") or "").strip(),
                    evidence_type=str(args.get("evidence_type") or "INFERRED").strip(),
                    confidence=float(args["confidence"]) if args.get("confidence") is not None else 0.6,
                    rule_ids=str(args.get("rule_ids") or "").strip() or None,
                )
                print(_safe_json_dumps(res, ensure_ascii=False))
            elif action == "delete":
                res = delete_thesis_entry(str(args.get("entry_id", "")).strip())
                print(_safe_json_dumps(res, ensure_ascii=False))
            else:
                store = Store()
                res = audit_thesis_ledger(store)
                if fmt == "json":
                    print(_safe_json_dumps(res, ensure_ascii=False))
                else:
                    print(format_ledger_markdown(res))

        elif tool_name == "uanalyze_crash_screen":
            from holdings.crash import compute_crash_ranking, format_markdown, sync_crash_data
            from holdings.store import Store
            store = Store()
            if _parse_bool(args.get("update"), False):
                sync_crash_data(store, event_set="all6", log=lambda *_: None)
            ev_set = str(args.get("events", "classic4")).strip()
            if ev_set not in ("classic4", "all6"):
                ev_set = "classic4"
            raw_codes = _safe_str(args.get("stock_codes"))
            codes = [c.strip() for c in raw_codes.replace("，", ",").split(",") if c.strip()] if raw_codes else None
            limit = None if codes else _parse_int(args.get("limit"), 20, 1, 50)
            min_price = float(args["min_price"]) if args.get("min_price") is not None else None
            rep = compute_crash_ranking(
                store,
                event_set=ev_set,
                codes=codes,
                tech_only=_parse_bool(args.get("tech_only"), False),
                deep_only=_parse_bool(args.get("deep_only"), False),
                strict=_parse_bool(args.get("strict"), False),
                min_price=min_price,
                holdings_only=_parse_bool(args.get("holdings_only"), False),
                limit=limit,
            )
            fmt = str(args.get("format", "markdown")).strip()
            if fmt == "json":
                print(_safe_json_dumps(rep, ensure_ascii=False))
            else:
                print(format_markdown(rep, show_details=len(codes) if codes else 5))

        elif tool_name == "uanalyze_market_regime":
            from holdings.regime import build_regime_html, compute_regime_snapshot, format_regime_markdown, sync_regime_data
            from holdings.store import Store
            store = Store()
            if _parse_bool(args.get("update"), False):
                width_days = _parse_int(args.get("width_days"), 25, 1, 120)
                sync_regime_data(store, width_days=width_days, log=lambda *_: None)
            from holdings.catalyst_engine import GLOBAL_DRIVERS, simulate_driver_shock
            driver_id = str(args.get("driver_id") or "").strip()
            shock_dir = str(args.get("shock_direction") or "positive").strip().lower()
            snap = compute_regime_snapshot(store, save=True)
            if driver_id:
                snap["driver_shock"] = simulate_driver_shock(driver_id, direction=shock_dir)
            else:
                snap["global_drivers_overview"] = [
                    {"id": d["id"], "label": d["label"], "current_state": d["current_state"]}
                    for d in GLOBAL_DRIVERS.values()
                ]
            if _parse_bool(args.get("html"), False):
                build_regime_html(store)
            fmt = str(args.get("format", "markdown")).strip()
            if _parse_bool(args.get("include_v15_plumbing"), True) and isinstance(snap, dict):
                from holdings.regime_falsification_engine import load_v15_monetary_microstructure_bundle
                snap["monetary_plumbing_v15"] = load_v15_monetary_microstructure_bundle(store=store).get("pillar_9")
            if fmt == "json":
                print(_safe_json_dumps(snap, ensure_ascii=False))
            else:
                out_md = format_regime_markdown(snap)
                if isinstance(snap.get("monetary_plumbing_v15"), dict):
                    _p9 = snap["monetary_plumbing_v15"]
                    out_md += (
                        f"\n\n## v15 全球貨幣管道與衍生品微結構（Pillar 9）\n"
                        f"- **系統狀態**：{_p9.get('systemic_state_zh', _p9.get('systemic_state', '—'))}"
                        f"（觸發 {_p9.get('triggered_stress_count', 0)}/{_p9.get('total_falsification_checks', 8)} 項證偽紅線）\n"
                        f"- **波動率區間乘數**：{_p9.get('volatility_band_multiplier', 1.0)}×\n"
                        f"- **摘要**：{_p9.get('summary', '—')}\n"
                    )
                if driver_id and "driver_shock" in snap:
                    ds = snap["driver_shock"]
                    if "error" in ds:
                        out_md += f"\n\n## 全球驅動情境模擬錯誤\n- {ds['error']}（可用清單：{', '.join(ds.get('available_drivers', []))}）"
                    else:
                        out_md += (
                            f"\n\n## 全球驅動情境傳導模擬｜{ds['scenario']}\n"
                            f"- **現況**：{ds['current_state']}\n"
                            f"- **傳導路徑**：{ds['transmission_mechanism']}\n"
                            f"- **先行指標**：{ds['leading_signal']}\n"
                            f"- **主要受惠代號**：{', '.join(ds['primary_beneficiary_codes']) or '無直接點名'}\n"
                            f"- **主要承壓代號**：{', '.join(ds['primary_pressured_codes']) or '無直接點名'}\n"
                            f"- **證偽條件**：{ds['falsification_trigger']}\n"
                        )
                print(out_md)

        elif tool_name == "uanalyze_strategy_router":
            from holdings.router import format_router_markdown, run_router
            from holdings.store import Store
            store = Store()
            ov = _safe_str(args.get("override_playbook")) or None
            limit = max(1, min(50, int(args.get("limit", 15))))
            res = run_router(store, override_playbook=ov, limit=limit)
            fmt = str(args.get("format", "markdown")).strip()
            if fmt == "json":
                print(_safe_json_dumps(res, ensure_ascii=False))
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
                print(_safe_json_dumps({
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
                print(_safe_json_dumps(rep, ensure_ascii=False))
            else:
                print(format_backtest_markdown(rep))

        elif tool_name == "uanalyze_factor_lab":
            from holdings.factor_lab import format_factor_lab_markdown, run_factor_lab, sync_factor_lab_data
            from holdings.store import Store
            store = Store()
            if _parse_bool(args.get("update"), False):
                q_n = _parse_int(args.get("quarters"), 16, 6, 20)
                sync_factor_lab_data(store, quarters=q_n, log=lambda *_: None)
            horizon = str(args.get("horizon") or "all").strip()
            if horizon.upper() not in ("ALL", "1Q", "2Q", "4Q"):
                horizon = "all"
            rep = run_factor_lab(store)
            fmt = str(args.get("format") or "markdown").strip()
            if fmt == "json":
                print(_safe_json_dumps(rep, ensure_ascii=False))
            else:
                print(format_factor_lab_markdown(rep, horizon=horizon if horizon == "all" else horizon.upper()))

        elif tool_name == "uanalyze_us_customers":
            from holdings.store import Store
            from holdings.us_supply_chain import (
                compute_us_customer_snapshot,
                format_us_supply_chain_markdown,
                sync_us_sec_customers,
            )
            do_sync = _parse_bool(args.get("sync"), False)
            tickers_raw = _safe_str(args.get("tickers"))
            tks = [x.strip().upper() for x in tickers_raw.split(",") if x.strip()] if tickers_raw else None
            fmt = str(args.get("format", "markdown")).strip()
            st = Store()
            try:
                if do_sync:
                    sync_us_sec_customers(st, tickers=tks, log=lambda *_: None)
                snap = compute_us_customer_snapshot(st)
            finally:
                st.db.close()
            if fmt == "json":
                print(_safe_json_dumps(snap, ensure_ascii=False))
            else:
                print(format_us_supply_chain_markdown(snap))

        elif tool_name == "uanalyze_transcript_credibility":
            import re as _re
            from uanalyze_transcript_analyzer import UAnalyzeTranscriptAnalyzer
            action = str(args.get("action") or "verify").strip().lower()
            code = str(args.get("stock_code") or "").strip()
            if not _re.fullmatch(r"\d{4,6}", code):
                print(_safe_json_dumps({"ok": False, "error": f"stock_code 格式錯誤，須為 4～6 碼台股代號：{code}"}, ensure_ascii=False))
                return
            fmt = str(args.get("format", "markdown")).strip()
            analyzer = UAnalyzeTranscriptAnalyzer()
            if action in ("record", "extract_from_text"):
                bq = str(args.get("base_quarter") or "").strip().upper()
                if not _re.fullmatch(r"\d{4}Q[1-4]", bq):
                    print(_safe_json_dumps({"ok": False, "error": f"base_quarter 格式須為 YYYYQ[1-4]：{bq}"}, ensure_ascii=False))
                    return
                if action == "record":
                    entry = analyzer.record_guidance_claim(
                        code, bq,
                        rev_direction=str(args.get("rev_direction") or "up").strip(),
                        gm_direction=str(args.get("gm_direction") or "up").strip(),
                        inventory_stance=str(args.get("inventory_stance") or "normal").strip(),
                        summary=str(args.get("summary") or "").strip(),
                    )
                    print(_safe_json_dumps({"ok": True, "recorded": entry}, ensure_ascii=False))
                else:
                    rec = analyzer.extract_claim_from_text(
                        code, bq,
                        str(args.get("custom_text") or ""),
                        save=_parse_bool(args.get("save"), False),
                    )
                    print(_safe_json_dumps({"ok": True, "extracted": rec}, ensure_ascii=False))
            else:
                res = analyzer.verify_management_credibility(code)
                if fmt == "json":
                    print(_safe_json_dumps(res, ensure_ascii=False))
                else:
                    print(analyzer.format_credibility_markdown(res))

        elif tool_name == "uanalyze_deep_structure":
            import re as _re
            from holdings.deep_events import (
                analyze_stock_deep_structure,
                format_deep_structure_markdown,
                save_inventory_breakdown,
                sync_stock_deep_fin,
            )
            from holdings.store import Store
            code = str(args.get("stock_code") or "").strip()
            if not _re.fullmatch(r"\d{4,6}", code):
                print(_safe_json_dumps({"ok": False, "error": f"stock_code 格式錯誤，須為 4～6 碼台股代號：{code}"}, ensure_ascii=False))
                return
            do_fetch = _parse_bool(args.get("fetch"), False)
            fmt = str(args.get("format", "markdown")).strip()
            def _opt_float(v):
                if v is None or v == "":
                    return None
                return float(v)
            st = Store()
            try:
                if do_fetch:
                    sync_stock_deep_fin(st, [code], log=lambda *_: None)
                if args.get("quarter") and any(args.get(k) is not None for k in ("inv_raw", "inv_wip", "inv_fg")):
                    q_lbl = str(args["quarter"]).strip().upper()
                    if not _re.fullmatch(r"\d{4}Q[1-4]", q_lbl):
                        print(_safe_json_dumps({"ok": False, "error": f"quarter 格式須為 YYYYQ[1-4]：{q_lbl}"}, ensure_ascii=False))
                        return
                    save_inventory_breakdown(
                        st, code, q_lbl,
                        inv_raw=_opt_float(args.get("inv_raw")),
                        inv_wip=_opt_float(args.get("inv_wip")),
                        inv_fg=_opt_float(args.get("inv_fg")),
                        note=str(args.get("inv_note") or "財報附註匯入"),
                    )
                res = analyze_stock_deep_structure(st, code)
            finally:
                st.db.close()
            if fmt == "json":
                print(_safe_json_dumps(res, ensure_ascii=False))
            else:
                print(format_deep_structure_markdown(res))

        elif tool_name == "uanalyze_earnings_radar":
            from holdings.deep_events import compute_earnings_night_radar, format_radar_markdown
            from holdings.store import Store
            limit = max(1, min(50, _parse_int(args.get("limit"), 15)))
            exc_const = _parse_bool(args.get("exclude_construction"), True)
            fmt = str(args.get("format", "markdown")).strip()
            st = Store()
            try:
                res = compute_earnings_night_radar(st, limit=limit, exclude_construction=exc_const)
            finally:
                st.db.close()
            if fmt == "json":
                print(_safe_json_dumps(res, ensure_ascii=False))
            else:
                print(format_radar_markdown(res))

        elif tool_name == "uanalyze_governance_events":
            from holdings.deep_events import (
                format_governance_markdown,
                query_governance_and_events,
                sync_governance_and_events,
            )
            from holdings.store import Store
            code = _safe_str(args.get("stock_code")) or None
            do_sync = _parse_bool(args.get("sync"), False)
            days_ahead = max(1, min(90, _parse_int(args.get("days_ahead"), 30)))
            min_pledge = float(args["min_pledge_pct"]) if args.get("min_pledge_pct") is not None else 40.0
            limit = max(1, min(50, _parse_int(args.get("limit"), 20)))
            fmt = str(args.get("format", "markdown")).strip()
            st = Store()
            try:
                if do_sync:
                    sync_governance_and_events(st, log=lambda *_: None)
                res = query_governance_and_events(
                    st, code=code, days_ahead=days_ahead, min_pledge_pct=min_pledge, limit=limit
                )
            finally:
                st.db.close()
            if fmt == "json":
                print(_safe_json_dumps(res, ensure_ascii=False))
            else:
                print(format_governance_markdown(res))

        elif tool_name == "uanalyze_peer_matrix":
            # 舊版相容轉接：優先走 5.0 全市場 16 條細分供應鏈與同業 PK 擂台引擎（holdings.peers）
            from holdings.peers import compare_peers, format_peer_pk_markdown
            from holdings.store import Store
            stock_code = str(args.get("stock_code", "")).strip()
            max_peers = _parse_int(args.get("max_peers"), 6, 2, 12)
            fmt = str(args.get("format") or "markdown").strip()
            st_p = Store()
            try:
                v5_res = compare_peers(st_p, query=stock_code, max_peers=max_peers)
            finally:
                st_p.db.close()
            if v5_res.get("ok"):
                v5_res["engine"] = "5.0_supply_chain_peers"
                if fmt == "json":
                    print(_safe_json_dumps(v5_res, ensure_ascii=False))
                else:
                    print(format_peer_pk_markdown(v5_res))
            else:
                from uanalyze_peer_analyzer import UAnalyzePeerAnalyzer
                analyzer = UAnalyzePeerAnalyzer()
                res = analyzer.generate_peer_matrix(stock_code, max_peers=max_peers)
                if fmt == "json":
                    print(_safe_json_dumps(res, ensure_ascii=False))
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
                print(_safe_json_dumps(res, ensure_ascii=False))
            else:
                print(analyzer.format_markdown_report(res))

        elif tool_name == "uanalyze_get_commodity_trends":
            from uanalyze_commodity_tracker import CommodityTracker
            tracker = CommodityTracker()
            comms_raw = args.get("commodities")
            if isinstance(comms_raw, list):
                comm_list = [str(c).strip().upper() for c in comms_raw if str(c).strip()] or None
            else:
                comms_s = _safe_str(comms_raw)
                comm_list = [c.strip().upper() for c in comms_s.split(",") if c.strip()] if comms_s else None
            refresh = _parse_bool(args.get("force_refresh"), False)
            fmt = args.get("format", "markdown")
            res = tracker.get_all_commodity_trends(keys=comm_list, force_refresh=refresh)
            if fmt == "json":
                print(_safe_json_dumps(res, ensure_ascii=False))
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
                print(_safe_json_dumps(res, ensure_ascii=False))
            else:
                print(model.format_sensitivity_markdown(res))

        elif tool_name == "uanalyze_stock_charts":
            from holdings.charts import build_stock_chart_pack, render_standalone_chart_html
            from holdings.store import Store
            code = str(args.get("stock_code", "")).strip()
            include_ua = _parse_bool(args.get("include_ua"), True)
            make_html = _parse_bool(args.get("html"), False)
            fmt = str(args.get("format", "json")).strip()
            st = Store()
            if make_html:
                out_p = render_standalone_chart_html(st, code, include_ua=include_ua)
                print(_safe_json_dumps({"ok": True, "code": code, "html_path": str(out_p), "size_kb": round(out_p.stat().st_size / 1024, 1)}, ensure_ascii=False))
            else:
                pack = build_stock_chart_pack(st, code, include_ua=include_ua)
                if fmt == "markdown":
                    rv = pack["river"]
                    span_s = rv.get("span_label") or "歷史月頻"
                    print(
                        f"# {pack['code']} {pack['name']} 優分析同款 6 圖資料摘要\n"
                        f"- 河流圖：{len(rv['dates'])} 點（PE {rv.get('pe_current')}x / {span_s} {rv.get('pe_percentile')}% 分位；PB {rv.get('pb_current')}x）\n"
                        f"- 月營收：{len(pack['revenue']['months'])} 月｜單季三率：{len(pack['margins']['quarters'])} 季｜"
                        f"存貨：{len(pack['inventory']['quarters'])} 季｜合約負債：{len(pack['contract_liab']['quarters'])} 季\n"
                        f"- 年度 EPS：{list(pack['eps_bridge']['actual_years'].items())[-3:]}"
                    )
                else:
                    print(_safe_json_dumps(pack, ensure_ascii=False))

        elif tool_name == "uanalyze_sim_backtest":
            from holdings.portfolio import PRIVATE
            from holdings.sim_engine import render_backtest_html, run_backtest, verify_no_lookahead
            from holdings.store import Store

            out_p = None
            if args.get("html_out"):
                dash_root = (PRIVATE / "dashboard").resolve()
                s_out = str(args["html_out"]).strip()
                if re.match(r"^[A-Za-z]:", s_out) or s_out.startswith("\\\\") or ".." in Path(s_out.replace("\\", "/")).parts:
                    raise ValueError("html_out 僅允許輸出至 private/dashboard/ 目錄下之 .html 檔案")
                raw_out = Path(s_out)
                out_p = (raw_out if raw_out.is_absolute() else (dash_root / raw_out)).resolve()
                if out_p.suffix.lower() != ".html" or not out_p.is_relative_to(dash_root):
                    raise ValueError("html_out 僅允許輸出至 private/dashboard/ 目錄下之 .html 檔案")

            pdf_p = None
            if args.get("pdf_out"):
                pdf_p = _resolve_safe_report_pdf(str(args["pdf_out"]), PRIVATE / "reports")
            pdf_mode = str(args.get("pdf_mode") or "telegram_2page").strip()
            if pdf_mode not in ("telegram_2page", "committee_full"):
                pdf_mode = "telegram_2page"

            custom_spec_in = args.get("custom_spec")
            if custom_spec_in is not None:
                from holdings.strategy_spec import spec_from_dict
                # 先在開啟 Store 前驗證強型別規格（fail-closed）
                spec_from_dict(custom_spec_in)

            st = Store(readonly=True)
            try:
                if custom_spec_in is not None:
                    from holdings.strategy_spec import run_declarative_spec
                    from holdings.trial_ledger import default_ledger_path
                    res = run_declarative_spec(st, custom_spec_in, trial_ledger=default_ledger_path(), record_trial_entry=True)
                    if pdf_p is not None:
                        from holdings.pdf_export import render_backtest_report_pdf
                        res["pdf_meta"] = render_backtest_report_pdf(res, pdf_p, mode=pdf_mode)
                        res["pdf_saved_to"] = str(pdf_p)
                elif _parse_bool(args.get("verify_pit"), False):
                    res = verify_no_lookahead(st, args)
                else:
                    from holdings.trial_ledger import default_ledger_path
                    res = run_backtest(st, args, trial_ledger=default_ledger_path())
                    if out_p is not None:
                        _atomic_write_text(out_p, render_backtest_html(res))
                        res["html_saved_to"] = str(out_p)
                    if pdf_p is not None:
                        from holdings.pdf_export import render_backtest_report_pdf
                        res["pdf_meta"] = render_backtest_report_pdf(res, pdf_p, mode=pdf_mode)
                        res["pdf_saved_to"] = str(pdf_p)
            finally:
                st.db.close()
            print(_safe_json_dumps(res, ensure_ascii=False))

        elif tool_name == "uanalyze_event_study":
            from holdings.sim_engine import run_stock_event_study
            from holdings.store import Store
            code = str(args.get("stock_code") or "2330").strip()
            st = Store(readonly=True)
            try:
                res = run_stock_event_study(st, code)
            finally:
                st.db.close()
            print(_safe_json_dumps(res, ensure_ascii=False))

        elif tool_name == "uanalyze_consensus_radar":
            from holdings.history_backfill import compute_consensus_revision_radar
            from holdings.store import Store
            top_n = _parse_int(args.get("limit"), 25, 5, 100)
            st = Store(readonly=True)
            try:
                res = compute_consensus_revision_radar(st, top_n=top_n)
            finally:
                st.db.close()
            print(_safe_json_dumps(res, ensure_ascii=False))

        elif tool_name == "uanalyze_trade_review":
            from holdings.store import Store
            from holdings.trade_review import (
                SAMPLE_DEMO_CSV,
                analyze_trade_records,
                parse_broker_csv_with_stats,
                review_csv_files,
                verify_kol_claim,
            )
            claim_arg = args.get("verify_claim")
            if isinstance(claim_arg, dict):
                res = verify_kol_claim(
                    claimed_win_rate=claim_arg.get("claimed_win_rate"),
                    claimed_trades=claim_arg.get("claimed_trades"),
                    claimed_winning_months=claim_arg.get("claimed_winning_months"),
                    total_months=claim_arg.get("total_months"),
                    claimed_monthly_return=claim_arg.get("claimed_monthly_return"),
                    payoff_ratio=claim_arg.get("payoff_ratio"),
                    n_candidates_pool=claim_arg.get("n_candidates_pool", 1000),
                    null_win_prob=claim_arg.get("null_win_prob", 0.5),
                )
                print(_safe_json_dumps(res, ensure_ascii=False))
                return
            csv_path = str(args.get("csv_path") or "").strip()
            csv_text = str(args.get("csv_text") or "").strip()
            p_csv = None
            if csv_path:
                p_csv = Path(csv_path)
                if p_csv.is_symlink():
                    raise ValueError("csv_path 不允許符號連結檔案")
                p_res = p_csv.resolve()
                if p_res.suffix.lower() != ".csv" or ".env" in p_res.name.lower() or not p_res.is_file():
                    raise ValueError("csv_path 僅允許讀取既有之 .csv 對帳單檔案")
                p_csv = p_res
            st = Store(readonly=True)
            try:
                if p_csv is not None:
                    res = review_csv_files([p_csv], store=st)
                elif csv_text:
                    recs, st_csv = parse_broker_csv_with_stats(csv_text)
                    res = analyze_trade_records(
                        recs,
                        store=st,
                        rejected_rows=st_csv["rejected_rows"],
                        duplicate_rows=st_csv["duplicate_rows"],
                    )
                else:
                    recs, st_csv = parse_broker_csv_with_stats(SAMPLE_DEMO_CSV)
                    res = analyze_trade_records(
                        recs,
                        store=st,
                        rejected_rows=st_csv["rejected_rows"],
                        duplicate_rows=st_csv["duplicate_rows"],
                    )
            finally:
                st.db.close()
            print(_safe_json_dumps(res, ensure_ascii=False))

        elif tool_name == "uanalyze_monetary_plumbing":
            from holdings.regime_falsification_engine import (
                load_v15_monetary_microstructure_bundle,
                sync_v15_monetary_microstructure_bundle,
            )
            from holdings.store import Store
            do_sync = _parse_bool(args.get("sync"), False)
            st = Store(readonly=True)
            try:
                if do_sync:
                    res = sync_v15_monetary_microstructure_bundle(store=st)
                else:
                    res = load_v15_monetary_microstructure_bundle(store=st)
            finally:
                st.db.close()
            print(_safe_json_dumps({"ok": True, **res}, ensure_ascii=False))

        elif tool_name == "uanalyze_global_forecast":
            from holdings.apac_eu_supply_chain import load_apac_eu_hard_data_snapshot
            from holdings.card import build_card, market_metrics
            from holdings.global_forecast import load_calibration_params, synthesize_global_forecast
            from holdings.global_liquidity_energy import load_global_liquidity_energy_snapshot
            from holdings.global_signals import load_global_signals_snapshot
            from holdings.regime_falsification_engine import load_v15_monetary_microstructure_bundle
            from holdings.store import Store
            code_v = str(args.get("code") or args.get("stock_code") or "").strip()
            if not code_v:
                raise ValueError("缺少必填參數 code（台股代號）")
            use_cal = _parse_bool(args.get("calibrated"), True)
            st = Store(readonly=True)
            try:
                card_data = build_card(code_v, st, m=market_metrics(st, code_v), allow_ua=False)
                v15_b = load_v15_monetary_microstructure_bundle(store=st)
                cal_p = load_calibration_params() if use_cal else None
                res = synthesize_global_forecast(
                    card_data,
                    store=st,
                    calibration=cal_p,
                    global_signals=load_global_signals_snapshot(),
                    hard_data=load_apac_eu_hard_data_snapshot(),
                    liquidity_energy=load_global_liquidity_energy_snapshot(),
                    monetary_microstructure_v15=v15_b.get("snapshots"),
                )
            finally:
                st.db.close()
            view_mode = str(args.get("view") or "json").strip().lower()
            eb = (res.get("executive_brief") or {}).get("modes") or {}
            if view_mode == "plain" and eb.get("plain_markdown"):
                print(eb["plain_markdown"])
            elif view_mode == "academic" and eb.get("academic_annotated_markdown"):
                print(eb["academic_annotated_markdown"])
            else:
                print(_safe_json_dumps(res, ensure_ascii=False))

        else:
            print(_safe_json_dumps({"error": f"Tool not implemented in bridge: {tool_name}"}))

    except Exception as e:
        err_msg = {
            "error": str(e),
            "error_type": type(e).__name__,
        }
        print(_safe_json_dumps(err_msg, ensure_ascii=False))

if __name__ == "__main__":
    handle_request()
