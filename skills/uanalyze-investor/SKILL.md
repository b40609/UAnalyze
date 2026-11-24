---
name: uanalyze-investor
description: 使用 UAnalyze 本機資料湖（TWSE/TPEx/MOPS/集保/量化分點＋優分析本機共識）執行台股專家級個股體檢、多層次估值足球場、組合 6 構面診斷、跨持股共振 X 光與全市場公開篩選。
---

# UAnalyze 台股買方研究操作指南（uanalyze-investor 3.0）

當使用者詢問任何台股個股體檢、估值、籌碼分點、持股健檢或全市場條件篩選時，優先呼叫新版 `holdings/` 底層對應的 `uanalyze-mcp` 工具，並嚴格遵守下方紅線與決策 SOP。

---

## 核心紅線（不可違反）

1. **合規底線（台灣投顧法）**：全面禁用「強力買進、買進、賣出、停損價、目標價」等個人化推介用語；一律改用**估值區間、條件通過數、反推 DCF 隱含成長、不確定性等級與證偽條件（Kill Switch）**呈現，並附標準免責聲明。
2. **嚴禁 LaTeX 數學語法**：所有數值、增減幅與公式一律使用純文字（例如 `>= 15%`、`±20%`、`本益比 21.5 倍`、`WACC = 10%`）。
3. **資料誠實與來源可溯**：所有數字必須由工具從本機 `market.db` 或官方公開端點讀出並附期別與來源；缺法人預估或公開未揭露欄位一律標示「無資料／未揭露」，嚴禁手填或捏造。
4. **優分析存取安全**：對 `*.uanalyze.com.tw` 的程式化 API 存取預設關閉（`UANALYZE_REMOTE_ENABLED` 未開）；絕不繞過封鎖、不偽裝瀏覽器、不印出任何 token 或 `.env` 內容。

---

## 推薦工具調用 SOP（優先使用新版 3.0 工具）

### 1. 個股體檢與估值（回答「XX 股能看嗎／現在貴不貴」）
- 優先呼叫 `uanalyze_stock_card(stock_code, mode="standard")`（可依讀者切換 `plain` 白話重點 / `standard` 標準散戶 / `pro` 專業操盤）。
- 若需同步查盤中現價，輔以 `uanalyze_get_realtime_quote(stock_code)`。
- 涵蓋：林區六類分類、10 項檢查打勾、反推 DCF × 四條基準線（法人預估 / 過去 3 年 / 累計營收 / 同業中位）、多尺度估值足球場、不確定性等級、5 季存貨循環與自由現金流、5×5 WACC 敏感度矩陣與證偽條件。
- **注意**：無近期法人預估（超過 183 天或無預估）時不做高低估評級，改以反推 DCF 對照其餘三條客觀基準線並標示高不確定性。

### 2. 持股組合健檢與調倉評估
- 呼叫 `uanalyze_portfolio_review(portfolio="default")`（或指定 `private/portfolios/` 內的其他組合名稱）。
- 涵蓋：組合一句總評、6 構面健康度、四桶分流（含 `watch` 桶急迫度子分級）、**跨持股共振 X 光（有效獨立押注數 ENB 與下跌日同跌率）**、同業公開標竿對照與 30 天 If-Then 追蹤線。

### 3. 主力分點與籌碼結構
- 呼叫 `uanalyze_key_branches(stock_code)` 取得近一年量化關鍵分點（買賣均價、價差、20 日擇時、隔日沖標註）與 1 日／20 日籌碼集中度。

### 4. 全市場快速條件篩選與崩盤選股（M3）
- 呼叫 `uanalyze_market_screen(industry, min_cum_yoy, max_pe, min_yield, min_foreign_20d)` 直接於本機 `market.db` 毫秒級篩選全市場上市櫃標的（零外網請求）。
- 呼叫 `uanalyze_crash_screen(events="classic4", strict=True)`（或指定 `stock_codes="2330,6187"`）執行全市場崩盤漲跌統計排序、大盤三分回檔進度（-9% / -18% / -27%）與林區三條件檢驗。
- 進階同業毛利／週轉率四象限比較可搭配 `uanalyze_peer_matrix(stock_code)`；原物料成本敏感度可搭配 `uanalyze_get_commodity_trends` 與 `uanalyze_calculate_margin_sensitivity`。
