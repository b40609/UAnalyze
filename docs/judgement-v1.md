# 論點重驗欄位表 · judgement.v1

雙擊根目錄 `start-recheck.cmd` 可用 A、B、C 三組合成季報試用。輸入一張假設和毛利率門檻，之後再輸入新一季數值，缺值留白。關閉重開會保留在本機 `private/recheck_trial/`。這個入口不讀正式帳本、不連網，也不推播。

## 前端讀取

正式帳本使用 `uanalyze_thesis_ledger` 的 `action=audit, format=json`，可加 `stock_code`。在 `uanalyze-mcp/` 也可執行 `python -X utf8 -m holdings.research_lab ledger audit --format json`。工作檯的 `D.ledger` 是產生網頁當下的快照。瀏覽器本地卡另存在 localStorage，沒有上傳或合併到正式帳本。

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

## 寫入與還原

- `add` 明列 `stock_code`、`thesis`、`kill_switches`，可附 `source_quote`、`horizon_days`。範例為 `[{"metric":"gm_lt","threshold":25}]`，代表單季毛利率嚴格低於 25%，等於不觸發。文字本身不會轉成規則。CLI 使用 `--condition gm_lt=25`，多條重複指定。
- `revise` 傳 `entry_id`、`expected_version` 和完整新條件，舊版號會被拒絕。CLI 使用 `ledger revise 卡號 --expected-version 1 --condition gm_lt=22`。新版本以修訂時最新資料為基準。同一基準期的更正無法獨立識別為新公告。
- 舊 JSON 陣列或含 `entries` 的物件皆可讀，無須批次遷移。首次寫回既有帳本前保留同目錄 `thesis_ledger.json.pre-recheck.bak`。還原時先停止寫入，另存現行檔，再將備份複製回原檔名。指紋只偵測意外改寫，無法驗證惡意修改。舊卡只保留實際存入的門檻，請先核對原文。

資料僅供研究與核對，不構成投資建議。
