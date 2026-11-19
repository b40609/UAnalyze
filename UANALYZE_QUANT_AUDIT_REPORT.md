# UAnalyze 金融量化與估值邏輯深度審計報告 (Wall Street Model Risk Audit)

> **審計單位**：量化風險管理與模型驗證部 (Model Risk Management / Quant Auditor)  
> **受審對象**：UAnalyze 核心金融量化、估值與財務模型代碼庫  
> **審計範疇**：`uanalyze_client.py`、`uanalyze_commodity_tracker.py`、`uanalyze_peer_analyzer.py`、`uanalyze_screener.py`  
> **審計標準**：巴塞爾協議模型風險管理 (SR 11-7)、CFA Institute 買方估值與資產定價準則、國際財務報導準則 (IFRS)  

---

## 執行摘要 (Executive Summary)

本審計以買方對沖基金最嚴苛的數學精確度與資本定價標準，全面檢視 UAnalyze 目前運行的估值引擎、原物料敏感度傳導、法人修正斜率與存貨動力學模型。

本次審查共識別出 **10 項重大缺陷與潛在風險**：
- **[P0 致命計算缺陷] 4 項**：直接導致合理股價嚴重扭曲、數值解偽收斂與交易信號誤判。
- **[P1 潛在量化風險] 4 項**：在極端市場環境下會失真、時序錯配或忽略重要會計機制的邊界風險。
- **[P2 精度與模型優化建議] 2 項**：可大幅提升買方機構信服力與多因子防禦力的工程優化方案。

---

## 審計發現與缺陷清單 (Audit Findings)

---

### 一、 [P0 致命計算缺陷] DCF 模型混淆企業價值 (EV) 與股權價值，未扣除淨負債 (Net Debt)

- **缺陷代碼位置**：[`uanalyze_client.py:327-370`](file:///C:/Users/user/Desktop/UAnalyze/uanalyze-mcp/uanalyze_client.py#L327-L370), [`uanalyze_client.py:395-400`](file:///C:/Users/user/Desktop/UAnalyze/uanalyze-mcp/uanalyze_client.py#L395-L400)
- **問題分析與錯誤推導**：
  在 `calculate_advanced_dcf` 函數中，現金流現值加總計算如下：
  ```python
  total_pv = sum(pv_1_5) + sum(pv_6_10) + pv_terminal
  return {
      "fair_value": round(total_pv, 2),
      ...
  }
  ```
  隨後在第 396 行與第 420 行，直接將 `fair_value` 拿來與每股市價 `current_price` 比較以計算潛在漲跌幅：
  `upside = round(((fv - current_price) / current_price) * 100, 2)`。
  
  **量化與會計錯誤推導**：
  當使用者傳入 `is_fcf=True`（每股自由現金流，通常對應公司自由現金流 FCFF），折現率傳入 WACC 時，折現所得之現值總和 `total_pv` 在金融學上是 **企業價值 (Enterprise Value, EV)**，代表全體出資人（股東與債權人）共同擁有的資產價值。
  若要導出屬於普通股股東的每股合理價值 (Equity Value Per Share)，必須依據標準過橋公式調整資產負債表：
  `股權價值 (Equity Value) = 企業價值 (EV) + 現金與約當現金 (Cash) - 總有息負債 (Total Debt) - 少數股東權益 (Minority Interest)`
  即：`Equity Value = EV - 淨負債 (Net Debt) - 少數股東權益`。
  
  直接將未扣除淨負債的 EV 當作每股合理股價，對於高資本支出與高負債的重資產企業（如晶圓代工、載板廠、海運航運、面板業），會**極度嚴重高估每股合理股價**；反之，對於零負債且帳上握有大筆超額現金的輕資產公司，未加回淨現金則會**嚴重低估其股權價值**。
  
  此外，若傳入的 `base_param` 是「本業核心 EPS」（屬於股東權益之盈餘），折現率卻採用 WACC（加權平均資金成本），此舉直接違反了資本資產定價理論 (CAPM)。以全體資產成本 WACC 去折現純股權收益，產生了理論上的結構錯配。

- **正確修正算式與代碼重構**：
  ```python
  # 1. 若輸入為 FCFF (is_fcf=True):
  # 需額外傳入: cash_and_investments, total_interest_bearing_debt, shares_outstanding
  enterprise_value = total_pv * shares_outstanding  # 若 base 為每股 FCFF
  net_debt = total_interest_bearing_debt - cash_and_investments
  equity_value = enterprise_value - net_debt - minority_interest
  fair_value_per_share = equity_value / shares_outstanding
  
  # 2. 若輸入為 EPS / FCFE:
  # 折現率必須強制切換為權益成本 (Cost of Equity, Ke)，而非 WACC:
  # Ke = Risk_Free_Rate + Beta * Equity_Risk_Premium
  # 此時 total_pv 方能直接代表每股股權公允價值。
  ```

---

### 二、 [P0 致命計算缺陷] 終值公式分母防禦邏輯觸發奇異點爆炸 (Singularity Explosion)

- **缺陷代碼位置**：[`uanalyze_client.py:346-348`](file:///C:/Users/user/Desktop/UAnalyze/uanalyze-mcp/uanalyze_client.py#L346-L348), [`uanalyze_client.py:360-362`](file:///C:/Users/user/Desktop/UAnalyze/uanalyze-mcp/uanalyze_client.py#L360-L362)
- **問題分析與錯誤推導**：
  代碼中對於折現率 `r` 小於等於永續成長率 `g_term` 的防禦邏輯如下：
  ```python
  if r <= g_term:
      r = g_term + 0.005
  ...
  terminal_val = (future_cf * (1 + g_term)) / (r - g_term)
  pv_terminal = terminal_val / ((1 + r) ** 10)
  ```
  **量化與數學悖論推導**：
  當使用者在二維敏感度矩陣中測試較低折現率，或是高通膨終值假設導致 `r <= g_term` 時，模型粗暴地將分母截斷為固定的 `0.005` (0.5%)。
  此時 Gordon 終值為：
  `terminal_val = (future_cf * (1 + g_term)) / 0.005 = 200 * (future_cf * (1 + g_term))`
  終值被瞬間放大超過 200 倍！
  在敏感度矩陣中，終值佔比 `pv_terminal / total_pv` 會飆升至 95%~98% 以上，合理股價直接估出天文數字（例如數萬元/股），產生數值計算上的嚴重「奇異點爆炸」。

- **正確修正算式**：
  依據經濟學無套利與資本收斂條件，企業的長期永續成長率 `g_term` 絕不可大於等於長期無風險利率或名目 GDP 成長率（實務上台股設定為 1.5% 到 2.5%）。模型應嚴格設置經濟合理邊界，若條件不符應直接拋出警告，或改採市場退場倍數法 (Exit Multiple Method)：
  ```python
  spread = r - g_term
  if spread < 0.02:
      # 當折現率與終值成長率利差小於 2% 時，Gordon 成長模型在數學上高度不穩定
      # 機構標準做法：自動切換為退場倍數法 (Exit Multiple Method)
      # 終值 = 第 10 年正規化 EBITDA (或 NOPAT) * 產業基準 EV/EBITDA 倍數
      terminal_val = future_cf * exit_multiple_benchmark
  else:
      terminal_val = (future_cf * (1 + g_term)) / spread
  ```

---

### 三、 [P0 致命計算缺陷] Reverse DCF 二分搜尋邊界僵化，無法收斂時輸出虛假數值偽解

- **缺陷代碼位置**：[`uanalyze_client.py:405-418`](file:///C:/Users/user/Desktop/UAnalyze/uanalyze-mcp/uanalyze_client.py#L405-L418)
- **問題分析與錯誤推導**：
  Reverse DCF 逆推當前股價所隱含的未來 5 年複合年成長率 (Implied g1) 的代碼如下：
  ```python
  low, high = -50.0, 150.0
  for _ in range(50):
      mid = (low + high) / 2.0
      res_mid = _calc_single(base_param, mid, growth_6_10, discount_rate, terminal_growth)
      if abs(res_mid["fair_value"] - current_price) < 0.05:
          implied_g1 = round(mid, 2)
          break
      elif res_mid["fair_value"] < current_price:
          low = mid
      else:
          high = mid
  if implied_g1 is None:
      implied_g1 = round(mid, 2)
  ```
  **量化與演算法漏洞**：
  1. **邊界溢出與假收斂**：若市場處於狂熱牛市、AI 概念飆股、或標的基期現金流極低但具有極高期望時，當前市價所隱含的 5 年成長率常超過 150%；反之，重度衰退股隱含衰退常劣於 -50%。當真實隱含值大於 150% 時，二分搜尋法每次皆落入 `low = mid`，50 次循環結束後 `mid` 逼近 150.0。此時 `abs(fair_value - current_price)` 誤差可能高達數百元，但代碼在第 416 行卻強制執行 `implied_g1 = round(mid, 2)`，直接對外輸出 `implied_g1 = 150.0%` 的虛假偽解！
  2. **偽買進評級誤導交易**：隨後在第 424 行評級邏輯：
     `elif upside_pct >= 35 and (implied_g1 is not None and implied_g1 < growth_1_5 - 5): rating = "強力買進 (Strong Buy)..."`
     將偽解帶入決策樹，造成交易風控全面失靈。
  3. **負現金流直接放棄**：當 `base_param <= 0`（景氣循環低谷股、轉虧為盈轉機股），系統直接略過不計算，缺乏買方必備的「週期正規化盈餘 (Normalized Mid-Cycle Earnings)」補救機制。

- **正確修正算式**：
  必須採用動態擴展邊界 (Exponential Expansion) 搭配割線法 (Secant Method) 或 Brent's Method，並在未收斂時明確拋出未收斂狀態碼：
  ```python
  def solve_implied_growth(base_param, current_price, ...):
      if base_param <= 0:
          return None, "基期現金流為負，Reverse DCF 需先進行週期正規化調整"
      
      # 1. 動態尋界 (Bracketing)
      low, high = -80.0, 100.0
      while _calc_single(base_param, high, ...)["fair_value"] < current_price and high < 2000.0:
          high *= 2.0
      while _calc_single(base_param, low, ...)["fair_value"] > current_price and low > -99.0:
          low = (low - 100.0) / 2.0
      
      # 2. 嚴格收斂檢驗
      # 若 high 已達上限依然無法達到 current_price，標註「市價隱含非理性泡沫或遠期未折現選擇權」
      # 終止條件必須檢驗殘差 abs(fair_value - current_price) / current_price < 0.001
  ```

---

### 四、 [P0 致命計算缺陷] 存銷比見頂反轉判定缺乏統計顯著性門檻，且受淡旺季季節性嚴重污染

- **缺陷代碼位置**：[`uanalyze_screener.py:164-171`](file:///C:/Users/user/Desktop/UAnalyze/uanalyze-mcp/uanalyze_screener.py#L164-L171)
- **問題分析與錯誤推導**：
  代碼中判定「存銷比見頂反轉確立」的算法如下：
  ```python
  if len(inv_to_sales) >= 3:
      prior2_ratio = inv_to_sales[-3][1]
      if prev_inv_ratio >= (prior2_ratio or 0) and latest_inv_ratio < prev_inv_ratio:
          is_peaked_and_reversing = True
  elif latest_inv_ratio < prev_inv_ratio:
      is_peaked_and_reversing = True
  ```
  **量化統計失真推導**：
  1. **噪聲偽反轉 (Micro-noise Trigger)**：若存銷比前期為 `1.200`，前前期為 `1.199`，最新一期為 `1.198`（僅僅下降了 0.002），代碼立刻將其標記為 `is_peaked_and_reversing = True`，並在第 359 行直接給予最高評級「**黃金左側買點 (作弊觸發)**」！這在量化統計中屬於嚴重的 Type I Error（偽陽性），隨機的會計四捨五入誤差即可觸發重倉買入信號。
  2. **淡旺季季節性假訊號 (Seasonality Look-ahead Distortion)**：台灣電子零組件與半導體供應鏈具有顯著的季節性循環（如 Q1 淡季、Q3 旺季）。Q3 旺季時，因季營收暴增（分母擴大），存銷比常態性自然大幅下滑；到了 Q4/Q1 營收回落，存銷比又會再度飆高。使用單純的季對季 (QoQ) 比對，會導致每逢第三季財報公佈時，全市場大批個股被錯誤判定為「存銷比見頂反轉」，實質上只是營收旺季的假象！

- **正確修正算式**：
  必須引入 **同期年增率差分 (YoY Delta)** 與 **統計顯著性雙重檢驗 (Z-Score Threshold)**：
  ```python
  # 1. 消除季節性：使用 YoY 存銷比變動
  # Inv_to_Sales_YoY_Delta = Inv_to_Sales_t - Inv_to_Sales_{t-4}
  # 2. 顯著性檢驗：下修幅度必須超過歷史滾動波動度 (至少 0.5 個標準差且絕對值 > 5%)
  is_statistically_significant = (prev_inv_ratio - latest_inv_ratio) / prev_inv_ratio >= 0.05
  # 3. 拐點確立條件：
  is_peaked_and_reversing = (
      prev_inv_ratio > prior2_ratio and 
      is_statistically_significant and 
      (latest_inv_ratio_yoy_delta < 0)
  )
  ```

---

### 五、 [P1 潛在量化風險] 原物料毛利率敏感度模型之「轉嫁率」定義混淆與非對稱性缺失

- **缺陷代碼位置**：[`uanalyze_commodity_tracker.py:491-502`](file:///C:/Users/user/Desktop/UAnalyze/uanalyze-mcp/uanalyze_commodity_tracker.py#L491-L502), [`uanalyze_commodity_tracker.py:550-558`](file:///C:/Users/user/Desktop/UAnalyze/uanalyze-mcp/uanalyze_commodity_tracker.py#L550-L558)
- **問題分析**：
  敏感度模型計算單點衝擊如下：
  ```python
  delta_cost = comm_cost_0 * (p_chg_pct / 100.0)
  cogs_1 = cogs_0 + delta_cost
  delta_rev = delta_cost * pt_rate
  rev_1 = rev_0 + delta_rev
  margin_1 = (rev_1 - cogs_1) / rev_1 if rev_1 > 0 else 0.0
  ```
  **會計與量化邏輯漏洞**：
  1. **轉嫁率 100% 時毛利率依然下滑的稀釋悖論**：
     當 `pt_rate = 1.0`（代表成本每增加 1 元，向客戶調漲 1 元，即 Dollar-for-Dollar Pass-Through）：
     `新毛利額 = rev_1 - cogs_1 = (rev_0 + delta_cost) - (cogs_0 + delta_cost) = rev_0 - cogs_0 = 原始毛利額`
     毛利「金額」100% 受到保全。
     但「毛利**率** (Gross Margin %)」為：`原始毛利額 / (rev_0 + delta_cost)`。
     因分母營收被原料成本推升膨脹，**毛利率必然遭到稀釋下滑**！
     在二維敏感度矩陣中，當使用者選取「轉嫁率 100%」且原料上漲 20% 時，表格依舊顯示毛利率下降數十至上百個 bps。在未明確標註「此處轉嫁為金額轉嫁而非利潤率維持型轉嫁」的情況下，容易引發買方經理人與分析師對模型計算正確性的嚴重質疑。
  2. **忽略存貨滯後週期 (Inventory Lag)**：
     原物料期貨現價的波動，並不會立即反映在當季財報的銷貨成本中。製造業帳上普遍有 60 到 120 天的存貨 (DOIH) 與避險合約。直接拿即期 30 天/90 天斜率代入當季損益表，產生嚴重的「時序錯配」。
  3. **非對稱轉嫁效應 (Asymmetric Pass-Through)**：
     產業中原料「上漲轉嫁慢、下跌降價慢 (Rockets and Feathers Effect)」。代碼使用線性對稱乘數，在原物料暴跌時假設公司立即降價，低估了廠商享受利差擴張 (Spread Expansion) 的超額獲利期。

- **正確修正建議**：
  提供兩種轉嫁模式切換，並在報表中清楚備註：
  - 模式 A（成本金額轉嫁）：`delta_rev = delta_cost * pt_rate`（毛利額守恆，毛利率稀釋）。
  - 模式 B（毛利率鎖定轉嫁）：`delta_rev = (delta_cost * pt_rate) / (1 - margin_0)`（毛利率維持不變）。
  同時在傳導公式中加入存貨週轉天數的時間折算因子：`Effective_Price_Change = Spot_Change * exp(-DOIH / 90)`。

---

### 六、 [P1 潛在量化風險] 法人共識修正斜率樣本集合污染與離群值缺乏防禦

- **缺陷代碼位置**：[`uanalyze_client.py:91-107`](file:///C:/Users/user/Desktop/UAnalyze/uanalyze-mcp/uanalyze_client.py#L91-L107), [`uanalyze_client.py:128-134`](file:///C:/Users/user/Desktop/UAnalyze/uanalyze-mcp/uanalyze_client.py#L128-L134)
- **問題分析**：
  代碼在計算 30 天 vs 90 天共識斜率時：
  ```python
  if d >= thirty_days_ago:
      recent_30d_2026.append(val)
  elif d >= ninety_days_ago:
      prior_90d_2026.append(val)
  ...
  recent_avg = sum(recent_30d_2026) / len(recent_30d_2026) if recent_30d_2026 else avg_2026
  prior_avg = sum(prior_90d_2026) / len(prior_90d_2026) if prior_90d_2026 else avg_2026
  ```
  **量化統計漏洞**：
  1. **樣本污染與時間窗混淆**：`prior_90d_2026` 收集的是「31 至 90 天前」的預估，而非「90 天前的全體共識基準」。
  2. **Fallback 互污染**：若某公司在 31~90 天內無任何報告，`prior_avg` 被 fallback 賦值為 `avg_2026`（全歷史所有報告平均）。然而 `avg_2026` 本身就包含了近 30 天的新報告！導致分子與分母相互混淆。
  3. **缺乏樣本數門檻 (Sample Size Guardrail)**：當覆蓋券商小於 3 家時，算術平均極易受單一分析師的極端離群值拉偏，計算出來的百分比斜率不具備統計信賴度。

- **正確修正算式**：
  必須採用時間戳滾動快照，並引入穩健統計中位數 (Median) 與有效樣本數檢查：
  ```python
  # 嚴格按歷史時點構建當時有效共識矩陣 (剔除超過 180 天之 Stale Report)
  consensus_today = median([r.eps for r in reports if 0 <= (now - r.date).days <= 90])
  consensus_prior = median([r.eps for r in reports if 60 <= (now - r.date).days <= 150])
  if len(active_brokers) < 3:
      revision_slope = None  # 標註樣本不足，不輸出易誤導之斜率
  else:
      revision_slope = ((consensus_today - consensus_prior) / abs(consensus_prior)) * 100
  ```

---

### 七、 [P1 潛在量化風險] 現金流折現採用年底慣例 (End-of-Year Convention)，系統性低估資產現值 4.8%

- **缺陷代碼位置**：[`uanalyze_client.py:353`](file:///C:/Users/user/Desktop/UAnalyze/uanalyze-mcp/uanalyze_client.py#L353), [`uanalyze_client.py:358`](file:///C:/Users/user/Desktop/UAnalyze/uanalyze-mcp/uanalyze_client.py#L358)
- **問題分析**：
  現金流折現分母採用 `(1 + r) ** y`。這隱含了「現金流是在每年最後一天 12/31 一筆入帳」的不真實假設。
  在買方資產定價與 LBO 估值實務中，營業現金流是整年度平滑持續流入的。
  年底折現相較於標準的**年中折現慣例 (Mid-Year Discounting Convention, `(1 + r) ** (y - 0.5)`)**，相當於將所有現金流延後了整整 6 個月折現。
  在折現率 `r = 10%` 下，其折現因子偏差為：
  `(1 + 0.10)^0.5 - 1 = 4.88%`
  這會導致預測期內每筆現金流的現值被**系統性保守低估約 4.8% 到 5.0%**。

- **正確修正算式**：
  預測期各年折現次方應改為年中慣例：
  `pv_1_5.append(future_cf / ((1 + r) ** (y - 0.5)))`
  `pv_6_10.append(future_cf / ((1 + r) ** (y - 0.5)))`

---

### 八、 [P1 潛在量化風險] 靜態寫死 (Hardcoded) 的 Mock/Fallback 數據污染同儕橫斷面分析

- **缺陷代碼位置**：[`uanalyze_client.py:596-607`](file:///C:/Users/user/Desktop/UAnalyze/uanalyze-mcp/uanalyze_client.py#L596-L607), [`uanalyze_client.py:645-671`](file:///C:/Users/user/Desktop/UAnalyze/uanalyze-mcp/uanalyze_client.py#L645-L671), [`uanalyze_peer_analyzer.py:180-185`](file:///C:/Users/user/Desktop/UAnalyze/uanalyze-mcp/uanalyze_peer_analyzer.py#L180-L185)
- **問題分析**：
  在 `get_peer_group_metrics` 與 `track_inventory_breakdown_slopes` 中，代碼大量寫死了特定個股（如 2467, 6187, 3017, 3324 等）的歷史存貨、毛利率與本益比。
  一旦真實 API 資料庫網路異常或該標的財報更新至新季度，靜態資料庫會覆蓋真實即時數據，導致族群中位數計算混入過期/假數據，產生資料污染與倖存者偏差。

- **正確修正建議**：
  移除生產環境中的 Hardcoded Map，改採統一快取持久層 (Cache Persistence Layer) 與精確的過期時間戳校驗；若 API 確實無資料，應回傳 `None` 或標註 `Data_Unavailable`，嚴禁以虛擬常數參與橫斷面統計。

---

### 九、 [P2 精度與模型優化建議] 存貨二階斜率（加速度）在小基期時受一階波動劇烈放大

- **缺陷代碼位置**：[`uanalyze_peer_analyzer.py:198-213`](file:///C:/Users/user/Desktop/UAnalyze/uanalyze-mcp/uanalyze_peer_analyzer.py#L198-L213)
- **問題分析**：
  一階斜率為百分比變動 `slope_1st = ((S_t - S_{t-1}) / S_{t-1}) * 100`。
  二階斜率直接取百分比之差 `slope_2nd = slope_1st_t - slope_1st_{t-1}`。
  當存貨總額基期偏小或有單季短暫拉貨時，一階斜率的微小跳動（例如從 +2% 變成 +18%）會使二階斜率直接算出 `+16`，觸發「超線性加速堆積」的極端警訊。
- **優化建議**：
  採用對數差分一階導數與二階導數平滑化 (Logarithmic Difference Smoothing)：
  `v_t = ln(Inv_t) - ln(Inv_{t-1})`
  `a_t = v_t - v_{t-1}`
  對數變換能有效抑制基期放大效應，使加速度評估更加平穩可靠。

---

### 十、 [P2 精度與模型優化建議] 杜邦三因子拆解採用近似推算而非原創報表科目

- **缺陷代碼位置**：[`uanalyze_peer_analyzer.py:116-121`](file:///C:/Users/user/Desktop/UAnalyze/uanalyze-mcp/uanalyze_peer_analyzer.py#L116-L121)
- **問題分析**：
  代碼在缺乏淨利率數據時，採用 `implied_net_margin = round(op_margin * 0.8, 2)`（粗暴假設業外與所得稅為營業利益的 20%）。
  然而台灣外銷製造業常有龐大的「匯兌損益 (FX Gain/Loss)」與轉投資收益（例如 Q3 台幣劇烈波動），以 `op_margin * 0.8` 近似推算淨利率會完全失真。
- **優化建議**：
  直接自 `StatementOfFinancialPosition` 與 `ComprehensiveIncome` 取出真實「歸屬於母公司業主淨利」與「營業收入淨額」精確計算，杜絕人為固定倍數猜測。

---

## 結論與整改優先級建議 (Remediation Roadmap)

| 優先級 | 缺陷模組與位置 | 核心問題分類 | 整改具體行動 |
| :---: | :--- | :--- | :--- |
| **P0** | `uanalyze_client.py:327` | 估值理論混淆 | 導入資產負債表過橋調整：`Equity Value = EV - Net Debt`，區分 FCFF 與 FCFE/EPS 折現率。 |
| **P0** | `uanalyze_client.py:346` | 數學奇異點 | 終值利差 `r - g < 2%` 時停用 Gordon 成長模型，強制切換為 Exit Multiple 退場倍數法。 |
| **P0** | `uanalyze_client.py:405` | 演算法偽解 | Reverse DCF 採用動態指數尋界，未收斂時標記不可解，杜絕 150% 假值誤導買進信號。 |
| **P0** | `uanalyze_screener.py:164` | 統計與季節性偏誤 | 存銷比反轉引入 5% 顯著性門檻，並強制加入 YoY 差分過濾淡旺季季節性假訊號。 |
| **P1** | `uanalyze_commodity_tracker.py:491` | 會計定義與時序 | 明確區分「金額轉嫁」與「利潤率轉嫁」；加入存貨週轉天數 DOIH 滯後平滑機制。 |
| **P1** | `uanalyze_client.py:91` | 統計樣本污染 | 共識修正斜率剔除歷史報告互污染，改採中位數並設定最少 3 家券商門檻防禦離群值。 |
| **P1** | `uanalyze_client.py:353` | 現金流折現慣例 | 全面改採年中折現慣例 `(y - 0.5)`，修正 4.88% 的系統性保守現值偏誤。 |
| **P1** | `uanalyze_client.py:596` | 靜態資料污染 | 徹底清理硬編碼 Mock 字典，全面改為正規快取與無數據防護機制。 |
| **P2** | `uanalyze_peer_analyzer.py:198` | 數值平滑度 | 存貨一階與二階加速度採用對數差分 (Log Returns)，避免低基期數據放大失真。 |
| **P2** | `uanalyze_peer_analyzer.py:116` | 杜邦科目精度 | 廢除 `op_margin * 0.8` 猜測，全面讀取損益表實際稅後母公司淨利科目。 |

---
*本報告已存檔為專案正式品質控制文件，敬請模型開發團隊依序進行修復與回歸測試。*
