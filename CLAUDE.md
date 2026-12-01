# UAnalyze 專案指引（CLAUDE.md）

請優先閱讀並嚴格遵守同目錄下之 **[AGENTS.md](./AGENTS.md)** 與 **[NOW.md](./NOW.md)**。

## 快速摘要（與 AGENTS.md 完全同步）

1. **確定性路由優先、禁止臨場湊 SQLite 黑盒腳本**：
   - 問全市場選股／近期觀察名單：執行 `python -X utf8 -m holdings.router --limit 20`（於 `uanalyze-mcp/`）或呼叫 `uanalyze_strategy_router`。
   - 問指定策略／題材選股：執行 `python -X utf8 -m holdings.fundamentals --screen <策略> --limit 20` 或呼叫 `uanalyze_market_screen`。
   - 問同業／供應鏈比較：執行 `python -X utf8 -m holdings.peers --query <題材或代號>` 或呼叫 `uanalyze_peer_pk`。
   - 問單股深度體檢與雙軌 DCF：執行 `python -X utf8 -m holdings.dossier stock <代號>`（全 8 模組滿血檔案）或 `python -X utf8 -m holdings.card <代號> --mode pro` 與 `python -X utf8 -m holdings.valuation --code <代號>`。
   - 問整包持股／外部庫存截圖診斷與條件式現金釋放試算：先將庫存轉為標準 CSV，執行 `python -X utf8 -m holdings.dossier portfolio --cash-target 20` 或呼叫 `uanalyze_full_dossier`，**嚴禁**在 `scratch/` 手刻淺層分析腳本或空洞拒絕。
   - **嚴禁**自行手寫臨時 SQLite 查詢私加 `foreign_20d > 0` 或靜態 `PE <= 25` 等未宣告硬門檻。
2. **選股漏斗透明帳本（Funnel Transparency Trace）**：
   - 每次選股回覆頂部必須揭露 `funnel_summary`（全市場母體 → 各層排雷與規則過濾剩餘家數）及差一項遺珠（Near-Misses）。
3. **紅線**：
   - 預設關閉對 `*.uanalyze.com.tw` 的遠端存取、不讀取或印出 `.env` 機密。
   - 嚴禁買賣推介禁語（見 `uanalyze-mcp/holdings/debate.py` 之 `BANNED_PHRASES`），文末必附免責聲明。
   - 嚴禁任何 LaTeX 數學語法，所有數值與公式一律用純文字。
4. **必跑驗證**：修改程式碼後必跑 `python -X utf8 uanalyze-mcp/test_system_invariants.py` 與全套離線測試 `python -X utf8 uanalyze-mcp/run_tests.py`（單一入口，清單只寫在這支裡）。
