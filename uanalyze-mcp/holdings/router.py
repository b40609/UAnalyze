"""UAnalyze 4.0 動態情境策略路由器（Phase B 核心：Regime-to-Playbook Router）。

核心職能（對齊設計稿第四節與 Claude 內部工程師 Routing ＋ Seeing like an Agent 方法論）：
1. 讀取五維全景市場體制快照（regime.py），確定性路由當下最配適的優分析劇本（P1～P6 / P0）
   與日曆疊加次劇本，同時明確封鎖／警示當下會誤導的陷阱模組。
2. 解除 25 檔固定池限制：直接於本機 market.db（約 1,989 檔上市櫃）毫秒級執行當前啟用模組交集，
   並全數通過 `ontology.screen_with_perturbation` 輸出「通過清單＋收緊/標準/放寬三檔梯度＋差一項遺珠 Near-Misses＋全池分位數」。
3. 強制附帶 Thariq Shihipar 風格之「盲點巡查三欄（已知事實／已知缺口／未知傳染風險）」，
   並保留 `--override P1..P6` 讓使用者自由切換劇本對照。

嚴格遵守：零買賣推介用語、零 LaTeX 數學語法、100% 確定性計算。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import statistics
import sys
from typing import Any

from .crash import TECH_UPSTREAM_INDUSTRIES, compute_crash_ranking
from .ontology import classify_business_model, screen_with_perturbation
from .regime import compute_regime_snapshot
from .store import Store

DISCLAIMER = (
    "免責聲明：本情境策略路由與全市場篩選結果完全由本機官方公開數據與客觀量化條件產出，"
    "僅供研究工作流分流與歷史條件對照，不構成任何買進、賣出或個人化投資建議。"
)

# ── 六大實戰劇本 ＋ 常態基準定義（對齊優分析 40 套方法庫） ───────────────────

PLAYBOOKS: dict[str, dict[str, Any]] = {
    "P1": {
        "id": "P1",
        "name": "高原期急殺／恐慌去槓桿劇本",
        "trigger_desc": "實體景氣仍在綠～紅燈擴張，但大盤自高點急殺 <= -9%／-18%、Jump Model 進入急殺或 VIX 飆高（>= 25）。",
        "active_modules": [
            "M3 崩盤反彈統計（歷次大崩盤 >= 75% 勝率且排除單次極端扭曲之科技上游股）",
            "反推 DCF 恐慌錯殺篩選（基本面營收仍強、股價急殺拉低隱含成長率與本益比）",
            "合約負債＋關鍵分點逆勢承接檢驗（確認長單未取消且聰明資金逢低承接）",
        ],
        "blocked_traps": [
            {
                "module": "純均線多頭排列／創波段新高順勢濾網",
                "why": "系統性去槓桿急殺段全面破線，順勢濾網會篩出 0 檔或只剩防禦電信股，錯失歷史高彈性反彈主力。",
            },
            {
                "module": "無差別抄底低價跌深股（股價 < 20 元且營收年減）",
                "why": "真基本面衰退地雷常偽裝成跌深反彈股，必須以營收正成長＋股價底線隔離。",
            },
        ],
        "param_adjustments": [
            "資金節奏對照大盤三分刻度（-9% 第 1 段、-18% 第 2 段、-27% 第 3 段）",
            "個股評估優先對比「抗跌高估平庸股 vs 跌深高彈性上游好股」（方法庫第 2 節）",
            "DCF 壓力測試自動加計體制風險溢酬（+0.5%～+1.0% WACC）檢驗安全邊際",
        ],
    },
    "P2": {
        "id": "P2",
        "name": "景氣衰退／長空清庫存劇本",
        "trigger_desc": "國發會景氣對策信號落入黃藍／藍燈（<= 22 分）或大盤深幅回撤 <= -22% 進入長空修正。",
        "active_modules": [
            "存貨循環六階段（鎖定階段 5 快速去化 → 階段 6 見底修復）",
            "作弊工具左側版（存銷比見頂反轉向下＋庫存水位偏低＋營收止跌）",
            "資產負債表防禦篩選（低 PB 淨值比、正現金流、高現金殖利率抗震標竿）",
        ],
        "blocked_traps": [
            {
                "module": "帳面低本益比（PE）與超過 3 個月未更新之舊法人預估",
                "why": "衰退初期法人尚未下修盈餘，帳面低 Forward PE 實為「獲利下修前夕」之經典價值陷阱！",
            },
            {
                "module": "單純以高峰年 EPS 正推 DCF",
                "why": "景氣下行期獲利可能腰斬，循環股須改用近 5 年完整循環平均本業 EPS 反推。",
            },
        ],
        "param_adjustments": [
            "DCF 折現率自動加計信用與流動性溢酬 +1.5%（基準 10% → 11.5%）",
            "估值主尺由 PE 切換為「近 5 年 PB 淨值比下緣 ＋ 自由現金流防禦力」",
        ],
    },
    "P3": {
        "id": "P3",
        "name": "月營收密集開獎劇本（1～10 日）",
        "trigger_desc": "每月 1～10 號法定月營收公告密集期，最新單月與累計硬數據全面翻牌。",
        "active_modules": [
            "營收快報雙成長條件（單月 YoY 與累計 YoY 同步高成長，排除一次性波動）",
            "細產業族群集體加速雷達（同產業 >= 3 家高成長驗證族群性而非單一事件）",
            "持股累計營收進度檢驗（提防連續落後季節性常模引發法人下修）",
        ],
        "blocked_traps": [
            {
                "module": "只看單月營收暴衝卻忽略合約負債與族群性",
                "why": "營建交屋或單一大案認列易造成單月暴衝但後續斷層，須交叉確認累計營收與合約負債。",
            },
        ],
        "param_adjustments": [
            "月營收權重提高，優先檢核單月年增是否高於累計年增（成長加速斜率）",
        ],
    },
    "P4": {
        "id": "P4",
        "name": "季報翻牌與三率重估劇本",
        "trigger_desc": "年報（3/31）、Q1（5/15）、Q2（8/14）、Q3（11/14）財報全數出爐前後窗口。",
        "active_modules": [
            "訂單能見度與存銷比健康度（存貨擴張但存銷比持平或下降＝真拉貨）",
            "營業費用飛輪與三率檢驗（毛利率／營益率擴張、排除業外佔比 > 20% 假獲利）",
            "全市場最新評價重算（以最新季報 EPS 刷新本益比與同產業中位數基準）",
        ],
        "blocked_traps": [
            {
                "module": "只看存貨大增卻不看存銷比方向",
                "why": "存貨大增且存銷比同步走升屬「庫存堆積警戒（階段 3）」，不可混入健康備貨名單。",
            },
        ],
        "param_adjustments": [
            "全面切換至最新一季財報數據，11 月下旬 Q3 出爐後同步啟動明年預估基期對照",
        ],
    },
    "P5": {
        "id": "P5",
        "name": "財報空窗／擴產築底與作夢劇本",
        "trigger_desc": "11/26～隔年 3/14 長達 3.5～4.5 個月無新季報窗口，市場由前瞻敘事與籌碼主導。",
        "active_modules": [
            "資本支出循環＋長短期合約負債預付款鎖定（卡位明年產能釋放）",
            "月營收動能＋外資／投信連續 20 日籌碼集中追蹤",
            "規格升級與產業領先 RRG 族群交叉檢驗",
        ],
        "blocked_traps": [
            {
                "module": "死守已過時 3 個月之舊季報靜態毛利率微降",
                "why": "擴產初期折舊壓抑毛利 1～2 點屬過渡現象，應並看 OCF／EBITDA 與前瞻訂單。",
            },
        ],
        "param_adjustments": [
            "拉高前瞻動能（月營收加速、法人 20 日動向、領先產業 RRG）觀察比重",
        ],
    },
    "P6": {
        "id": "P6",
        "name": "景氣過熱＋拉積盤寬度背離劇本",
        "trigger_desc": "國發會景氣紅燈高檔，加權指數撐在高位但站上 20MA 比例偏低或櫃買明顯落後（Pink Zone 背離）。",
        "active_modules": [
            "賣出時機與利多出盡檢驗（營收高點但存銷比翻升、反推 DCF 隱含成長 > 30%）",
            "高現金殖利率＋合理本益比＋外資實際買超防禦標竿",
            "組合共振 X 光檢核（檢視 ENB 有效獨立押注數是否偏低、避免假分散）",
        ],
        "blocked_traps": [
            {
                "module": "在營收與毛利率雙創歷史新高時追高高 PE 景氣循環股",
                "why": "景氣高原末升段權值股掩護出貨，高估值邊際安全邊際極薄。",
            },
        ],
        "param_adjustments": [
            "收緊估值門檻（本益比上限下調、反推 DCF 安全邊際要求提高、WACC +0.5%）",
        ],
    },
    "P0": {
        "id": "P0",
        "name": "穩健多頭成長輪動劇本（常態基準）",
        "trigger_desc": "景氣平穩擴張、大盤未觸及急殺門檻且市場寬度健康無顯著背離。",
        "active_modules": [
            "成長與評價平衡篩選（累計營收雙位數成長＋合理本益比＋外資 20 日買超）",
            "RRG 領先與改善象限強勢細產業聚焦",
            "ROIC 護城河與反推 DCF 隱含成長基準檢核",
        ],
        "blocked_traps": [
            {
                "module": "忽略商業模式差異套用單一 PE 門檻",
                "why": "高護城河成長股與大宗景氣循環股估值邏輯截然不同，須先過商業模式本體論適配器。",
            },
        ],
        "param_adjustments": [
            "採用標準參數定錨（WACC 10%、永續 2%），並持續透過門檻 ±20% 梯度檢視遺珠",
        ],
    },
}


# ── 一、確定性劇本路由判斷 ────────────────────────────────────────────────────

def route_playbooks(
    snapshot: dict[str, Any],
    *,
    override_playbook: str | None = None,
) -> dict[str, Any]:
    """依據五維全景快照決定主劇本、日曆疊加次劇本與封鎖陷阱清單。"""
    syn = snapshot["synthesis"]
    dims = snapshot["dimensions"]
    cal = dims["4_calendar"]
    rc = syn["regime_code"]

    # 1. 決定系統自動判定之主劇本
    if rc == "RECESSION_BEAR":
        auto_primary = "P2"
    elif rc in ("PLATEAU_SHARP_PULLBACK", "BEAR_PULLBACK"):
        auto_primary = "P1"
    elif rc == "OVERHEATED_DIVERGENCE":
        auto_primary = "P6"
    else:
        auto_primary = "P0"

    # 2. 日曆疊加次劇本（與主劇本並存，不互相抹除！）
    overlays: list[str] = []
    if cal["monthly_window"]["id"] == "REVENUE_WINDOW":
        overlays.append("P3")
    ew_id = cal["earnings_window"]["id"]
    if ew_id in ("ANNUAL_REPORT_WINDOW", "Q1_REPORT_WINDOW", "Q2_REPORT_WINDOW", "Q3_REPORT_WINDOW"):
        overlays.append("P4")
    elif ew_id == "EARNINGS_VACUUM":
        overlays.append("P5")

    # 3. 允許使用者手動覆寫對照
    overridden = False
    primary_id = auto_primary
    if override_playbook:
        op = override_playbook.strip().upper()
        if op in PLAYBOOKS:
            primary_id = op
            overridden = (op != auto_primary)
            overlays = [x for x in overlays if x != primary_id]

    primary = PLAYBOOKS[primary_id]
    overlay_objs = [PLAYBOOKS[x] for x in overlays]

    # 彙整所有封鎖陷阱
    blocked = list(primary["blocked_traps"])
    for ov in overlay_objs:
        for bt in ov["blocked_traps"]:
            if bt["module"] not in {x["module"] for x in blocked}:
                blocked.append(bt)

    return {
        "auto_primary_id": auto_primary,
        "primary_id": primary_id,
        "overridden": overridden,
        "primary": primary,
        "overlay_ids": overlays,
        "overlays": overlay_objs,
        "blocked_traps": blocked,
        "dynamic_wacc_pct": round(10.0 + (syn.get("wacc_adj_pct") or 0.0), 1),
        "rationale": (
            f"系統依五維體制「{syn['regime_label']}」自動路由至 **{auto_primary}（{PLAYBOOKS[auto_primary]['name']}）**"
            + (f"，並已依指定覆寫切換為 **{primary_id}（{primary['name']}）** 對照" if overridden else "")
            + (f"；同步疊加日曆劇本：{' ＋ '.join(f'{x}({PLAYBOOKS[x]['name']})' for x in overlays)}。" if overlays else "。")
        ),
    }


# ── 二、全市場資料池組裝與劇本篩選執行（零外網、毫秒級） ───────────────────────

def _load_full_market_universe(store: Store) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """從本機 market.db 組裝全市場 4 碼上市櫃寬表（營收、PE/PB/殖利率、20 日法人、近期漲跌幅、季財報）。"""
    rev_date = store.latest_date("revenue")
    per_date = store.latest_date("per")
    names = store.names()

    rev_map: dict[str, dict[str, Any]] = {}
    if rev_date:
        for r in store.db.execute("SELECT code, revenue, yoy, mom, cum_yoy, industry FROM revenue WHERE date=?", (rev_date,)):
            rev_map[r["code"]] = dict(r)

    per_map: dict[str, dict[str, Any]] = {}
    if per_date:
        for r in store.db.execute("SELECT code, pe, pb, yield FROM per WHERE date=?", (per_date,)):
            per_map[r["code"]] = dict(r)

    insti_dates = [r[0] for r in store.db.execute("SELECT DISTINCT date FROM insti ORDER BY date DESC LIMIT 20")]
    f20_map: dict[str, float] = {}
    t20_map: dict[str, float] = {}
    if insti_dates:
        for r in store.db.execute(
            "SELECT code, SUM(foreign_net) AS fn, SUM(trust) AS tn FROM insti WHERE date>=? GROUP BY code",
            (insti_dates[-1],),
        ):
            f20_map[r["code"]] = round(float(r["fn"] or 0.0), 1)
            t20_map[r["code"]] = round(float(r["tn"] or 0.0), 1)

    # 最新收盤價與近 20 日漲跌幅（優先用 market_quotes，次用 crash_prices）
    q_dates = [r[0] for r in store.db.execute("SELECT DISTINCT date FROM market_quotes ORDER BY date")]
    px_now: dict[str, float] = {}
    ret20_map: dict[str, float] = {}
    if q_dates:
        last_q = q_dates[-1]
        for r in store.db.execute("SELECT code, close FROM market_quotes WHERE date=? AND close>0", (last_q,)):
            px_now[r["code"]] = float(r["close"])
        if len(q_dates) >= 5:
            ref_q = q_dates[-20] if len(q_dates) >= 20 else q_dates[0]
            for r in store.db.execute("SELECT code, close FROM market_quotes WHERE date=? AND close>0", (ref_q,)):
                c = r["code"]
                if c in px_now and r["close"] > 0:
                    ret20_map[c] = round((px_now[c] / float(r["close"]) - 1.0) * 100.0, 2)
    else:
        cp_last = store.latest_date("crash_prices")
        if cp_last:
            for r in store.db.execute("SELECT code, close FROM crash_prices WHERE date=? AND close>0", (cp_last,)):
                px_now[r["code"]] = float(r["close"])

    # 本機已抓取之季財報補充（合約負債季增與存銷比方向）
    fin_latest: dict[str, dict[str, Any]] = {}
    fin_codes = [r[0] for r in store.db.execute("SELECT DISTINCT code FROM fin")]
    for c in fin_codes:
        frows = store.series("fin", c, 5)
        if len(frows) >= 2:
            last, prev = frows[-1], frows[-2]
            cl_qoq = (
                round((last["contract_liab"] - prev["contract_liab"]) / prev["contract_liab"] * 100.0, 1)
                if (last.get("contract_liab") is not None and prev.get("contract_liab"))
                else None
            )
            inv_r_now = round(last["inventory"] / last["revenue"], 2) if (last.get("inventory") and last.get("revenue")) else None
            inv_r_prev = round(prev["inventory"] / prev["revenue"], 2) if (prev.get("inventory") and prev.get("revenue")) else None
            inv_chg = round(inv_r_now - inv_r_prev, 2) if (inv_r_now is not None and inv_r_prev is not None) else None
            fin_latest[c] = {"quarter": last["date"], "cl_qoq": cl_qoq, "inv_sales": inv_r_now, "inv_sales_qoq": inv_chg}

    all_codes = sorted(c for c in (set(rev_map) | set(per_map)) if len(c) == 4 and c.isdigit())
    universe = []
    for c in all_codes:
        rv = rev_map.get(c) or {}
        pm = per_map.get(c) or {}
        fn = fin_latest.get(c) or {}
        nm = names.get(c) or {}
        ind = rv.get("industry") or "未分類"
        bm = classify_business_model(c, ind)
        yoy = rv.get("yoy")
        cum_yoy = rv.get("cum_yoy")
        # 營收加速斜率（單月年增 - 累計年增）
        rev_accel = round(yoy - cum_yoy, 1) if (yoy is not None and cum_yoy is not None) else None
        universe.append({
            "code": c,
            "name": (nm.get("name") or c).rstrip("*"),
            "market": nm.get("market") or "",
            "industry": ind,
            "business_model": bm["label"],
            "business_model_id": bm["id"],
            "price": px_now.get(c),
            "ret_20d": ret20_map.get(c),
            "yoy": round(yoy, 1) if yoy is not None else None,
            "cum_yoy": round(cum_yoy, 1) if cum_yoy is not None else None,
            "rev_accel": rev_accel,
            "pe": round(pm["pe"], 1) if pm.get("pe") is not None else None,
            "pb": round(pm["pb"], 2) if pm.get("pb") is not None else None,
            "yield": round(pm["yield"], 2) if pm.get("yield") is not None else None,
            "foreign_20d": f20_map.get(c),
            "trust_20d": t20_map.get(c),
            "cl_qoq": fn.get("cl_qoq"),
            "inv_sales": fn.get("inv_sales"),
            "inv_sales_qoq": fn.get("inv_sales_qoq"),
            "is_tech_upstream": ind in TECH_UPSTREAM_INDUSTRIES,
        })

    meta = {
        "universe_size": len(universe),
        "rev_date": rev_date,
        "per_date": per_date,
        "quote_date": q_dates[-1] if q_dates else None,
        "insti_days": len(insti_dates),
        "fin_covered_codes": len(fin_latest),
    }
    return universe, meta


def _playbook_rules(playbook_id: str) -> tuple[str, list[dict[str, Any]], str]:
    """回傳各劇本對應的全市場本機量化篩選規則（交由 screen_with_perturbation 執行）。"""
    if playbook_id == "P1":
        return (
            "P1 急殺恐慌錯殺基本面篩選（高營收成長 × 合理估值 × 股價門檻 × 非長期轉空）",
            [
                {"key": "cum_yoy", "label": "累計營收年增", "op": ">=", "threshold": 20.0, "unit": "%"},
                {"key": "yoy", "label": "單月營收年增", "op": ">=", "threshold": 15.0, "unit": "%"},
                {"key": "pe", "label": "本益比上限", "op": "<=", "threshold": 22.0, "unit": "倍", "positive_only": True},
                {"key": "price", "label": "最低股價防呆", "op": ">=", "threshold": 30.0, "unit": "元"},
            ],
            "cum_yoy",
        )
    if playbook_id == "P2":
        return (
            "P2 衰退防禦左側篩選（低淨值比下緣 × 高現金殖利率 × 營收抗衰退）",
            [
                {"key": "pb", "label": "股價淨值比上限", "op": "<=", "threshold": 1.3, "unit": "倍", "positive_only": True},
                {"key": "yield", "label": "現金殖利率下限", "op": ">=", "threshold": 4.5, "unit": "%"},
                {"key": "cum_yoy", "label": "累計營收抗衰退", "op": ">=", "threshold": 0.0, "unit": "%"},
                {"key": "price", "label": "最低股價防呆", "op": ">=", "threshold": 20.0, "unit": "元"},
            ],
            "yield",
        )
    if playbook_id == "P3":
        return (
            "P3 月營收雙成長加速篩選（單月與累計雙高成長 × 營收正加速 × 合理估值）",
            [
                {"key": "yoy", "label": "單月營收年增", "op": ">=", "threshold": 25.0, "unit": "%"},
                {"key": "cum_yoy", "label": "累計營收年增", "op": ">=", "threshold": 15.0, "unit": "%"},
                {"key": "rev_accel", "label": "營收加速差(單月-累計)", "op": ">=", "threshold": 5.0, "unit": "%"},
                {"key": "pe", "label": "本益比上限", "op": "<=", "threshold": 28.0, "unit": "倍", "positive_only": True},
            ],
            "yoy",
        )
    if playbook_id == "P4":
        return (
            "P4 季報重估與成長品質篩選（營收雙增 × 合理 PE × 外資近 20 日買超）",
            [
                {"key": "cum_yoy", "label": "累計營收年增", "op": ">=", "threshold": 15.0, "unit": "%"},
                {"key": "yoy", "label": "單月營收年增", "op": ">=", "threshold": 10.0, "unit": "%"},
                {"key": "pe", "label": "本益比上限", "op": "<=", "threshold": 22.0, "unit": "倍", "positive_only": True},
                {"key": "foreign_20d", "label": "外資近 20 日買超", "op": ">=", "threshold": 500.0, "unit": "張"},
            ],
            "cum_yoy",
        )
    if playbook_id == "P5":
        return (
            "P5 財報空窗籌碼與前瞻動能篩選（外資＋投信同步買超 × 營收高成長）",
            [
                {"key": "cum_yoy", "label": "累計營收年增", "op": ">=", "threshold": 15.0, "unit": "%"},
                {"key": "foreign_20d", "label": "外資近 20 日買超", "op": ">=", "threshold": 500.0, "unit": "張"},
                {"key": "trust_20d", "label": "投信近 20 日買超", "op": ">=", "threshold": 100.0, "unit": "張"},
                {"key": "pe", "label": "本益比上限", "op": "<=", "threshold": 30.0, "unit": "倍", "positive_only": True},
            ],
            "trust_20d",
        )
    if playbook_id == "P6":
        return (
            "P6 過熱背離期防禦品質篩選（高現金殖利率 × 保守 PE × 營收穩健 × 外資買超）",
            [
                {"key": "yield", "label": "現金殖利率下限", "op": ">=", "threshold": 4.0, "unit": "%"},
                {"key": "pe", "label": "保守本益比上限", "op": "<=", "threshold": 16.0, "unit": "倍", "positive_only": True},
                {"key": "cum_yoy", "label": "累計營收年增", "op": ">=", "threshold": 5.0, "unit": "%"},
                {"key": "foreign_20d", "label": "外資近 20 日買超", "op": ">=", "threshold": 300.0, "unit": "張"},
            ],
            "yield",
        )
    # P0 常態穩健多頭
    return (
        "P0 穩健多頭成長輪動篩選（營收雙位數成長 × 合理估值 × 外資 20 日買超）",
        [
            {"key": "cum_yoy", "label": "累計營收年增", "op": ">=", "threshold": 15.0, "unit": "%"},
            {"key": "pe", "label": "本益比上限", "op": "<=", "threshold": 24.0, "unit": "倍", "positive_only": True},
            {"key": "foreign_20d", "label": "外資近 20 日買超", "op": ">=", "threshold": 300.0, "unit": "張"},
            {"key": "price", "label": "最低股價防呆", "op": ">=", "threshold": 25.0, "unit": "元"},
        ],
        "cum_yoy",
    )


def _blind_spot_audit(snapshot: dict[str, Any], meta: dict[str, Any], routing: dict[str, Any]) -> dict[str, list[str]]:
    """Thariq Shihipar 盲點巡查三欄：已知事實 / 已知缺口 / 未知傳染風險。"""
    dims = snapshot["dimensions"]
    syn = snapshot["synthesis"]
    known_facts = [
        f"五維體制基準日 {snapshot['asof_date']}：{syn['regime_label']}（壓力分 {syn['stress_score']}/100）。",
        f"全市場公開掃描涵蓋 {meta['universe_size']} 檔上市櫃普通股（月營收 {meta['rev_date']}、評價 {meta['per_date']}、法人 {meta['insti_days']} 交易日）。",
        f"已套用商業模式本體論適配器與 ±20% 門檻梯度＋Near-Misses 遺珠探針。",
    ]
    known_gaps: list[str] = []
    if not dims["1_macro"]["ndc"].get("available"):
        known_gaps.append("本機尚未同步國發會景氣對策信號（請執行 python -X utf8 -m holdings.regime --update）。")
    if not dims["2_breadth_regime"]["breadth"].get("available"):
        known_gaps.append("本機 market_quotes 寬度天數不足，尚無法算出完整 20MA/60MA 站上比例。")
    elif dims["2_breadth_regime"]["breadth"].get("above_ma60_pct") is None:
        known_gaps.append(f"目前全市場收盤寬度累積 {dims['2_breadth_regime']['breadth']['days_available']} 交易日（達 60 日後將自動補齊站上季線比例）。")
    if meta["fin_covered_codes"] < 100:
        known_gaps.append(
            f"本機 MOPS 逐季財報（fin 表）目前涵蓋 {meta['fin_covered_codes']} 檔持股／焦點股，全市場篩選階段尚未含蓋全部 1,989 檔存銷比與合約負債；對候選名單深挖時請呼叫 uanalyze_stock_card(fetch=True)。"
        )
    known_gaps.append("全市場公開資料不含法人共識預估與台指 VIX（已以 CBOE VIX 與本機公開財務替代並標註口徑）。")

    unknown_risks = [
        "跨市場事件風險：美國大型雲端客戶（CSP）資本支出下修、地緣關稅或匯率劇烈跳空可能瞬間打破單一市場統計規律。",
        "體制轉換延遲：國發會景氣燈號屬月頻且滯後約 1 個月公告，須持續搭配高頻大盤寬度與外銷訂單前瞻比對。",
        "族群擁擠傳染：若候選名單高度集中於同一細產業（如單一 AI 伺服器鏈），急殺段易出現高相關同跌，建議搭配 uanalyze_portfolio_review 的共振 X 光檢視 ENB。",
    ]
    return {
        "known_facts": known_facts,
        "known_gaps": known_gaps,
        "unknown_risks": unknown_risks,
    }


def run_router(
    store: Store | None = None,
    *,
    override_playbook: str | None = None,
    limit: int = 15,
    today: dt.date | None = None,
) -> dict[str, Any]:
    """一鍵執行：五維體制感知 → 動態劇本路由 → 全市場模組交集＋遺珠探針 → 盲點巡查。"""
    store = store or Store()
    snap = compute_regime_snapshot(store, today=today, save=False)
    routing = route_playbooks(snap, override_playbook=override_playbook)
    universe, meta = _load_full_market_universe(store)

    # 1. 執行主劇本對應之全市場彈性篩選
    screen_title, rules, sort_key = _playbook_rules(routing["primary_id"])
    # 針對 P1，篩掉完全缺價格或低於防呆線但保留完整分布
    pert = screen_with_perturbation(universe, rules, tighten_pct=0.20, relax_pct=0.20, max_near_misses=8)
    passed = list(pert["passed"])
    passed.sort(key=lambda x: (x.get(sort_key) if x.get(sort_key) is not None else -999999, x.get("foreign_20d") or 0), reverse=True)

    # 2. 若主劇本是 P1（急殺去槓桿），同步執行 M3 崩盤漲跌統計全市場交集！
    crash_module = None
    if routing["primary_id"] == "P1":
        cr_strict = compute_crash_ranking(store, event_set="classic4", strict=True, min_price=20.0, limit=limit)
        cr_broad = compute_crash_ranking(store, event_set="classic4", tech_only=True, deep_only=True, min_price=20.0, limit=limit)
        if cr_strict.get("ready"):
            crash_module = {
                "ready": True,
                "market_status": cr_strict.get("market_status"),
                "summary": cr_strict.get("summary"),
                "strict_matches": cr_strict.get("rows", [])[:limit],
                "broad_tech_deep_matches": cr_broad.get("rows", [])[:limit],
            }
        else:
            crash_module = {"ready": False, "note": cr_strict.get("error")}

    # 3. 若有日曆疊加劇本（如 P3 月營收窗或 P4 季報窗），補充族群集體加速亮點
    overlay_highlights: list[dict[str, Any]] = []
    for ov_id in routing["overlay_ids"]:
        ov_title, ov_rules, ov_sort = _playbook_rules(ov_id)
        ov_pert = screen_with_perturbation(universe, ov_rules, tighten_pct=0.20, relax_pct=0.20, max_near_misses=5)
        ov_passed = sorted(
            ov_pert["passed"],
            key=lambda x: (x.get(ov_sort) if x.get(ov_sort) is not None else -999999),
            reverse=True,
        )[:min(8, limit)]
        overlay_highlights.append({
            "playbook_id": ov_id,
            "title": ov_title,
            "passed_count": ov_pert["passed_count"],
            "ladder": ov_pert["ladder"],
            "top_matches": ov_passed,
            "near_misses": ov_pert["near_misses"][:5],
        })

    # 4. 篩選候選池族群集中度統計
    ind_cnt: dict[str, int] = {}
    for x in passed:
        ind_cnt[x["industry"]] = ind_cnt.get(x["industry"], 0) + 1
    top_sectors_in_passed = sorted(ind_cnt.items(), key=lambda kv: -kv[1])[:6]

    audit = _blind_spot_audit(snap, meta, routing)
    return {
        "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "asof_date": snap["asof_date"],
        "regime_summary": snap["synthesis"],
        "calendar": snap["dimensions"]["4_calendar"],
        "routing": routing,
        "universe_meta": meta,
        "primary_screen": {
            "title": screen_title,
            "passed_count": pert["passed_count"],
            "top_matches": passed[:limit],
            "top_sectors": [{"industry": k, "count": v} for k, v in top_sectors_in_passed],
            "ladder": pert["ladder"],
            "near_misses": pert["near_misses"],
            "pool_distribution": pert["pool_distribution"],
        },
        "crash_module": crash_module,
        "overlay_screens": overlay_highlights,
        "blind_spot_audit": audit,
        "disclaimer": DISCLAIMER,
    }


def format_router_markdown(res: dict[str, Any]) -> str:
    """輸出動態情境策略路由與全市場交集＋遺珠診斷報告（零 LaTeX、零買賣禁語）。"""
    na = lambda x, suf="": "—" if x is None else f"{x}{suf}"
    rt = res["routing"]
    pri = rt["primary"]
    ps = res["primary_screen"]
    lad = ps["ladder"]

    L = [
        f"# UAnalyze 4.0 動態情境策略路由報告（基準日 {res['asof_date']}）",
        "",
        f"> **當前主體制**：{res['regime_summary']['headline']}",
        f"> **路由決策**：{rt['rationale']}",
        f"> **動態折現率參考**：`WACC = {rt['dynamic_wacc_pct']}%`（覆寫方式：傳入 `override_playbook='P1'..'P6'` 可切換對照）",
        "",
        f"## 一、啟用主力劇本：{pri['id']}｜{pri['name']}",
        f"- **觸發邏輯**：{pri['trigger_desc']}",
        "- **自動啟用之優分析模組**：",
    ]
    for m in pri["active_modules"]:
        L.append(f"  - [啟用] {m}")
    L.append("- **參數隨體制動態調整規則**：")
    for adj in pri["param_adjustments"]:
        L.append(f"  - {adj}")

    L += ["", "## 二、當下自動封鎖／警戒之陷阱模組（避免錯誤套用）"]
    for bt in rt["blocked_traps"]:
        L.append(f"- **[封鎖／警戒] {bt['module']}**：{bt['why']}")

    # 若為 P1 且有 M3 崩盤模組結果，優先呈現
    cm = res.get("crash_module")
    if cm and cm.get("ready"):
        mk = cm.get("market_status") or {}
        sm = cm.get("summary") or {}
        L += [
            "",
            "## 三、P1 聯動模組 A｜M3 全市場崩盤高彈性上游股（官方除權息減資還原）",
            f"- {mk.get('stage_text', '')}（全市場 {sm.get('total_universe', 0)} 檔中，嚴格三條件核心觀察 **{sm.get('core_matched', 0)} 檔**、歷史穩定高彈性 {sm.get('hist_consistent', 0)} 檔）",
        ]
        show_rows = cm["strict_matches"] or cm["broad_tech_deep_matches"]
        tag_lbl = "林區完整三條件核心名單" if cm["strict_matches"] else "科技上游＋本次跌深（三條件嚴格為 0 檔，改列寬鬆對照）"
        L.append(f"- 以下為 **{tag_lbl}**（前 {len(show_rows)} 檔）：")
        if show_rows:
            L += [
                "",
                "| 代號 | 名稱 | 產業 | 現價 | 自高點回檔 | 歷次崩盤 1Y 均漲 | 勝率 | 累計營收年增 | PE | 狀態 |",
                "| :--- | :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | :--- |",
            ]
            for x in show_rows[:10]:
                L.append(
                    f"| {x['code']} | {x['name']} | {x['industry']} | {na(x['price'])} | "
                    f"{na(x['ret_from_peak'], '%')} | {na(x['avg_1y'], '%')} | {na(x['hit_rate'], '%')} | "
                    f"{na(x['cum_yoy'], '%')} | {na(x['pe'])} | {x['status']} |"
                )

    # 主劇本全市場彈性篩選
    L += [
        "",
        f"## {'四' if cm else '三'}、全市場本機篩選：{ps['title']}",
        f"- **掃描母體**：全市場 {res['universe_meta']['universe_size']} 檔上市櫃普通股（零外網）",
        f"- **門檻鬆緊彈性梯度**：{lad['tight']['label']} **{lad['tight']['count']} 檔** ｜ 標準門檻 **{lad['standard']['count']} 檔** ｜ {lad['relax']['label']} **{lad['relax']['count']} 檔**",
    ]
    if ps["top_sectors"]:
        L.append("- **過關名單集中產業**：" + "、".join(f"{s['industry']}({s['count']}家)" for s in ps["top_sectors"]))

    # 全池分位數分布（Seeing like an Agent）
    if ps["pool_distribution"]:
        L += [
            "",
            "### 全市場因子分位數對照（看懂門檻落在整體市場哪裡）",
            "| 因子 | 有效家數 | P25 | 中位數 P50 | P75 | P90 | 本次標準門檻 |",
            "| :--- | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
        for d in ps["pool_distribution"].values():
            u = d["unit"]
            L.append(f"| {d['label']} | {d['count']} | {d['p25']}{u} | {d['p50']}{u} | {d['p75']}{u} | {d['p90']}{u} | **{d['threshold']}{u}** |")

    L += ["", f"### 通過標準門檻之領先名單（前 {len(ps['top_matches'])} 檔）"]
    if ps["top_matches"]:
        L += [
            "| 代號 | 名稱 | 產業 | 商業模式原型 | 現價 | 累計營收年增 | 單月年增 | PE | PB | 殖利率 | 外資 20 日(張) |",
            "| :--- | :--- | :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
        for x in ps["top_matches"]:
            L.append(
                f"| {x['code']} | {x['name']} | {x['industry']} | {x['business_model'][:10]} | "
                f"{na(x['price'])} | {na(x['cum_yoy'], '%')} | {na(x['yoy'], '%')} | "
                f"{na(x['pe'])} | {na(x['pb'])} | {na(x['yield'], '%')} | {na(x['foreign_20d'])} |"
            )
    else:
        L.append("- 標準門檻下目前 0 檔全數通過，請直接參考下方放寬梯度與「差一項遺珠（Near-Misses）」進行產業判斷。")

    # 差一項遺珠診斷（Near-Misses）
    if ps["near_misses"]:
        L += [
            "",
            "### 差一項過關之遺珠診斷（Near-Misses — 防止機械式刷掉好公司）",
        ]
        for nm in ps["near_misses"][:6]:
            note = f" ｜ *商業模式提醒：{nm['ontology_note']}*" if nm.get("ontology_note") else ""
            L.append(
                f"- **{nm['code']} {nm['name']}**（{nm['industry']}｜{nm['business_model']}）："
                f"已過 {nm['passed_count']}/{nm['total_rules']} 項（{nm['passed_summary']}），僅差 **{nm['failed_rule']}**{note}"
            )

    # 日曆疊加次劇本
    for ov in res.get("overlay_screens") or []:
        ov_l = ov["ladder"]
        L += [
            "",
            f"## 疊加日曆劇本（{ov['playbook_id']}）：{ov['title']}",
            f"- 門檻梯度：收緊 {ov_l['tight']['count']} 檔 ｜ 標準 **{ov_l['standard']['count']} 檔** ｜ 放寬 {ov_l['relax']['count']} 檔",
        ]
        if ov["top_matches"]:
            top_txt = "、".join(
                f"{x['code']} {x['name']}（累計年增 {na(x['cum_yoy'], '%')} / PE {na(x['pe'])}）"
                for x in ov["top_matches"][:6]
            )
            L.append(f"- 前列焦點：{top_txt}")

    # 盲點巡查三欄
    aud = res["blind_spot_audit"]
    L += [
        "",
        "## 盲點巡查（Blind Spot Audit）",
        "- **已知事實**：",
        *[f"  - {x}" for x in aud["known_facts"]],
        "- **已知資料缺口（誠實標註）**：",
        *[f"  - {x}" for x in aud["known_gaps"]],
        "- **未知與跨市場傳染風險**：",
        *[f"  - {x}" for x in aud["unknown_risks"]],
        "",
        f"※ {DISCLAIMER}",
    ]
    return "\n".join(L)


def main(argv=None):
    ap = argparse.ArgumentParser(description="UAnalyze 4.0 動態情境策略路由器")
    ap.add_argument("--override", choices=sorted(PLAYBOOKS.keys()), default=None, help="手動覆寫指定劇本（P0～P6）進行對照")
    ap.add_argument("--limit", type=int, default=15, help="主名單顯示上限（預設 15）")
    ap.add_argument("--format", choices=["markdown", "json"], default="markdown")
    a = ap.parse_args(argv)
    res = run_router(override_playbook=a.override, limit=a.limit)
    if a.format == "json":
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(format_router_markdown(res))


if __name__ == "__main__":
    sys.exit(main())
