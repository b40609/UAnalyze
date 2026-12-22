"""UAnalyze 4.0 因果認知與產業本體論引擎（Phase C 核心）。

解決舊版「把參數當死常數、只吐 Pass/Fail、指標與產業錯配」三大病灶：
1. 產業商業模式 × 指標有效性本體論（Metric-Industry Validity Matrix）
2. DCF 參數因果定錨、終值比重拆解、邊際彈性模擬（ΔWACC / Δg1 / Δg2）、
   Base-Rate 歷史基準率現實檢驗與 Critic 反詰關卡
3. 通用選股器門檻彈性（Tighten / Standard / Relax）、全池分位數分布與差一項遺珠（Near-Misses）診斷

嚴格遵守：零買賣推介用語、零 LaTeX 數學語法、100% 確定性純 Python 計算。
"""
from __future__ import annotations

import statistics
from typing import Any


# ── 一、台股五大商業模式原型 × 指標有效性字典 ──────────────────────────────

BUSINESS_MODELS: dict[str, dict[str, Any]] = {
    "custom_equipment": {
        "id": "custom_equipment",
        "label": "長交期客製設備／廠務／重電工程型",
        "summary": "採專案收訂金、分期出機、驗收後才一次認列營收之商業模式，預收訂金領先營收 2～4 季。",
        "core_metrics": [
            "合約負債（流動＋非流動）佔單季營收比重（越高代表在手長單越滿）",
            "合約負債連續上升季數與單季動能（需搭配當季是否大量出機認列解讀）",
            "在製品存貨增速與客戶資本支出（如台積電 CoWoS／台電強韌電網預算）",
        ],
        "invalid_or_inverse_metrics": [
            {
                "metric": "存貨週轉天數（勿機械式嫌高）",
                "why": "設備出機安裝至驗收前全掛在製品／存貨，天數拉高往往代表在手訂單滿載而非滯銷。",
            },
            {
                "metric": "單月營收短期月減（MoM）",
                "why": "大型機台驗收時點高度不均，單月跳動雜訊極大，應改看累計營收年增與季度滾動趨勢。",
            },
        ],
        "dcf_norm": "基期 EPS 須檢驗是否處於單一大案驗收高峰；第 6～10 年成長率視技術世代延續性並陳 2% 與 5% 雙軌。",
        "value_drivers": [
            "客戶年度 CAPEX 總量與先進封裝／電網擴建排程（銷量）",
            "單機規格複雜度與客製化毛利溢價（ASP）",
            "產能稼動率與研發費用規模稀釋（營業槓桿）",
            "訂單驗收轉換為營業現金流之速度（營運資本週轉）",
        ],
    },
    "commodity_cyclical": {
        "id": "commodity_cyclical",
        "label": "標準品大宗景氣循環型",
        "summary": "產品高度標準化、價格受全球供需與庫存週期劇烈擺動，獲利在景氣高低點落差數倍甚至由盈轉虧。",
        "core_metrics": [
            "存銷比相對於近 5 年歷史位階（極高反轉向下＝左側去庫存尾聲；極低翻升＝高點警戒）",
            "股價淨值比（PB）近 5 年百分位（歷史 10% 下緣具長線防禦參考）",
            "現貨／合約報價斜率與全產業資本支出縮減幅度（供給出清訊號）",
        ],
        "invalid_or_inverse_metrics": [
            {
                "metric": "當期本益比（PE）正看",
                "why": "循環股獲利高峰時 PE 最低（反而是景氣高點陷阱），谷底虧損或微利時 PE 極高或無 PE。",
            },
            {
                "metric": "合約負債（預收款）",
                "why": "標準品多為現貨或月結交易，合約負債佔比極低（< 5%），缺乏訂單領先意義。",
            },
        ],
        "dcf_norm": "嚴禁用單季或景氣高峰年 EPS 正推 DCF；一律改用近 3～5 年完整循環平均本業 EPS 反推並輔以 PB 河流圖。",
        "value_drivers": [
            "產業供給增速 vs 終端去庫存進度（產能利用率）",
            "現貨與合約報價週期位置（ASP 彈性最大主導因子）",
            "高固定成本折舊帶來的正負向營業槓桿（毛利率急升急降）",
            "資本支出紀律與淨現金部位（度過寒冬能力）",
        ],
    },
    "moat_heavy_capex": {
        "id": "moat_heavy_capex",
        "label": "高護城河重資本擴張龍頭",
        "summary": "憑藉先進製程、封測或電源規模築起極高資本與良率門檻，靠持續重資本投入換取長期超額 ROIC。",
        "core_metrics": [
            "資本支出金額與佔營收比重（擴張領先指標，需核對後續營收轉化）",
            "ROIC（標竿 >= 15%～25%）與本業營業利益率穩定度",
            "固定資產週轉率與營業現金流（OCF）覆蓋資本支出能力",
        ],
        "invalid_or_inverse_metrics": [
            {
                "metric": "單季折舊跳升造成之短線毛利微降",
                "why": "新廠剛量產初期折舊先行認列，毛利率短暫壓抑 1～2 個百分點未必代表競爭力下滑，應並看 EBITDA／OCF。",
            },
            {
                "metric": "單獨看高資本支出導致之單年負自由現金流",
                "why": "有明確大客戶綁定產能的成長型 CAPEX 屬未來現金流種子，須區分「擴張性」與「維持性」支出。",
            },
        ],
        "dcf_norm": "護城河明確者第 6～10 年成長率採 5%（並並列 2% 保守情境測算護城河消退彈性）；高定價權龍頭無須以 EBITDA 美化獲利。",
        "value_drivers": [
            "先進產能擴充與稼動率（銷量）",
            "世代升級定價權與晶圓／測試單價（ASP）",
            "新廠學習曲線良率爬升 vs 折舊節奏（毛利槓桿）",
            "再投資資本報酬率 ROIC 與資本支出轉換率（護城河耐久度）",
        ],
    },
    "spec_upgrade_mfg": {
        "id": "spec_upgrade_mfg",
        "label": "規格升級製造／AI 硬體零組件型",
        "summary": "受惠伺服器／高速傳輸／水冷等世代規格換代（如氣冷→液冷、800G→1.6T），單機價值量（Content）與毛利結構性上移。",
        "core_metrics": [
            "存銷比方向（備料存貨季增但存銷比持平或下降＝真需求拉貨）",
            "單季毛利率與營益率連季跳升（驗證新規格 ASP 與良率貢獻）",
            "關鍵原物料（銅、銀、金、玻纖布）成本轉嫁率與同業市占消長",
        ],
        "invalid_or_inverse_metrics": [
            {
                "metric": "僵化套用過去 5 年靜態歷史平均 PE",
                "why": "產品組合從低毛利舊規格跨入高毛利新規格時，估值中樞常發生結構性重估（Re-rating），須結合反推 DCF 與 PEG。",
            },
            {
                "metric": "只看存貨大增卻忽略存銷比",
                "why": "旺季主動備料與終端滯銷都會讓存貨上升，唯有存銷比同步走低才能區分真備貨與假堆積。",
            },
        ],
        "dcf_norm": "須拆解「舊產品基盤 vs 新規格滲透率」混合成長，檢驗 3～5 年後滲透率天花板與二線競爭者切入風險。",
        "value_drivers": [
            "終端平台出貨量與新規格滲透率曲線（銷量）",
            "單機含金量（Content per unit）與良率（ASP）",
            "原物料波動轉嫁能力與產品組合優化（毛利槓桿）",
            "擴產節奏與競爭對手追趕時差（ROIC 持久度）",
        ],
    },
    "asset_light_design_retail": {
        "id": "asset_light_design_retail",
        "label": "輕資產 IC 設計／IP／軟體與內需連鎖型",
        "summary": "無重型晶圓廠包袱或採標準化門市／訂閱複製，營收跨過固定研發或總部費用門檻後，營業利益呈非線性放大。",
        "core_metrics": [
            "營業費用拆解（研發與推銷管理費用率隨營收擴大持續稀釋＝營運槓桿飛輪）",
            "高毛利率穩定度、ROIC 與自由現金流轉化率（理想 >= 70%）",
            "終端 TAM 飽和度（如連鎖展店人口密度、IC 設計客群與專案數）",
        ],
        "invalid_or_inverse_metrics": [
            {
                "metric": "固定資產資本支出佔比（CAPEX / Rev）",
                "why": "無晶圓廠設計公司與軟體商主要投資在研發費用而非廠房設備，低 CAPEX 是常態而非缺乏擴張。",
            },
            {
                "metric": "製造業在製品存貨結構（對純軟體／IP）",
                "why": "純 IP／軟體與服務業幾乎無存貨，強套存銷比模型會失真；IC 設計則須緊盯晶圓代工投片導致的庫存積壓。",
            },
        ],
        "dcf_norm": "高現金流轉化率下可採標準折現率並檢驗終值比重；重點壓測 5 年後成長放緩至 2%～5% 與市占飽和邊界。",
        "value_drivers": [
            "客戶開案數／單店營收與總展店天花板（銷量）",
            "高階產品定價權與權利金／毛利率結構（ASP）",
            "研發與管銷費用率稀釋幅度（營運槓桿飛輪）",
            "輕資產高自由現金流轉化率（資本效率）",
        ],
    },
    "general_operating": {
        "id": "general_operating",
        "label": "一般營運製造／綜合商業型",
        "summary": "未歸屬極端設備長約或大宗週期之一般營運公司，均衡檢視營收成長、三率純度、現金流與估值區間。",
        "core_metrics": [
            "累計營收年增率、毛利率／營益率變化與本業 EPS 純度（業外佔比 <= 20%）",
            "近四季自由現金流轉化率與 ROIC / ROE 穩定度",
            "反推 DCF 隱含成長對照近 3 年實績與同產業中位數",
        ],
        "invalid_or_inverse_metrics": [
            {
                "metric": "未經本業純度檢驗之表面低 PE",
                "why": "一次性處分資產或匯兌收益可能暫時壓低本益比，須先確認業外佔比未逾 20%。",
            },
        ],
        "dcf_norm": "以本業 EPS 或近期法人共識為基期，標準採 WACC 10%、永續 2%，並檢驗 ±1% 折現率與 ±5% 成長彈性。",
        "value_drivers": [
            "終端市場需求與市占率變化（銷量）",
            "產品定價能力與組合調整（ASP）",
            "費用控管與本業營益率穩定度（營業槓桿）",
            "自由現金流轉化率與股利再投資效率（ROIC）",
        ],
    },
    "construction_project": {
        "id": "construction_project",
        "label": "營建完工交屋／專案入帳型",
        "summary": "建案開發週期長達 3～5 年，於取得使照集中交屋過戶時一次性認列大額營收，單月與單季營收呈高度脈衝式跳動。",
        "core_metrics": [
            "合約負債（預售屋已收工程款）與財報附註「尚未認列之合約總金額」",
            "未來 2～3 年預計完工交屋建案排程、總銷金額與已售率",
            "每股淨值（NAV）、土建融負債結構與現金股利配發穩定度",
        ],
        "invalid_or_inverse_metrics": [
            {
                "metric": "單月或累計營收年增率（YoY 暴衝數百%～數萬%）",
                "why": "去年同期無大案交屋、今年集中交屋即會產生 +1,000% 以上年增，屬一次性存量實現而非經常性成長，全市場成長選股預設隔離。",
            },
            {
                "metric": "交屋大年之極低當期本益比（PE 3～6 倍）",
                "why": "大案入帳年 EPS 暴衝壓低表面 PE，隔年若無新案銜接獲利即斷崖回落，不可套用永續成長 DCF。",
            },
        ],
        "dcf_norm": "不適用一般永續成長兩段 DCF；應以在手完銷建案未認列獲利折現加計淨值（RNAV）評估。",
        "value_drivers": [
            "在手土地庫存成本與建案完銷率（銷量與毛利鎖定）",
            "取得使用執照與交屋過戶入帳時點（認列節奏）",
            "營造發包成本控管與央行土建融信用管制（利潤與槓桿）",
            "完工現金回收後之購地再投資或配息率（資本配置）",
        ],
    },
    "tech_distributor": {
        "id": "tech_distributor",
        "label": "電子通路／標準品代理經銷型",
        "summary": "代理經銷半導體與電子零組件，賺取薄利價差與供應鏈帳期管理，毛利率普遍低於 10%～15%，獲利高度受庫存跌價與報價週期牽動。",
        "core_metrics": [
            "存貨週轉天數與應收帳款週轉天數（現金轉換週期 CCC）",
            "營業利益率對利息費用之覆蓋倍數（高營運資金負債對利率敏感）",
            "股價淨值比（PB）與現金殖利率穩定度",
        ],
        "invalid_or_inverse_metrics": [
            {
                "metric": "將記憶體／零組件漲價期之極低 PE 當作 AI 製造規格升級重估",
                "why": "通路商在原廠漲價期享有低價庫存暴利（PE 常壓至 3～8 倍、ROE 飆高），一旦報價持平獲利即回歸常態薄利。",
            },
        ],
        "dcf_norm": "不宜以庫存漲價暴利年 EPS 外推高成長 DCF；須扣除短期庫存價差利益並檢驗營運現金流。",
        "value_drivers": [
            "代理產品線市占規模與原廠佣金條款（銷量）",
            "上下游帳期管理與營運資金週轉效率（資產週轉率）",
            "庫存水位控管與跌價損失迴轉／提列（毛利波動）",
            "併購整合與倉儲數位化費用稀釋（營業槓桿）",
        ],
    },
    "financial_capital": {
        "id": "financial_capital",
        "label": "金融／金控／保險與資本租賃型",
        "summary": "以資本適足率、利差、保單資金成本與授信資產品質為獲利核心，資產負債表以金融資產與存放款為主，不適用製造業存貨與毛利率框架。",
        "core_metrics": [
            "股價淨值比（PB）近 5 年歷史百分位與 TTM ROE 資本回報穩定度",
            "淨利差（NIM）、逾放比／延滯率、備抵呆帳覆蓋率與資本適足率",
            "現金股利配發率、殖利率下檔緩衝與雙重槓桿比率",
        ],
        "invalid_or_inverse_metrics": [
            {
                "metric": "製造業存貨週轉天數、存銷比與合約負債",
                "why": "金融業與租賃業無製造業原物料／製成品存貨科目，強套 Stage B 存貨或毛利率檢驗會造成嚴重誤判。",
            },
            {
                "metric": "一般製造業負債比率（>60% 警戒）",
                "why": "吸收存款、保戶準備金與融資租賃資金來源本即呈現高財務槓桿，應改看資本適足率與權益回報品質。",
            },
        ],
        "dcf_norm": "不宜套用製造業自由現金流公式；估值應以歷史 PB 河流圖對照永續 ROE（Justified PB）與穩定配息殖利率區間為主軸。",
        "value_drivers": [
            "放款／租賃資產規模成長與手續費收入占比（量）",
            "淨利差（NIM）與資金成本利差變化（價）",
            "信用成本、延滯率與投資評價損益波動（風險成本）",
            "保留盈餘累積淨值與現金股利政策（資本效率）",
        ],
    },
}

# 代表性個股商業模式映射（補足官方粗略產業分類，例如「其他電子業」裡同時有設備與系統組裝）
CODE_MODEL_OVERRIDES: dict[str, str] = {
    # 長交期客製設備／廠務／重電
    "6187": "custom_equipment", "3131": "custom_equipment", "3583": "custom_equipment",
    "2467": "custom_equipment", "4542": "custom_equipment", "6640": "custom_equipment",
    "3413": "custom_equipment", "6196": "custom_equipment", "2404": "custom_equipment",
    "6139": "custom_equipment", "5536": "custom_equipment", "6691": "custom_equipment",
    "1519": "custom_equipment", "1503": "custom_equipment", "1513": "custom_equipment",
    "1514": "custom_equipment", "7769": "custom_equipment", "2360": "custom_equipment",
    # 標準品大宗景氣循環（電子內建循環股：DRAM/NAND 記憶體與模組、板卡、面板、被動元件、航運）
    "2344": "commodity_cyclical", "2408": "commodity_cyclical", "2337": "commodity_cyclical",
    "3006": "commodity_cyclical", "5351": "commodity_cyclical", "8088": "commodity_cyclical", "8299": "commodity_cyclical",
    "3260": "commodity_cyclical", "8271": "commodity_cyclical", "5289": "commodity_cyclical",
    "2451": "commodity_cyclical", "4967": "commodity_cyclical", "4973": "commodity_cyclical",
    "3135": "commodity_cyclical", "3054": "commodity_cyclical", "5386": "commodity_cyclical", "6150": "commodity_cyclical",
    "2399": "commodity_cyclical", "2465": "commodity_cyclical",
    "2409": "commodity_cyclical", "3481": "commodity_cyclical", "6116": "commodity_cyclical",
    "2327": "commodity_cyclical", "2492": "commodity_cyclical", "2456": "commodity_cyclical",
    "3026": "commodity_cyclical", "2428": "commodity_cyclical", "2472": "commodity_cyclical",
    "2603": "commodity_cyclical", "2609": "commodity_cyclical", "2615": "commodity_cyclical",
    "2637": "commodity_cyclical", "2606": "commodity_cyclical",
    # 電子通路代理
    "3702": "tech_distributor", "3036": "tech_distributor", "8112": "tech_distributor",
    "6265": "tech_distributor", "8096": "tech_distributor", "3209": "tech_distributor",
    # 高護城河重資本擴張龍頭
    "2330": "moat_heavy_capex", "2449": "moat_heavy_capex", "3711": "moat_heavy_capex",
    "2308": "moat_heavy_capex", "6239": "moat_heavy_capex", "2303": "moat_heavy_capex",
    # 規格升級製造／AI 硬體零組件／半導體特化材料
    "3017": "spec_upgrade_mfg", "3324": "spec_upgrade_mfg", "3653": "spec_upgrade_mfg",
    "2368": "spec_upgrade_mfg", "6274": "spec_upgrade_mfg", "2383": "spec_upgrade_mfg",
    "3037": "spec_upgrade_mfg", "8046": "spec_upgrade_mfg", "3189": "spec_upgrade_mfg",
    "2059": "spec_upgrade_mfg", "6805": "spec_upgrade_mfg", "3533": "spec_upgrade_mfg",
    "6669": "spec_upgrade_mfg", "2382": "spec_upgrade_mfg", "2345": "spec_upgrade_mfg",
    "3044": "spec_upgrade_mfg", "2313": "spec_upgrade_mfg",
    "4772": "spec_upgrade_mfg", "4770": "spec_upgrade_mfg", "4755": "spec_upgrade_mfg",
    "4768": "spec_upgrade_mfg", "1717": "spec_upgrade_mfg", "6788": "spec_upgrade_mfg",
    # 輕資產 IC 設計／IP／內需連鎖
    "2454": "asset_light_design_retail", "3661": "asset_light_design_retail",
    "3443": "asset_light_design_retail", "3529": "asset_light_design_retail",
    "5274": "asset_light_design_retail", "3034": "asset_light_design_retail",
    "2379": "asset_light_design_retail", "5904": "asset_light_design_retail",
    "2912": "asset_light_design_retail",
    # 資本租賃與非銀金融（官方常歸類於其他業）
    "5871": "financial_capital", "5876": "financial_capital", "9941": "financial_capital",
}

# 單一真相源：供 card.py 等模組直接引用電子／航運內建景氣循環代號，徹底消滅雙份名單分裂
CYCLICAL_CODES_MAP: dict[str, str] = {
    code: "景氣循環電子／航運標的"
    for code, mid in CODE_MODEL_OVERRIDES.items()
    if mid == "commodity_cyclical"
}

CYCLICAL_IND_SET = {
    "鋼鐵工業", "塑膠工業", "航運業", "水泥工業", "造紙工業", "化學工業",
    "橡膠工業", "玻璃陶瓷", "油電燃氣業", "紡織纖維",
}
CONSTRUCTION_IND_SET = {"建材營造"}
FINANCIAL_IND_SET = {"金融保險業", "金融業"}
TECH_DIST_IND_SET = {"電子通路業"}
SPEC_UPGRADE_IND_SET = {"電子零組件業", "電腦及週邊設備業", "通信網路業"}
ASSET_LIGHT_IND_SET = {"資訊服務業", "數位雲端", "貿易百貨", "文化創意業", "觀光餐旅"}

_CHAIN_MODEL_DEFAULT: dict[str, str] = {
    "cowos_equip": "custom_equipment",
    "heavy_power": "custom_equipment",
    "robot_automation": "custom_equipment",
    "memory_cycle": "commodity_cyclical",
    "passive_components": "commodity_cyclical",
    "shipping_cycle": "commodity_cyclical",
    "liquid_cooling": "spec_upgrade_mfg",
    "ccl_pcb": "spec_upgrade_mfg",
    "abf_substrate": "spec_upgrade_mfg",
    "cpo_optical": "spec_upgrade_mfg",
    "ai_server_mech": "spec_upgrade_mfg",
    "connector_cable": "spec_upgrade_mfg",
    "spec_chem_semi": "spec_upgrade_mfg",
    "foundry_osat": "spec_upgrade_mfg",
    "ic_design_ip": "asset_light_design_retail",
    "retail_brand": "asset_light_design_retail",
}
_SUPPLY_CHAIN_CODE_CACHE: dict[str, tuple[str, str]] | None = None


def _get_supply_chain_code_map() -> dict[str, tuple[str, str]]:
    """從 peers.SUPPLY_CHAINS 動態載入 (商業模式 id, 供應鏈名稱)，確保 16 條細分鏈與本體論零斷裂。"""
    global _SUPPLY_CHAIN_CODE_CACHE
    if _SUPPLY_CHAIN_CODE_CACHE is not None:
        return _SUPPLY_CHAIN_CODE_CACHE
    mp: dict[str, tuple[str, str]] = {}
    try:
        from .peers import SUPPLY_CHAINS
        for cid, ch in SUPPLY_CHAINS.items():
            mid = _CHAIN_MODEL_DEFAULT.get(cid)
            if not mid:
                continue
            for m in ch.get("members", []):
                mc = str(m.get("code") or "").strip()
                if mc and mc not in mp:
                    mp[mc] = (mid, ch.get("name") or cid)
    except Exception:
        pass
    _SUPPLY_CHAIN_CODE_CACHE = mp
    return mp


def classify_business_model(
    code: str | None,
    industry: str | None,
    lynch_class: str | None = None,
    fin_section: dict[str, Any] | None = None,
    *,
    point_in_time: bool = False,
) -> dict[str, Any]:
    """判定台股個股所屬商業模式原型，回傳指標有效性矩陣與會計判讀規範。

    當 point_in_time=True（歷史回測防前視模式）時，禁用 2026 年人工編寫之代號覆寫表與供應鏈圖譜，
    僅依當期產業分類與當期財務結構判定。
    """
    c = (code or "").strip()
    ind = (industry or "").strip()
    why = ""

    # 財務特徵輔助：合約負債佔單季營收比重 >= 25% 強烈具備專案／設備長交期特徵
    cl_pct_latest = None
    if fin_section and fin_section.get("cl_pct"):
        vals = [v for _, v in fin_section["cl_pct"] if v is not None]
        if vals:
            cl_pct_latest = vals[-1]

    chain_map = {} if point_in_time else _get_supply_chain_code_map()

    if ind in CONSTRUCTION_IND_SET and (point_in_time or c not in CODE_MODEL_OVERRIDES):
        mid = "construction_project"
        why = f"官方產業「{ind}」屬建案完工交屋集中入帳模式，單月／單季營收具脈衝特性"
    elif ind in FINANCIAL_IND_SET and (point_in_time or c not in CODE_MODEL_OVERRIDES):
        mid = "financial_capital"
        why = f"官方產業「{ind}」屬金融／金控／保險資本模式，核心改看 PB 分位、ROE 與資本適足"
    elif (not point_in_time) and c in CODE_MODEL_OVERRIDES:
        mid = CODE_MODEL_OVERRIDES[c]
        why = f"依台股細產業知識庫直接歸類（代號 {c}／官方產業：{ind or '未分類'}）"
    elif (not point_in_time) and c in chain_map:
        mid, ch_name = chain_map[c]
        why = f"依台股 16 條細分供應鏈圖譜「{ch_name}」歸類（官方產業：{ind or '未分類'}）"
    elif ind in TECH_DIST_IND_SET:
        mid = "tech_distributor"
        why = f"官方產業「{ind}」屬電子零組件代理通路模式（薄利週轉且受報價庫存週期影響）"
    elif ind in CYCLICAL_IND_SET or lynch_class == "景氣循環":
        mid = "commodity_cyclical"
        why = f"官方產業「{ind or '循環類'}」或獲利週期波動特徵符合大宗標準品景氣循環"
    elif cl_pct_latest is not None and cl_pct_latest >= 25.0 and ind in {"電機機械", "其他電子業", "半導體業"}:
        mid = "custom_equipment"
        why = f"合約負債佔單季營收達 {cl_pct_latest:.1f}%（>= 25%），符合長交期客製設備／專案接單收訂特徵"
    elif ind == "電機機械":
        mid = "custom_equipment"
        why = "官方產業「電機機械」多屬長交期設備、工具機或重電專案模式"
    elif ind in SPEC_UPGRADE_IND_SET:
        mid = "spec_upgrade_mfg"
        why = f"官方產業「{ind}」屬電子硬體零組件與規格升級製造鏈"
    elif ind in ASSET_LIGHT_IND_SET:
        mid = "asset_light_design_retail"
        why = f"官方產業「{ind}」屬輕資產服務、軟體或通路連鎖模式"
    elif ind == "半導體業":
        mid = "spec_upgrade_mfg"
        why = "官方產業「半導體業」（無特定細分覆寫時，預設以規格升級／存銷比與毛利結構框架檢視）"
    else:
        mid = "general_operating"
        why = f"官方產業「{ind or '未分類'}」採用一般營運均衡檢驗框架"

    profile = dict(BUSINESS_MODELS[mid])
    profile["match_reason"] = why
    profile["cl_to_rev_latest"] = cl_pct_latest
    return profile


# ── 二、DCF 參數因果定錨、終值比重、邊際彈性與 Base-Rate 現實檢驗 ───────────

def dcf_breakdown(
    eps: float,
    g1: float,
    g2: float = 0.02,
    r: float = 0.10,
    gt: float = 0.02,
) -> dict[str, Any]:
    """拆解兩階段 DCF 現值：前 5 年現值、第 6～10 年現值、終值現值與終值佔比。"""
    if eps <= 0 or r <= gt:
        return {"total": None, "pv_1_5": None, "pv_6_10": None, "pv_tv": None, "tv_share_pct": None, "eps_y5": None, "eps_y10": None}
    pv_1_5 = 0.0
    pv_6_10 = 0.0
    e = float(eps)
    eps_y5 = e
    for t in range(1, 11):
        e *= 1.0 + (g1 if t <= 5 else g2)
        pv = e / ((1.0 + r) ** t)
        if t <= 5:
            pv_1_5 += pv
            if t == 5:
                eps_y5 = e
        else:
            pv_6_10 += pv
    tv_future = e * (1.0 + gt) / (r - gt)
    pv_tv = tv_future / ((1.0 + r) ** 10)
    total = pv_1_5 + pv_6_10 + pv_tv
    return {
        "total": round(total, 2),
        "pv_1_5": round(pv_1_5, 2),
        "pv_6_10": round(pv_6_10, 2),
        "pv_tv": round(pv_tv, 2),
        "tv_share_pct": round(pv_tv / total * 100.0, 1) if total > 0 else None,
        "eps_y5": round(eps_y5, 2),
        "eps_y10": round(e, 2),
        "eps_5y_multiple": round(eps_y5 / eps, 2) if eps > 0 else None,
    }


def _implied_growth_for_r(price: float, eps: float, g2: float, r: float, gt: float) -> float | None:
    if not price or price <= 0 or not eps or eps <= 0 or r <= gt:
        return None
    lo, hi = -0.50, 1.50
    v_lo = dcf_breakdown(eps, lo, g2, r, gt)["total"]
    v_hi = dcf_breakdown(eps, hi, g2, r, gt)["total"]
    if v_lo is None or v_hi is None or v_lo > price or v_hi < price:
        return None
    for _ in range(70):
        mid = (lo + hi) / 2.0
        vm = dcf_breakdown(eps, mid, g2, r, gt)["total"]
        if vm is None:
            return None
        if vm < price:
            lo = mid
        else:
            hi = mid
    return round((lo + hi) / 2.0 * 100.0, 1)


def _default_roic_for_model(model_id: str | None) -> float:
    return {
        "asset_light_design_retail": 28.0,
        "moat_heavy_capex": 22.0,
        "spec_upgrade_mfg": 20.0,
        "custom_equipment": 18.0,
        "general_operating": 15.0,
        "tech_distributor": 12.0,
        "commodity_cyclical": 12.0,
        "construction_project": 12.0,
    }.get(model_id or "", 15.0)


def dcf_fcf_calibrated_breakdown(
    eps: float,
    g1: float,
    g2: float = 0.02,
    r: float = 0.10,
    gt: float = 0.02,
    *,
    roic_pct: float | None = None,
    net_cash_per_share: float | None = None,
    business_model_id: str | None = None,
) -> dict[str, Any]:
    """機構級再投資率校準版 FCF 折現模型（對照傳統 100% 會計 EPS 折現口徑）。

    依企業評價關係式：自由現金流轉化率 = 1 - (成長率 ÷ 邊際 ROIC)
    - 高成長但低 ROIC 之重資本公司需將大量盈餘再投資於廠房與營運資金，可分配 FCF 顯著低於帳面 EPS；
    - 輕資產高 ROIC 公司僅需極少再投資即可支撐成長，FCF 折現接近帳面 EPS 折現；
    - 最後加計每股淨現金（若為淨負債則為負值扣除）。
    """
    if eps <= 0 or r <= gt:
        return {
            "total": None, "operating_pv": None, "net_cash_per_share": net_cash_per_share,
            "pv_1_5": None, "pv_6_10": None, "pv_tv": None, "tv_share_pct": None,
            "roic_used_pct": None, "roic_source": None,
            "reinv_rate_1_5_pct": None, "reinv_rate_6_10_pct": None, "reinv_rate_tv_pct": None,
            "reinv_capped": False, "roic_feasibility_warning": None,
        }
    if roic_pct is not None and roic_pct > 0:
        eff_roic_pct = max(gt * 100.0 + 3.0, min(65.0, float(roic_pct)))
        roic_src = f"財報投入資本近似 ROIC {roic_pct:.1f}%（計算夾限 {eff_roic_pct:.1f}%）"
    else:
        eff_roic_pct = _default_roic_for_model(business_model_id)
        roic_src = f"無財報 ROIC，採商業模式基準常模 {eff_roic_pct:.1f}%"
    roic_dec = eff_roic_pct / 100.0

    raw_reinv_1_5 = (g1 / roic_dec) if g1 > 0 else 0.0
    reinv_capped = bool(raw_reinv_1_5 > 0.85)
    reinv_1_5 = max(0.0, min(0.85, raw_reinv_1_5)) if g1 > 0 else 0.0
    roic_feasibility_warning = (
        f"成長率超出邊際 ROIC 理論支撐上限：前 5 年增速 {g1 * 100.0:.1f}% 高於 ROIC（{eff_roic_pct:.1f}%）之 85% 再投資上限（{eff_roic_pct * 0.85:.1f}%），超出部分需仰賴外部融資或面臨股本稀釋。"
        if reinv_capped else None
    )
    reinv_6_10 = max(0.0, min(0.80, g2 / roic_dec)) if g2 > 0 else 0.0
    reinv_tv = max(0.0, min(0.75, gt / roic_dec)) if gt > 0 else 0.0

    pv_1_5 = 0.0
    pv_6_10 = 0.0
    e = float(eps)
    for t in range(1, 11):
        if t <= 5:
            e *= (1.0 + g1)
            fcf_t = e * (1.0 - reinv_1_5)
            pv_1_5 += fcf_t / ((1.0 + r) ** t)
        else:
            e *= (1.0 + g2)
            fcf_t = e * (1.0 - reinv_6_10)
            pv_6_10 += fcf_t / ((1.0 + r) ** t)
    tv_fcf = e * (1.0 + gt) * (1.0 - reinv_tv) / (r - gt)
    pv_tv = tv_fcf / ((1.0 + r) ** 10)
    op_total = pv_1_5 + pv_6_10 + pv_tv
    nc = float(net_cash_per_share) if net_cash_per_share is not None else 0.0
    equity_total = max(0.0, op_total + nc)
    return {
        "total": round(equity_total, 2),
        "operating_pv": round(op_total, 2),
        "net_cash_per_share": round(nc, 2) if net_cash_per_share is not None else None,
        "pv_1_5": round(pv_1_5, 2),
        "pv_6_10": round(pv_6_10, 2),
        "pv_tv": round(pv_tv, 2),
        "tv_share_pct": round(pv_tv / op_total * 100.0, 1) if op_total > 0 else None,
        "roic_used_pct": round(eff_roic_pct, 1),
        "roic_source": roic_src,
        "reinv_rate_1_5_pct": round(reinv_1_5 * 100.0, 1),
        "reinv_rate_6_10_pct": round(reinv_6_10 * 100.0, 1),
        "reinv_rate_tv_pct": round(reinv_tv * 100.0, 1),
        "reinv_capped": reinv_capped,
        "roic_feasibility_warning": roic_feasibility_warning,
    }


def _implied_growth_fcf_calibrated(
    price: float,
    eps: float,
    g2: float,
    r: float,
    gt: float,
    *,
    roic_pct: float | None = None,
    net_cash_per_share: float | None = None,
    business_model_id: str | None = None,
) -> float | None:
    """反推在 ROIC 再投資率校準 FCF 口徑下，現價隱含的前 5 年成長率（%）。"""
    if not price or price <= 0 or not eps or eps <= 0 or r <= gt:
        return None
    # 低 ROIC 區間因再投資率線性攀升，V(g1) 在 [0, 0.85*ROIC] 可能出現非單調凹陷；先做粗網格掃描定位最高正向穿越區間再二分
    def _eval(g: float) -> float | None:
        return dcf_fcf_calibrated_breakdown(
            eps, g, g2, r, gt, roic_pct=roic_pct, net_cash_per_share=net_cash_per_share, business_model_id=business_model_id
        )["total"]

    grid = [round(-0.50 + i * 0.02, 4) for i in range(101)]  # -0.50 .. +1.50
    vals = [_eval(g) for g in grid]
    if any(v is None for v in vals):
        return None
    # 優先取最高的上穿根（經濟意義對應正常成長區間，避開低 ROIC 凹陷造成的負根）
    bracket: tuple[float, float] | None = None
    for i in range(len(grid) - 1):
        va, vb = vals[i], vals[i + 1]
        if va is not None and vb is not None and va <= price <= vb:
            bracket = (grid[i], grid[i + 1])
    if bracket is None:
        return None
    lo, hi = bracket
    for _ in range(60):
        mid = (lo + hi) / 2.0
        vm = _eval(mid)
        if vm is None:
            return None
        if vm < price:
            lo = mid
        else:
            hi = mid
    return round((lo + hi) / 2.0 * 100.0, 1)


def dcf_causal_probe(
    *,
    code: str,
    close: float | None,
    base_eps: float | None,
    base_how: str,
    lynch_class: str,
    industry: str | None,
    g1_anchor_pct: float | None,
    g1_anchor_source: str,
    g2_pct: float = 2.0,
    r_pct: float = 10.0,
    gt_pct: float = 2.0,
    implied_pct: float | None = None,
    business_model: dict[str, Any] | None = None,
    peer_growth_samples: list[float] | None = None,
    regime_context: dict[str, Any] | None = None,
    roic_pct: float | None = None,
    net_cash_per_share: float | None = None,
) -> dict[str, Any]:
    """產出 DCF 參數因果定錨、終值比重、單一參數邊際彈性（ΔWACC / Δg1 / Δg2）、
    同產業 Base-Rate 現實檢驗與 Critic 反詰警訊。
    """
    bm = business_model or classify_business_model(code, industry, lynch_class)
    if lynch_class == "轉機" or not base_eps or base_eps <= 0:
        return {
            "applicable": False,
            "reason": "轉機股或基期獲利 <= 0，DCF 折現公式對負數基期失效，請改看本業轉盈、自由現金流轉正與淨值比（PB）下緣。",
            "business_model_id": bm["id"],
            "business_model_label": bm["label"],
            "value_drivers": bm["value_drivers"],
            "critic_flags": ["基期 EPS 非正值：嚴禁強行代入假設 EPS 進行 DCF 估值。"],
        }

    r = r_pct / 100.0
    gt = gt_pct / 100.0
    g2 = g2_pct / 100.0
    g1_val = g1_anchor_pct if g1_anchor_pct is not None else (implied_pct if implied_pct is not None else 10.0)
    g1_clamped = max(-20.0, min(50.0, float(g1_val)))
    g1 = g1_clamped / 100.0

    # 1. 基準折現拆解（前 5 年 / 6~10 年 / 終值佔比）
    base_bd = dcf_breakdown(base_eps, g1, g2, r, gt)
    base_val = base_bd["total"]
    implied_now = implied_pct if implied_pct is not None else (
        _implied_growth_for_r(close, base_eps, g2, r, gt) if close else None
    )

    # 2. 體制動態折現率對照（若有五維體制快照）
    us10y = (regime_context or {}).get("us10y")
    regime_wacc_adj = (regime_context or {}).get("wacc_adj_pct", 0.0) or 0.0
    regime_r_pct = round(r_pct + regime_wacc_adj, 2)
    regime_val = dcf_breakdown(base_eps, g1, g2, regime_r_pct / 100.0, gt)["total"] if regime_wacc_adj != 0 else base_val
    regime_implied = _implied_growth_for_r(close, base_eps, g2, regime_r_pct / 100.0, gt) if (close and regime_wacc_adj != 0) else implied_now

    # 3. 參數定錨因果說明（Why these parameters）
    wacc_reason = f"標準折現率採用 {r_pct:.1f}%（方法庫第 19 節台股股票要求報酬基準）"
    if us10y is not None:
        erp = round(r_pct - us10y, 2)
        wacc_reason += f"；對照目前美國 10 年期公債殖利率 {us10y:.2f}%，隱含股權風險溢酬（ERP）為 {erp:.2f}%"
    if regime_wacc_adj > 0:
        wacc_reason += f"；當前體制建議加計風險溢酬 +{regime_wacc_adj:.1f}% 至 {regime_r_pct:.1f}%（對應估值 {regime_val} 元）"

    g2_reason = (
        f"第 6～10 年成長率設為 {g2_pct:.0f}%："
        + ("因屬快速成長／結構護城河賽道採 5%（方法庫矛盾第 1 節三說法：保守成熟 2%／成長賽道 5%／龍頭極樂觀 8%）。"
           if g2_pct >= 5.0
           else "因未歸類為快速成長股，採與長期 GDP 接軌之保守 2%（避免過度高估遠期紅利）。")
    )

    rationale = {
        "base_eps": f"{base_eps} 元（{base_how or '近四季實績'}）；{bm['dcf_norm']}",
        "g1_anchor": f"{g1_clamped:.1f}%（來源：{g1_anchor_source}；代表第 5 年 EPS 需達 {base_bd['eps_y5']} 元，為基期 {base_bd['eps_5y_multiple']} 倍）",
        "g2_transition": g2_reason,
        "wacc_discount": wacc_reason,
        "terminal_growth": f"第 10 年後永續成長率 {gt_pct:.1f}%（對應長期名目通膨與經濟成長下限，不得高於長期無風險利率）。",
    }

    # 4. 單一參數邊際變動彈性（What happens if you adjust it?）
    def _delta(label: str, param: str, new_val: float | None, desc: str) -> dict[str, Any]:
        chg_pct = round((new_val / base_val - 1.0) * 100.0, 1) if (new_val and base_val) else None
        chg_abs = round(new_val - base_val, 1) if (new_val is not None and base_val is not None) else None
        vs_close = round((new_val / close - 1.0) * 100.0, 1) if (new_val and close) else None
        return {
            "label": label,
            "param_change": param,
            "new_value": new_val,
            "delta_abs": chg_abs,
            "delta_pct": chg_pct,
            "vs_close_pct": vs_close,
            "interpretation": desc,
        }

    v_wacc_up = dcf_breakdown(base_eps, g1, g2, (r_pct + 1.0) / 100.0, gt)["total"]
    v_wacc_dn = dcf_breakdown(base_eps, g1, g2, max(gt_pct + 1.0, r_pct - 1.0) / 100.0, gt)["total"]
    v_g1_up = dcf_breakdown(base_eps, (g1_clamped + 5.0) / 100.0, g2, r, gt)["total"]
    v_g1_dn = dcf_breakdown(base_eps, (g1_clamped - 5.0) / 100.0, g2, r, gt)["total"]
    alt_g2 = 2.0 if g2_pct >= 5.0 else 5.0
    v_g2_alt = dcf_breakdown(base_eps, g1, alt_g2 / 100.0, r, gt)["total"]

    wacc_up_drop = round((v_wacc_up / base_val - 1.0) * 100.0, 1) if (v_wacc_up and base_val) else None
    elasticity = [
        _delta(
            "折現率上調 +1%（利率走升或市場恐慌）",
            f"WACC {r_pct:.0f}% → {r_pct + 1.0:.0f}%",
            v_wacc_up,
            f"估值壓縮 {wacc_up_drop:+}%；久期越長（終值佔比越高）對利率與恐慌越敏感。" if wacc_up_drop is not None else "無",
        ),
        _delta(
            "折現率下調 -1%（降息或風險偏好回升）",
            f"WACC {r_pct:.0f}% → {max(gt_pct + 1.0, r_pct - 1.0):.0f}%",
            v_wacc_dn,
            "反映資金寬鬆環境下估值倍數擴張幅度。",
        ),
        _delta(
            "前 5 年成長率下修 -5 個百分點（需求遞延或競爭加劇）",
            f"g1 {g1_clamped:.1f}% → {g1_clamped - 5.0:.1f}%",
            v_g1_dn,
            "測試若成長不如預期 5 個百分點時，估值下緣之緩衝空間。",
        ),
        _delta(
            "前 5 年成長率上修 +5 個百分點（規格升級超預期）",
            f"g1 {g1_clamped:.1f}% → {g1_clamped + 5.0:.1f}%",
            v_g1_up,
            "測試若量價齊揚超預期 5 個百分點之彈性空間。",
        ),
        _delta(
            "護城河切換（第 6～10 年成長率由 5% 降至 2%）" if g2_pct >= 5.0 else "護城河延伸（第 6～10 年成長率由 2% 升至 5%）",
            f"g2 {g2_pct:.0f}% → {alt_g2:.0f}%",
            v_g2_alt,
            "檢驗第 5 年後競爭優勢消退或延續對內在價值的邊際影響。",
        ),
    ]

    # 5. 同產業歷史基準率現實檢驗（Base-Rate Check）
    base_rate: dict[str, Any] = {"available": False}
    clean_peers = sorted(float(x) for x in (peer_growth_samples or []) if x is not None and -80.0 <= float(x) <= 300.0)
    target_g = implied_now if implied_now is not None else g1_clamped
    if len(clean_peers) >= 5 and target_g is not None:
        achieved = sum(1 for x in clean_peers if x >= target_g)
        pass_pct = round(achieved / len(clean_peers) * 100.0, 1)
        p50 = round(statistics.median(clean_peers), 1)
        q10 = statistics.quantiles(clean_peers, n=10) if len(clean_peers) >= 10 else None
        p90 = round(q10[-1], 1) if q10 else round(max(clean_peers), 1)
        if pass_pct <= 15.0:
            verdict_br = f"高門檻警戒：同產業僅 {pass_pct}% 公司達到 >= {target_g}% 增速（中位 {p50}%、P90 {p90}%），隱含預期落在產業極端前段。"
        elif pass_pct <= 35.0:
            verdict_br = f"偏高標準：同產業約 {pass_pct}% 公司達到 >= {target_g}% 增速（中位 {p50}%），需確認市占擴張或新規格護城河。"
        else:
            verdict_br = f"落在常態可達成區：同產業有 {pass_pct}% 公司達到 >= {target_g}% 增速（中位 {p50}%）。"
        base_rate = {
            "available": True,
            "sample_size": len(clean_peers),
            "target_growth_pct": target_g,
            "peers_reaching_pct": pass_pct,
            "peer_median_pct": p50,
            "peer_p90_pct": p90,
            "assessment": verdict_br,
        }

    # 6. Critic 反詰關卡（自動抓出結構性矛盾或盲區）
    critic_flags: list[str] = []
    tv_share = base_bd.get("tv_share_pct")
    if tv_share is not None and tv_share >= 65.0:
        critic_flags.append(
            f"長久期警示：終值佔總 DCF 價值達 {tv_share}%（>= 65%），估值高度依賴第 10 年後假設；折現率每升 1% 估值即變動 {wacc_up_drop:+}%。"
        )
    if bm["id"] == "commodity_cyclical" and "平均" not in (base_how or ""):
        critic_flags.append("循環股基期反詰：標準品景氣循環股若用單年高點 EPS 估算 DCF，極易低估下週期獲利腰斬風險。")
    if implied_now is not None and implied_now >= 30.0:
        critic_flags.append(f"極端定價反詰：現價隱含前 5 年年化複合成長 {implied_now}%，任何單季營收不如預期皆可能觸發高倍數修正。")
    if base_rate.get("available") and base_rate["peers_reaching_pct"] <= 15.0:
        critic_flags.append(f"基準率反詰：市場隱含增速 {target_g}% 超越同業 85% 以上公司近期實績，須逐季檢核毛利率與訂單能見度。")
    if regime_wacc_adj >= 1.0 and close and regime_val and regime_val < close:
        critic_flags.append(
            f"體制溢酬反詰：若依當下市場體制將 WACC 調升至 {regime_r_pct:.1f}%，基準試算價由 {base_val} 元下移至 {regime_val} 元（低於現價 {close} 元）。"
        )

    # 7. 雙軌 DCF 對照（優分析教學版 EPS 折現 vs ROIC 再投資率校準 FCF 折現＋淨現金調整）
    fcf_bd = dcf_fcf_calibrated_breakdown(
        base_eps, g1, g2, r, gt,
        roic_pct=roic_pct, net_cash_per_share=net_cash_per_share, business_model_id=bm["id"],
    )
    fcf_val = fcf_bd["total"]
    fcf_implied = (
        _implied_growth_fcf_calibrated(
            close, base_eps, g2, r, gt,
            roic_pct=roic_pct, net_cash_per_share=net_cash_per_share, business_model_id=bm["id"],
        )
        if close else None
    )
    track_gap_pct = (
        round((fcf_val / base_val - 1.0) * 100.0, 1)
        if (fcf_val is not None and base_val and base_val > 0)
        else None
    )
    if track_gap_pct is not None and track_gap_pct <= -25.0:
        critic_flags.append(
            f"資本再投資現金流落差反詰：扣除維持成長所需再投資後，ROIC 校準 FCF 估值為 {fcf_val} 元，"
            f"較單純 100% EPS 折現（{base_val} 元）低 {abs(track_gap_pct):.1f}%（前 5 年再投資率約 {fcf_bd['reinv_rate_1_5_pct']}%）。"
        )

    dual_track = {
        "eps_track": {
            "label": "優分析教學版（100% 會計 EPS 折現口徑）",
            "value": base_val,
            "implied_g1_pct": implied_now,
        },
        "fcf_roic_track": {
            "label": "機構校準版（ROIC 再投資率扣減 FCF 折現＋淨現金調整）",
            "value": fcf_val,
            "operating_pv": fcf_bd["operating_pv"],
            "net_cash_per_share": fcf_bd["net_cash_per_share"],
            "implied_g1_pct": fcf_implied,
            "roic_used_pct": fcf_bd["roic_used_pct"],
            "roic_source": fcf_bd["roic_source"],
            "reinv_rate_1_5_pct": fcf_bd["reinv_rate_1_5_pct"],
            "reinv_rate_6_10_pct": fcf_bd["reinv_rate_6_10_pct"],
            "reinv_rate_tv_pct": fcf_bd["reinv_rate_tv_pct"],
        },
        "value_gap_pct": track_gap_pct,
    }

    return {
        "applicable": True,
        "business_model_id": bm["id"],
        "business_model_label": bm["label"],
        "base_value": base_val,
        "close": close,
        "implied_growth_pct": implied_now,
        "regime_wacc_pct": regime_r_pct,
        "regime_adjusted_value": regime_val,
        "regime_implied_growth_pct": regime_implied,
        "tv_breakdown": base_bd,
        "dual_track_dcf": dual_track,
        "parameter_rationale": rationale,
        "elasticity": elasticity,
        "base_rate": base_rate,
        "value_drivers": bm["value_drivers"],
        "critic_flags": critic_flags or ["無顯著結構性參數矛盾，仍須配合最新月營收與季財報動態校驗。"],
    }


# ── 三、通用選股器門檻彈性與差一項遺珠（Near-Misses）探針 ─────────────────────

def _eval_rule(val: Any, op: str, thr: float) -> tuple[bool, float | None]:
    """回傳 (是否通過, 與門檻之差距；負數代表差多少未過)。"""
    if val is None:
        return False, None
    try:
        v = float(val)
    except (TypeError, ValueError):
        return False, None
    if op == ">=":
        return v >= thr, round(v - thr, 2)
    if op == ">":
        return v > thr, round(v - thr, 2)
    if op == "<=":
        return v <= thr, round(thr - v, 2)
    if op == "<":
        return v < thr, round(thr - v, 2)
    return False, None


def _shift_threshold(op: str, thr: float, factor: float, tighten: bool) -> float:
    """依規則方向收緊或放寬門檻（支援正數、0、負數門檻）。"""
    step = abs(thr) * factor if thr != 0 else 5.0 * factor * 5.0
    if op in (">=", ">"):
        return round(thr + step if tighten else thr - step, 2)
    if op in ("<=", "<"):
        return round(thr - step if tighten else thr + step, 2)
    return thr


def screen_with_perturbation(
    items: list[dict[str, Any]],
    rules: list[dict[str, Any]],
    *,
    tighten_pct: float = 0.20,
    relax_pct: float = 0.20,
    max_near_misses: int = 8,
    code_key: str = "code",
    name_key: str = "name",
    industry_key: str = "industry",
) -> dict[str, Any]:
    """通用選股門檻彈性探針（Thariq Shihipar Seeing like an Agent 原則）。

    rules 每項格式：
      {"key": "cum_yoy", "label": "累計營收年增", "op": ">=", "threshold": 20.0, "unit": "%", "positive_only": False}
    """
    # 1. 全池各數值因子分位數分布
    pool_dist: dict[str, dict[str, Any]] = {}
    for rl in rules:
        k = rl["key"]
        vals = []
        for it in items:
            v = it.get(k)
            if v is None:
                continue
            try:
                fv = float(v)
            except (TypeError, ValueError):
                continue
            if rl.get("positive_only") and fv <= 0:
                continue
            vals.append(fv)
        if len(vals) >= 4:
            q4 = statistics.quantiles(vals, n=4)
            q10 = statistics.quantiles(vals, n=10) if len(vals) >= 10 else None
            pool_dist[k] = {
                "label": rl["label"],
                "unit": rl.get("unit", ""),
                "count": len(vals),
                "p25": round(q4[0], 2),
                "p50": round(statistics.median(vals), 2),
                "p75": round(q4[2], 2),
                "p90": round(q10[-1], 2) if q10 else round(max(vals), 2),
                "threshold": rl["threshold"],
            }

    def _run_ruleset(active_rules: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        passed_list = []
        near_list = []
        for it in items:
            ok_names = []
            fails = []
            for rl in active_rules:
                val = it.get(rl["key"])
                if rl.get("positive_only") and (val is None or val <= 0):
                    ok, gap = False, None
                else:
                    ok, gap = _eval_rule(val, rl["op"], rl["threshold"])
                if ok:
                    ok_names.append(f"{rl['label']} {val}{rl.get('unit', '')}")
                else:
                    fails.append({
                        "key": rl["key"],
                        "label": rl["label"],
                        "value": val,
                        "op": rl["op"],
                        "threshold": rl["threshold"],
                        "unit": rl.get("unit", ""),
                        "gap": gap,
                    })
            if not fails:
                passed_list.append(it)
            elif len(fails) == 1 and len(active_rules) >= 2 and fails[0]["value"] is not None:
                f0 = fails[0]
                code = str(it.get(code_key) or "")
                ind = it.get(industry_key) or ""
                bm = classify_business_model(code, ind)
                # 檢查是否觸發商業模式例外提醒（例如設備股合約負債因出貨認列暫減、循環股低 PE 等）
                onto_note = ""
                if f0["key"] in ("contract_qoq_growth_pct", "cl_qoq") and bm["id"] == "custom_equipment":
                    onto_note = "設備／專案股單季大量出機認列營收時，合約負債常暫時季減，須核對當季營收是否同步創高。"
                elif f0["key"] == "pe" and bm["id"] == "spec_upgrade_mfg":
                    onto_note = "規格升級成長族群常出現估值中樞上移（Re-rating），建議搭配 PEG 與反推 DCF 複核。"
                elif f0["key"] == "pe" and bm["id"] == "commodity_cyclical":
                    onto_note = "標準品循環股本益比在谷底偏高屬常態，請改看 PB 歷史分位與存銷比方向。"
                near_list.append({
                    "code": code,
                    "name": it.get(name_key) or code,
                    "industry": ind,
                    "business_model": bm["label"],
                    "passed_count": len(ok_names),
                    "total_rules": len(active_rules),
                    "passed_summary": "、".join(ok_names),
                    "failed_rule": f"{f0['label']}（實際 {f0['value']}{f0['unit']}，門檻 {f0['op']} {f0['threshold']}{f0['unit']}）",
                    "failed_key": f0["key"],
                    "gap": f0["gap"],
                    "abs_rel_gap": abs(f0["gap"]) / max(abs(f0["threshold"]), 1.0) if f0["gap"] is not None else 999.0,
                    "ontology_note": onto_note,
                })
        near_list.sort(key=lambda x: (x["abs_rel_gap"], -x["passed_count"]))
        return passed_list, near_list

    # 2. 標準、收緊 20%、放寬 20% 三檔梯度
    tight_rules = [dict(r, threshold=_shift_threshold(r["op"], r["threshold"], tighten_pct, True)) for r in rules]
    relax_rules = [dict(r, threshold=_shift_threshold(r["op"], r["threshold"], relax_pct, False)) for r in rules]

    std_passed, near_misses = _run_ruleset(rules)
    tight_passed, _ = _run_ruleset(tight_rules)
    relax_passed, _ = _run_ruleset(relax_rules)

    std_codes = {str(x.get(code_key)) for x in std_passed}
    relax_added = [
        f"{x.get(code_key)} {x.get(name_key) or ''}".strip()
        for x in relax_passed
        if str(x.get(code_key)) not in std_codes
    ][:10]

    return {
        "total_universe": len(items),
        "passed_count": len(std_passed),
        "passed": std_passed,
        "ladder": {
            "tight": {
                "label": f"收緊 {int(tighten_pct * 100)}%（最純核心）",
                "count": len(tight_passed),
                "thresholds": {r["label"]: f"{r['op']} {r['threshold']}{r.get('unit', '')}" for r in tight_rules},
            },
            "standard": {
                "label": "標準門檻",
                "count": len(std_passed),
                "thresholds": {r["label"]: f"{r['op']} {r['threshold']}{r.get('unit', '')}" for r in rules},
            },
            "relax": {
                "label": f"放寬 {int(relax_pct * 100)}%（邊際擴池）",
                "count": len(relax_passed),
                "thresholds": {r["label"]: f"{r['op']} {r['threshold']}{r.get('unit', '')}" for r in relax_rules},
                "added_examples": relax_added,
            },
        },
        "near_misses": near_misses[:max_near_misses],
        "pool_distribution": pool_dist,
    }


def build_funnel_trace(
    initial_count: int,
    pre_steps: list[tuple[str, int]],
    items_after_pre: list[dict[str, Any]],
    rules: list[dict[str, Any]],
    *,
    near_miss_count: int = 0,
) -> tuple[list[dict[str, Any]], str]:
    """建構選股漏斗透明帳本（Funnel Transparency Trace），逐層記錄剩餘家數與濾除家數。"""
    trace: list[dict[str, Any]] = [{"stage": "全市場掃描母體", "remaining": initial_count, "dropped": 0}]
    prev_cnt = initial_count
    for label, rem in pre_steps:
        trace.append({"stage": label, "remaining": rem, "dropped": max(0, prev_cnt - rem)})
        prev_cnt = rem

    cur_items = list(items_after_pre)
    for rl in rules:
        next_items = []
        for it in cur_items:
            val = it.get(rl["key"])
            if rl.get("positive_only") and (val is None or val <= 0):
                ok = False
            else:
                ok, _ = _eval_rule(val, rl["op"], rl["threshold"])
            if ok:
                next_items.append(it)
        rem = len(next_items)
        rule_lbl = f"{rl['label']} {rl['op']} {rl['threshold']}{rl.get('unit', '')}"
        trace.append({"stage": rule_lbl, "remaining": rem, "dropped": max(0, prev_cnt - rem)})
        prev_cnt = rem
        cur_items = next_items

    parts = [f"全市場 {initial_count:,} 檔"]
    for step in trace[1:]:
        parts.append(f"{step['stage']} 剩 {step['remaining']:,} 檔（-{step['dropped']:,}）")
    summary = " → ".join(parts)
    if near_miss_count > 0:
        summary += f"（另附差一項遺珠 {near_miss_count} 檔）"
    return trace, summary


__all__ = [
    "BUSINESS_MODELS",
    "CODE_MODEL_OVERRIDES",
    "CYCLICAL_CODES_MAP",
    "build_funnel_trace",
    "classify_business_model",
    "dcf_breakdown",
    "dcf_fcf_calibrated_breakdown",
    "_implied_growth_fcf_calibrated",
    "dcf_causal_probe",
    "screen_with_perturbation",
]
