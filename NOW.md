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
  5. 2026-11-24 完成 5.5 A＋B＋C 補齊與實測驗證：
     - **A（離線前端與核心引擎對齊）**：`build.py`（`line 88`）與 `branch_update.py`（`line 46`）技術指標與分點擇時改採 `Store.adjusted_prices(...)` 除權息減資還原價（持股 `mv`/`pnl` 維持真實未還原收盤）；`workbench.py`／`research_workbench.html` 補齊 `implied_g_pct`、`exclConst` 營建預設隔離、選股漏斗透明帳本（`funnel_summary`）、`Near-Misses`、雙軌 DCF（軌道 A 會計 EPS vs 軌道 B ROIC 再投資校準 `1 - (g ÷ ROIC)`＋淨現金調整）及美股 7 巨頭 SEC 錨點呈現；`crash.py`／`crash_dashboard.html` 導入 2012 後新掛牌分齡雙軌（`emerging_growth_rows`）；`card.py` 新增月底抽樣 5 年 PE／PB 河流圖相容邏輯（跨度 `>= 36` 月且樣本 `>= 36`）；四份 HTML 模板全面對齊行動端 WebKit 底線並通過 Playwright WebKit（iPhone 15）4 頁實測（0 溢位、0 小字、0 JS 錯誤）。
     - **B＋C（公開資料底座補齊至 `2026-11-24`）**：`revenue` 擴充至 36 個月（`69,866` 列、`1,989` 檔、`2023-11`～`2026-10`）；`market_quotes` 補齊至 65 交易日（`127,575` 列、`2,000` 檔、`2026-08-19`～`2026-11-24`，60MA 寬度正常輸出 `8.3%`）；`per` 補齊 61 個月底全市場抽樣（`180,881` 列、`2,037` 檔、`2021-11-30`～`2026-11-24`，`>= 500` 檔天數 `81` 天，驗證 `3017`/`6187` 河流圖與足球場完整）；Stage B 聯集 136 檔完成 `40` 檔齊備（`fin` `57` 檔、`fin_detail` `40` 檔，含 `3017`/`6187`/`3324`/`2308`/`2360`/重電 6 檔等），`7856` 查無 5 季全期損益表，其餘 `95` 檔因 `mopsov.twse.com.tw` 連續出現 `WinError 10054` 遠端斷線而依限流紅線中止，待冷卻後可以 `UANALYZE_PUBLIC_MIN_INTERVAL=10 python -X utf8 -m holdings.deep_events --deep <代號> --fetch` 分批續補。
- 2026-11-25 補齊 `crash_adj` 分割類還原係數（`holdings/split_adj.py`）：原本只有除權息與減資，漏了面額變更與 ETF 分割（例如 `2327` 國巨 2025-08-25 一拆四在 `prices` 變單日 `-73.8%`、`0050` 一拆四、`00631L` 二十二拆一）。已寫入 35 筆：上市面額變更 10 筆（TWSE `TWTB8U`）、ETF 分割／反分割 12 筆（TWSE `TWTCAU`）、上櫃面額變更 13 筆（櫃買沒有結構化表，登記在 `sources.TPEX_PAR_CHANGES`，前收由櫃買個股日成交讀出並驗證首日落在漲跌幅內，13/13 通過）。`crash.py`、`factor_lab.py` 同步時會一併抓上市與 ETF 的新事件；上櫃新事件要手動補進清單（`data_integrity` 會先擋下）。讀取端係數上限由 20 放寬到 50，同日多筆係數改為相乘。
- 2026-11-25 清理全市場 74 筆極端跳價異常與補建 TDCC 每週存檔：
  - `holdings/sources.py`：`TPEX_PAR_CHANGES` 補上台股首家上櫃面額變更 `6548 長科*`（`2019-09-09`，10 元改 1 元）；新增 `SUSPENDED_CAPRED_EVENTS` 補齊併同長期停牌而未列於常規表的減資事件（`3073 天方能源` `2021-02-19`、`8101 華冠` `2024-11-19`），官方個股月成交驗證 16/16 全過。
  - `holdings/sources.py`（`parse_twse_exright` / `parse_tpex_exright`）：優先採用官方「減除股利參考價」（排除有償現金增資認購折價灌水，如 `6225 天瀚` 由 `1.478` 修正為 `1.000`），重刷 2007–2026 `crash_adj` 修正 1,338 筆現增污染並補齊 6,741 筆完整官方除權息。
  - `holdings/data_integrity.py`：修正 `adjusted_daily_returns` 跨零成交缺口自動連乘區間 `(prev_d, d]` 還原係數（消除 `3085 新零售` 誤報）；`prices` 掃描維持 `pass`，`market_quotes` 2,000 檔殘餘 8 檔標記經官方逐日核對皆屬合法規則（現增除權日非對稱跌停 3 檔、全額交割多日零成交 4 檔、新上櫃前 5 日無漲跌幅 1 檔），0 筆缺漏公司事件。
  - 新增 `holdings/tdcc_archive.py` 與 `holdings/run_tdcc_weekly.ps1`（並掛載平日 `update.py` 備援與 Windows 工作排程 `UAnalyze TDCC 每週存檔`，每週六 10:00 執行），將 TDCC id=1-5 全市場 1～17 級原始 CSV 壓縮歸檔至 `private/data/tdcc_snapshots/` 並同步 `market.db`。
- 2026-11-25 紙上模擬追蹤自動化排程與白話策略手冊落地：
  - 新增 `holdings/paper_runner.py` 與 `holdings/run_paper_daily.ps1`（註冊 Windows 排程 `UAnalyze 紙上模擬追蹤`，週一至週五 19:00 執行，純 Mock 嚴禁實盤下單）：每日增量同步 `0050`／`00631L` 官方日 K 並強制通過 `leveraged_pair_check` 2x 殘差防呆，執行路線 A 15 均線週五收盤三階遲滯切換（週一至週四不提前切檔）滾動記帳至 `private/data/paper_ledgers/route_a_ledger.json`；同時內建路線 B1 每月 10～11 日自動狀態機（`sync-month` → `signal` → 次交易日 `settle`）。`test_stage5_6_redteam_guards.py` 擴充至 15/15 PASS。
  - 新增 `docs/量化策略進出場機制白話手冊-2026-11-25.md`，整理路線 A、B1 與路線 B2（跨家紅隊最終裁決：`1A`【高優先級觀察】、`3A-2 開盤版`【不予採用】、`3A-2 收盤版`與去庫藏股雙事件合體【降級為觀察】，暫不建排程追蹤器）之具體進出場規則、例外防呆與證偽門檻。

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
python -X utf8 uanalyze-mcp/test_stage5_6_redteam_guards.py
```
