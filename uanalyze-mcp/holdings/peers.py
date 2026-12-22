"""UAnalyze 5.0 Stage 2：台股細分供應鏈圖譜 × 同業並排 PK 擂台引擎（免持股 CSV、零外網毫秒級）。

核心能力：
1. 16 條台股實戰細分產業鏈圖譜（彌補證交所 34 類粗分類混雜滑鼠廠與 AI 水冷散熱廠之痛點），
   標註每家公司之上中下游位置（上游材料設備 / 中游製造零組件 / 下游系統品牌）、龍頭 vs 二線定位、
   連動原物料與景氣循環風險；並支援本機 private/data/supply_chains_custom.json 自由擴充。
2. 三種彈性組池：
   - 題材關鍵字（如「水冷」、「CoWoS」、「CPO」、「重電」、「AI伺服器」、「記憶體」）
   - 單一股票代號（優先命中細分供應鏈；圖譜外冷門股自動從同官方產業取營收規模最接近之對手）
   - 任意自訂 2～8 檔代號並排 PK（如「3017,3324,3653」）
3. 五維深度橫向 PK：
   - 近 5 季同池「相對營收市占率消長（Share Shift）」：揪出誰在搶市占、誰在丟份額
   - 毛利率 × 總資產週轉率四象限定位（Q1 霸主 / Q2 利基設備 / Q3 薄利高週轉 / Q4 邊緣）
   - 杜邦三因子並排（ROE ＝ 淨利率 × 總資產週轉 × 權益乘數）與驅動型態標記
   - 三率 YoY、營業費用飛輪 DOL、本業純度排雷、F-Score、反推隱含成長率並排
   - 龍頭（抗震定價權）vs 二線（高彈性追趕）角色定位（方法庫第 27 節）＋ 原物料成本敏感度連動

嚴格遵守：零買賣推介禁語、零 LaTeX 數學語法、100% 本機確定性數據計算。

用法（在 uanalyze-mcp 資料夾）：
  python -X utf8 -m holdings.peers --query 水冷
  python -X utf8 -m holdings.peers --query 2467
  python -X utf8 -m holdings.peers --codes 3017,3324,3653,8996
  python -X utf8 -m holdings.peers --list-chains
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import statistics
import sys
from typing import Any

from .card import G2_LOW, implied_growth
from .fundamentals import compute_market_fundamentals
from .portfolio import PRIVATE
from .store import Store

DISCLAIMER = (
    "免責聲明：本同業供應鏈並排對照與市占／四象限／原物料試算完全由官方公開財報與行情數據確定性計算，"
    "僅供產業結構與競爭力研究參考，不構成任何買進、賣出或個人化投資建議。"
)

CUSTOM_CHAINS_PATH = PRIVATE / "data" / "supply_chains_custom.json"

# ── 一、台股 16 條核心細分產業鏈圖譜（開源可維護） ────────────────────────────

# 原物料敏感度參數（對齊 uanalyze_commodity_tracker.INDUSTRY_PROFILES）
COMMODITY_SENSITIVITY_PROFILES: dict[str, dict[str, Any]] = {
    "COPPER_COOLING": {
        "commodity": "COPPER", "commodity_name": "銅價（散熱銅板／熱管）",
        "material_ratio": 0.65, "commodity_weight": 0.40, "pass_through_rate": 0.50,
    },
    "COPPER_CCL": {
        "commodity": "COPPER", "commodity_name": "銅價（HVLP 銅箔／CCL）",
        "material_ratio": 0.65, "commodity_weight": 0.35, "pass_through_rate": 0.55,
    },
    "COPPER_CONN": {
        "commodity": "COPPER", "commodity_name": "銅價與鍍金（高速連接器）",
        "material_ratio": 0.55, "commodity_weight": 0.30, "pass_through_rate": 0.45,
    },
    "SILVER_MLCC": {
        "commodity": "SILVER", "commodity_name": "白銀／鈀金（MLCC 電極漿料）",
        "material_ratio": 0.50, "commodity_weight": 0.25, "pass_through_rate": 0.40,
    },
    "OIL_CHEM": {
        "commodity": "OIL_WTI", "commodity_name": "原油／石化原料",
        "material_ratio": 0.75, "commodity_weight": 0.65, "pass_through_rate": 0.50,
    },
    "OIL_SHIPPING": {
        "commodity": "OIL_WTI", "commodity_name": "船用燃油（原油連動）",
        "material_ratio": 0.35, "commodity_weight": 0.60, "pass_through_rate": 0.45,
    },
}

SUPPLY_CHAINS: dict[str, dict[str, Any]] = {
    "cowos_equip": {
        "id": "cowos_equip",
        "name": "CoWoS 先進封裝設備與無塵室廠務",
        "aliases": ["cowos", "先進封裝", "半導體設備", "設備", "濕製程", "廠務", "無塵室"],
        "summary": "受惠台積電 CoWoS／SoIC 與全球先進製程擴產，屬長交期客製設備／工程模式，合約負債領先營收 2～4 季。",
        "key_drivers": ["台積電與封測廠年度 CAPEX", "合約負債佔單季營收比重", "在製品存貨與裝機驗收節奏"],
        "commodity_profile": None,
        "cyclical_risk": "中等（高度連動晶圓代工資本支出週期，驗收認列易使單月營收跳動）",
        "members": [
            {"code": "2467", "role": "上游熱處理／貼合設備", "layer": "上游設備", "tier": "一線核心"},
            {"code": "6187", "role": "點膠／貼合／AOI 檢測設備", "layer": "上游設備", "tier": "一線核心"},
            {"code": "3131", "role": "濕製程設備龍頭", "layer": "上游設備", "tier": "龍頭"},
            {"code": "3583", "role": "濕製程設備＋再生晶圓", "layer": "上游設備", "tier": "一線核心"},
            {"code": "6640", "role": "挑揀機／晶片封裝設備", "layer": "上游設備", "tier": "二線高彈性"},
            {"code": "3413", "role": "應用材料核心模組代工", "layer": "上游設備", "tier": "一線核心"},
            {"code": "2404", "role": "無塵室與廠務工程龍頭", "layer": "廠務工程", "tier": "龍頭"},
            {"code": "6196", "role": "廠務系統＋極紫外光模組", "layer": "廠務工程", "tier": "一線核心"},
            {"code": "6139", "role": "無塵室機電工程", "layer": "廠務工程", "tier": "二線高彈性"},
            {"code": "5536", "role": "無塵室與綠色工程", "layer": "廠務工程", "tier": "二線高彈性"},
        ],
    },
    "liquid_cooling": {
        "id": "liquid_cooling",
        "name": "AI 伺服器水冷散熱與均熱片",
        "aliases": ["水冷", "散熱", "液冷", "cdU", "水冷板", "均熱片", "cooling", "thermal"],
        "summary": "AI GPU 單晶片功耗跨過 1000W～3000W 帶動氣冷轉液冷（水冷板／CDU／快接頭／均熱片），單機價值量倍增。",
        "key_drivers": ["水冷板與 CDU 滲透率", "良率與毛利率剪刀差", "銅價成本轉嫁能力"],
        "commodity_profile": "COPPER_COOLING",
        "cyclical_risk": "低～中（世代規格升級驅動，須防二線殺價與新舊機櫃換代空窗）",
        "members": [
            {"code": "3017", "role": "3D VC／水冷板／機櫃散熱龍頭", "layer": "中游零組件", "tier": "龍頭"},
            {"code": "3324", "role": "水冷板／分歧管／CDU 模組", "layer": "中游零組件", "tier": "一線核心"},
            {"code": "3653", "role": "均熱片與 ILM 扣件龍頭", "layer": "上游關鍵件", "tier": "龍頭"},
            {"code": "8996", "role": "CDU 熱交換器與液冷機構", "layer": "中游零組件", "tier": "二線高彈性"},
            {"code": "6805", "role": "液冷快接頭與滑軌轉軸", "layer": "上游關鍵件", "tier": "二線高彈性"},
            {"code": "2421", "role": "伺服器高壓散熱風扇", "layer": "中游零組件", "tier": "一線核心"},
            {"code": "3338", "role": "散熱模組與水冷零組件", "layer": "中游零組件", "tier": "二線高彈性"},
            {"code": "3483", "role": "筆電與伺服器散熱模組", "layer": "中游零組件", "tier": "二線高彈性"},
        ],
    },
    "ccl_pcb": {
        "id": "ccl_pcb",
        "name": "AI 高階銅箔基板（CCL）與伺服器 PCB",
        "aliases": ["ccl", "pcb", "銅箔基板", "伺服器板", "銅箔", "玻纖布", "m7", "m8"],
        "summary": "AI 伺服器主板層數由 16 層拉升至 28～32 層且材料升級至 M7／M8 極低損耗等級，高階產能供需緊俏。",
        "key_drivers": ["高階 M7/M8 材料市占", "伺服器板層數與 ASP 提升", "銅箔與玻纖布報價傳導"],
        "commodity_profile": "COPPER_CCL",
        "cyclical_risk": "中等（上游銅箔／玻纖布具報價週期；高階 CCL／PCB 靠認證壁壘維持毛利）",
        "members": [
            {"code": "8358", "role": "HVLP 高頻高速電解銅箔", "layer": "上游材料", "tier": "二線高彈性"},
            {"code": "1815", "role": "Low-Dk 電子級玻纖紗布", "layer": "上游材料", "tier": "二線高彈性"},
            {"code": "2383", "role": "高階 AI CCL 全球龍頭", "layer": "中游材料", "tier": "龍頭"},
            {"code": "6274", "role": "高速網通與 AI 伺服器 CCL", "layer": "中游材料", "tier": "一線核心"},
            {"code": "6213", "role": "伺服器與車用 CCL", "layer": "中游材料", "tier": "二線高彈性"},
            {"code": "2368", "role": "高層數 AI 伺服器 PCB 龍頭", "layer": "下游製造", "tier": "龍頭"},
            {"code": "3044", "role": "伺服器／記憶體／車用 PCB", "layer": "下游製造", "tier": "一線核心"},
            {"code": "2313", "role": "低軌衛星與 AI HDI 板", "layer": "下游製造", "tier": "一線核心"},
        ],
    },
    "abf_substrate": {
        "id": "abf_substrate",
        "name": "ABF 與 BT 先進封裝載板",
        "aliases": ["abf", "載板", "ic載板", "bt載板"],
        "summary": "隨 AI GPU／ASIC 晶片面積擴大與層數增加，高階 ABF 載板走出 2022-2024 去庫存低谷，進入稼動率修復期。",
        "key_drivers": ["AI 晶片大尺寸載板層數與良率", "產能稼動率與折舊壓力峰值", "存銷比由高檔回落"],
        "commodity_profile": "COPPER_CCL",
        "cyclical_risk": "中高（重資本擴產具明顯供需與折舊週期）",
        "members": [
            {"code": "3037", "role": "全球 ABF 載板產能龍頭", "layer": "中游製造", "tier": "龍頭"},
            {"code": "8046", "role": "高階 ABF 與網通載板", "layer": "中游製造", "tier": "一線核心"},
            {"code": "3189", "role": "BT 與 ABF 載板", "layer": "中游製造", "tier": "二線高彈性"},
        ],
    },
    "cpo_optical": {
        "id": "cpo_optical",
        "name": "CPO 矽光子與 800G／1.6T 高速光通訊",
        "aliases": ["cpo", "矽光子", "光通訊", "800g", "1.6t", "交換器", "光收發"],
        "summary": "AI 叢集跨機櫃頻寬瓶頸推動 800G 轉向 1.6T 與共同封裝光學（CPO），上游磊晶、光纖陣列與高速交換器同步升級。",
        "key_drivers": ["CSP 800G/1.6T 採購放量", "CPO 認證進度與量產時程", "高毛利產品營收比重"],
        "commodity_profile": None,
        "cyclical_risk": "中高（題材評價波動大，須嚴格檢驗實質營收與營益率兌現度）",
        "members": [
            {"code": "3081", "role": "矽光雷射磊晶片上游", "layer": "上游磊晶", "tier": "二線高彈性"},
            {"code": "3363", "role": "CPO 光纖陣列連接器（FAU）", "layer": "上游光件", "tier": "二線高彈性"},
            {"code": "6442", "role": "美系資料中心光被動元件", "layer": "中游元件", "tier": "一線核心"},
            {"code": "3163", "role": "光纖被動元件與分波多工器", "layer": "中游元件", "tier": "二線高彈性"},
            {"code": "4979", "role": "光通訊主動元件與代工", "layer": "中游元件", "tier": "二線高彈性"},
            {"code": "3450", "role": "高速雷射封測與光收發代工", "layer": "中游封測", "tier": "一線核心"},
            {"code": "4977", "role": "高速光收發模組", "layer": "下游模組", "tier": "二線高彈性"},
            {"code": "2345", "role": "白牌 800G AI 網路交換器龍頭", "layer": "下游系統", "tier": "龍頭"},
        ],
    },
    "ai_server_mech": {
        "id": "ai_server_mech",
        "name": "AI 伺服器整機櫃、電源、滑軌、機殼與 BBU",
        "aliases": ["ai伺服器", "伺服器", "機殼", "滑軌", "bbu", "電源", "nvl72", "gb200", "gb300", "rubin"],
        "summary": "整機櫃架構（120kW+）拉高電源瓦數、備援電池（BBU）、高負重滑軌與液冷機殼技術壁壘，與下游組裝形成利潤分層。",
        "key_drivers": ["四大美股 CSP 資本支出指引", "高階電源／BBU／滑軌毛利護城河", "整機櫃出貨轉換期營運資金"],
        "commodity_profile": "COPPER_CONN",
        "cyclical_risk": "低～中（下游組裝毛利薄、看規模週轉；關鍵零組件滑軌／電源享高毛利護城河）",
        "members": [
            {"code": "2059", "role": "高負重伺服器滑軌全球霸主", "layer": "上游關鍵件", "tier": "龍頭"},
            {"code": "2308", "role": "AI 伺服器電源與液冷系統龍頭", "layer": "上游關鍵件", "tier": "龍頭"},
            {"code": "2301", "role": "伺服器電源與 BBU 方案", "layer": "上游關鍵件", "tier": "一線核心"},
            {"code": "6781", "role": "資料中心 BBU 電池模組龍頭", "layer": "上游關鍵件", "tier": "龍頭"},
            {"code": "3211", "role": "BBU 備援電池與儲能", "layer": "上游關鍵件", "tier": "二線高彈性"},
            {"code": "8210", "role": "高階 AI 伺服器機殼龍頭", "layer": "中游機構件", "tier": "龍頭"},
            {"code": "3013", "role": "液冷機櫃與伺服器機殼", "layer": "中游機構件", "tier": "二線高彈性"},
            {"code": "6669", "role": "純白牌 AI／ASIC 伺服器組裝", "layer": "下游整機", "tier": "龍頭"},
            {"code": "2382", "role": "AI 整機櫃系統代工龍頭", "layer": "下游整機", "tier": "龍頭"},
            {"code": "3231", "role": "AI GPU 基板與整機代工", "layer": "下游整機", "tier": "一線核心"},
            {"code": "2317", "role": "全球最大 AI 機櫃垂直整合", "layer": "下游整機", "tier": "龍頭"},
        ],
    },
    "heavy_power": {
        "id": "heavy_power",
        "name": "重電變壓器與電網電力基建",
        "aliases": ["重電", "變壓器", "電網", "電力", "強韌電網", "配電"],
        "summary": "美國電網汰舊＋AI 資料中心用電暴增＋台電強韌電網計畫，長交期變壓器與 GIS 開關在手訂單直通多年。",
        "key_drivers": ["外銷美國變壓器比重與毛利率", "合約負債水位與交期能見度", "銅價與矽鋼片成本"],
        "commodity_profile": "COPPER_CONN",
        "cyclical_risk": "中等（屬專案長單，須追蹤擴產進度與美國基建關稅政策）",
        "members": [
            {"code": "1519", "role": "高壓變壓器外銷龍頭", "layer": "核心設備", "tier": "龍頭"},
            {"code": "1513", "role": "GIS 氣體絕緣開關龍頭", "layer": "核心設備", "tier": "龍頭"},
            {"code": "1503", "role": "重電變壓器與開關大廠", "layer": "核心設備", "tier": "一線核心"},
            {"code": "1514", "role": "配電盤與晶圓廠不斷電設備", "layer": "核心設備", "tier": "二線高彈性"},
            {"code": "1504", "role": "馬達、電力工程與節能", "layer": "系統整合", "tier": "一線核心"},
            {"code": "1609", "role": "電力電纜與儲能", "layer": "上游線纜", "tier": "二線高彈性"},
        ],
    },
    "foundry_osat": {
        "id": "foundry_osat",
        "name": "先進製程晶圓代工、封測與測試介面",
        "aliases": ["晶圓代工", "封測", "測試", "探針卡", "測試座", "osat", "foundry"],
        "summary": "AI 晶片先進製程與高功耗預燒測試時間成倍拉長，帶動純測試代工、高階探針卡與測試座結構性成長。",
        "key_drivers": ["先進製程／CoWoS 產能利用率", "高階測試時間與預燒爐擴產", "資本支出折舊 vs 毛利率平衡"],
        "commodity_profile": None,
        "cyclical_risk": "低～中（先進節點與測試介面護城河高；成熟製程具供需循環）",
        "members": [
            {"code": "2330", "role": "全球先進晶圓代工與 CoWoS 霸主", "layer": "晶圓代工", "tier": "龍頭"},
            {"code": "2303", "role": "成熟製程晶圓代工", "layer": "晶圓代工", "tier": "一線核心"},
            {"code": "5347", "role": "電源管理與特殊製程代工", "layer": "晶圓代工", "tier": "一線核心"},
            {"code": "3711", "role": "全球封測龍頭（先進封裝外溢）", "layer": "中游封測", "tier": "龍頭"},
            {"code": "2449", "role": "AI 晶片純測試代工龍頭", "layer": "中游測試", "tier": "龍頭"},
            {"code": "6239", "role": "記憶體與邏輯封測大廠", "layer": "中游封測", "tier": "一線核心"},
            {"code": "3265", "role": "先進封裝與晶圓測試", "layer": "中游封測", "tier": "二線高彈性"},
            {"code": "6515", "role": "高頻高速測試座（Socket）龍頭", "layer": "測試介面", "tier": "龍頭"},
            {"code": "6223", "role": "MEMS 探針卡與工程機台龍頭", "layer": "測試介面", "tier": "龍頭"},
            {"code": "6510", "role": "先進製程測試載板與探針卡", "layer": "測試介面", "tier": "二線高彈性"},
        ],
    },
    "ic_design_ip": {
        "id": "ic_design_ip",
        "name": "IC 設計、ASIC 客製晶片與矽智財（IP）",
        "aliases": ["ic設計", "asic", "ip", "矽智財", "晶片設計", "bmc"],
        "summary": "輕資產高毛利商業模式：研發費用一旦被營收跨越，營業利益呈非線性放大（營運槓桿飛輪）。",
        "key_drivers": ["CSP 自研 ASIC 開案數與量產轉換", "毛利率穩定度與研發費用率稀釋", "權利金與 NRE 結構"],
        "commodity_profile": None,
        "cyclical_risk": "低～中（高毛利輕資產，主要風險為單一大客戶開案遞延或市占流失）",
        "members": [
            {"code": "3529", "role": "嵌入式非揮發性記憶體 IP 龍頭", "layer": "上游 IP", "tier": "龍頭"},
            {"code": "6643", "role": "高速介面與基礎元件 IP", "layer": "上游 IP", "tier": "二線高彈性"},
            {"code": "3661", "role": "雲端 AI ASIC 設計服務龍頭", "layer": "ASIC 服務", "tier": "龍頭"},
            {"code": "3443", "role": "台積電體系 ASIC 設計服務", "layer": "ASIC 服務", "tier": "一線核心"},
            {"code": "5274", "role": "伺服器遠端管理晶片（BMC）全球霸主", "layer": "利基晶片", "tier": "龍頭"},
            {"code": "2454", "role": "旗艦手機 SoC 與雲端 ASIC 大廠", "layer": "綜合 IC", "tier": "龍頭"},
            {"code": "2379", "role": "網通與高速乙太網路晶片", "layer": "網通 IC", "tier": "一線核心"},
            {"code": "3034", "role": "顯示驅動與 OLED 控制晶片", "layer": "顯示 IC", "tier": "一線核心"},
        ],
    },
    "memory_cycle": {
        "id": "memory_cycle",
        "name": "記憶體製造、控制晶片與模組（標準品景氣循環）",
        "aliases": ["記憶體", "dram", "nand", "flash", "模組", "hbm", "memory"],
        "summary": "典型標準品大宗景氣循環賽道：報價飆升期毛利與 ROE 暴衝、本益比極低（常為循環高點陷阱），須並看 PB 位階與存銷比。",
        "key_drivers": ["DRAM/NAND 現貨與合約報價斜率", "存銷比是否由低檔反轉抬頭", "近 5 年 PB 淨值比位階（非低 PE）"],
        "commodity_profile": None,
        "cyclical_risk": "極高（景氣循環典型代表：低 PE 高 ROE 常出現在景氣高峰，嚴禁機械式當成低估成長股）",
        "members": [
            {"code": "2408", "role": "標準型 DRAM 製造龍頭", "layer": "上游製造", "tier": "龍頭"},
            {"code": "2344", "role": "利基型 DRAM 與 NOR Flash", "layer": "上游製造", "tier": "一線核心"},
            {"code": "2337", "role": "NOR Flash 與 ROM 製造", "layer": "上游製造", "tier": "一線核心"},
            {"code": "3006", "role": "利基型記憶體 IC 設計", "layer": "中游設計", "tier": "二線高彈性"},
            {"code": "5351", "role": "利基型 DRAM 與 AI 邊緣記憶體 IC", "layer": "中游設計", "tier": "二線高彈性"},
            {"code": "8299", "role": "NAND 控制晶片與企業級 SSD 龍頭", "layer": "中游控制", "tier": "龍頭"},
            {"code": "5289", "role": "工控高階記憶體模組龍頭", "layer": "下游模組", "tier": "龍頭"},
            {"code": "3260", "role": "消費與電競記憶體模組龍頭", "layer": "下游模組", "tier": "龍頭"},
            {"code": "2451", "role": "品牌記憶體與儲存模組", "layer": "下游模組", "tier": "一線核心"},
            {"code": "4967", "role": "電競與 DDR5 記憶體模組", "layer": "下游模組", "tier": "二線高彈性"},
            {"code": "8271", "role": "工控與消費記憶體模組", "layer": "下游模組", "tier": "二線高彈性"},
        ],
    },
    "connector_cable": {
        "id": "connector_cable",
        "name": "高速連接器、線束與大電流電源線",
        "aliases": ["連接器", "線束", "電源線", "aec", "busbar", "connector"],
        "summary": "AI 伺服器高速傳輸（PCIe 5/6、AEC 主動銅纜）與大電流配電拉升連接器規格與毛利結構。",
        "key_drivers": ["伺服器 CPU Socket 與高速線纜滲透率", "銅與鍍金原物料成本轉嫁", "產品組合毛利率爬升"],
        "commodity_profile": "COPPER_CONN",
        "cyclical_risk": "低～中（高階認證門檻高；消費電子占比高者具季節波動）",
        "members": [
            {"code": "3533", "role": "伺服器 CPU Socket 連接器龍頭", "layer": "核心連接器", "tier": "龍頭"},
            {"code": "3665", "role": "高速線束、AEC 銅纜與電源線龍頭", "layer": "高速線束", "tier": "龍頭"},
            {"code": "3023", "role": "綠能／醫療／工控客製化線束", "layer": "客製線束", "tier": "一線核心"},
            {"code": "3526", "role": "伺服器高頻大電流連接器", "layer": "核心連接器", "tier": "二線高彈性"},
            {"code": "6290", "role": "資料中心大電流電源線", "layer": "電源線束", "tier": "二線高彈性"},
        ],
    },
    "passive_components": {
        "id": "passive_components",
        "name": "被動元件（MLCC／電感／電容／保護元件）",
        "aliases": ["被動元件", "mlcc", "電感", "電容", "被動"],
        "summary": "電子產品標準基礎件具景氣循環特性，AI 伺服器高容高壓 MLCC 與車用產品支撐龍頭毛利。",
        "key_drivers": ["通路存貨天數與稼動率", "高階車用／AI 占比", "白銀／鈀金／銅電極材料成本"],
        "commodity_profile": "SILVER_MLCC",
        "cyclical_risk": "高（標準品具明顯庫存循環，須搭存銷比與 PB 河流圖檢視）",
        "members": [
            {"code": "2327", "role": "全球被動元件整合龍頭", "layer": "綜合龍頭", "tier": "龍頭"},
            {"code": "2492", "role": "MLCC 與晶片電阻大廠", "layer": "中游製造", "tier": "一線核心"},
            {"code": "3026", "role": "自製高階 MLCC 與代理", "layer": "中游製造", "tier": "二線高彈性"},
            {"code": "2428", "role": "保護元件（熱敏／壓敏電阻）龍頭", "layer": "利基保護", "tier": "龍頭"},
            {"code": "6284", "role": "天線與高頻電感元件", "layer": "利基電感", "tier": "二線高彈性"},
            {"code": "2472", "role": "鋁質電解電容大廠", "layer": "鋁電容", "tier": "一線核心"},
        ],
    },
    "robot_automation": {
        "id": "robot_automation",
        "name": "機器人傳動、氣動與工業自動化",
        "aliases": ["機器人", "自動化", "工具機", "滾珠螺桿", "齒輪", "氣動"],
        "summary": "兼具傳統製造業資本支出循環與人形／協作機器人精密減速機、螺桿、齒輪新題材。",
        "key_drivers": ["全球製造業 PMI 與工具機接單", "精密傳動件毛利率與稼動率", "機器人實質出貨營收占比"],
        "commodity_profile": None,
        "cyclical_risk": "中高（受製造業資本支出景氣影響大，題材期估值易領先基本面）",
        "members": [
            {"code": "1590", "role": "氣動元件大中華龍頭", "layer": "核心傳動", "tier": "龍頭"},
            {"code": "2049", "role": "線性滑軌與滾珠螺桿龍頭", "layer": "核心傳動", "tier": "龍頭"},
            {"code": "4571", "role": "精密齒輪與機器人傳動件", "layer": "精密零件", "tier": "二線高彈性"},
            {"code": "4576", "role": "直驅馬達與精密定位平台", "layer": "伺服驅動", "tier": "二線高彈性"},
            {"code": "2359", "role": "3D 機器視覺與 AI 系統整合", "layer": "視覺軟體", "tier": "二線高彈性"},
        ],
    },
    "spec_chem_semi": {
        "id": "spec_chem_semi",
        "name": "半導體特用化學與電子材料",
        "aliases": ["特化", "特用化學", "電子材料", "特氣", "半導體材料", "光阻"],
        "summary": "先進製程在地化帶動特用氣體、顯影液、氟素槽體與高階電子樹脂國產替代，認證過後具高黏著度耗材特性。",
        "key_drivers": ["台積電先進製程耗材認證通過數", "高毛利半導體營收比重", "石化基礎原料與原油成本"],
        "commodity_profile": "OIL_CHEM",
        "cyclical_risk": "低～中（半導體耗材黏著度高；傳統化學品仍具原料週期）",
        "members": [
            {"code": "4772", "role": "先進製程矽乙烷特氣龍頭", "layer": "上游特氣", "tier": "龍頭"},
            {"code": "4770", "role": "半導體氟素化學槽與管件龍頭", "layer": "製程設備材", "tier": "龍頭"},
            {"code": "4755", "role": "顯影劑回收與電子級化學品", "layer": "製程耗材", "tier": "一線核心"},
            {"code": "4768", "role": "特殊氣體與去光阻液", "layer": "上游特氣", "tier": "二線高彈性"},
            {"code": "1717", "role": "電子乾膜光阻與特化材料", "layer": "電子材料", "tier": "龍頭"},
            {"code": "6788", "role": "AMC 微污染防治設備與耗材", "layer": "廠務耗材", "tier": "二線高彈性"},
        ],
    },
    "shipping_cycle": {
        "id": "shipping_cycle",
        "name": "貨櫃與散裝航運（典型景氣循環）",
        "aliases": ["航運", "貨櫃", "散裝", "海運", "船運"],
        "summary": "受運力供給、紅海繞道與全球貿易量主導的劇烈循環產業，獲利高點 PE 極低，重點盯運價指數、PB 位階與現金淨值保護。",
        "key_drivers": ["SCFI／BDI 運價指數走勢", "新船下水運力供給增速", "股價淨值比 PB 與淨現金水位"],
        "commodity_profile": "OIL_SHIPPING",
        "cyclical_risk": "極高（典型景氣循環，嚴禁用單年暴利低 PE 正推 DCF）",
        "members": [
            {"code": "2603", "role": "台灣貨櫃航運龍頭", "layer": "貨櫃遠洋", "tier": "龍頭"},
            {"code": "2609", "role": "貨櫃遠洋航商", "layer": "貨櫃遠洋", "tier": "一線核心"},
            {"code": "2615", "role": "亞洲近洋與遠洋貨櫃", "layer": "貨櫃近洋", "tier": "一線核心"},
            {"code": "2637", "role": "中小型節能散裝船龍頭", "layer": "散裝航運", "tier": "龍頭"},
            {"code": "2606", "role": "海岬型與巴拿馬散裝船", "layer": "散裝航運", "tier": "龍頭"},
        ],
    },
    "retail_brand": {
        "id": "retail_brand",
        "name": "內需連鎖通路與餐飲品牌",
        "aliases": ["內需", "零售", "連鎖", "超商", "餐飲", "百貨", "消費"],
        "summary": "高現金流轉化率、低資本負擔之內需複利型商業模式，核心檢驗同店營收成長、營業費用率控管與展店天花板（TAM 飽和度）。",
        "key_drivers": ["單店日均營收與同店成長（SSSG）", "總部費用率稀釋與毛利率", "台灣展店飽和度與海外複製能力"],
        "commodity_profile": None,
        "cyclical_risk": "低（抗景氣波動防禦型，須防展店觸頂後成長降速）",
        "members": [
            {"code": "2912", "role": "台灣超商連鎖龍頭", "layer": "零售通路", "tier": "龍頭"},
            {"code": "5903", "role": "超商二哥與鮮食創新", "layer": "零售通路", "tier": "一線核心"},
            {"code": "5904", "role": "美妝生活百貨連鎖龍頭", "layer": "專賣通路", "tier": "龍頭"},
            {"code": "2727", "role": "多品牌連鎖餐飲龍頭", "layer": "連鎖餐飲", "tier": "龍頭"},
            {"code": "2753", "role": "平價餐飲展店與海外擴張", "layer": "連鎖餐飲", "tier": "一線核心"},
            {"code": "1216", "role": "食品製造與通路控股龍頭", "layer": "食品通路", "tier": "龍頭"},
        ],
    },
}


def load_supply_chains() -> dict[str, dict[str, Any]]:
    """載入內建 16 條細分供應鏈，並合併選用本機擴充檔 private/data/supply_chains_custom.json。"""
    chains = {k: dict(v) for k, v in SUPPLY_CHAINS.items()}
    if CUSTOM_CHAINS_PATH.exists():
        try:
            extra = json.loads(CUSTOM_CHAINS_PATH.read_text(encoding="utf-8"))
            if isinstance(extra, dict):
                for k, v in extra.items():
                    if isinstance(v, dict) and v.get("members"):
                        chains[k] = v
        except Exception:
            pass
    return chains


def list_supply_chains() -> list[dict[str, Any]]:
    chains = load_supply_chains()
    return [
        {
            "id": c["id"],
            "name": c["name"],
            "aliases": c.get("aliases", []),
            "member_count": len(c.get("members", [])),
            "codes": [m["code"] for m in c.get("members", [])],
            "cyclical_risk": c.get("cyclical_risk", ""),
        }
        for c in chains.values()
    ]


def resolve_supply_chain(query: str) -> dict[str, Any] | None:
    """依題材關鍵字、鏈別 ID 或股票代號查詢所屬細分供應鏈。"""
    if not query:
        return None
    q = str(query).strip()
    if not q:
        return None
    ql = q.lower()
    chains = load_supply_chains()
    # 1. 精準 ID 匹配
    if ql in chains:
        return chains[ql]
    # 2. 股票代號匹配
    if len(q) == 4 and q.isdigit():
        for ch in chains.values():
            if any(m["code"] == q for m in ch.get("members", [])):
                return ch
        return None
    # 3a. 先做名稱與別名精準匹配（避免短別名子字串搶走更精準的產業鏈）
    for ch in chains.values():
        if ql == ch["name"].lower():
            return ch
        for al in ch.get("aliases", []):
            if ql == al.lower():
                return ch
    # 3b. 模糊匹配：短 ASCII 別名（<=3 字元如 "ip"、"ai"）改用詞邊界比對，避免誤殺 "shipping"/"chip"/"equip"
    allow_substr = (len(ql) >= 3) if ql.isascii() else (len(ql) >= 2)
    for ch in chains.values():
        if allow_substr and ql in ch["name"].lower():
            return ch
        for al in ch.get("aliases", []):
            all_l = al.lower()
            if allow_substr and ql in all_l:
                return ch
            if len(all_l) <= 3 and all_l.isascii():
                if re.search(rf"(?<![a-z0-9]){re.escape(all_l)}(?![a-z0-9])", ql):
                    return ch
            elif all_l in ql:
                return ch
    return None


# ── 二、同業 PK 擂台核心計算 ────────────────────────────────────────────────

def _compute_share_shifts(store: Store, codes: list[str]) -> dict[str, dict[str, Any]]:
    """計算 PK 池內各公司近一季營收佔全池總營收份額 vs 去年同季（相對市占率消長）。"""
    if len(codes) < 2:
        return {}
    ph = ",".join("?" * len(codes))
    rows = [
        dict(r) for r in store.db.execute(
            f"SELECT code, date, revenue_q FROM fin_market WHERE code IN ({ph}) AND revenue_q IS NOT NULL ORDER BY date",
            codes,
        )
    ]
    by_q: dict[str, dict[str, float]] = {}
    for r in rows:
        if r["revenue_q"] is not None and r["revenue_q"] > 0:
            by_q.setdefault(r["date"], {})[r["code"]] = float(r["revenue_q"])

    if not by_q:
        return {}
    # 找覆蓋多數成員（優先 >= 2/3，無則退 >= 1/2）之最新季度
    min_need_strict = max(2, (len(codes) * 2 + 2) // 3)
    valid_qs = sorted(q for q, mp in by_q.items() if len(mp) >= min_need_strict)
    if not valid_qs:
        min_need = max(2, len(codes) // 2)
        valid_qs = sorted(q for q, mp in by_q.items() if len(mp) >= min_need)
    if not valid_qs:
        return {}
    latest_q = valid_qs[-1]
    y_now, s_now = int(latest_q[:4]), int(latest_q[5])
    yago_q = f"{y_now - 1}Q{s_now}"

    cur_map = by_q[latest_q]
    yago_map = by_q.get(yago_q, {})
    # 嚴格統一分母口徑：若有去年同季且共同成員 >= 2 才算跨期市占消長；否則退回當季全員（>= 2）僅算當季份額，避免單家成員產出假 100% 市占
    inter_codes = sorted(set(cur_map) & set(yago_map)) if yago_map else []
    use_yago = len(inter_codes) >= 2
    common_codes = inter_codes if use_yago else sorted(cur_map)
    if len(common_codes) < 2:
        return {}
    cur_total = sum(cur_map[c] for c in common_codes)
    yago_total = sum(yago_map[c] for c in common_codes) if use_yago else 0.0
    cov_str = f"{len(common_codes)}/{len(codes)}"

    out: dict[str, dict[str, Any]] = {}
    for c in codes:
        if c not in common_codes or cur_total <= 0:
            out[c] = {
                "latest_quarter": latest_q,
                "yago_quarter": yago_q if yago_total > 0 else None,
                "share_now_pct": None,
                "share_yago_pct": None,
                "share_delta_pp": None,
                "common_pool_size": len(common_codes),
                "share_coverage": cov_str,
            }
            continue
        sh_now = round(cur_map[c] / cur_total * 100.0, 2)
        sh_yago = round(yago_map[c] / yago_total * 100.0, 2) if yago_total > 0 else None
        delta = round(sh_now - sh_yago, 2) if sh_yago is not None else None
        out[c] = {
            "latest_quarter": latest_q,
            "yago_quarter": yago_q if sh_yago is not None else None,
            "share_now_pct": sh_now,
            "share_yago_pct": sh_yago,
            "share_delta_pp": delta,
            "common_pool_size": len(common_codes),
            "share_coverage": cov_str,
        }
    return out


def _commodity_stress(gm_pct: float | None, profile_key: str | None, shock_pct: float = 20.0) -> dict[str, Any] | None:
    """估算關鍵原物料上漲 shock_pct% 時，該公司單季毛利率之潛在壓縮點數。"""
    if not profile_key or profile_key not in COMMODITY_SENSITIVITY_PROFILES or gm_pct is None:
        return None
    p = COMMODITY_SENSITIVITY_PROFILES[profile_key]
    cogs_ratio = max(0.05, 1.0 - gm_pct / 100.0)
    # 淨成本增幅佔營收比例 = (1 - GM) * 原料佔比 * 該金屬佔原料比 * 漲幅 * (1 - 轉嫁率)
    impact_pp = round(cogs_ratio * p["material_ratio"] * p["commodity_weight"] * shock_pct * (1.0 - p["pass_through_rate"]), 2)
    return {
        "commodity": p["commodity"],
        "commodity_name": p["commodity_name"],
        "shock_pct": shock_pct,
        "gm_impact_pp": -impact_pp,
        "new_gm_pct": round(gm_pct - impact_pp, 2),
        "pass_through_rate": p["pass_through_rate"],
    }


def _dupont_driver(nm: float | None, at: float | None, em: float | None) -> str:
    tags = []
    if nm is not None and nm >= 18.0:
        tags.append("高淨利護城河")
    if at is not None and at >= 0.85:
        tags.append("高資產週轉")
    if em is not None and em >= 2.5:
        tags.append("高財務槓桿▲")
    if not tags:
        return "資料不足" if (nm is None and at is None) else "均衡營運型"
    return "＋".join(tags)


def compare_peers(
    store: Store | None = None,
    *,
    query: str | None = None,
    codes: list[str] | None = None,
    max_peers: int = 8,
) -> dict[str, Any]:
    """執行任意 2～8 檔（或細分題材／單股自動配對）之同業深度並排 PK 擂台。"""
    store = store or Store()
    universe, meta = compute_market_fundamentals(store)
    by_code = {x["code"]: x for x in universe}

    chain: dict[str, Any] | None = None
    target_code: str | None = None
    member_meta: dict[str, dict[str, str]] = {}
    selected_codes: list[str] = []
    match_mode = ""

    if codes:
        cleaned = []
        for c in codes:
            cc = str(c).strip()
            if cc and cc not in cleaned:
                cleaned.append(cc)
        selected_codes = cleaned[:max(2, min(12, max_peers))]
        match_mode = "custom_codes"
        # 若自訂代號多數落在同一細分供應鏈，順帶掛上鏈別資訊與原物料聯動
        for cc in selected_codes:
            ch = resolve_supply_chain(cc)
            if ch:
                chain = ch
                break
        if chain:
            for m in chain["members"]:
                member_meta[m["code"]] = m
        target_code = selected_codes[0] if selected_codes else None
    elif query:
        q = query.strip()
        if "," in q or "，" in q:
            return compare_peers(store, codes=[x.strip() for x in q.replace("，", ",").split(",") if x.strip()], max_peers=max_peers)
        chain = resolve_supply_chain(q)
        if len(q) == 4 and q.isdigit():
            target_code = q
        if chain:
            match_mode = "supply_chain_graph"
            for m in chain["members"]:
                member_meta[m["code"]] = m
            # 確保 target_code 排第一，其餘取本機有資料者最多 max_peers 檔
            cands = [m["code"] for m in chain["members"] if m["code"] in by_code]
            if target_code and target_code in cands:
                cands = [target_code] + [c for c in cands if c != target_code]
            selected_codes = cands[:max_peers]
        elif target_code and target_code in by_code:
            # 圖譜外冷門股：從同官方產業取近四季營收規模最接近之同業（Size-Matched Peers）
            match_mode = "industry_size_matched"
            tgt = by_code[target_code]
            ind = tgt.get("industry") or "未分類"
            tgt_rev = tgt.get("ttm_rev") or 0.0
            same_ind = [x for x in universe if x.get("industry") == ind and x["code"] != target_code]
            same_ind.sort(key=lambda x: abs((x.get("ttm_rev") or 0.0) - tgt_rev) if tgt_rev > 0 else -(x.get("ttm_rev") or 0.0))
            selected_codes = [target_code] + [x["code"] for x in same_ind[: max(1, max_peers - 1)]]
        else:
            # 最後退回：嘗試比對官方產業名稱關鍵字
            ind_hits = [x for x in universe if q in (x.get("industry") or "")]
            if ind_hits:
                match_mode = "official_industry"
                ind_hits.sort(key=lambda x: (x.get("ttm_rev") or 0.0), reverse=True)
                selected_codes = [x["code"] for x in ind_hits[:max_peers]]
            else:
                return {
                    "ok": False,
                    "error": f"查無符合「{q}」的細分供應鏈、官方產業或本機上市櫃股票代號。可用 --list-chains 查看支援的 16 條細分供應鏈。",
                    "available_chains": [c["name"] for c in list_supply_chains()],
                }
    else:
        return {"ok": False, "error": "請提供 query（題材關鍵字或單一代號）或 codes（逗號分隔代號清單）。"}

    members_raw = [by_code[c] for c in selected_codes if c in by_code]
    if not members_raw:
        return {"ok": False, "error": f"所選代號 {selected_codes} 在本機 market.db 查無行情與財報資料。"}

    # 1. 相對營收市占率消長（近 1 季 vs 去年同季）
    share_map = _compute_share_shifts(store, [x["code"] for x in members_raw])

    # 2. 計算群體中位數（用於毛利率 × 總資產週轉率四象限定錨與龍頭／二線對比）
    gms = [x["gross_margin_q"] for x in members_raw if x.get("gross_margin_q") is not None]
    ats = [x["asset_turnover"] for x in members_raw if x.get("asset_turnover") is not None]
    revs = [x["ttm_rev"] for x in members_raw if x.get("ttm_rev") is not None and x["ttm_rev"] > 0]
    pes = [x["pe"] for x in members_raw if x.get("pe") is not None and 0 < x["pe"] < 150]
    roes = [x["roe_ttm_pct"] for x in members_raw if x.get("roe_ttm_pct") is not None]

    gm_med = round(statistics.median(gms), 1) if gms else 25.0
    at_med = round(statistics.median(ats), 2) if ats else 0.70
    rev_med = statistics.median(revs) if revs else 0.0
    pe_med = round(statistics.median(pes), 1) if pes else None
    roe_med = round(statistics.median(roes), 1) if roes else None

    comm_key = chain.get("commodity_profile") if chain else None

    # 3. 逐檔組裝 PK 卡片
    rows: list[dict[str, Any]] = []
    quad_buckets: dict[str, list[str]] = {
        "Q1_霸主": [], "Q2_利基設備": [], "Q3_薄利高週轉": [], "Q4_邊緣警戒": [],
    }
    for x in members_raw:
        c = x["code"]
        mm = member_meta.get(c) or {}
        gm = x.get("gross_margin_q")
        at = x.get("asset_turnover")
        # 四象限定位（毛利率 × 總資產週轉率）
        if gm is not None and at is not None:
            if gm >= gm_med and at >= at_med:
                q_code, q_lbl = "Q1", "Q1 產業霸主(高毛利×高週轉)"
                quad_buckets["Q1_霸主"].append(f"{c} {x['name']}")
            elif gm >= gm_med and at < at_med:
                q_code, q_lbl = "Q2", "Q2 利基資本財(高毛利×低週轉)"
                quad_buckets["Q2_利基設備"].append(f"{c} {x['name']}")
            elif gm < gm_med and at >= at_med:
                q_code, q_lbl = "Q3", "Q3 薄利高週轉(低毛利×高週轉)"
                quad_buckets["Q3_薄利高週轉"].append(f"{c} {x['name']}")
            else:
                q_code, q_lbl = "Q4", "Q4 競爭邊緣(低毛利×低週轉)"
                quad_buckets["Q4_邊緣警戒"].append(f"{c} {x['name']}")
        else:
            q_code, q_lbl = "Q0", "資料不足"

        # 反推現價隱含未來 5 年成長率（以 TTM EPS 為基準，WACC 10%、g2 2%、gt 2%）
        imp_g = None
        if x.get("price") and x.get("ttm_eps") and x["ttm_eps"] > 0:
            imp_g = implied_growth(x["price"], x["ttm_eps"], G2_LOW)

        # 龍頭 vs 二線實戰角色判定（方法庫第 27 節）
        tier = mm.get("tier")
        if not tier:
            tier = "龍頭" if (x.get("ttm_rev") and rev_med > 0 and x["ttm_rev"] >= rev_med * 1.5) else "二線／追趕"
        if x.get("cyclical_peak_warning"):
            positioning = "景氣循環低PE高峰警戒"
        elif tier == "龍頭" and gm is not None and gm >= gm_med:
            positioning = "抗震定價權龍頭"
        elif (x.get("cum_yoy") or 0) >= 25.0 and tier != "龍頭":
            positioning = "高彈性二線追趕者"
        elif tier == "龍頭":
            positioning = "規模龍頭（觀察毛利防禦）"
        else:
            positioning = "同賽道對照組"

        sh = share_map.get(c) or {}
        stress = _commodity_stress(gm, comm_key, shock_pct=20.0)

        rows.append({
            "code": c,
            "name": x["name"],
            "is_target": c == target_code,
            "industry": x["industry"],
            "layer": mm.get("layer") or "同產業",
            "role": mm.get("role") or x["business_model"],
            "tier": tier,
            "positioning": positioning,
            "business_model_id": x["business_model_id"],
            "cyclical_peak_warning": x.get("cyclical_peak_warning", False),
            "price": x.get("price"),
            "pe": x.get("pe"),
            "pb": x.get("pb"),
            "yield": x.get("yield"),
            "implied_g_5y_pct": imp_g,
            "cum_yoy": x.get("cum_yoy"),
            "yoy": x.get("yoy"),
            "ttm_rev_bn": round(x["ttm_rev"] / 1e6, 2) if x.get("ttm_rev") else None,  # 單位：十億元
            "share_now_pct": sh.get("share_now_pct"),
            "share_delta_pp": sh.get("share_delta_pp"),
            "gross_margin_q": gm,
            "gm_yoy_pp": x.get("gm_yoy_pp"),
            "op_margin_q": x.get("op_margin_q"),
            "om_yoy_pp": x.get("om_yoy_pp"),
            "opex_dilution_pp": x.get("opex_dilution_pp"),
            "dol": x.get("dol"),
            "roe_ttm_pct": x.get("roe_ttm_pct"),
            "roic_approx_pct": x.get("roic_approx_pct"),
            "net_margin_ttm": x.get("net_margin_ttm"),
            "asset_turnover": at,
            "equity_multiplier": x.get("equity_multiplier"),
            "dupont_driver": _dupont_driver(x.get("net_margin_ttm"), at, x.get("equity_multiplier")),
            "core_purity_pct": x.get("core_purity_pct"),
            "non_op_trap": x.get("non_op_trap", False),
            "f_score": x.get("f_score"),
            "f_score_max": x.get("f_score_max"),
            "quadrant_code": q_code,
            "quadrant_label": q_lbl,
            "foreign_20d": x.get("foreign_20d"),
            "commodity_stress_20pct": stress,
        })

    # 4. 自動提煉勝負焦點摘要（純事實客觀對比，絕不下買賣指令）
    highlights: list[str] = []
    share_winners = [r for r in rows if r.get("share_delta_pp") is not None]
    if share_winners:
        share_winners.sort(key=lambda r: r["share_delta_pp"], reverse=True)
        w = share_winners[0]
        l = share_winners[-1]
        if w["share_delta_pp"] > 0:
            highlights.append(f"相對份額擴張最快：**{w['code']} {w['name']}**（本池營收份額 {w['share_now_pct']}%，年變動 {w['share_delta_pp']:+.2f} 個百分點）；份額縮減最多：{l['code']} {l['name']}（{l['share_delta_pp']:+.2f} 點）。")
    gm_ranked = sorted([r for r in rows if r.get("gross_margin_q") is not None], key=lambda r: r["gross_margin_q"], reverse=True)
    if gm_ranked:
        g0 = gm_ranked[0]
        highlights.append(f"定價權／毛利率最高：**{g0['code']} {g0['name']}**（最新單季毛利率 {g0['gross_margin_q']}%，營益率 {g0['op_margin_q']}%，組內毛利中位數 {gm_med}%）。")
    imp_ranked = sorted([r for r in rows if r.get("implied_g_5y_pct") is not None], key=lambda r: r["implied_g_5y_pct"])
    if len(imp_ranked) >= 2:
        lo_i, hi_i = imp_ranked[0], imp_ranked[-1]
        highlights.append(
            f"市場預期落差（反推 5 年隱含成長）：定價最保守為 **{lo_i['code']} {lo_i['name']}**（隱含 {lo_i['implied_g_5y_pct']}%、累計營收年增 {lo_i['cum_yoy']}%），"
            f"定價最積極為 **{hi_i['code']} {hi_i['name']}**（隱含 {hi_i['implied_g_5y_pct']}%、累計營收年增 {hi_i['cum_yoy']}%）。"
        )
    if any(r.get("non_op_trap") for r in rows):
        traps = [f"{r['code']} {r['name']}({r['core_purity_pct']}%)" for r in rows if r.get("non_op_trap")]
        highlights.append(f"會計排雷警示（業外佔比偏高）：{'、'.join(traps)}，比較本益比時須先扣除業外一次性損益。")
    if any(r.get("cyclical_peak_warning") for r in rows):
        cycs = [f"{r['code']} {r['name']}(PE {r['pe']}/ROE {r['roe_ttm_pct']}%)" for r in rows if r.get("cyclical_peak_warning")]
        highlights.append(f"景氣循環高峰低 PE 警訊：{'、'.join(cycs)}，循環股應優先對照 PB 淨值比與存銷比方向，不宜直接跟成長股比 PE。")

    us_anchor = None
    if chain:
        try:
            from .us_supply_chain import get_us_anchor_for_chain
            us_anchor = get_us_anchor_for_chain(store, chain["id"])
        except Exception:
            us_anchor = None

    return {
        "ok": True,
        "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "match_mode": match_mode,
        "chain": {
            "id": chain["id"],
            "name": chain["name"],
            "summary": chain["summary"],
            "key_drivers": chain.get("key_drivers", []),
            "cyclical_risk": chain.get("cyclical_risk", ""),
        } if chain else None,
        "us_anchor": us_anchor,
        "title": chain["name"] if chain else (f"{target_code} 同產業相近規模同業 PK" if target_code else f"自訂 {len(rows)} 檔同業 PK 擂台"),
        "target_code": target_code,
        "peer_count": len(rows),
        "medians": {
            "gross_margin_q": gm_med,
            "asset_turnover": at_med,
            "pe": pe_med,
            "roe_ttm_pct": roe_med,
        },
        "quadrant_summary": quad_buckets,
        "highlights": highlights,
        "rows": rows,
        "universe_meta": meta,
        "disclaimer": DISCLAIMER,
    }


def format_peer_pk_markdown(res: dict[str, Any]) -> str:
    if not res.get("ok"):
        return f"無法產出同業 PK：{res.get('error', '未知錯誤')}"
    na = lambda x, suf="": "—" if x is None else f"{x}{suf}"
    ch = res.get("chain")
    med = res["medians"]

    L = [f"# UAnalyze 5.0 供應鏈同業並排 PK 擂台｜{res['title']}", ""]
    if ch:
        L += [
            f"> **產業鏈脈絡**：{ch['summary']}",
            f"> **核心追蹤驅動因子**：{' ｜ '.join(ch['key_drivers'])}",
            f"> **週期特性與風險**：{ch['cyclical_risk']}",
            "",
        ]
    ua = res.get("us_anchor")
    if ua and ua.get("linked_customers"):
        cust_str = " ｜ ".join(
            f"{c['ticker']}({c['latest_fiscal_label']} "
            + (f"CAPEX YoY {c['capex_yoy_pct']:+.1f}%" if c["group"] == "csp" and c.get("capex_yoy_pct") is not None
               else f"存銷比 {c['inv_to_sales_ratio']}" if c.get("inv_to_sales_ratio") is not None else f"營收 YoY {c.get('rev_yoy_pct')}%")
            + ")"
            for c in ua["linked_customers"][:5]
        )
        L += [
            f"> **美股領先客戶校準（SEC EDGAR）**：{ua['csp_regime']}（四大 CSP 單季 CAPEX 合計 {ua['csp_capex_sum_usd_bn']} 十億美元，YoY {na(ua.get('csp_capex_yoy_pct'), '%')}）",
            f"> **本鏈對應客戶**：{cust_str}",
            "",
        ]
    L.append(
        f"**組內基準中位數**（共 {res['peer_count']} 檔｜季報基準 {res['universe_meta'].get('fin_market_latest') or '—'}）："
        f"毛利率 **{med['gross_margin_q']}%** ｜ 總資產週轉率 **{med['asset_turnover']} 次** ｜ "
        f"TTM ROE **{na(med['roe_ttm_pct'], '%')}** ｜ 本益比 **{na(med['pe'], ' 倍')}**"
    )
    L.append("")

    if res.get("highlights"):
        L.append("## 一、勝負焦點與結構差異提煉")
        for h in res["highlights"]:
            L.append(f"- {h}")
        L.append("")

    L += [
        "## 二、全維度並排 PK 矩陣",
        "| 代號與名稱 | 鏈中位置／定位 | TTM營收(十億) | 池內份額(年變動) | 累計營收年增 | 毛利率(YoY) | 營益率(YoY) | ROE / ROIC | 本業純度 | F-Score | PE / 隱含成長 | 四象限定位 |",
        "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :---: | ---: | :--- |",
    ]
    for r in res["rows"]:
        star = "★" if r["is_target"] else ""
        sh_s = f"{r['share_now_pct']}%({r['share_delta_pp']:+.1f})" if r.get("share_delta_pp") is not None else na(r.get("share_now_pct"), "%")
        gm_s = f"{na(r['gross_margin_q'], '%')}({r['gm_yoy_pp']:+.1f})" if r.get("gm_yoy_pp") is not None else na(r.get("gross_margin_q"), "%")
        om_s = f"{na(r['op_margin_q'], '%')}({r['om_yoy_pp']:+.1f})" if r.get("om_yoy_pp") is not None else na(r.get("op_margin_q"), "%")
        rr_s = f"{na(r['roe_ttm_pct'], '%')} / {na(r['roic_approx_pct'], '%')}"
        pur_s = f"{r['core_purity_pct']}%{'▲' if r.get('non_op_trap') else ''}" if r.get("core_purity_pct") is not None else "—"
        fs_s = f"{r['f_score']}/{r['f_score_max']}" if r.get("f_score") is not None else "—"
        pe_imp = f"{na(r['pe'])}{'▲' if r.get('cyclical_peak_warning') else ''} / {na(r['implied_g_5y_pct'], '%')}"
        L.append(
            f"| {star}**{r['code']} {r['name']}** | {r['layer']}·{r['positioning']} | {na(r['ttm_rev_bn'])} | {sh_s} | "
            f"{na(r['cum_yoy'], '%')} | {gm_s} | {om_s} | {rr_s} | {pur_s} | {fs_s} | {pe_imp} | {r['quadrant_code']} |"
        )

    L += [
        "",
        "## 三、杜邦三因子拆解與四象限分布",
        "| 代號與名稱 | TTM ROE | 淨利率 | 總資產週轉 | 權益乘數 | ROE 核心驅動型態 | 費用率稀釋 / DOL |",
        "| :--- | ---: | ---: | ---: | ---: | :--- | ---: |",
    ]
    for r in res["rows"]:
        opx_s = f"{r['opex_dilution_pp']:+.1f}點 / {na(r['dol'], 'x')}" if r.get("opex_dilution_pp") is not None else "—"
        L.append(
            f"| {r['code']} {r['name']} | {na(r['roe_ttm_pct'], '%')} | {na(r['net_margin_ttm'], '%')} | "
            f"{na(r['asset_turnover'], 'x')} | {na(r['equity_multiplier'], 'x')} | {r['dupont_driver']} | {opx_s} |"
        )

    qb = res["quadrant_summary"]
    L += [
        "",
        f"- **Q1 產業霸主（毛利 >= {med['gross_margin_q']}% 且週轉 >= {med['asset_turnover']}）**：{'、'.join(qb['Q1_霸主']) or '無'}",
        f"- **Q2 利基資本財（高毛利 × 低週轉）**：{'、'.join(qb['Q2_利基設備']) or '無'}",
        f"- **Q3 薄利高週轉（低毛利 × 高週轉）**：{'、'.join(qb['Q3_薄利高週轉']) or '無'}",
        f"- **Q4 競爭邊緣（低毛利 × 低週轉）**：{'、'.join(qb['Q4_邊緣警戒']) or '無'}",
    ]

    stressed = [r for r in res["rows"] if r.get("commodity_stress_20pct")]
    if stressed:
        c0 = stressed[0]["commodity_stress_20pct"]
        L += [
            "",
            f"## 四、關鍵原物料成本壓力測試（{c0['commodity_name']} 上漲 +20%，假設轉嫁率 {int(c0['pass_through_rate']*100)}%）",
        ]
        for r in stressed:
            cs = r["commodity_stress_20pct"]
            L.append(f"- **{r['code']} {r['name']}**：毛利率 {r['gross_margin_q']}% → 壓測後 {cs['new_gm_pct']}%（淨衝擊 **{cs['gm_impact_pp']:+.2f} 個百分點**）")

    L += ["", f"※ {DISCLAIMER}"]
    return "\n".join(L)


def main(argv=None):
    ap = argparse.ArgumentParser(description="UAnalyze 5.0 台股細分供應鏈與同業並排 PK 擂台")
    ap.add_argument("--query", type=str, default=None, help="題材關鍵字（如 水冷、CoWoS、重電）或單一代號")
    ap.add_argument("--codes", type=str, default=None, help="自訂 2～8 檔代號並排 PK（逗號分隔）")
    ap.add_argument("--max-peers", type=int, default=8)
    ap.add_argument("--list-chains", action="store_true", help="列出內建 16 條細分產業鏈圖譜")
    ap.add_argument("--format", choices=["markdown", "json"], default="markdown")
    a = ap.parse_args(argv)

    if a.list_chains:
        chains = list_supply_chains()
        if a.format == "json":
            print(json.dumps(chains, ensure_ascii=False, indent=2))
        else:
            for c in chains:
                print(f"- {c['id']:18s} | {c['name']} ({c['member_count']}檔): {', '.join(c['codes'])}")
        return

    codes_list = [x.strip() for x in a.codes.replace("，", ",").split(",") if x.strip()] if a.codes else None
    res = compare_peers(Store(), query=a.query, codes=codes_list, max_peers=a.max_peers)
    print(json.dumps(res, ensure_ascii=False, indent=2) if a.format == "json" else format_peer_pk_markdown(res))


if __name__ == "__main__":
    sys.exit(main())
