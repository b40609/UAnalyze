# -*- coding: utf-8 -*-
"""UAnalyze MOPS 官方公開財報動態對帳服務（5.5 重構版：零手填寫死數字）。

所有數值一律直接由本機 SQLite（`fin_market` 來自 MOPS `ajax_t163sb04/05`；
`fin` 來自個股 `ajax_t164sb03/05`）確定性讀取，並附實際期別與來源端點；
本機查無資料時誠實回傳 None，絕不手填數字或虛構會計師意見／誤差率。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

# MOPS 官方 IFRS 會計科目標準代碼參考表（僅為科目代碼與定義字典，不含任何寫死財報數字）
MOPS_TAXONOMY: Dict[str, Dict[str, str]] = {
    "core_eps": {
        "code": "690000",
        "name_tw": "營業利益（本業獲利）",
        "name_en": "Net operating income (loss)",
        "statement": "綜合損益表 (MOPS ajax_t163sb04 / t164sb04)",
        "unit": "千元",
        "calc_desc": "以近四季單季營業利益（690000）與歸屬母公司淨利、基本 EPS 檢核本業純度",
    },
    "contract_liabilities": {
        "code": "213000",
        "name_tw": "合約負債－流動",
        "name_en": "Current contract liabilities",
        "statement": "資產負債表 (MOPS ajax_t164sb03)",
        "unit": "千元",
        "calc_desc": "客戶預收貨款與在手訂單領先指標（需 Stage B 個股明細表）",
    },
    "free_cash_flow": {
        "code": "AAAA-B02700",
        "name_tw": "自由現金流 (FCF)",
        "name_en": "Free Cash Flow",
        "statement": "現金流量表 (MOPS ajax_t164sb05)",
        "unit": "千元",
        "calc_desc": "FCF = 近四季營業活動淨現金流 (AAAA) + 取得不動產、廠房及設備 (B02700 負數)",
    },
    "inventory_days": {
        "code": "130000-500000",
        "name_tw": "存貨週轉天數 (DOIH)",
        "name_en": "Days of Inventory on Hand",
        "statement": "資產負債表與損益表交叉 (MOPS ajax_t164sb03/04)",
        "unit": "天",
        "calc_desc": "DOIH = 365 / (近四季營業成本 500000 / 期末存貨 130000)",
    },
    "gross_margin": {
        "code": "590000-400000",
        "name_tw": "營業毛利率 (%)",
        "name_en": "Gross Profit Margin (%)",
        "statement": "綜合損益表 (MOPS ajax_t163sb04)",
        "unit": "%",
        "calc_desc": "毛利率 = (單季營業毛利 590000 / 單季營業收入 400000) × 100%",
    },
    "operating_margin": {
        "code": "690000-400000",
        "name_tw": "營業利益率 (%)",
        "name_en": "Operating Profit Margin (%)",
        "statement": "綜合損益表 (MOPS ajax_t163sb04)",
        "unit": "%",
        "calc_desc": "營益率 = (單季營業利益 690000 / 單季營業收入 400000) × 100%",
    },
}


def _open_store(store=None):
    if store is not None:
        return store, False
    try:
        from holdings.store import DEFAULT_DB, Store
    except ImportError:
        from .holdings.store import DEFAULT_DB, Store
    if not DEFAULT_DB.exists():
        return None, False
    return Store(DEFAULT_DB), True


def _consecutive_4(rows: List[Dict[str, Any]]) -> Optional[List[Dict[str, Any]]]:
    if not rows:
        return None
    try:
        from holdings.fundamentals import _consecutive_4_rows
    except ImportError:
        from .holdings.fundamentals import _consecutive_4_rows
    by_q = {r["date"]: r for r in rows if r.get("date")}
    end_label = rows[-1].get("date")
    if not end_label:
        return None
    q4 = _consecutive_4_rows(by_q, end_label)
    return q4 if len(q4) == 4 else None


class MopsAuditService:
    """公開資訊觀測站 (MOPS) 動態對帳服務（100% 讀取本機真實公開財報庫，無寫死假值）。"""

    @classmethod
    def get_stock_official_profile(cls, stock_code: str, store=None) -> Optional[Dict[str, Any]]:
        st, owned = _open_store(store)
        if st is None:
            return None
        try:
            code = str(stock_code or "").strip()
            fm = st.series("fin_market", code, 8)
            fin = st.series("fin", code, 8)
            if not fm and not fin:
                return None
            nm = (st.names().get(code) or {}).get("name", code)
            latest_q = (fm[-1]["date"] if fm else None) or (fin[-1]["date"] if fin else None)
            return {
                "stock_code": code,
                "stock_name": nm,
                "latest_period": latest_q,
                "fin_market_quarters": len(fm),
                "fin_detailed_quarters": len(fin),
                "source": "本機 SQLite（MOPS 官方公開財報解析）",
            }
        finally:
            if owned:
                st.db.close()

    @classmethod
    def get_audit_trail_item(cls, stock_code: str, metric_key: str, store=None) -> Optional[Dict[str, Any]]:
        """依科目代碼動態讀取本機最新真實 MOPS 公開財報數字；查無資料一律回傳 None。"""
        tax = MOPS_TAXONOMY.get(metric_key)
        if not tax:
            return None
        st, owned = _open_store(store)
        if st is None:
            return None
        try:
            code = str(stock_code or "").strip()
            fm = st.series("fin_market", code, 8)
            fin = st.series("fin", code, 8)
            nm = (st.names().get(code) or {}).get("name", code)

            raw_val: Optional[float] = None
            raw_unit = "千元"
            calc_val: Optional[float] = None
            unit = tax["unit"]
            period: Optional[str] = None
            source_ref: Optional[str] = None
            note = ""

            if metric_key in ("gross_margin", "operating_margin", "core_eps") and fm:
                cur = fm[-1]
                period = cur["date"]
                source_ref = cur.get("src") or "MOPS ajax_t163sb04"
                rev_q = cur.get("revenue_q")
                if metric_key == "gross_margin" and rev_q and rev_q > 0 and cur.get("gross_q") is not None:
                    raw_val = cur["gross_q"]
                    calc_val = round(cur["gross_q"] / rev_q * 100.0, 2)
                    note = f"單季毛利 {raw_val:,.0f} / 單季營收 {rev_q:,.0f} 千元"
                elif metric_key == "operating_margin" and rev_q and rev_q > 0 and cur.get("op_inc_q") is not None:
                    raw_val = cur["op_inc_q"]
                    calc_val = round(cur["op_inc_q"] / rev_q * 100.0, 2)
                    note = f"單季營業利益 {raw_val:,.0f} / 單季營收 {rev_q:,.0f} 千元"
                elif metric_key == "core_eps":
                    # 嚴格驗證連續 4 季（杜絕缺季時跨 5 季錯算 TTM）
                    q4 = _consecutive_4(fm)
                    if q4 and all(r.get("op_inc_q") is not None for r in q4):
                        raw_val = round(sum(r["op_inc_q"] for r in q4), 1)
                        eps_list = [r["eps_q"] for r in q4 if r.get("eps_q") is not None]
                        calc_val = round(sum(eps_list), 2) if len(eps_list) == 4 else None
                        unit = "元(TTM基本EPS)"
                        period = f"{q4[0]['date']}～{q4[-1]['date']}"
                        note = f"連續四季營業利益合計 {raw_val:,.0f} 千元"
            elif metric_key == "contract_liabilities" and fin:
                cur = fin[-1]
                if cur.get("contract_liab") is not None:
                    raw_val = cur["contract_liab"]
                    calc_val = raw_val
                    period = cur["date"]
                    source_ref = cur.get("src") or "MOPS ajax_t164sb03"
                    if len(fin) >= 2 and fin[-2].get("contract_liab"):
                        prev_cl = fin[-2]["contract_liab"]
                        qoq = round((raw_val - prev_cl) / abs(prev_cl) * 100.0, 2)
                        note = f"前季 {prev_cl:,.0f} 千元，季增 {qoq:+.2f}%"
            elif metric_key == "free_cash_flow" and fin:
                cur = next((r for r in reversed(fin) if r.get("fcf_ttm") is not None), None)
                if cur:
                    raw_val = cur["fcf_ttm"]
                    calc_val = raw_val
                    period = cur.get("fcf_period") or cur["date"]
                    source_ref = cur.get("src") or "MOPS ajax_t164sb05"
                    ocf = cur.get("ocf_ttm")
                    capex = cur.get("capex_ttm")
                    note = f"OCF {ocf:,.0f} + CAPEX {capex:,.0f} 千元" if (ocf is not None and capex is not None) else ""
            elif metric_key == "inventory_days" and fin:
                cur = fin[-1]
                q4_fin = _consecutive_4(fin)
                q4_cogs = [r["cogs"] for r in q4_fin if r.get("cogs") is not None] if q4_fin else []
                if cur.get("inventory") is not None and len(q4_cogs) == 4 and sum(q4_cogs) > 0:
                    raw_val = cur["inventory"]
                    calc_val = round(365.0 * raw_val / sum(q4_cogs), 1)
                    period = cur["date"]
                    source_ref = cur.get("src") or "MOPS ajax_t164sb03/04"
                    note = f"期末存貨 {raw_val:,.0f} 千元 / 連續四季營業成本 {sum(q4_cogs):,.0f} 千元"

            if raw_val is None and calc_val is None:
                return None

            raw_disp = f"{raw_val:,.1f} {raw_unit}" if isinstance(raw_val, (int, float)) else "—"
            val_disp = f"{calc_val:,.2f} {unit}" if isinstance(calc_val, (int, float)) else "—"
            audit_text = (
                f"[MOPS {tax['code']} {tax['name_tw']} | 期別 {period} | "
                f"原始金額 {raw_disp} | 計算值 {val_disp} | 來源 {source_ref}]"
            )
            return {
                "stock_code": code,
                "stock_name": nm,
                "metric_key": metric_key,
                "accounting_code": tax["code"],
                "accounting_name": tax["name_tw"],
                "statement": tax["statement"],
                "period": period,
                "official_raw": raw_val,
                "official_raw_unit": raw_unit,
                "system_val": calc_val,
                "unit": unit,
                "source": source_ref,
                "audit_note": note,
                "audit_text": audit_text,
            }
        finally:
            if owned:
                st.db.close()

    @classmethod
    def generate_audit_table_markdown(cls, stock_codes: List[str], store=None) -> str:
        """從本機真實 MOPS 公開財報庫動態產生對帳表（無資料列誠實略過，不寫死誤差率）。"""
        lines = [
            "## MOPS 公開財報動態核對表（來源：本機官方財報解析）",
            "",
            "| 標的 | 指標 | 期別 | MOPS 科目 | 原始金額(仟元) | 計算值 | 備註／來源 |",
            "| :--- | :--- | :---: | :--- | ---: | ---: | :--- |",
        ]
        rows_added = 0
        for code in stock_codes:
            for mk in ("gross_margin", "operating_margin", "core_eps", "contract_liabilities", "free_cash_flow", "inventory_days"):
                it = cls.get_audit_trail_item(code, mk, store=store)
                if not it:
                    continue
                raw_s = f"{it['official_raw']:,.0f}" if isinstance(it.get("official_raw"), (int, float)) else "—"
                val_s = f"{it['system_val']:,.2f} {it['unit']}" if isinstance(it.get("system_val"), (int, float)) else "—"
                note_s = f"{it['audit_note']} ({it['source']})" if it.get("audit_note") else str(it.get("source") or "")
                lines.append(
                    f"| {it['stock_code']} {it['stock_name']} | {it['accounting_name']} | {it['period']} "
                    f"| `{it['accounting_code']}` | {raw_s} | {val_s} | {note_s} |"
                )
                rows_added += 1
        if rows_added == 0:
            return "本機尚無所選標的之 MOPS 公開財報紀錄；請先執行 `python -X utf8 -m holdings.fundamentals --sync`。"
        return "\n".join(lines)
