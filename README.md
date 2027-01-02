# OpenCIO

OpenCIO 是幫你在投資裡更容易找出方向的投資研究工具。CIO 指投資長，非資訊長。從你的世界觀出發，推演情境、提出預測、驗證假設、追蹤結果。它不是選股器，也不提供交易訊號或承諾獲利。

一套本機優先（Local-First）、免持股 CSV 開箱即用的台股買方級研究系統：整合 **TWSE／TPEx／MOPS／集保／公開券商分點／美國 SEC EDGAR XBRL** 與選用之個人優分析共識，提供全市場 1,940+ 檔基本面多策略選股、16 條細分供應鏈同業 PK、美股四大 CSP CAPEX 與晶片龍頭存銷比校準、反討好紅藍軍思辨室、Point-in-Time 因子勝率實驗室、開獎夜去季節性轉折榜、董監質押／法說行事曆，以及支援 Claude／Cursor 的 **MCP 6.0（30 工具，含單一呼叫複合編譯器 `uanalyze_full_dossier`）** 伺服器。

> **隱私設計**：所有個人持股明細、SQLite 資料庫（`market.db`）、優分析瀏覽器登入設定檔與分享金鑰，一律只存在你電腦本機的 `private/` 資料夾（已列入 `.gitignore`），**不會上傳到 GitHub，協作者之間也彼此看不到對方的持股或帳號**。

---

**更名相容性**　Python 專案名稱改為 `opencio-workbench`。原有安裝無需重裝。沿用 GitHub 倉庫、`uanalyze-mcp/` 目錄、`python -m holdings.*` 指令與 MCP 工具 ID。新設定使用 `OPENCIO_DB_PATH`、`OPENCIO_US_DB_PATH`、`OPENCIO_TAIFEX_DB_PATH`、`OPENCIO_TRIAL_LEDGER`、`OPENCIO_SEC_CONTACT`、`OPENCIO_PUBLIC_MIN_INTERVAL`。同一來源中新鍵優先，舊的 `UANALYZE_` 前綴仍可用。保留原有 `.env`、`private/data/`、優分析連線設定與憑證，不需搬移資料。

## 一、這套系統能做什麼？（對照優分析常見需求）

完整個股檔案已附財報勾稽、月營收模型偏差與三表情境推演。[財報與研究實驗操作說明](docs/filing-research.md)列出 SEC 即時下載、申報回放、跨市場事件視窗與公開資料滾動實驗的口徑、指令和限制。

優分析很適合單檔深度查閱，但當手上有十幾檔持股或想交叉比對籌碼分點時，往往得一檔一檔點。本專案補強以下能力，並區分「100% 公開資料即可跑」與「登入個人優分析後解鎖」：

| 功能模組 | 狀態 | 說明（無優分析帳號也可跑公開資料版） |
|---|---|---|
| **個股體檢卡（M1）** | **立即可用** | 支援 **白話重點／標準散戶／專業操盤** 三版本切換：林區六類分類、10 項檢查打勾、反推 DCF × 四條基準線、多尺度估值足球場 SVG、5×5 WACC 敏感度矩陣、存貨循環四象限與證偽條件（Kill Switch）。 |
| **作弊工具／訂單能見度選股** | **立即可用** | 內建 `cheat_tool`（存銷比見頂反轉＋合約負債動能＋營收谷底轉折）、`order_visibility`（合約負債季增）、`roic_growth` 與全市場公開條件快篩。 |
| **整包持股健檢儀表板（M2）** | **立即可用** | 單頁離線互動 HTML：跨持股隱性共振 X 光（PCA 有效獨立押注數與大跌日同跌率）、雙層水下回撤反事實調倉沙盒（What-If 滑桿）、四桶行動分流與每日 16 項異動提醒。 |
| **量化關鍵分點與隔日沖** | **立即可用** | 依過去一年逐日券商分點進出，自動算出每檔買低賣高、具備 20 日擇時能力的關鍵分點與隔日沖常客（補齊優分析無分點籌碼的缺口）。 |
| **優分析法人共識自動帶入** | **選用（需個人帳號）** | 在本機 Edge 手動登入一次你自己的優分析付費帳號，盤後循序低頻（每檔間隔 15～45 秒）讀取年度／季度法人 EPS 共識與上下修，自動併入體檢卡與估值模型。 |
| **AI Agent 對話研究（MCP 6.0）** | **立即可用（30 工具）** | 掛載 `uanalyze-mcp/server.js` 到 Claude Desktop、Claude Code 或 Cursor，直接用自然語言執行全市場選股、單股／整包組合滿血複合檔案（`uanalyze_full_dossier`）、美股 SEC 客戶校準、法說言行兌現核驗、供應鏈 PK、反討好思辨與組合診斷。 |
| **崩盤漲跌統計全市場排序（M3）** | **立即可用** | 以 TWSE／TPEx 官方歷史收盤＋官方除權息／減資表精算 4 次（2008／2011／2015／2018）或 6 次（加 2020／2022）崩盤後 1 年還原反彈，提供**全市場 1,900+ 檔降冪排序**、大盤三分回檔進度（-9%／-18%／-27%）、歷史 4 中 3 勝率＋單次扭曲排除與獨立互動網頁（補齊優分析只能單檔看的缺口）。 |
| **4.0 五維全景體制與動態策略路由** | **立即可用** | 100% 免費官方公開源（國發會 6099／TWSE／TPEx／期交所／美財政部／CBOE VIX）合成五維全景雷達（含 Jump Model 防假切換體制、除權息還原市場寬度分與 30+ 產業 RRG 輪動），自動路由 P1～P6 優分析劇本、標紅封鎖陷阱模組，並輸出 ±20% 門檻梯度、差一項遺珠（Near-Misses）與 Walk-Forward 歷史參數回測實證。 |
| **4.0 商業模式本體論與白盒因果 DCF** | **立即可用** | 內建五大台股商業模式指標有效性字典（辨識設備股存貨天數／循環股低 PE 誤判陷阱），並為 DCF 加上參數定錨理由、終值比重、ΔWACC／Δg1／Δg2 邊際彈性模擬、同業 Base-Rate 現實檢驗與 Critic 反詰關卡。 |
| **5.0 免持股全市場基本面選股與排雷** | **立即可用（Stage 1）** | 零持股 CSV 依賴：透過 MOPS 全市場單季彙總表（`t163sb04`／`t163sb05`）自動同年度單季差分還原＋多月營收歷史（`t21sc03`），毫秒級跑全市場 1,940+ 檔「三率雙升、營業費用飛輪（DOL）、ROIC 護城河、月營收爆發共振、Piotroski F-Score 體質排雷與業外／景氣循環低 PE 隔離」，並對候選股提供 Stage B 存貨／合約負債／FCF 按需精煉。 |
| **5.0 細分供應鏈同業 PK × 互動估值沙盒** | **立即可用（Stage 2）** | 內建 16 條台股實戰細分產業鏈（CoWoS 設備、水冷散熱、高階 CCL/PCB、ABF、CPO、AI 伺服器、重電、記憶體循環等），支援題材詞／單股自動配對／自訂 2～8 檔並排 PK（池內營收市占消長、毛利×週轉四象限、杜邦拆解、龍頭 vs 二線定位、銅銀油 +20% 壓測），搭配互動式反推 DCF 驅動因子沙盒與兩業務分段（SOTP）TAM 飽和度檢驗。 |
| **5.0 反討好紅藍軍思辨 × 論點時光機 × `research.html`** | **立即可用（Stage 3）** | 零持股開箱即用之單頁離線主工作檯 `private/dashboard/research.html`（五分頁打通選股／供應鏈 PK × DCF 滑桿／反討好紅藍軍思辨室／全景體制／實證勝率實驗室；有本機持股檔才自動顯示持股外掛），內建單股多空交鋒、雙股二選一 PK、蘇格拉底反詰（先站對立面挑刺）與免綁持股研究論點時光機（自動以最新財報驗收證偽線）。 |
| **5.0 Point-in-Time 因子與策略勝率實驗室** | **立即可用（Stage 4）** | 嚴格對齊台股法定財報公告日後首個交易日，零前視偏差截斷歷史財報＋官方除權息／減資還原報酬，橫向實證全市場等權基準、未排雷高 ROE、排雷 ROIC 護城河、三率雙升、營業費用飛輪、F-Score 防禦與業外／循環低 PE 警戒池於 1Q／2Q／4Q 持有期之真實勝率、超額 Alpha 與踩雷率。 |
| **5.5 美股 SEC EDGAR 連動 × 法說言行兌現（B1）** | **立即可用** | 直連美國 SEC EDGAR 免費官方 XBRL API，自動還原四大 CSP（MSFT/GOOGL/AMZN/META）單季 CAPEX 斜率與晶片龍頭（NVDA/AMD/AVGO）存銷比，直接校準台股供應鏈；並升級法說會引擎支援中英文指引萃取與後續 1～2 季財報自動對答案。 |
| **5.5 財報深剖 × 開獎夜轉折 × 董監法說（B2）** | **立即可用** | Stage B 補齊應收天數 DSO、CAPEX／折舊時滯壓力曲線、EBITDA 與可選附註存貨三細項；內建全市場月營收去季節性 Z-Score 與細鏈共振開獎榜，以及 TWSE/TPEx/MOPS 董監高質押警戒、內部人轉讓事前申報、法說會與除權息行事曆。 |

---

## 二、5 分鐘快速開始（Windows PowerShell）

### 步驟 1：下載專案與安裝依賴

需要 **Python >= 3.11**（若要掛載 MCP 給 AI 工具使用，另需 **Node.js >= 18**）。

```powershell
git clone https://github.com/b40609/UAnalyze.git
cd UAnalyze
pip install -e .
```

### 步驟 2：免建持股檔，直接試跑「個股體檢卡」與「作弊工具選股」

進入 `uanalyze-mcp` 目錄後，直接指定股票代號即可自動從證交所／櫃買／公開資訊觀測站抓公開資料並產出報告：

```powershell
cd uanalyze-mcp

# 1. 零持股檔直接同步全市場公開底座（行情、籌碼、評價、全市場近 6～12 季三表彙總與多月月營收，已結束期別永久快取）
python -X utf8 -m holdings.update --market-only
python -X utf8 -m holdings.fundamentals --sync --quarters 6 --months 13

# 2. 全市場 1,940+ 檔毫秒級基本面策略選股（三率雙升 / 營業費用飛輪 / ROIC 護城河 / F-Score 排雷 / 月營收爆發）
python -X utf8 -m holdings.fundamentals --screen three_margins_up --limit 20
python -X utf8 -m holdings.fundamentals --screen opex_flywheel --limit 20
python -X utf8 -m holdings.fundamentals --stock 2330

# 3. 補齊多季財報與法定公告日收盤，跑嚴格 Point-in-Time 全市場因子勝率與排雷消融實驗室（已結束日期永久快取）
python -X utf8 -m holdings.factor_lab --sync --quarters 16 --run

# 4. 建置並直接用瀏覽器開啟「零持股全市場選股與深度思辨主工作檯」（research.html）
python -X utf8 -m holdings.workbench
# 完成後直接打開 private\dashboard\research.html（支援桌面與 iOS WebKit 手機瀏覽）

# 5. 產出台積電（2330）或萬潤（6187）的白話／標準／專業三版本體檢卡（首次會初始化上市櫃代號表，約 1～2 分鐘）
python -X utf8 -m holdings.card 2330 --fetch --mode all

# 6. 執行「作弊工具」選股掃描（支援 --pool all 全市場兩段式或 --pool focus / 自訂代號）
python -X utf8 uanalyze_screener.py --strategy cheat_tool --pool all

# 7. 執行「崩盤選股」全市場排序並產出互動網頁（首次同步 2008～2026 官方歷史行情與除權息約 2～3 分鐘，之後永久快取毫秒級查詢）
python -X utf8 -m holdings.crash --update --strict --html
# 完成後直接用瀏覽器打開 private\dashboard\crash.html，可自由切換經典 4 次／完整 6 次並篩選排序
# 查詢指定個股歷次崩盤還原表現：
python -X utf8 -m holdings.crash --code 2330,6187,2467
```

產出的體檢卡 Markdown 與 JSON 也會同步存放在 `private/cards/`。

### 步驟 3：建立你自己的「互動持股健檢儀表板」

1. 將根目錄的範例檔 `holdings.example.csv` 複製到 `private/` 並以今天日期命名：
   ```powershell
   # 在專案根目錄執行
   New-Item -ItemType Directory -Force -Path private | Out-Null
   Copy-Item holdings.example.csv private\holdings-2026-11-24.csv
   ```
2. 用 Excel 或記事本打開 `private\holdings-2026-11-24.csv`（UTF-8 編碼），改成你自己的持股：
   - 欄位格式：`帳戶,名稱,類別,市價,均價,股數,損益,報酬率%`（`名稱` 可填中文股名如 `台積電` 或代號；`類別` 填 `現股`、`融資` 或 `可轉債`）。
   - 若不想填成本與股數、只想看多組觀察組合或朋友組合的比重健檢，可另外新增 `private\portfolios\<組合名稱>.csv`，只需兩欄：`名稱,比重`（比重留空則自動等權重）。
   - 若有想每天追蹤體檢但未持有的標的，可新增 `private\watchlist.csv`（只需一欄：`名稱`）。
3. 執行更新與組表（第一次執行會回補持股近 13 個月日 K 與 5 年本益比，遵循證交所每 3 秒一次節流，依檔數約需 10～30 分鐘；之後每天增量更新僅需 3～5 分鐘）：
   ```powershell
   cd uanalyze-mcp
   python -X utf8 -m holdings.build --update
   ```
4. 完成後直接用瀏覽器打開本機 `private\dashboard\index.html`，即可操作右上角 **白話重點｜標準散戶｜專業操盤** 切換、共振網路圖與調倉沙盒。

---

## 三、（選用）接上你自己的優分析付費帳號

未登入優分析時，系統預設以 100% 公開資料運作（缺少法人預估共識時會誠實標示「無資料」並改用歷史成長、累計營收與同業中位數對照反推 DCF）。若你有自己的優分析付費帳號：

```powershell
cd uanalyze-mcp

# 1. 跳出本機專用 Edge 視窗，親手登入一次優分析（登入狀態僅存於本機 private/ua_browser/，程式不讀帳密與 token）
python -X utf8 -m holdings.ua_sync --login

# 2. 低頻同步持股的法人 EPS 共識（模擬真人點擊，頁面間隨機等待 15～45 秒）
python -X utf8 -m holdings.ua_sync --sync

# 3. 不連網重新組裝儀表板，將法人預估納入體檢卡與上下修提醒
python -X utf8 -m holdings.build
```

> **共用辦公室網路特別注意**：切勿將 `.env` 內的 `UANALYZE_REMOTE_ENABLED` 改為 `1`（舊版直接打 API 可能觸發官方 IP 風控封鎖，影響整個辦公室對外固定 IP）。請一律維持預設關閉，僅使用上方 `holdings.ua_sync` 瀏覽器低頻同步，且遇到 403／429／驗證碼時程式會自動暫停 24 小時保護帳號與 IP。

---

## 四、（選用）掛載 MCP 伺服器給 Claude／Cursor 使用

在 Claude Desktop（`claude_desktop_config.json`）、Claude Code 或 Cursor 的 MCP 設定中加入（請將路徑改為你電腦實際 clone 的絕對路徑）：

```json
{
  "mcpServers": {
    "uanalyze-mcp": {
      "command": "node",
      "args": ["C:/Users/你的帳號/Desktop/UAnalyze/uanalyze-mcp/server.js"]
    }
  }
}
```

接上後可直接對 AI 提問：
- 「用 `uanalyze_factor_lab` 檢視 OpenCIO 5.0 嚴格 Point-in-Time 歷史實證：比較未排雷高 ROE vs 排雷 ROIC 護城河 vs 業外／循環低 PE 警戒池的勝率、超額 Alpha 與踩雷率」
- 「用 `uanalyze_devils_advocate` 針對 `3324` 雙鴻挑我的刺：我偏多，覺得水冷滲透率翻倍且 PE 17 倍很便宜，請先用硬數據反駁我」
- 「用 `uanalyze_head_to_head` 把 `3017` 奇鋐跟 `3324` 雙鴻做 8 維二選一 PK 辯論」
- 「用 `uanalyze_thesis_ledger` 幫我記錄 `2467` 志聖的研究論點與 3 條證偽線，之後隨時自動對答案」
- 「用 `uanalyze_peer_pk` 幫我把『水冷』或『CoWoS』供應鏈同業並排 PK，看誰在搶市占、誰毛利高、銅價漲 20% 誰抗震」
- 「用 `uanalyze_valuation_sandbox` 幫我推演 `3324` 雙鴻：若毛利率回升 +2.5 點、未來 5 年成長 20%、WACC 10% 的估值與同業基準率」
- 「用 `uanalyze_segment_valuation` 幫我把既有成熟業務與新規格業務拆開算 SOTP 重估幅度與 TAM 飽和度」
- 「用 `uanalyze_market_screen` 跑全市場 `three_margins_up`（三率雙升＋本業純度排雷）或 `roic_moat`（搭配 `exclude_cyclical_peak=true` 隔離循環高點低 PE 陷阱）」
- 「用 `uanalyze_fundamental_profile` 查 `3324` 雙鴻近 8 季單季三率、營業費用率稀釋、杜邦三因子、本業純度與 Piotroski F-Score」
- 「用 `uanalyze_stock_card` 幫我抓公開資料體檢 `6187` 萬潤，給我白話版跟專業版對照」
- 「用 `uanalyze_screener` 跑 `cheat_tool` 作弊工具策略，掃描核心池有哪些存銷比反轉標的」
- 「用 `uanalyze_market_screen` 篩選本機資料庫裡累計營收年增 >= 20%、本益比 <= 25 倍、近 20 日外資買超的半導體股」
- 「用 `uanalyze_crash_screen` 查全市場符合崩盤選股三條件（經典 4 次至少 3 次大漲且無單次扭曲）的科技上游標的，並看 `2467` 歷次崩盤還原反彈明細」
- 「用 `uanalyze_key_branches` 查 `3017` 奇鋐的關鍵分點與隔日沖動作」

---

## 五、常用指令速查表（於 `uanalyze-mcp/` 內執行）

| 用途 | 指令 |
|---|---|
| 盤後增量更新（全市場公開底座＋5.0 季報／多月營收／五維體制／新公告日因子＋重建 `index.html`、`regime.html`、`research.html`） | `python -X utf8 -m holdings.build --update` |
| 匯出乾淨單檔 HTML 與 AES-256-GCM 加密靜態頁（加 `--with-research` 一併加密發佈 5.0 研究工作檯） | `python -X utf8 -m holdings.share --export --with-research` |
| 盤後例外推播預覽（整合持股變動＋5.0 論點證偽觸發＋五維體制切換＋新財報／月營收就緒） | `python -X utf8 -m holdings.notify --dry-run` |
| 不連網直接重組本機儀表板 | `python -X utf8 -m holdings.build` |
| 查詢任意個股三版本體檢卡（自動補公開資料） | `python -X utf8 -m holdings.card 2330 --fetch --mode all` |
| 作弊工具／訂單能見度／ROIC／崩盤策略選股 | `python -X utf8 uanalyze_screener.py --strategy cheat_tool --pool focus` |
| 崩盤漲跌統計全市場更新、三條件排序與互動網頁 | `python -X utf8 -m holdings.crash --update --strict --html` |
| 5.0 零持股同步全市場公開行情籌碼與 6～12 季財報＋多月營收 | `python -X utf8 -m holdings.update --market-only` ＋ `python -X utf8 -m holdings.fundamentals --sync --quarters 6 --months 13` |
| 5.0 Point-in-Time 因子與策略勝率實驗室（斷點續抓＋多期消融回測） | `python -X utf8 -m holdings.factor_lab --sync --quarters 16 --run` |
| 林區 10 組＋其他大師 11 組＋成長股參數 648 組實證（對含息 0050 與正 2，滾動前推；勝出候選進路線 C 紙上帳本） | `python -X utf8 -m holdings.strategy_lab --run` |
| 策略實證第二輪（修正版大師規則、年頻持有、月頻動能與正 2 擇時，事前登記＋StepM／Deflated Sharpe／PBO 多重比較） | `python -X utf8 -m holdings.strategy_lab2 --run` |
| 策略實證第 2.1 輪（月頻改用成交可行性口徑：成交日收盤漲停買不到、跌停賣不掉順延、停損隔日成交；先 `--register` 事前登記並鎖住程式檔雜湊，再 `--run`。2026-11-29 結果：7 組月頻策略扣費後年化有 6 組高於含息 0050、0 組高於正 2，6 項事前登記標準 0 組全過，沒有開路線 C v2 紙上帳本） | `python -X utf8 -m holdings.strategy_lab21 --register` → `python -X utf8 -m holdings.strategy_lab21 --run` |
| 策略實證第 3 輪（槓桿對齊：選股 80%＋台指期多單名目 120%，逐日檢查保證金，與正 2 及合成正 2 比，屬描述性比較；另含 2014 年以前保留期的事前登記與執行器。`--holdout` 會先檢查登記雜湊與資料閘門，資料沒補齊就拒跑、結束碼非 0。2026-11-29 結果（2014-04～2026-10）：6 組選股策略對齊後扣費年化 36.10% 到 41.76%，都高於實際正 2 的 34.14%；但把選股換成 0050 的同一個構造就有 35.71%，選股多出來的只有 +0.39% 到 +6.05%，選股對含息 0050 的超額仍不顯著，沒有新增證據。合成正 2 對實際正 2 年化差 +1.80%、日報酬相關係數 0.9761，分年差距最大到 43.9 個百分點。保留期已登記（雜湊 358ac42969ce4ad5609b4059045a15f6dd25526f3c75ea1b423ca31f5f5d0288），資料閘門目前沒過：日行情只到 2011-10-27、月營收只到 2009-09，而且本機沒有任何週六補行交易日的行情，要先補） | `python -X utf8 -m holdings.strategy_lab3 --run`、`python -X utf8 -m holdings.strategy_lab3 --register-holdout`（只寫一次）、`python -X utf8 -m holdings.strategy_lab3 --gate`、`python -X utf8 -m holdings.strategy_lab3 --holdout` |
| 5.0 建置免持股統一研究工作檯（`private/dashboard/research.html`） | `python -X utf8 -m holdings.workbench` |
| 5.5 美股 10 家關鍵客戶 SEC EDGAR 同步與景氣報告（B1） | `python -X utf8 -m holdings.us_supply_chain --sync` |
| 美股回測資料底座：標普 500／那指 100／費半／道瓊 30 的 PIT 歷史成分股（含被剔除者）、五條含息基準序列、SEC 10-K／10-Q 財報可用日（申報日的下一個交易日），存 `private/data/us_market.db`；價格來源介面目前只有本機 CSV 版 | `python -X utf8 -m holdings.us_universe --sync` / `--status` |
| 5.5 開獎夜 Z-Score 轉折榜／財報深剖／董監質押與法說行事曆（B2） | `python -X utf8 -m holdings.deep_events --sync-gov` / `--radar` / `--deep 2330 --fetch` / `--gov` |
| 5.0 反討好思辨（單股／雙股 PK／蘇格拉底反詰／論點時光機） | `python -X utf8 -m holdings.research_lab debate 3324` / `h2h 3017 3324` / `challenge 3324 --thesis "..."` / `ledger audit` |
| 5.0 細分供應鏈同業 PK 擂台（16 條產業鏈／任意 2～8 檔） | `python -X utf8 -m holdings.peers --query 水冷` / `--codes 3017,3324,3653` / `--list-chains` |
| 5.0 互動式反推 DCF 驅動因子沙盒與兩業務分段（SOTP）估值 | `python -X utf8 -m holdings.valuation --code 3324 --rev-cagr 20 --delta-gm 2.5` |
| 5.0 全市場基本面多策略選股／單股體質檔／Stage B 補抓存貨合約負債 | `python -X utf8 -m holdings.fundamentals --screen three_margins_up` / `--stock 2330` / `--enrich 3324,6187` |
| 4.0 五維全景體制同步與互動工作台（`regime.html`） | `python -X utf8 -m holdings.regime --update --html` |
| 4.0 動態情境策略路由與全市場遺珠診斷（可覆寫 P1～P6） | `python -X utf8 -m holdings.router`（要覆寫劇本時改用 `python -X utf8 -m holdings.router --override P1`） |
| 4.0 台股歷次崩盤 Walk-Forward 參數消融實證回測 | `python -X utf8 -m holdings.backtest` |
| 查詢指定個股歷次崩盤還原明細（免重抓） | `python -X utf8 -m holdings.crash --code 2330,6187 --events all6` |
| 檢視自己持股的歷史崩盤反彈彈性對照 | `python -X utf8 -m holdings.crash --holdings` |
| 重抓一年逐日分點並重算量化關鍵分點（約 1 小時） | `python -X utf8 -m holdings.branch_update --rescan` |
| 6.0 單股或整包組合（含 `private/portfolios_local/*.csv`）全 8 大模組複合編譯、條件式有效前緣與離線互動工作檯 | `python -X utf8 -m holdings.dossier stock 6187` / `python -X utf8 -m holdings.dossier portfolio --cash-target 20` |
| 執行離線單元測試（零外網請求；開發中可用 `--fast`，提交／合併前仍必跑完整版 `run_tests.py`） | `python -X utf8 uanalyze-mcp/run_tests.py`（快層：`python -X utf8 uanalyze-mcp/run_tests.py --fast`） |

---

## 六、專案結構與知識庫

```text
UAnalyze/
├── holdings.example.csv        # 首次建立 private/holdings-YYYY-MM-DD.csv 的持股範本
├── NOW.md                      # 系統存取紅線與離線測試清單
├── pyproject.toml              # Python 依賴與 pytest 設定
├── docs/
│   ├── 方法庫-2026-11-21.md    # M6 核心方法庫（崩盤選股、作弊工具、反推 DCF、存貨循環等 30+ 套方法）
│   ├── industry_handbook.md    # 台股硬體庫存週期與產業手冊
│   └── 持股總表-第一版.md      # 體檢卡 10 項檢查、提醒規則與分點演算法規格書
├── skills/uanalyze-investor/   # AI Agent 研究操作指南（SKILL.md 3.0）
├── uanalyze-mcp/
│   ├── holdings/               # 3.0 核心引擎（SQLite 資料湖、體檢卡、組合 X 光、分點、加密分享）
│   ├── uanalyze_screener.py    # 作弊工具／訂單能見度／ROIC 多因子選股掃描器
│   ├── public_data.py          # 公開資料 HTTP 白名單、節流、快取與 MOPS 財報解析
│   ├── server.js / bridge.py   # MCP 3.0 伺服器
│   └── test_*.py               # 離線單元測試套件
└── private/                    # （gitignore 本機隔離）個人持股 CSV、market.db、儀表板與優分析登入檔
```

---

## 七、安全與合規底線

1. **優分析存取紅線**：`UANALYZE_REMOTE_ENABLED` 預設關閉；不繞過封鎖、不偽裝瀏覽器、不把帳密或 token 寫進程式或 git。
2. **純客觀工具合規**：全系統禁用「強力買進、買進、賣出、停損價、目標價」等個人化推介語彙，僅輸出客觀歷史區間、反推隱含成長、條件檢查與證偽觀察線，投資決策由使用者自行判斷。
3. **本機隱私隔離**：持股明細、資料庫與分享金鑰一律存放於 `private/`（已列入 `.gitignore`）；透過 `holdings.share` 對外匯出的靜態頁會自動剝除本機資訊並採用瀏覽器端 AES-256-GCM 加密。
