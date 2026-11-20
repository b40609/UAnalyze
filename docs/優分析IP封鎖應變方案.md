# 優分析 IP 封鎖應變方案

日期：2026-11-20

## 一、狀況與證據

- 症狀：瀏覽器登入優分析時跳轉 `api.uanalyze.com.tw/auth/sso/start`，出現 `ERR_CONNECTION_TIMED_OUT`。
- `api.uanalyze.com.tw` 與 `cronjob.uanalyze.com.tw` 是同一台 AWS 東京主機 `18.182.201.90`，不在 Cloudflare 後面。
- 本機連 `18.182.201.90` 的 443、80 埠全部逾時；traceroute 第 13 跳之後沒有回應。
- check-host.net 的 11 個外部節點（jp1、hk1、sg1、in2、kz1、pl1、rs1、ru2、ua1、ua3、us2）連 443 全部成功，伺服器正常運作。
- 本機 DNS、hosts、proxy、Windows 防火牆都沒有異常；`uanalyze.com.tw`、`pro.`、`gidp.` 與其他 AWS 東京主機都連得上。
- 本機有線網卡 IP 是 `140.96.24.86`（DHCP），但實際對外 IP 是 `175.98.165.162`（AS9924 台灣固網），可見對外 IP 是上游 NAT 換出來的，本機改不了。
- 改用手機網路後可以正常登入，確認被封的是 `175.98.165.162`。
- 封鎖原因（待驗證，沒有伺服器端紀錄）：推測是本 repo 的腳本對同一台主機大量請求，而且帶著冒充瀏覽器的 User-Agent、Origin 與 `X-Requested-With`，被判定為爬蟲後自動封鎖。

## 二、方案

### 第 1 層：立即可用（已確認可行）
需要登入或跑腳本時，電腦改接手機熱點或其他網路。

### 第 2 層：在原網路下換出口 IP（擇一）
| 做法 | 成本 | 風險 | 狀態 |
|---|---|---|---|
| Cloudflare WARP（`winget install Cloudflare.Warp`） | 免費 | 全機流量都經過 Cloudflare；公司網路可能禁止 VPN | 未實測，要你同意才安裝 |
| Tailscale 出口節點（另一台在不同網路上的電腦執行 `tailscale up --advertise-exit-node`，本機執行 `tailscale set --exit-node=<那台>`） | 免費，本機已安裝 | 那台電腦必須保持開機 | 目前 `tailscale exit-node list` 回 `no exit nodes found` |
| 只讓 `18.182.201.90` 走第二張網卡（`route add 18.182.201.90 mask 255.255.255.255 <第二網路閘道>`，需要系統管理員權限） | 免費 | 需要同時接兩個網路 | 本機 Wi-Fi（192.168.50.x）目前沒有對外連線 |

### 第 3 層：請優分析解封（根本解）
寄信或用客服聯絡，附上下方草稿。

### 第 4 層：避免再被封（已實作）
`uanalyze-mcp/uanalyze_client.py` 中，所有對優分析主機的 GET 改為統一走 `_request_json`：
- 同一主機兩次請求至少間隔 `UANALYZE_MIN_INTERVAL` 秒（預設 1.5）。
- 收到 HTTP 403 或 429 後，該主機冷卻 `UANALYZE_BLOCK_COOLDOWN` 秒（預設 1800），冷卻期間不送出任何請求。
- 逾時後該主機熔斷 60 秒（原本只對 cronjob 有效，現在每台主機都適用）。
- 成功的回應快取在 `cache/http`，有效時間 `UANALYZE_HTTP_CACHE_TTL` 秒（預設 6 小時，設 0 則停用），同一個查詢不會重複打 API。
- 法說會逐字稿兩支 GIDP 請求也改走同一套節流。
- 驗證：`python uanalyze-mcp/test_request_throttle.py`（離線，4 項 PASS）、`python uanalyze-mcp/test_null_penetration.py`（0 個隱患）。

尚未處理：根目錄的 `fetch_*.py` 等一次性腳本仍然直接呼叫 `urlopen`，沒有節流。要重跑之前，建議先改成透過 `UAnalyzeClient` 呼叫。

## 三、解封聯絡草稿

> 主旨：付費會員帳號無法連線 api.uanalyze.com.tw，請協助確認 IP 是否被封鎖
>
> 您好，我是優分析付費會員（帳號：＿＿＿＿）。
> 自 2026-11-20 上午起，從固定 IP `175.98.165.162` 連線 `api.uanalyze.com.tw` / `cronjob.uanalyze.com.tw`（18.182.201.90）都逾時，無法登入（ERR_CONNECTION_TIMED_OUT）；改用其他網路則一切正常。
> 想請教這個 IP 是否觸發了防護機制而被封鎖？如果是，麻煩協助解封；若使用頻率有規範，也請告知上限，我會照規範調整。
> 謝謝！
