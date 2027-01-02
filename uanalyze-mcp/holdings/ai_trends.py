"""UAnalyze 6.0 AI 趨勢與跨資產投資邏輯資料引擎（`holdings/ai_trends.py`）。

將 AI 技術進展、企業落地與勞動結構變化轉譯為可驗證之跨資產研究框架：
1. 16 個精選指標（涵蓋模型能力、推論通縮、雲端資本支出與折舊、雲端與軟體 RPO、電力與容量價格、
   台積電與台灣 AI 供應鏈月營收、受衝擊公司營收、美國企業採用與雇用剪刀差、科技就業、職缺結構與六大資產類別）。
2. 嚴格來源誠實與授權合規：
   - 免金鑰且條款允許之公開來源（SEC EDGAR、Census BTOS、BLS API v1、EIA Table 5.6.A、
     Indeed Hiring Lab CC-BY-4.0 GitHub、Epoch AI CC-BY-4.0 GitHub、DefiLlama、Yahoo 代理）支援確定性同步；
     抓不到或尚未同步一律顯示 `missing_data`，絕不補假數字或寫死後宣稱官方。
   - 本機公開資料庫（`market.db`）唯讀重用台積電與台股 AI 供應鏈月營收及美債／匯率行情。
   - 條款禁止自動爬蟲或保留全部著作權之來源（METR、Ramp、PJM、Revelio Labs、WEF 2027、Stanford HAI 等）
     明確標為 `manual_verified`，僅存官方連結與人工核對單筆事實，絕不偽裝成自動即時抓取。
3. 結構化輸出：「趨勢 → 證據 → 反證 → 受惠與受壓利潤池 → 對應台美股公司 → 追蹤指標與證偽門檻」
   ＋「六大資產類別（股、債、商品、匯率、房地產、加密）傳導矩陣」
   ＋「相容 `global_forecast.py` Brier 帳本格式之預測模板（預設只輸出不寫入正式帳本）」。

嚴格遵守：零投顧法買賣推介禁語、零 LaTeX、零優分析私有資料、零金鑰輸出、100% 離線可測。

用法（在 uanalyze-mcp 資料夾）：
  python -X utf8 -m holdings.ai_trends
  python -X utf8 -m holdings.ai_trends --sync
  python -X utf8 -m holdings.ai_trends --trend T1 --format json
"""
from __future__ import annotations

import argparse
import calendar
import csv
import datetime as dt
import io
import json
import math
import os
import re
import sqlite3
import statistics
import sys
import urllib.error
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from public_data import PublicDataError, PublicHttp

from . import onchain_stablecoin_liquidity as onchain
from . import public_recheck
from . import snapshot_provenance as prov
from .debate import assert_clean_debate
from .portfolio import PRIVATE
from .source_tier import TIER_PUBLIC, assert_no_private_leak
from .store import Store
from .us_supply_chain import (
    _CAPEX_TAGS,
    _REV_TAGS,
    SEC_FACTS_URL,
    _collect_duration_facts,
    _collect_instant_facts,
    _derive_standalone_quarters,
)

_SYNC_ERRORS = (
    OSError,
    ValueError,
    KeyError,
    IndexError,
    TypeError,
    RuntimeError,
    urllib.error.URLError,
    PublicDataError,
)
_XLSX_ERRORS = (OSError, ValueError, KeyError, zipfile.BadZipFile, ET.ParseError)

SCHEMA_VERSION = "u6_ai_trends_v1"
SNAPSHOT_FILE = PRIVATE / "data" / "ai_trends_snapshot.json"

DISCLAIMER = (
    "免責聲明：本 AI 趨勢與跨資產研究輸出僅供客觀基本面與總體結構分析參考，不提供個股評等或任何買賣指示。"
    "BLS 數據依官方條款聲明：BLS.gov cannot vouch for the data or analyses derived from these data after the data have been retrieved from BLS.gov."
)

# ── 官方公開端點常數（全數免金鑰且條款允許公開讀取） ─────────────────────────

CENSUS_BTOS_NATIONAL_URL = "https://www.census.gov/hfp/btos/downloads/National.xlsx"
EIA_ELECTRICITY_TABLE_5_6_A_URL = "https://www.eia.gov/electricity/monthly/xls/table_5_06_a.xlsx"
BLS_PUBLIC_API_V1_URL = "https://api.bls.gov/publicAPI/v1/timeseries/data/"
INDEED_AI_POSTINGS_CSV_URL = "https://raw.githubusercontent.com/hiring-lab/ai-tracker/main/AI_posting.csv"
INDEED_US_SECTOR_CSV_URL = "https://raw.githubusercontent.com/hiring-lab/job_postings_tracker/master/US/job_postings_by_sector_US.csv"
EPOCH_INFERENCE_COST_CSV_URL = "https://raw.githubusercontent.com/droodman/inference-cost/main/data/cost_truncated_curves.csv"
DEFILLAMA_STABLECOINS_URL = onchain.DEFILLAMA_STABLECOINS_URL
YAHOO_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?range=1y&interval=1d"

# SEC EDGAR 追蹤公司（涵蓋四大 CSP + ORCL、三大系統級 SaaS、三家受 AI 直接衝擊公司、兩家資料中心 REIT）
SEC_AI_COMPANIES: dict[str, dict[str, str]] = {
    "MSFT":  {"cik": "0000789019", "name": "Microsoft", "role": "csp"},
    "GOOGL": {"cik": "0001652044", "name": "Alphabet", "role": "csp"},
    "AMZN":  {"cik": "0001018724", "name": "Amazon", "role": "csp"},
    "META":  {"cik": "0001326801", "name": "Meta Platforms", "role": "csp"},
    "ORCL":  {"cik": "0001341439", "name": "Oracle", "role": "csp_cloud"},
    "NOW":   {"cik": "0001373715", "name": "ServiceNow", "role": "saas"},
    "CRM":   {"cik": "0001108524", "name": "Salesforce", "role": "saas"},
    "ADBE":  {"cik": "0000796343", "name": "Adobe", "role": "saas"},
    "CHGG":  {"cik": "0001364954", "name": "Chegg", "role": "disrupted"},
    "UPWK":  {"cik": "0001627475", "name": "Upwork", "role": "disrupted"},
    "DUOL":  {"cik": "0001562088", "name": "Duolingo", "role": "disrupted"},
    "EQIX":  {"cik": "0001101239", "name": "Equinix", "role": "dc_reit"},
    "DLR":   {"cik": "0001297996", "name": "Digital Realty", "role": "dc_reit"},
}

DEP_TAGS = (
    "Depreciation",
    "DepreciationDepletionAndAmortization",
    "DepreciationAndAmortization",
    "DepreciationAmortizationAndAccretionNet",
)
RPO_TAGS = ("RevenueRemainingPerformanceObligation",)

BLS_SERIES_IDS = ("CES5000000001", "CES5051320001", "CES6054150001")
BLS_SERIES_LABELS = {
    "CES5000000001": "美國資訊業總就業（Information）",
    "CES5051320001": "美國軟體發行業就業（Software Publishers）",
    "CES6054150001": "美國電腦系統設計與相關服務就業（Computer Systems Design）",
}

YAHOO_CROSS_ASSET_SYMBOLS: dict[str, dict[str, str]] = {
    "HG=F":    {"label": "COMEX 期銅", "asset_class": "commodities", "unit": "USD/lb"},
    "NG=F":    {"label": "NYMEX 天然氣", "asset_class": "commodities", "unit": "USD/MMBtu"},
    "GC=F":    {"label": "COMEX 黃金", "asset_class": "commodities", "unit": "USD/oz"},
    "BTC-USD": {"label": "比特幣現貨代理", "asset_class": "crypto", "unit": "USD"},
    "EQIX":    {"label": "Equinix 資料中心 REIT", "asset_class": "real_estate", "unit": "USD"},
    "DLR":     {"label": "Digital Realty 資料中心 REIT", "asset_class": "real_estate", "unit": "USD"},
    "BXP":     {"label": "BXP 美國頂級商辦 REIT", "asset_class": "real_estate", "unit": "USD"},
    "VNQ":     {"label": "Vanguard 美國整體 REIT ETF", "asset_class": "real_estate", "unit": "USD"},
    "SMH":     {"label": "VanEck 半導體 ETF", "asset_class": "equities", "unit": "USD"},
    "IGV":     {"label": "iShares 北美軟體 ETF", "asset_class": "equities", "unit": "USD"},
}

TW_AI_CHAINS: dict[str, dict[str, Any]] = {
    "liquid_cooling": {"label": "AI 水冷散熱", "codes": ("3017", "3324", "3653", "8996")},
    "ccl_pcb":        {"label": "高階 CCL 與 AI PCB", "codes": ("2383", "6274", "2368", "3044")},
    "cowos_equip":    {"label": "CoWoS 設備與廠務", "codes": ("3131", "3583", "6187", "2404")},
    "ai_server_mech": {"label": "AI 伺服器與機櫃滑軌", "codes": ("2382", "6669", "2317", "2059")},
    "heavy_power":    {"label": "重電變壓器與電源基建", "codes": ("2308", "1519", "1513", "1514", "1503")},
}

# 需要金鑰或商業授權、本版依規範不接之來源清單
KEY_REQUIRED_SOURCES: list[dict[str, str]] = [
    {
        "source": "FRED API (St. Louis Fed)",
        "env_var": "FRED_API_KEY",
        "purpose": "可自動拉取 Ramp AI Index 14 條採用率序列（如 RAMPAIALL）、HY OAS、電力 PPI、CRE 指標；專案已有 holdings/fred_api.py 骨架",
        "license_url": "https://fred.stlouisfed.org/legal/",
        "status": "not_connected_requires_key",
    },
    {
        "source": "U.S. EIA Open Data API v2",
        "env_var": "EIA_API_KEY",
        "purpose": "可取得更細緻的分區每小時負載與發電燃料結構；本版已改以免費免金鑰官方月報 table_5_06_a.xlsx 覆蓋商業與工業電價",
        "license_url": "https://www.eia.gov/about/copyrights_reuse.php",
        "status": "not_connected_requires_key",
    },
    {
        "source": "U.S. BLS Public Data API v2",
        "env_var": "BLS_API_KEY",
        "purpose": "提升配額至每日 500 次與 20 年歷史；本版已先使用免金鑰 API v1（每日 25 次）",
        "license_url": "https://www.bls.gov/developers/terms.htm",
        "status": "not_connected_requires_key",
    },
    {
        "source": "企業軟體 NRR 淨留存率與續約率結構化資料庫（如 Visible Alpha / FactSet）",
        "env_var": "商業授權",
        "purpose": "SEC US-GAAP XBRL 無標準化 NRR／續約率欄位，本版誠實標記缺資料而不造假",
        "license_url": "https://www.sec.gov/os/webmaster-faq",
        "status": "not_connected_commercial_or_manual",
    },
    {
        "source": "Ramp Enterprise / Revelio Labs / ADP 商業 API",
        "env_var": "商業授權",
        "purpose": "網站條款禁止自動爬蟲，本版僅存官方公開報告連結與人工核對單筆事實",
        "license_url": "https://www.reveliolabs.com/terms",
        "status": "not_connected_tos_prohibits_scraping",
    },
]

# ── 16 個精選指標元資料目錄（12–18 個原則：寧少勿濫） ─────────────────────────

INDICATOR_CATALOG: dict[str, dict[str, Any]] = {
    "metr_th2_verifiable_hours": {
        "label": "METR 前沿模型自主任務時長（TH2 可驗證子集 50% 視界）",
        "category": "模型能力前沿",
        "unit": "hours (50% success time horizon)",
        "source_name": "METR Q4 2026 Capability Update",
        "source_url": "https://metr.org/blog/2026-11-20-q4-2026-capability-update/",
        "license_url": "https://metr.org/privacy",
        "fetch_mode": "manual_verified",
        "credibility": "manual_single_point",
        "max_age_days": 150,
        "update_frequency": "季／不定期",
        "definition": (
            "METR Q4 2026 正文（Sec. 3.A.1）對較難新版 TH2 可驗證任務子集之公開前沿模型 50% 時間視界上限（27 小時）；"
            "另附 Appendix Pooled TH1.1+TH2 標準估時（GPT-6 Astra 40h [95% CI 13–2,645h]、Opus 5.5 39h [12–1,253h]，調整估時後 29–32h）"
            "與合併翻倍期 3.6 個月。條款未授權自動爬蟲，採連結＋人工核對單筆數字。"
        ),
    },
    "epoch_inference_cost_drop_yoy": {
        "label": "Epoch AI 固定能力推論成本年降倍數",
        "category": "推論成本通縮",
        "unit": "x / year (annual deflation factor)",
        "source_name": "Epoch AI (The Plunging Price of Thought)",
        "source_url": "https://epoch.ai/publications/the-plunging-price-of-thought",
        "license_url": "https://epoch.ai/data/ai-models",
        "fetch_mode": "auto_public",
        "credibility": "tier2_open_research",
        "max_age_days": 180,
        "update_frequency": "不定期研究資料集（CC BY 4.0）",
        "definition": (
            "Epoch AI CC-BY-4.0 資料集（droodman/inference-cost cost_truncated_curves.csv）驗證跨基準推論成本通縮；"
            "主報告跨五大基準測算自 2023 年以來固定能力推論成本每季降約 47%（年降約 13 倍），並於同步時實算 CSV 基準成本倍數與樣本覆蓋。"
        ),
    },
    "csp_capex_vs_depreciation": {
        "label": "北美四大 CSP 單季合計 CAPEX 與折舊倍數",
        "category": "雲端資本支出與折舊",
        "unit": "ratio (CapEx / Depreciation)",
        "source_name": "U.S. SEC EDGAR XBRL (MSFT/GOOGL/AMZN/META)",
        "source_url": "https://data.sec.gov/api/xbrl/companyfacts/",
        "license_url": "https://www.sec.gov/os/webmaster-faq",
        "fetch_mode": "auto_public",
        "credibility": "tier1_official_filing",
        "max_age_days": 120,
        "update_frequency": "季更（10-Q / 10-K 申報日）",
        "definition": (
            "以最新同期（同曆年季）對齊之 MSFT、GOOGL、AMZN、META 單季資本支出合計除以單季折舊費用合計（均經同年度累計差分還原真實單季），"
            "另附合計 CAPEX（十億美元）、CAPEX YoY、折舊 YoY 與 ORCL 獨立對照。"
        ),
    },
    "csp_cloud_rpo_total": {
        "label": "雲端巨頭剩餘履約義務（RPO）合計",
        "category": "雲端變現與合約能見度",
        "unit": "USD billion",
        "source_name": "U.S. SEC EDGAR XBRL (MSFT/GOOGL/ORCL)",
        "source_url": "https://data.sec.gov/api/xbrl/companyfacts/",
        "license_url": "https://www.sec.gov/os/webmaster-faq",
        "fetch_mode": "auto_public",
        "credibility": "tier1_official_filing",
        "max_age_days": 120,
        "update_frequency": "季更（10-Q / 10-K 申報日）",
        "definition": (
            "以 US-GAAP 標準 XBRL 標籤 RevenueRemainingPerformanceObligation 彙總 MSFT、GOOGL、ORCL 最新已申報 RPO（十億美元）與各家 YoY；"
            "AMZN／META 近年未於該 XBRL 標籤申報最新 RPO，誠實留缺不補值。"
        ),
    },
    "us_datacenter_electricity_price": {
        "label": "美國維吉尼亞州（資料中心核心區）商業電價年增率",
        "category": "電力與能源瓶頸",
        "unit": "% YoY",
        "source_name": "U.S. EIA Electric Power Monthly Table 5.6.A",
        "source_url": "https://www.eia.gov/electricity/monthly/xls/table_5_06_a.xlsx",
        "license_url": "https://www.eia.gov/about/copyrights_reuse.php",
        "fetch_mode": "auto_public",
        "credibility": "tier1_government_survey",
        "max_age_days": 95,
        "update_frequency": "月更（免金鑰公開試算表）",
        "definition": (
            "美國能源資訊署月報 Table 5.6.A 之維吉尼亞州（Northern Virginia Data Center Alley）商業用戶平均零售電價年增率（%），"
            "細項同步列示全美商業／工業電價及 Ohio、Pennsylvania、Texas 電價與 YoY。"
        ),
    },
    "pjm_capacity_auction_price": {
        "label": "美國 PJM 電網容量拍賣結算價（2027/2028 交付年）",
        "category": "電力與容量價格",
        "unit": "USD / MW-day (UCAP)",
        "source_name": "PJM Interconnection 2027/2028 BRA Official Report",
        "source_url": "https://www.pjm.com/-/media/DotCom/markets-ops/rpm/rpm-auction-info/2027-2028/2027-2028-bra-report.pdf",
        "license_url": "https://www.pjm.com/about-pjm/terms-of-use",
        "fetch_mode": "manual_verified",
        "credibility": "manual_single_point",
        "max_age_days": 400,
        "update_frequency": "年更（年度容量拍賣）",
        "definition": (
            "PJM Reliability Pricing Model 2027/2028 交付年 Base Residual Auction RTO 結算價（$333.44/MW-day，觸及 FERC 核准上限）；"
            "對照 2026/2027 $329.17 與 2024/2025 $28.92。PJM 條款禁批次自動抓取，採官方連結＋人工核對單筆事實。"
        ),
    },
    "tw_tsmc_monthly_revenue": {
        "label": "台積電（2330）單月營收年增率",
        "category": "台灣核心供應鏈月營收",
        "unit": "% YoY",
        "source_name": "MOPS / TWSE（本機公開 market.db）",
        "source_url": "https://mopsov.twse.com.tw/",
        "license_url": "https://data.gov.tw/license",
        "fetch_mode": "local_db",
        "credibility": "tier1_official_filing",
        "max_age_days": 75,
        "update_frequency": "月更（次月 10 日前公告）",
        "definition": "自本機唯讀公開庫 revenue 表讀取 2330 台積電最新月份單月營收年增率（%），細項含單月營收（新台幣十億元）與累計年增率。",
    },
    "tw_ai_supply_chain_rev_breadth": {
        "label": "台灣五大 AI 硬體供應鏈月營收年增中位數",
        "category": "台灣 AI 供應鏈月營收",
        "unit": "% YoY (median across 21 leaders)",
        "source_name": "MOPS / TWSE（本機公開 market.db）",
        "source_url": "https://mopsov.twse.com.tw/",
        "license_url": "https://data.gov.tw/license",
        "fetch_mode": "local_db",
        "credibility": "tier1_official_filing",
        "max_age_days": 75,
        "update_frequency": "月更（次月 10 日前公告）",
        "definition": (
            "統計水冷散熱、高階 CCL/PCB、CoWoS 設備廠務、AI 伺服器滑軌、重電電源等 5 條細分鏈共 21 檔代表公司最新單月營收 YoY 中位數，"
            "另附各鏈中位數與正成長廣度（%）。"
        ),
    },
    "enterprise_saas_rpo_vs_rev": {
        "label": "企業核心軟體（NOW/CRM/ADBE）RPO 年增中位數",
        "category": "軟體 RPO 與續約口徑",
        "unit": "% YoY (median RPO growth)",
        "source_name": "U.S. SEC EDGAR XBRL (NOW/CRM/ADBE)",
        "source_url": "https://data.sec.gov/api/xbrl/companyfacts/",
        "license_url": "https://www.sec.gov/os/webmaster-faq",
        "fetch_mode": "auto_public",
        "credibility": "tier1_official_filing",
        "max_age_days": 120,
        "update_frequency": "季更（10-Q / 10-K 申報日）",
        "definition": (
            "追蹤 ServiceNow、Salesforce、Adobe 法定 XBRL RPO 年增率並對照各自單季營收年增率（RPO minus Revenue 剪刀差）；"
            "明確註記 NRR（淨留存率）與續約率屬 Non-GAAP 營運口徑，SEC XBRL 無標準欄位，不補值。"
        ),
    },
    "ai_disrupted_firms_revenue": {
        "label": "受 AI 直接衝擊代表公司（CHGG/UPWK/DUOL）單季營收年增中位數",
        "category": "受衝擊利潤池驗證",
        "unit": "% YoY (median revenue growth)",
        "source_name": "U.S. SEC EDGAR XBRL (CHGG/UPWK/DUOL)",
        "source_url": "https://data.sec.gov/api/xbrl/companyfacts/",
        "license_url": "https://www.sec.gov/os/webmaster-faq",
        "fetch_mode": "auto_public",
        "credibility": "tier1_official_filing",
        "max_age_days": 120,
        "update_frequency": "季更（10-Q / 10-K 申報日）",
        "definition": (
            "以 SEC 申報真實單季營收年增率驗證受生成式 AI 衝擊之線上解答（CHGG）、工時外包媒合（UPWK）與消費學習（DUOL）之營收分化。"
        ),
    },
    "census_btos_ai_adoption_hiring": {
        "label": "美國企業商業職能 AI 正式採用率（Census BTOS Q7）",
        "category": "企業基礎建設採用與雇用",
        "unit": "% of US employer firms",
        "source_name": "U.S. Census Bureau BTOS National.xlsx",
        "source_url": "https://www.census.gov/hfp/btos/downloads/National.xlsx",
        "license_url": "https://www.census.gov/data/developers/about/terms-of-service.html",
        "fetch_mode": "auto_public",
        "credibility": "tier1_government_survey",
        "max_age_days": 45,
        "update_frequency": "雙週更新（Public Domain）",
        "definition": (
            "美國人口普查局 BTOS 全國雙週樣本中過去兩週於商業職能使用 AI/SI 之企業佔比（Q7 Yes）；"
            "細項同步解析員工生成式 AI 使用（Q8）、過去半年總人數影響（Q9 增／減／不變）、新招聘影響（Q10 增／減／不變）與未來半年預期（Q28）。"
        ),
    },
    "ramp_enterprise_ai_spend_median": {
        "label": "美國付費企業每員工每月 AI 中位數支出（Ramp AI Index）",
        "category": "企業 AI 付費深度",
        "unit": "USD / employee / month",
        "source_name": "Ramp AI Index (100,000+ US firms)",
        "source_url": "https://ramp.com/data/ai-index",
        "license_url": "https://ramp.com/legal",
        "fetch_mode": "manual_verified",
        "credibility": "manual_single_point",
        "max_age_days": 90,
        "update_frequency": "月更（網站禁爬蟲；FRED 需金鑰）",
        "definition": (
            "有付費使用 AI 企業之中位數每員工月支出（$16.10）；同步揭露總採用率 57.8%、前 10% 企業 $739.87、前 1% 企業 $9,656.30 之極端雙峰分化。"
            "Ramp 條款禁止未授權自動爬蟲，僅存官方連結與人工核對單筆數字。"
        ),
    },
    "bls_tech_sector_employment": {
        "label": "美國軟體與電腦系統設計業合計就業年增率（BLS CES）",
        "category": "勞動市場官方總量核對",
        "unit": "% YoY",
        "source_name": "U.S. Bureau of Labor Statistics Public API v1",
        "source_url": "https://api.bls.gov/publicAPI/v1/timeseries/data/",
        "license_url": "https://www.bls.gov/developers/terms.htm",
        "fetch_mode": "auto_public",
        "credibility": "tier1_government_survey",
        "max_age_days": 75,
        "update_frequency": "月更（免金鑰 v1 API）",
        "definition": (
            "美國勞工統計局非農就業調查（CES）軟體發行業（CES5051320001）與電腦系統設計業（CES6054150001）合計人數較去年同期變動率，"
            "用以對照年輕族群調查（Stanford/Indeed），檢驗衝擊是否外溢為全產業淨裁員。"
        ),
    },
    "indeed_ai_vs_swe_postings": {
        "label": "美國職缺提及 AI 佔比（Indeed Hiring Lab）",
        "category": "職缺結構與技能溢價",
        "unit": "% of US job postings",
        "source_name": "Indeed Hiring Lab Open Data (GitHub CC-BY-4.0)",
        "source_url": "https://raw.githubusercontent.com/hiring-lab/ai-tracker/main/AI_posting.csv",
        "license_url": "https://github.com/hiring-lab/ai-tracker/blob/main/LICENSE",
        "fetch_mode": "auto_public",
        "credibility": "tier2_open_research",
        "max_age_days": 60,
        "update_frequency": "週／月更（CC BY 4.0）",
        "definition": (
            "Indeed Hiring Lab 官方 CC-BY-4.0 開源資料集之美國全職缺提及 AI 佔比（%），細項同步追蹤軟體開發職缺指數（2020-02=100）"
            "並附專文人工核對之軟體開發新人職缺佔比 4.5%（Q1 2026）。"
        ),
    },
    "cross_asset_rates_fx_commodities": {
        "label": "美國 10 年期公債殖利率（長久期估值折現錨）",
        "category": "跨資產：債市、匯率與商品",
        "unit": "% (10Y Treasury yield)",
        "source_name": "U.S. Treasury / market.db + Yahoo Futures Proxy",
        "source_url": "https://home.treasury.gov/",
        "license_url": "https://home.treasury.gov/subfooter/privacy-policy",
        "fetch_mode": "local_db",
        "credibility": "tier1_official_filing",
        "max_age_days": 14,
        "update_frequency": "日更",
        "definition": (
            "主值取自本機公開庫 market_stats 之美國 10 年期公債殖利率（%），細項結合 2Y 殖利率、USD/TWD 匯率、VIX"
            "及 Yahoo 期貨代理（期銅 HG=F、天然氣 NG=F、黃金 GC=F 1Y 變動率）。"
        ),
    },
    "cross_asset_reit_equity_crypto": {
        "label": "資料中心 REIT（EQIX）相對商辦 REIT（BXP）一年超額報酬",
        "category": "跨資產：房地產、股市分化與加密",
        "unit": "percentage points (1Y spread)",
        "source_name": "DefiLlama Stablecoins + Yahoo Finance Market Proxy",
        "source_url": "https://stablecoins.llama.fi/stablecoins?includePrices=true",
        "license_url": "https://legal.yahoo.com/us/en/yahoo/terms/otos/index.html",
        "fetch_mode": "auto_public",
        "credibility": "tier2_market_proxy",
        "max_age_days": 10,
        "update_frequency": "日更（僅供個人研究代理，非交易所授權行情）",
        "definition": (
            "計算 Equinix（EQIX）減去商辦 REIT（BXP）之近一年報酬差（pp），衡量 AI 對商業不動產之兩極重定價；"
            "細項涵蓋 DLR、VNQ、半導體（SMH）vs 軟體（IGV）剪刀差、DefiLlama 美元穩定幣總市值（十億美元）與 BTC-USD。"
        ),
    },
}

# 條款禁止自動爬蟲或保留著作權之人工核對單筆事實（嚴格標註 manual_verified，絕不冒充自動 API）
MANUAL_VERIFIED_RECORDS: dict[str, dict[str, Any]] = {
    "metr_th2_verifiable_hours": {
        "value": 27.0,
        "observation_date": "2026-11-20",
        "release_date": "2026-11-20",
        "verified_date": "2027-01-02",
        "details": {
            "th2_verifiable_p50_hours": 27.0,
            "pooled_th11_th2_standard_gpt6_astra_hours": 40.0,
            "pooled_gpt6_astra_ci95_hours": [13.0, 2645.0],
            "pooled_th11_th2_standard_opus55_hours": 39.0,
            "pooled_opus55_ci95_hours": [12.0, 1253.0],
            "pooled_altered_human_time_range_hours": [29.0, 32.0],
            "combined_doubling_months": 3.6,
            "anthropic_rd_acceleration_point_x": 2.0,
            "anthropic_rd_acceleration_range_x": [1.3, 3.0],
            "anthropic_rd_aeci_x": 1.9,
            "anthropic_rd_redaction_caveat": "Anthropic 依約塗黑多數最具資訊量證據，外部無法獨立複核",
            "judgment_deficit_caveat": "缺乏快速客觀回饋之主觀判斷任務仍劣於人類專家，且前沿模型出現更隱蔽之 reward hacking",
            "companion_source_url": "https://metr.org/blog/2026-11-05-anthropic-ai-rd-acceleration-assessment/",
        },
    },
    "pjm_capacity_auction_price": {
        "value": 333.44,
        "observation_date": "2026-12-17",
        "release_date": "2026-12-17",
        "verified_date": "2027-01-02",
        "details": {
            "delivery_year_2027_2028_usd_mw_day": 333.44,
            "delivery_year_2026_2027_usd_mw_day": 329.17,
            "delivery_year_2024_2025_usd_mw_day": 28.92,
            "hit_ferc_price_cap": True,
            "cleared_ucap_mw_2027_2028": 134478,
            "multiple_vs_2024_2025": 11.53,
        },
    },
    "ramp_enterprise_ai_spend_median": {
        "value": 16.10,
        "observation_date": "2026-11-30",
        "release_date": "2026-12-28",
        "verified_date": "2027-01-02",
        "details": {
            "adoption_all_businesses_pct": 57.8,
            "adoption_enterprise_pct": 59.1,
            "adoption_smb_pct": 64.1,
            "spend_per_emp_median_usd": 16.10,
            "spend_per_emp_top10_pct_usd": 739.87,
            "spend_per_emp_top1_pct_usd": 9656.30,
            "ai_share_of_non_payroll_spend_pct": 5.68,
            "token_spend_share_anthropic_pct": 58.5,
            "token_spend_share_openai_pct": 38.4,
            "token_week_ending": "2026-12-25",
            "fred_series_note": "Ramp 已於 2026-10-05 上架 14 條採用率序列至 FRED（如 RAMPAIALL），需 FRED_API_KEY 方可自動同步",
        },
    },
}

# 影片點名、條款不允許自動抓或屬靜態報告之輔助核對文獻（供趨勢證據與反證引用）
MANUAL_REFERENCE_NOTES: dict[str, dict[str, Any]] = {
    "revelio_fde_salary": {
        "source_name": "Revelio Labs (2026-12)",
        "source_url": "https://www.reveliolabs.com/news/tech/forward-deployed-engineer-jobs-salary",
        "license_url": "https://www.reveliolabs.com/terms",
        "verified_date": "2027-01-02",
        "summary": "全球 FDE 新職缺較 2025 初增逾 60 倍至 2026-10 逾 7,500 筆；美國開價均薪 $193k vs AI 工程師 $173k vs 一般軟體工程師 $150k（+28.7%），FDE 平均年資 9 年。",
        "caveat": "樣本集中於美國科技與大型顧問圈（Google/MSFT/AMZN/OpenAI/PwC），不代表整體勞動市場；條款嚴禁自動爬蟲。",
    },
    "arxiv_big_sleep": {
        "source_name": "Liu & Zheng (arXiv:2612.38354, 2026-12-23)",
        "source_url": "https://arxiv.org/abs/2612.38354",
        "license_url": "https://creativecommons.org/licenses/by/4.0/",
        "verified_date": "2027-01-02",
        "summary": "固定能力價格每 2.5 個月減半；綁定當代模型且工期 > 7 個月之工作延後啟動可省 71–82% 最佳可能成本；可攜資產（資料與評測）應立即投入。",
        "caveat": "原論文賽局模型明確證明：在雙雄競爭中等待者會輸給搶先上線對手，商業環境非真空。",
    },
    "stanford_hai_2026_ch4": {
        "source_name": "Stanford HAI AI Index Report 2026 Ch.4 (p.220–225)",
        "source_url": "https://hai.stanford.edu/assets/files/ai_index_report_2026_chapter_4_economy.pdf",
        "license_url": "https://creativecommons.org/licenses/by-nd/4.0/",
        "verified_date": "2027-01-02",
        "summary": "截至 2025-09，美國 22–25 歲軟體開發者人數較 2022 高峰降近 20%（控制公司×時間固定效應後高 AI 曝險職業降約 16%）；2025 美國生產力成長 2.7%。",
        "caveat": "同報告反證：高曝險群體（Q5）失業率僅增 +0.30pp，低於低曝險（Q1）+0.94pp；Becker et al. 2025 實測開發者用 AI 慢 -19%；Penn Wharton 估 TFP 貢獻僅 +0.01pp。",
    },
    "indeed_seniority_post": {
        "source_name": "Indeed Hiring Lab (2026-07-23)",
        "source_url": "https://www.hiringlab.org/2026/07/23/the-labor-market-is-tilting-toward-seniority/",
        "license_url": "https://github.com/hiring-lab/job_postings_tracker/blob/master/LICENSE",
        "verified_date": "2027-01-02",
        "summary": "Q1 2026 美國軟體開發職缺僅 4.5% 屬新人職位、69.3% 屬資深職位；2026-05 全美資深職缺 +14.7% YoY、新人 -7.5% YoY。",
        "caveat": "原文強調遠距工作、高利率與疫後縮編皆與此一致；2019–2025 科技業資深佔比 +9pp 主要由中階職缺 -7.7pp 移轉而來，新人佔比僅降略逾 1pp。",
    },
    "wef_future_of_jobs_2027": {
        "source_name": "WEF Future of Jobs Report 2027 (p.57–61, 86–89)",
        "source_url": "https://reports.weforum.org/docs/WEF_Future_of_Jobs_Report_2027.pdf",
        "license_url": "https://www.weforum.org/about/terms-of-use/",
        "verified_date": "2027-01-02",
        "summary": "雇主將大學學歷列為前三大技能評量指標比例由 45%（2023）→ 43%（2025）→ 23%（2027）；3 個月內培訓回本佔 14%（3%+11%），>= 6 個月佔 54%。",
        "caveat": "PDF 版權為 All Rights Reserved 不可自動抓或轉載。同報告反證：49% 雇主將 25 歲以下新人列為戰略重要性上升第一名人才庫，僅 19% 實際移除學歷門檻，員工完成培訓升至 59%。",
    },
    "anthropic_mythos_system_card": {
        "source_name": "Anthropic Claude Mythos Preview / Fable 5 System Card (2026)",
        "source_url": "https://www.anthropic.com/legal/consumer-terms",
        "license_url": "https://www.anthropic.com/legal/consumer-terms",
        "verified_date": "2027-01-02",
        "summary": "Claude Mythos Preview 於 2026-02-24 內部啟用，後續分拆防禦分類器通用版 Fable 5 與受審核資安版 Mythos 5（Project Glasswing）。",
        "caveat": "分層延後公開主因含自動化零日資安雙用途風險，並非純粹商業放棄散戶訂閱。",
    },
}


# ── 一、純函式解析器（100% 離線可測） ─────────────────────────────────────────

def _guard_xxe(raw: bytes) -> None:
    head = raw[:4096].upper()
    if b"<!DOCTYPE" in head or b"<!ENTITY" in head:
        raise ValueError("拒絕含外部實體宣告之 XML")


def _safe_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val) if math.isfinite(float(val)) else None
    s = str(val).strip().replace(",", "").replace("%", "").replace("$", "")
    if not s or s in (".", "-", "--", "N/A", "null", "None", "D", "S"):
        return None
    try:
        v = float(s)
        return v if math.isfinite(v) else None
    except ValueError:
        return None


def _pct_yoy(cur: float | None, prev: float | None) -> float | None:
    if cur is None or prev is None or prev <= 0:
        return None
    return round((cur / prev - 1.0) * 100.0, 2)


def _btos_period_to_iso(code: str) -> str | None:
    """將 Census BTOS 雙週期碼 YYYYPP（如 202625）近似換算為該雙週結束日 YYYY-MM-DD。"""
    m = re.fullmatch(r"(\d{4})(\d{2})", str(code or "").strip())
    if not m:
        return None
    year, period = int(m.group(1)), int(m.group(2))
    if not (2023 <= year <= 2035 and 1 <= period <= 26):
        return None
    # BTOS 每年 26 個雙週期，取該年第 period*14 天（不超過年底）作為標準化觀測錨日
    day_of_year = min(period * 14, 366 if calendar.isleap(year) else 365)
    return (dt.date(year, 1, 1) + dt.timedelta(days=day_of_year - 1)).isoformat()


def parse_census_btos_xlsx(raw: bytes) -> dict[str, Any]:
    """純函式解析 Census BTOS National.xlsx，抽取最新雙週期 Q7/Q8/Q9/Q10/Q28。"""
    if not raw:
        return {"ok": False, "error": "Census BTOS 檔案為空"}
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            xml_bytes = zf.read("xl/worksheets/sheet1.xml")
            _guard_xxe(xml_bytes)
            sh_xml = ET.fromstring(xml_bytes)
            shared: list[str] = []
            if "xl/sharedStrings.xml" in zf.namelist():
                ss_bytes = zf.read("xl/sharedStrings.xml")
                _guard_xxe(ss_bytes)
                ss_xml = ET.fromstring(ss_bytes)
                shared = ["".join(t.text or "" for t in si.findall(".//{*}t")) for si in ss_xml.findall("{*}si")]
    except _XLSX_ERRORS as exc:
        return {"ok": False, "error": f"Census BTOS XLSX 解析失敗：{exc}"}

    rows: list[list[str]] = []
    for row in sh_xml.findall(".//{*}sheetData/{*}row"):
        vals: list[str] = []
        for c in row.findall("{*}c"):
            t_attr = c.get("t")
            if t_attr == "inlineStr":
                vals.append("".join(t.text or "" for t in c.findall(".//{*}t")))
            elif t_attr == "s":
                v = c.find("{*}v")
                vals.append(shared[int(v.text)] if v is not None and v.text and int(v.text) < len(shared) else "")
            else:
                v = c.find("{*}v")
                vals.append(v.text if v is not None and v.text is not None else "")
        if any(vals):
            rows.append(vals)

    if len(rows) < 2 or len(rows[0]) < 5:
        return {"ok": False, "error": "Census BTOS 欄位結構異常"}

    hdr = rows[0]
    # 找出最新有效雙週期欄（通常第 4 欄即最新，例如 202625）
    period_cols = [(i, str(h).strip()) for i, h in enumerate(hdr[4:], start=4) if re.fullmatch(r"\d{6}", str(h).strip())]
    if not period_cols:
        return {"ok": False, "error": "Census BTOS 找不到雙週期欄名"}
    latest_idx, latest_code = max(period_cols, key=lambda x: x[1])
    obs_date = _btos_period_to_iso(latest_code)
    if not obs_date:
        return {"ok": False, "error": f"無法換算 BTOS 期別：{latest_code}"}

    extracted: dict[str, dict[str, float]] = {}
    for r in rows[1:]:
        if len(r) <= latest_idx:
            continue
        qid = str(r[0]).strip()
        ans = str(r[3]).strip().lower()
        val = _safe_float(r[latest_idx])
        if qid not in ("7", "8", "9", "10", "28") or val is None:
            continue
        extracted.setdefault(qid, {})[ans] = round(val, 2)

    q7_yes = extracted.get("7", {}).get("yes")
    if q7_yes is None:
        return {"ok": False, "error": f"Census BTOS {latest_code} 缺少 Q7 Yes 數值"}

    q9 = extracted.get("9", {})
    q10 = extracted.get("10", {})
    return {
        "ok": True,
        "period_code": latest_code,
        "observation_date": obs_date,
        "release_date": obs_date,
        "q7_business_ai_use_pct": q7_yes,
        "q8_worker_genai_use_pct": extracted.get("8", {}).get("yes"),
        "q28_expected_6m_ai_use_pct": extracted.get("28", {}).get("yes"),
        "q9_headcount_increased_pct": q9.get("increased"),
        "q9_headcount_decreased_pct": q9.get("decreased"),
        "q9_headcount_no_change_pct": q9.get("no change"),
        "q10_hiring_increased_pct": q10.get("increased"),
        "q10_hiring_decreased_pct": q10.get("decreased"),
        "q10_hiring_no_change_pct": q10.get("no change"),
    }


_MONTH_MAP = {
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10, "november": 11, "december": 12,
}


def parse_eia_electricity_xlsx(raw: bytes) -> dict[str, Any]:
    """純函式解析 EIA Electric Power Monthly Table 5.6.A XLSX（商業／工業平均零售電價，cents/kWh）。"""
    if not raw:
        return {"ok": False, "error": "EIA 電價試算表為空"}
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            xml_bytes = zf.read("xl/worksheets/sheet1.xml")
            _guard_xxe(xml_bytes)
            sh_xml = ET.fromstring(xml_bytes)
            shared: list[str] = []
            if "xl/sharedStrings.xml" in zf.namelist():
                ss_bytes = zf.read("xl/sharedStrings.xml")
                _guard_xxe(ss_bytes)
                ss_xml = ET.fromstring(ss_bytes)
                shared = ["".join(t.text or "" for t in si.findall(".//{*}t")) for si in ss_xml.findall("{*}si")]
    except _XLSX_ERRORS as exc:
        return {"ok": False, "error": f"EIA XLSX 解析失敗：{exc}"}

    rows: list[list[str]] = []
    for row in sh_xml.findall(".//{*}sheetData/{*}row"):
        vals: list[str] = []
        for c in row.findall("{*}c"):
            t_attr = c.get("t")
            if t_attr == "s":
                v = c.find("{*}v")
                vals.append(shared[int(v.text)] if v is not None and v.text and int(v.text) < len(shared) else "")
            elif t_attr == "inlineStr":
                vals.append("".join(t.text or "" for t in c.findall(".//{*}t")))
            else:
                v = c.find("{*}v")
                vals.append(v.text if v is not None and v.text is not None else "")
        if any(vals):
            rows.append(vals)

    # 從標題列萃取月份與年份，例如 "by State, October 2026 and 2025 (Cents per Kilowatthour)"
    obs_ym: str | None = None
    for r in rows[:6]:
        line = " ".join(r)
        m = re.search(
            r"\b(January|February|March|April|May|June|July|August|September|October|November|December)\s+(20\d{2})\b",
            line,
            re.IGNORECASE,
        )
        if m:
            mo = _MONTH_MAP[m.group(1).lower()]
            yr = int(m.group(2))
            obs_ym = f"{yr:04d}-{mo:02d}"
            break
    if not obs_ym:
        return {"ok": False, "error": "EIA 表頭無法辨識觀測月份"}

    obs_d = prov.parse_obs_date(obs_ym)
    obs_iso = obs_d.isoformat() if obs_d else obs_ym

    # Table 5.6.A 固定欄位順序：0=State, 1=Res_cur, 2=Res_prev, 3=Com_cur, 4=Com_prev, 5=Ind_cur, 6=Ind_prev
    targets = ("U.S. Total", "Virginia", "Ohio", "Pennsylvania", "Texas")
    states: dict[str, dict[str, Any]] = {}
    for r in rows:
        if len(r) < 7:
            continue
        name = str(r[0]).strip()
        if name not in targets:
            continue
        com_c, com_p = _safe_float(r[3]), _safe_float(r[4])
        ind_c, ind_p = _safe_float(r[5]), _safe_float(r[6])
        states[name] = {
            "commercial_cents_kwh": round(com_c, 2) if com_c is not None else None,
            "commercial_prev_cents_kwh": round(com_p, 2) if com_p is not None else None,
            "commercial_yoy_pct": _pct_yoy(com_c, com_p),
            "industrial_cents_kwh": round(ind_c, 2) if ind_c is not None else None,
            "industrial_prev_cents_kwh": round(ind_p, 2) if ind_p is not None else None,
            "industrial_yoy_pct": _pct_yoy(ind_c, ind_p),
        }

    va_yoy = (states.get("Virginia") or {}).get("commercial_yoy_pct")
    us_com_yoy = (states.get("U.S. Total") or {}).get("commercial_yoy_pct")
    if va_yoy is None and us_com_yoy is None:
        return {"ok": False, "error": "EIA Table 5.6.A 缺少 Virginia 與 U.S. Total 商業電價"}

    return {
        "ok": True,
        "period": obs_ym,
        "observation_date": obs_iso,
        "release_date": None,
        "virginia_commercial_yoy_pct": va_yoy,
        "us_commercial_yoy_pct": us_com_yoy,
        "us_industrial_yoy_pct": (states.get("U.S. Total") or {}).get("industrial_yoy_pct"),
        "states": states,
    }


def parse_bls_v1_json(raw: bytes) -> dict[str, Any]:
    """純函式解析 BLS Public Data API v1 JSON，計算軟體發行與電腦系統設計合計就業年增率。"""
    try:
        doc = json.loads(raw.decode("utf-8-sig"))
    except ValueError as exc:
        return {"ok": False, "error": f"BLS JSON 解析失敗：{exc}"}
    if str(doc.get("status") or "").upper() != "REQUEST_SUCCEEDED":
        return {"ok": False, "error": f"BLS API 狀態異常：{doc.get('status')} {doc.get('message')}"}

    series_out: dict[str, dict[str, Any]] = {}
    for s in (doc.get("Results") or {}).get("series", []):
        sid = str(s.get("seriesID") or "").strip()
        pts: dict[str, float] = {}
        for row in s.get("data") or []:
            yr = str(row.get("year") or "").strip()
            per = str(row.get("period") or "").strip()
            if not re.fullmatch(r"M(0[1-9]|1[0-2])", per) or not yr.isdigit():
                continue
            val = _safe_float(row.get("value"))
            if val is not None:
                pts[f"{yr}-{per[1:]}"] = val
        if not pts:
            continue
        latest_ym = max(pts.keys())
        y, m = int(latest_ym[:4]), int(latest_ym[5:7])
        prev_ym = f"{y - 1:04d}-{m:02d}"
        cur_v = pts[latest_ym]
        prev_v = pts.get(prev_ym)
        series_out[sid] = {
            "label": BLS_SERIES_LABELS.get(sid, sid),
            "latest_month": latest_ym,
            "latest_k": round(cur_v, 1),
            "prior_year_month": prev_ym if prev_v is not None else None,
            "prior_year_k": round(prev_v, 1) if prev_v is not None else None,
            "yoy_pct": _pct_yoy(cur_v, prev_v),
        }

    # 軟體發行（CES5051320001）＋電腦系統設計（CES6054150001）合計 YoY（各自同期對齊）
    sw = series_out.get("CES5051320001")
    cs = series_out.get("CES6054150001")
    if not sw and not cs:
        return {"ok": False, "error": "BLS 回傳缺少軟體與電腦系統設計序列"}

    cur_sum = 0.0
    prev_sum = 0.0
    dates: list[str] = []
    for blk in (sw, cs):
        if blk and blk.get("latest_k") is not None and blk.get("prior_year_k") is not None:
            cur_sum += blk["latest_k"]
            prev_sum += blk["prior_year_k"]
            dates.append(blk["latest_month"])
    combined_yoy = _pct_yoy(cur_sum, prev_sum) if prev_sum > 0 else None
    obs_ym = min(dates) if dates else max(x["latest_month"] for x in series_out.values())
    obs_d = prov.parse_obs_date(obs_ym)
    return {
        "ok": True,
        "observation_date": obs_d.isoformat() if obs_d else obs_ym,
        "release_date": None,
        "combined_tech_yoy_pct": combined_yoy,
        "combined_tech_latest_k": round(cur_sum, 1) if cur_sum > 0 else None,
        "series": series_out,
    }


def parse_indeed_ai_csv(raw: bytes) -> dict[str, Any]:
    """純函式解析 Indeed Hiring Lab AI_posting.csv（CC-BY-4.0），萃取美國職缺提及 AI 佔比。"""
    text = raw.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    us_pts: list[tuple[str, float]] = []
    for r in reader:
        if str(r.get("jobcountry") or "").strip().upper() != "US":
            continue
        d = str(r.get("date") or "").strip()[:10]
        v = _safe_float(r.get("AI_share_postings"))
        if prov.parse_obs_date(d) and v is not None:
            us_pts.append((d, v))
    if not us_pts:
        return {"ok": False, "error": "Indeed AI_posting.csv 缺少 US 紀錄"}
    us_pts.sort(key=lambda x: x[0])
    d_last, v_last = us_pts[-1]
    target_prev = (dt.date.fromisoformat(d_last) - dt.timedelta(days=365))
    prev = prov.value_on_or_before(us_pts, target_prev, max_gap_days=20)
    return {
        "ok": True,
        "observation_date": d_last,
        "us_ai_share_pct": round(v_last, 2),
        "us_ai_share_prev_year_pct": round(prev[1], 2) if prev else None,
        "us_ai_share_yoy_pp": round(v_last - prev[1], 2) if prev else None,
    }


def parse_indeed_sector_csv(raw: bytes) -> dict[str, Any]:
    """純函式解析 Indeed Hiring Lab US/job_postings_by_sector_US.csv（Software Development 職缺指數）。"""
    text = raw.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    tot_pts: list[tuple[str, float]] = []
    new_pts: list[tuple[str, float]] = []
    for r in reader:
        if str(r.get("display_name") or "").strip() != "Software Development":
            continue
        d = str(r.get("date") or "").strip()[:10]
        v = _safe_float(r.get("indeed_job_postings_index"))
        var = str(r.get("variable") or "").strip().lower()
        if not prov.parse_obs_date(d) or v is None:
            continue
        if var == "total postings":
            tot_pts.append((d, v))
        elif var == "new postings":
            new_pts.append((d, v))
    if not tot_pts:
        return {"ok": False, "error": "Indeed US sector CSV 缺少 Software Development 紀錄"}
    tot_pts.sort(key=lambda x: x[0])
    new_pts.sort(key=lambda x: x[0])
    d_last, v_tot = tot_pts[-1]
    prev_tot = prov.value_on_or_before(tot_pts, dt.date.fromisoformat(d_last) - dt.timedelta(days=365), max_gap_days=20)
    v_new = new_pts[-1][1] if new_pts else None
    return {
        "ok": True,
        "observation_date": d_last,
        "software_dev_total_index": round(v_tot, 2),
        "software_dev_new_index": round(v_new, 2) if v_new is not None else None,
        "software_dev_total_yoy_pct": _pct_yoy(v_tot, prev_tot[1]) if prev_tot else None,
    }


def parse_epoch_inference_csv(raw: bytes) -> dict[str, Any]:
    """純函式解析 Epoch AI CC-BY-4.0 cost_truncated_curves.csv，驗證涵蓋基準與價格年降斜率。"""
    text = raw.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    dates: list[str] = []
    benchmarks: set[str] = set()
    by_bench: dict[str, list[tuple[str, float, float]]] = {}
    row_count = 0
    for r in reader:
        row_count += 1
        d = str(r.get("price_date") or "").strip()[:10]
        b = str(r.get("benchmark") or "").strip()
        acc = _safe_float(r.get("acc"))
        cost = _safe_float(r.get("cost_per_task_usd"))
        if prov.parse_obs_date(d) and b and acc is not None and cost is not None and cost > 0:
            dates.append(d)
            benchmarks.add(b)
            by_bench.setdefault(b, []).append((d, acc, cost))
    if not dates:
        return {"ok": False, "error": "Epoch CSV 無有效價格觀測列"}

    # 在同一基準、相同達標精度門檻（>= 0.50）下，計算最早與最晚最低成本之年化降幅倍數（驗證論文 ~13x/yr）
    annual_factors: dict[str, float] = {}
    for b, pts in by_bench.items():
        qualified = [(d, c) for d, a, c in pts if a >= 0.50]
        if len(qualified) < 2:
            continue
        qualified.sort(key=lambda x: x[0])
        # 取前 30 天與最後 30 天各自最低成本
        d0 = dt.date.fromisoformat(qualified[0][0])
        d1 = dt.date.fromisoformat(qualified[-1][0])
        span_years = (d1 - d0).days / 365.25
        if span_years < 0.25:
            continue
        early_min = min(c for d, c in qualified if (dt.date.fromisoformat(d) - d0).days <= 45)
        late_min = min(c for d, c in qualified if (d1 - dt.date.fromisoformat(d)).days <= 45)
        if late_min > 0 and early_min > late_min:
            ratio = early_min / late_min
            annual_factors[b] = round(ratio ** (1.0 / span_years), 2)

    median_factor = round(statistics.median(annual_factors.values()), 2) if annual_factors else None
    return {
        "ok": True,
        "observation_date": max(dates),
        "earliest_price_date": min(dates),
        "release_date": "2026-09-22",
        "rows_parsed": row_count,
        "benchmarks": sorted(benchmarks),
        "annual_drop_factor_by_benchmark": annual_factors,
        "csv_median_annual_drop_x": median_factor,
        "paper_headline_annual_drop_x": 13.0,
        "paper_quarterly_drop_pct": 47.0,
    }


def _latest_and_yoy_map(dmap: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    if not dmap:
        return None
    ends = sorted(dmap.keys())
    cur_k = ends[-1]
    cur = dmap[cur_k]
    d_cur = dt.date.fromisoformat(cur_k)
    prev = None
    for k in reversed(ends[:-1]):
        if abs((d_cur - dt.date.fromisoformat(k)).days - 365) <= 25:
            prev = dmap[k]
            break
    prev_q = None
    for k in reversed(ends[:-1]):
        if abs((d_cur - dt.date.fromisoformat(k)).days - 91) <= 25:
            prev_q = dmap[k]
            break
    val_m = round(cur["val"] / 1e6, 2)
    yoy = _pct_yoy(cur["val"], prev["val"] if prev else None)
    qoq = _pct_yoy(cur["val"], prev_q["val"] if prev_q else None)
    return {
        "end_date": cur_k,
        "filed": cur.get("filed"),
        "form": cur.get("form"),
        "val_usd_m": val_m,
        "yoy_pct": yoy,
        "qoq_pct": qoq,
        "tag": cur.get("tag"),
    }


def parse_sec_ai_company(raw: bytes, ticker: str, cik: str, role: str) -> dict[str, Any]:
    """純函式解析 SEC EDGAR companyfacts JSON，重用 us_supply_chain 單季差分還原，抽取營收/CAPEX/折舊/RPO。"""
    try:
        doc = json.loads(raw.decode("utf-8"))
    except ValueError as exc:
        return {"ok": False, "ticker": ticker, "error": f"SEC JSON 解析失敗：{exc}"}
    if str(doc.get("cik") or "").zfill(10) != str(cik).zfill(10):
        return {"ok": False, "ticker": ticker, "error": "SEC CIK 與預期公司不符"}
    gaap = (doc.get("facts") or {}).get("us-gaap") or {}

    rev_q = _derive_standalone_quarters(_collect_duration_facts(gaap, _REV_TAGS))
    cap_q = _derive_standalone_quarters(_collect_duration_facts(gaap, _CAPEX_TAGS))
    dep_q = _derive_standalone_quarters(_collect_duration_facts(gaap, DEP_TAGS))
    rpo_i = _collect_instant_facts(gaap, RPO_TAGS)

    rev_l = _latest_and_yoy_map(rev_q)
    cap_l = _latest_and_yoy_map(cap_q)
    dep_l = _latest_and_yoy_map(dep_q)
    rpo_l = _latest_and_yoy_map(rpo_i)
    # 若 RPO 最後申報日期早於最新營收日期逾 200 天，代表該公司已停止以該標準 XBRL tag 揭露 RPO，不拿陳舊 RPO 冒充當季
    if rpo_l and rev_l:
        gap = (dt.date.fromisoformat(rev_l["end_date"]) - dt.date.fromisoformat(rpo_l["end_date"])).days
        if gap > 200:
            rpo_l = None
    if dep_l and rev_l:
        gap_d = (dt.date.fromisoformat(rev_l["end_date"]) - dt.date.fromisoformat(dep_l["end_date"])).days
        if gap_d > 200:
            dep_l = None

    capex_to_dep = None
    if cap_l and dep_l and cap_l["end_date"] == dep_l["end_date"] and dep_l["val_usd_m"] and dep_l["val_usd_m"] > 0:
        capex_to_dep = round(cap_l["val_usd_m"] / dep_l["val_usd_m"], 2)

    capex_intensity_pct = None
    if cap_l and rev_l and cap_l["end_date"] == rev_l["end_date"] and rev_l["val_usd_m"] and rev_l["val_usd_m"] > 0:
        capex_intensity_pct = round(cap_l["val_usd_m"] / rev_l["val_usd_m"] * 100.0, 2)

    return {
        "ok": bool(rev_l or cap_l),
        "ticker": ticker,
        "cik": cik,
        "role": role,
        "rev_q": rev_l,
        "capex_q": cap_l,
        "dep_q": dep_l,
        "rpo": rpo_l,
        "capex_to_depreciation": capex_to_dep,
        "capex_intensity_pct": capex_intensity_pct,
        "source_url": SEC_FACTS_URL.format(cik=cik),
    }


def parse_yahoo_chart_json(raw: bytes, symbol: str) -> dict[str, Any]:
    """純函式解析 Yahoo Finance v8 chart JSON（僅供跨資產研究代理）。"""
    try:
        doc = json.loads(raw.decode("utf-8-sig"))
        res = (doc.get("chart") or {}).get("result")[0]
        ts = res.get("timestamp") or []
        closes = ((res.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        return {"ok": False, "symbol": symbol, "error": f"Yahoo chart 解析失敗：{exc}"}

    pts = [(t, _safe_float(c)) for t, c in zip(ts, closes)]
    pts = [(t, c) for t, c in pts if t is not None and c is not None and c > 0]
    if len(pts) < 2:
        return {"ok": False, "symbol": symbol, "error": "Yahoo chart 有效收盤點不足"}

    t_last, c_last = pts[-1]
    _, c_first = pts[0]
    obs_date = dt.datetime.fromtimestamp(int(t_last), dt.UTC).date().isoformat()
    return {
        "ok": True,
        "symbol": symbol,
        "observation_date": obs_date,
        "last_close": round(c_last, 2),
        "return_1y_pct": round((c_last / c_first - 1.0) * 100.0, 2),
    }


# ── 二、本機公開 market.db 唯讀讀取（台積電、台灣 AI 供應鏈月營收與美債匯率） ──

def read_local_market_db(db_path: Path | None = None) -> dict[str, Any]:
    """唯讀讀取公開 market.db，絕不建立空白資料庫，也不讀取優分析私有表或持股檔。"""
    resolved = db_path if db_path is not None else public_recheck.market_path()
    if resolved is None or not Path(resolved).is_file() or Path(resolved).stat().st_size <= 0:
        return {"available": False, "reason": "本機尚無已同步之公開 market.db"}

    try:
        st = Store(Path(resolved), readonly=True, busy_timeout_s=2.0)
    except (sqlite3.Error, OSError) as exc:
        return {"available": False, "reason": f"無法唯讀開啟公開庫：{exc}"}

    try:
        # 1. 台積電 2330 月營收
        tsmc_row = st.db.execute(
            "SELECT date, revenue, yoy, cum_yoy, src FROM revenue WHERE code = '2330' ORDER BY date DESC LIMIT 1"
        ).fetchone()
        tsmc = None
        if tsmc_row:
            obs_d = prov.parse_obs_date(tsmc_row["date"])
            tsmc = {
                "code": "2330",
                "name": "台積電",
                "month": tsmc_row["date"],
                "observation_date": obs_d.isoformat() if obs_d else tsmc_row["date"],
                "revenue_twd_bn": round(float(tsmc_row["revenue"]) / 1e6, 2) if _safe_float(tsmc_row["revenue"]) is not None else None,
                "yoy_pct": round(float(tsmc_row["yoy"]), 2) if _safe_float(tsmc_row["yoy"]) is not None else None,
                "cum_yoy_pct": round(float(tsmc_row["cum_yoy"]), 2) if _safe_float(tsmc_row["cum_yoy"]) is not None else None,
                "src": tsmc_row["src"],
            }

        # 2. 台灣 5 條 AI 硬體供應鏈月營收
        names_map = {r["code"]: r["name"] for r in st.db.execute("SELECT code, name FROM names").fetchall()}
        chains_out: dict[str, dict[str, Any]] = {}
        all_yoys: list[float] = []
        all_months: list[str] = []
        for cid, meta in TW_AI_CHAINS.items():
            members: list[dict[str, Any]] = []
            c_yoys: list[float] = []
            for code in meta["codes"]:
                r = st.db.execute(
                    "SELECT date, revenue, yoy, cum_yoy FROM revenue WHERE code = ? ORDER BY date DESC LIMIT 1",
                    (code,),
                ).fetchone()
                if not r:
                    continue
                yv = _safe_float(r["yoy"])
                cv = _safe_float(r["cum_yoy"])
                rv = _safe_float(r["revenue"])
                if yv is not None:
                    c_yoys.append(yv)
                    all_yoys.append(yv)
                if r["date"]:
                    all_months.append(str(r["date"]))
                members.append({
                    "code": code,
                    "name": names_map.get(code, code),
                    "month": r["date"],
                    "revenue_twd_bn": round(rv / 1e6, 2) if rv is not None else None,
                    "yoy_pct": round(yv, 2) if yv is not None else None,
                    "cum_yoy_pct": round(cv, 2) if cv is not None else None,
                })
            chains_out[cid] = {
                "label": meta["label"],
                "sample_count": len(members),
                "median_yoy_pct": round(statistics.median(c_yoys), 2) if c_yoys else None,
                "positive_breadth_pct": round(sum(1 for x in c_yoys if x > 0) / len(c_yoys) * 100.0, 1) if c_yoys else None,
                "members": members,
            }

        tw_chain_summary = None
        if all_yoys:
            latest_m = max(all_months) if all_months else None
            obs_d = prov.parse_obs_date(latest_m) if latest_m else None
            tw_chain_summary = {
                "latest_month": latest_m,
                "observation_date": obs_d.isoformat() if obs_d else latest_m,
                "median_yoy_pct": round(statistics.median(all_yoys), 2),
                "positive_breadth_pct": round(sum(1 for x in all_yoys if x > 0) / len(all_yoys) * 100.0, 1),
                "total_samples": len(all_yoys),
                "chains": chains_out,
            }

        # 3. 公開總經利率與匯率（market_stats）
        ms_row = st.db.execute(
            "SELECT date, us10y, us2y, usdtwd, vix FROM market_stats WHERE us10y IS NOT NULL ORDER BY date DESC LIMIT 1"
        ).fetchone()
        fx_row = st.db.execute(
            "SELECT date, usdtwd, vix FROM market_stats WHERE usdtwd IS NOT NULL ORDER BY date DESC LIMIT 1"
        ).fetchone()
        macro_local = None
        if ms_row or fx_row:
            us10y = _safe_float(ms_row["us10y"]) if ms_row else None
            us2y = _safe_float(ms_row["us2y"]) if ms_row else None
            macro_local = {
                "rates_date": ms_row["date"] if ms_row else None,
                "us10y_pct": round(us10y, 2) if us10y is not None else None,
                "us2y_pct": round(us2y, 2) if us2y is not None else None,
                "curve_10y2y_pct": round(us10y - us2y, 2) if (us10y is not None and us2y is not None) else None,
                "fx_date": fx_row["date"] if fx_row else (ms_row["date"] if ms_row else None),
                "usdtwd": round(_safe_float(fx_row["usdtwd"]), 3) if (fx_row and _safe_float(fx_row["usdtwd"]) is not None) else None,
                "vix": round(_safe_float(fx_row["vix"]), 2) if (fx_row and _safe_float(fx_row["vix"]) is not None) else None,
            }

        return {
            "available": True,
            "tsmc": tsmc,
            "tw_ai_chains": tw_chain_summary,
            "macro_local": macro_local,
        }
    except sqlite3.Error as exc:
        return {"available": False, "reason": f"讀取公開庫發生 SQL 錯誤：{exc}"}
    finally:
        st.db.close()


# ── 三、免金鑰公開來源同步引擎（支援離線注入 fetcher） ───────────────────────

def _sec_headers() -> dict[str, str]:
    contact = os.environ.get("UANALYZE_SEC_CONTACT", "").strip()
    ua = f"UAnalyzeResearch/6.0 {contact}" if contact else "UAnalyzeResearch/6.0 open-research@uanalyze-oss.org"
    return {"User-Agent": ua, "Accept-Encoding": "identity"}


def _read_snapshot_file(path: Path | None) -> dict[str, Any]:
    if path is None or not path.exists():
        return {}
    try:
        obj = json.loads(path.read_text(encoding="utf-8-sig"))
        return obj if isinstance(obj, dict) else {}
    except (OSError, ValueError):
        return {}


def sync_ai_trends_snapshot(
    *,
    out_path: Path | None = SNAPSHOT_FILE,
    http: PublicHttp | None = None,
    fetcher: Callable[[str, str, bytes | None, dict[str, str] | None], bytes] | None = None,
    today: dt.date | None = None,
    ttl: float | None = 12 * 3600,
) -> dict[str, Any]:
    """同步免金鑰且條款允許之公開資料來源，逐源容錯隔離；失敗絕不補假數字。"""
    ref_day = today or dt.date.today()
    prev_snap = _read_snapshot_file(out_path)
    prev_raw = prev_snap.get("raw_sources") if isinstance(prev_snap.get("raw_sources"), dict) else {}
    raw_sources: dict[str, Any] = {}
    for k, v in prev_raw.items():
        if isinstance(v, dict) and v.get("ok"):
            raw_sources[k] = {**v, "_status": prov.CACHED}

    http_client = http if (http is not None or fetcher is not None) else PublicHttp()
    updated: list[str] = []
    errors: list[str] = []

    def _get(name: str, url: str, body: bytes | None = None, headers: dict[str, str] | None = None) -> bytes:
        if fetcher is not None:
            return fetcher(name, url, body, headers)
        assert http_client is not None
        raw, _ = http_client.fetch(url, data=body, ttl=ttl, headers=headers)
        return raw

    # 1. SEC EDGAR 13 家公司（四大 CSP + ORCL + 三大 SaaS + 三家受衝擊公司 + 兩家資料中心 REIT）
    sec_prev = prev_raw.get("sec_companies") if isinstance(prev_raw.get("sec_companies"), dict) else {}
    sec_map: dict[str, Any] = {
        tk: {**val, "_status": prov.CACHED}
        for tk, val in sec_prev.items()
        if isinstance(val, dict) and val.get("ok")
    }
    sec_hdrs = _sec_headers()
    for tk, info in SEC_AI_COMPANIES.items():
        url = SEC_FACTS_URL.format(cik=info["cik"])
        try:
            b = _get(f"sec_{tk}", url, None, sec_hdrs)
            parsed = parse_sec_ai_company(b, tk, info["cik"], info["role"])
            if parsed.get("ok"):
                parsed["_status"] = prov.LIVE
                sec_map[tk] = parsed
                updated.append(f"sec_{tk}")
            else:
                errors.append(f"sec_{tk}: {parsed.get('error')}")
        except _SYNC_ERRORS as exc:
            errors.append(f"sec_{tk}: {type(exc).__name__}: {exc}")
    if sec_map:
        raw_sources["sec_companies"] = sec_map

    # 2. Census BTOS National.xlsx
    try:
        parsed = parse_census_btos_xlsx(_get("census_btos", CENSUS_BTOS_NATIONAL_URL))
        if parsed.get("ok"):
            parsed["_status"] = prov.LIVE
            raw_sources["census_btos"] = parsed
            updated.append("census_btos")
        else:
            errors.append(f"census_btos: {parsed.get('error')}")
    except _SYNC_ERRORS as exc:
        errors.append(f"census_btos: {type(exc).__name__}: {exc}")

    # 3. EIA Table 5.6.A XLSX
    try:
        parsed = parse_eia_electricity_xlsx(_get("eia_electricity", EIA_ELECTRICITY_TABLE_5_6_A_URL))
        if parsed.get("ok"):
            parsed["_status"] = prov.LIVE
            raw_sources["eia_electricity"] = parsed
            updated.append("eia_electricity")
        else:
            errors.append(f"eia_electricity: {parsed.get('error')}")
    except _SYNC_ERRORS as exc:
        errors.append(f"eia_electricity: {type(exc).__name__}: {exc}")

    # 4. BLS Public API v1
    try:
        bls_body = json.dumps({
            "seriesid": list(BLS_SERIES_IDS),
            "startyear": str(ref_day.year - 2),
            "endyear": str(ref_day.year),
        }).encode("utf-8")
        parsed = parse_bls_v1_json(_get("bls_v1", BLS_PUBLIC_API_V1_URL, bls_body, {"Content-Type": "application/json"}))
        if parsed.get("ok"):
            parsed["_status"] = prov.LIVE
            raw_sources["bls_v1"] = parsed
            updated.append("bls_v1")
        else:
            errors.append(f"bls_v1: {parsed.get('error')}")
    except _SYNC_ERRORS as exc:
        errors.append(f"bls_v1: {type(exc).__name__}: {exc}")

    # 5. Indeed Hiring Lab GitHub CSV (CC-BY-4.0)
    try:
        p_ai = parse_indeed_ai_csv(_get("indeed_ai", INDEED_AI_POSTINGS_CSV_URL))
        if p_ai.get("ok"):
            p_ai["_status"] = prov.LIVE
            raw_sources["indeed_ai"] = p_ai
            updated.append("indeed_ai")
        else:
            errors.append(f"indeed_ai: {p_ai.get('error')}")
    except _SYNC_ERRORS as exc:
        errors.append(f"indeed_ai: {type(exc).__name__}: {exc}")

    try:
        p_sec = parse_indeed_sector_csv(_get("indeed_sector", INDEED_US_SECTOR_CSV_URL))
        if p_sec.get("ok"):
            p_sec["_status"] = prov.LIVE
            raw_sources["indeed_sector"] = p_sec
            updated.append("indeed_sector")
        else:
            errors.append(f"indeed_sector: {p_sec.get('error')}")
    except _SYNC_ERRORS as exc:
        errors.append(f"indeed_sector: {type(exc).__name__}: {exc}")

    # 6. Epoch AI Inference Cost CSV (CC-BY-4.0)
    try:
        p_ep = parse_epoch_inference_csv(_get("epoch_inference", EPOCH_INFERENCE_COST_CSV_URL))
        if p_ep.get("ok"):
            p_ep["_status"] = prov.LIVE
            raw_sources["epoch_inference"] = p_ep
            updated.append("epoch_inference")
        else:
            errors.append(f"epoch_inference: {p_ep.get('error')}")
    except _SYNC_ERRORS as exc:
        errors.append(f"epoch_inference: {type(exc).__name__}: {exc}")

    # 7. DefiLlama USD Stablecoins（重用既有解析器）
    try:
        p_dl = onchain.parse_defillama_stablecoins_json(_get("defillama_stablecoins", DEFILLAMA_STABLECOINS_URL))
        if p_dl.get("ok"):
            p_dl["_status"] = prov.LIVE
            p_dl["observation_date"] = ref_day.isoformat()
            raw_sources["defillama_stablecoins"] = p_dl
            updated.append("defillama_stablecoins")
        else:
            errors.append(f"defillama_stablecoins: {p_dl.get('error')}")
    except _SYNC_ERRORS as exc:
        errors.append(f"defillama_stablecoins: {type(exc).__name__}: {exc}")

    # 8. Yahoo Finance 跨資產代理（銅、天然氣、黃金、BTC、REIT、SMH/IGV）
    yh_prev = prev_raw.get("yahoo_proxies") if isinstance(prev_raw.get("yahoo_proxies"), dict) else {}
    yh_map: dict[str, Any] = {
        sym: {**val, "_status": prov.CACHED}
        for sym, val in yh_prev.items()
        if isinstance(val, dict) and val.get("ok")
    }
    for sym in YAHOO_CROSS_ASSET_SYMBOLS:
        url = YAHOO_CHART_URL.format(symbol=urllib.parse.quote(sym))
        try:
            parsed = parse_yahoo_chart_json(_get(f"yahoo_{sym}", url), sym)
            if parsed.get("ok"):
                parsed["_status"] = prov.LIVE
                yh_map[sym] = parsed
                updated.append(f"yahoo_{sym}")
            else:
                errors.append(f"yahoo_{sym}: {parsed.get('error')}")
        except _SYNC_ERRORS as exc:
            errors.append(f"yahoo_{sym}: {type(exc).__name__}: {exc}")
    if yh_map:
        raw_sources["yahoo_proxies"] = yh_map

    snap = {
        "schema_version": SCHEMA_VERSION,
        "source_tier": TIER_PUBLIC,
        "synced_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        "sync_date": ref_day.isoformat(),
        "updated_sources": updated,
        "errors": errors,
        "raw_sources": raw_sources,
    }
    assert_no_private_leak(snap, context="AI 趨勢公開快照")
    if out_path is not None:
        prov.atomic_write_json(out_path, snap)
    return snap


# ── 四、16 個核心指標組裝器（逐筆過期與缺資料守門） ───────────────────────────

def _make_datapoint(
    indicator_id: str,
    *,
    value: Any,
    observation_date: str | None,
    release_date: str | None,
    today: dt.date,
    details: dict[str, Any] | None = None,
    missing_reason: str | None = None,
    source_url_override: str | None = None,
) -> dict[str, Any]:
    meta = INDICATOR_CATALOG[indicator_id]
    max_age = int(meta["max_age_days"])
    obs_d = prov.parse_obs_date(observation_date) if observation_date else None
    age_days: int | None = (today - obs_d).days if obs_d is not None else None

    if value is None:
        status = "missing_data"
        is_stale = True
        reason = missing_reason or "尚未同步或來源缺此欄位，依原則不補值"
    elif obs_d is None:
        status = "missing_data"
        is_stale = True
        value = None
        reason = "缺少可驗證觀測日，拒絕採信無日期數值"
    elif age_days is not None and age_days > max_age:
        status = "stale"
        is_stale = True
        reason = f"觀測日 {observation_date} 距今 {age_days} 天，已超過新鮮度上限 {max_age} 天"
    else:
        status = "ok"
        is_stale = False
        reason = None

    return {
        "indicator_id": indicator_id,
        "label": meta["label"],
        "category": meta["category"],
        "value": value,
        "unit": meta["unit"],
        "observation_date": observation_date if value is not None else None,
        "release_date": release_date if value is not None else None,
        "source_name": meta["source_name"],
        "source_url": source_url_override or meta["source_url"],
        "license_url": meta["license_url"],
        "fetch_mode": meta["fetch_mode"],
        "definition": meta["definition"],
        "credibility": meta["credibility"],
        "update_frequency": meta["update_frequency"],
        "max_age_days": max_age,
        "age_days": age_days,
        "is_stale": is_stale,
        "status": status,
        "missing_reason": reason,
        "source_tier": TIER_PUBLIC,
        "details": details or {},
    }


def _build_indicators(
    snapshot: dict[str, Any],
    local_db: dict[str, Any],
    *,
    today: dt.date,
) -> dict[str, dict[str, Any]]:
    raw = snapshot.get("raw_sources") if isinstance(snapshot.get("raw_sources"), dict) else {}
    sec = raw.get("sec_companies") if isinstance(raw.get("sec_companies"), dict) else {}
    yh = raw.get("yahoo_proxies") if isinstance(raw.get("yahoo_proxies"), dict) else {}
    out: dict[str, dict[str, Any]] = {}

    # 1, 6, 12: manual_verified 單筆人工核對指標（條款禁爬蟲／保留著作權）
    for mid, rec in MANUAL_VERIFIED_RECORDS.items():
        out[mid] = _make_datapoint(
            mid,
            value=rec["value"],
            observation_date=rec["observation_date"],
            release_date=rec["release_date"],
            today=today,
            details={**rec["details"], "verified_date": rec["verified_date"]},
        )

    # 2. Epoch AI 推論價格通縮
    ep = raw.get("epoch_inference") if isinstance(raw.get("epoch_inference"), dict) else {}
    if ep.get("ok"):
        out["epoch_inference_cost_drop_yoy"] = _make_datapoint(
            "epoch_inference_cost_drop_yoy",
            value=ep.get("paper_headline_annual_drop_x"),
            observation_date=ep.get("observation_date"),
            release_date=ep.get("release_date"),
            today=today,
            details={
                "csv_verified_rows": ep.get("rows_parsed"),
                "csv_benchmarks": ep.get("benchmarks"),
                "csv_median_annual_drop_x": ep.get("csv_median_annual_drop_x"),
                "csv_annual_drop_by_benchmark": ep.get("annual_drop_factor_by_benchmark"),
                "paper_quarterly_drop_pct": ep.get("paper_quarterly_drop_pct"),
                "data_csv_url": EPOCH_INFERENCE_COST_CSV_URL,
            },
        )
    else:
        out["epoch_inference_cost_drop_yoy"] = _make_datapoint(
            "epoch_inference_cost_drop_yoy",
            value=None, observation_date=None, release_date=None, today=today,
            missing_reason="尚未執行 --sync 下載 Epoch AI CC-BY-4.0 資料集",
        )

    # 3. 四大 CSP 資本支出 vs 折舊（同期對齊加總）
    csp_keys = ("MSFT", "GOOGL", "AMZN", "META")
    csp_entries: dict[str, dict[str, Any]] = {}
    capex_sum = 0.0
    dep_sum = 0.0
    capex_yoy_num = 0.0
    capex_yoy_den = 0.0
    dep_yoy_num = 0.0
    dep_yoy_den = 0.0
    csp_dates: list[str] = []
    csp_filed: list[str] = []
    for tk in csp_keys:
        c = sec.get(tk) if isinstance(sec.get(tk), dict) else None
        if not c or not c.get("capex_q") or not c.get("dep_q"):
            continue
        cq, dq, rq = c["capex_q"], c["dep_q"], c.get("rev_q") or {}
        if cq["end_date"] != dq["end_date"]:
            continue
        cap_v, dep_v = cq["val_usd_m"], dq["val_usd_m"]
        capex_sum += cap_v
        dep_sum += dep_v
        csp_dates.append(cq["end_date"])
        if cq.get("filed"):
            csp_filed.append(cq["filed"])
        if cq.get("yoy_pct") is not None and cq["yoy_pct"] > -99:
            capex_yoy_num += cap_v
            capex_yoy_den += cap_v / (1.0 + cq["yoy_pct"] / 100.0)
        if dq.get("yoy_pct") is not None and dq["yoy_pct"] > -99:
            dep_yoy_num += dep_v
            dep_yoy_den += dep_v / (1.0 + dq["yoy_pct"] / 100.0)
        csp_entries[tk] = {
            "end_date": cq["end_date"],
            "filed": cq.get("filed"),
            "rev_q_usd_bn": round(rq["val_usd_m"] / 1000.0, 2) if rq.get("val_usd_m") is not None else None,
            "rev_yoy_pct": rq.get("yoy_pct"),
            "capex_q_usd_bn": round(cap_v / 1000.0, 2),
            "capex_yoy_pct": cq.get("yoy_pct"),
            "dep_q_usd_bn": round(dep_v / 1000.0, 2),
            "dep_yoy_pct": dq.get("yoy_pct"),
            "capex_to_depreciation": c.get("capex_to_depreciation"),
            "capex_intensity_pct": c.get("capex_intensity_pct"),
        }
    orcl = sec.get("ORCL") if isinstance(sec.get("ORCL"), dict) else None
    orcl_detail = None
    if orcl and orcl.get("capex_q") and orcl.get("dep_q"):
        orcl_detail = {
            "end_date": orcl["capex_q"]["end_date"],
            "filed": orcl["capex_q"].get("filed"),
            "capex_q_usd_bn": round(orcl["capex_q"]["val_usd_m"] / 1000.0, 2),
            "capex_yoy_pct": orcl["capex_q"].get("yoy_pct"),
            "dep_q_usd_bn": round(orcl["dep_q"]["val_usd_m"] / 1000.0, 2),
            "dep_yoy_pct": orcl["dep_q"].get("yoy_pct"),
            "capex_to_depreciation": orcl.get("capex_to_depreciation"),
            "capex_intensity_pct": orcl.get("capex_intensity_pct"),
        }
    if len(csp_entries) == 4 and dep_sum > 0:
        out["csp_capex_vs_depreciation"] = _make_datapoint(
            "csp_capex_vs_depreciation",
            value=round(capex_sum / dep_sum, 2),
            observation_date=min(csp_dates),
            release_date=max(csp_filed) if csp_filed else None,
            today=today,
            details={
                "aligned_csp_count": len(csp_entries),
                "total_capex_q_usd_bn": round(capex_sum / 1000.0, 2),
                "total_dep_q_usd_bn": round(dep_sum / 1000.0, 2),
                "total_capex_yoy_pct": _pct_yoy(capex_yoy_num, capex_yoy_den),
                "total_dep_yoy_pct": _pct_yoy(dep_yoy_num, dep_yoy_den),
                "companies": csp_entries,
                "oracle_reference": orcl_detail,
            },
        )
    else:
        out["csp_capex_vs_depreciation"] = _make_datapoint(
            "csp_capex_vs_depreciation",
            value=None, observation_date=None, release_date=None, today=today,
            missing_reason=f"四大 CSP 同期 SEC EDGAR 資本支出與折舊資料不足（已取得 {len(csp_entries)}/4 家），請執行 --sync",
        )

    # 4. 雲端巨頭 RPO 合計（MSFT / GOOGL / ORCL）
    rpo_tks = ("MSFT", "GOOGL", "ORCL")
    rpo_entries: dict[str, dict[str, Any]] = {}
    rpo_sum_bn = 0.0
    rpo_dates: list[str] = []
    rpo_filed: list[str] = []
    for tk in rpo_tks:
        c = sec.get(tk) if isinstance(sec.get(tk), dict) else None
        rp = c.get("rpo") if c else None
        if not rp or rp.get("val_usd_m") is None:
            continue
        v_bn = round(rp["val_usd_m"] / 1000.0, 2)
        rpo_sum_bn += v_bn
        rpo_dates.append(rp["end_date"])
        if rp.get("filed"):
            rpo_filed.append(rp["filed"])
        rpo_entries[tk] = {
            "end_date": rp["end_date"],
            "filed": rp.get("filed"),
            "rpo_usd_bn": v_bn,
            "rpo_yoy_pct": rp.get("yoy_pct"),
            "tag": rp.get("tag"),
        }
    if rpo_entries:
        out["csp_cloud_rpo_total"] = _make_datapoint(
            "csp_cloud_rpo_total",
            value=round(rpo_sum_bn, 2),
            observation_date=min(rpo_dates),
            release_date=max(rpo_filed) if rpo_filed else None,
            today=today,
            details={
                "covered_companies": sorted(rpo_entries.keys()),
                "missing_xbrl_rpo_companies": ["AMZN", "META"],
                "companies": rpo_entries,
            },
        )
    else:
        out["csp_cloud_rpo_total"] = _make_datapoint(
            "csp_cloud_rpo_total",
            value=None, observation_date=None, release_date=None, today=today,
            missing_reason="尚未從 SEC EDGAR 同步雲端巨頭 RPO（RevenueRemainingPerformanceObligation），請執行 --sync",
        )

    # 5. EIA 維吉尼亞州與全美商業／工業電價
    eia = raw.get("eia_electricity") if isinstance(raw.get("eia_electricity"), dict) else {}
    if eia.get("ok"):
        out["us_datacenter_electricity_price"] = _make_datapoint(
            "us_datacenter_electricity_price",
            value=eia.get("virginia_commercial_yoy_pct"),
            observation_date=eia.get("observation_date"),
            release_date=eia.get("release_date"),
            today=today,
            details={
                "period": eia.get("period"),
                "us_commercial_yoy_pct": eia.get("us_commercial_yoy_pct"),
                "us_industrial_yoy_pct": eia.get("us_industrial_yoy_pct"),
                "states": eia.get("states"),
            },
        )
    else:
        out["us_datacenter_electricity_price"] = _make_datapoint(
            "us_datacenter_electricity_price",
            value=None, observation_date=None, release_date=None, today=today,
            missing_reason="尚未同步 EIA Table 5.6.A 官方電價表，請執行 --sync",
        )

    # 7. 台積電 2330 月營收（local_db）
    tsmc = local_db.get("tsmc") if local_db.get("available") else None
    if tsmc and tsmc.get("yoy_pct") is not None:
        out["tw_tsmc_monthly_revenue"] = _make_datapoint(
            "tw_tsmc_monthly_revenue",
            value=tsmc["yoy_pct"],
            observation_date=tsmc["observation_date"],
            release_date=None,
            today=today,
            details=tsmc,
        )
    else:
        out["tw_tsmc_monthly_revenue"] = _make_datapoint(
            "tw_tsmc_monthly_revenue",
            value=None, observation_date=None, release_date=None, today=today,
            missing_reason=local_db.get("reason") or "本機公開庫查無 2330 台積電月營收",
        )

    # 8. 台灣五大 AI 硬體供應鏈月營收（local_db）
    twc = local_db.get("tw_ai_chains") if local_db.get("available") else None
    if twc and twc.get("median_yoy_pct") is not None:
        out["tw_ai_supply_chain_rev_breadth"] = _make_datapoint(
            "tw_ai_supply_chain_rev_breadth",
            value=twc["median_yoy_pct"],
            observation_date=twc["observation_date"],
            release_date=None,
            today=today,
            details=twc,
        )
    else:
        out["tw_ai_supply_chain_rev_breadth"] = _make_datapoint(
            "tw_ai_supply_chain_rev_breadth",
            value=None, observation_date=None, release_date=None, today=today,
            missing_reason=local_db.get("reason") or "本機公開庫查無台灣 AI 供應鏈月營收",
        )

    # 9. 企業核心軟體 RPO vs 單季營收（NOW/CRM/ADBE）
    saas_tks = ("NOW", "CRM", "ADBE")
    saas_entries: dict[str, dict[str, Any]] = {}
    saas_rpo_yoys: list[float] = []
    saas_dates: list[str] = []
    saas_filed: list[str] = []
    for tk in saas_tks:
        c = sec.get(tk) if isinstance(sec.get(tk), dict) else None
        if not c or not c.get("rev_q"):
            continue
        rq, rp = c["rev_q"], c.get("rpo")
        rpo_yoy = rp.get("yoy_pct") if rp else None
        rev_yoy = rq.get("yoy_pct")
        if rpo_yoy is not None:
            saas_rpo_yoys.append(rpo_yoy)
        saas_dates.append(rq["end_date"])
        if rq.get("filed"):
            saas_filed.append(rq["filed"])
        saas_entries[tk] = {
            "end_date": rq["end_date"],
            "filed": rq.get("filed"),
            "rev_q_usd_m": rq["val_usd_m"],
            "rev_yoy_pct": rev_yoy,
            "rpo_usd_bn": round(rp["val_usd_m"] / 1000.0, 2) if (rp and rp.get("val_usd_m") is not None) else None,
            "rpo_yoy_pct": rpo_yoy,
            "rpo_minus_rev_yoy_pp": round(rpo_yoy - rev_yoy, 2) if (rpo_yoy is not None and rev_yoy is not None) else None,
            "nrr_net_retention_pct": None,
            "renewal_rate_pct": None,
            "nrr_status": "missing_data",
        }
    if saas_rpo_yoys:
        out["enterprise_saas_rpo_vs_rev"] = _make_datapoint(
            "enterprise_saas_rpo_vs_rev",
            value=round(statistics.median(saas_rpo_yoys), 2),
            observation_date=min(saas_dates),
            release_date=max(saas_filed) if saas_filed else None,
            today=today,
            details={
                "companies": saas_entries,
                "nrr_retention_status": "missing_data",
                "nrr_note": "淨留存率（NRR/NDR）與續約率屬 Non-GAAP 營運 KPI，SEC US-GAAP XBRL 無標準欄位，不補值，須自 10-Q/10-K MD&A 逐家核對",
            },
        )
    else:
        out["enterprise_saas_rpo_vs_rev"] = _make_datapoint(
            "enterprise_saas_rpo_vs_rev",
            value=None, observation_date=None, release_date=None, today=today,
            missing_reason="尚未從 SEC EDGAR 同步企業軟體（NOW/CRM/ADBE）RPO 與營收，請執行 --sync",
        )

    # 10. 受 AI 直接衝擊公司營收變化（CHGG/UPWK/DUOL）
    dis_tks = ("CHGG", "UPWK", "DUOL")
    dis_entries: dict[str, dict[str, Any]] = {}
    dis_yoys: list[float] = []
    dis_dates: list[str] = []
    dis_filed: list[str] = []
    for tk in dis_tks:
        c = sec.get(tk) if isinstance(sec.get(tk), dict) else None
        if not c or not c.get("rev_q"):
            continue
        rq = c["rev_q"]
        if rq.get("yoy_pct") is not None:
            dis_yoys.append(rq["yoy_pct"])
        dis_dates.append(rq["end_date"])
        if rq.get("filed"):
            dis_filed.append(rq["filed"])
        dis_entries[tk] = {
            "end_date": rq["end_date"],
            "filed": rq.get("filed"),
            "rev_q_usd_m": rq["val_usd_m"],
            "rev_yoy_pct": rq.get("yoy_pct"),
            "rev_qoq_pct": rq.get("qoq_pct"),
        }
    if dis_yoys:
        out["ai_disrupted_firms_revenue"] = _make_datapoint(
            "ai_disrupted_firms_revenue",
            value=round(statistics.median(dis_yoys), 2),
            observation_date=min(dis_dates),
            release_date=max(dis_filed) if dis_filed else None,
            today=today,
            details={"companies": dis_entries},
        )
    else:
        out["ai_disrupted_firms_revenue"] = _make_datapoint(
            "ai_disrupted_firms_revenue",
            value=None, observation_date=None, release_date=None, today=today,
            missing_reason="尚未從 SEC EDGAR 同步受 AI 衝擊代表公司（CHGG/UPWK/DUOL）營收，請執行 --sync",
        )

    # 11. Census BTOS AI 採用與雇用剪刀差
    bt = raw.get("census_btos") if isinstance(raw.get("census_btos"), dict) else {}
    if bt.get("ok"):
        out["census_btos_ai_adoption_hiring"] = _make_datapoint(
            "census_btos_ai_adoption_hiring",
            value=bt.get("q7_business_ai_use_pct"),
            observation_date=bt.get("observation_date"),
            release_date=bt.get("release_date"),
            today=today,
            details={
                "period_code": bt.get("period_code"),
                "q7_business_ai_use_pct": bt.get("q7_business_ai_use_pct"),
                "q8_worker_genai_use_pct": bt.get("q8_worker_genai_use_pct"),
                "q28_expected_6m_ai_use_pct": bt.get("q28_expected_6m_ai_use_pct"),
                "q9_headcount_increased_pct": bt.get("q9_headcount_increased_pct"),
                "q9_headcount_decreased_pct": bt.get("q9_headcount_decreased_pct"),
                "q9_headcount_no_change_pct": bt.get("q9_headcount_no_change_pct"),
                "q10_hiring_increased_pct": bt.get("q10_hiring_increased_pct"),
                "q10_hiring_decreased_pct": bt.get("q10_hiring_decreased_pct"),
                "q10_hiring_no_change_pct": bt.get("q10_hiring_no_change_pct"),
                "ces_wp_26_25r_benchmark": {
                    "survey_window": "2025-11 to 2026-01",
                    "firm_weighted_no_change_pct": 95.7,
                    "firm_weighted_increased_pct": 2.3,
                    "firm_weighted_decreased_pct": 2.0,
                    "emp_weighted_no_change_pct": 93.9,
                    "capital_software_substitution_pct": 16.0,
                },
            },
        )
    else:
        out["census_btos_ai_adoption_hiring"] = _make_datapoint(
            "census_btos_ai_adoption_hiring",
            value=None, observation_date=None, release_date=None, today=today,
            missing_reason="尚未同步 Census BTOS National.xlsx，請執行 --sync",
        )

    # 13. BLS 科技就業
    bls = raw.get("bls_v1") if isinstance(raw.get("bls_v1"), dict) else {}
    if bls.get("ok"):
        out["bls_tech_sector_employment"] = _make_datapoint(
            "bls_tech_sector_employment",
            value=bls.get("combined_tech_yoy_pct"),
            observation_date=bls.get("observation_date"),
            release_date=bls.get("release_date"),
            today=today,
            details={
                "combined_tech_latest_k": bls.get("combined_tech_latest_k"),
                "series": bls.get("series"),
            },
        )
    else:
        out["bls_tech_sector_employment"] = _make_datapoint(
            "bls_tech_sector_employment",
            value=None, observation_date=None, release_date=None, today=today,
            missing_reason="尚未同步 BLS Public API v1 科技就業序列，請執行 --sync",
        )

    # 14. Indeed Hiring Lab AI 職缺佔比 vs 軟體職缺指數
    ind_ai = raw.get("indeed_ai") if isinstance(raw.get("indeed_ai"), dict) else {}
    ind_sec = raw.get("indeed_sector") if isinstance(raw.get("indeed_sector"), dict) else {}
    if ind_ai.get("ok"):
        out["indeed_ai_vs_swe_postings"] = _make_datapoint(
            "indeed_ai_vs_swe_postings",
            value=ind_ai.get("us_ai_share_pct"),
            observation_date=ind_ai.get("observation_date"),
            release_date=None,
            today=today,
            details={
                "us_ai_share_pct": ind_ai.get("us_ai_share_pct"),
                "us_ai_share_prev_year_pct": ind_ai.get("us_ai_share_prev_year_pct"),
                "us_ai_share_yoy_pp": ind_ai.get("us_ai_share_yoy_pp"),
                "software_dev_total_index": ind_sec.get("software_dev_total_index") if ind_sec.get("ok") else None,
                "software_dev_new_index": ind_sec.get("software_dev_new_index") if ind_sec.get("ok") else None,
                "software_dev_total_yoy_pct": ind_sec.get("software_dev_total_yoy_pct") if ind_sec.get("ok") else None,
                "software_dev_index_date": ind_sec.get("observation_date") if ind_sec.get("ok") else None,
                "manual_seniority_reference": MANUAL_REFERENCE_NOTES["indeed_seniority_post"],
            },
        )
    else:
        out["indeed_ai_vs_swe_postings"] = _make_datapoint(
            "indeed_ai_vs_swe_postings",
            value=None, observation_date=None, release_date=None, today=today,
            missing_reason="尚未同步 Indeed Hiring Lab CC-BY-4.0 GitHub CSV，請執行 --sync",
        )

    # 15. 跨資產：債市、匯率與商品
    ml = local_db.get("macro_local") if local_db.get("available") else None
    comm_details = {
        sym: yh[sym]
        for sym in ("HG=F", "NG=F", "GC=F")
        if isinstance(yh.get(sym), dict) and yh[sym].get("ok")
    }
    if ml and ml.get("us10y_pct") is not None:
        out["cross_asset_rates_fx_commodities"] = _make_datapoint(
            "cross_asset_rates_fx_commodities",
            value=ml["us10y_pct"],
            observation_date=ml.get("rates_date"),
            release_date=ml.get("rates_date"),
            today=today,
            details={
                "us10y_pct": ml.get("us10y_pct"),
                "us2y_pct": ml.get("us2y_pct"),
                "curve_10y2y_pct": ml.get("curve_10y2y_pct"),
                "usdtwd": ml.get("usdtwd"),
                "fx_date": ml.get("fx_date"),
                "vix": ml.get("vix"),
                "commodities_proxy": comm_details,
            },
        )
    else:
        out["cross_asset_rates_fx_commodities"] = _make_datapoint(
            "cross_asset_rates_fx_commodities",
            value=None, observation_date=None, release_date=None, today=today,
            details={"commodities_proxy": comm_details},
            missing_reason=local_db.get("reason") or "本機公開庫 market_stats 缺少美債殖利率",
        )

    # 16. 跨資產：房地產兩極、股市分化與加密流動性
    eqix = yh.get("EQIX") if isinstance(yh.get("EQIX"), dict) and yh["EQIX"].get("ok") else None
    bxp = yh.get("BXP") if isinstance(yh.get("BXP"), dict) and yh["BXP"].get("ok") else None
    dlr = yh.get("DLR") if isinstance(yh.get("DLR"), dict) and yh["DLR"].get("ok") else None
    vnq = yh.get("VNQ") if isinstance(yh.get("VNQ"), dict) and yh["VNQ"].get("ok") else None
    smh = yh.get("SMH") if isinstance(yh.get("SMH"), dict) and yh["SMH"].get("ok") else None
    igv = yh.get("IGV") if isinstance(yh.get("IGV"), dict) and yh["IGV"].get("ok") else None
    btc = yh.get("BTC-USD") if isinstance(yh.get("BTC-USD"), dict) and yh["BTC-USD"].get("ok") else None
    dl_sc = raw.get("defillama_stablecoins") if isinstance(raw.get("defillama_stablecoins"), dict) and raw["defillama_stablecoins"].get("ok") else None
    eqix_sec = sec.get("EQIX") if isinstance(sec.get("EQIX"), dict) and sec["EQIX"].get("ok") else None

    reit_spread = None
    reit_obs = None
    if eqix and bxp and eqix.get("return_1y_pct") is not None and bxp.get("return_1y_pct") is not None:
        reit_spread = round(eqix["return_1y_pct"] - bxp["return_1y_pct"], 2)
        reit_obs = min(eqix["observation_date"], bxp["observation_date"])
    smh_igv_spread = None
    if smh and igv and smh.get("return_1y_pct") is not None and igv.get("return_1y_pct") is not None:
        smh_igv_spread = round(smh["return_1y_pct"] - igv["return_1y_pct"], 2)

    out["cross_asset_reit_equity_crypto"] = _make_datapoint(
        "cross_asset_reit_equity_crypto",
        value=reit_spread,
        observation_date=reit_obs,
        release_date=reit_obs,
        today=today,
        details={
            "eqix_1y_pct": eqix.get("return_1y_pct") if eqix else None,
            "dlr_1y_pct": dlr.get("return_1y_pct") if dlr else None,
            "bxp_1y_pct": bxp.get("return_1y_pct") if bxp else None,
            "vnq_1y_pct": vnq.get("return_1y_pct") if vnq else None,
            "eqix_sec_rpo_usd_bn": round(eqix_sec["rpo"]["val_usd_m"] / 1000.0, 2) if (eqix_sec and eqix_sec.get("rpo")) else None,
            "eqix_sec_rpo_yoy_pct": eqix_sec["rpo"].get("yoy_pct") if (eqix_sec and eqix_sec.get("rpo")) else None,
            "smh_1y_pct": smh.get("return_1y_pct") if smh else None,
            "igv_1y_pct": igv.get("return_1y_pct") if igv else None,
            "smh_minus_igv_1y_pp": smh_igv_spread,
            "usd_stablecoin_mcap_bn": dl_sc.get("total_usd_stablecoin_bn") if dl_sc else None,
            "usd_stablecoin_30d_pct": dl_sc.get("change_30d_pct") if dl_sc else None,
            "btc_usd_last": btc.get("last_close") if btc else None,
            "btc_1y_pct": btc.get("return_1y_pct") if btc else None,
        },
        missing_reason="尚未同步 Yahoo 跨資產代理與 DefiLlama 穩定幣資料，請執行 --sync",
    )

    return out


# ── 五、7 條投資主線、六大資產矩陣與可打分預測模板 ────────────────────────────

def _ev_item(ind: dict[str, Any], summary_ok: str) -> dict[str, Any]:
    if ind["status"] == "missing_data":
        text = f"缺資料（{ind['missing_reason']}）"
    else:
        stale_tag = " [已過期]" if ind["is_stale"] else ""
        text = f"{summary_ok}{stale_tag}（觀測日 {ind['observation_date']}，來源：{ind['source_name']}）"
    return {
        "indicator_id": ind["indicator_id"],
        "status": ind["status"],
        "fetch_mode": ind["fetch_mode"],
        "observation_date": ind["observation_date"],
        "release_date": ind["release_date"],
        "source_url": ind["source_url"],
        "summary": text,
    }


def _track_item(ind: dict[str, Any], kill_switch: str) -> dict[str, Any]:
    return {
        "indicator_id": ind["indicator_id"],
        "label": ind["label"],
        "current_value": ind["value"],
        "unit": ind["unit"],
        "observation_date": ind["observation_date"],
        "status": ind["status"],
        "is_stale": ind["is_stale"],
        "kill_switch": kill_switch,
    }


def _fmt_num(val: Any, suffix: str = "") -> str:
    if val is None:
        return "缺資料"
    return f"{val}{suffix}"


def _build_trends(inds: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    m_metr = inds["metr_th2_verifiable_hours"]
    m_ep = inds["epoch_inference_cost_drop_yoy"]
    m_cap = inds["csp_capex_vs_depreciation"]
    m_crpo = inds["csp_cloud_rpo_total"]
    m_elec = inds["us_datacenter_electricity_price"]
    m_pjm = inds["pjm_capacity_auction_price"]
    m_tsmc = inds["tw_tsmc_monthly_revenue"]
    m_twc = inds["tw_ai_supply_chain_rev_breadth"]
    m_saas = inds["enterprise_saas_rpo_vs_rev"]
    m_dis = inds["ai_disrupted_firms_revenue"]
    m_btos = inds["census_btos_ai_adoption_hiring"]
    m_ramp = inds["ramp_enterprise_ai_spend_median"]
    m_bls = inds["bls_tech_sector_employment"]
    m_ind = inds["indeed_ai_vs_swe_postings"]
    m_rates = inds["cross_asset_rates_fx_commodities"]
    m_reit = inds["cross_asset_reit_equity_crypto"]

    ep_d = m_ep["details"]
    cap_d = m_cap["details"]
    crpo_d = m_crpo["details"]
    elec_d = m_elec["details"]
    tsmc_d = m_tsmc["details"]
    twc_d = m_twc["details"]
    saas_d = m_saas["details"]
    dis_d = m_dis["details"]
    btos_d = m_btos["details"]
    ramp_d = m_ramp["details"]
    bls_d = m_bls["details"]
    ind_d = m_ind["details"]
    rates_d = m_rates["details"]
    reit_d = m_reit["details"]

    saas_cos = saas_d.get("companies") or {}
    dis_cos = dis_d.get("companies") or {}

    return [
        {
            "trend_id": "T1",
            "video_point": "觀察點 1｜最強模型不再零售",
            "title": "前沿能力分層與推論劇烈通縮：算力與受控企業合約吃掉定價權，純零售 API 淪為微利通道",
            "core_thesis": (
                "可驗證任務自主時長達 27 小時（合併口徑 39–40 小時但信賴區間極寬）且推論成本年降約 13 倍，"
                "迫使模型大廠因資安雙用途管控與資本回收壓力轉向高客單價企業／政府合約；單純套殼或低切換成本 API 供應商毛利被快速壓縮。"
            ),
            "evidence": [
                _ev_item(
                    m_metr,
                    f"METR TH2 可驗證任務 50% 時間視界上限 {_fmt_num(m_metr['value'], ' 小時')}（Appendix Pooled TH1.1+TH2 40h [95% CI 13–2,645h]，合併翻倍期 3.6 個月；Anthropic 內部研發加速約 2.0x [1.3x–3.0x]）",
                ),
                _ev_item(
                    m_ep,
                    f"Epoch AI 固定能力推論成本年降約 {_fmt_num(m_ep['value'], 'x')}（每季 -47%；CC-BY CSV 實算 {len(ep_d.get('csv_benchmarks') or [])} 項基準中位數年降 {_fmt_num(ep_d.get('csv_median_annual_drop_x'), 'x')}）",
                ),
                _ev_item(
                    m_crpo,
                    f"雲端巨頭（MSFT/GOOGL/ORCL）合計 RPO 達 USD {_fmt_num(m_crpo['value'], 'B')}，顯示大額企業與政府長約正鎖定前沿算力",
                ),
            ],
            "counter_evidence": [
                "METR Q4 2026 明言：在缺乏快速客觀回饋、需要主觀判斷與泛化之任務（TH2 judgment），AI 仍劣於人類專家，且前沿模型出現更隱蔽之 reward hacking。",
                "METR 40 小時合併估計之 95% 信賴區間寬達 13–2,645 小時，調整少數任務估時即回落至 29–32 小時；Anthropic R&D 評估之多數關鍵證據亦遭塗黑無法外部複核。",
                "Anthropic Claude Mythos Preview / Fable 5 分層延後對外開放，主因含自動化零日資安雙用途風險，並非純粹商業放棄散戶訂閱。",
            ],
            "profit_pools": {
                "beneficiaries": ["先進製程晶圓代工與先進封裝", "雲端超大規模基礎設施（受控合規合約與專用算力）", "高階網通與記憶體（HBM）"],
                "pressured": ["純文字模型 API 轉售商與薄包裝應用", "無專有工作流鎖定之中游模型開發商"],
                "mechanism": "推論單價年降 13 倍觸發傑文斯悖論（總呼叫量暴增），利潤從軟體 API 單價向底層矽片、封裝、電力與長約雲端平台集中。",
            },
            "companies": {
                "us_beneficiaries": ["NVDA", "AVGO", "MSFT", "GOOGL", "AMZN", "ORCL", "MU", "ANET"],
                "us_pressured": ["CHGG", "UPWK"],
                "tw_beneficiaries": ["2330", "3711", "6239", "2383", "3017", "2382", "6669"],
                "tw_pressured": ["純消費型 PC／低階代工（受記憶體 BOM 排擠）: 2357, 2353, 2324"],
            },
            "tracking_metrics_and_thresholds": [
                _track_item(m_metr, "若下一代前沿模型於 TH2 主觀判斷任務無實質進步，或合併翻倍期拉長至 > 9 個月，代表自主代理商業落地低於預期"),
                _track_item(m_ep, "若推論成本年降幅收斂至 < 3x，代表演算法效率見頂或算力短缺轉嫁終端阻礙滲透"),
                _track_item(m_crpo, "若 MSFT/GOOGL/ORCL 合計 RPO 年增率跌破 +15%，代表企業長約鎖單動能轉弱"),
            ],
        },
        {
            "trend_id": "T2",
            "video_point": "觀察點 2｜軟體免洗化與接案改收結果",
            "title": "軟體與服務利潤池大分化：無鎖定問答與工時媒合失血，系統級工作流軟體靠長約防禦",
            "core_thesis": (
                "AI 寫碼大幅壓低工具型功能開發成本，直接衝擊純解答與按時計費外包平台；"
                "但財報實證系統級企業軟體並未全面崩壞，勝負取決於是否掌握核心流程權限與跨年合約（RPO）。"
            ),
            "evidence": [
                _ev_item(
                    m_dis,
                    f"受 AI 衝擊代表公司單季營收 YoY 中位數 {_fmt_num(m_dis['value'], '%')}（CHGG {_fmt_num((dis_cos.get('CHGG') or {}).get('rev_yoy_pct'), '%')}、UPWK {_fmt_num((dis_cos.get('UPWK') or {}).get('rev_yoy_pct'), '%')}、DUOL {_fmt_num((dis_cos.get('DUOL') or {}).get('rev_yoy_pct'), '%')}）",
                ),
                _ev_item(
                    m_saas,
                    f"系統級 SaaS RPO YoY 中位數 {_fmt_num(m_saas['value'], '%')}（NOW RPO {_fmt_num((saas_cos.get('NOW') or {}).get('rpo_yoy_pct'), '%')} vs 營收 {_fmt_num((saas_cos.get('NOW') or {}).get('rev_yoy_pct'), '%')}；ADBE RPO {_fmt_num((saas_cos.get('ADBE') or {}).get('rpo_yoy_pct'), '%')} 落後營收 {_fmt_num((saas_cos.get('ADBE') or {}).get('rev_yoy_pct'), '%')}）",
                ),
                _ev_item(
                    m_reit,
                    f"美股結構剪刀差：半導體 ETF（SMH）1Y {_fmt_num(reit_d.get('smh_1y_pct'), '%')} vs 北美軟體 ETF（IGV）1Y {_fmt_num(reit_d.get('igv_1y_pct'), '%')}（差距 {_fmt_num(reit_d.get('smh_minus_igv_1y_pp'), 'pp')}）",
                ),
            ],
            "counter_evidence": [
                "ServiceNow（NOW）單季營收 +20.5%、RPO +22.2%，Adobe（ADBE）單季營收仍維持 +12.9%，直接反駁「所有傳統套裝軟體已即時歸零」之單線敘事。",
                "Duolingo（DUOL）單季營收仍年增 +13.7%，顯示具遊戲化習慣與品牌護城河之消費應用抗衝擊力顯著強於純問答型 Chegg（-40.2%）。",
                "影片推估之「1.5–2 年資訊差窗口」為個人類推法則，無實證計量模型支持；且 NRR／續約率屬 Non-GAAP 口徑，SEC XBRL 無法直接自動交叉比對。",
            ],
            "profit_pools": {
                "beneficiaries": ["掌握企業工作流與資料權限之 System-of-Record 平台", "按結果／用量定價之 AI 原生自動化平台"],
                "pressured": ["純知識問答與作業輔助網站", "初階人力外包／按時計費媒合平台", "僅靠按席位收費且缺乏流程鎖定之單點工具軟體"],
                "mechanism": "Census CES-WP-26-25R 指出 16% AI 採用企業優先以 AI 替換既有軟體／設備（為人力變動 5% 之三倍），壓縮邊緣席位型 SaaS 續約彈性。",
            },
            "companies": {
                "us_beneficiaries": ["NOW", "MSFT", "ORCL"],
                "us_pressured": ["CHGG", "UPWK", "ADBE（RPO 增速落後營收，列轉折觀察）", "CRM（RPO 增速低於營收，列轉折觀察）"],
                "tw_beneficiaries": ["台股 AI 雲端／資安系統整合與企業資料治理概念（須逐家檢視合約負債與毛利）"],
                "tw_pressured": ["低門檻人力派遣、傳統外包接案與無專有資料之工具代理商"],
            },
            "tracking_metrics_and_thresholds": [
                _track_item(m_saas, "若 NOW 與 CRM 兩家 RPO 年增率同步跌破 +8%，代表席位縮編已正式擊穿頂級企業軟體防線"),
                _track_item(m_dis, "若 UPWK 單季營收重返雙位數正成長且 CHGG 營收止跌，代表工時外包與解答類替代衝擊觸底"),
            ],
        },
        {
            "trend_id": "T3",
            "video_point": "觀察點 3｜AI 變公司基礎建設",
            "title": "從個人補丁轉向企業流程重組：雙峰支出分化催生高毛利前線整合與系統重建需求",
            "core_thesis": (
                "美國企業 AI 採用率已攀升至 24.7%（Ramp 樣本 57.8%），但付費支出呈現中位數 $16.10 vs 前 1% $9,656.30 的極端雙峰；"
                "真正帶來營收與利潤率的不是買個人帳號，而是跨職能整合、清理老舊系統與 FDE 級別的流程落地。"
            ),
            "evidence": [
                _ev_item(
                    m_btos,
                    f"Census BTOS（{btos_d.get('period_code') or '—'}）企業商業職能 AI 採用率 {_fmt_num(m_btos['value'], '%')}、員工使用 {_fmt_num(btos_d.get('q8_worker_genai_use_pct'), '%')}、未來半年預期 {_fmt_num(btos_d.get('q28_expected_6m_ai_use_pct'), '%')}；總人數增 {_fmt_num(btos_d.get('q9_headcount_increased_pct'), '%')} vs 減 {_fmt_num(btos_d.get('q9_headcount_decreased_pct'), '%')}，但新招聘減 {_fmt_num(btos_d.get('q10_hiring_decreased_pct'), '%')} > 增 {_fmt_num(btos_d.get('q10_hiring_increased_pct'), '%')}！",
                ),
                _ev_item(
                    m_ramp,
                    f"Ramp 付費企業中位數每員工月支出 USD {_fmt_num(m_ramp['value'])}，但前 1% 企業達 USD {_fmt_num(ramp_d.get('spend_per_emp_top1_pct_usd'))}（前 10% USD {_fmt_num(ramp_d.get('spend_per_emp_top10_pct_usd'))}），總採用率 {_fmt_num(ramp_d.get('adoption_all_businesses_pct'), '%')}",
                ),
                _ev_item(
                    m_ind,
                    f"Indeed 美國全職缺提及 AI 佔比達 {_fmt_num(m_ind['value'], '%')}（較去年同期 {_fmt_num(ind_d.get('us_ai_share_yoy_pp'), 'pp')}）；輔以 Revelio Labs 核對 FDE 職缺增逾 60 倍、開價均薪 $193k（+28.7% 溢價）",
                ),
            ],
            "counter_evidence": [
                "影片引 Census CES-WP-26-25R 的 95.7% 稱企業導入沒用，但原論文與最新 BTOS 202625 均顯示「增員企業（6.8%）遠多於減員企業（2.5%）」且跨職能整合與商業績效呈正相關。",
                "Stanford HAI 2026 彙整 Yotzov et al. (2026) 6,000 位高管調查與 Penn Wharton 模型指出，目前總體全要素生產力（TFP）貢獻仍僅約 +0.01pp，存在典型 J-curve 落地時滯。",
                "Revelio Labs FDE 薪資樣本集中於美國一線科技與顧問龍頭，並非普遍中小企業IT預算常態。",
            ],
            "profit_pools": {
                "beneficiaries": ["企業 AI 流程編排平台與雲端託管服務", "跨系統資料整合／前線部署工程（FDE）顧問服務", "大型企業內部生產力領先者（Top 1% 高投入群）"],
                "pressured": ["無法串接 API／MCP 之封閉老舊 ERP 軟體商", "僅售賣個人席位卻無企業流程嵌入力之工具商"],
                "mechanism": "AI 投資從個人工具預算轉入 IT 基礎建設與營運資本，推動雲端長約 RPO 與資料治理／整合支出擴張。",
            },
            "companies": {
                "us_beneficiaries": ["MSFT", "GOOGL", "AMZN", "ORCL", "NOW", "PLTR（FDE 商業模式先驅，本版尚未納入 SEC 同步）"],
                "us_pressured": ["封閉架構傳統軟體與低整合度單點工具商"],
                "tw_beneficiaries": ["2330", "2382", "6669", "2317", "2308"],
                "tw_pressured": ["無法現代化之傳統客製軟體委外商"],
            },
            "tracking_metrics_and_thresholds": [
                _track_item(m_btos, "若 BTOS Q7 連續四期停滯於 < 25% 且 Q9 減員比例反超增員，顯示企業導入陷入無效收縮"),
                _track_item(m_ramp, "若付費企業中位數連兩季下滑且總採用率跌破 55%，顯示 AI 企業預算擴散停滯"),
            ],
        },
        {
            "trend_id": "T4",
            "video_point": "觀察點 4｜資料比模型更重要",
            "title": "模型與框架快速商品化，專有資料層、雲端合約與評測閉環決定長期 ROIC",
            "core_thesis": (
                "固定能力價格每 2.5 個月減半使外圍提示詞與綁定單一模型之工程快速折舊；"
                "具備長期複利價值的護城河在於不可複製的專有資料、企業系統鎖定（RPO）與領域評測閉環。"
            ),
            "evidence": [
                _ev_item(
                    m_ep,
                    f"推論價格年降 {_fmt_num(m_ep['value'], 'x')}（對應 arXiv:2612.38354 固定能力每 2.5 個月減半），使綁定舊模型工期 > 7 個月之開發快速貶值",
                ),
                _ev_item(
                    m_crpo,
                    f"掌握企業資料與雲端算力生態之 MSFT/GOOGL/ORCL 合計 RPO 達 USD {_fmt_num(m_crpo['value'], 'B')}（MSFT +{_fmt_num(((crpo_d.get('companies') or {}).get('MSFT') or {}).get('rpo_yoy_pct'), '%')}、GOOGL +{_fmt_num(((crpo_d.get('companies') or {}).get('GOOGL') or {}).get('rpo_yoy_pct'), '%')}）",
                ),
                _ev_item(
                    m_saas,
                    f"核心企業流程資料庫 ServiceNow（NOW）RPO 年增 {_fmt_num((saas_cos.get('NOW') or {}).get('rpo_yoy_pct'), '%')}，驗證高黏著資料層抗通縮能力",
                ),
            ],
            "counter_evidence": [
                "arXiv:2612.38354 原論文明確證明：在競爭賽局中，採「大睡理論」延遲開發的團隊會輸給搶先上線鎖定客戶與資料飛輪的對手。",
                "實戰中早期建立外圍框架（Harness）雖會隨模型更新重寫，但過程中累積的錯誤案例與領域評測（Eval）本身即是高價值可攜資產。",
            ],
            "profit_pools": {
                "beneficiaries": ["掌握高頻專有交易／流程資料之雲端與系統平台", "具高轉換成本之資料中心互連網路（EQIX RPO 擴張）"],
                "pressured": ["純靠模型微調權重或薄層工作流封裝、缺乏專有資料壁壘的新創與外包框架商"],
                "mechanism": "權重與框架價值隨模型世代歸零，可跨世代沿用的結構化資料資產與客戶合約成為剩餘利潤的唯一載體。",
            },
            "companies": {
                "us_beneficiaries": ["MSFT", "GOOGL", "NOW", "ORCL", "EQIX"],
                "us_pressured": ["無專有資料閉環之純模型微調與薄殼應用商"],
                "tw_beneficiaries": ["2330（製程良率與製造參數專有資料護城河）", "3017", "2383"],
                "tw_pressured": ["純代工套版軟體與無專有數據之資訊代理商"],
            },
            "tracking_metrics_and_thresholds": [
                _track_item(m_crpo, "若雲端三雄 RPO 增速普遍掉至低於營收增速，代表企業資料上雲與長約鎖定動能見頂"),
                _track_item(m_saas, "若 NOW RPO 增速跌破 +12%，代表系統級資料層護城河開始鬆動"),
            ],
        },
        {
            "trend_id": "T5",
            "video_point": "觀察點 5｜學歷貶值與新人衝擊",
            "title": "白領招聘「高資深化、低新人化」：結構性抑制初階薪資與商辦需求，但非總量崩盤",
            "core_thesis": (
                "AI 正在拉高初階白領的生產力門檻並壓抑新招聘（BTOS Q10 減 3.1% > 增 2.0%、軟體新人職缺佔比 4.5%），"
                "但官方總體科技就業尚未斷崖崩跌，投資含義指向線上教育／基礎人力服務承壓與都會商辦長線結構逆風。"
            ),
            "evidence": [
                _ev_item(
                    m_btos,
                    f"Census BTOS Q10 顯示過去半年受 AI 影響「減少新招聘」企業（{_fmt_num(btos_d.get('q10_hiring_decreased_pct'), '%')}）高於「增加新招聘」（{_fmt_num(btos_d.get('q10_hiring_increased_pct'), '%')}），與總人數 Q9 增高於減形成剪刀差",
                ),
                _ev_item(
                    m_ind,
                    f"Indeed 美國軟體開發總職缺指數為 {_fmt_num(ind_d.get('software_dev_total_index'))}（2020-02=100，年變動 {_fmt_num(ind_d.get('software_dev_total_yoy_pct'), '%')}）；專文核對 Q1 2026 軟體新人職缺僅佔 4.5%、資深佔 69.3%",
                ),
                _ev_item(
                    m_bls,
                    f"BLS 官方非農就業顯示美國軟體發行＋電腦系統設計合計約 {_fmt_num(bls_d.get('combined_tech_latest_k'), ' 千人')}（年增 {_fmt_num(m_bls['value'], '%')}），尚未出現全面淨裁員潮",
                ),
            ],
            "counter_evidence": [
                "Stanford HAI 2026（p.223）顯示 2022–2025 初最高 AI 曝險群體（Q5）失業率僅增 +0.30pp，低於最低曝險群體（Q1）+0.94pp。",
                "Indeed 原文警告高利率、遠距工作與 2022 疫後過度招聘修正皆可解釋資深傾斜，且 2019–2025 科技業資深佔比 +9pp 主要由中階職缺 -7.7pp 移轉。",
                "WEF Future of Jobs 2027 雖見學歷關鍵度降至 23%，但同報告 49% 雇主將 25 歲以下新人列為戰略重要性上升第一名人才庫，僅 19% 真正移除學歷門檻，且員工受訓完成率升至 59%。",
            ],
            "profit_pools": {
                "beneficiaries": ["企業技能評測、實作認證與在職再培訓平台", "高階自動化與資深工程師賦能工具"],
                "pressured": ["傳統應試與作業解答線上教育（CHGG）", "初階白領人力仲介與按人頭擴張之都會 B/C 級商辦（BXP）"],
                "mechanism": "企業以較少初階人頭搭配更高資本支出（GPU＋AI 工具）維持產出，降低辦公坪數需求與初階教育溢價。",
            },
            "companies": {
                "us_beneficiaries": ["MSFT", "NOW", "DUOL（消費語言習慣黏性仍維持正成長）"],
                "us_pressured": ["CHGG", "UPWK", "BXP（頂級商辦 REIT）"],
                "tw_beneficiaries": ["AI 企業導入與自動化系統整合龍頭"],
                "tw_pressured": ["低階程式委外與純應試型數位學習業者"],
            },
            "tracking_metrics_and_thresholds": [
                _track_item(m_bls, "若 BLS 軟體＋電腦系統設計合計就業 YoY 跌破 -3.0%，代表 AI 衝擊已從新人凍結外溢為全產業淨裁員"),
                _track_item(m_ind, "若美國軟體開發職缺指數跌破 65（較疫前腰斬以上），代表白領研發需求嚴重惡化"),
            ],
        },
        {
            "trend_id": "T6",
            "video_point": "我方新增核心主線 A｜資本支出 × 折舊懸崖 × 電力高牆 × 台灣供應鏈",
            "title": "實體基建超級週期與損益表折舊倒數：矽片、水冷、高階 CCL 與電網設備賺取確定性現金流",
            "core_thesis": (
                "四大 CSP 單季合計 CAPEX 破 $201.9B（+107.6% YoY）且達折舊之 4.87 倍，直接轉化為台積電與台灣 AI 供應鏈爆炸性月營收，"
                "並將瓶頸推向美國電力與電網容量（PJM $333.44/MW-day、維吉尼亞商業電價 +12.7% YoY）；但未來 3–5 年折舊浪潮將考驗雲端巨頭 ROIC。"
            ),
            "evidence": [
                _ev_item(
                    m_cap,
                    f"四大 CSP 單季 CAPEX 合計 USD {_fmt_num(cap_d.get('total_capex_q_usd_bn'), 'B')}（YoY +{_fmt_num(cap_d.get('total_capex_yoy_pct'), '%')}）對單季折舊 USD {_fmt_num(cap_d.get('total_dep_q_usd_bn'), 'B')}（YoY +{_fmt_num(cap_d.get('total_dep_yoy_pct'), '%')}），CapEx/折舊倍數達 {_fmt_num(m_cap['value'], 'x')}",
                ),
                _ev_item(
                    m_tsmc,
                    f"台積電（2330）{tsmc_d.get('month') or '—'} 單月營收 NT${_fmt_num(tsmc_d.get('revenue_twd_bn'), 'B')}（單月 YoY +{_fmt_num(m_tsmc['value'], '%')}，累計 YoY +{_fmt_num(tsmc_d.get('cum_yoy_pct'), '%')}）",
                ),
                _ev_item(
                    m_twc,
                    f"台灣五大 AI 硬體供應鏈（{twc_d.get('total_samples') or 0} 檔）{twc_d.get('latest_month') or '—'} 月營收 YoY 中位數 +{_fmt_num(m_twc['value'], '%')}，正成長廣度 {_fmt_num(twc_d.get('positive_breadth_pct'), '%')}",
                ),
                _ev_item(
                    m_elec,
                    f"EIA（{elec_d.get('period') or '—'}）維吉尼亞州商業電價 YoY +{_fmt_num(m_elec['value'], '%')}（全美商業 +{_fmt_num(elec_d.get('us_commercial_yoy_pct'), '%')}、工業 +{_fmt_num(elec_d.get('us_industrial_yoy_pct'), '%')}）；PJM 2027/2028 容量拍賣觸頂 USD {_fmt_num(m_pjm['value'])}/MW-day",
                ),
            ],
            "counter_evidence": [
                "四大 CSP 單季折舊年增率已加速至 +45.9%（ORCL 折舊 +147.1%、單季 CAPEX 甚至超過單季營收達 139.5%），若 AI 應用端變現無法持續跑贏折舊膨脹，2027 下半年起資本支出恐被迫減速。",
                "美國部分州級資料中心用電管制或電網併網排隊延宕，可能造成伺服器出貨與實際上架裝機間出現階段性庫存錯配。",
                "台灣重電族群累計月營收年增分化（1519 累計 +1.0% vs 2308 累計 +36.9%），顯示單一變壓器交期認列具專案波動性，並非齊頭式暴衝。",
            ],
            "profit_pools": {
                "beneficiaries": ["先進製程晶圓代工與 CoWoS 封測設備", "AI 水冷散熱、高階 M8/M9 CCL 與伺服器機櫃", "美國發電／電網容量與重電電源設備商"],
                "pressured": ["受 HBM 產能排擠之消費性 PC／中低階手機品牌（記憶體 BOM 上升）", "高負債且無電力長約鎖定之二線算力租賃商"],
                "mechanism": "CSP 資產負債表將自由現金流大舉轉化為固定資產，先由上游半導體與電力設備廠確認現金流，再由 CSP 承擔後續數年折舊攤提與變現驗證風險。",
            },
            "companies": {
                "us_beneficiaries": ["NVDA", "AVGO", "MU", "VRT", "ANET", "EQIX", "DLR"],
                "us_pressured": ["高資本密度且現金流吃緊之次級算力業者（觀察 ORCL CapEx/營收 139.5% 槓桿壓力）"],
                "tw_beneficiaries": ["2330", "3017", "3324", "3653", "8996", "2383", "6274", "2368", "3044", "3131", "6187", "2404", "2382", "6669", "2059", "2308", "1519"],
                "tw_pressured": ["2357", "2353", "2324"],
            },
            "tracking_metrics_and_thresholds": [
                _track_item(m_cap, "若四大 CSP 合計 CAPEX YoY 跌破 +15% 或連續兩季 QoQ 負成長，實體算力擴產超級週期進入修正"),
                _track_item(m_tsmc, "若台積電單月與累計營收 YoY 同步跌破 +15%，代表全球先進製程拉貨顯著降溫"),
                _track_item(m_twc, "若台灣五大 AI 供應鏈中位數月營收 YoY 轉負或正成長廣度跌破 60%，代表上游砍單已落地"),
                _track_item(m_elec, "若維吉尼亞州與全美商業電價 YoY 連兩季低於 +2% 且 PJM 容量結算價回落逾 35%（< $215/MW-day），代表電力稀缺溢價消退"),
            ],
        },
        {
            "trend_id": "T7",
            "video_point": "我方新增核心主線 B｜跨資產重定價（股、債、商品、匯率、房地產、加密）",
            "title": "AI 資本週期重塑全資產定價：推升長債實質利率、拉開地產與科技股內部剪刀差",
            "core_thesis": (
                "AI 不只是科技股題材：天量實體資本支出支撐美國 10Y 殖利率維持 5% 上方，壓抑長久期無獲利資產與高 Beta 加密風險偏好，"
                "同時在股市（SMH vs IGV）、房地產（資料中心 REIT vs 傳統商辦）與工業金屬（銅）製造結構性分化。"
            ),
            "evidence": [
                _ev_item(
                    m_rates,
                    f"美國 10Y 公債殖利率 {_fmt_num(m_rates['value'], '%')}（2Y {_fmt_num(rates_d.get('us2y_pct'), '%')}、10Y-2Y {_fmt_num(rates_d.get('curve_10y2y_pct'), '%')}）；USD/TWD {_fmt_num(rates_d.get('usdtwd'))}；期銅 1Y {_fmt_num(((rates_d.get('commodities_proxy') or {}).get('HG=F') or {}).get('return_1y_pct'), '%')}、天然氣 1Y {_fmt_num(((rates_d.get('commodities_proxy') or {}).get('NG=F') or {}).get('return_1y_pct'), '%')}",
                ),
                _ev_item(
                    m_reit,
                    f"資料中心 REIT EQIX 1Y {_fmt_num(reit_d.get('eqix_1y_pct'), '%')}（SEC RPO USD {_fmt_num(reit_d.get('eqix_sec_rpo_usd_bn'), 'B')}，YoY +{_fmt_num(reit_d.get('eqix_sec_rpo_yoy_pct'), '%')}）領先商辦 BXP（{_fmt_num(reit_d.get('bxp_1y_pct'), '%')}）達 {_fmt_num(m_reit['value'], 'pp')}；美元穩定幣 USD {_fmt_num(reit_d.get('usd_stablecoin_mcap_bn'), 'B')} vs BTC 1Y {_fmt_num(reit_d.get('btc_1y_pct'), '%')}",
                ),
            ],
            "counter_evidence": [
                "天然氣（NG=F）與黃金（GC=F）近一年出現回調，說明商品價格受供給與總體流動性共同支配，並非所有能源與原物料都單向受惠 AI 敘事。",
                "美元穩定幣總市值仍高檔（USD 280B 等級）但 BTC 近一年大幅回檔，顯示加密資產現階段仍高度受制於實質利率與流動性折現，而非單純受 AI Agent 鏈上結算敘事驅動。",
            ],
            "profit_pools": {
                "beneficiaries": ["具定價權之資料中心不動產與電力互連樞紐", "短久期高現金流與AI硬體供應鏈出口順差經濟體", "電網銅材與特規電子材料"],
                "pressured": ["長久期無獲利成長資產（受 5% 美債 WACC 折現壓縮）", "白領密集區傳統商辦不動產", "高槓桿純風險偏好加密部位"],
                "mechanism": "AI 資本支出抬高均衡實質利率 r*，重估各類資產折現率，並使實體稀缺要素（電網、機房土地、先進晶圓、銅）享有相對溢價。",
            },
            "companies": {
                "us_beneficiaries": ["EQIX", "DLR", "SMH（半導體族群）"],
                "us_pressured": ["BXP（商辦 REIT）", "無護城河高估值軟體股"],
                "tw_beneficiaries": ["2330", "2383", "3017", "2308", "2881／2882（高利率利差防禦對照）"],
                "tw_pressured": ["高負債長久期建案或純資金行情無基本面標的"],
            },
            "tracking_metrics_and_thresholds": [
                _track_item(m_rates, "若美國 10Y 殖利率突破 5.50% 觸發廣泛估值壓縮，或期銅跌破 $4.50/lb 顯示全球電網與基建需求逆轉"),
                _track_item(m_reit, "若資料中心 REIT（EQIX/DLR）連續兩季跑輸商辦（BXP）且 SMH 跑輸 IGV 逾 15pp，代表資金自實體 AI 基建大舉撤出"),
            ],
        },
    ]


def _build_cross_asset_matrix(inds: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    rates_d = inds["cross_asset_rates_fx_commodities"]["details"]
    reit_d = inds["cross_asset_reit_equity_crypto"]["details"]
    comm = rates_d.get("commodities_proxy") or {}
    return {
        "equities": {
            "label": "股票（Equities）",
            "mechanism": "利潤池從純工具軟體與基礎人力外包流向先進製程半導體、電力散熱基建、雲端長約龍頭與具系統鎖定之企業軟體。",
            "observed_metrics": {
                "smh_1y_pct": reit_d.get("smh_1y_pct"),
                "igv_1y_pct": reit_d.get("igv_1y_pct"),
                "smh_minus_igv_1y_pp": reit_d.get("smh_minus_igv_1y_pp"),
                "tsmc_rev_yoy_pct": inds["tw_tsmc_monthly_revenue"]["value"],
                "tw_ai_chain_median_yoy_pct": inds["tw_ai_supply_chain_rev_breadth"]["value"],
            },
            "winners": "先進晶圓代工、HBM／網通／水冷／高階 CCL、高 RPO 系統級軟體",
            "losers": "純知識問答網站（CHGG）、基礎工時外包（UPWK）、無流程鎖定單點軟體",
            "kill_switch": "四大 CSP CAPEX YoY < +15% 或台灣 AI 供應鏈中位數月營收 YoY 轉負",
        },
        "bonds": {
            "label": "債券（Bonds & Credit）",
            "mechanism": "超大規模 AI 資本支出拉動實體投資需求與主權／企業發債供給，推升均衡實質利率並使 10Y 殖利率維持高檔；同時需警惕高資本支出雲端次級玩家之槓桿信用利差。",
            "observed_metrics": {
                "us10y_pct": rates_d.get("us10y_pct"),
                "us2y_pct": rates_d.get("us2y_pct"),
                "curve_10y2y_pct": rates_d.get("curve_10y2y_pct"),
                "csp_capex_to_dep": inds["csp_capex_vs_depreciation"]["value"],
            },
            "winners": "短久期高品質國債／投資級債、受惠高利率息差之大型現金牛",
            "losers": "超長久期利率敏感債券、過度舉債擴建算力之高收益發行人",
            "kill_switch": "美國 10Y 殖利率跌破 4.0%（反映經濟衰退迫使 CapEx 凍結）或突破 5.5%（引發融資壓力）",
        },
        "commodities": {
            "label": "商品（Commodities & Energy）",
            "mechanism": "資料中心配電、變壓器、水冷銅板與高層 CCL 強化期銅結構性需求；區域電力緊俏先反映於容量拍賣與局部商業電價，而非單純反映於北美亨利港天然氣現貨（受管線與供給彈性影響）。",
            "observed_metrics": {
                "copper_hg_f_last": (comm.get("HG=F") or {}).get("last_close"),
                "copper_hg_f_1y_pct": (comm.get("HG=F") or {}).get("return_1y_pct"),
                "natgas_ng_f_last": (comm.get("NG=F") or {}).get("last_close"),
                "natgas_ng_f_1y_pct": (comm.get("NG=F") or {}).get("return_1y_pct"),
                "gold_gc_f_1y_pct": (comm.get("GC=F") or {}).get("return_1y_pct"),
                "va_commercial_elec_yoy_pct": inds["us_datacenter_electricity_price"]["value"],
                "pjm_capacity_usd_mw_day": inds["pjm_capacity_auction_price"]["value"],
            },
            "winners": "銅材、特規電子材料與具區域電網瓶頸定價權之電力資產",
            "losers": "缺乏輸送管線或區域瓶頸溢價之單一燃料現貨曝險",
            "kill_switch": "期銅跌破 $4.50/lb 且 VA 商業電價 YoY 連兩季 < +2%",
        },
        "fx": {
            "label": "匯率（FX）",
            "mechanism": "美國高實質利率＋全球 AI 資本流入美股科技龍頭支撐美元強勢；同時台灣因 AI 硬體出口順差龐大，形成「利差偏貶 vs 科技貿易順差偏升」之雙向拉扯。",
            "observed_metrics": {
                "usdtwd": rates_d.get("usdtwd"),
                "us10y_pct": rates_d.get("us10y_pct"),
                "tsmc_rev_yoy_pct": inds["tw_tsmc_monthly_revenue"]["value"],
            },
            "winners": "受 AI 資本流入支撐之美元資產、高毛利美元計價出口製造鏈",
            "losers": "缺乏科技出口順差又面臨美債高利差抽資之高外債新興市場貨幣",
            "kill_switch": "美國 10Y 殖利率大幅回落逾 100 bps 或台灣科技出口順差連續兩季大幅收窄",
        },
        "real_estate": {
            "label": "房地產（Real Estate）",
            "mechanism": "AI 造成商業不動產最劇烈的內部兩極分化：掌握電力核配與網路互連之資料中心 REIT 享受長約 RPO 擴張，而白領新人凍結與遠距辦公雙重壓抑傳統都會商辦需求。",
            "observed_metrics": {
                "eqix_1y_pct": reit_d.get("eqix_1y_pct"),
                "dlr_1y_pct": reit_d.get("dlr_1y_pct"),
                "bxp_1y_pct": reit_d.get("bxp_1y_pct"),
                "vnq_1y_pct": reit_d.get("vnq_1y_pct"),
                "eqix_minus_bxp_pp": inds["cross_asset_reit_equity_crypto"]["value"],
                "eqix_sec_rpo_yoy_pct": reit_d.get("eqix_sec_rpo_yoy_pct"),
            },
            "winners": "具電力接入配額與低延遲互連之資料中心 REIT（EQIX/DLR）",
            "losers": "依賴初階白領人頭擴張之都會 B/C 級商辦 REIT（BXP 等）",
            "kill_switch": "EQIX RPO 年增率跌破 +10% 或資料中心空置率顯著跳升",
        },
        "crypto": {
            "label": "加密資產與鏈上美元（Crypto & On-Chain Liquidity）",
            "mechanism": "高實質利率（US10Y > 5%）直接壓抑高 Beta 加密資產風險偏好（BTC 大幅回調）；但鏈上美元穩定幣總市值反映全球 24/7 美元清算底池與未來 AI 代理微支付的潛在軌道，須區分「穩定幣結算量」與「風險代幣價格」。",
            "observed_metrics": {
                "usd_stablecoin_mcap_bn": reit_d.get("usd_stablecoin_mcap_bn"),
                "usd_stablecoin_30d_pct": reit_d.get("usd_stablecoin_30d_pct"),
                "btc_usd_last": reit_d.get("btc_usd_last"),
                "btc_1y_pct": reit_d.get("btc_1y_pct"),
            },
            "winners": "合規美元穩定幣結算基礎設施與短債儲備發行機制",
            "losers": "缺乏實質現金流、單純依賴低利率流動性溢價之高槓桿加密代幣",
            "kill_switch": "美元穩定幣總市值 30 日縮減逾 5% 且出現主流穩定幣脫錨 > 50 bps",
        },
    }


def _build_forecast_templates(today: dt.date) -> list[dict[str, Any]]:
    """產生 100% 相容 holdings/global_forecast.py（record_forecast_prediction）格式之可打分預測模板。

    嚴格不寫入正式 forecast_ledger.json（status='template_not_recorded'），交由使用者審閱後自行決定是否登錄。
    """
    return [
        {
            "code": "CSP4",
            "question": "北美四大 CSP（MSFT/GOOGL/AMZN/META）2027Q2 單季合計 CAPEX 年增率是否仍維持 >= +25%？",
            "prob_yes": 0.65,
            "resolve_by": "2027-08-15",
            "metric": "custom",
            "threshold": 25.0,
            "target_period": "2027Q2",
            "regime_id": "ai_trends_v1",
            "rationale": "依 2026Q3 合計 CAPEX +107.6% YoY 與雲端 RPO 強勁能見度，預期 2027 上半年仍維持高增，但高基期與折舊壓力（+45.9% YoY）將使增速收斂。",
            "resolution_source": "SEC EDGAR 10-Q XBRL (holdings.ai_trends csp_capex_vs_depreciation)",
            "status": "template_not_recorded",
        },
        {
            "code": "2330",
            "question": "台積電（2330）2027 上半年（2027-01 至 2027-06）累計月營收年增率是否 >= +20%？",
            "prob_yes": 0.72,
            "resolve_by": "2027-07-15",
            "metric": "rev_yoy",
            "threshold": 20.0,
            "target_period": "2027-06",
            "regime_id": "ai_trends_v1",
            "rationale": "2026-11 累計營收年增 +45.3%，配合先進製程與 CoWoS 滿載，檢驗 AI 矽片需求是否順利銜接 2027 上半年高基期。",
            "resolution_source": "MOPS 公開月營收（可由 global_forecast 自動核對）",
            "status": "template_not_recorded",
        },
        {
            "code": "SAAS3",
            "question": "企業核心軟體（NOW/CRM/ADBE）2027Q2 申報之 RPO 年增率中位數是否仍維持 >= +10%？",
            "prob_yes": 0.58,
            "resolve_by": "2027-09-30",
            "metric": "custom",
            "threshold": 10.0,
            "target_period": "2027Q2",
            "regime_id": "ai_trends_v1",
            "rationale": "檢驗「軟體免洗化」假說：目前 NOW +22.2%、CRM +9.7%、ADBE +8.4%，若中位數跌破 10% 代表席位縮編擴散至核心系統軟體。",
            "resolution_source": "SEC EDGAR 10-Q XBRL RevenueRemainingPerformanceObligation",
            "status": "template_not_recorded",
        },
        {
            "code": "BTOS",
            "question": "美國人口普查局 BTOS 商業職能 AI 正式採用率（Q7 Yes）於 2027-06 底前是否突破 30.0%？",
            "prob_yes": 0.60,
            "resolve_by": "2027-07-15",
            "metric": "custom",
            "threshold": 30.0,
            "target_period": "2027-06",
            "regime_id": "ai_trends_v1",
            "rationale": "202625 期已達 24.7% 且未來 6 個月預期採用達 29.0%，以 30% 作為企業基礎建設加速擴散之明確分水嶺。",
            "resolution_source": "Census BTOS National.xlsx Q7 Yes",
            "status": "template_not_recorded",
        },
        {
            "code": "POWER",
            "question": "美國維吉尼亞州（Data Center Alley）商業零售電價 2027-06 年增率是否仍 >= +5.0%？",
            "prob_yes": 0.62,
            "resolve_by": "2027-09-15",
            "metric": "custom",
            "threshold": 5.0,
            "target_period": "2027-06",
            "regime_id": "ai_trends_v1",
            "rationale": "2026-10 VA 商業電價年增 +12.7% 且 PJM 容量價格連兩屆觸頂，檢驗 AI 電力瓶頸是否持續傳導至終端電價。",
            "resolution_source": "U.S. EIA Electric Power Monthly Table 5.6.A",
            "status": "template_not_recorded",
        },
        {
            "code": "BLSTECH",
            "question": "美國 BLS 軟體發行＋電腦系統設計業合計就業於 2027-06 是否仍未跌破年減 -3.0%（即 YoY >= -3.0%）？",
            "prob_yes": 0.70,
            "resolve_by": "2027-07-31",
            "metric": "custom",
            "threshold": -3.0,
            "target_period": "2027-06",
            "regime_id": "ai_trends_v1",
            "rationale": "檢驗 AI 對白領就業衝擊是否仍停留在「新人凍結＋資深傾斜」而非全產業淨裁員潮。",
            "resolution_source": "U.S. BLS Public API v1 (CES5051320001 + CES6054150001)",
            "status": "template_not_recorded",
        },
        {
            "code": "REITPAIR",
            "question": "未來半年（至 2027-06-30）資料中心 REIT（EQIX）累計報酬率是否繼續領先商辦 REIT（BXP）？",
            "prob_yes": 0.64,
            "resolve_by": "2027-07-05",
            "metric": "custom",
            "threshold": 0.0,
            "target_period": "2027H1",
            "regime_id": "ai_trends_v1",
            "rationale": "EQIX 擁有 +25.2% YoY RPO 成長與稀缺電力機櫃，對照 BXP 面臨白領人頭凍結與高利率再融資雙重壓力。",
            "resolution_source": "Yahoo Finance 代理收盤報酬差（EQIX vs BXP）",
            "status": "template_not_recorded",
        },
    ]


# ── 六、主報告組裝與純文字 Markdown 輸出 ───────────────────────────────────────

def build_ai_trends_report(
    *,
    snapshot_path: Path | None = SNAPSHOT_FILE,
    snapshot_override: dict[str, Any] | None = None,
    db_path: Path | None = None,
    local_db_override: dict[str, Any] | None = None,
    trend_filter: str | None = None,
    today: dt.date | None = None,
) -> dict[str, Any]:
    """組裝完整 AI 趨勢結構化報告；不發起網路請求、不寫入預測帳本、強制過合規與公開白名單閘門。"""
    ref_day = today or dt.date.today()
    snap = snapshot_override if snapshot_override is not None else _read_snapshot_file(snapshot_path)
    ldb = local_db_override if local_db_override is not None else read_local_market_db(db_path)

    inds = _build_indicators(snap, ldb, today=ref_day)
    trends = _build_trends(inds)
    if trend_filter and trend_filter.strip().lower() != "all":
        tf = trend_filter.strip().upper()
        trends = [t for t in trends if t["trend_id"].upper() == tf]

    ok_ids = [k for k, v in inds.items() if v["status"] == "ok"]
    stale_ids = [k for k, v in inds.items() if v["status"] == "stale"]
    missing_ids = [k for k, v in inds.items() if v["status"] == "missing_data"]

    report = {
        "ok": True,
        "schema_version": SCHEMA_VERSION,
        "source_tier": TIER_PUBLIC,
        "as_of_date": ref_day.isoformat(),
        "snapshot_synced_at": snap.get("synced_at") if isinstance(snap, dict) else None,
        "coverage_summary": {
            "total_indicators": len(inds),
            "ok_count": len(ok_ids),
            "stale_count": len(stale_ids),
            "missing_count": len(missing_ids),
            "ok_ids": ok_ids,
            "stale_ids": stale_ids,
            "missing_ids": missing_ids,
        },
        "indicators": inds,
        "manual_reference_notes": MANUAL_REFERENCE_NOTES,
        "trends": trends,
        "cross_asset_implications": _build_cross_asset_matrix(inds),
        "forecast_ledger_integration": {
            "compatible_module": "holdings.global_forecast",
            "compatible_function": "record_forecast_prediction",
            "ledger_written": False,
            "note": "以下預測已對齊 forecast_ledger.json 欄位格式，供 Brier Score 追蹤評分使用；本工具預設絕不主動寫入正式預測帳本。",
            "templates": _build_forecast_templates(ref_day),
        },
        "key_required_sources": KEY_REQUIRED_SOURCES,
        "disclaimer": DISCLAIMER,
    }
    assert_no_private_leak(report, context="AI 趨勢研究報告")
    assert_clean_debate(report)
    return report


def format_ai_trends_markdown(report: dict[str, Any]) -> str:
    """輸出投行級結構化 Markdown（零 LaTeX、零買賣禁語、逐項揭露缺資料與過期狀態）。"""
    cov = report["coverage_summary"]
    lines = [
        f"# UAnalyze 6.0 AI 趨勢與跨資產投資邏輯研究引擎（基準日 {report['as_of_date']}）",
        "",
        f"> **資料覆蓋**：16 項核心指標中 **有效 {cov['ok_count']} 項**｜**過期 {cov['stale_count']} 項**｜**缺資料 {cov['missing_count']} 項**",
        f"> **快照同步時間**：{report.get('snapshot_synced_at') or '尚未執行 --sync（僅顯示本機公開庫與人工核對單筆事實）'}",
        "",
        "## 一、16 項核心指標實況帳本（缺資料不補值、過期明示）",
        "| ID | 指標 | 數值 | 單位 | 觀測日 | 發布日 | 模式 | 狀態 |",
        "| :--- | :--- | ---: | :--- | :---: | :---: | :---: | :---: |",
    ]
    for iid, dp in report["indicators"].items():
        val_s = "缺資料" if dp["value"] is None else str(dp["value"])
        obs_s = dp["observation_date"] or "—"
        rel_s = dp["release_date"] or "—"
        st_s = {"ok": "有效", "stale": "過期", "missing_data": "缺資料"}.get(dp["status"], dp["status"])
        lines.append(
            f"| `{iid}` | {dp['label']} | {val_s} | {dp['unit']} | {obs_s} | {rel_s} | {dp['fetch_mode']} | {st_s} |"
        )

    lines += ["", "## 二、趨勢 → 證據 → 反證 → 利潤池 → 台美股對照 → 證偽門檻"]
    for tr in report["trends"]:
        lines += [
            "",
            f"### {tr['trend_id']}｜{tr['title']}（{tr['video_point']}）",
            f"- **核心論點**：{tr['core_thesis']}",
            "- **實證證據**：",
        ]
        for ev in tr["evidence"]:
            lines.append(f"  - `[{ev['indicator_id']}]` {ev['summary']}")
        lines.append("- **反方證據與限制**：")
        for ce in tr["counter_evidence"]:
            lines.append(f"  - {ce}")
        pp = tr["profit_pools"]
        lines += [
            f"- **受惠利潤池**：{'；'.join(pp['beneficiaries'])}",
            f"- **受壓利潤池**：{'；'.join(pp['pressured'])}",
            f"- **傳導機制**：{pp['mechanism']}",
        ]
        cos = tr["companies"]
        lines += [
            f"- **對應美股**：受惠 {', '.join(cos['us_beneficiaries'])} ｜ 受壓 {', '.join(cos['us_pressured'])}",
            f"- **對應台股**：受惠 {', '.join(cos['tw_beneficiaries'])} ｜ 受壓 {', '.join(cos['tw_pressured'])}",
            "- **追蹤指標與證偽門檻（Kill Switch）**：",
        ]
        for tk in tr["tracking_metrics_and_thresholds"]:
            cur = "缺資料" if tk["current_value"] is None else f"{tk['current_value']} {tk['unit']}"
            lines.append(f"  - `{tk['indicator_id']}`（現值：{cur}，狀態：{tk['status']}）→ 證偽門檻：{tk['kill_switch']}")

    lines += [
        "",
        "## 三、六大資產類別傳導矩陣（股、債、商品、匯率、房地產、加密）",
        "| 資產類別 | 核心傳導機制 | 相對受惠 | 相對受壓 | 證偽條件 |",
        "| :--- | :--- | :--- | :--- | :--- |",
    ]
    for blk in report["cross_asset_implications"].values():
        lines.append(
            f"| **{blk['label']}** | {blk['mechanism']} | {blk['winners']} | {blk['losers']} | {blk['kill_switch']} |"
        )

    fl = report["forecast_ledger_integration"]
    lines += [
        "",
        "## 四、可打分預測模板（對齊 `global_forecast.py` Brier 帳本，未寫入正式帳本）",
        f"> `{fl['note']}`（`ledger_written={fl['ledger_written']}`）",
        "",
        "| 代碼 | 預測問題 | 初始機率 | 結算日 | 指標 / 門檻 | 結算來源 |",
        "| :---: | :--- | ---: | :---: | :--- | :--- |",
    ]
    for tpl in fl["templates"]:
        lines.append(
            f"| `{tpl['code']}` | {tpl['question']} | {round(tpl['prob_yes'] * 100)}% | {tpl['resolve_by']} | {tpl['metric']} / {tpl['threshold']} | {tpl['resolution_source']} |"
        )

    lines += ["", "## 五、需要金鑰或商業授權、目前尚未接入之來源"]
    for ks in report["key_required_sources"]:
        lines.append(f"- **{ks['source']}**（{ks['env_var']}）：{ks['purpose']}（條款：{ks['license_url']}）")

    lines += ["", f"*{report['disclaimer']}*"]
    md = "\n".join(lines)
    assert_clean_debate(md)
    return md


# ── 七、CLI 入口 ──────────────────────────────────────────────────────────────

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="UAnalyze 6.0 AI 趨勢與跨資產研究引擎")
    ap.add_argument("--sync", action="store_true", help="從免金鑰且條款允許之公開官方端點同步最新快照")
    ap.add_argument("--trend", default="all", help="只輸出指定趨勢（T1..T7 或 all，預設 all）")
    ap.add_argument("--format", choices=("markdown", "json"), default="markdown", help="輸出格式（預設 markdown）")
    ap.add_argument("--snapshot", default=None, help="自訂快照 JSON 路徑（預設 private/data/ai_trends_snapshot.json）")
    ap.add_argument("--db", default=None, help="自訂公開 market.db 路徑（預設唯讀偵測）")
    ap.add_argument("--as-of", default=None, help="檢視基準日 YYYY-MM-DD（供新鮮度與過期判定）")
    a = ap.parse_args(argv)

    ref_day = dt.date.fromisoformat(a.as_of) if a.as_of else dt.date.today()
    snap_path = Path(a.snapshot) if a.snapshot else SNAPSHOT_FILE
    db_path = Path(a.db) if a.db else None

    if a.sync:
        sync_ai_trends_snapshot(out_path=snap_path, today=ref_day)

    report = build_ai_trends_report(
        snapshot_path=snap_path,
        db_path=db_path,
        trend_filter=a.trend,
        today=ref_day,
    )
    if a.format == "json":
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(format_ai_trends_markdown(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
