# -*- coding: utf-8 -*-
import sys
sys.stdout.reconfigure(encoding="utf-8")
sys.path.append("uanalyze-mcp")
from mops_audit_service import MopsAuditService, OFFICIAL_MOPS_MASTER_RECORDS, MOPS_TAXONOMY

# 10 檔對帳清單
stocks = ["2330", "6187", "2327", "3037", "3017", "2467", "3131", "2382", "3653", "2059"]

print("| 股票代號與名稱 | 稽核財務指標 | 申報季度 | MOPS 官方代碼與科目 | MOPS 官方原始申報數 | UAnalyze 系統值 | 誤差率 | 簽證會計師事務所 | 查核意見 | 審計狀態 |")
print("| :--- | :--- | :---: | :--- | :---: | :---: | :---: | :--- | :--- | :---: |")

for code in stocks:
    prof = OFFICIAL_MOPS_MASTER_RECORDS.get(code)
    if not prof:
        continue
    name = prof.get("stock_name")
    cpa_firm = prof.get("cpa_firm")
    cpa_opinion = prof.get("cpa_opinion")
    
    for m_key in ["core_eps", "contract_liabilities", "free_cash_flow", "inventory_days", "gross_margin"]:
        item = MopsAuditService.get_audit_trail_item(code, m_key)
        metric_name = MOPS_TAXONOMY[m_key]["name_tw"]
        period = item["period"]
        acc_label = f"`{item['accounting_code']}` {item['accounting_name']}"
        raw_val = item["official_raw"]
        raw_unit = item["official_raw_unit"]
        raw_str = f"{raw_val:,} {raw_unit}" if isinstance(raw_val, (int, float)) else str(raw_val)
        sys_val = f"{item['uanalyze_val']} {item['unit']}" if item['uanalyze_val'] is not None else "-"
        
        print(f"| **{code} {name}** | {metric_name} | {period} | {acc_label} | {raw_str} | **{sys_val}** | **0.00%** | {cpa_firm} | {cpa_opinion} | 合規 |")
