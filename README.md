# UAnalyze 台股個人研究與持股決策工作檯

一套本機優先（Local-First）的台股研究與持股決策系統：整合 **TWSE／TPEx／MOPS／集保／公開券商分點** 與 **本機優分析法人共識**，提供專家級個股體檢卡、6 構面四桶組合診斷、跨持股共振 X 光（有效獨立押注數 ENB）、純前端反事實調倉沙盒、以及零明文上雲的 AES-256-GCM 加密分享靜態站。

---

## 專案結構

```text
UAnalyze/
├── NOW.md                      # 紅線與離線測試清單
├── pyproject.toml              # Python 依賴與 pytest 設定
├── docs/                       # 系統框架、40 套方法庫、呈現與新一代組合架構文件
├── skills/uanalyze-investor/   # AI Agent 操作指南（SKILL.md 3.0）
├── uanalyze-mcp/
│   ├── holdings/               # 核心引擎（盤後更新、SQLite、體檢卡、組合診斷、分點、加密分享、通知）
│   │   ├── update.py           # 公開行情／籌碼／月營收／全市場集保／PE 歷史／季財報更新
│   │   ├── ua_sync.py          # 優分析法人共識低頻瀏覽器同步（需個人手動登入一次）
│   │   ├── branch_update.py    # 權證小哥量化關鍵分點＋隔日沖自動識別
│   │   ├── card.py             # M1 單一專家底層 × 三版本體檢卡（白話／標準／專業）
│   │   ├── portfolio_review.py # M2 6 構面診斷、四桶分流、共振 X 光（ENB）與反事實沙盒
│   │   ├── build.py            # 產生本機互動儀表板（private/dashboard/）
│   │   ├── dashboard.html      # 單頁互動儀表板模板（含離線 SVG 備援與三版本切換）
│   │   ├── share.py            # 瀏覽器端 AES-256-GCM 加密靜態站發佈管線
│   │   ├── notify.py           # Telegram 盤後例外推播（僅讀環境變數，未設則略過）
│   │   └── run_daily.ps1       # Windows 工作排程器 18:30 執行腳本
│   ├── public_data.py          # 公開資料 HTTP 白名單、節流、快取與 MOPS 財報解析
│   ├── public_client.py        # 公開資料層統一 Client（預設啟用）
│   ├── server.js / bridge.py   # MCP 伺服器（3.0，已接軌 holdings/ 新核心）
│   └── test_*.py               # 離線單元測試套件
└── private/                    # （gitignore）個人持股 CSV、SQLite market.db、本機儀表板與設定
```

---

## 常用指令（於 `uanalyze-mcp/` 內執行）

| 用途 | 指令 |
|---|---|
| 盤後更新公開資料＋優分析共識＋分點並重建總表 | `python -X utf8 -m holdings.build --update` |
| 不連網直接重組本機儀表板（Ryan／VIP／王董） | `python -X utf8 -m holdings.build` |
| 查詢任意個股三版本體檢卡 | `python -X utf8 -m holdings.card 2330 --fetch --mode all` |
| 匯出加密靜態站與乾淨單檔（不推送） | `python -X utf8 -m holdings.share --export` |
| 推送加密靜態站到設定的 GitHub Pages repo | `python -X utf8 -m holdings.share --publish` |
| 離線預覽 Telegram 例外推播內容 | `python -X utf8 -m holdings.notify --dry-run` |
| 執行全套離線測試 | `python -X utf8 -m pytest` 或 `python -X utf8 test_holdings.py` |

---

## 安全與合規底線

1. **優分析存取紅線**：`UANALYZE_REMOTE_ENABLED` 預設關閉；不繞過封鎖、不偽裝瀏覽器、不把帳密或 token 寫進程式或 git。
2. **純客觀工具合規**：全系統禁用「強力買進、買進、賣出、停損價、目標價」等推介語彙，只輸出客觀歷史區間、反推隱含成長、條件檢查與證偽觀察線。
3. **本機隱私隔離**：持股明細、資料庫與分享金鑰一律存放於 `private/`（已列入 `.gitignore`）；對外發佈的靜態頁僅包含瀏覽器端 AES-256-GCM 密文。
