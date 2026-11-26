# UAnalyze 看盤被動側錄擴充（零額外請求）

這是一個純本機、無外部連線的 Manifest V3 瀏覽器擴充，讓你在日常使用 Edge／Chrome 瀏覽自己訂閱的優分析頁面時，順手將頁面**本來就已經下載到記憶體裡的白名單資料 JSON** 存檔至本機，再交由 `holdings.ua_ingest` 匯入 `private/ua_data/`。

## 安全保證
- **零額外 HTTP 請求**：僅監聽瀏覽器自己載入的回應，不主動打任何 API，對目標站 100% 等同真人看盤。
- **最小權限**：僅使用 `debugger`、`activeTab`、`downloads`；只有在你**親手點擊圖示**的那個優分析分頁上才生效。
- **絕不存憑證**：白名單嚴格限定優分析資料表端點，全面排除 `auth|token|login|session|user|member|account|payment`，且**不儲存任何 Request/Response Headers 或 Cookie**。

## 3 步安裝（Edge 或 Chrome）
1. 在網址列輸入 `edge://extensions`（Edge）或 `chrome://extensions`（Chrome），右上角開啟 **開發人員模式**。
2. 點選 **載入未封裝項目（Load unpacked）**，選擇此資料夾：`uanalyze-mcp/browser_extension/ua_passive_capture`。
3. 瀏覽優分析時：
   - 點一次工具列擴充圖示 → 顯示綠底 `REC`，**接著重新整理頁面或切換想看的股票／表格**（每記錄到一份資料表數字會自動遞增；若出現 `!` 表示有部分頁面回應未能讀取本體）。
   - 逛完要看的頁面後再點一次圖示 → 自動下載 `ua-capture-YYYYMMDD-HHMMSS.json`（單檔超過 1.2 MB 會自動分片為 `-part1.json` 等）並於下載成功後卸載偵錯器。
4. 在 `uanalyze-mcp/` 目錄匯入本機資料庫：
   ```powershell
   python -X utf8 -m holdings.ua_ingest "$env:USERPROFILE\Downloads\ua-capture-*.json"
   ```
   （若不用擴充，也可以直接在 DevTools `Network` 面板右鍵 **Save all as HAR with content**，丟給同一支 `holdings.ua_ingest` 指令；匯入完會自動清空並刪除優分析 `.har` 檔防止 Cookie 殘留。）
