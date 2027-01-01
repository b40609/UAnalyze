# 論點重驗欄位表 · judgement.v1

雙擊 `start-recheck.cmd` 開啟本機網頁，僅用台股公開資料。網頁及重驗共用本工作區 Git 忽略的 `private/recheck/cards.json`，不寫舊正式帳本、不取瀏覽器暫存。合成練習另用 `python -X utf8 -m holdings.recheck_trial`，只存 `private/recheck_trial/`，不混入網頁。

## 本機前端契約

- 同源 `GET /api/recheck` 讀取及重驗，`POST /api/recheck` 送 JSON。成功回傳完整 `judgement.v1`，失敗回傳 `{ok:false,error:string}`。開頁、重整時重讀公開資料庫，沒有跨網域存取。B 版可直接接同一 API。雙擊入口提供 `holdings/recheck.html`，既有本機工作檯也提供 API。
- 建卡送 `{"action":"add","code":"9998","thesis":"產品組合穩定","source_quote":"原始依據","kill_switches":[{"metric":"gm_lt","threshold":25}]}`。代號為四位數，假設、依據和條件必填。`gm_lt` 單季毛利率、`yoy_lt` 單月營收年增、`cum_yoy_lt` 累計營收年增，單位 %，皆嚴格低於。可同時指定多項。
- 改條件送 `action=revise`、`entry_id`、`expected_version` 與完整 `kill_switches`。記下維持或補證據送 `action=review`、`entry_id`、`expected_version`、`event_id`（可為 null）、`decision=keep|supplement`、`note`。資料或版號已變時重新讀取。寫入成功另回傳 `entry_id`。
- 頂層新增 `data_mode="public"`、`data_warning`（字串或 null）。每張卡新增 `reviews[]`，含 `version,event_id,decision,note,recorded_at`。各 `ks_checks[]` 新增 `source_detail`（原始表名或公開網址）、`filed_date`（實際申報日或 null）、`issue`（缺件原因或 null）。資料期別不等於公告日，缺件以證據不足優先。不要將文字當 HTML。
- 舊版 CLI 與 MCP 的正式帳本獨立於本機網頁，不能當作網頁寫入端。以下是共用欄位。

| 路徑 | 型別與含義 |
| --- | --- |
| `schema_version`、`audited_at`、`entries` | 固定字串 `judgement.v1`、台北 ISO 8601 核對時間、逐卡陣列。以下路徑相對於每張卡。 |
| `code`、`id`、`version` | 字串代號、固定卡號、整數版號。以卡號和版號找原判斷。同公司可有多張卡，不依陣列順序配對。 |
| `recorded_at`、`created_at`、`horizon_days` | 本版建立時間含 +08:00、當地日期、追蹤天數。期限用於追蹤，不會自動改判。舊卡可能只有日期。 |
| `thesis`、`source_quote`、`notes`、`entry_snapshot` | 假設、原文依據、備註、當時數值和期別。舊欄位可能省略，缺值顯示待補。 |
| `kill_switches[]`、`history[]` | 本版全部條件。歷史版本保留原條件、快照及改版當時的 `last_check`。核對不寫回，不改評分、信心或劇本機率。 |
| `has_new_evidence`、`event_id` | 布林值表示某個相關期別比建卡時新。相同卡、版本及核對內容有相同事件碼，前端記住已顯示的碼以免重複提醒。沒有更新時為 false、null。 |
| `ks_checks[]` | `metric`、`operator`、`threshold`、`unit` 為條件。另有來源 `source`、前後期別 `previous_period`、`period`、本次數值 `current`、布林 `new`、`missing`、`triggered`。數值缺漏為 null，先看 missing。 |
| `verdict_code`、`verdict`、`reason` | `insufficient` 證據不足、`falsified` 要重看、`intact` 仍成立，附判定理由。任何必要資料缺漏優先。無新期別不列提醒。仍成立只表示本次未觸發條件。 |

## 舊版 CLI 與 MCP 相容說明

- `add` 明列 `stock_code`、`thesis`、`kill_switches`，可附 `source_quote`、`horizon_days`。範例為 `[{"metric":"gm_lt","threshold":25}]`，代表單季毛利率嚴格低於 25%，等於不觸發。文字本身不會轉成規則。CLI 使用 `--condition gm_lt=25`，多條重複指定。
- `revise` 傳 `entry_id`、`expected_version` 和完整新條件，舊版號會被拒絕。CLI 使用 `ledger revise 卡號 --expected-version 1 --condition gm_lt=22`。新版本以修訂時最新資料為基準。同一基準期的更正無法獨立識別為新公告。
- 舊 JSON 陣列或含 `entries` 的物件皆可讀，無須批次遷移。首次寫回既有帳本前保留同目錄 `thesis_ledger.json.pre-recheck.bak`。還原時先停止寫入，另存現行檔，再將備份複製回原檔名。指紋只偵測意外改寫，無法驗證惡意修改。舊卡只保留實際存入的門檻，請先核對原文。

資料僅供研究與核對，不構成投資建議。
