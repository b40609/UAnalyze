"""UAnalyze 4.0 全景體制感知 × 策略路由 × 因果本體論 × Walk-Forward 回測 離線單元測試。

100% 離線假資料、零外網請求、覆蓋 Phase A / B / C / D 全部核心邏輯與合規紅線。
用法（在 uanalyze-mcp 資料夾）：
  python -X utf8 test_regime_4_0.py
"""
from __future__ import annotations

import datetime as dt
import hashlib
import io
import json
import sys
import tempfile
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from holdings import backtest as bt_mod  # noqa: E402
from holdings import card as cd  # noqa: E402
from holdings import crash as cr  # noqa: E402
from holdings import debate as db_mod  # noqa: E402
from holdings import ontology as ont  # noqa: E402
from holdings import regime as reg  # noqa: E402
from holdings import router as rtr  # noqa: E402
from holdings import sources  # noqa: E402
from holdings.store import Store  # noqa: E402

U = "https://example.test/public"
passed = 0
fails = 0


def check(name: str, cond: bool, msg: str = ""):
    global passed, fails
    if cond:
        passed += 1
        print(f"PASS {name}", msg)
    else:
        fails += 1
        print(f"FAIL {name}", msg)


def j(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


def _prod_snapshot_digest() -> str | None:
    """正式 private/data/regime_snapshot.json 的 SHA256（不存在回 None）；用來確認測試沒覆寫正式快照。"""
    p = reg.SNAPSHOT_PATH
    return hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() else None


PROD_SNAPSHOT_DIGEST_AT_START = _prod_snapshot_digest()


# ── 1. Phase A：官方公開來源解析器（全離線純函式） ───────────────────────────

tpex_idx_raw = j({
    "tables": [{
        "fields": ["日期", "開市", "最高", "最低", "收市", "漲/跌"],
        "data": [["2026/11/02", "368.22", "373.28", "362.18", "369.24", "-1.02"]],
    }]
})
tp_rows = sources.parse_tpex_index(tpex_idx_raw, U)
check("TPEx 櫃買指數解析：西元日期與數值正確", len(tp_rows) == 1 and tp_rows[0]["date"] == "2026-11-02" and tp_rows[0]["close"] == 369.24)

fmt_raw = j({
    "stat": "OK",
    "data": [["115/11/02", "10,000,000,000", "800,000,000,000", "4,000,000", "44,920.14", "-291.69"]],
})
fm_rows = sources.parse_twse_fmtqik(fmt_raw, U)
check("TWSE FMTQIK 解析：成交金額換算億元、股數換算張數",
      len(fm_rows) == 1 and fm_rows[0]["date"] == "2026-11-02" and fm_rows[0]["taiex_turnover"] == 8000.0 and fm_rows[0]["taiex_vol"] == 10000000.0)

tw_ms_raw = j({
    "stat": "OK",
    "tables": [{
        "fields": ["項目", "買進", "賣出", "現金(券)償還", "前日餘額", "今日餘額"],
        "data": [
            ["融資(交易單位)", "1", "1", "0", "8,000,000", "8,530,233"],
            ["融券(交易單位)", "1", "1", "0", "200,000", "172,957"],
            ["融資金額(仟元)", "1", "1", "0", "435,000,000", "433,807,523"],
        ],
    }]
})
ms_sii = sources.parse_twse_margin_summary(tw_ms_raw, "2026-11-23", U)
check("TWSE MI_MARGN 信用交易總表解析：融資金額與張數正確",
      ms_sii is not None and ms_sii["sii_margin_amt"] == 433807523.0 and ms_sii["sii_margin_shares"] == 8530233.0)

tp_ms_raw = j({
    "tables": [{
        "fields": ["代號", "名稱", "前資餘額(張)", "資買", "資賣", "現償", "資餘額"],
        "data": [["6187", "萬潤", "1", "1", "1", "0", "100"]],
        "summary": [
            ["", "合計(張)", "1,895,666", "1", "1", "0", "1,868,098"],
            ["", "融資金(仟元)", "132,852,832", "1", "1", "0", "127,812,348"],
        ],
    }]
})
ms_otc = sources.parse_tpex_margin_summary(tp_ms_raw, "2026-11-23", U)
check("TPEx 上櫃信用交易合計解析：融資金與合計張數正確",
      ms_otc is not None and ms_otc["otc_margin_amt"] == 127812348.0 and ms_otc["otc_margin_shares"] == 1868098.0)

# 國發會 6099 ZIP 解析測試
zbuf = io.BytesIO()
with zipfile.ZipFile(zbuf, "w") as zf:
    zf.writestr("景氣指標與燈號.csv",
                '"Date","領先指標綜合指數","領先指標不含趨勢指數","同時指標綜合指數","同時指標不含趨勢指數","落後指標綜合指數","落後指標不含趨勢指數","景氣對策信號綜合分數","景氣對策信號"\n'
                "202608,140.0,104.0,141.0,105.0,141.5,104.9,40,紅\n"
                "202609,143.2,104.7,143.9,105.2,144.9,105.9,41,紅\n")
    zf.writestr("領先指標構成項目.csv", '"Date","外銷訂單動向指數(以家數計)","名目半導體設備進口(新臺幣百萬元)"\n202609,48.71,152033\n')
    zf.writestr("同時指標構成項目.csv", '"Date","海關出口值(十億元)"\n202609,2771.94\n')
    zf.writestr("落後指標構成項目.csv", '"Date","製造業存貨價值(千元)"\n202609,1708151556\n')
ndc_rows = sources.parse_ndc_zip(zbuf.getvalue(), U)
check("國發會 6099 ZIP 多表合併解析：分數、燈號、領先落後與構成項目完整",
      len(ndc_rows) == 2 and ndc_rows[-1]["ym"] == "2026-09" and ndc_rows[-1]["score"] == 41
      and ndc_rows[-1]["light"] == "紅" and ndc_rows[-1]["export_order_idx"] == 48.71
      and ndc_rows[-1]["semi_equip_import"] == 152033.0)

taifex_fut = sources.parse_taifex_insti_futures(j([
    {"Date": "20261123", "ContractCode": "臺股期貨", "Item": "自營商", "OpenInterest(Net)": "1318"},
    {"Date": "20261123", "ContractCode": "臺股期貨", "Item": "外資及陸資", "OpenInterest(Net)": "-103432"},
]), U)
check("期交所外資及陸資台指期未平倉解析正確", len(taifex_fut) == 1 and taifex_fut[0]["taifex_foreign_net_oi"] == -103432.0)

taifex_pcr = sources.parse_taifex_pcr(j([{"Date": "20261123", "PutCallVolumeRatio%": "54.21", "PutCallOIRatio%": "30.90"}]), U)
check("期交所選擇權 Put/Call Ratio 解析正確", len(taifex_pcr) == 1 and taifex_pcr[0]["taifex_pcr_oi"] == 30.90)

taifex_fx = sources.parse_taifex_fx(j([{"Date": "20261123", "USD/NTD": "32.455"}]), U)
check("期交所 USD/NTD 匯率解析正確", len(taifex_fx) == 1 and taifex_fx[0]["usdtwd"] == 32.455)

ust_csv = b'Date,"1 Mo","2 Yr","10 Yr"\n11/23/2026,4.20,4.63,4.92\n11/20/2026,4.19,4.65,4.95\n'
ust_rows = sources.parse_us_treasury_csv(ust_csv, U)
check("美國財政部殖利率 CSV 解析：MM/DD/YYYY 轉 ISO 與 10Y/2Y 正確",
      len(ust_rows) == 2 and ust_rows[-1]["date"] == "2026-11-23" and ust_rows[-1]["us10y"] == 4.92 and ust_rows[-1]["us2y"] == 4.63)

vix_csv = b"DATE,OPEN,HIGH,LOW,CLOSE\n11/20/2026,28.6,40.0,26.9,35.89\n11/23/2026,31.3,35.0,15.3,26.62\n"
vix_rows = sources.parse_cboe_vix_csv(vix_csv, U)
check("CBOE VIX 官方 CSV 解析正確", len(vix_rows) == 2 and vix_rows[-1]["vix"] == 26.62)


# ── 2. Phase A：日曆狀態機、Jump Model 防假切換、除權息還原寬度與五維合成 ─────

cal_nov24 = reg.compute_calendar_state(dt.date(2026, 11, 24))
cal_dec05 = reg.compute_calendar_state(dt.date(2026, 12, 5))
cal_jul15 = reg.compute_calendar_state(dt.date(2026, 7, 15))
check("日曆狀態機：11/24 精準落入 Q3 季報窗、12/05 落入月營收窗＋財報空窗期、7/15 開啟除權息失真警示",
      cal_nov24["earnings_window"]["id"] == "Q3_REPORT_WINDOW"
      and cal_dec05["monthly_window"]["id"] == "REVENUE_WINDOW"
      and cal_dec05["earnings_window"]["id"] == "EARNINGS_VACUUM"
      and cal_jul15["ex_dividend_distortion_warning"] is True)

# Jump Model 測試：前 50 天平穩上漲，後 10 天急殺 -18%，最後 1 天單日反彈 +3% 仍應穩在急殺而非假切換回多頭
jm_seq = []
d0 = dt.date(2026, 8, 1)
for i in range(60):
    d_i = (d0 + dt.timedelta(days=i)).isoformat()
    if i < 50:
        cl = 38000.0 + i * 120.0
    elif i < 59:
        cl = 44000.0 - (i - 49) * 880.0  # 跌至 36,080 (-18%)
    else:
        cl = 37160.0  # 最後一天強彈 +3%，但距高點仍 -15.5%
    jm_seq.append({"date": d_i, "open": cl, "high": cl, "low": cl, "close": cl, "src": U})
jm_out = reg.fit_jump_model_regime(jm_seq)
check("Jump Model 防假切換：急殺 -18% 後單日反彈 +3% 不誤切回多頭擴張",
      jm_out["available"] is True and jm_out["state_id"] in ("SHARP_PULLBACK", "BEAR_CONTRACTION"),
      f"state={jm_out['state_id']}, streak={jm_out['streak_days']}")

# 建立端到端記憶體資料庫測試五維全景合成、除權息還原寬度、P1～P6 路由與 Near-Misses
st = Store(":memory:")
st.upsert("taiex", jm_seq)
st.upsert("tpex_index", [dict(x, close=x["close"] / 120.0) for x in jm_seq])
st.upsert("macro_ndc", [
    {"ym": "2026-06", "score": 41, "light": "紅", "lead_idx": 135.1, "lead_notrend": 102.9, "coinc_idx": 137.8, "coinc_notrend": 105.0, "lag_idx": 134.5, "lag_notrend": 102.5, "export_order_idx": 50.3, "semi_equip_import": 192581, "mfg_inventory": 1565452383, "exports_bn": 2356, "src": U},
    {"ym": "2026-07", "score": 41, "light": "紅", "lead_idx": 137.7, "lead_notrend": 103.5, "coinc_idx": 139.9, "coinc_notrend": 105.1, "lag_idx": 138.1, "lag_notrend": 103.8, "export_order_idx": 48.8, "semi_equip_import": 149586, "mfg_inventory": 1634512034, "exports_bn": 2409, "src": U},
    {"ym": "2026-08", "score": 40, "light": "紅", "lead_idx": 140.4, "lead_notrend": 104.1, "coinc_idx": 141.9, "coinc_notrend": 105.1, "lag_idx": 141.5, "lag_notrend": 104.9, "export_order_idx": 49.6, "semi_equip_import": 132462, "mfg_inventory": 1708151556, "exports_bn": 2655, "src": U},
    {"ym": "2026-09", "score": 41, "light": "紅", "lead_idx": 143.2, "lead_notrend": 104.7, "coinc_idx": 143.9, "coinc_notrend": 105.2, "lag_idx": 144.9, "lag_notrend": 105.9, "export_order_idx": 48.7, "semi_equip_import": 152033, "mfg_inventory": 1708151556, "exports_bn": 2771, "src": U},
])
last_d = jm_seq[-1]["date"]
st.upsert("market_stats", [
    {"date": jm_seq[-6]["date"], "sii_margin_amt": 460000000, "otc_margin_amt": 140000000, "us10y": 4.70, "us2y": 4.50, "usdtwd": 32.0, "vix": 18.0, "taifex_foreign_net_oi": -20000, "taifex_pcr_vol": 95.0, "taifex_pcr_oi": 110.0, "src": U},
    {"date": last_d, "sii_margin_amt": 430000000, "otc_margin_amt": 125000000, "us10y": 4.92, "us2y": 4.63, "usdtwd": 32.5, "vix": 35.89, "taifex_foreign_net_oi": -35000, "taifex_pcr_vol": 78.9, "taifex_pcr_oi": 30.05, "src": U},
])

# 建立 120 檔模擬市場（含除權息假破線測試股 2330 與不同產業／遺珠）
names_rows, rev_rows, per_rows, insti_rows, mq_rows, mg_rows = [], [], [], [], [], []
recent22 = [x["date"] for x in jm_seq[-22:]]
for idx in range(120):
    code = f"{3000 + idx}"
    if idx == 0:
        code = "2330"
    elif idx == 1:
        code = "6187"
    elif idx == 2:
        code = "2327"
    ind = ["半導體業", "電子零組件業", "電腦及週邊設備業", "電機機械", "金融保險業"][idx % 5]
    names_rows.append({"code": code, "market": "sii", "name": f"測試股{code}"})
    # 設計一批通過 P1（cum_yoy>=20, yoy>=15, price>=30，且驗證高 PE 28.8 與外資賣超不被靜態硬門檻誤殺）與一批僅差一項遺珠
    if idx < 15:
        cy, yy = 35.0 + idx, 25.0 + idx
        pe_v = 28.8 if idx == 1 else 16.0
        f20 = -1580.0 if idx == 1 else 1200.0
        pb_v, yld_v = 2.5, 3.0
        px_base = 120.0
    elif idx < 25:
        # 差一項遺珠：單月年增 13.5% 略低於 15.0% 門檻，其他全過
        cy, yy, pe_v, pb_v, yld_v, f20 = 40.0, 13.5, 26.1, 2.8, 2.5, -600.0
        px_base = 100.0
    else:
        cy, yy, pe_v, pb_v, yld_v, f20 = -5.0 + (idx % 20), -8.0 + (idx % 15), 14.0, 1.1, 5.2, -300.0
        px_base = 45.0
    rev_rows.append({"code": code, "date": "2026-10", "revenue": 100000, "yoy": yy, "mom": 2.0, "cum_yoy": cy, "industry": ind, "src": U})
    per_rows.append({"code": code, "date": last_d, "pe": pe_v, "pb": pb_v, "yield": yld_v, "src": U})
    insti_rows.append({"code": code, "date": last_d, "foreign_net": f20, "trust": 200.0 if idx < 10 else -50.0, "dealer": 0.0, "total": f20, "src": U})
    mg_rows.append({"code": code, "date": last_d, "margin": 1000.0, "short": 10.0, "src": U})
    for di, d_iso in enumerate(recent22):
        # 測試除權息還原：2330 在倒數第 5 天除息 10%，未還原會跌破 20MA，還原後仍在 20MA 上
        if code == "2330":
            cl = 1000.0 if di < 17 else 910.0
        else:
            cl = px_base * (1.0 - 0.008 * di) if idx >= 20 else px_base * (1.0 + 0.003 * di)
        mq_rows.append({"code": code, "date": d_iso, "market": "sii", "close": round(cl, 2), "volume": 5000.0, "src": U})

st.upsert("names", names_rows)
st.upsert("revenue", rev_rows)
st.upsert("per", per_rows)
st.upsert("insti", insti_rows)
st.upsert("margin", mg_rows)
st.upsert("market_quotes", mq_rows)
st.upsert("crash_adj", [{"code": "2330", "date": recent22[17], "kind": "ex", "pre_close": 1000.0, "ref_price": 900.0, "factor": round(1000.0 / 900.0, 6), "src": U}])

snap = reg.compute_regime_snapshot(st, today=dt.date(2026, 11, 24), save=False)
check("五維全景合成：紅燈高原急殺 -15.5% ＋ VIX 35.89 → 精準判為 PLATEAU_SHARP_PULLBACK 與動態 WACC +1.0%",
      snap["synthesis"]["regime_code"] == "PLATEAU_SHARP_PULLBACK"
      and snap["synthesis"]["wacc_adj_pct"] == 1.0
      and snap["dimensions"]["1_macro"]["ndc"]["light_streak_months"] == 4
      and snap["dimensions"]["2_breadth_regime"]["breadth"]["ex_dividend_adjusted"] is True
      and snap["dimensions"]["3_leverage_sentiment"]["margin"]["est_maintenance_ratio_pct"] is not None,
      f"code={snap['synthesis']['regime_code']}, maint={snap['dimensions']['3_leverage_sentiment']['margin']['est_maintenance_ratio_pct']}%")


# ── 3. Phase B：動態策略路由（P1～P6）、陷阱封鎖、覆寫切換與盲點巡查 ──────────

route_p1 = rtr.run_router(st, today=dt.date(2026, 11, 24), limit=10)
check("動態路由器自動判斷：高原急殺＋11/24 Q3 窗 → 主劇本 P1 ＋ 疊加次劇本 P4 ＋ 封鎖均線順勢濾網",
      route_p1["routing"]["primary_id"] == "P1"
      and "P4" in route_p1["routing"]["overlay_ids"]
      and any("均線多頭排列" in t["module"] for t in route_p1["routing"]["blocked_traps"])
      and route_p1["primary_screen"]["passed_count"] == 15
      and len(route_p1["primary_screen"]["near_misses"]) > 0
      and len(route_p1["blind_spot_audit"]["known_gaps"]) >= 1,
      f"passed={route_p1['primary_screen']['passed_count']}, near={len(route_p1['primary_screen']['near_misses'])}")

route_p2 = rtr.run_router(st, override_playbook="P2", today=dt.date(2026, 11, 24), limit=10)
check("路由器手動覆寫對照：override='P2' 正確切換為衰退左側防禦且標記 overridden=True",
      route_p2["routing"]["primary_id"] == "P2"
      and route_p2["routing"]["overridden"] is True
      and any("低本益比" in t["module"] for t in route_p2["routing"]["blocked_traps"])
      and route_p2["primary_screen"]["passed_count"] > 0)


# ── 4. Phase C：商業模式本體論、DCF 因果與邊際彈性、Base-Rate 與體檢卡整合 ─────

bm_eq = ont.classify_business_model("6187", "其他電子業", "快速成長")
bm_cyc = ont.classify_business_model("2327", "電子零組件業", "景氣循環")
bm_moat = ont.classify_business_model("2330", "半導體業", "穩健成長")
check("商業模式本體論精準分類：6187 長交期設備（警示存貨天數）、2327 循環股（警示低 PE）、2330 重資本龍頭",
      bm_eq["id"] == "custom_equipment" and any("存貨週轉天數" in x["metric"] for x in bm_eq["invalid_or_inverse_metrics"])
      and bm_cyc["id"] == "commodity_cyclical" and any("本益比" in x["metric"] for x in bm_cyc["invalid_or_inverse_metrics"])
      and bm_moat["id"] == "moat_heavy_capex")

probe = ont.dcf_causal_probe(
    code="6187", close=400.0, base_eps=20.0, base_how="法人預估 2026 年 EPS",
    lynch_class="快速成長", industry="其他電子業",
    g1_anchor_pct=25.0, g1_anchor_source="法人共識",
    g2_pct=5.0, r_pct=10.0, gt_pct=2.0,
    peer_growth_samples=[-5.0, 2.0, 5.0, 8.0, 10.0, 12.0, 15.0, 18.0, 22.0, 45.0],
    regime_context={"us10y": 4.92, "wacc_adj_pct": 1.0},
)
el_wacc_up = probe["elasticity"][0]
el_g2_dn = probe["elasticity"][4]
check("DCF 因果探針：終值比重拆解、WACC +1% 壓縮估值、g2 5%→2% 下調估值、Base-Rate 與體制 WACC 溢酬完整",
      probe["applicable"] is True
      and probe["tv_breakdown"]["tv_share_pct"] > 50.0
      and el_wacc_up["delta_pct"] < -10.0
      and el_g2_dn["delta_pct"] < 0.0
      and probe["base_rate"]["available"] is True
      and probe["regime_wacc_pct"] == 11.0
      and probe["regime_adjusted_value"] < probe["base_value"],
      f"tv={probe['tv_breakdown']['tv_share_pct']}%, dWACC+1%={el_wacc_up['delta_pct']}%, reg_val={probe['regime_adjusted_value']}")

# 體檢卡整合驗證（pro 版含因果探針，plain 版維持不含 WACC）
card_pro = cd.build_card("6187", st, ua={"eps": {"2024": 10, "2025": 15, "2026f": 22, "2027f": 28}, "est_date": "2026-11-20", "src": U})
md_pro = cd.to_markdown(card_pro, mode="pro")
md_plain = cd.to_markdown(card_pro, mode="plain")
check("體檢卡 4.0 整合：pro 版含商業模式本體論與 DCF 因果邊際彈性，plain 版維持不含 WACC",
      "商業模式本體論與指標適配" in md_pro and "DCF 參數因果定錨與邊際彈性探針" in md_pro
      and "WACC" not in md_plain)


# ── 5. Phase D：Walk-Forward 崩盤參數消融回測、互動 HTML 與全輸出合規紅線 ─────

bt_st = Store(":memory:")
bt_st.upsert("names", [{"code": "5001", "market": "sii", "name": "高彈性科技"}, {"code": "5002", "market": "sii", "name": "低價地雷"}])
bt_st.upsert("revenue", [
    {"code": "5001", "date": "2026-10", "revenue": 1000, "yoy": 20.0, "mom": 1.0, "cum_yoy": 25.0, "industry": "半導體業", "src": U},
    {"code": "5002", "date": "2026-10", "revenue": 100, "yoy": -30.0, "mom": -5.0, "cum_yoy": -25.0, "industry": "紡織纖維", "src": U},
])
bt_px = []
for ev in cr.ALL_EVENTS:
    # 5001 每次跌深（-45% 皆深於大盤）且每次 1 年後大漲 +80%，谷底 50 元
    bt_px += [
        {"code": "5001", "date": ev["peak"], "close": 100.0, "src": U},
        {"code": "5001", "date": ev["trough"], "close": 50.0, "src": U},
        {"code": "5001", "date": ev["m3"], "close": 65.0, "src": U},
        {"code": "5001", "date": ev["m6"], "close": 75.0, "src": U},
        {"code": "5001", "date": ev["y1"], "close": 90.0, "src": U},
    ]
    # 5002 每次暴跌 -70%，1 年後還繼續跌 -30%，谷底 8 元
    bt_px += [
        {"code": "5002", "date": ev["peak"], "close": 30.0, "src": U},
        {"code": "5002", "date": ev["trough"], "close": 8.0, "src": U},
        {"code": "5002", "date": ev["m3"], "close": 7.0, "src": U},
        {"code": "5002", "date": ev["m6"], "close": 6.5, "src": U},
        {"code": "5002", "date": ev["y1"], "close": 5.6, "src": U},
    ]
bt_st.upsert("crash_prices", bt_px)
bt_rep = bt_mod.run_crash_parameter_backtest(bt_st)
sA = bt_rep["strategies"][0]["overall"]
sD = bt_rep["strategies"][3]["overall"]
check("Walk-Forward 回測驗證：實戰組 D 濾掉低價地雷(5002)後勝率 100%、踩雷率 0%，顯著優於盲目抄底 A 組",
      bt_rep["ready"] is True and sD["count"] == 4 and sD["win_rate_1y"] == 100.0
      and sD["blowup_rate_1y"] == 0.0 and sA["blowup_rate_1y"] > 0.0,
      f"A_blowup={sA['blowup_rate_1y']}%, D_med1y={sD['med_1y']}%")

# 互動 HTML 與全套 Markdown 輸出合規紅線（零買賣禁語、零 LaTeX）
with tempfile.TemporaryDirectory() as tmp:
    tmp_snap = Path(tmp) / "regime_snapshot.json"
    hp = reg.build_regime_html(st, out_path=Path(tmp) / "regime.html", today=dt.date(2026, 11, 24),
                               snapshot_path=tmp_snap)
    html_txt = hp.read_text(encoding="utf-8")
    check("全景體制互動 HTML 產出：成功嵌入五維快照與 P1～P6 切換包",
          "/*__DATA__*/null" not in html_txt and "PLATEAU_SHARP_PULLBACK" in html_txt and '"P6"' in html_txt)
    tmp_snap_ok = tmp_snap.exists() and json.loads(tmp_snap.read_text(encoding="utf-8"))["asof_date"] == snap["asof_date"]
    check("UA-X-01 防呆：build_regime_html 的夾具快照寫到暫存 snapshot_path，正式 regime_snapshot.json 雜湊不變",
          tmp_snap_ok and _prod_snapshot_digest() == PROD_SNAPSHOT_DIGEST_AT_START,
          f"tmp_snap_ok={tmp_snap_ok}, prod={str(_prod_snapshot_digest())[:12]}")

all_mds = "\n".join([
    reg.format_regime_markdown(snap),
    rtr.format_router_markdown(route_p1),
    rtr.format_router_markdown(route_p2),
    bt_mod.format_backtest_markdown(bt_rep),
    md_pro,
])
hit_ban = [w for w in db_mod.BANNED_PHRASES if w in all_mds]
check("全 4.0 報告合規與純文字紅線：零買賣推介禁語、零 LaTeX 語法",
      not hit_ban and "$$" not in all_mds and "\\frac" not in all_mds,
      f"hit_ban={hit_ban}")

check("UA-X-01 防呆：整支 test_regime_4_0 跑完，正式 private/data/regime_snapshot.json 雜湊與開跑前相同",
      _prod_snapshot_digest() == PROD_SNAPSHOT_DIGEST_AT_START,
      f"start={str(PROD_SNAPSHOT_DIGEST_AT_START)[:12]}, end={str(_prod_snapshot_digest())[:12]}")

print(f"\n{passed}/{passed + fails} PASS")
if fails:
    sys.exit(1)
