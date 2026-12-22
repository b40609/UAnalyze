"""UAnalyze 6.0 前瞻情報、全球驅動傳導與買方備忘錄引擎（Soul Layer）。

解決舊版「後照鏡股價計算器、所有產業套同一張比率表、與全球總經/美股供應鏈脫節」三大痛點：
1. 產業專屬第一性 KPI 自動萃取（讓 ontology.py 真正接管數據呈現，而非僅文字提醒）
2. 全球總經與美股供應鏈因果傳導圖譜（Global Macro-to-Stock Graph + 情境衝擊模擬）
3. 未來 90 天催化劑雷達與管理層歷史兌現紀錄（Catalyst Calendar & Management Credibility Ledger）
4. 買方備忘錄綜合引擎（Expectation Gap 預期差診斷 + The Crux 勝負手 + 逃生觸發線）

嚴格遵守：零投顧法禁語（無買進/賣出/目標價/停損價）、零 LaTeX 語法、100% 確定性可測。
"""
from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path
from typing import Any

from . import snapshot_provenance as prov
from .portfolio import PRIVATE

CATALYST_FILE = PRIVATE / "data" / "catalysts.json"
GLOBAL_DRIVERS_FILE = PRIVATE / "data" / "global_drivers.json"


# ── 一、全球總經與產業結構驅動圖譜（Global Macro-to-Stock Graph）─────────────

GLOBAL_DRIVERS: dict[str, dict[str, Any]] = {
    "tsmc_cowos_capex": {
        "id": "tsmc_cowos_capex",
        "label": "台積電先進製程（N2/A16）與 CoWoS 外溢週期",
        "category": "半導體與先進封裝",
        "current_state": "2027 CoWoS 需求估 216.5 萬片；OSAT 準 CoWoS 外溢暴增 5.5 倍至 46.6 萬片",
        "leading_signal": "2027/1/14 台積電法說 CapEx 指引（市場錨定 $80–90B）與混合晶圓 ASP 漲幅",
        "transmission_mechanism": "台積電上修資本支出與先進封裝滿載，直接推升廠務無塵室、測試介面與日月光/力成外溢訂單",
        "falsification_trigger": "台積電年度 CapEx 指引低於 $75B 或兩家以上北美 CSP 下修資本支出逾 10%",
        "tailwind_codes": {"2330", "3711", "6239", "2404", "3264", "2449", "6515", "6510", "3131", "3583", "6187"},
        "headwind_codes": set(),
        "tailwind_models": {"moat_heavy_capex", "custom_equipment"},
        "headwind_models": set(),
    },
    "hyperscaler_ai_capex": {
        "id": "hyperscaler_ai_capex",
        "label": "北美六大雲端巨頭 AI 資本支出與規格升級",
        "category": "AI 基礎設施",
        "current_state": "2027E 六大 CSP CapEx 達 $1.2T (+32% YoY，絕對增量近 $3,000 億)，但 2028E 增速驟降至 +5%",
        "leading_signal": "MSFT/GOOGL/AMZN/META 季報 FCF 變化、Azure/Cloud AI 變現增速與 Vera Rubin 放量斜率",
        "transmission_mechanism": "單櫃由氣冷轉全液冷、CCL 由 M7 升級至 M8/M9、800G 轉 1.6T，拉升單機含金量與毛利結構",
        "falsification_trigger": "雲端巨頭自由現金流持續惡化迫使砍單，或 AI 變現增速在 3Q27 仍無法超越 CapEx 增速",
        "tailwind_codes": {"2383", "6274", "3017", "2059", "3044", "2382", "6669", "2317", "2368", "3324", "3037", "3189"},
        "headwind_codes": set(),
        "tailwind_models": {"spec_upgrade_mfg"},
        "headwind_models": set(),
    },
    "hbm4_memory_supercycle": {
        "id": "hbm4_memory_supercycle",
        "label": "HBM4 / HBM4E 記憶體超級週期與排擠效應",
        "category": "記憶體供應鏈",
        "current_state": "全球記憶體庫存跌破 10 天歷史低點，美光/海力士 OPM 破 79–83%，2027 年 32% DRAM 產能轉做 HBM",
        "leading_signal": "三星/海力士/美光 HBM4 合約報價斜率、良率與消費性 DRAM 供給排擠幅度",
        "transmission_mechanism": "高階記憶體定價權全面轉向賣方，受惠記憶體製造/封測/TSV；但排擠手機與 PC 記憶體增加終端 BOM 成本",
        "falsification_trigger": "記憶體庫存天數反彈超過 25 天或三大原廠同步宣布大幅調降合約價",
        "tailwind_codes": {"6239", "2408", "8299", "3260", "2344", "2337"},
        "headwind_codes": {"2357", "2353", "2324"},
        "tailwind_models": set(),
        "headwind_models": set(),
    },
    "cpo_silicon_photonics": {
        "id": "cpo_silicon_photonics",
        "label": "矽光子（Silicon Photonics）與 CPO 光互連商業化",
        "category": "高速光通訊",
        "current_state": "2027 年 400G+ 模組 +43%（1.6T 佔比 15%→38%），NPO/CPO 出貨量估暴增 7 倍至 320 萬個",
        "leading_signal": "輝達 Spectrum-X Photonics / 博通 Bailly CPO 出貨進度、EML/FAU 良率與 InP 基板供給",
        "transmission_mechanism": "百萬 GPU 叢集突破銅線功耗牆，驅動光晶片、DSP、mSAP PCB 與微光學自動對位（FAU）結構升級",
        "falsification_trigger": "InP 基板嚴重斷鏈導致量產遞延超過兩季，或主要 CSP 延後導入 CPO 改回可插拔方案",
        "tailwind_codes": {"3081", "2455", "4991", "6526", "4958", "3008", "3406", "3037", "2313", "3363", "4979"},
        "headwind_codes": set(),
        "tailwind_models": set(),
        "headwind_models": set(),
    },
    "megawatt_wall_power": {
        "id": "megawatt_wall_power",
        "label": "美國 AI 電力「兆瓦高牆」與電網設備長交期",
        "category": "電力與基礎建設",
        "current_state": "PJM 容量電價兩年飆漲 11.5 倍、大型變壓器平均交期 144 週、逾 2,200 GW 案件排隊併網",
        "leading_signal": "美國公用事業資本支出、PJM 容量拍賣價格、變壓器外銷北美營收佔比與在手合約負債",
        "transmission_mechanism": "算力瓶頸由矽片移轉至變電站與鋼鐵，重電變壓器與無塵室機電廠掌握 3–5 年高能見度長約定價權",
        "falsification_trigger": "美國州級資料中心禁建法案大舉凍結建案，或北美變壓器交期大幅縮短至 60 週以下",
        "tailwind_codes": {"1519", "1513", "1514", "1503", "2404", "6196", "5536", "2308"},
        "headwind_codes": set(),
        "tailwind_models": {"custom_equipment"},
        "headwind_models": set(),
    },
    "starlink_v3_space": {
        "id": "starlink_v3_space",
        "label": "低軌衛星 Starlink V3 升規與太空運算（SpaceX AI1）",
        "category": "太空與衛星通訊",
        "current_state": "SpaceX 為唯一 2028E CapEx 加速 (+62%) 巨頭；Starlink V3 搭 6×400G 光鏈路，Kuiper 2027 逾 30 次發射",
        "leading_signal": "Starlink 用戶與企業營收增速、Starship/V3 單季發射頻率、衛星板 PCB 層數與 M7→M8 材料轉換",
        "transmission_mechanism": "單星傳輸頻寬躍升至 1 Tbps，帶動高階 HDI 衛星板、微波元件、地面接收設備與雷射光互連長週期成長",
        "falsification_trigger": "Starship 發射進度連續失利導致 V3 部署遞延逾半年，或地面終端拉貨連兩季季減",
        "tailwind_codes": {"3491", "2313", "6285", "2383", "7717", "2368", "3105"},
        "headwind_codes": set(),
        "tailwind_models": set(),
        "headwind_models": set(),
    },
    "physical_ai_robotics": {
        "id": "physical_ai_robotics",
        "label": "Physical AI 人形機器人部署與美中雙向管制重組",
        "category": "自動化與機器人",
        "current_state": "2027 年由演示邁向工廠部署（Optimus 4 月換 AI5、年底外部交付）；美中雙向出口管制重塑非紅供應鏈",
        "leading_signal": "Optimus / Digit 5 / IRON 實際量產交付台數、工業自動化 B/B Ratio 與非紅精密元件認證進度",
        "transmission_mechanism": "精密傳動、感測器、機器視覺與工業電腦迎來新應用週期，台灣非紅供應鏈具地緣替代溢價",
        "falsification_trigger": "頭部機器人廠商業化量產時程全面推遲至 2029 年以後，或製造業 B/B Ratio 跌破 0.9",
        "tailwind_codes": {"1590", "2464", "2395", "3023", "2049", "4540", "6245"},
        "headwind_codes": set(),
        "tailwind_models": set(),
        "headwind_models": set(),
    },
    "fed_rates_higher_for_longer": {
        "id": "fed_rates_higher_for_longer",
        "label": "黏著性通膨與高利率尾險（Fed 4.5–5.0%）",
        "category": "全球總經與利率",
        "current_state": "美國核心通膨黏在 ~3%、10 年期美債殖利率恐維持 5% 上方，壓縮長久期高本益比資產估值",
        "leading_signal": "美國核心 PCE、4 月 CPI 油價基期效應、10 年期美債殖利率是否突破 5.2% 與高收益債信用利差",
        "transmission_mechanism": "高利率墊高 WACC 並壓縮終值比重 >65% 之高估值股本益比；同時支撐銀行淨利差與低負債現金牛相對表現",
        "falsification_trigger": "美國核心通膨順利跌破 2.5% 且 10 年期殖利率回落至 4.2% 以下",
        "tailwind_codes": {"2881", "2882", "2891", "2886"},
        "headwind_codes": {"3529", "3661", "3443"},
        "tailwind_models": {"financial_capital"},
        "headwind_models": {"asset_light_design_retail", "construction_project"},
    },
    "asml_wfe_semicap_cycle": {
        "id": "asml_wfe_semicap_cycle",
        "label": "歐日美先進半導體設備超級週期（ASML EUV / TEL / Advantest）",
        "category": "歐洲與日本半導體設備",
        "current_state": "ASML 2026 全年銷售估 €440–450 億（+36% YoY）、訂單能見度延伸至 2028–2030，2027 EUV/DUV 產能 +30% 且啟動提價；日本 TEL 估 2027 WFE 市場年增 30%",
        "leading_signal": "ASML 季度 EUV Net Bookings、東京威力科創（TEL）與愛德萬測試（Advantest）訂單出貨比及 2027 WFE 財測",
        "transmission_mechanism": "歐日設備龍頭擴產與漲價直接拉動台灣 EUV 光罩盒、廠務潔淨室、先進封裝濕製程與測試介面鏈",
        "falsification_trigger": "ASML 單季 EUV 新增訂單連兩季腰斬，或台積電／三星／海力士下修 2027 WFE 資本支出逾 15%",
        "tailwind_codes": {"3680", "6196", "3413", "3131", "3583", "6187", "2404", "6139", "1560", "8028", "6223", "6515"},
        "headwind_codes": set(),
        "tailwind_models": {"custom_equipment"},
        "headwind_models": set(),
    },
    "jp_kr_mlcc_capacity_wall": {
        "id": "jp_kr_mlcc_capacity_wall",
        "label": "日韓高階 MLCC 產能牆與台廠常規轉單（村田 / 三星電機 / 太陽誘電）",
        "category": "日本與韓國被動元件",
        "current_state": "Vera Rubin 單板 MLCC 用量自 6,500 顆倍增至 12,000 顆（特規單價 10 倍），日韓三雄 2027 滿載（BB Ratio 1.31）且擴產設備交期逾 1 年，常規車規與消費定價權移向台廠",
        "leading_signal": "村田製作所（6981.T）與三星電機月度 BB Ratio、高容 AI 特規交期及台廠中高容報價調漲幅度",
        "transmission_mechanism": "日韓大廠產能全面傾斜 AI 特規品，迫使中階車規／工控／消費 MLCC 客戶轉單台灣並改善台廠毛利結構",
        "falsification_trigger": "村田 BB Ratio 跌破 1.0 且 AI 伺服器出貨增速驟降至 10% 以下導致產能回流常規品",
        "tailwind_codes": {"2327", "2492", "6173", "3026", "6127", "2428"},
        "headwind_codes": set(),
        "tailwind_models": set(),
        "headwind_models": set(),
    },
    "apple_edge_ai_vs_bom_squeeze": {
        "id": "apple_edge_ai_vs_bom_squeeze",
        "label": "Apple 2nm 新機／摺疊機備貨 vs 手機記憶體 BOM 擠壓",
        "category": "全球消費電子與邊緣 AI",
        "current_state": "Apple 2027 春季三機（A20 2nm）與摺疊機提前備貨撐起 Q1 淡季不淡；但記憶體佔手機 BOM 由 10% 飆升至 30–40%，嚴重壓縮中低階非蘋手機與 PC 品牌毛利",
        "leading_signal": "Apple 季度大中華出貨與摺疊機良率、行動 DRAM 合約價漲幅、非蘋品牌廠單季毛利率變動",
        "transmission_mechanism": "高階光學、軸承與 2nm 代工享受單機價值量提升；低價消費組裝與非蘋品牌則面臨成本轉嫁困難與量縮雙殺",
        "falsification_trigger": "iPhone 新機終端銷售低於備貨 15% 以上，或行動 DRAM 漲勢反轉解除中低階 BOM 壓力",
        "tailwind_codes": {"2330", "2317", "3008", "3406", "3376", "4938", "3017", "4958"},
        "headwind_codes": {"2357", "2353", "2324"},
        "tailwind_models": set(),
        "headwind_models": set(),
    },
    "global_shipping_overcapacity": {
        "id": "global_shipping_overcapacity",
        "label": "全球貨櫃紅海復航與新船過剩 vs AI 航空貨運急單（Maersk）",
        "category": "歐洲與全球航運物流",
        "current_state": "Maersk 預警紅海／蘇伊士航線逐步恢復＋新船運力淨增約 5%＋拆船延後，壓抑 2026–2027 貨櫃運價；反觀 AI 伺服器跨洲急單支撐航空貨運高檔至 2027 上半年",
        "leading_signal": "Maersk 季度 EBIT 指引、SCFI 運價指數、紅海通行船隻數與台灣赴美航空貨運運價",
        "transmission_mechanism": "航程縮短釋放有效運力使貨櫃航商毛利回歸均值；高單價 AI 機櫃趕交期改走空運推升航空貨運與承攬商利差",
        "falsification_trigger": "中東地緣衝突再度封鎖蘇伊士運河，或全球貨櫃聯盟大幅減班縮艙使 SCFI 連續反彈逾 30%",
        "tailwind_codes": {"2618", "2610", "5609", "2636"},
        "headwind_codes": {"2603", "2609", "2615"},
        "tailwind_models": set(),
        "headwind_models": set(),
    },
}


# ── 二、預設 2027 全球與產業關鍵催化劑種子行事曆 ─────────────────────────────

SEED_CATALYSTS: list[dict[str, Any]] = [
    {
        "id": "seed_20270114_tsmc",
        "date": "2027-01-14",
        "title": "台積電 4Q26 法說會（2027 CapEx / A16 / BIS 攤牌）",
        "scope": "driver:tsmc_cowos_capex",
        "codes": ["2330", "2404", "3711", "6239", "3264"],
        "verify_metric": "2027 CapEx 是否守住 $80–90B、混合晶圓 ASP 漲幅與 BIS 財務影響",
        "source": "JPMorgan / Goldman Sachs (2026/12/11)",
    },
    {
        "id": "seed_20270128_csp_earnings",
        "date": "2027-01-28",
        "title": "北美四大雲端巨頭（MSFT/META/GOOGL/AMZN）財報週",
        "scope": "driver:hyperscaler_ai_capex",
        "codes": ["2383", "6274", "3017", "2059", "3044", "2382", "6669", "2330"],
        "verify_metric": "2027 合計 CapEx 是否守住 $1.2T 共識與 FCF 惡化幅度",
        "source": "Morningstar / TIKR (2026/12)",
    },
    {
        # 聯準會公布的 2027 年 3 月會議為 16–17 日，決議在第二天公布
        "id": "seed_20270317_fed_fomc",
        "date": "2027-03-17",
        "title": "聯準會 Q1 利率決策會議（檢驗 4.5–4.75% 利率頂點）",
        "scope": "driver:fed_rates_higher_for_longer",
        "codes": ["3529", "2881", "2882", "2330"],
        "verify_metric": "點陣圖是否上修終端利率至 5% 與 10Y 美債殖利率反應",
        "source": "J.P. Morgan Global Research (2026/12/07)",
    },
    {
        "id": "seed_20270415_us_cpi_photonics",
        "date": "2027-04-15",
        "title": "4 月美國 CPI 關鍵轉折＋首屆台灣矽光子技術應用展＋Optimus AI5 導入",
        "scope": "driver:cpo_silicon_photonics",
        "codes": ["3081", "2455", "4991", "6526", "4958", "3008", "3406", "1590", "2464"],
        "verify_metric": "油價高基期是否壓低美國 CPI；CPO 晶圓級光學測試與 FAU 落地進度",
        "source": "玉山投顧 / 捷克台灣商會 / 摩根士丹利 (2026/12)",
    },
    {
        "id": "seed_20270715_q3_golden_cross",
        "date": "2027-07-15",
        "title": "3Q27 AI 變現黃金交叉檢驗＋2H27 FOPLP / HBM4E 量產窗口",
        "scope": "driver:hbm4_memory_supercycle",
        "codes": ["6239", "3711", "2395", "6245", "3491", "2313", "6285"],
        "verify_metric": "AI 企業端變現增速是否正式超越 CSP CapEx 增速；力成 PiFO 切入 AMD",
        "source": "凱基投顧 / DIGITIMES / KB 證券 (2026/11–12)",
    },
]


# ── 三、本機催化劑與管理層誠信度帳本（Catalyst & Credibility Ledger）────────

def _read_json_object(path: Path, *, for_write: bool) -> dict[str, Any]:
    """讀本機 JSON 物件。檔案存在但讀不出來時：唯讀情境當作沒有資料，寫入情境直接報錯，避免把損毀檔蓋掉。"""
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            raise ValueError("最外層不是 JSON 物件")
        return data
    except (OSError, ValueError) as exc:
        if for_write:
            raise ValueError(f"{path.name} 無法讀取（{exc}），拒絕覆寫；請先修復或移開該檔") from exc
        return {}


def _load_ledger(path: Path = CATALYST_FILE, *, for_write: bool = False) -> dict[str, Any]:
    data = _read_json_object(path, for_write=for_write)
    for key in ("catalysts", "guidance_checks"):
        if not isinstance(data.get(key), list):
            if for_write and data.get(key) is not None:
                raise ValueError(f"{path.name} 的 {key} 不是清單，拒絕覆寫")
            data[key] = []
    return data


def _save_ledger(data: dict[str, Any], path: Path = CATALYST_FILE) -> None:
    prov.atomic_write_json(path, data)


def add_catalyst(
    *,
    date: str,
    title: str,
    codes: list[str],
    verify_metric: str,
    source: str = "manual",
    path: Path = CATALYST_FILE,
) -> dict[str, Any]:
    """寫入一筆個股或產業前瞻催化劑至本機帳本。"""
    ledger = _load_ledger(path, for_write=True)
    entry = {
        "id": f"cat_{date.replace('-', '')}_{len(ledger['catalysts']) + 1}",
        "date": date,
        "title": title.strip(),
        "codes": [str(c).strip() for c in codes if str(c).strip()],
        "verify_metric": verify_metric.strip(),
        "source": source.strip(),
        "created_at": dt.date.today().isoformat(),
    }
    ledger["catalysts"].append(entry)
    _save_ledger(ledger, path)
    return entry


def record_guidance_check(
    *,
    code: str,
    period: str,
    metric: str,
    guided: str,
    actual: str,
    verdict: str,
    note: str = "",
    path: Path = CATALYST_FILE,
) -> dict[str, Any]:
    """記錄一筆管理層法說承諾 vs 實際財報兌現結果（beat / meet / miss）。"""
    v_norm = verdict.strip().lower()
    if v_norm not in ("beat", "meet", "miss"):
        raise ValueError("verdict 必須為 'beat'、'meet' 或 'miss'")
    ledger = _load_ledger(path, for_write=True)
    entry = {
        "code": str(code).strip(),
        "period": period.strip(),
        "metric": metric.strip(),
        "guided": guided.strip(),
        "actual": actual.strip(),
        "verdict": v_norm,
        "note": note.strip(),
        "recorded_at": dt.date.today().isoformat(),
    }
    ledger["guidance_checks"].append(entry)
    _save_ledger(ledger, path)
    return entry


def get_upcoming_catalysts(
    code: str | None = None,
    *,
    driver_ids: list[str] | None = None,
    today: dt.date | None = None,
    horizon_days: int = 120,
    path: Path = CATALYST_FILE,
) -> list[dict[str, Any]]:
    """取得未來 horizon_days 天內與個股或相關全球驅動因子有關的催化劑清單。"""
    ref_day = today or dt.date.today()
    end_day = ref_day + dt.timedelta(days=horizon_days)
    ledger = _load_ledger(path)
    combined = list(SEED_CATALYSTS) + list(ledger.get("catalysts") or [])
    drv_scopes = {f"driver:{d}" for d in (driver_ids or [])}

    hits: list[dict[str, Any]] = []
    for item in combined:
        try:
            ev_day = dt.date.fromisoformat(str(item.get("date", ""))[:10])
        except ValueError:
            continue
        if not (ref_day <= ev_day <= end_day):
            continue
        item_codes = set(str(x) for x in (item.get("codes") or []))
        scope = str(item.get("scope") or "")
        if code is None or code in item_codes or (scope and scope in drv_scopes):
            rec = dict(item)
            rec["days_away"] = (ev_day - ref_day).days
            hits.append(rec)
    hits.sort(key=lambda x: (x["date"], x.get("title", "")))
    return hits


def get_management_credibility(code: str, *, path: Path = CATALYST_FILE) -> dict[str, Any]:
    """計算個股管理層歷史法說承諾兌現率（Management Track Record）。"""
    ledger = _load_ledger(path)
    rows = [r for r in (ledger.get("guidance_checks") or []) if str(r.get("code")) == str(code)]
    if not rows:
        return {
            "code": str(code),
            "sample_count": 0,
            "hit_rate_pct": None,
            "beats": 0,
            "meets": 0,
            "misses": 0,
            "label": "尚未建立法說承諾兌現紀錄（建議於法說後透過 record_guidance_check 累積）",
            "records": [],
        }
    beats = sum(1 for r in rows if r.get("verdict") == "beat")
    meets = sum(1 for r in rows if r.get("verdict") == "meet")
    misses = sum(1 for r in rows if r.get("verdict") == "miss")
    hit_rate = round((beats + meets) / len(rows) * 100, 1)
    if hit_rate >= 80:
        label = f"高誠信執行紀錄（兌現率 {hit_rate}%，{beats} 次超標 / {meets} 次達標 / {misses} 次落後）"
    elif hit_rate >= 50:
        label = f"中性執行紀錄（兌現率 {hit_rate}%，{beats} 次超標 / {meets} 次達標 / {misses} 次落後）"
    else:
        label = f"偏樂觀畫餅警戒（兌現率僅 {hit_rate}%，近 {len(rows)} 次有 {misses} 次未達指引）"
    return {
        "code": str(code),
        "sample_count": len(rows),
        "hit_rate_pct": hit_rate,
        "beats": beats,
        "meets": meets,
        "misses": misses,
        "label": label,
        "records": rows[-5:],
    }


# ── 三之二、全球驅動活體設定載入與更新（支援 JSON 覆寫免改碼）────────────────

DEFAULT_DRIVER_AS_OF = "2026-12-20"
DEFAULT_DRIVER_EXPIRES_AT = "2027-03-31"
_CYCLICAL_INDUSTRIES = {"航運業", "鋼鐵工業", "塑膠工業", "水泥工業", "造紙工業", "玻璃陶瓷", "橡膠工業"}
from .ontology import CYCLICAL_CODES_MAP as _ONTOLOGY_CYCLICAL_MAP
_CYCLICAL_CODES = set(_ONTOLOGY_CYCLICAL_MAP.keys()) | {"3481", "2409", "2002", "1301", "1303", "1326", "6505"}


# 公開募集之國內轉換公司債面額限為新臺幣十萬元或其倍數（發行人募集與發行有價證券處理準則第 30 條）；
# 「一張」可轉債是一張債券，不是 1,000 股。普通股一張才是 1,000 股。
CB_FACE_VALUE_TWD = 100_000.0
SHARES_PER_LOT = 1_000.0

_FUNDRAISING_PATTERNS: list[tuple[str, str, tuple[str, ...]]] = [
    ("cb_issue", "可轉債（CB）", ("可轉債", "轉換公司債", "國內無擔保轉換", "國內有擔保轉換", "海外可轉債")),
    ("private_placement", "私募籌資", ("私募普通股", "私募特別股", "私募轉換公司債", "辦理私募", "私募")),
    ("rights_issue", "現金增資", ("現金增資", "現增發行新股", "辦理現增", "現增")),
    ("overseas_offering", "海外存託憑證（GDR）", ("海外存託憑證", "gdr")),
]
# ECB 同時是歐洲央行的縮寫，必須與發行或募集連用才算海外可轉債
_ECB_BOND_RE = re.compile(r"(?:發行|募集|海外|私募)[^。；;\n]{0,16}\becb\b|\becb\b[^。；;\n]{0,16}(?:發行|募集|轉換價|每張)")
# 已經取消的籌資案
_FUNDRAISING_CANCEL_RE = re.compile(
    r"不(?:再|予)?(?:繼續)?(?:辦理|發行|募集)|未(?:繼續)?(?:辦理|發行)|取消|撤銷|撤回|終止(?:辦理|發行|募集)|停止(?:辦理|發行)"
)
# 既有債券到期還本、贖回或下櫃，不增加股數（新發行公告也會寫到還本與贖回條款，所以要排除有發行字樣的句子）
_BOND_RETIRE_RE = re.compile(r"到期(?:還本|償還|兌付)|還本付息|贖回|買回|賣回|收回|註銷|下櫃|下市|終止(?:上櫃|上市|櫃檯買賣)")
_NEW_ISSUE_RE = re.compile(r"(?:決議|擬|預計|通過|辦理|申報)[^，,]{0,10}(?:發行|募集)|發行總額|總面額|募集")


def _is_void_clause(clause: str, follow: str) -> bool:
    if _FUNDRAISING_CANCEL_RE.search(clause) or _FUNDRAISING_CANCEL_RE.search(follow):
        return True
    if _NEW_ISSUE_RE.search(clause):
        return False
    return bool(_BOND_RETIRE_RE.search(clause) or ("發行" not in clause and _BOND_RETIRE_RE.search(follow)))


_AMOUNT_UNITS = {"億元": 1e8, "億": 1e8, "百萬元": 1e6, "萬元": 1e4, "萬": 1e4, "仟元": 1e3, "千元": 1e3, "元": 1.0}
_SHARE_UNITS = {"萬股": 1e4, "仟股": 1e3, "千股": 1e3, "股": 1.0}
_NUM = r"([\d,]+(?:\.\d+)?)"
_CCY = r"(?:新台幣|新臺幣|NT\$|\$)?"
_FOREIGN_CCY = r"(?!\s*(?:美元|美金|美圓|歐元|日圓|日元|港幣|人民幣))"


def _num(raw: str) -> float | None:
    try:
        return float(raw.replace(",", ""))
    except ValueError:
        return None


def _match_fundraising_type(low: str) -> tuple[str | None, str | None, bool]:
    """回傳（類型、名稱、是否只剩已取消／還本等不增加股數的敘述）。"""
    voided = False
    for tid, lbl, kws in _FUNDRAISING_PATTERNS:
        for sentence in re.split(r"[。；;\n]", low):
            clauses = re.split(r"[，,]", sentence)
            for i, clause in enumerate(clauses):
                hit = any(k in clause for k in kws) or (tid == "cb_issue" and bool(_ECB_BOND_RE.search(clause)))
                if not hit:
                    continue
                follow = clauses[i + 1] if i + 1 < len(clauses) else ""
                follow_is_other = any(k in follow for _, _, ks in _FUNDRAISING_PATTERNS for k in ks)
                if _is_void_clause(clause, "" if follow_is_other else follow):
                    voided = True
                    continue
                return tid, lbl, False
    return None, None, voided


def parse_fundraising_announcement(
    text: str,
    *,
    outstanding_shares: float | None = None,
    share_capital_k: float | None = None,
) -> dict[str, Any]:
    """確定性解析可轉債（CB）／現金增資／私募／GDR 公告，估算轉換或增資後潛在稀釋率。

    可轉債：新股數 = 發行總面額 ÷ 轉換價；公告只寫張數時，國內公開募集以每張面額 10 萬元換算總面額。
    現金增資／私募普通股：新股數 = 公告股數（一張 1,000 股），或 募集金額 ÷ 每股價格。
    稀釋率 = 新股數 ÷（原股數 + 新股數）。
    """
    raw = str(text or "").strip()
    low = raw.lower()
    ftype, flabel, voided = _match_fundraising_type(low)
    if not ftype:
        out: dict[str, Any] = {"matched": False, "fundraising_type": None, "label": None}
        if voided:
            out["excluded_reason"] = "公告內容為取消、到期還本、贖回或註銷，不增加股數"
        return out
    is_cb = ftype == "cb_issue"
    is_overseas = any(k in low for k in ("海外", "ecb", "gdr"))
    is_private = "私募" in raw

    # 1. 每張／每股面額先取出，再從原文移除，避免被當成發行總額
    face_value: float | None = None
    m_face = re.search(r"每張[^\d。；;，,]{0,16}" + _NUM + r"\s*(萬元|仟元|千元|元)", raw)
    if m_face:
        fv = _num(m_face.group(1))
        face_value = fv * _AMOUNT_UNITS[m_face.group(2)] if fv else None
    elif re.search(r"每張[^\d。；;，,]{0,16}(?:壹拾萬|十萬|拾萬)元", raw):
        face_value = CB_FACE_VALUE_TWD
    body = re.sub(r"每[張股][^\d。；;，,]{0,16}面(?:額|值)?[^\d。；;，,]{0,10}[\d,]+(?:\.\d+)?\s*(?:萬元|仟元|千元|元)", " ", raw)
    body = re.sub(r"(?<!總)(?:票面金額|面額|面值)[^\d。；;，,]{0,10}[\d,]+(?:\.\d+)?\s*(?:萬元|仟元|千元|元)", " ", body)

    # 2. 發行總額（元）；「發行價格 45 元」是單價不是總額，外幣金額不換算
    issue_amount_twd: float | None = None
    foreign_currency = False
    unit_alt = "億元|億|百萬元|萬元|萬|仟元|千元|元"
    kw_alt = "發行總額|總面額|募集總金額|總金額|總額|上限|預計發行|發行|募資"
    m_amt = re.search(rf"(?:{kw_alt})[^\d價]{{0,12}}{_CCY}\s*{_NUM}\s*({unit_alt})(?!股|張){_FOREIGN_CCY}", body)
    if not m_amt:
        m_amt = re.search(rf"{_NUM}\s*(億元|億|百萬元|萬元)(?!股|張){_FOREIGN_CCY}", body)
    if m_amt:
        val = _num(m_amt.group(1))
        lead = body[max(0, m_amt.start(1) - 6):m_amt.start(1)]
        if re.search(r"美元|美金|USD|US\$|歐元|日圓|日元", lead, re.I):
            foreign_currency = True
        elif val:
            issue_amount_twd = round(val * _AMOUNT_UNITS[m_amt.group(2)], 2)
    if issue_amount_twd is None and re.search(r"美元|美金|USD|US\$|歐元|日圓|日元", raw, re.I):
        foreign_currency = True

    # 3. 每股價格（元）。可轉債只認轉換價；「發行價格」是每張債券的價格
    conv_price: float | None = None
    px_kw = r"轉換價(?:格)?" if is_cb else r"(?:發行價(?:格)?|認購價(?:格)?|私募價(?:格)?|暫定價(?:格)?|每股價格)"
    m_px = re.search(px_kw + r"[^\d]{0,14}" + _CCY + r"\s*" + _NUM + r"\s*元", body)
    if m_px:
        px = _num(m_px.group(1))
        if px and px > 0:
            conv_price = px

    # 4. 數量
    direct_new_shares: float | None = None
    bond_count: float | None = None
    if is_cb:
        m_bond = re.search(r"(?:發行|私募|總計|上限|共計?)[^\d。；;]{0,30}" + _NUM + r"\s*張", body)
        if m_bond:
            bond_count = _num(m_bond.group(1))
        m_sh = re.search(r"(?:可轉換|轉換(?:為|成)|換發)[^\d。；;]{0,16}" + _NUM + r"\s*(萬股|仟股|千股|股)", body)
        if m_sh:
            q = _num(m_sh.group(1))
            direct_new_shares = q * _SHARE_UNITS[m_sh.group(2)] if q else None
    else:
        m_sh = re.search(r"(?:發行|增資|私募|總計|上限)[^\d價]{0,12}" + _NUM + r"\s*(萬股|仟股|千股|張|股)", body)
        if m_sh:
            q = _num(m_sh.group(1))
            mult = SHARES_PER_LOT if m_sh.group(2) == "張" else _SHARE_UNITS[m_sh.group(2)]
            direct_new_shares = round(q * mult, 2) if q else None

    # 5. 新股數
    assumptions: list[str] = []
    par_total: float | None = None
    if is_cb:
        par_total = issue_amount_twd
        if bond_count and not is_overseas:
            face = face_value or (None if is_private else CB_FACE_VALUE_TWD)
            if face:
                by_bonds = bond_count * face
                if face_value is None:
                    assumptions.append("公告未寫每張面額，以國內可轉債法定最低面額 10 萬元計")
                if par_total is not None and abs(par_total - by_bonds) / by_bonds > 0.05:
                    assumptions.append(f"張數換算總面額 {by_bonds:,.0f} 元與公告總額 {par_total:,.0f} 元不符，採公告總額")
                elif par_total is None:
                    par_total = by_bonds
    est_new_shares = direct_new_shares
    if est_new_shares is None and conv_price:
        gross = par_total if is_cb else issue_amount_twd
        if gross:
            est_new_shares = round(gross / conv_price, 2)

    base_shares: float | None = None
    if outstanding_shares and outstanding_shares > 0:
        base_shares = float(outstanding_shares)
    elif share_capital_k and share_capital_k > 0:
        base_shares = float(share_capital_k) * 100.0
        assumptions.append("原股數以股本 ÷ 每股面額 10 元估算")
    dilution_pct: float | None = None
    expansion_pct: float | None = None
    if est_new_shares and base_shares:
        dilution_pct = round(est_new_shares / (base_shares + est_new_shares) * 100.0, 2)
        expansion_pct = round(est_new_shares / base_shares * 100.0, 2)

    missing_fields: list[str] = []
    if est_new_shares is None:
        if is_cb:
            if par_total is None:
                missing_fields.append("發行總額（新台幣）" if foreign_currency else "發行總額")
            if conv_price is None:
                missing_fields.append("轉換價")
        else:
            if issue_amount_twd is None:
                missing_fields.append("發行總額（新台幣）" if foreign_currency else "發行總額")
            if conv_price is None:
                missing_fields.append("每股發行價／發行股數")
    if base_shares is None:
        missing_fields.append("流通股數基準")

    return {
        "matched": True,
        "fundraising_type": ftype,
        "label": flabel,
        "issue_amount_twd": issue_amount_twd if not is_cb else par_total,
        "bond_count": bond_count,
        "conversion_or_issue_price": conv_price,
        "estimated_new_shares": est_new_shares,
        "estimated_dilution_pct": dilution_pct,
        "pre_money_expansion_pct": expansion_pct,
        "assumptions": assumptions,
        "missing_fields": missing_fields,
    }


def _stock_dividend_events(store: Any, code: str, after_q: str, upto_q: str) -> list[str]:
    """兩個季底之間有配發股票股利的除權日（來自除權息預告；查不到不代表沒有）。"""
    ends = {"1": "03-31", "2": "06-30", "3": "09-30", "4": "12-31"}
    try:
        lo, hi = f"{after_q[:4]}-{ends[after_q[5]]}", f"{upto_q[:4]}-{ends[upto_q[5]]}"
        rows = store.db.execute(
            "SELECT event_date, extra FROM corporate_events WHERE code=? AND event_type='ex_dividend' AND event_date > ? AND event_date <= ?",
            (code, lo, hi),
        ).fetchall()
    except Exception:
        return []
    hits: list[str] = []
    for ev_date, extra in rows:
        try:
            ratio = prov.finite((json.loads(extra or "{}") or {}).get("stock_dividend"))
        except (ValueError, AttributeError):
            ratio = None
        if ratio and ratio > 0:
            hits.append(str(ev_date))
    return sorted(hits)


def detect_equity_dilution(
    store: Any,
    code: str,
    *,
    catalyst_path: Path = CATALYST_FILE,
    today: dt.date | None = None,
) -> dict[str, Any]:
    """多層次股權稀釋與大股東籌碼壓力偵測：
    1) 已發生股本膨脹（fin_market.share_capital YoY）
    2) 未轉換 CB／大額長期舉債指紋（fin_market.non_current_liab YoY 與淨值比）
    3) CB／現增／私募前置公告解析（corporate_events + catalysts.json）
    4) 內部人真實賣壓申報轉讓（排除贈與／信託）與高董監設質（insider_pledge）。
    """
    c = str(code).strip()
    ref_day = today or dt.date.today()
    out: dict[str, Any] = {
        "code": c,
        "latest_quarter": None,
        "prev_quarter": None,
        "share_capital_yoy_pct": None,
        "share_capital_change_cause": None,
        "outstanding_shares": None,
        "dilution_warning": False,
        "severity": "none",
        "summary": "近一年股本無顯著稀釋與異常籌碼壓力",
        "overhang_flags": [],
        "overhang_warnings": [],
        "cb_debt_surge": None,
        "pre_dilution_events": [],
        "insider_transfer_sell": None,
        "insider_pledge": None,
    }
    if store is None or not hasattr(store, "db"):
        return out

    latest_cap_k: float | None = None
    outstanding_shares: float | None = None
    sector_type = ""
    try:
        rows = store.db.execute(
            """SELECT date, share_capital, non_current_liab, equity_parent, nav_per_share, sector_type
               FROM fin_market WHERE code=? ORDER BY date DESC LIMIT 8""",
            (c,),
        ).fetchall()
    except Exception:
        rows = []

    if rows:
        latest_q = str(rows[0][0])
        out["latest_quarter"] = latest_q
        latest_cap_k = float(rows[0][1]) if rows[0][1] is not None and float(rows[0][1]) > 0 else None
        latest_ncl = float(rows[0][2]) if rows[0][2] is not None else None
        latest_eq = float(rows[0][3]) if rows[0][3] is not None else None
        latest_nav = float(rows[0][4]) if rows[0][4] is not None else None
        sector_type = str(rows[0][5] or "").lower()

        # 優先以 歸屬母公司淨值(千元) / 每股淨值(元) * 1000 反推真實流通股數，不受面額 10 元限制
        if latest_eq and latest_nav and latest_eq > 0 and latest_nav > 0:
            outstanding_shares = round((latest_eq / latest_nav) * 1000.0, 0)
        elif latest_cap_k:
            outstanding_shares = round(latest_cap_k * 100.0, 0)
        out["outstanding_shares"] = outstanding_shares

        if len(latest_q) == 6 and latest_q[4] == "Q":
            target_prev = f"{int(latest_q[:4]) - 1}{latest_q[4:]}"
            row_map = {str(r[0]): r for r in rows}
            prev_row = row_map.get(target_prev)

            # Layer A: 已發生股本膨脹
            if latest_cap_k and prev_row and prev_row[1] and float(prev_row[1]) > 0:
                prev_cap = float(prev_row[1])
                yoy = round((latest_cap_k - prev_cap) / prev_cap * 100.0, 2)
                out["prev_quarter"] = target_prev
                out["share_capital_yoy_pct"] = yoy
                if yoy >= 8.0:
                    # 股本增加不等於稀釋：股票股利讓每位股東等比例增加，現金增資與 CB 轉股才會攤薄
                    sd_dates = _stock_dividend_events(store, c, target_prev, latest_q)
                    out["share_capital_change_cause"] = "stock_dividend_recorded" if sd_dates else "unconfirmed"
                    if sd_dates:
                        out["overhang_flags"].append("share_capital_expansion_with_stock_dividend")
                        out["overhang_warnings"].append(
                            f"股本變動留意：{latest_q} 股本較 {target_prev} 增加 {yoy:+.1f}%，期間有配發股票股利（除權日 {'、'.join(sd_dates[:2])}）；"
                            "股票股利不攤薄持股比例，是否另有現金增資或 CB 轉股待確認，歷史 EPS 須以還原股數比較"
                        )
                    elif yoy >= 15.0:
                        out["overhang_flags"].append("share_capital_expansion_high")
                        out["overhang_warnings"].append(
                            f"高度股本稀釋警示：{latest_q} 股本較 {target_prev} 膨脹 {yoy:+.1f}%（成因待確認：CB 轉股／現金增資會攤薄，股票股利不會；歷史 EPS 與 PE 分位可能失真）"
                        )
                    else:
                        out["overhang_flags"].append("share_capital_expansion_moderate")
                        out["overhang_warnings"].append(
                            f"股本稀釋留意：{latest_q} 股本較 {target_prev} 膨脹 {yoy:+.1f}%（成因待確認；須檢核稀釋後 EPS 與資本效率）"
                        )

            # Layer B: 非流動負債突增異常（未轉換 CB／大額舉債指紋，排除金融業）
            is_fin_sector = any(k in sector_type for k in ("fin", "bank", "ins", "sec"))
            if (
                not is_fin_sector
                and latest_ncl is not None and latest_ncl > 0
                and latest_eq is not None and latest_eq > 0
                and prev_row and prev_row[2] is not None and float(prev_row[2]) > 0
            ):
                prev_ncl = float(prev_row[2])
                ncl_yoy = round((latest_ncl - prev_ncl) / prev_ncl * 100.0, 1)
                ncl_to_eq = round(latest_ncl / latest_eq * 100.0, 1)
                if ncl_yoy >= 50.0 and ncl_to_eq >= 35.0:
                    out["cb_debt_surge"] = {
                        "latest_quarter": latest_q,
                        "prev_quarter": target_prev,
                        "ncl_yoy_pct": ncl_yoy,
                        "ncl_to_equity_pct": ncl_to_eq,
                    }
                    out["overhang_flags"].append("cb_debt_surge_suspect")
                    out["overhang_warnings"].append(
                        f"前置負債／疑似 CB 指紋：{latest_q} 非流動負債年增 {ncl_yoy:+.1f}%（佔淨值 {ncl_to_eq:.1f}%），疑似含未轉換可轉債或大額長期舉債，請查 MOPS 確認轉換價與潛在稀釋"
                    )

    # Layer C: CB／現增／私募公告前置偵測（corporate_events + catalysts.json）
    cutoff_iso = (ref_day - dt.timedelta(days=180)).isoformat()
    pre_events: list[dict[str, Any]] = []
    try:
        ev_rows = store.db.execute(
            "SELECT event_date, event_type, title, detail FROM corporate_events WHERE code=? AND event_date >= ? ORDER BY event_date DESC LIMIT 30",
            (c, cutoff_iso),
        ).fetchall()
    except Exception:
        ev_rows = []
    for ev_date, ev_type, title, detail in ev_rows:
        blob = f"{title or ''} {detail or ''}"
        parsed = parse_fundraising_announcement(
            blob, outstanding_shares=outstanding_shares, share_capital_k=latest_cap_k
        )
        if parsed.get("matched"):
            pre_events.append({
                "source": "corporate_events",
                "date": str(ev_date or ""),
                "title": str(title or ""),
                **parsed,
            })

    ledger = _load_ledger(catalyst_path)
    for cat in (ledger.get("catalysts") or []):
        if not isinstance(cat, dict):
            continue
        raw_codes = cat.get("codes")
        if isinstance(raw_codes, (list, tuple, set)):
            item_codes = {str(x).strip() for x in raw_codes if x is not None}
        elif isinstance(raw_codes, (str, int)):
            item_codes = {str(raw_codes).strip()}
        else:
            item_codes = set()
        if cat.get("code") is not None:
            item_codes.add(str(cat.get("code")).strip())
        if c not in item_codes:
            continue
        blob = f"{cat.get('title', '')} {cat.get('verify_metric', '')} {cat.get('category', '')}"
        parsed = parse_fundraising_announcement(
            blob, outstanding_shares=outstanding_shares, share_capital_k=latest_cap_k
        )
        if parsed.get("matched"):
            pre_events.append({
                "source": "catalysts_ledger",
                "date": str(cat.get("date") or ""),
                "title": str(cat.get("title") or ""),
                **parsed,
            })

    max_est_dil = 0.0
    if pre_events:
        out["pre_dilution_events"] = pre_events
        out["overhang_flags"].append("fundraising_announcement")
        for pe in pre_events[:3]:
            dp = pe.get("estimated_dilution_pct")
            if dp is not None and dp > max_est_dil:
                max_est_dil = float(dp)
            dp_txt = f"，預估潛在稀釋約 {dp:.2f}%" if dp is not None else "（缺轉換價／股數，待人工核算稀釋率）"
            out["overhang_warnings"].append(
                f"籌資公告前置稀釋：{pe['date']} {pe['label']}「{pe['title'][:40]}」{dp_txt}"
            )

    # Layer D1: 內部人真實賣壓申報轉讓（過濾贈與／信託）
    try:
        tr_rows = store.db.execute(
            """SELECT event_date, title, detail FROM corporate_events
               WHERE code=? AND event_type='insider_transfer' AND event_date >= ?
               ORDER BY event_date DESC LIMIT 20""",
            (c, (ref_day - dt.timedelta(days=45)).isoformat()),
        ).fetchall()
    except Exception:
        tr_rows = []
    sell_items: list[dict[str, Any]] = []
    total_sell_lots = 0.0
    for ev_date, title, detail in tr_rows:
        t_str = str(title or "")
        d_str = str(detail or "")
        if any(benign in t_str for benign in ("贈與", "信託")):
            continue
        m_lots = re.search(r"([\d,]+(?:\.\d+)?)\s*張", d_str)
        lots = float(m_lots.group(1).replace(",", "")) if m_lots else 0.0
        total_sell_lots += lots
        sell_items.append({"date": str(ev_date or ""), "title": t_str, "lots": lots, "detail": d_str})
    if sell_items:
        sell_pct_shares = (
            round((total_sell_lots * 1000.0) / outstanding_shares * 100.0, 2)
            if (outstanding_shares and outstanding_shares > 0 and total_sell_lots > 0)
            else None
        )
        out["insider_transfer_sell"] = {
            "count": len(sell_items),
            "total_lots": round(total_sell_lots, 1),
            "pct_of_shares": sell_pct_shares,
            "items": sell_items[:5],
        }
        out["overhang_flags"].append("insider_transfer_sell")
        pct_note = f"（約佔總股本 {sell_pct_shares:.2f}%）" if sell_pct_shares is not None else ""
        out["overhang_warnings"].append(
            f"內部人實質賣壓：近 45 日申報非贈與／非信託轉讓 {len(sell_items)} 筆，合計 {total_sell_lots:,.1f} 張{pct_note}"
        )

    # Layer D2: 董監高設質警示
    try:
        pl_row = store.db.execute(
            """SELECT ym, avg_pledge_pct, max_pledge_pct, max_pledge_role, high_pledge_count
               FROM insider_pledge WHERE code=? ORDER BY ym DESC LIMIT 1""",
            (c,),
        ).fetchone()
    except Exception:
        pl_row = None
    if pl_row:
        ym, avg_p, max_p, max_role, hi_cnt = pl_row
        avg_p = float(avg_p or 0.0)
        max_p = float(max_p or 0.0)
        hi_cnt = int(hi_cnt or 0)
        if avg_p >= 30.0 or max_p >= 60.0 or hi_cnt >= 3:
            out["insider_pledge"] = {
                "ym": str(ym or ""),
                "avg_pledge_pct": round(avg_p, 2),
                "max_pledge_pct": round(max_p, 2),
                "max_pledge_role": str(max_role or ""),
                "high_pledge_count": hi_cnt,
            }
            out["overhang_flags"].append("high_insider_pledge")
            out["overhang_warnings"].append(
                f"董監高設質風險（{ym}）：平均設質 {avg_p:.1f}%、最高 {max_p:.1f}%（{max_role}，高設質人數 {hi_cnt} 位）"
            )

    # 綜合分級判定
    flags = set(out["overhang_flags"])
    if (
        "share_capital_expansion_high" in flags
        or max_est_dil >= 10.0
        or ("cb_debt_surge_suspect" in flags and "high_insider_pledge" in flags)
    ):
        out["dilution_warning"] = True
        out["severity"] = "high"
    elif flags:
        out["dilution_warning"] = True
        out["severity"] = "moderate"

    if out["overhang_warnings"]:
        out["summary"] = "；".join(out["overhang_warnings"][:2])
    return out


def _parse_iso_date(s: Any) -> dt.date | None:
    if not s:
        return None
    try:
        return dt.date.fromisoformat(str(s).strip()[:10])
    except ValueError:
        return None


def load_global_drivers(
    path: Path = GLOBAL_DRIVERS_FILE,
    *,
    today: dt.date | None = None,
    include_expired: bool = False,
) -> dict[str, dict[str, Any]]:
    """載入全球驅動模板並合併本機 private/data/global_drivers.json，強制執行 TTL 到期檢核防過時假象。"""
    ref_day = today or dt.date.today()
    merged: dict[str, dict[str, Any]] = {}
    for k, v in GLOBAL_DRIVERS.items():
        item = dict(v)
        item["tailwind_codes"] = set(v["tailwind_codes"])
        item["headwind_codes"] = set(v["headwind_codes"])
        item["tailwind_models"] = set(v["tailwind_models"])
        item["headwind_models"] = set(v["headwind_models"])
        item.setdefault("as_of_date", DEFAULT_DRIVER_AS_OF)
        item.setdefault("expires_at", DEFAULT_DRIVER_EXPIRES_AT)
        item.setdefault("source_tier", "template_seed")
        merged[k] = item
    if path.exists():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for k, ov in raw.items():
                    if not isinstance(ov, dict):
                        continue
                    base = merged.get(k, {
                        "id": k,
                        "label": ov.get("label", k),
                        "category": ov.get("category", "自訂驅動"),
                        "current_state": "",
                        "leading_signal": "",
                        "transmission_mechanism": "",
                        "falsification_trigger": "",
                        "tailwind_codes": set(),
                        "headwind_codes": set(),
                        "tailwind_models": set(),
                        "headwind_models": set(),
                        "as_of_date": ov.get("updated_at") or ref_day.isoformat(),
                        "expires_at": (ref_day + dt.timedelta(days=120)).isoformat(),
                    })
                    for field in ("label", "category", "current_state", "leading_signal",
                                  "transmission_mechanism", "falsification_trigger",
                                  "as_of_date", "expires_at"):
                        if ov.get(field):
                            base[field] = str(ov[field])
                    if ov.get("updated_at") and not ov.get("as_of_date"):
                        base["as_of_date"] = str(ov["updated_at"])
                    for set_field in ("tailwind_codes", "headwind_codes", "tailwind_models", "headwind_models"):
                        if isinstance(ov.get(set_field), list):
                            base[set_field] = set(str(x).strip() for x in ov[set_field] if str(x).strip())
                    base["source_tier"] = "local_override"
                    merged[k] = base
        except Exception:
            pass

    active: dict[str, dict[str, Any]] = {}
    for k, item in merged.items():
        exp_d = _parse_iso_date(item.get("expires_at"))
        days_left = (exp_d - ref_day).days if exp_d is not None else None
        is_exp = bool(days_left is not None and days_left < 0)
        item["days_until_expiry"] = days_left
        item["is_expired"] = is_exp
        if include_expired or not is_exp:
            active[k] = item
    return active


def upsert_global_driver(
    driver_id: str,
    updates: dict[str, Any],
    *,
    path: Path = GLOBAL_DRIVERS_FILE,
) -> dict[str, Any]:
    """寫入或更新單一全球驅動因子至活體 JSON（自動刷新 as_of_date 與預設 120 天有效期限）。"""
    did = str(driver_id).strip()
    if not did:
        raise ValueError("driver_id 不可為空")
    existing = _read_json_object(path, for_write=True)
    cur = existing.get(did) if isinstance(existing.get(did), dict) else {}
    cur.update(updates)
    today_d = dt.date.today()
    cur["updated_at"] = today_d.isoformat()
    cur.setdefault("as_of_date", today_d.isoformat())
    if "expires_at" not in updates:
        cur["expires_at"] = (today_d + dt.timedelta(days=120)).isoformat()
    existing[did] = cur
    prov.atomic_write_json(path, existing)
    all_drv = load_global_drivers(path, include_expired=True)
    out = dict(all_drv[did])
    for sf in ("tailwind_codes", "headwind_codes", "tailwind_models", "headwind_models"):
        out[sf] = sorted(out[sf])
    return out


def analyze_portfolio_driver_exposure(
    holdings_weights: dict[str, float],
    *,
    business_models: dict[str, str] | None = None,
    drivers_path: Path = GLOBAL_DRIVERS_FILE,
    concentration_threshold_pct: float = 45.0,
    today: dt.date | None = None,
) -> dict[str, Any]:
    """跨持股因果驅動暴露 X 光：揭露隱性集中風險，同時強制揭露未映射盲區與已過期驅動。"""
    bm_map = business_models or {}
    total_w = sum(max(0.0, float(w)) for w in holdings_weights.values())
    if total_w <= 0:
        return {
            "total_weight_pct": 0.0,
            "mapped_weight_pct": 0.0,
            "unmapped_weight_pct": 0.0,
            "unmapped_codes": [],
            "expired_drivers_skipped": [],
            "exposures": [],
            "concentration_warnings": [],
            "blindspot_warnings": [],
            "summary": "無有效持股權重可供因果暴露分析。",
        }
    norm_w = {str(c).strip(): max(0.0, float(w)) / total_w * 100.0 for c, w in holdings_weights.items() if float(w) > 0}
    all_drivers = load_global_drivers(drivers_path, today=today, include_expired=True)
    expired_skipped = [d["id"] for d in all_drivers.values() if d.get("is_expired")]
    drivers = {k: v for k, v in all_drivers.items() if not v.get("is_expired")}

    exposures: list[dict[str, Any]] = []
    warnings: list[str] = []
    blindspots: list[str] = []
    mapped_codes: set[str] = set()

    for drv in drivers.values():
        tw_codes: list[str] = []
        hw_codes: list[str] = []
        tw_wt = 0.0
        hw_wt = 0.0
        for code, wt in norm_w.items():
            bm = bm_map.get(code, "")
            if code in drv["tailwind_codes"] or (bm and bm in drv["tailwind_models"]):
                tw_codes.append(code)
                tw_wt += wt
                mapped_codes.add(code)
            if code in drv["headwind_codes"] or (bm and bm in drv["headwind_models"]):
                hw_codes.append(code)
                hw_wt += wt
                mapped_codes.add(code)
        gross_wt = round(tw_wt + hw_wt, 1)
        if gross_wt <= 0:
            continue
        net_wt = round(tw_wt - hw_wt, 1)
        entry = {
            "driver_id": drv["id"],
            "label": drv["label"],
            "category": drv["category"],
            "tailwind_weight_pct": round(tw_wt, 1),
            "headwind_weight_pct": round(hw_wt, 1),
            "gross_exposure_pct": gross_wt,
            "net_exposure_pct": net_wt,
            "tailwind_codes": sorted(tw_codes),
            "headwind_codes": sorted(hw_codes),
            "falsification_trigger": drv["falsification_trigger"],
            "expires_at": drv.get("expires_at"),
        }
        exposures.append(entry)
        if gross_wt >= concentration_threshold_pct:
            warnings.append(
                f"隱性集中度警戒：{gross_wt:.1f}% 倉位暴露於「{drv['label']}」（受惠：{', '.join(sorted(tw_codes)) or '無'}；承壓：{', '.join(sorted(hw_codes)) or '無'}），一旦觸發「{drv['falsification_trigger']}」將產生同向共振。"
            )

    unmapped_codes = sorted(c for c in norm_w if c not in mapped_codes)
    unmapped_wt = round(sum(norm_w[c] for c in unmapped_codes), 1)
    mapped_wt = round(100.0 - unmapped_wt, 1)

    if unmapped_wt >= 30.0:
        blindspots.append(
            f"未映射盲區警示：組合中有 {unmapped_wt:.1f}% 權重（{', '.join(unmapped_codes[:6])}）未對應至任何有效全球驅動因子，切勿將未覆蓋誤判為低集中度。"
        )
    if expired_skipped:
        blindspots.append(
            f"驅動時效警示：已有 {len(expired_skipped)} 項全球驅動因子超過有效期限（{', '.join(expired_skipped[:4])}）並自動停用，請更新 global_drivers.json。"
        )

    exposures.sort(key=lambda x: x["gross_exposure_pct"], reverse=True)
    top = exposures[0] if exposures else None
    summary = (
        f"最大單一因果暴露為「{top['label']}」（總暴露 {top['gross_exposure_pct']:.1f}%，淨暴露 {top['net_exposure_pct']:+.1f}%）；"
        f"有效覆蓋 {mapped_wt:.1f}%／未映射盲區 {unmapped_wt:.1f}%；集中度警戒 {len(warnings)} 項、盲區警示 {len(blindspots)} 項。"
        if top
        else f"目前有效驅動覆蓋率僅 {mapped_wt:.1f}%（未映射盲區 {unmapped_wt:.1f}%），無法確認組合是否真正分散。"
    )
    return {
        "total_weight_pct": round(sum(norm_w.values()), 1),
        "mapped_weight_pct": mapped_wt,
        "unmapped_weight_pct": unmapped_wt,
        "unmapped_codes": unmapped_codes,
        "expired_drivers_skipped": expired_skipped,
        "exposures": exposures,
        "concentration_warnings": warnings,
        "blindspot_warnings": blindspots,
        "summary": summary,
    }


# ── 四、全球驅動傳導映射與情境衝擊模擬 ───────────────────────────────────────

def map_stock_to_drivers(
    code: str,
    *,
    business_model_id: str | None = None,
    industry: str | None = None,
    today: dt.date | None = None,
    drivers_path: Path = GLOBAL_DRIVERS_FILE,
) -> dict[str, Any]:
    """將單一台股映射到所有有效的全球總經／產業結構驅動因子（自動排除過期驅動並揭露）。"""
    code_s = str(code).strip()
    bm = (business_model_id or "").strip()
    tailwinds: list[dict[str, Any]] = []
    headwinds: list[dict[str, Any]] = []

    all_drv = load_global_drivers(drivers_path, today=today, include_expired=True)
    expired_ids = [d["id"] for d in all_drv.values() if d.get("is_expired")]
    active_drv = {k: v for k, v in all_drv.items() if not v.get("is_expired")}

    for drv in active_drv.values():
        is_tw = code_s in drv["tailwind_codes"] or (bm and bm in drv["tailwind_models"])
        is_hw = code_s in drv["headwind_codes"] or (bm and bm in drv["headwind_models"])
        if is_tw:
            tailwinds.append({
                "driver_id": drv["id"],
                "label": drv["label"],
                "category": drv["category"],
                "match_level": "direct_ticker" if code_s in drv["tailwind_codes"] else "business_model",
                "current_state": drv["current_state"],
                "leading_signal": drv["leading_signal"],
                "transmission": drv["transmission_mechanism"],
                "falsification_trigger": drv["falsification_trigger"],
                "as_of_date": drv.get("as_of_date"),
                "expires_at": drv.get("expires_at"),
                "source_tier": drv.get("source_tier"),
            })
        if is_hw:
            headwinds.append({
                "driver_id": drv["id"],
                "label": drv["label"],
                "category": drv["category"],
                "match_level": "direct_ticker" if code_s in drv["headwind_codes"] else "business_model",
                "current_state": drv["current_state"],
                "leading_signal": drv["leading_signal"],
                "transmission": drv["transmission_mechanism"],
                "falsification_trigger": drv["falsification_trigger"],
                "as_of_date": drv.get("as_of_date"),
                "expires_at": drv.get("expires_at"),
                "source_tier": drv.get("source_tier"),
            })

    return {
        "code": code_s,
        "industry": industry,
        "business_model_id": bm,
        "tailwinds": tailwinds,
        "headwinds": headwinds,
        "matched_driver_ids": [d["driver_id"] for d in tailwinds] + [d["driver_id"] for d in headwinds],
        "expired_drivers_skipped": expired_ids,
    }


def simulate_driver_shock(
    driver_id: str,
    direction: str = "positive",
    *,
    today: dt.date | None = None,
) -> dict[str, Any]:
    """模擬單一全球驅動因子出現正向強化或負向衝擊時，對台股供應鏈的傳導影響。"""
    drivers = load_global_drivers(today=today)
    if driver_id not in drivers:
        return {
            "error": f"未知的 driver_id：{driver_id}",
            "available_drivers": sorted(drivers.keys()),
        }
    drv = drivers[driver_id]
    dir_norm = direction.strip().lower()
    if dir_norm not in ("positive", "negative"):
        raise ValueError("direction 必須為 'positive' 或 'negative'")

    if dir_norm == "positive":
        beneficiaries = sorted(drv["tailwind_codes"])
        pressured = sorted(drv["headwind_codes"])
        beneficiary_models = sorted(drv["tailwind_models"])
        pressured_models = sorted(drv["headwind_models"])
        scenario_label = f"正向強化：{drv['label']} 超預期加速"
    else:
        beneficiaries = sorted(drv["headwind_codes"])
        pressured = sorted(drv["tailwind_codes"])
        beneficiary_models = sorted(drv["headwind_models"])
        pressured_models = sorted(drv["tailwind_models"])
        scenario_label = f"負向衝擊：{drv['label']} 逆轉或觸發證偽"

    return {
        "driver_id": driver_id,
        "direction": dir_norm,
        "scenario": scenario_label,
        "current_state": drv["current_state"],
        "leading_signal": drv["leading_signal"],
        "transmission_mechanism": drv["transmission_mechanism"],
        "falsification_trigger": drv["falsification_trigger"],
        "primary_beneficiary_codes": beneficiaries,
        "primary_pressured_codes": pressured,
        "beneficiary_business_models": beneficiary_models,
        "pressured_business_models": pressured_models,
    }


# ── 五、產業專屬第一性 KPI 萃取（讓 Ontology 真正接管數據呈現）─────────────────

def _fmt(v: Any, suffix: str = "", digits: int = 1, signed: bool = False) -> str:
    if v is None:
        return "無資料"
    try:
        fv = float(v)
    except (TypeError, ValueError):
        return str(v)
    if signed:
        return f"{fv:+.{digits}f}{suffix}"
    return f"{fv:.{digits}f}{suffix}"


def _pick(d: dict[str, Any], *keys: str) -> Any:
    for k in keys:
        if k in d and d[k] is not None:
            return d[k]
    return None


def _gm_trend(fin_m: dict[str, Any], fin: dict[str, Any]) -> tuple[float | None, float | None, str]:
    gm = _pick(fin_m, "gross_margin_q")
    qoq = _pick(fin_m, "gm_qoq_pp")
    yoy = _pick(fin_m, "gm_yoy_pp")
    if gm is not None:
        gm_f = float(gm)
        parts = []
        if qoq is not None:
            parts.append(f"季變動 {float(qoq):+.1f}pp")
        if yoy is not None:
            parts.append(f"年變動 {float(yoy):+.1f}pp")
        if parts:
            return gm_f, (float(qoq) if qoq is not None else None), f"{gm_f:.1f}%（{'／'.join(parts)}）"
        return gm_f, None, f"{gm_f:.1f}%"
    qs = fin.get("quarters") or []
    gms = [q.get("gm") for q in qs if q.get("gm") is not None]
    if gms:
        latest = float(gms[-1])
        if len(gms) >= 2:
            delta = round(latest - float(gms[-2]), 1)
            return latest, delta, f"{latest:.1f}%（季變動 {delta:+.1f}pp）"
        return latest, None, f"{latest:.1f}%"
    return None, None, "無資料"


def extract_industry_kpis(card: dict[str, Any]) -> dict[str, Any]:
    """依商業模式原型動態萃取 3–4 個真正驅動該產業估值的第一性 KPI，並標示本產業禁用指標。"""
    bm = card.get("business_model") or {}
    bm_id = bm.get("id") or "general_operating"
    fin_m = card.get("fin_market") or {}
    fin = card.get("financials") or card.get("fin") or {}
    mkt = card.get("market") if isinstance(card.get("market"), dict) else {}
    pe_pos = card.get("pe_pos") or card.get("pe_position") or {}
    pb_pos = card.get("pb_pos") or card.get("pb_position") or {}
    inv = card.get("inventory") or card.get("inventory_cycle") or {}
    rev = card.get("revenue") or {}
    dcf = card.get("dcf") or {}

    gm_latest, gm_delta, gm_str = _gm_trend(fin_m, fin)
    opm = _pick(fin_m, "op_margin_q", "op_margin_ttm") if fin_m else fin.get("opm")
    roic = _pick(fin_m, "roic_approx_pct") if fin_m else fin.get("roic")
    roe = _pick(fin_m, "roe_ttm_pct") if fin_m else fin.get("roe")
    purity = _pick(fin_m, "core_purity_pct") if fin_m else fin.get("op_purity")
    ocf_ni = _pick(fin_m, "ocf_to_ni_pct")
    if ocf_ni is None:
        ocf_ni = fin.get("ocf_ni_ratio")
    implied = _pick(dcf, "implied", "implied_g1")
    pe_cur = _pick(pe_pos, "pe", "current")
    pb_cur = _pick(pb_pos, "pb", "current")
    cl_ratio = bm.get("cl_to_rev_latest") or _pick(fin_m, "contract_liab_q_ratio") or mkt.get("contract_liab_q_ratio")
    kpis: list[dict[str, str]] = []

    if bm_id == "custom_equipment":
        kpis = [
            {
                "name": "在手訂單能見度（合約負債／單季營收）",
                "value": _fmt(cl_ratio, "%") if cl_ratio is not None else "待財報附註／Stage B 補抓",
                "read": "專案收訂金領先營收 2–4 季，越高代表在手長單越滿",
            },
            {
                "name": "累計營收年增動能（濾除單月驗收雜訊）",
                "value": _fmt(rev.get("cum_yoy"), "%", signed=True),
                "read": "設備／廠務單月驗收跳動大，看累計年增與毛利趨勢才準",
            },
            {
                "name": "本業毛利率與營益率結構",
                "value": f"毛利 {gm_str}｜營益 {_fmt(opm, '%')}",
                "read": "檢驗大型工程或客製機台是否具定價溢價而非搶低價標",
            },
            {
                "name": "在製品存貨性質判讀",
                "value": str(inv.get("status") or "需核對在製品比重"),
                "read": "本業態存貨拉高常為待驗收機台滿載，切勿機械式當滯銷",
            },
        ]
    elif bm_id == "moat_heavy_capex":
        kpis = [
            {
                "name": "資本回報護城河（ROIC / ROE）",
                "value": f"ROIC {_fmt(roic, '%')}｜ROE {_fmt(roe, '%')}",
                "read": "重資本擴張龍頭標竿 ROIC >= 15%–25%，驗證擴產創造超額價值",
            },
            {
                "name": "世代定價權（毛利率與營益率）",
                "value": f"毛利 {gm_str}｜營益 {_fmt(opm, '%')}",
                "read": "先進節點 ASP 與良率爬升是否成功抵銷新廠折舊壓力",
            },
            {
                "name": "現金流含金量（OCF／淨利比）",
                "value": _fmt(ocf_ni, "%"),
                "read": "高資本支出期必須以強勁營業現金流（OCF）支撐擴產",
            },
            {
                "name": "市場隱含成長率（反推 DCF）",
                "value": _fmt(implied, "%"),
                "read": "對照未來 2 年法人共識與客戶 CapEx 增速，判斷估值是否過度樂觀",
            },
        ]
    elif bm_id == "spec_upgrade_mfg":
        kpis = [
            {
                "name": "規格升級驗證（毛利率連季變化）",
                "value": gm_str,
                "read": "新規格（液冷／M8／1.6T／V3）放量必先反映在毛利率結構性上移",
            },
            {
                "name": "真備料 vs 滯銷檢驗（存銷比方向）",
                "value": str(inv.get("status") or "無存銷比資料"),
                "read": "存貨增但存銷比持平或下降＝真拉貨；存銷比飆升＝庫存警訊",
            },
            {
                "name": "營收成長加速度（單月 vs 累計 YoY）",
                "value": f"單月 {_fmt(rev.get('yoy'), '%', signed=True)}｜累計 {_fmt(rev.get('cum_yoy'), '%', signed=True)}",
                "read": "單月增速高於累計增速代表新平台滲透正處加速段",
            },
            {
                "name": "獲利純度與再投資回報（ROIC）",
                "value": f"ROIC {_fmt(roic, '%')}｜本業純度 {_fmt(purity, '%')}",
                "read": "確保獲利增長來自產品升級而非一次性匯兌或業外灌水",
            },
        ]
    elif bm_id == "commodity_cyclical":
        kpis = [
            {
                "name": "循環位階錨點（5 年 PB 百分位）",
                "value": f"PB {_fmt(pb_cur, 'x', 2)}（5 年分位 {_fmt(pb_pos.get('pct'), '%', 0)}）",
                "read": "循環股看 PB 不正看當期 PE；歷史低分位具下檔保護、高分位警戒",
            },
            {
                "name": "庫存週期反轉訊號（存銷比）",
                "value": str(inv.get("status") or "無存銷比資料"),
                "read": "存銷比極高反轉向下＝去庫存尾聲；極低翻升＝報價高點警訊",
            },
            {
                "name": "報價彈性反映（毛利率斜率）",
                "value": gm_str,
                "read": "大宗品毛利率隨現貨／合約報價急升急降，轉折比絕對值重要",
            },
            {
                "name": "反景氣陷阱提示（當期 PE）",
                "value": f"當期 PE {_fmt(pe_cur, 'x', 1)}（僅供反證參考）",
                "read": "景氣高峰時 PE 往往最低，切勿誤當低估價值股",
            },
        ]
    elif bm_id == "asset_light_design_retail":
        kpis = [
            {
                "name": "輕資產護城河（毛利率與營益率）",
                "value": f"毛利 {gm_str}｜營益 {_fmt(opm, '%')}",
                "read": "營收跨過固定研發／總部費用門檻後，營益率應呈非線性放大",
            },
            {
                "name": "資本效率（ROIC 與 FCF 轉化）",
                "value": f"ROIC {_fmt(roic, '%')}｜OCF/淨利 {_fmt(ocf_ni, '%')}",
                "read": "輕資產模式理想現金流轉化率應維持高檔，無重資本折舊包袱",
            },
            {
                "name": "長久期利率敏感度（反推隱含成長）",
                "value": _fmt(implied, "%"),
                "read": "高估值 IP／軟體股終值比重高，對 10 年期美債殖利率極度敏感",
            },
            {
                "name": "營收成長動能（累計 YoY）",
                "value": _fmt(rev.get("cum_yoy"), "%", signed=True),
                "read": "檢驗開案／授權／權利金是否順利轉化為經常性成長",
            },
        ]
    elif bm_id == "financial_capital":
        kpis = [
            {
                "name": "淨值估值錨點（5 年 PB 分位）",
                "value": f"PB {_fmt(pb_cur, 'x', 2)}（5 年分位 {_fmt(pb_pos.get('pct'), '%', 0)}）",
                "read": "金融股以 PB 對照永續 ROE（Justified PB）為核心估值基準",
            },
            {
                "name": "資本回報品質（TTM ROE）",
                "value": _fmt(fin.get("roe"), "%"),
                "read": "衡量在利差與資本適足率約束下的長期股東權益回報",
            },
            {
                "name": "現金殖利率下檔緩衝",
                "value": _fmt(mkt.get("yield_pct") or card.get("yield_pct"), "%"),
                "read": "穩定配息能力決定利率波動期間的防禦支撐",
            },
        ]
    else:
        kpis = [
            {
                "name": "營收成長動能（單月／累計 YoY）",
                "value": f"單月 {_fmt(rev.get('yoy'), '%', signed=True)}｜累計 {_fmt(rev.get('cum_yoy'), '%', signed=True)}",
                "read": "追蹤終端需求與市占率擴張是否具延續性",
            },
            {
                "name": "獲利能力與純度",
                "value": f"毛利 {gm_str}｜營益 {_fmt(opm, '%')}｜純度 {_fmt(purity, '%')}",
                "read": "確認本業獲利為主要來源（理想業外佔比 <= 20%）",
            },
            {
                "name": "資本回報與現金含金量",
                "value": f"ROIC {_fmt(roic, '%')}｜OCF/淨利 {_fmt(ocf_ni, '%')}",
                "read": "區分帳面紙上獲利與可自由支配之真現金流",
            },
            {
                "name": "反推 DCF 隱含成長",
                "value": _fmt(implied, "%"),
                "read": "檢視當前股價已提前計入多少未來 5 年年化成長預期",
            },
        ]

    banned = [
        f"{x.get('metric')}：{x.get('why')}"
        for x in (bm.get("invalid_or_inverse_metrics") or [])
    ]
    return {
        "business_model_id": bm_id,
        "business_model_label": bm.get("label") or "一般營運製造／綜合商業型",
        "kpis": kpis,
        "do_not_misuse": banned,
    }


# ── 六、預期差（Expectation Gap）與買方備忘錄綜合引擎 ────────────────────────

def _is_cyclical_stock(card: dict[str, Any]) -> bool:
    code = str(card.get("code") or "").strip()
    ind = str(card.get("industry") or "").strip()
    bm_id = str((card.get("business_model") or {}).get("id") or "").lower()
    if code in _CYCLICAL_CODES or ind in _CYCLICAL_INDUSTRIES:
        return True
    return any(tok in bm_id for tok in ("cyclical", "commodity", "shipping", "memory", "panel"))


def diagnose_expectation_gap(
    card: dict[str, Any],
    drivers: dict[str, Any],
) -> dict[str, Any]:
    """嚴格預期差診斷：禁用 1Y 營收減 5Y DCF、封殺業外干擾／虧損股／景氣循環高點誤判，並輸出證據分級。"""
    dcf = card.get("dcf") or {}
    lynch = card.get("lynch") or {}
    rev = card.get("revenue") or {}
    fin_m = card.get("fin_market") or {}
    fin = card.get("financials") or {}

    implied = _pick(dcf, "implied", "implied_g1")
    fwd = _pick(dcf, "consensus_cagr") or lynch.get("fwd_cagr")
    cum_yoy = rev.get("cum_yoy")
    ttm_eps = card.get("ttm_eps")
    op_purity = _pick(fin_m, "core_purity_pct")
    if op_purity is None:
        op_purity = fin.get("op_purity")
    is_cyclical = _is_cyclical_stock(card)

    warnings: list[str] = []
    if fwd is None:
        warnings.append("缺乏前瞻法人共識（不以單年營收 YoY 硬減 5 年 DCF，避免蘋果比橘子）")
    if op_purity is not None and float(op_purity) < 70.0:
        warnings.append(f"本業純度偏低（{float(op_purity):.1f}% < 70%），業外損益嚴重干擾會計 EPS 基準")
    if ttm_eps is not None and float(ttm_eps) <= 0:
        warnings.append(f"近四季 EPS 為負或零（{float(ttm_eps):.2f}），傳統 PE 與反推 DCF 失效")
    if is_cyclical:
        warnings.append("景氣循環高波動體質：禁止將低反推成長誤判為正向低估（市場常預先折價週期見頂）")
    if not (drivers.get("tailwinds") or drivers.get("headwinds")):
        warnings.append("尚未映射至任何有效全球結構驅動因子（屬未分類覆蓋盲區）")
    if any(d.get("source_tier") == "template_seed" for k in ("tailwinds", "headwinds") for d in (drivers.get(k) or [])):
        warnings.append("命中的全球驅動為內建模板，敘述中的數字未經一手來源核對")
    if drivers.get("expired_drivers_skipped"):
        warnings.append(f"有 {len(drivers['expired_drivers_skipped'])} 項全球驅動已過期停用，需更新外部驅動設定檔")
    dil = card.get("dilution_risk") or {}
    dil_high = bool(isinstance(dil, dict) and dil.get("severity") == "high")
    if isinstance(dil, dict) and dil.get("dilution_warning"):
        warnings.append(str(dil.get("summary") or "股本膨脹稀釋警示"))

    gap_pp: float | None = None
    anchor_g: float | None = float(fwd) if fwd is not None else None
    anchor_label = "法人前瞻年化成長" if fwd is not None else "無前瞻共識（僅顯示短期累計營收年增作參考）"

    # 強制護欄 1：虧損或無有效反推 DCF
    if (ttm_eps is not None and float(ttm_eps) <= 0) or implied is None:
        stance = "獲利為負或無法反推 DCF（停用預期差判定，改以現金流與產業 KPI 檢驗）"
        blindspot = (
            f"近四季 EPS 為 {_fmt(ttm_eps, ' 元', 2)}、反推 DCF 無法建立有效基準；"
            f"短期累計營收年增 {_fmt(cum_yoy, '%', signed=True)}，請聚焦毛利率拐點、營業現金流與合約負債。"
        )
    # 強制護欄 2：業外干擾過高（本業純度 < 70%）
    elif op_purity is not None and float(op_purity) < 70.0:
        stance = "業外干擾過高（本業純度 < 70%，暫停 DCF 預期差判定）"
        blindspot = (
            f"本業純度僅 {float(op_purity):.1f}%（低於 70% 紅線），稅後 EPS 含高度業外／匯兌或一次性收益，"
            "直接套用反推 DCF 容易誤判為低估；請改以經常性營業利益與 PB／資本效率重估。"
        )
    # 強制護欄 3：景氣循環股保護
    elif is_cyclical:
        stance = "景氣循環體質（停用靜態 DCF 預期差，改看 PB 分位與供需庫存週期）"
        blindspot = (
            f"股價反推 5 年成長 {float(implied):.1f}%（短期累計營收年增 {_fmt(cum_yoy, '%', signed=True)}）。"
            "循環股在景氣高點常呈現低 PE／低隱含成長，屬於市場預先折價明年均值回歸，切勿當作一般成長股的估值低估。"
        )
    # 強制護欄 4：缺乏前瞻共識（絕不拿 1Y cum_yoy 減 5Y DCF！）
    elif fwd is None:
        stance = "缺乏前瞻法人共識（不硬套 5 年 DCF 預期差；改以短期動能與估值分位監控）"
        blindspot = (
            f"股價目前隱含未來 5 年年化成長 {float(implied):.1f}%；因缺少法人前瞻 EPS 共識，"
            f"系統拒絕以單年累計營收年增（{_fmt(cum_yoy, '%', signed=True)}）直接相減計算預期差，"
            "請結合季報毛利率趨勢、合約負債與法說指引自行驗證成長續航力。"
        )
    else:
        gap_pp = round(float(fwd) - float(implied), 1)
        if gap_pp >= 10:
            stance = "市場定價偏保守（正向預期差）"
            blindspot = (
                f"股價目前僅隱含未來 5 年年化成長 {float(implied):.1f}%，低於法人前瞻年化成長（{float(fwd):+.1f}%，落差 {gap_pp:+.1f}pp）。"
                "市場可能正在折價擔憂毛利見頂、總經利率或基期墊高；若下季本業毛利與全球驅動未轉弱，具重估空間。"
            )
        elif gap_pp <= -10:
            stance = "市場定價偏激進（負向預期差／容錯率低）"
            blindspot = (
                f"股價已提前計入未來 5 年年化成長 {float(implied):.1f}%，高於法人前瞻年化成長（{float(fwd):+.1f}%，落差 {gap_pp:+.1f}pp）。"
                "資金已將樂觀劇本提前打滿，任何成長二階導數放緩都容易引發估值壓縮。"
            )
        else:
            stance = "市場定價大致合理（靠獲利兌現驅動）"
            blindspot = (
                f"股價隱含成長 {float(implied):.1f}% 與法人前瞻年化成長（{float(fwd):+.1f}%）大致對齊（落差 {gap_pp:+.1f}pp）。"
                "後續表現取決於實際季報能否持續上修共識（Earnings Revision）。"
            )

    # 證據等級評定（A / B / C / D）
    has_drv = bool(drivers.get("tailwinds") or drivers.get("headwinds"))
    distorted = bool(
        (ttm_eps is not None and float(ttm_eps) <= 0)
        or (op_purity is not None and float(op_purity) < 70.0)
        or implied is None
    )
    if distorted:
        evidence_grade = "D（基準失真／強制停用 DCF 預期差）"
    elif fwd is not None and has_drv and not is_cyclical and not dil_high:
        evidence_grade = "A（前瞻共識＋有效全球驅動完整）"
    elif (fwd is not None) or has_drv:
        evidence_grade = "B（部分覆蓋，須留意下方資料缺口警示）"
    else:
        evidence_grade = "C（缺前瞻共識且未命中全球驅動，純財報硬數據模式）"

    tw_list = drivers.get("tailwinds") or []
    hw_list = drivers.get("headwinds") or []
    if tw_list:
        crux = f"核心勝負手在於「{tw_list[0]['label']}」能否如期兌現：{tw_list[0]['leading_signal']}。"
    elif hw_list:
        crux = f"核心勝負手在於能否抵禦「{hw_list[0]['label']}」衝擊：{hw_list[0]['leading_signal']}。"
    else:
        bm_label = (card.get("business_model") or {}).get("label") or "本業營運"
        crux = f"核心勝負手在於「{bm_label}」之本業毛利率與累計營收動能（目前 {_fmt(cum_yoy, '%', signed=True)}）能否連兩季維持擴張。"

    escape_triggers: list[str] = []
    for d in tw_list[:2]:
        escape_triggers.append(f"[全球驅動證偽] {d['label']}：{d['falsification_trigger']}")
    for ks in (card.get("kill_switches") or [])[:2]:
        if isinstance(ks, dict) and (ks.get("rule") or ks.get("trigger")):
            escape_triggers.append(f"[個股財報證偽] {ks.get('name', '財務紅線')}：{(ks.get('rule') or ks.get('trigger'))}")
    if not escape_triggers:
        escape_triggers.append("[基礎紅線] 單季毛利率連兩季下滑逾 2 個百分點，或累計營收年增轉負。")

    return {
        "stance": stance,
        "evidence_grade": evidence_grade,
        "evidence_warnings": warnings,
        "is_cyclical": is_cyclical,
        "implied_growth_pct": implied,
        "anchor_growth_pct": anchor_g,
        "anchor_label": anchor_label,
        "expectation_gap_pp": gap_pp,
        "market_blindspot": blindspot,
        "the_crux": crux,
        "escape_triggers": escape_triggers,
        "has_forward_consensus": fwd is not None,
        "op_purity_pct": op_purity,
    }


def build_buy_side_memo(
    card: dict[str, Any],
    *,
    today: dt.date | None = None,
    catalyst_path: Path = CATALYST_FILE,
    drivers_path: Path = GLOBAL_DRIVERS_FILE,
) -> dict[str, Any]:
    """為單一個股體檢卡注入 UAnalyze 6.0 買方情報靈魂層（含證據分級與強制護欄）。"""
    code = str(card.get("code") or "")
    bm = card.get("business_model") or {}
    bm_id = bm.get("id") or "general_operating"
    industry = card.get("industry")

    industry_kpis = extract_industry_kpis(card)
    drivers = map_stock_to_drivers(
        code,
        business_model_id=bm_id,
        industry=industry,
        today=today,
        drivers_path=drivers_path,
    )
    catalysts = get_upcoming_catalysts(
        code,
        driver_ids=drivers["matched_driver_ids"],
        today=today,
        horizon_days=150,
        path=catalyst_path,
    )
    credibility = get_management_credibility(code, path=catalyst_path)
    exp_gap = diagnose_expectation_gap(card, drivers)

    return {
        "schema_version": "u6_buy_side_memo_v2",
        "code": code,
        "name": card.get("name") or "",
        "evidence_grade": exp_gap["evidence_grade"],
        "evidence_warnings": exp_gap["evidence_warnings"],
        "industry_kpis": industry_kpis,
        "global_drivers": drivers,
        "upcoming_catalysts": catalysts,
        "management_credibility": credibility,
        "expectation_gap": exp_gap,
    }


def render_buy_side_memo_markdown(card: dict[str, Any]) -> str:
    """輸出「去計算器化」的買方投資備忘錄（第一屏強制揭露證據等級與資料盲區，絕不靜默降級）。"""
    memo = card.get("buy_side_memo") or build_buy_side_memo(card)
    code = card.get("code", "")
    name = card.get("name", "")
    price = _pick(card, "close", "price")
    p_date = _pick(card, "close_date", "price_date") or ""
    ind = card.get("industry") or "未分類"

    ik = memo["industry_kpis"]
    eg = memo["expectation_gap"]
    dr = memo["global_drivers"]
    cats = memo["upcoming_catalysts"]
    cred = memo["management_credibility"]
    ev_grade = memo.get("evidence_grade") or eg.get("evidence_grade") or "—"
    ev_warns = memo.get("evidence_warnings") or eg.get("evidence_warnings") or []

    lines: list[str] = [
        f"# 買方投資備忘錄（Buy-Side Memo）｜{code} {name}",
        f"> 收盤錨點：**{_fmt(price, ' 元', 2)}**（{p_date}）｜產業：{ind}｜商業模式：**{ik['business_model_label']}**",
        f"> **證據完整度分級**：**{ev_grade}**",
    ]
    if ev_warns:
        lines.append(f"> **資料缺口與邏輯護欄警示**：{'；'.join(ev_warns)}")

    lines.extend([
        "",
        "## 一、核心預期差與市場定價盲點",
        f"- **定價位階判定**：**{eg['stance']}**",
        f"- **市場盲點診斷**：{eg['market_blindspot']}",
        f"- **未來兩季唯一勝負手（The Crux）**：{eg['the_crux']}",
        "",
        f"## 二、產業專屬先行 KPI（{ik['business_model_label']}）",
        "| 核心指標 | 目前數值／狀態 | 買方解讀邏輯 |",
        "|---|---|---|",
    ])
    for k in ik["kpis"]:
        lines.append(f"| **{k['name']}** | {k['value']} | {k['read']} |")
    if ik["do_not_misuse"]:
        lines.append("")
        lines.append("**本產業嚴禁誤用指標（防踩雷提醒）：**")
        for b in ik["do_not_misuse"]:
            lines.append(f"- {b}")

    lines.extend(["", "## 三、全球總經與美股供應鏈因果傳導"])
    if dr["tailwinds"]:
        for t in dr["tailwinds"]:
            tag = "直接核心受惠" if t["match_level"] == "direct_ticker" else "商業模式連動"
            exp_note = f"（效期至 {t['expires_at']}）" if t.get("expires_at") else ""
            lines.append(f"- **[順風｜{tag}] {t['label']}**{exp_note}：{t['current_state']}。傳導路徑：{t['transmission']}。先行追蹤：{t['leading_signal']}。")
    if dr["headwinds"]:
        for h in dr["headwinds"]:
            tag = "直接風險暴露" if h["match_level"] == "direct_ticker" else "商業模式敏感"
            exp_note = f"（效期至 {h['expires_at']}）" if h.get("expires_at") else ""
            lines.append(f"- **[逆風｜{tag}] {h['label']}**{exp_note}：{h['current_state']}。傳導路徑：{h['transmission']}。警訊追蹤：{h['leading_signal']}。")
    if not dr["tailwinds"] and not dr["headwinds"]:
        lines.append("- 目前未命中任何有效全球結構驅動因子（屬未分類盲區），請聚焦公司自身產品週期、客戶市占與季報毛利變化。")

    lines.extend(["", "## 四、未來催化劑行事曆與管理層誠信度"])
    if cats:
        lines.append("| 預計日期 | 距離天數 | 關鍵事件 | 核心驗證指標 |")
        lines.append("|---|---:|---|---|")
        for ev in cats[:6]:
            lines.append(f"| {ev['date']} | D-{ev['days_away']} | **{ev['title']}** | {ev['verify_metric']} |")
    else:
        lines.append("- 未來 150 天內尚無登錄之專屬催化劑事件（可於法說／財報前透過 `add_catalyst` 寫入）。")
    lines.append(f"- **管理層歷史兌現紀錄**：{cred['label']}")

    lines.extend(["", "## 五、證偽條件與逃生觸發線（Kill Switches）"])
    for tr in eg["escape_triggers"]:
        lines.append(f"- {tr}")

    dcf = card.get("dcf") or {}
    pe_pos = card.get("pe_pos") or card.get("pe_position") or {}
    pb_pos = card.get("pb_pos") or card.get("pb_position") or {}
    fin = card.get("fin_market") or card.get("financials") or {}
    lines.extend([
        "",
        "<details>",
        "<summary>附錄：量化估值與歷史財報底稿（反推 DCF／河流圖／財務比率校驗）</summary>",
        "",
        f"- **反推 DCF 隱含成長**：{_fmt(_pick(dcf, 'implied', 'implied_g1'), '%')}｜**5 年 PE 分位**：{_fmt(pe_pos.get('pct'), '%', 0)}（現值 {_fmt(_pick(pe_pos, 'pe', 'current'), 'x')}）｜**5 年 PB 分位**：{_fmt(pb_pos.get('pct'), '%', 0)}（現值 {_fmt(_pick(pb_pos, 'pb', 'current'), 'x', 2)}）",
        f"- **歷史財報摘要**：毛利率 {_fmt(_pick(fin, 'gross_margin_q', 'gm'), '%')}｜營益率 {_fmt(_pick(fin, 'op_margin_q', 'opm'), '%')}｜ROE {_fmt(_pick(fin, 'roe_ttm_pct', 'roe'), '%')}｜ROIC {_fmt(_pick(fin, 'roic_approx_pct', 'roic'), '%')}｜本業純度 {_fmt(_pick(fin, 'core_purity_pct', 'op_purity'), '%')}",
        "",
        "</details>",
        "",
        "> 免責聲明：本備忘錄由確定性公開資料與結構化驅動圖譜自動彙整，僅供投資研究與風險檢核參考，不構成任何個別有價證券之買賣推介。",
    ])
    return "\n".join(lines)


# ── 七、全球跨區（美／歐／日／韓）18 大龍頭法說關鍵字外溢引擎 ────────────────

GLOBAL_BELLWETHERS: dict[str, dict[str, Any]] = {
    # ── 美國（US）──
    "NVDA": {
        "name": "NVIDIA", "region": "US", "sector": "AI GPU / 整機架 / CPO",
        "driver_ids": ["hyperscaler_ai_capex", "cpo_silicon_photonics", "tsmc_cowos_capex"],
        "tailwind_codes": ["2330", "3711", "2317", "2382", "3231", "6669", "2383", "6274", "3037", "3189", "3017", "3324", "6805", "3653", "2308", "2059", "3163", "3529"],
        "headwind_codes": [],
        "pos_keywords": ["vera rubin", "rubin", "nvl72", "blackwell", "gb300", "spectrum-x", "cpo", "cowos", "sold out", "insane demand", "800v", "hvdc", "液冷", "放量", "滿載"],
        "neg_keywords": ["delay", "bottleneck", "export control", "oversupply", "digestion", "margin compression", "遞延", "砍單", "庫存調整", "管制衝擊"],
        "transmission": "NVIDIA 機架規格（Vera Rubin / 800V HVDC / Spectrum-X CPO / M9 CCL）與出貨節奏直接主導台積電 3nm/CoWoS、AI ODM、液冷與高階板材營收斜率",
    },
    "AVGO": {
        "name": "Broadcom", "region": "US", "sector": "CSP 自研 XPU ASIC / 高速網通",
        "driver_ids": ["hyperscaler_ai_capex", "cpo_silicon_photonics"],
        "tailwind_codes": ["2330", "3711", "2383", "6274", "2368", "2345", "3037", "3189", "4979"],
        "headwind_codes": [],
        "pos_keywords": ["xpu", "custom ai", "asic", "tomahawk", "1.6t", "cpo", "optical", "multi-generation", "backlog", "自研晶片", "光互連"],
        "neg_keywords": ["customer pause", "cancellation", "inventory correction", "slowdown", "下修", "延後"],
        "transmission": "Broadcom 六大 CSP XPU 與 Tomahawk 交換器放量直接推升台積電先進製程、高層數 PCB/M9 CCL 與高速光模組需求",
    },
    "MSFT": {
        "name": "Microsoft", "region": "US", "sector": "北美雲端巨頭（Azure AI）",
        "driver_ids": ["hyperscaler_ai_capex", "megawatt_wall_power"],
        "tailwind_codes": ["2330", "2382", "6669", "2317", "3017", "2308", "2383", "1519"],
        "headwind_codes": [],
        "pos_keywords": ["capex increase", "azure ai", "capacity constrained", "fairwater", "rubin", "power", "資本支出上修", "算力吃緊"],
        "neg_keywords": ["capex cut", "lease cancellation", "fcf pressure", "slowing ai", "下修資本支出", "退租"],
        "transmission": "Microsoft Azure 資本支出與 Fairwater 機房拉貨決定廣達／緯穎／台達電與散熱廠未來 4 季訂單能見度",
    },
    "AMZN": {
        "name": "Amazon", "region": "US", "sector": "北美雲端巨頭（AWS / Trainium）",
        "driver_ids": ["hyperscaler_ai_capex", "megawatt_wall_power"],
        "tailwind_codes": ["2330", "3661", "6669", "2345", "2383", "2368", "3017", "2308"],
        "headwind_codes": [],
        "pos_keywords": ["trainium", "aws", "capex", "220 billion", "higher capex", "backlog", "custom silicon", "資本支出上調"],
        "neg_keywords": ["capex cut", "fcf negative", "slowdown", "deceleration", "縮減資本支出"],
        "transmission": "AWS Trainium 自研晶片與 $220B+ 資本支出直接連動世芯-KY、緯穎、智邦、台光電與金像電",
    },
    "GOOGL": {
        "name": "Alphabet", "region": "US", "sector": "北美雲端巨頭（Google Cloud / TPU）",
        "driver_ids": ["hyperscaler_ai_capex", "cpo_silicon_photonics"],
        "tailwind_codes": ["2330", "2454", "2382", "2383", "6274", "3017", "3081", "4979"],
        "headwind_codes": [],
        "pos_keywords": ["tpu", "significantly higher", "cloud backlog", "optical", "ocs", "serdes", "gemini", "資本支出續增"],
        "neg_keywords": ["capex moderation", "search cannibalization", "margin squeeze", "放緩資本支出"],
        "transmission": "Google TPU 迭代與光交換（OCS）架構直接拉動聯發科 SerDes/ASIC、台積電、廣達與光通訊鏈",
    },
    "META": {
        "name": "Meta Platforms", "region": "US", "sector": "北美雲端巨頭（MTIA / AI 基礎設施）",
        "driver_ids": ["hyperscaler_ai_capex"],
        "tailwind_codes": ["2330", "6669", "2382", "2383", "2345", "3017", "2059"],
        "headwind_codes": [],
        "pos_keywords": ["mtia", "capex raise", "130 billion", "145 billion", "ai cluster", "liquid cooling", "上修資本支出"],
        "neg_keywords": ["capex cut", "efficiency year", "ad slowdown", "縮減支出"],
        "transmission": "Meta 資本支出區間上修直接帶動緯穎、廣達、智邦與水冷散熱／滑軌出貨",
    },
    "AAPL": {
        "name": "Apple", "region": "US", "sector": "邊緣 AI / 智慧手機生態",
        "driver_ids": ["apple_edge_ai_vs_bom_squeeze", "tsmc_cowos_capex"],
        "tailwind_codes": ["2330", "2317", "3008", "3406", "3376", "4938", "3017", "4958"],
        "headwind_codes": [],
        "pos_keywords": ["iphone 18", "fold", "a20", "2nm", "apple intelligence", "upgrade cycle", "備貨", "拉貨轉強"],
        "neg_keywords": ["china decline", "shipment cut", "bom pressure", "memory cost", "砍單", "出貨下修"],
        "transmission": "Apple A20 2nm 新機與摺疊機備貨牽動台積電、鴻海、大立光、玉晶光與軸承廠新日興稼動率",
    },
    "MU": {
        "name": "Micron Technology", "region": "US", "sector": "記憶體 / HBM4",
        "driver_ids": ["hbm4_memory_supercycle"],
        "tailwind_codes": ["6239", "3711", "8150", "2408", "8299", "3260"],
        "headwind_codes": ["2357", "2353"],
        "pos_keywords": ["hbm4", "sold out", "pricing power", "3:1", "ddr5 shortage", "enterprise ssd", "prepayment", "漲價", "產能售罄"],
        "neg_keywords": ["oversupply", "bit decline", "inventory build", "price drop", "跌價", "供過於求"],
        "transmission": "美光 HBM4 售罄與 3:1 標準 DRAM 產能排擠推升台廠封測與模組報價，同時擠壓 PC/手機品牌 BOM 毛利",
    },
    "VRT": {
        "name": "Vertiv", "region": "US", "sector": "資料中心液冷與電力基建",
        "driver_ids": ["megawatt_wall_power", "hyperscaler_ai_capex"],
        "tailwind_codes": ["3017", "3324", "6805", "3653", "2308", "2301", "6290"],
        "headwind_codes": [],
        "pos_keywords": ["organic orders", "backlog", "liquid cooling", "800v", "book-to-bill", "data center", "訂單翻倍", "液冷"],
        "neg_keywords": ["order cancellation", "project delay", "margin pressure", "訂單放緩", "專案遞延"],
        "transmission": "Vertiv 接單出貨比與液冷／高壓電源指引為奇鋐、雙鴻、富世達、台達電最直接的北美先行指標",
    },
    "GEV": {
        "name": "GE Vernova", "region": "US", "sector": "美國電網變壓器與燃氣渦輪",
        "driver_ids": ["megawatt_wall_power"],
        "tailwind_codes": ["1519", "1513", "1503", "1514", "1609", "2308"],
        "headwind_codes": [],
        "pos_keywords": ["gas turbine", "electrification", "backlog", "transformer", "grid", "slot reservation", "變壓器", "交期拉長"],
        "neg_keywords": ["reservation lapse", "grid delay", "cancellation", "取消預訂", "交期縮短"],
        "transmission": "GE Vernova 122GW 燃氣渦輪與 44–52 個月變壓器長交期直接外溢至台灣重電外銷鏈（華城／中興電／士電／亞力）",
    },
    "TSLA": {
        "name": "Tesla", "region": "US", "sector": "Physical AI / Optimus 人形機器人 / Robotaxi",
        "driver_ids": ["physical_ai_robotics"],
        "tailwind_codes": ["2317", "2308", "2049", "1590", "4583", "2464", "2359", "2395", "1597", "3008"],
        "headwind_codes": [],
        "pos_keywords": ["optimus", "cybercab", "robotaxi", "humanoid", "ai5", "actuator", "dexterous hand", "人形機器人", "量產"],
        "neg_keywords": ["delay", "recall", "ev price war", "margin drop", "量產延後", "價格戰"],
        "transmission": "Tesla Optimus 與 Cybercab 場域落地進度帶動台灣感測、減速機、滾珠螺桿與工控電腦供應鏈",
    },
    # ── 歐洲（EU）──
    "ASML": {
        "name": "ASML Holding", "region": "EU", "sector": "荷蘭 EUV / High-NA 曝光機龍頭",
        "driver_ids": ["asml_wfe_semicap_cycle", "tsmc_cowos_capex"],
        "tailwind_codes": ["3680", "6196", "3413", "2404", "6139", "1560", "3131", "3583", "2330"],
        "headwind_codes": [],
        "pos_keywords": ["euv", "high na", "net bookings", "capacity", "price increase", "2028", "2030", "提價", "擴產", "訂單創高"],
        "neg_keywords": ["booking miss", "china restriction", "pushout", "guidance cut", "訂單不如預期", "出口管制加嚴", "下修財測"],
        "transmission": "ASML EUV 新增訂單、擴產幅度與提價策略領先台積電設備與耗材供應鏈（家登／帆宣／漢唐／中砂）2–4 季",
    },
    "ENR.DE": {
        "name": "Siemens Energy", "region": "EU", "sector": "德國電網設備與燃氣發電",
        "driver_ids": ["megawatt_wall_power"],
        "tailwind_codes": ["1519", "1513", "1503", "1514", "2308"],
        "headwind_codes": [],
        "pos_keywords": ["grid technologies", "book-to-bill", "backlog", "transformer", "hvdc", "gas services", "電網積壓訂單"],
        "neg_keywords": ["wind loss", "order decline", "margin warning", "訂單下滑"],
        "transmission": "Siemens Energy 歐美電網 48–56 個月交期與 €51B+ 電網積壓訂單印證全球重電賣方市場延續",
    },
    "MAERSK-B.CO": {
        "name": "A.P. Moller - Maersk", "region": "EU", "sector": "丹麥全球貨櫃航運指標",
        "driver_ids": ["global_shipping_overcapacity"],
        "tailwind_codes": ["2603", "2609", "2615"],
        "headwind_codes": [],
        "pos_keywords": ["freight rate surge", "red sea disruption", "rerouting", "guidance raise", "運價大漲", "繞道延長"],
        "neg_keywords": ["red sea return", "suez return", "overcapacity", "falling freight", "earnings hit", "new vessels", "紅海復航", "運力過剩", "運價下跌"],
        "transmission": "Maersk 對紅海／蘇伊士航線恢復與新船過剩的定調直接決定長榮、陽明、萬海未來 2–4 季運價與毛利方向",
    },
    # ── 日本（JP）──
    "8035.T": {
        "name": "Tokyo Electron (TEL)", "region": "JP", "sector": "日本半導體前段與封裝設備",
        "driver_ids": ["asml_wfe_semicap_cycle", "tsmc_cowos_capex"],
        "tailwind_codes": ["3131", "3583", "6187", "3413", "2404", "3680", "1560"],
        "headwind_codes": [],
        "pos_keywords": ["wfe", "30%", "hbm", "advanced packaging", "bonding", "2027", "2028", "設備需求強勁", "擴產"],
        "neg_keywords": ["wfe decline", "capex freeze", "china slowdown", "需求放緩", "凍結擴產"],
        "transmission": "東京威力科創 WFE 展望與先進封裝鍵合設備訂單直接驗證台灣濕製程與先進封裝設備鏈景氣",
    },
    "6981.T": {
        "name": "Murata Manufacturing (村田製作所)", "region": "JP", "sector": "日本全球 MLCC 被動元件霸主",
        "driver_ids": ["jp_kr_mlcc_capacity_wall"],
        "tailwind_codes": ["2327", "2492", "6173", "3026", "6127"],
        "headwind_codes": [],
        "pos_keywords": ["bb ratio", "1.3", "ai server", "mlcc", "shortage", "price hike", "full utilization", "高容", "產能滿載", "轉單"],
        "neg_keywords": ["utilization drop", "inventory adjustment", "price cut", "稼動率下滑", "跌價"],
        "transmission": "村田 BB Ratio 逾 1.2 且產能全力傾斜 AI 特規 MLCC 時，中階車規／消費定價權與轉單效應直接外溢至國巨、華新科、信昌電",
    },
    "6857.T": {
        "name": "Advantest (愛德萬測試)", "region": "JP", "sector": "日本 AI GPU / HBM 測試機霸主",
        "driver_ids": ["asml_wfe_semicap_cycle", "hbm4_memory_supercycle"],
        "tailwind_codes": ["6223", "6515", "6510", "3711", "6239", "2449"],
        "headwind_codes": [],
        "pos_keywords": ["soc tester", "hbm4", "test time", "rubin", "guidance raise", "測試時間拉長", "上修財測"],
        "neg_keywords": ["order peak", "tester slowdown", "inventory digestion", "訂單見頂"],
        "transmission": "愛德萬 SoC/HBM4 測試機放量與測試時間拉長，直接拉動台灣探針卡與測試介面（旺矽／穎崴／精測／京元電）",
    },
    # ── 韓國（KR）──
    "000660.KS": {
        "name": "SK Hynix (SK 海力士)", "region": "KR", "sector": "韓國 HBM4 全球龍頭（市占 ~62%）",
        "driver_ids": ["hbm4_memory_supercycle"],
        "tailwind_codes": ["2330", "3711", "6239", "6223", "6515", "8150", "8299", "2408"],
        "headwind_codes": ["2357", "2353"],
        "pos_keywords": ["hbm4", "hbm4e", "sold out", "2027", "2028", "base die", "tsmc", "prepayment", "產能售罄", "漲價"],
        "neg_keywords": ["yield issue", "oversupply", "price decline", "capex cut", "良率瓶頸", "報價反轉"],
        "transmission": "SK 海力士 HBM4 邏輯基底交由台積電代工，且產能鎖至 2027–2028 排擠標準 DRAM，同步利多台積電／力成／測試介面與記憶體模組",
    },
    "005930.KS": {
        "name": "Samsung Electronics (三星電子)", "region": "KR", "sector": "韓國記憶體／晶圓代工／手機綜合龍頭",
        "driver_ids": ["hbm4_memory_supercycle", "apple_edge_ai_vs_bom_squeeze"],
        "tailwind_codes": ["6239", "2408", "8299", "3260", "2330"],
        "headwind_codes": ["2357", "2353"],
        "pos_keywords": ["memory shortage", "dram price", "hbm4", "record profit", "2027", "記憶體缺貨", "漲價"],
        "neg_keywords": ["foundry delay", "smartphone headwind", "job cut", "layoff", "手機逆風", "裁員", "代工良率"],
        "transmission": "三星記憶體漲價與 2027 配額鎖定支撐記憶體報價週期；其晶圓代工與手機逆風則反襯台積電先進製程獨大地位",
    },
}

_NEGATION_PREFIXES = (
    "no ", "not ", "never ", "without ", "no sign of ", "haven't seen ", "have not seen ",
    "did not see ", "don't see ", "do not see ", "尚未看到", "未見", "沒有", "並無", "不會", "不見", "並非",
)


def list_global_bellwethers(region: str | None = None) -> list[dict[str, Any]]:
    """列出全球美／歐／日／韓 18 大指標龍頭與台股供應鏈映射清單。"""
    reg = str(region or "").strip().upper()
    out: list[dict[str, Any]] = []
    for tk, info in GLOBAL_BELLWETHERS.items():
        if reg and info["region"] != reg:
            continue
        out.append({
            "ticker": tk,
            "name": info["name"],
            "region": info["region"],
            "sector": info["sector"],
            "driver_ids": list(info["driver_ids"]),
            "tailwind_codes": list(info["tailwind_codes"]),
            "headwind_codes": list(info["headwind_codes"]),
            "transmission": info["transmission"],
        })
    return out


def analyze_global_bellwether_transcript(
    ticker: str,
    text: str,
    *,
    today: dt.date | None = None,
    catalyst_path: Path = CATALYST_FILE,
    auto_log_catalyst: bool = False,
) -> dict[str, Any]:
    """解析全球指標龍頭（美／歐／日／韓）法說會或財報原文，帶否定詞防護自動判定對台股供應鏈之順逆風外溢。"""
    tk = str(ticker or "").strip().upper()
    if len(tk) >= 2 and tk not in GLOBAL_BELLWETHERS:
        # 允許用公司簡稱模糊匹配（如 ASML / MURATA / MAERSK / HYNIX / TEL）
        for k, v in GLOBAL_BELLWETHERS.items():
            if tk in k or tk in v["name"].upper():
                tk = k
                break
    if tk not in GLOBAL_BELLWETHERS:
        return {"ok": False, "error": f"尚未收錄全球龍頭代號：{ticker!r}（支援 {len(GLOBAL_BELLWETHERS)} 家美歐日韓指標企業）"}

    info = GLOBAL_BELLWETHERS[tk]
    raw = str(text or "").strip()
    if not raw:
        return {"ok": False, "error": "請提供法說會摘要、財報新聞稿或逐字稿內容"}

    sentences = [s.strip() for s in re.split(r"[。！？.!?\n;；]+", raw) if s.strip()]
    pos_hits: list[dict[str, str]] = []
    neg_hits: list[dict[str, str]] = []

    for sent in sentences:
        low = sent.lower()
        neg_spans: list[tuple[int, int]] = []
        for kw in info["neg_keywords"]:
            kl = kw.lower()
            idx = low.find(kl)
            if idx != -1:
                neg_spans.append((idx, idx + len(kl)))
                win = low[max(0, idx - 24):idx]
                if any(neg in win for neg in _NEGATION_PREFIXES):
                    # 例如 "no WFE decline" / "尚未看到需求放緩" → 否定負面詞視為正向確認！
                    pos_hits.append({"keyword": f"排除負面({kw})", "snippet": sent[:160]})
                else:
                    neg_hits.append({"keyword": kw, "snippet": sent[:160]})
        for kw in info["pos_keywords"]:
            kl = kw.lower()
            start = 0
            while True:
                idx = low.find(kl, start)
                if idx == -1:
                    break
                end = idx + len(kl)
                if any(idx >= ns and end <= ne for ns, ne in neg_spans):
                    start = end
                    continue
                win = low[max(0, idx - 24):idx]
                if any(neg in win for neg in _NEGATION_PREFIXES):
                    neg_hits.append({"keyword": f"否定({kw})", "snippet": sent[:160]})
                else:
                    pos_hits.append({"keyword": kw, "snippet": sent[:160]})
                break

    # 去重關鍵字計分
    pos_unique = len({h["keyword"] for h in pos_hits})
    neg_unique = len({h["keyword"] for h in neg_hits})
    net_score = pos_unique - neg_unique

    if pos_unique == 0 and neg_unique == 0:
        direction = "neutral_no_signal"
        direction_label = "中性／未命中核心外溢關鍵字（建議檢視原文或補充指引數字）"
        tw_beneficiaries: list[str] = []
        tw_pressured: list[str] = []
    elif net_score >= 1:
        direction = "tailwind_boost"
        direction_label = f"正向外溢強化（命中 {pos_unique} 項多方驗證 vs {neg_unique} 項負面警訊）"
        tw_beneficiaries = list(info["tailwind_codes"])
        tw_pressured = list(info["headwind_codes"])
    elif net_score <= -1:
        direction = "headwind_shock"
        direction_label = f"負向衝擊警戒（命中 {neg_unique} 項逆風警訊 vs {pos_unique} 項正向訊號）"
        # 當原本的順風龍頭釋出負向警訊時，原本的順風受惠股轉為承壓，而原受漲價/供給吃緊壓抑的下游則轉為潛在受惠
        tw_beneficiaries = sorted(info["headwind_codes"])
        tw_pressured = sorted(info["tailwind_codes"])
    else:
        direction = "mixed_divergence"
        direction_label = f"多空分歧（正向 {pos_unique} 項 vs 負向 {neg_unique} 項，須以台廠月營收與毛利二次確認）"
        tw_beneficiaries = list(info["tailwind_codes"][:6])
        tw_pressured = list(info["headwind_codes"])

    logged_cat = None
    if auto_log_catalyst and direction in ("tailwind_boost", "headwind_shock"):
        ref_day = today or dt.date.today()
        target_codes = (tw_beneficiaries if direction == "tailwind_boost" else tw_pressured)[:8]
        tag = "正向外溢" if direction == "tailwind_boost" else "逆風警戒"
        logged_cat = add_catalyst(
            date=ref_day.isoformat(),
            title=f"[{info['region']}龍頭法說｜{tag}] {tk} {info['name']} 外溢事件",
            codes=target_codes,
            verify_metric=f"核對台廠次月營收與毛利率是否反映：{info['transmission'][:80]}",
            source=f"global_bellwether:{tk}",
            path=catalyst_path,
        )

    return {
        "ok": True,
        "ticker": tk,
        "name": info["name"],
        "region": info["region"],
        "sector": info["sector"],
        "driver_ids": list(info["driver_ids"]),
        "direction": direction,
        "direction_label": direction_label,
        "pos_signal_count": pos_unique,
        "neg_signal_count": neg_unique,
        "taiwan_beneficiaries": tw_beneficiaries,
        "taiwan_pressured": tw_pressured,
        "transmission_mechanism": info["transmission"],
        "pos_evidence": pos_hits[:5],
        "neg_evidence": neg_hits[:5],
        "logged_catalyst": logged_cat,
    }
