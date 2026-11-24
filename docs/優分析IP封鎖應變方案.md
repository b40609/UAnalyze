# 優分析 IP 封鎖防範與節流機制

日期：2026-11-20

## 一、狀況與原因

- 症狀：瀏覽器或腳本連線 `api.uanalyze.com.tw`／`cronjob.uanalyze.com.tw` 出現 `ERR_CONNECTION_TIMED_OUT`。
- `api.uanalyze.com.tw` 與 `cronjob.uanalyze.com.tw` 不在 Cloudflare 後面，高頻或非正常瀏覽器請求可能觸發伺服器端對出口 IP 的自動封鎖。
- 封鎖原因（推測，無伺服器端紀錄）：過去腳本對同一台主機大量請求，且帶著冒充瀏覽器的標頭，被判定為爬蟲後觸發自動封鎖。

## 二、防範與處理原則

### 第 1 層：預設關閉直接 API 存取
- 本專案預設關閉 `UANALYZE_REMOTE_ENABLED`（只使用公開資料層 TWSE／TPEx／MOPS／TDCC）。
- 需要同步個人優分析法人共識時，一律改用 `holdings.ua_sync`（透過本機 Edge 登入個人帳號、單執行緒循序模擬操作、每頁隨機等待 15～45 秒，遇 403／429／驗證碼立即暫停 24 小時）。

### 第 2 層：聯絡官方客服確認
- 若確認出口 IP 被誤封，請直接聯絡優分析官方客服確認是否觸發防護機制與頻率規範，切勿使用 Proxy／VPN 繞過封鎖。

### 第 3 層：客戶端節流保護（已實作）
`uanalyze-mcp/uanalyze_client.py` 中，所有對優分析主機的 GET 改為統一走 `_request_json`：
- 同一主機兩次請求至少間隔 `UANALYZE_MIN_INTERVAL` 秒（預設 1.5）。
- 收到 HTTP 403 或 429 後，該主機冷卻 `UANALYZE_BLOCK_COOLDOWN` 秒（預設 1800），冷卻期間不送出任何請求。
- 逾時後該主機熔斷 60 秒。
- 成功的回應快取在 `cache/http`，有效時間 `UANALYZE_HTTP_CACHE_TTL` 秒（預設 6 小時，設 0 則停用），同一個查詢不會重複打 API。
- 驗證：`python -X utf8 uanalyze-mcp/test_request_throttle.py`（離線，4 項 PASS）、`python -X utf8 uanalyze-mcp/test_remote_guard.py`（離線，5 項 PASS）。
