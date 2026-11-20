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

## 離線測試

```
python -X utf8 uanalyze-mcp/test_remote_guard.py
python -X utf8 uanalyze-mcp/test_request_throttle.py
```
