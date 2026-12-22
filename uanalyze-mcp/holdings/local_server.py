"""UAnalyze 6.0 零終端機本機即時研究工作檯伺服器（`local_server.py`）。

設計鐵律：
1. 嚴格僅綁定本機迴路 `127.0.0.1`（絕不綁 `0.0.0.0`），並強制檢核 `Host` 與 POST `Origin` 標頭，
   徹底防範區網探測、DNS Rebinding 與跨站請求偽造（CSRF）。
2. 全程以唯讀連線開啟 `market.db`（`Store(readonly=True)`），零外部網路請求、零交易執行能力。
3. 解鎖純靜態 HTML 無法做到的三大即時互動能力：
   - `GET /api/stock/<CODE>`：全市場 2,000+ 檔任一冷門股即時計算 7 張互動圖、體檢卡與 13 年歷史事件勝率（Event Study）。
   - `POST /api/backtest`：瀏覽器視覺化調整多因子條件、換倉週期、停損與移動停利，即時執行 13 年全市場向量化回測並匯出單檔報表。
   - `POST /api/trade_review`：本機記憶體唯讀解析券商對帳單 CSV，執行 FIFO 損益、處置效應診斷與 `Thesis Ledger` 論點紀律對帳。

用法（於 uanalyze-mcp/ 執行，或直接雙擊根目錄 start-workbench.cmd）：
  python -X utf8 -m holdings.local_server [--port 8765] [--no-browser]
"""
from __future__ import annotations

import argparse
import http.server
import json
import re
import socket
import sys
import threading
import urllib.parse
import webbrowser
from pathlib import Path
from typing import Any

from .card import build_card, market_metrics
from .catalyst_engine import (
    CATALYST_FILE,
    add_catalyst,
    analyze_portfolio_driver_exposure,
    get_management_credibility,
    get_upcoming_catalysts,
    load_global_drivers,
    record_guidance_check,
    simulate_driver_shock,
)
from .charts import build_stock_chart_pack
from .contract_canary import run_offline_canary
from .history_backfill import compute_consensus_revision_radar, get_history_coverage_status
from .sim_engine import render_backtest_html, run_backtest, run_stock_event_study
from .store import DEFAULT_DB, Store
from .trade_review import DEFAULT_LEDGER_PATH, analyze_trade_records, parse_broker_csv_with_stats, verify_kol_claim
from .trial_ledger import default_ledger_path
from .workbench import OUT_DIR, build_research_workbench

_SAFE_CODE_RE = re.compile(r"^[0-9A-Za-z]{4,6}$")
_SAFE_HTML_PAGES = {"research.html", "index.html", "regime.html", "crash.html"}
_ALLOWED_HOSTS = {"127.0.0.1", "localhost"}
MAX_POST_BYTES = 8 * 1024 * 1024  # 8 MB 上限（足夠數萬筆對帳單 CSV，防記憶體耗盡）
REQUEST_TIMEOUT_S = 30  # 單一連線讀取逾時，防慢速連線卡住執行緒
# 頁面為單檔離線 HTML（ECharts／LWC 內嵌），需允許行內腳本；其餘一律限本機同源，禁止外連、表單送出與被嵌入
HTML_CSP = (
    "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; font-src 'self' data:; connect-src 'self'; object-src 'none'; "
    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)


def _host_port(host_hdr: str | None) -> int | None:
    """Host 標頭的埠號；未帶埠號時視為 80。格式錯誤回傳 None。"""
    if not host_hdr:
        return None
    h = host_hdr.strip()
    if h.startswith("["):
        return None
    if ":" not in h:
        return 80
    try:
        return int(h.rsplit(":", 1)[1])
    except ValueError:
        return None


def _is_trusted_host(host_hdr: str | None) -> bool:
    if not host_hdr:
        return False
    h = host_hdr.strip().lower().split(":")[0]
    return h in _ALLOWED_HOSTS


def _is_trusted_origin(origin_hdr: str | None, host_hdr: str | None = None) -> bool:
    """POST 請求若帶 Origin，必須來自本機 127.0.0.1 或 localhost，且埠號（未寫時依 scheme 取 80／443）與 Host 一致。"""
    if not origin_hdr:
        return True
    try:
        parsed = urllib.parse.urlsplit(origin_hdr.strip())
        origin_port = parsed.port
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https") or (parsed.hostname or "").lower() not in _ALLOWED_HOSTS:
        return False
    if origin_port is None:
        origin_port = 443 if parsed.scheme == "https" else 80
    if host_hdr is not None and origin_port != _host_port(host_hdr):
        return False
    return True


def _is_json_content_type(ct_hdr: str | None) -> bool:
    """強制 POST 請求須為 application/json，阻斷無 Origin 之跨站 HTML <form> Simple Request CSRF。"""
    if not ct_hdr:
        return False
    return ct_hdr.split(";", 1)[0].strip().lower() == "application/json"


def dispatch_api_request(
    method: str,
    path: str,
    body_bytes: bytes = b"",
    *,
    db_path: Path | str = DEFAULT_DB,
    ledger_path: Path | None = DEFAULT_LEDGER_PATH,
    trial_ledger_path: Path | None = None,
    catalyst_path: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    """純函式風格之 API 路由核心（可直接於離線單元測試無網路呼叫驗證）。

    trial_ledger_path：回測試驗帳本；正式伺服器由 make_handler 傳入預設路徑，純函式預設 None 不記錄。
    """
    parsed = urllib.parse.urlsplit(path)
    route = parsed.path.rstrip("/") or "/"
    qparams = urllib.parse.parse_qs(parsed.query)
    cat_path = catalyst_path if catalyst_path is not None else CATALYST_FILE

    if method == "GET" and route == "/api/ping":
        st = Store(db_path, readonly=True)
        try:
            cov = get_history_coverage_status(st)
        finally:
            st.db.close()
        return 200, {"ok": True, "mode": "local_live", "version": "6.0.0", "coverage": cov}

    if method == "GET" and route.startswith("/api/stock/"):
        code = route.split("/api/stock/", 1)[1].strip()
        if not _SAFE_CODE_RE.fullmatch(code):
            return 400, {"ok": False, "error": f"無效股票代號格式：{code!r}"}
        st = Store(db_path, readonly=True)
        try:
            chart_pack = build_stock_chart_pack(st, code, kline_days=260, include_ua=True, public_only=False)
            ev_study = run_stock_event_study(st, code)
            try:
                card_data = build_card(code, st, m=market_metrics(st, code))
            except Exception:
                card_data = None
        except Exception as e:
            return 400, {"ok": False, "error": f"個股計算失敗：{e}"}
        finally:
            st.db.close()
        return 200, {
            "ok": True,
            "code": code,
            "chart_pack": chart_pack,
            "event_study": ev_study,
            "card": card_data,
            "buy_side_memo": card_data.get("buy_side_memo") if isinstance(card_data, dict) else None,
        }

    if method == "GET" and route == "/api/consensus_radar":
        st = Store(db_path, readonly=True)
        try:
            radar = compute_consensus_revision_radar(st)
        finally:
            st.db.close()
        return 200, {"ok": True, "radar": radar}

    if method == "POST" and route == "/api/backtest":
        try:
            req = json.loads(body_bytes.decode("utf-8") or "{}") if body_bytes else {}
        except ValueError as e:
            return 400, {"ok": False, "error": f"JSON 格式錯誤：{e}"}
        if not isinstance(req, dict):
            return 400, {"ok": False, "error": "請求內容須為 JSON 物件"}
        want_html = bool(req.pop("include_html", False))
        st = Store(db_path, readonly=True)
        try:
            res = run_backtest(st, req, trial_ledger=trial_ledger_path)
            if want_html:
                res["standalone_html"] = render_backtest_html(res)
        except Exception as e:
            return 400, {"ok": False, "error": str(e)}
        finally:
            st.db.close()
        return 200, {"ok": True, "result": res}

    if method == "GET" and route == "/api/contract_canary":
        return 200, {"ok": True, "canary": run_offline_canary()}

    if method == "POST" and route == "/api/trade_review":
        try:
            req = json.loads(body_bytes.decode("utf-8") or "{}") if body_bytes else {}
        except ValueError as e:
            return 400, {"ok": False, "error": f"JSON 格式錯誤：{e}"}
        if not isinstance(req, dict):
            return 400, {"ok": False, "error": "請求內容須為 JSON 物件"}
        if isinstance(req.get("verify_claim"), dict):
            c_req = req["verify_claim"]
            try:
                claim_res = verify_kol_claim(
                    claimed_win_rate=c_req.get("claimed_win_rate"),
                    claimed_trades=c_req.get("claimed_trades"),
                    claimed_winning_months=c_req.get("claimed_winning_months"),
                    total_months=c_req.get("total_months"),
                    claimed_monthly_return=c_req.get("claimed_monthly_return"),
                    payoff_ratio=c_req.get("payoff_ratio"),
                    n_candidates_pool=c_req.get("n_candidates_pool", 1000),
                    null_win_prob=c_req.get("null_win_prob", 0.5),
                )
            except Exception as e:
                return 400, {"ok": False, "error": str(e)}
            return 200, {"ok": True, "claim_verification": claim_res}
        csv_text = str(req.get("csv_text") or "")
        if not csv_text.strip():
            return 400, {"ok": False, "error": "csv_text 不可為空"}
        st = Store(db_path, readonly=True)
        try:
            recs, st_csv = parse_broker_csv_with_stats(csv_text)
            review = analyze_trade_records(
                recs,
                store=st,
                ledger_path=ledger_path,
                rejected_rows=st_csv["rejected_rows"],
                duplicate_rows=st_csv["duplicate_rows"],
            )
        except Exception as e:
            return 400, {"ok": False, "error": str(e)}
        finally:
            st.db.close()
        return 200, {"ok": True, "review": review}

    if method == "GET" and route == "/api/macro_shock":
        driver_id = (qparams.get("driver_id") or [""])[0].strip()
        direction = (qparams.get("direction") or ["positive"])[0].strip() or "positive"
        if not driver_id:
            return 200, {"ok": True, "drivers": load_global_drivers()}
        try:
            shock = simulate_driver_shock(driver_id, direction=direction)
        except Exception as e:
            return 400, {"ok": False, "error": str(e)}
        return 200, {"ok": True, "shock": shock}

    if method == "GET" and route == "/api/catalysts":
        code_q = (qparams.get("code") or [""])[0].strip() or None
        try:
            days_q = int((qparams.get("horizon_days") or qparams.get("days_ahead") or ["120"])[0])
        except ValueError:
            days_q = 120
        items = get_upcoming_catalysts(code=code_q, horizon_days=days_q, path=cat_path)
        return 200, {"ok": True, "catalysts": items}

    if method == "POST" and route == "/api/catalysts":
        try:
            req = json.loads(body_bytes.decode("utf-8") or "{}") if body_bytes else {}
        except ValueError as e:
            return 400, {"ok": False, "error": f"JSON 格式錯誤：{e}"}
        if not isinstance(req, dict):
            return 400, {"ok": False, "error": "請求內容須為 JSON 物件"}
        codes_raw = req.get("codes")
        if not codes_raw and req.get("code"):
            codes_raw = [str(req.get("code")).strip()]
        codes_v = [str(x).strip() for x in (codes_raw or []) if str(x).strip()]
        title_v = str(req.get("title") or "").strip()
        date_v = str(req.get("date") or req.get("event_date") or "").strip()
        verify_v = str(req.get("verify_metric") or "").strip()
        if not codes_v or not title_v or not date_v:
            return 400, {"ok": False, "error": "缺少必填欄位：codes(或 code) / title / date"}
        try:
            item = add_catalyst(
                date=date_v,
                title=title_v,
                codes=codes_v,
                verify_metric=verify_v or "法說與財報關鍵數字驗證",
                source=str(req.get("source") or "api"),
                path=cat_path,
            )
        except Exception as e:
            return 400, {"ok": False, "error": str(e)}
        return 200, {"ok": True, "catalyst": item}

    if method == "POST" and route == "/api/guidance_check":
        try:
            req = json.loads(body_bytes.decode("utf-8") or "{}") if body_bytes else {}
        except ValueError as e:
            return 400, {"ok": False, "error": f"JSON 格式錯誤：{e}"}
        if not isinstance(req, dict):
            return 400, {"ok": False, "error": "請求內容須為 JSON 物件"}
        code_v = str(req.get("code") or "").strip()
        period_v = str(req.get("period") or req.get("quarter") or "").strip()
        metric_v = str(req.get("metric") or "").strip()
        verdict_v = str(req.get("verdict") or req.get("outcome") or "").strip()
        if not code_v or not period_v or not metric_v or not verdict_v:
            return 400, {"ok": False, "error": "缺少必填欄位：code / period / metric / verdict"}
        try:
            rec = record_guidance_check(
                code=code_v,
                period=period_v,
                metric=metric_v,
                guided=str(req.get("guided") or ""),
                actual=str(req.get("actual") or ""),
                verdict=verdict_v,
                note=str(req.get("note") or ""),
                path=cat_path,
            )
            cred = get_management_credibility(code_v, path=cat_path)
        except Exception as e:
            return 400, {"ok": False, "error": str(e)}
        return 200, {"ok": True, "record": rec, "credibility": cred}

    if method == "GET" and route.startswith("/api/global_forecast/"):
        code_v = route.split("/api/global_forecast/", 1)[1].strip()
        if not _SAFE_CODE_RE.fullmatch(code_v):
            return 400, {"ok": False, "error": f"無效股票代號格式：{code_v!r}"}
        use_cal = (qparams.get("calibrated") or ["0"])[0].strip() in ("1", "true", "yes")
        from .global_forecast import (
            backtest_global_forecast_walkforward,
            load_calibration_params,
            synthesize_global_forecast,
        )
        st = Store(db_path, readonly=True)
        try:
            cal_params = None
            if use_cal:
                cal_path = Path(cat_path).parent / "forecast_calibration.json"
                cal_params = load_calibration_params(cal_path)
                if cal_params is None:
                    bt_cal = backtest_global_forecast_walkforward(st, limit=120, mode="auto", target="op_inc")
                    cal_params = bt_cal.get("recommended_calibration") if isinstance(bt_cal, dict) else None
            card_data = build_card(code_v, st, m=market_metrics(st, code_v), allow_ua=False)
            from .global_signals import load_global_signals_snapshot
            from .apac_eu_supply_chain import load_apac_eu_hard_data_snapshot
            from .global_liquidity_energy import load_global_liquidity_energy_snapshot
            from .regime_falsification_engine import load_v15_monetary_microstructure_bundle
            _ddir = Path(cat_path).parent
            _v15_b = load_v15_monetary_microstructure_bundle(data_dir=_ddir, store=st)
            fc = synthesize_global_forecast(
                card_data,
                store=st,
                catalyst_path=cat_path,
                calibration=cal_params,
                global_signals=load_global_signals_snapshot(_ddir / "global_signals_snapshot.json"),
                hard_data=load_apac_eu_hard_data_snapshot(_ddir / "apac_eu_hard_data_snapshot.json"),
                liquidity_energy=load_global_liquidity_energy_snapshot(_ddir / "global_liquidity_energy_snapshot.json"),
                monetary_microstructure_v15=_v15_b.get("snapshots"),
            )
        except Exception as e:
            return 400, {"ok": False, "error": f"全球情境預測計算失敗：{e}"}
        finally:
            st.db.close()
        return 200, fc

    if method == "POST" and route == "/api/sync_all_free_macro":
        _ddir = Path(cat_path).parent
        summary: dict[str, Any] = {}
        try:
            from .global_signals import sync_global_signals
            s12 = sync_global_signals(out_path=_ddir / "global_signals_snapshot.json")
            summary["v12_global_signals"] = bool(s12)
        except Exception as e:
            summary["v12_global_signals"] = f"error: {e}"
        try:
            from .apac_eu_supply_chain import sync_apac_eu_hard_data
            s13 = sync_apac_eu_hard_data(out_path=_ddir / "apac_eu_hard_data_snapshot.json")
            summary["v13_apac_eu_hard_data"] = bool(s13)
        except Exception as e:
            summary["v13_apac_eu_hard_data"] = f"error: {e}"
        try:
            from .global_liquidity_energy import sync_global_liquidity_energy
            s14 = sync_global_liquidity_energy(out_path=_ddir / "global_liquidity_energy_snapshot.json")
            summary["v14_liquidity_energy"] = bool(s14)
        except Exception as e:
            summary["v14_liquidity_energy"] = f"error: {e}"
        try:
            from .regime_falsification_engine import sync_v15_monetary_microstructure_bundle
            st_sync = Store(db_path, readonly=True)
            try:
                s15 = sync_v15_monetary_microstructure_bundle(data_dir=_ddir, store=st_sync)
            finally:
                st_sync.db.close()
            summary["v15_monetary_plumbing"] = bool(s15)
            summary["v15_freshness"] = ((s15 or {}).get("pillar_9") or {}).get("freshness")
        except Exception as e:
            summary["v15_monetary_plumbing"] = f"error: {e}"
        return 200, {"ok": True, "synced": summary}

    if method == "GET" and route == "/api/executive_radar":
        from .executive_brief import scan_market_executive_radar
        import math as _math
        def _qf(k: str, d: float) -> float:
            try:
                v = float((qparams.get(k) or [d])[0])
                return v if _math.isfinite(v) else d
            except Exception:
                return d
        ex_plg = str((qparams.get("exclude_high_pledge") or ["1"])[0]).strip().lower() not in ("0", "false", "no")
        lim = max(1, min(100, int(_qf("limit", 25))))
        if not Path(db_path).exists():
            return 503, {"ok": False, "error": "本機 market.db 尚未建立"}
        st = Store(db_path, readonly=True)
        try:
            res = scan_market_executive_radar(
                st,
                min_score=_qf("min_score", 70.0),
                max_pe=_qf("max_pe", 18.0),
                min_yield=_qf("min_yield", 3.0),
                exclude_high_pledge=ex_plg,
                limit=lim,
            )
        finally:
            st.db.close()
        return 200, res

    if method == "GET" and route.startswith("/api/executive_brief/"):
        code_v = route.split("/api/executive_brief/", 1)[1].strip()
        if not _SAFE_CODE_RE.fullmatch(code_v):
            return 400, {"ok": False, "error": f"無效股票代號格式：{code_v!r}"}
        qs_cal = "?calibrated=1" if (qparams.get("calibrated") or ["0"])[0].strip() in ("1", "true", "yes") else ""
        st_code, fc_body = dispatch_api_request(
            "GET",
            f"/api/global_forecast/{code_v}{qs_cal}",
            db_path=db_path, catalyst_path=cat_path,
        )
        if st_code != 200 or not isinstance(fc_body, dict):
            return st_code, fc_body
        eb = fc_body.get("executive_brief")
        if not isinstance(eb, dict):
            return 500, {"ok": False, "error": "無法產生白話決策簡報"}
        return 200, {"ok": True, **eb}

    if method == "GET" and route == "/api/brier_scorecard":
        from .global_forecast import classify_global_macro_regime, compute_brier_calibration_report
        fc_path = Path(cat_path).parent / "forecast_ledger.json"
        return 200, {
            "ok": True,
            "brier": compute_brier_calibration_report(path=fc_path),
            "macro_regime": classify_global_macro_regime(),
        }

    if method == "POST" and route == "/api/forecast_log":
        try:
            req = json.loads(body_bytes.decode("utf-8") or "{}") if body_bytes else {}
        except ValueError as e:
            return 400, {"ok": False, "error": f"JSON 格式錯誤：{e}"}
        if not isinstance(req, dict):
            return 400, {"ok": False, "error": "請求內容須為 JSON 物件"}
        c_v = str(req.get("code") or "").strip()
        q_v = str(req.get("question") or "").strip()
        rb_v = str(req.get("resolve_by") or "").strip()
        if not c_v or not q_v or not rb_v or req.get("prob_yes") is None:
            return 400, {"ok": False, "error": "缺少必填欄位：code / question / prob_yes / resolve_by"}
        from .global_forecast import record_forecast_prediction
        fc_path = Path(cat_path).parent / "forecast_ledger.json"
        rec = record_forecast_prediction(
            code=c_v,
            question=q_v,
            prob_yes=float(req["prob_yes"]),
            resolve_by=rb_v,
            metric=str(req.get("metric") or "custom"),
            threshold=float(req["threshold"]) if req.get("threshold") is not None else None,
            regime_id=str(req.get("regime_id") or ""),
            rationale=str(req.get("rationale") or ""),
            path=fc_path,
        )
        return 200, {"ok": True, "prediction": rec}

    if method == "GET" and route == "/api/forecast_backtest":
        from .global_forecast import backtest_global_forecast_walkforward
        raw_codes = (qparams.get("codes") or [""])[0].strip()
        codes_v = [c.strip() for c in raw_codes.split(",") if _SAFE_CODE_RE.fullmatch(c.strip())] if raw_codes else None
        try:
            lim_v = max(10, min(300, int((qparams.get("limit") or ["80"])[0])))
        except ValueError:
            lim_v = 80
        try:
            temp_v = max(0.1, min(3.0, float((qparams.get("temperature") or ["1.0"])[0])))
        except ValueError:
            temp_v = 1.0
        st = Store(db_path, readonly=True)
        mode_v = (qparams.get("mode") or ["auto"])[0].strip().lower()
        target_v = (qparams.get("target") or ["op_inc"])[0].strip().lower()
        try:
            res = backtest_global_forecast_walkforward(
                st, codes=codes_v, limit=lim_v, temperature=temp_v, mode=mode_v, target=target_v
            )
        except Exception as e:
            return 400, {"ok": False, "error": f"歷史校準回測失敗：{e}"}
        finally:
            st.db.close()
        return 200, res

    if method == "GET" and route.startswith("/api/macro_stress/"):
        code_v = route.split("/api/macro_stress/", 1)[1].strip()
        if not _SAFE_CODE_RE.fullmatch(code_v):
            return 400, {"ok": False, "error": f"無效股票代號格式：{code_v!r}"}
        from .global_forecast import simulate_macro_stress_matrix
        st = Store(db_path, readonly=True)
        try:
            card_data = build_card(code_v, st, m=market_metrics(st, code_v), allow_ua=False)
            res = simulate_macro_stress_matrix(card_data, store=st, catalyst_path=cat_path)
        except Exception as e:
            return 400, {"ok": False, "error": f"五態總經壓力測試失敗：{e}"}
        finally:
            st.db.close()
        return 200, res

    if method == "POST" and route == "/api/portfolio_global_forecast":
        try:
            req = json.loads(body_bytes.decode("utf-8") or "{}") if body_bytes else {}
        except ValueError as e:
            return 400, {"ok": False, "error": f"JSON 格式錯誤：{e}"}
        holdings_v = req.get("holdings") if isinstance(req, dict) else None
        if not isinstance(holdings_v, list) or not holdings_v:
            return 400, {"ok": False, "error": "缺少必填欄位 holdings（陣列）"}
        use_cal = bool(req.get("calibrated", True))
        from .global_forecast import (
            backtest_global_forecast_walkforward,
            synthesize_portfolio_global_forecast,
        )
        st = Store(db_path, readonly=True)
        try:
            cal_p = None
            if use_cal:
                bt_c = backtest_global_forecast_walkforward(st, limit=120, mode="auto", target="op_inc")
                cal_p = bt_c.get("recommended_calibration") if isinstance(bt_c, dict) else None
            res = synthesize_portfolio_global_forecast(
                holdings_v, store=st, catalyst_path=cat_path, calibration=cal_p
            )
        except Exception as e:
            return 400, {"ok": False, "error": f"投資組合全球風險評估失敗：{e}"}
        finally:
            st.db.close()
        return 200, res

    if method == "GET" and route == "/api/global_scanner":
        from .global_forecast import scan_global_asymmetry_universe
        try:
            lim_v = max(10, min(60, int((qparams.get("limit") or ["30"])[0])))
        except ValueError:
            lim_v = 30
        use_cal = (qparams.get("calibrated") or ["1"])[0].strip() in ("1", "true", "yes")
        st = Store(db_path, readonly=True)
        try:
            res = scan_global_asymmetry_universe(st, limit=lim_v, calibrated=use_cal, catalyst_path=cat_path)
        except Exception as e:
            return 400, {"ok": False, "error": f"全市場不對稱掃描失敗：{e}"}
        finally:
            st.db.close()
        return 200, res

    if method == "POST" and route == "/api/forecast_auto_resolve":
        from .global_forecast import auto_resolve_forecast_ledger
        fc_path = Path(cat_path).parent / "forecast_ledger.json"
        st = Store(db_path, readonly=True)
        try:
            res = auto_resolve_forecast_ledger(st, path=fc_path)
        finally:
            st.db.close()
        return 200, res

    if method == "GET" and route == "/api/global_signals":
        from .global_forecast import classify_global_macro_regime
        from .global_signals import load_global_signals_snapshot, score_global_signals_pillar
        sig_path = Path(cat_path).parent / "global_signals_snapshot.json"
        snap = load_global_signals_snapshot(sig_path)
        reg = classify_global_macro_regime()
        p7 = score_global_signals_pillar(snap, reg.get("signals"))
        return 200, {
            "ok": True,
            "schema_version": "u6_global_signals_v12",
            "signals": snap,
            "pillar_7": p7,
            "macro_vix_term_ratio": (reg.get("signals") or {}).get("vix_term_ratio"),
        }

    if method == "POST" and route == "/api/global_signals_sync":
        from .global_forecast import classify_global_macro_regime
        from .global_signals import score_global_signals_pillar, sync_global_signals
        sig_path = Path(cat_path).parent / "global_signals_snapshot.json"
        snap = sync_global_signals(out_path=sig_path)
        reg = classify_global_macro_regime()
        p7 = score_global_signals_pillar(snap, reg.get("signals"))
        return 200, {
            "ok": True,
            "schema_version": "u6_global_signals_v12",
            "signals": snap,
            "pillar_7": p7,
        }

    if method == "GET" and route == "/api/forecast_cpcv":
        from .global_forecast import run_cpcv_validation
        raw_codes = (qparams.get("codes") or [""])[0].strip()
        codes_v = [c.strip() for c in raw_codes.split(",") if _SAFE_CODE_RE.fullmatch(c.strip())] if raw_codes else None
        try:
            lim_v = max(20, min(300, int((qparams.get("limit") or ["120"])[0])))
        except ValueError:
            lim_v = 120
        try:
            ng_v = max(4, min(8, int((qparams.get("n_groups") or ["6"])[0])))
        except ValueError:
            ng_v = 6
        try:
            kt_v = max(1, min(ng_v - 2, int((qparams.get("k_test") or ["2"])[0])))
        except ValueError:
            kt_v = 2
        mode_v = (qparams.get("mode") or ["auto"])[0].strip().lower()
        target_v = (qparams.get("target") or ["op_inc"])[0].strip().lower()
        st = Store(db_path, readonly=True)
        try:
            res = run_cpcv_validation(
                st, codes=codes_v, limit=lim_v, n_groups=ng_v, k_test=kt_v, mode=mode_v, target=target_v
            )
        except Exception as e:
            return 400, {"ok": False, "error": f"CPCV 過擬合與 ACI 校準審計失敗：{e}"}
        finally:
            st.db.close()
        return 200, res

    if method == "GET" and route == "/api/supply_chain_hard_data":
        from .apac_eu_supply_chain import load_apac_eu_hard_data_snapshot, score_supply_chain_hard_data
        hd_path = Path(cat_path).parent / "apac_eu_hard_data_snapshot.json"
        snap = load_apac_eu_hard_data_snapshot(hd_path)
        p8 = score_supply_chain_hard_data(snap, business_model_id="moat_heavy_capex", is_tech_supply_chain=True)
        return 200, {
            "ok": True,
            "schema_version": "u6_apac_eu_hard_data_v13",
            "hard_data": snap,
            "pillar_8_tech_benchmark": p8,
        }

    if method == "POST" and route == "/api/supply_chain_hard_data_sync":
        from .apac_eu_supply_chain import score_supply_chain_hard_data, sync_apac_eu_hard_data
        hd_path = Path(cat_path).parent / "apac_eu_hard_data_snapshot.json"
        snap = sync_apac_eu_hard_data(out_path=hd_path)
        p8 = score_supply_chain_hard_data(snap, business_model_id="moat_heavy_capex", is_tech_supply_chain=True)
        return 200, {
            "ok": True,
            "schema_version": "u6_apac_eu_hard_data_v13",
            "hard_data": snap,
            "pillar_8_tech_benchmark": p8,
        }

    if method == "POST" and route == "/api/openfigi_map":
        try:
            req = json.loads(body_bytes.decode("utf-8") or "{}") if body_bytes else {}
        except ValueError as e:
            return 400, {"ok": False, "error": f"JSON 格式錯誤：{e}"}
        jobs_v = req.get("jobs") if isinstance(req, dict) else None
        if not isinstance(jobs_v, list) or not jobs_v:
            return 400, {"ok": False, "error": "缺少必填欄位 jobs（陣列）"}
        from .apac_eu_supply_chain import map_identifiers_openfigi
        return 200, map_identifiers_openfigi(jobs_v[:20])

    if method == "GET" and route == "/api/global_liquidity_energy":
        from .global_liquidity_energy import (
            load_global_liquidity_energy_snapshot,
            score_liquidity_energy_panel,
        )
        le_path = Path(cat_path).parent / "global_liquidity_energy_snapshot.json"
        snap = load_global_liquidity_energy_snapshot(le_path)
        return 200, {
            "ok": True,
            "schema_version": "u6_global_liquidity_energy_v14",
            "panel": snap,
            "assessment": score_liquidity_energy_panel(snap),
        }

    if method == "POST" and route == "/api/global_liquidity_energy_sync":
        from .global_liquidity_energy import (
            score_liquidity_energy_panel,
            sync_global_liquidity_energy,
        )
        le_path = Path(cat_path).parent / "global_liquidity_energy_snapshot.json"
        snap = sync_global_liquidity_energy(out_path=le_path)
        return 200, {
            "ok": True,
            "schema_version": "u6_global_liquidity_energy_v14",
            "panel": snap,
            "assessment": score_liquidity_energy_panel(snap),
        }

    if method == "GET" and route == "/api/monetary_plumbing_v15":
        from .regime_falsification_engine import load_v15_monetary_microstructure_bundle
        st_v15 = Store(db_path, readonly=True) if Path(db_path).exists() else None
        try:
            bundle = load_v15_monetary_microstructure_bundle(data_dir=Path(cat_path).parent, store=st_v15)
        finally:
            if st_v15 is not None:
                st_v15.db.close()
        return 200, {"ok": True, **bundle}

    if method == "POST" and route == "/api/monetary_plumbing_v15_sync":
        from .regime_falsification_engine import sync_v15_monetary_microstructure_bundle
        st_v15 = Store(db_path, readonly=True) if Path(db_path).exists() else None
        try:
            bundle = sync_v15_monetary_microstructure_bundle(data_dir=Path(cat_path).parent, store=st_v15)
        finally:
            if st_v15 is not None:
                st_v15.db.close()
        return 200, {"ok": True, **bundle}

    if method == "GET" and route == "/api/dealer_microstructure":
        from .dealer_microstructure_engine import score_dealer_microstructure
        gex_p = Path(cat_path).parent / "txo_gex_latest.json"
        if not gex_p.exists() and (Path(cat_path).parent / "txo_gex_snapshot.json").exists():
            gex_p = Path(cat_path).parent / "txo_gex_snapshot.json"
        return 200, {"ok": True, **score_dealer_microstructure(txo_gex_path=gex_p)}

    if method == "GET" and route == "/api/regime_falsification":
        from .regime_falsification_engine import load_v15_monetary_microstructure_bundle
        bundle = load_v15_monetary_microstructure_bundle(data_dir=Path(cat_path).parent)
        return 200, {"ok": True, "pillar_9": bundle["pillar_9"]}

    if method == "GET" and route.startswith("/api/tsfm_baseline/"):
        code_v = route.split("/api/tsfm_baseline/", 1)[1].strip()
        if not _SAFE_CODE_RE.fullmatch(code_v):
            return 400, {"ok": False, "error": f"無效股票代號格式：{code_v!r}"}
        from .global_forecast import compute_stock_tsfm_baseline
        st = Store(db_path, readonly=True)
        try:
            res = compute_stock_tsfm_baseline(code_v, st)
        finally:
            st.db.close()
        return 200, res

    if method == "POST" and route == "/api/macro_sync":
        from .global_forecast import (
            detect_macro_regime_transition,
            load_global_macro_snapshot,
            sync_global_macro_fred,
        )
        m_path = Path(cat_path).parent / "global_macro_snapshot.json"
        prev_s = load_global_macro_snapshot(m_path) if m_path.exists() else None
        cur_s = sync_global_macro_fred(out_path=m_path)
        return 200, detect_macro_regime_transition(prev_s, cur_s)

    if method == "GET" and route == "/api/global_bellwethers":
        from .catalyst_engine import list_global_bellwethers
        reg = (qparams.get("region") or [""])[0].strip() or None
        items = list_global_bellwethers(region=reg)
        return 200, {"ok": True, "count": len(items), "bellwethers": items}

    if method == "POST" and route == "/api/bellwether_spillover":
        try:
            req = json.loads(body_bytes.decode("utf-8") or "{}") if body_bytes else {}
        except ValueError as e:
            return 400, {"ok": False, "error": f"JSON 格式錯誤：{e}"}
        if not isinstance(req, dict):
            return 400, {"ok": False, "error": "請求內容須為 JSON 物件"}
        tk_v = str(req.get("ticker") or "").strip()
        txt_v = str(req.get("text") or "").strip()
        if not tk_v or not txt_v:
            return 400, {"ok": False, "error": "缺少必填欄位：ticker / text"}
        from .catalyst_engine import analyze_global_bellwether_transcript
        res = analyze_global_bellwether_transcript(
            tk_v,
            txt_v,
            catalyst_path=cat_path,
            auto_log_catalyst=bool(req.get("auto_log_catalyst", False)),
        )
        return (200 if res.get("ok") else 400), res

    if method == "GET" and route == "/api/u6_daily_audit":
        from .update import run_u6_daily_audit

        raw_codes = (qparams.get("codes") or [""])[0].strip()
        refresh_flag = (qparams.get("refresh") or ["0"])[0].strip().lower() in ("1", "true", "yes")
        snap_path = Path(db_path).parent / "u6_daily_audit.json"

        # 若未指定代號且未強制重掃，優先回傳盤後已產出之 u6_daily_audit.json 快照
        if not raw_codes and not refresh_flag and snap_path.exists():
            try:
                snap = json.loads(snap_path.read_text(encoding="utf-8"))
                if isinstance(snap, dict):
                    return 200, {"ok": True, "source": "cached_snapshot", "snapshot": snap}
            except Exception:
                pass

        scan_codes: list[str] = []
        if raw_codes:
            scan_codes = [
                c.strip() for c in raw_codes.split(",")
                if c.strip() and _SAFE_CODE_RE.fullmatch(c.strip())
            ][:80]
        else:
            try:
                from .portfolio import load_optional, resolve_codes, universe
                with_h, _ = load_optional()
                if with_h:
                    st_n = Store(db_path, readonly=True)
                    try:
                        nm_map = st_n.names()
                    finally:
                        st_n.db.close()
                    resolve_codes(with_h, nm_map)
                    scan_codes = sorted({h.code for h in universe(nm_map) if h.code})[:80]
            except Exception:
                scan_codes = []

        st = Store(db_path, readonly=True)
        try:
            snap = run_u6_daily_audit(st, scan_codes, catalyst_path=cat_path, out_path=None)
        finally:
            st.db.close()
        src_tag = "live_custom_codes" if raw_codes else ("live_holdings" if scan_codes else "live_empty_watchlist")
        return 200, {"ok": True, "source": src_tag, "snapshot": snap}

    if method == "GET" and route.startswith("/api/credibility/"):
        code_v = route.split("/api/credibility/", 1)[1].strip()
        if not _SAFE_CODE_RE.fullmatch(code_v):
            return 400, {"ok": False, "error": f"無效股票代號格式：{code_v!r}"}
        from .catalyst_engine import detect_equity_dilution
        try:
            from uanalyze_transcript_analyzer import backtest_management_credibility
        except ImportError:
            import sys as _sys
            _mcp_root = str(Path(__file__).resolve().parent.parent)
            if _mcp_root not in _sys.path:
                _sys.path.insert(0, _mcp_root)
            from uanalyze_transcript_analyzer import backtest_management_credibility
        st = Store(db_path, readonly=True)
        try:
            cred_bt = backtest_management_credibility(st, code_v, catalyst_path=cat_path)
            dil = detect_equity_dilution(st, code_v, catalyst_path=cat_path)
        finally:
            st.db.close()
        return 200, {"ok": True, "code": code_v, "credibility_backtest": cred_bt, "dilution_risk": dil}

    if method == "POST" and route == "/api/fundraising_parse":
        try:
            req = json.loads(body_bytes.decode("utf-8") or "{}") if body_bytes else {}
        except ValueError as e:
            return 400, {"ok": False, "error": f"JSON 格式錯誤：{e}"}
        if not isinstance(req, dict) or not str(req.get("text") or "").strip():
            return 400, {"ok": False, "error": "缺少必填欄位：text（籌資或 CB 公告內容）"}
        from .catalyst_engine import detect_equity_dilution, parse_fundraising_announcement
        code_v = str(req.get("code") or "").strip()
        out_shares = req.get("outstanding_shares")
        if out_shares is None and code_v and _SAFE_CODE_RE.fullmatch(code_v):
            st = Store(db_path, readonly=True)
            try:
                dil_ctx = detect_equity_dilution(st, code_v, catalyst_path=cat_path)
                out_shares = dil_ctx.get("outstanding_shares")
            finally:
                st.db.close()
        parsed = parse_fundraising_announcement(
            str(req.get("text") or ""),
            outstanding_shares=float(out_shares) if out_shares else None,
        )
        return 200, {"ok": True, "code": code_v or None, "outstanding_shares": out_shares, "parsed": parsed}

    if method == "POST" and route == "/api/portfolio_xray":
        try:
            req = json.loads(body_bytes.decode("utf-8") or "{}") if body_bytes else {}
        except ValueError as e:
            return 400, {"ok": False, "error": f"JSON 格式錯誤：{e}"}
        raw_h = req.get("holdings_weights") if isinstance(req, dict) else None
        if raw_h is None and isinstance(req, dict):
            raw_h = req.get("holdings")
        weights_map: dict[str, float] = {}
        if isinstance(raw_h, dict):
            for k, v in raw_h.items():
                weights_map[str(k).strip()] = float(v)
        elif isinstance(raw_h, list):
            for row in raw_h:
                if isinstance(row, dict) and row.get("code"):
                    w = row.get("weight_pct") if row.get("weight_pct") is not None else row.get("weight", 0)
                    weights_map[str(row["code"]).strip()] = float(w)
        if not weights_map:
            return 400, {"ok": False, "error": "holdings_weights（或 holdings）須為非空部位權重"}
        try:
            thresh = float(req.get("concentration_threshold_pct", 45.0))
            xray = analyze_portfolio_driver_exposure(
                weights_map,
                business_models=req.get("business_models"),
                concentration_threshold_pct=thresh,
            )
        except Exception as e:
            return 400, {"ok": False, "error": str(e)}
        return 200, {"ok": True, "xray": xray}

    return 404, {"ok": False, "error": f"未知 API 路徑：{route}"}


def make_handler(
    db_path: Path = DEFAULT_DB,
    dash_dir: Path = OUT_DIR,
    ledger_path: Path = DEFAULT_LEDGER_PATH,
    trial_ledger_path: Path | None = None,
):
    trial_path = trial_ledger_path if trial_ledger_path is not None else default_ledger_path()

    class WorkbenchHandler(http.server.BaseHTTPRequestHandler):
        timeout = REQUEST_TIMEOUT_S

        def log_message(self, fmt: str, *args: Any) -> None:
            # 保持終端安靜清晰，僅輸出錯誤或啟動資訊
            return

        def _send_json(self, status: int, obj: dict[str, Any]) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(raw)

        def _check_security(self, is_post: bool = False) -> bool:
            if not _is_trusted_host(self.headers.get("Host")):
                self._send_json(403, {"ok": False, "error": "Forbidden Host header"})
                return False
            if is_post:
                if not _is_trusted_origin(self.headers.get("Origin"), self.headers.get("Host")):
                    self._send_json(403, {"ok": False, "error": "Forbidden Origin header"})
                    return False
                if not _is_json_content_type(self.headers.get("Content-Type")):
                    self._send_json(415, {"ok": False, "error": "Content-Type must be application/json"})
                    return False
            return True

        def do_GET(self) -> None:  # noqa: N802
            if not self._check_security(is_post=False):
                return
            parsed = urllib.parse.urlsplit(self.path)
            p = parsed.path
            if p.startswith("/api/"):
                status, payload = dispatch_api_request(
                "GET", self.path, db_path=db_path, ledger_path=ledger_path, trial_ledger_path=trial_path,
            )
                self._send_json(status, payload)
                return

            page_name = "research.html" if p in ("/", "", "/research.html") else p.lstrip("/")
            if page_name in _SAFE_HTML_PAGES or re.fullmatch(r"chart_[0-9A-Za-z]{4,6}\.html", page_name):
                target = Path(dash_dir) / page_name
                if target.exists() and target.is_file():
                    raw = target.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(raw)))
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.send_header("X-Frame-Options", "DENY")
                    self.send_header("Content-Security-Policy", HTML_CSP)
                    self.send_header("Referrer-Policy", "no-referrer")
                    self.end_headers()
                    self.wfile.write(raw)
                    return
            self._send_json(404, {"ok": False, "error": "Page not found"})

        def do_POST(self) -> None:  # noqa: N802
            if not self._check_security(is_post=True):
                return
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                length = 0
            if length < 0 or length > MAX_POST_BYTES:
                self._send_json(413, {"ok": False, "error": "Payload too large"})
                return
            body = self.rfile.read(length) if length > 0 else b""
            status, payload = dispatch_api_request(
                "POST", self.path, body, db_path=db_path, ledger_path=ledger_path, trial_ledger_path=trial_path,
            )
            self._send_json(status, payload)

    return WorkbenchHandler


def _find_free_port(preferred: int = 8765) -> int:
    for p in range(preferred, preferred + 25):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex(("127.0.0.1", p)) != 0:
                return p
    return preferred


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="啟動 UAnalyze 6.0 本機零終端機互動工作檯伺服器（僅綁 127.0.0.1）")
    ap.add_argument("--port", type=int, default=8765, help="本機監聽埠號（預設 8765）")
    ap.add_argument("--no-browser", action="store_true", help="啟動後不自動開啟瀏覽器")
    ap.add_argument("--rebuild", action="store_true", help="啟動前先以最新資料庫離線重建 research.html")
    args = ap.parse_args(argv)

    target_html = OUT_DIR / "research.html"
    needs_rebuild = args.rebuild or not target_html.exists()
    if not needs_rebuild:
        try:
            head_chk = target_html.read_text(encoding="utf-8", errors="ignore")
            if '"version":"6.0.0"' not in head_chk and '"version": "6.0.0"' not in head_chk:
                needs_rebuild = True
        except OSError:
            needs_rebuild = True
    if needs_rebuild:
        st = Store(DEFAULT_DB, readonly=True)
        try:
            build_research_workbench(st, out_dir=OUT_DIR)
        finally:
            st.db.close()

    port = _find_free_port(args.port)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), make_handler())
    url = f"http://127.0.0.1:{port}/research.html"
    print("============================================================")
    print(" UAnalyze 6.0 本機即時工作檯已啟動（純本機迴路 127.0.0.1）")
    print(f" 網址：{url}")
    print(" 支援：全市場 2,000+ 檔即時 7 圖隨查、13 年自訂回測、對帳單 CSV 覆盤")
    print(" 按 Ctrl+C 或直接關閉此視窗即可停止服務。")
    print("============================================================")
    if not args.no_browser:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止本機工作檯服務。")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
