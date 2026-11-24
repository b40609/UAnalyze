# 專論 04｜優分析 40 套方法觸發條件、交叉驗證與反例速查索引

本表濃縮自專案一手 [方法庫-2026-11-21.md](../../../docs/%E6%96%B9%E6%B3%95%E5%BA%AB-2026-11-21.md)（1,233 行，整合 48 篇教學文章、3 份培訓講義與 20 支完整課程影片），依四大目標情境（G1～G4）歸類，供 Agent 精準對映至對應工具與交叉檢驗條件。

---

## 一、G1 崩盤選股與逆向錯殺（對應 P1 / P2 劇本）

| 方法節次 | 方法名稱 | 核心觸發條件與門檻 | 交叉驗證與必防反例 | 對應工具 |
|---|---|---|---|---|
| 第 1 節 | 崩盤反彈選股（崩盤漲跌統計） | 科技上游族群 ＋ 本次跌幅深於大盤 ＋ 歷次崩盤 >= 75%（4 次中 3 次）大漲 ＋ 按 1Y 均漲排序 | 必防「單次極端暴漲扭曲」（`single_spike_skew`）與 `< 20 元` 衰退殭屍股 | `uanalyze_crash_screen`, `uanalyze_regime_backtest` |
| 第 2 節 | 崩盤資金分配與換股心法 | 大盤自高點每跌 9% 分三等分（-9% / -18% / -27%） | 急跌時「汰抗跌高估平庸股 → 換跌深高彈性上游好股」，避免滿倉單押 | `uanalyze_market_regime`, `uanalyze_portfolio_review` |
| 第 4 節 | 作弊工具選股法 | 存銷比見頂反轉向下（降幅 >= 5% 且低於去年同季）＋ 庫存健康 ＋ 未來季營收谷底向上 | 必檢「法人預估日期 <= 6 個月」（超過 183 天易成過期假便宜陷阱） | `uanalyze_screener(strategy="cheat_tool")` |
| 第 5、6 節 | 訂單能見度與合約負債五點觀察 | 存貨季增 >= 0%（嚴格 >= 20%）且短期存銷比向下；合約負債÷季營收連續上升 | 區分「真備貨」vs「滯銷（存貨增＋存銷比升）」；設備股單季大量驗收認列會暫時降低合約負債 | `uanalyze_screener(strategy="order_visibility")`, `uanalyze_get_contract_liabilities` |
| 第 7、8 節 | ROIC 護城河與好產業評估 | ROIC 提升且短期營收向上；同業主要玩家整體 ROIC >= 15% 認證為好產業 | 高 ROIC 須核對是否來自短暫缺貨漲價（循環股高峰 ROIC 也會極高） | `uanalyze_screener(strategy="roic_growth")`, `uanalyze_peer_matrix` |
| 第 16 節 | 存貨循環六階段模型 | 階段 1 補貨／階段 2 擴張（順勢）或階段 5 快速去化 → 階段 6 見底（左側） | 避開階段 3（存貨大增＋存銷比同步走升＝庫存堆積警戒） | `uanalyze_stock_card` (`fin.cycle`) |
| 第 19、20 節 | 反推 DCF 與正推 DCF | WACC 10%、永續 2%、g2 2%～5%；隱含成長 <= 5% 且法人 >= 20% 偏低估；隱含 >= 20% 且營收年減警戒 | 必看終值比重、ΔWACC 彈性與同業 Base-Rate；無法人預估不做高低估買賣判定 | `uanalyze_causal_dcf`, `uanalyze_calculate_dcf` |

---

## 二、G2 持股健檢、分類與評價紀律（對應全體制日常與 P6 過熱防禦）

| 方法節次 | 方法名稱 | 核心檢驗規則 | 必防反例與陷阱 | 對應工具 |
|---|---|---|---|---|
| 第 17 節 | 彼得林區六類分類 | 快速成長（>= 20%）、穩健成長（10～20%）、緩慢成長（< 10%，< 5% 放棄成長股觀點）、景氣循環、轉機、資產股（PB < 1） | 循環股谷底回升時單年成長率極高，不可誤歸為快速成長股 | `uanalyze_stock_card` |
| 第 21、22、23 節 | PER 河流圖 / PEG / PBR | 非循環股避開近 5 年 PE 第 80 百分位以上；快速成長股 PEG <= 0.8 偏低、> 1.2 偏高；循環／資產股看近 5 年 PB 下緣 | 循環股 PE 反看（低 PE 是高峰）；規格升級股 Re-rating 勿僵化套用舊 PE | `uanalyze_stock_card` (`football`, `pe_pos`, `pb_pos`) |
| 第 28 節 | 業外損益與本業 EPS 純度 | 業外佔 EPS 超過 20% 亮警訊，估值改以本業 EPS 重算 | 處分廠房或匯兌暴利造就的表面超低 PE | `uanalyze_stock_card` (`core_check`) |
| 第 29、30 節 | 法人下修警訊與賣出時機 | 累計營收連續 2 個月落後預估路徑預警下修；營收高檔但存銷比由極低點翻升、隱含成長 > 30% 亮警戒 | 等到財報開出來才動作通常已跌一段，月營收進度是領先指標 | `uanalyze_portfolio_review`, `uanalyze_stock_card` (`kill_switches`) |
| 第 34～38 節 | 杜邦三因子 / ROA / 週轉率 / 費用飛輪 / EBITDA | ROE 拆成淨利率×總資產週轉率×權益乘數；營業費用率隨營收擴大稀釋＝飛輪爆發 | 排除靠高負債槓桿撐起的高 ROE；台積電高定價權不需用 EBITDA 美化 | `uanalyze_peer_matrix`, `uanalyze_stock_card` |
| M2 檢查表 | 10 項持股健檢與共振 X 光 | 單一持股 <= 30%、單一產業 <= 50%、跨持股有效獨立押注數 ENB 檢視 | 買了 6 檔不同代號卻全押同一個 AI 敘事（假分散、急殺同跌） | `uanalyze_portfolio_review` |

---

## 三、G3 產業循環、資本支出與跨市場傳導（對應 P5 / P6）

| 方法節次 | 方法名稱 | 核心判讀規則 | 對應工具 |
|---|---|---|---|
| 第 14、18 節 | 搜尋雷達與美股財報季連動 | 追蹤美股龍頭客戶（CSP / 品牌廠）存銷比下降與 CAPEX 上修，定位台灣高營收佔比核心供應鏈 | `uanalyze_analyze_transcript`, `uanalyze_market_regime` |
| 第 24、33 節 | 存銷比常態區間與週轉天數 | 近 5 年存銷比 ±1 標準差判別供需；週轉天數用於標準品製造（長交期設備股不適用！） | `uanalyze_peer_matrix`, `uanalyze_stock_card` |
| 第 25、26 節 | 資本支出循環與四步驟判谷底 | 3～5 年 CAPEX 循環（領先指標）× 1～2 年存貨循環交錯風險：最怕新產能剛開出撞上庫存去化期 | `uanalyze_stock_card` (`capex_to_rev`), `uanalyze_get_commodity_trends` |
| 第 27、39、40 節 | 龍頭 vs 二線與質化飽和檢驗 | 龍頭抗跌護城河 vs 二線高彈性；用門市人口飽和（每 4 萬人 1 店）與技術世代轉換滲透率驗證 TAM 上限 | `uanalyze_peer_matrix`, `uanalyze_analyze_transcript` |

---

## 四、G4 月營收與季報事件驅動（對應 P3 / P4 劇本）

| 方法節次 | 方法名稱 | 核心條件與應用窗口 | 對應工具 |
|---|---|---|---|
| 第 3、10、12 節 | 營收快報五條件與永新-KY 突破法 | 每月 1～10 號：單月與累計雙年增、創歷史新高、單月年增 > 20%、搭配反推 DCF 確認尚未過度定價 | `uanalyze_strategy_router(override_playbook="P3")`, `uanalyze_market_screen` |
| 第 11 節 | 全台股月營收市場訊號統計 | 檢視全市場正成長／超預期家數佔比與各產業廣度（判斷族群性還是單兵作戰） | `uanalyze_market_regime`（維度 5 產業矩陣） |
| 第 13、15、31 節 | 財報搶先看、事件行事曆與淡旺季判斷 | 四大季報窗檢核毛利率／營益率雙擴張（排除業外）；搭配月營收淡旺季常模與法說日程追蹤 | `uanalyze_strategy_router(override_playbook="P4")`, `uanalyze_stock_card` |
