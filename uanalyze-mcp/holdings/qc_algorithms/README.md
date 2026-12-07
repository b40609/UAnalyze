# QuantConnect 免費網頁版（$0）無倖存者偏差交叉驗證指南

本目錄提供對應 UAnalyze 美股雙引擎實證（`2026-12-07`）之即貼即跑單檔 QuantConnect Cloud IDE 腳本：[us_dual_engine_pit.py](us_dual_engine_pit.py)。

## 為什麼需要 QuantConnect 免費雲端交叉驗證？
本機免費公開日 K 資料庫對 2005～2026 年 `NDX ∪ SOX` 歷史成分股覆蓋率為 `77.4%`（245/391 檔，缺口 146 檔主要為歷史現金／換股併購與部分破產註銷代號）。QuantConnect 免費雲端日線引擎原生內建 **100% Point-in-Time 全美股歷史資料（完整含所有已下市與併購股票）**，可用零額外月費驗證本機實證數字是否存在殘餘下市倖存偏誤。

## 免費方案資源與口徑對齊說明
- 腳本大小：約 13 KB；月頻調倉 21.9 年預估總委託數約 `2,000 ～ 3,000` 筆（QuantConnect 免費方案之檔案大小與委託筆數上限以官方最新方案條款為準，列為**待驗證**）。
- 無前視與購買力防呆：每月首個交易日開盤前 15 分鐘（`BeforeMarketOpen`）僅取截至前一日已收盤資料選股，以 `MarketOnOpenOrder` 先賣出退出部位釋放購買力，再於開盤後 1 分鐘（`AfterMarketOpen +1m`）對新進部位送出買單，並套用單邊 `10 bps` 固定滑價。
- 除權息還原：採用 `DataNormalizationMode.ADJUSTED`（比例還原），與本機均線與 52 週高低點口徑一致。
- 槓桿融資成本提醒：`MODE = "macro_dual_vol25"` 含 `1.5x` 上限槓桿，QuantConnect 預設未自動扣除本機回測設定之固定 `3.5%` 年化借貸利息，跨平台對照時須將超額槓桿部分之估算融資成本自行扣除。
- 未於雲端實跑聲明：本腳本尚未於 QuantConnect Cloud IDE 遠端執行，需由使用者登入網頁版貼上 `main.py` 後點擊 **Backtest** 實測驗證。

## 三步驟即貼即跑操作
1. 登入 QuantConnect 免費網頁版 Cloud IDE（`https://www.quantconnect.com/terminal/`），新建空白 Python 專案。
2. 將 [us_dual_engine_pit.py](us_dual_engine_pit.py) 完整內容覆蓋貼入 `main.py`。
3. 點擊右上角 **Backtest** 執行；完成後可依序修改檔頭 `MODE` 參數重跑對照：
   - `MODE = "rot_stage2_top10"`（預設）：對應本機 2B-2 個股進攻腿（本機 77.4% PIT 基準：年化 `+18.46%`、Sharpe `0.78`、MDD `-40.44%`）。
   - `MODE = "macro_spy_vol18"`：對應本機 2A-1 宏觀防守腿（本機基準：年化 `+8.46%`、Sharpe `0.80`、MDD `-17.00%`）。
   - `MODE = "macro_dual_vol25"`：對應本機 2A-2 宏觀雙動能腿（本機基準：年化 `+9.14%`、Sharpe `0.56`、MDD `-31.66%`）。
   - `MODE = "blend_50_50"`：雙引擎 50/50 組合（防守腿 50% ＋ 進攻腿 50%）。

## 交叉驗證判讀標準
- 若 `rot_stage2_top10` 在 QuantConnect 100% 含下市股宇宙中，年化報酬與本機 `+18.46%` 差距落在 `±2.5 pp` 內且淨贏基準 `QQQ`、MDD 顯著低於 `QQQ`，即可確認本機 22.6% 註銷代號缺口未造成重大倖存偏差。
- 若年化顯著落後逾 `3 pp` 或回撤明顯惡化，應將差距歸因為下市／併購殘餘偏差並即時下修本機實證預期。

免責聲明：本說明與程式碼僅供量化方法論之跨平台點時資料覆核，不構成任何個別證券或 ETF 之投資建議。
