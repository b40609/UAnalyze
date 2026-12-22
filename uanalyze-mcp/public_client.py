"""PublicClient：跟 UAnalyzeClient 同樣的方法名稱與回傳格式，但資料全部來自公開資料層。

選股掃描器、同業比較、決策評分卡透過 make_client() 取得 client：
- UANALYZE_REMOTE_ENABLED 未開（預設）→ PublicClient
- 有開 → UAnalyzeClient（需先取得優分析授權）

定義（和優分析可能不同，待 Ryan 手動核對後調整）：
- 存銷比 = 期末存貨 ÷ 單季營業收入
- 存貨週轉天數 = 平均存貨 ÷ 單季營業成本 × 91
- ROE（近四季）= 近四季歸屬母公司淨利 ÷ 期末歸屬母公司權益 × 100
- 合約負債佔季營收 = 期末合約負債（流動＋非流動）÷ 單季營業收入 × 100
- 自由現金流（近四季）= 營業活動淨現金流 + 取得不動產、廠房及設備；每股值用 母公司淨利 ÷ EPS 當股數
公開資料沒有：法人預估共識、本業 EPS 調整、ROIC、河流圖歷史分位。
"""
from __future__ import annotations

import json
import math
import statistics

from public_data import PublicData, PublicDataError, TWSE_OPENAPI, TPEX_OPENAPI, _normalize_row, to_number

NO_CONSENSUS = "公開資料沒有法人預估共識（優分析的法人預估屬付費資料）"


def make_client():
    from uanalyze_client import uanalyze_remote_enabled, UAnalyzeClient
    return UAnalyzeClient() if uanalyze_remote_enabled() else PublicClient()


def _is_finite_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _pct(a, b, nd=2):
    if not (_is_finite_num(a) and _is_finite_num(b)) or b == 0:
        return None
    res = a / b * 100
    return round(res, nd) if math.isfinite(res) else None


class PublicClient:
    data_source = "public"

    def __init__(self, pd: PublicData | None = None, quarters: int = 5):
        self.pd = pd or PublicData()
        self.n_quarters = quarters
        self._q_cache: dict[str, list] = {}

    # ── 內部 ──
    def _quarters(self, code: str) -> list[dict]:
        if code not in self._q_cache:
            self._q_cache[code] = self.pd.quarters(code, self.n_quarters)
        return self._q_cache[code]

    def _name(self, code: str) -> str:
        try:
            mkt = self.pd.market_of(code)
            rows, _ = self.pd._openapi(mkt, "t187ap05")
            r = next((x for x in rows if x.get("公司代號") == code), {})
            return r.get("公司名稱", code)
        except PublicDataError:
            return code

    def _fcf(self, code: str) -> dict:
        try:
            return self.pd.fcf_ttm(code)
        except PublicDataError as e:
            return {"value": None, "note": str(e)}

    def _safe(self, code, fn):
        try:
            qs = self._quarters(code)
            if not qs:
                raise PublicDataError(f"{code} 查無季報資料")
            return fn(qs)
        except PublicDataError as e:
            return {"stock_code": code, "error": str(e)}

    @staticmethod
    def _series(qs, fn, nd=2):
        out = []
        for q in qs:
            try:
                v = fn(q)
            except (TypeError, ZeroDivisionError, ValueError):
                v = None
            if isinstance(v, bool) or (isinstance(v, float) and not math.isfinite(v)):
                v = None
            out.append((q["label"], round(v, nd) if isinstance(v, float) else v))
        return out

    # ── 與 UAnalyzeClient 相容的方法 ──
    def get_per_share_valuation(self, stock_code: str):
        def build(qs):
            if not qs:
                raise PublicDataError(f"{stock_code} 查無季報資料")
            last4 = qs[-4:]
            eps_ttm = sum(q["eps"] for q in last4) if all(_is_finite_num(q["eps"]) for q in last4) else None
            eps_ttm_ly = sum(q["eps_ly"] for q in last4) if all(_is_finite_num(q["eps_ly"]) for q in last4) else None
            ni_ttm = sum(q["net_parent"] for q in last4) if all(_is_finite_num(q["net_parent"]) for q in last4) else None
            roe = _pct(ni_ttm, qs[-1]["equity_parent"])
            metrics = {
                "每股EPS（近四季）": {"TTM": eps_ttm, "TTM_LY": eps_ttm_ly, "row_title_left": "每股EPS（近四季）"},
                "ROE（近四季）": {"TTM": roe, "row_title_left": "ROE（近四季）"},
            }
            unavailable = ["本業EPS", "ROIC"]
            fcf = self._fcf(stock_code)
            # 每股自由現金流 = 近四季 FCF × 近四季 EPS ÷ 近四季母公司淨利（等於除以加權平均股數）
            if fcf.get("value") is not None and eps_ttm and ni_ttm:
                metrics["每股自由現金流（近四季）"] = {
                    "TTM": round(fcf["value"] * eps_ttm / ni_ttm, 2), "FCF_仟元": fcf["value"],
                    "period": fcf["period"], "note": fcf["note"] + "；股數 = 母公司淨利 ÷ EPS",
                    "sources": fcf["sources"], "row_title_left": "每股自由現金流（近四季）"}
            else:
                unavailable.append("自由現金流")
            return {"stock_code": stock_code, "stock_name": self._name(stock_code), "metrics": metrics,
                    "eps_ttm_growth_pct": _pct(eps_ttm - eps_ttm_ly, abs(eps_ttm_ly)) if eps_ttm is not None and eps_ttm_ly else None,
                    "period": f"{last4[0]['label']}～{last4[-1]['label']}",
                    "unavailable": unavailable,
                    "sources": qs[-1]["sources"], "data_source": "public"}
        return self._safe(stock_code, build)

    def get_consensus_revisions(self, stock_code: str):
        return {"stock_code": stock_code, "stock_name": self._name(stock_code), "error": NO_CONSENSUS,
                "revision_slope_30d_vs_90d_pct": None, "consensus_avg_eps_2026": None,
                "consensus_avg_eps_2027": None, "data_source": "public"}

    def get_contract_liabilities(self, stock_code: str):
        def build(qs):
            last4 = qs[-4:]
            return {"stock_code": stock_code, "stock_name": self._name(stock_code),
                    "latest_4_quarters": {
                        "合約負債": [(q["label"], q["contract_liabilities"]) for q in last4],
                        "合約負債佔季營收比重%": self._series(last4, lambda q: _pct(q["contract_liabilities"], q["revenue"])),
                        "營業收入淨額": [(q["label"], q["revenue"]) for q in last4]},
                    "note": "合約負債 = 資產負債表上所有含「合約負債」的科目加總；未單獨列示者為 None",
                    "sources": qs[-1]["sources"], "data_source": "public"}
        return self._safe(stock_code, build)

    def get_revenue_and_margins(self, stock_code: str):
        def build(qs):
            last4 = qs[-4:]
            return {"stock_code": stock_code, "stock_name": self._name(stock_code),
                    "latest_quarterly_margins": {
                        "營業收入淨額": [(q["label"], q["revenue"]) for q in last4],
                        "毛利率": self._series(last4, lambda q: _pct(q["gross"], q["revenue"])),
                        "營業利益率": self._series(last4, lambda q: _pct(q["op_income"], q["revenue"])),
                        "稅後淨利率": self._series(last4, lambda q: _pct(q["net_income"], q["revenue"])),
                        "營收年增率": self._series(last4, lambda q: _pct(q["revenue"] - q["revenue_ly"], q["revenue_ly"]))},
                    "sources": qs[-1]["sources"], "data_source": "public"}
        return self._safe(stock_code, build)

    def get_financial_ratio(self, stock_code: str):
        def build(qs):
            days = []
            for prev, q in zip(qs, qs[1:]):
                try:
                    avg_inv = (prev["inventory"] + q["inventory"]) / 2
                    days.append((q["label"], round(avg_inv / q["cogs"] * 91, 1)))
                except (TypeError, ZeroDivisionError):
                    days.append((q["label"], None))
            return {"stock_code": stock_code,
                    "inventory_to_sales_ratio": self._series(qs, lambda q: q["inventory"] / q["revenue"]),
                    "inventory_turnover_days": days,
                    "inventory_series": [(q["label"], q["inventory"]) for q in qs],
                    "definitions": {"存銷比": "期末存貨 ÷ 單季營業收入", "存貨週轉天數": "平均存貨 ÷ 單季營業成本 × 91"},
                    "sources": qs[-1]["sources"], "data_source": "public"}
        return self._safe(stock_code, build)

    def get_dupont_analysis(self, stock_code: str):
        def build(qs):
            last4 = qs[-4:]
            return {"stock_code": stock_code, "stock_name": self._name(stock_code),
                    "latest_dupont_factors": {
                        "稅後淨利率%": self._series(last4, lambda q: _pct(q["net_income"], q["revenue"])),
                        "總資產週轉率（年化）": self._series(last4, lambda q: q["revenue"] * 4 / q["total_assets"]),
                        "權益乘數": self._series(last4, lambda q: q["total_assets"] / q["equity_total"])},
                    "data_source": "public"}
        return self._safe(stock_code, build)

    def _valuation_snapshot(self, stock_code: str) -> dict:
        """TWSE BWIBBU_ALL／TPEx 本益比快照（當日）。"""
        mkt = self.pd.market_of(stock_code)
        url = f"{TWSE_OPENAPI.replace('/opendata', '')}/exchangeReport/BWIBBU_ALL" if mkt == "sii" \
            else f"{TPEX_OPENAPI}/tpex_mainboard_peratio_analysis"
        raw, meta = self.pd.http.fetch(url)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError, TypeError, ValueError) as e:
            raise PublicDataError(f"本益比快照 JSON 解析失敗：{e}") from e
        if not isinstance(payload, list):
            raise PublicDataError("本益比快照回傳格式非清單")
        rows = [_normalize_row(r) for r in payload if isinstance(r, dict)]
        code_keys = ("Code", "公司代號", "SecuritiesCompanyCode")
        r = next((x for x in rows if any(x.get(k) == stock_code for k in code_keys)), None)
        if not r:
            return {"error": "本益比快照查無此股", "source": url}
        pe = next((to_number(r[k]) for k in ("PEratio", "PriceEarningRatio", "本益比") if k in r), None)
        pb = next((to_number(r[k]) for k in ("PBratio", "PriceBookRatio", "股價淨值比") if k in r), None)
        dy = next((to_number(r[k]) for k in ("DividendYield", "YieldRatio", "殖利率(%)") if k in r), None)
        return {"pe": pe, "pb": pb, "dividend_yield": dy, "date": r.get("Date") or r.get("出表日期"),
                "source": url, "fetched_at": meta.get("fetched_at")}

    def get_pe_pb_bands(self, stock_code: str):
        try:
            snap = self._valuation_snapshot(stock_code)
        except PublicDataError as e:
            snap = {"error": str(e)}
        return {"stock_code": stock_code, "stock_name": self._name(stock_code), "pe_band": {}, "pb_band": {},
                "current_valuation": snap,
                "note": "公開資料層目前只有當日本益比與股價淨值比，沒有河流圖歷史分位", "data_source": "public"}

    def get_comparison_pool(self, stock_code: str, use_cache: bool = True, max_peers: int = 5):
        """同產業別（TWSE、TPEx 月營收表的產業別）中，營收規模最接近的公司。"""
        try:
            mkt = self.pd.market_of(stock_code)
            rows = []
            for m in ("sii", "otc"):
                rs, _ = self.pd._openapi(m, "t187ap05")
                rows += rs
            me = next(r for r in rows if r.get("公司代號") == stock_code)
        except (PublicDataError, StopIteration) as e:
            return {"error": f"找不到 {stock_code} 的產業別：{e}"}
        ind = me.get("產業別")
        my_rev = to_number(me.get("累計營業收入-當月累計營收")) or 0
        same = [r for r in rows if r.get("產業別") == ind and r.get("公司代號") != stock_code]
        same.sort(key=lambda r: abs((to_number(r.get("累計營業收入-當月累計營收")) or 0) - my_rev))
        peers = [{"stock_code": r["公司代號"], "stock_name": r.get("公司名稱", "")} for r in same[:max_peers]]
        return {"stock_code": stock_code, "stock_name": me.get("公司名稱"), "main_industry": ind,
                "peers": peers, "method": "同產業別、累計營收最接近", "data_source": "public"}

    def get_peer_group_metrics(self, stock_code: str, max_peers: int = 5, use_cache: bool = True):
        pool = self.get_comparison_pool(stock_code, max_peers=max_peers)
        if "error" in pool:
            return pool
        codes = [stock_code] + [p["stock_code"] for p in pool["peers"]]
        peers_data = {}
        for code in codes:
            try:
                qs = self._quarters(code)
            except PublicDataError as e:
                peers_data[code] = {"stock_code": code, "error": str(e), "is_target": code == stock_code}
                continue
            if len(qs) < 2:
                peers_data[code] = {"stock_code": code, "error": "季報期數不足 2 季", "is_target": code == stock_code}
                continue
            q, prev = qs[-1], qs[-2]
            val = self.get_per_share_valuation(code)
            fr = self.get_financial_ratio(code)
            try:
                snap = self._valuation_snapshot(code)
            except PublicDataError:
                snap = {}
            gm = _pct(q["gross"], q["revenue"])
            gm_prev = _pct(prev["gross"], prev["revenue"])
            doih = fr["inventory_turnover_days"][-1][1] if fr.get("inventory_turnover_days") else None
            peers_data[code] = {
                "stock_code": code, "stock_name": self._name(code), "is_target": code == stock_code,
                "latest_price": None, "latest_quarter": q["label"],
                "latest_gross_margin": gm,
                "gross_margin_slope_qoq": round(gm - gm_prev, 2) if gm is not None and gm_prev is not None else None,
                "latest_operating_margin": _pct(q["op_income"], q["revenue"]),
                "inventory_turnover_days_doih": doih,
                "inventory_turnover_rate": round(365 / doih, 2) if doih else None,
                "contract_to_revenue_ratio_pct": _pct(q["contract_liabilities"], q["revenue"]),
                "contract_latest_val": q["contract_liabilities"],
                "contract_qoq_pct": _pct(q["contract_liabilities"] - prev["contract_liabilities"], prev["contract_liabilities"])
                if q["contract_liabilities"] is not None and prev["contract_liabilities"] else None,
                "calculated_pe": snap.get("pe"),
                "pe_band_percentile_pct": None,
                "roe_pct": val.get("metrics", {}).get("ROE（近四季）", {}).get("TTM"),
                "roic_pct": None,
                "sources": q["sources"],
            }

        def med(key):
            vals = [v[key] for v in peers_data.values() if v.get(key) is not None]
            return round(statistics.median(vals), 2) if vals else None

        keys = {"gross_margin_median": "latest_gross_margin", "operating_margin_median": "latest_operating_margin",
                "doih_median": "inventory_turnover_days_doih", "inv_turnover_median": "inventory_turnover_rate",
                "contract_to_rev_median": "contract_to_revenue_ratio_pct", "pe_median": "calculated_pe",
                "pe_percentile_median": "pe_band_percentile_pct", "roe_median": "roe_pct", "roic_median": "roic_pct"}
        return {"target_stock": stock_code, "target_name": pool["stock_name"], "main_industry": pool["main_industry"],
                "total_peers_count": len(peers_data), "peer_codes": codes,
                "peer_medians": {k: med(v) for k, v in keys.items()}, "peers_data": peers_data,
                "mops_audit_table": "（公開資料版：每個數字的來源網址見 peers_data 的 sources 欄）",
                "peer_method": pool["method"], "data_source": "public"}

    def get_crash_statistics(self, stock_code: str):
        from holdings.crash import stock_crash_report
        return stock_crash_report(stock_code)

    def get_stock_pool(self):
        out = []
        for m in ("sii", "otc"):
            rs, _ = self.pd._openapi(m, "t187ap05")
            out += [{"stock_code": r["公司代號"], "stock_name": r.get("公司名稱", "")} for r in rs]
        return out

    def get_transcripts_list(self, stock_code: str, limit: int = 5, page: int = 1):
        return {"error": "法說逐字稿來自優分析 GIDP，公開資料版不提供"}

    def get_transcript_detail(self, transcript_id: str, use_cache: bool = True):
        return {"error": "法說逐字稿來自優分析 GIDP，公開資料版不提供"}

    def calculate_advanced_dcf(self, *args, **kwargs):
        # 純計算，不連優分析（UAnalyzeClient 的遠端總開關關閉時也不會送出請求）
        from uanalyze_client import UAnalyzeClient
        return UAnalyzeClient.calculate_advanced_dcf(UAnalyzeClient(), *args, **kwargs)
