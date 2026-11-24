# UAnalyze 狀態板（repo 內副本）

正式狀態板在私人狀態 repo：`~/.omnikit/status/UAnalyze/NOW.md`。這份只放 agent 開工前一定要知道的紅線。

**最後更新**：2026-11-20（Claude Opus 5.5 接手診斷後改寫；舊版內容是 Gemini 3.8 Flash 寫的，有錯誤指示，已作廢）

## 紅線

1. 對優分析（`*.uanalyze.com.tw`）的程式化存取預設關閉（`UANALYZE_REMOTE_ENABLED` 未開）。要開之前先問 Ryan。
2. 不准繞過封鎖：不換 IP、不用 proxy、VPN、WARP 或 Tailscale，不冒充瀏覽器，不改走其他優分析主機（例如 gidp），不抓官方前端程式碼找內部 API。
3. 不准寫死或印出 token；token 只放 `.env`。
4. 數字必須由程式從資料讀出並附來源與日期，不准手填後宣稱「官方」「100% 吻合」。
5. 測試預設離線（mock 網路），需要連網的測試要另外標明，而且不准連優分析。

## 已作廢的舊說法

- 「嚴禁聯絡官方客服」：作廢，聯不聯絡由 Ryan 決定。
- 「GIDP 雙源容災」「Proxy 支援」：已移除，這兩個都屬於繞過封鎖。
- 「作弊工具／訂單能見度實盤 100% 吻合」「MOPS 對帳 100%」：沒有證據，不能引用。`mops_audit_service.py` 的數字是寫死的，待重做。

## 資料層（2026-11-20 起）

- 預設用 `uanalyze-mcp/public_client.py` 的 `PublicClient`（`make_client()` 決定），資料來自 `public_data.py`：TWSE、TPEx OpenAPI 與公開資訊觀測站。
- 公開資料沒有：法人預估共識、本業 EPS、自由現金流、ROIC、河流圖歷史分位、法說逐字稿、期交所台指 VIX。這些欄位一律顯示「未揭露」或「無資料」，不准補數字。（註：崩盤漲跌統計已於 `holdings/crash.py` 以 TWSE／TPEx 官方歷史日收盤＋除權息／減資自算；4.0 五維全景體制感知已於 `holdings/regime.py` 串接國發會 6099、TWSE/TPEx、期交所 OpenAPI、美國財政部殖利率與 CBOE 官方 VIX 免費公開源；5.0 Stage 1 已於 `holdings/fundamentals.py` 串接 MOPS `ajax_t163sb04`／`ajax_t163sb05` 全市場單季彙總表與 `t21sc03` 多月營收建立免持股全市場基本面底座，ROIC 明確標註「投入資本近似」口徑，單股存貨與合約負債則採 Stage B 按需補抓 `t164sb03/05`）
- 指標定義見 `public_client.py` 開頭（存銷比、存貨週轉天數、近四季 ROE），跟優分析的定義可能不同，等 Ryan 手動核對後再調整。
- `mops_audit_service.py` 已於 2026-11-24（5.5 路線 C）重構為直接從本機真實 MOPS 公開財報庫動態查詢（徹底移除手填寫死 `OFFICIAL_MOPS_MASTER_RECORDS`），並同步清除 `uanalyze_client.py` 遠端路徑之舊 `D2024Q3` 假值備援。
- `public_data.py` 公開白名單於 2026-11-24（5.5 B1/B2）合法納入美國官方 `data.sec.gov`（SEC EDGAR 免費 XBRL API，0.25s 節流）與 MOPS 法說行事曆 `ajax_t100sb02_1`、TWSE/TPEx 董監質押與內部人轉讓 OpenAPI。
- 2026-11-24 依 Ryan 決議全數落實 `docs/系統邏輯全面稽核與透明化架構報告-2026-11-24.md` 全套結構修補與透明化防呆：
  1. 移除預設選股中之「靜態 PE 硬上限」與「外資 20 日絕對張數硬門檻」，並陳「反推 DCF 隱含 5 年成長率（`implied_g_pct`）」與「雙軌 DCF（優分析教學版 100% EPS 折現 vs ROIC 再投資率 `1 - g÷ROIC` 校準 FCF 折現＋淨現金調整）」。
  2. 全市場選股與路由器預設隔離「營建一次性交屋脈衝暴衝」；將 `電子通路業` 獨立為 `tech_distributor`、串聯 `peers.py` 16 條供應鏈圖譜與 `ontology.py`（單一真相源 `CYCLICAL_CODES_MAP`）、對齊 `us_supply_chain.py` 美股 SEC 錨點鍵名；修補 `non_op_trap` 負數邊界與滿手現金生息好公司區辨；低 `fin` 覆蓋率時強制區隔 Stage A 待補抓與 Stage B 已驗證名單。
  3. 建立 `Store.unified_prices`／`adjusted_prices` 消滅非持股價格孤島並導入官方除權息減資還原均線與分點擇時；補齊純公開版 `card.py` 林區分類、估值足球場與 5×5 敏感度矩陣；`crash.py` 導入 2012 年後新掛牌分齡雙軌制（`emerging_growth_rows`）；`factor_lab.py` 強制 `point_in_time=True` 零前視偏差、`backtest.py` 納入谷底有報價而 1 年後失聯樣本 `-100%` 歸零下界稽核。
  4. 根目錄建立 `AGENTS.md`、`CLAUDE.md`、`.mcp.json` 強制揭露「選股漏斗透明帳本（`funnel_summary`）」並收斂舊入口至 5.0 引擎；新增四層自動化不變量稽核閘門 `uanalyze-mcp/test_system_invariants.py`（掛入 `run_daily.ps1`）。

## 離線測試

```
python -X utf8 uanalyze-mcp/test_system_invariants.py
python -X utf8 uanalyze-mcp/test_remote_guard.py
python -X utf8 uanalyze-mcp/test_request_throttle.py
python -X utf8 uanalyze-mcp/test_public_data.py
python -X utf8 uanalyze-mcp/test_public_client.py
python -X utf8 uanalyze-mcp/test_crash.py
python -X utf8 uanalyze-mcp/test_holdings.py
python -X utf8 uanalyze-mcp/test_regime_4_0.py
python -X utf8 uanalyze-mcp/test_fundamentals_stage1.py
python -X utf8 uanalyze-mcp/test_stage2_peers_valuation.py
python -X utf8 uanalyze-mcp/test_stage3_research_workbench.py
python -X utf8 uanalyze-mcp/test_stage4_factor_lab.py
python -X utf8 uanalyze-mcp/test_ops_5_0.py
python -X utf8 uanalyze-mcp/test_stage5_5_b1_b2_c.py
```
