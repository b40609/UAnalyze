# UAnalyze 5.5 專案路由憲法與確定性防呆規範（AGENTS.md）

任何進入本專案的 AI Agent（Claude Code、Codex、Antigravity、T3 Code）在回答任何台股選股、個股體檢、同業比較、估值推演、大盤體制或修改程式碼之前，**必須無條件遵守本檔所有規則**。

---

## 一、核心安全與合規紅線（零例外）

1. **禁止未授權存取優分析私有端點**：對 `*.uanalyze.com.tw` 的程式化存取預設關閉（`UANALYZE_REMOTE_ENABLED` 未開）；嚴禁繞過封鎖、換 IP、代理或冒充瀏覽器。預設一律使用本機 `private/data/market.db`（TWSE／TPEx／MOPS／國發會／TAIFEX／美國財政部／CBOE／SEC EDGAR 官方公開資料）。
2. **禁止讀取或印出機密**：嚴禁讀取、印出或寫死 `.env` 中的任何 token、API key 或密碼。
3. **台灣投顧法合規紅線（零買賣推介禁語）**：對話與報告全面禁用 `holdings/debate.py` 所列 `BANNED_PHRASES` 中之任何個人化買賣喊單、部位增減指示或單一價位預估字眼；一律改用體制位階、估值區間、反推 DCF 隱含成長率、條件通過數、不確定性等級與證偽條件（Kill Switch），且文末必附客觀免責聲明。
4. **嚴禁 LaTeX 數學語法**：對話、Markdown 與報告嚴禁出現金錢／數學符號包圍式或反斜線巨集，數值與公式一律使用純文字（例如 `>= 15%`、`±20%`、`WACC = 10%`、`1 - (g ÷ ROIC)`）。
5. **全離線測試原則**：所有自動化測試預設離線執行（`:memory:` 或 mock），不對外發送網路請求。

---

## 二、終結「對話黑盒」四大執行鐵律

1. **嚴禁臨場手湊 SQLite 查詢私加隱藏條件**：
   - 當使用者詢問「近期有什麼推薦／值得研究的股票？」、「哪個族群轉強？」、「幫我看某檔股票」時，**必須優先呼叫下方第三節的標準確定性引擎（CLI 或 `uanalyze-mcp` 工具）**。
   - **絕對禁止** Agent 自行臨時手寫一段 inline Python SQL 並私自偷加未向使用者宣告的硬門檻（例如私加 `foreign_20d > 0`、`PE <= 25` 等）。
2. **強制揭露「選股漏斗透明帳本（Funnel Transparency Trace）」**：
   - 每次回覆任何選股或體制路由結果，回覆頂部**必須原樣揭露引擎產出的漏斗追蹤帳本**，清楚交代每一層條件刷掉幾檔、剩餘幾檔，例如：
     `全市場 1,988 檔 → 排除營建交屋脈衝股 剩 1,905 檔 → 排除本業虧損／業外灌水 剩 1,240 檔 → 排除循環／通路低PE高峰 剩 1,215 檔 → 累計營收年增 >= 20% 剩 380 檔 ...（另附差一項遺珠 8 檔）`
   - 必須同步列出 **±20% 門檻鬆緊梯度** 與 **差一項遺珠（Near-Misses）**，防止好公司因單一指標差一點被無聲刷掉。
3. **以「反推 DCF 隱含 5 年成長率 ＋ 雙軌 FCF 對照」取代靜態 PE 一刀切**：
   - 預設選股不設靜態 PE 硬上限與外資 20 日絕對張數門檻（除非使用者明確指定 `max_pe` 或 `min_foreign_20d`）。
   - 估值分析統一並陳 **軌道 A（優分析教學版 100% 會計 EPS 折現）** 與 **軌道 B（機構版 ROIC 再投資率校準 FCF 折現 `1 - g÷ROIC` ＋ 淨現金調整）**。
4. **嚴禁於 `scratch/` 臨場手刻淺層分析腳本或空洞拒絕**：
   - 遇到單股投委會深度檔案、外部庫存截圖、親友或客製多檔組合診斷與現金釋放／風險收斂試算需求，**強制先將庫存轉為標準 CSV（存於本機 `private/portfolios_local/`，與對外匯出 `share.py` 物理隔離且新發現組合一律預設 `enabled=False`），呼叫複合編譯器 `holdings.dossier`（MCP `uanalyze_full_dossier`）**，單一入口組裝全 8 大模組並通過正面機構專業度閘門（`holdings/quality_gate.py`）與負面合規閘門。
   - **雙視角分權**：使用者本機自用軍師檢視預設載入本機優分析共識層並計算預期差 Gap；若需產出給外部親友閱覽之純公開版則加 `--no-ua`（`include_ua=False`）。
   - **合規決策輔助標準輸出**：當使用者詢問「如何釋放 X% 現金／降低波動或回撤」時，嚴禁拿合規當擋箭牌空手拒絕，亦嚴禁給予個人化買賣喊單；一律輸出確定性 **「多目標函數 × 條件式現金釋放有效前緣對照表」**（並陳風險貢獻收斂、基本面證偽／盲區清理、零碎部位熵減三組正交目標函數之反事實數學試算）並附上本機離線互動滑桿工作檯（`hub.html` ＋ `index.html`）。

---

## 三、自然語言 Prompt → 確定性標準引擎 → 離線互動網頁 全景路由表

若當前對話環境已掛載 `.mcp.json` 之 `uanalyze` MCP 伺服器，直接呼叫對應 MCP 工具；若未掛載 MCP（如純終端或未啟用專案 MCP），**一律於 `uanalyze-mcp/` 目錄執行對應確定性 Python CLI 指令**：

| 使用者提問情境（Prompt 範例） | 標準確定性 CLI 指令（於 `uanalyze-mcp/` 執行） | 對應 5.0/5.5 主力 MCP 工具 | 對應靜態檔與離線互動 HTML 儀表板 |
| :--- | :--- | :--- | :--- |
| **1. 近期有什麼推薦（值得研究）的股票？大盤現在什麼位階、該用哪套劇本（含 TXO GEX／自營商雙軌）？** | `python -X utf8 -m holdings.regime`<br/>`python -X utf8 -m holdings.options_gex`<br/>`python -X utf8 -m holdings.router --limit 20` | `uanalyze_market_regime` +<br/>`uanalyze_strategy_router` | `private/dashboard/regime.html` |
| **2. 按指定基本面策略或題材選股**（三率雙升 `three_margins_up`、ROIC 護城河 `roic_moat`、費用飛輪 `opex_flywheel`、營收爆發 `revenue_breakout`、F-Score `forensic_turnaround`、題材如 `水冷`/`CoWoS`） | `python -X utf8 -m holdings.fundamentals --screen roic_moat --limit 20` | `uanalyze_market_screen` | `private/dashboard/research.html`（分頁 1） |
| **3. 大跌／崩盤時誰歷史反彈最猛（含 2012 後新掛牌分齡雙軌）？** | `python -X utf8 -m holdings.crash --strict --limit 30` | `uanalyze_crash_screen` | `private/dashboard/crash.html` |
| **4. 月營收／季報剛開獎，哪個細族群集體共振爆發？** | `python -X utf8 -m holdings.deep_events --radar` | `uanalyze_earnings_radar` | 對話即時去季節性 Z-Score 排行＋16 條供應鏈共振 |
| **5. 同業與細分供應鏈並排 PK**（如 `水冷`、`CoWoS`、`CCL` 或多檔代號並排） | `python -X utf8 -m holdings.peers --query 水冷` | `uanalyze_peer_pk` +<br/>`uanalyze_us_customers` | `private/dashboard/research.html`（分頁 2） |
| **6. 單一個股深度體檢、雙軌反推 DCF 沙盒、紅藍軍思辨或雙股二選一 PK** | `python -X utf8 -m holdings.dossier stock 6187`<br/>`python -X utf8 -m holdings.card 6187 --mode pro`<br/>`python -X utf8 -m holdings.valuation --code 6187`<br/>`python -X utf8 -m holdings.deep_events --deep 6187`<br/>`python -X utf8 -m holdings.research_lab debate 6187` | `uanalyze_full_dossier` +<br/>`uanalyze_stock_card` +<br/>`uanalyze_valuation_sandbox` +<br/>`uanalyze_deep_structure` +<br/>`uanalyze_stock_debate` / `uanalyze_head_to_head` | 體檢卡：`private/cards/<代號>.pro.md`<br/>7 圖：`private/dashboard/chart_<代號>.html`<br/>網頁：`private/dashboard/research.html`（分頁 3～4） |
| **7. 驗證選股因子、通用 21 年跨頻與開放式自訂規格回測（含 Spec Echo＋stat_guard＋一鍵向量 PDF）、單股歷史事件勝率或崩盤勝率（無前視偏差）** | `python -X utf8 -m holdings.sim_engine --preset monthly_rev_quality --pdf-out ../private/reports/sim_report.pdf`<br/>`python -X utf8 -m holdings.sim_engine --custom-spec spec.json --pdf-out ../private/reports/custom.pdf`<br/>`python -X utf8 -m holdings.sim_engine --event-study 3017`<br/>`python -X utf8 -m holdings.factor_lab --run`<br/>`python -X utf8 -m holdings.strategy_lab --run`<br/>`python -X utf8 -m holdings.strategy_lab2 --run`<br/>`python -X utf8 -m holdings.strategy_lab21 --run`<br/>`python -X utf8 -m holdings.strategy_lab3 --run`<br/>`python -X utf8 -m holdings.strategy_lab3 --holdout`<br/>`python -X utf8 -m holdings.strategy_lab4 --status`<br/>`python -X utf8 -m holdings.strategy_lab4 --run`<br/>`python -X utf8 -m holdings.backtest` | `uanalyze_sim_backtest` +<br/>`uanalyze_event_study` +<br/>`uanalyze_factor_lab` +<br/>`uanalyze_regime_backtest` | `private/dashboard/research.html`（實證實驗室分頁）<br/>向量 PDF：`private/reports/*.pdf`<br/>雙擊 `start-workbench.cmd` 解鎖即時隨查與自訂回測 |
| **8. 個人持股組合 6 構面診斷、共振 X 光、分點性格預警與處置／注意追蹤**（唯讀：讀已建好的總表） | `python -X utf8 -m holdings.build`（不加 `--update`：只用本機資料重建總表，不連網、不發佈）<br/>`python -X utf8 -m holdings.deep_events --disposition` | `uanalyze_portfolio_review` +<br/>`uanalyze_key_branches` +<br/>`uanalyze_governance_events` | `private/dashboard/index.html`（個人持股主頁） |
| **9. 個人券商對帳單 CSV 唯讀覆盤（含五級統計顯著性檢定與外部勝率宣稱驗算）、活知識證據鏈衰退帳本、優分析共識修正雷達、公開端點契約金絲雀與全歷史無限回補（含 R4 籌碼與期交所 TXF／TXO 歷史）** | `python -X utf8 -m holdings.trade_review --sample-demo`<br/>`python -X utf8 -m holdings.trade_review --verify-claim --win-rate 0.9259 --trades 27`<br/>`python -X utf8 -m holdings.research_lab rules audit`<br/>`python -X utf8 -m holdings.contract_canary`<br/>`python -X utf8 -m holdings.history_backfill --revision-radar`<br/>`python -X utf8 -m holdings.history_backfill --status`<br/>`python -X utf8 -m holdings.history_backfill --backfill-chips --max-days 15`<br/>`python -X utf8 -m holdings.taifex_hist --status` | `uanalyze_trade_review` +<br/>`uanalyze_thesis_ledger` +<br/>`uanalyze_consensus_radar` | `private/dashboard/research.html`（分頁 6 本機私有區） |
| **10. 美股回測資料底座、一線實戰派策略引擎與三軌紙上追蹤帳本**（四指數 PIT 歷史成分股含被剔除者、四基準含息總報酬、SEC 10-K／10-Q 財報可用日、Tiingo 下市股＋Yahoo 免金鑰存活股／ETF 雙源整合與美股雙引擎紙上帳本；存 `private/data/us_market.db` 與 `private/data/paper_ledgers/us_dual_engine_ledger.json`） | `python -X utf8 -m holdings.us_universe --status`<br/>`python -X utf8 -m holdings.us_universe --clean-benchmarks`<br/>`python -X utf8 -m holdings.us_universe --sync`（連網抓取，溫和限流）<br/>`python -X utf8 -m holdings.us_universe --sync-yahoo --index NDX,SOX --etfs SPY,QQQ`<br/>`python -X utf8 -m holdings.us_strategies --run-benchmarks`<br/>`python -X utf8 -m holdings.us_strategies --run-pit --index NDX,SOX`<br/>`python -X utf8 -m holdings.us_strategies --emit-qc`<br/>`python -X utf8 -m holdings.us_paper_runner --status`<br/>`python -X utf8 -m holdings.us_paper_runner --no-sync` | 無（CLI） | 對話直接列 `--status` 輸出<br/>紙上帳本：`private/data/paper_ledgers/us_dual_engine_ledger.json` |
| **11. 整包持股／外部庫存截圖滿血投委會檔案 × 條件式現金釋放有效前緣 × 專屬互動工作檯** | `python -X utf8 -m holdings.dossier portfolio --cash-target 20`（預設 `--style brief` 1 頁核心結論；完整明細加 `--style full`） | `uanalyze_full_dossier` | `private/dashboard/dossier_main/hub.html` + `index.html` + `chart_<代號>.html` |
| **12. AI 趨勢與跨資產投資邏輯研究（16 項公開與核對指標 × 7 主線 × 六大資產 × Brier 預測模板）** | `python -X utf8 -m holdings.ai_trends`<br/>`python -X utf8 -m holdings.ai_trends --sync` | `uanalyze_ai_trends` | 對話直接輸出結構化研究（預設只讀不寫入預測帳本） |

> **第 8 列只讀**：使用者只是問「幫我看組合」時，用 MCP `uanalyze_portfolio_review` 或上面那條不加 `--update` 的指令。`uanalyze-mcp/holdings/run_daily.ps1` 僅供平日 18:30 排程使用：它會連網同步全市場、對外發佈朋友持股頁並推播，**不要為了回答問題手動執行**；真的要手動補跑每日全量更新，先向使用者確認（對外發佈屬於先確認才做）。
>
> **新舊工具收斂規則**：早期 v1～v3 工具（如 `uanalyze_screener`、`uanalyze_peer_matrix`、`uanalyze_generate_decision_report`）已在 `bridge.py` 自動轉接至 5.0 全市場引擎以維持向下相容；另因 `server.js` 主力清單硬上限為 30 支（由 `test_architecture_boundaries.py` 守護），新增 `uanalyze_ai_trends` 時已將 `uanalyze_get_realtime_quote` 自 `tools/list` 遷入 `LEGACY_BRIDGE_TOOLS`（已知工具名者仍可直接透過 `tools/call` 呼叫，不影響既有腳本；依賴 `tools/list` 自動探索之客戶端改用 `uanalyze_stock_card` 檢視最新收盤與體檢）。新研究任務一律直接使用上表右側之 `5.0 / 5.5 / 6.0` 主力工具與模組。
>
> **行情工具遷移**　行情查詢只接收單一代碼，既有收盤研究可由體檢工具涵蓋，故優先保留其他獨立研究入口。即時行情仍須用 `tools/call` 指定 `{"name":"uanalyze_get_realtime_quote","arguments":{"stock_code":"2330"}}`。僅支援自動探索的客戶端會失去即時查詢能力，收盤資料不能替代即時行情。其他方案包括把行情模式併入體檢工具，或合併兩個研究入口後恢復行情列名，均需另調整參數契約。
>
> **保留期登記鎖檔紀錄（2026-12-07 完成開箱）**：第 3 輪 2014 年前保留期事前登記輪次 `r3_holdout_v2_20261207`（雜湊 `64dd8652ae5c…`，對應程式提交 `5726717`）已於 `2026-12-07` 完成唯一一次開箱（`runs=1`，報告 `private/research/strategy_lab_r3_holdout_v2_20261207_run1.md`）；前輪 `r3_holdout_20261129`／`358ac429…` 未開箱且保留供稽核。為維持歷史可重查性，R1～R3 既有 7 檔（`strategy_lab.py`、`strategy_lab2.py`、`strategy_lab21.py`、`strategy_lab3.py`、`stat_guard.py`、`factor_lab.py`、`rf_tw_1m_deposit.csv`）維持零改動；第 4 輪起一律另開獨立模組（如 `strategy_lab4.py`）並先 `--register` 再 `--run`。

---

## 四、改碼與交付必跑四層驗證閘門（Verification Gate）

任何修改 `uanalyze-mcp/` 選股、本體論、財報、估值或回測邏輯後，提交前**必須跑過四層系統不變量稽核閘門與離線回歸測試套件**：

```powershell
# 1. 四層自動化防呆與邏輯不變量稽核閘門（Schema 契約 + 數學不變量 + 防前視偏誤 + 20 題黃金題庫）
python -X utf8 uanalyze-mcp/test_system_invariants.py

# 2. 快層離線測試（開發中反覆驗證用：跳過 SLOW_CASES 慢項並平行跑；--fast --list 可看跳過項目）
python -X utf8 uanalyze-mcp/run_tests.py --fast

# 3. 全套離線測試：單一入口（提交／合併前必跑完整版；清單只寫在 run_tests.py，並檢查測試有沒有改到 private/ 正式資料）
python -X utf8 uanalyze-mcp/run_tests.py
```

開發中可用 `--fast`，提交／合併前仍必跑完整版 `run_tests.py`。測試清單只維護在 `uanalyze-mcp/run_tests.py` 的 `OFFLINE_TESTS`（`--list` 可列出）；新增測試檔要登記在那裡，或寫進 `EXCLUDED` 並註明原因，否則 `test_doc_commands.py` 會紅。
