# UAnalyze 研究領域詞彙表

UAnalyze 是本機優先的台股研究工作檯：用官方公開資料（加上選用的個人優分析共識）做全市場選股、單股與組合體檢、估值推演與無前視偏差的策略實證。這份詞彙表只收本專案自己定義的領域用語，讓人與 agent 用同一套名詞溝通。

每條後面的「出處」是定義所依據的程式碼或文件位置（路徑以 repo 根目錄為準），方便回查；它不屬於定義本身。

## Language

### 持股與組合

**持股（Holding）**：
使用者本人在各券商帳戶實際持有的部位，以帳戶、名稱、類別（現股／融資／可轉債）、市價、均價、股數、損益描述；多帳戶會合併成一份。
_Avoid_: 庫存、部位清單
出處：`uanalyze-mcp/holdings/portfolio.py:1`、`README.md:92`

**比重組合（Weight-Only Portfolio）**：
只有「名稱、比重」兩欄的他人或觀察用組合，比重留空即等權；不含成本與損益，可被排程對外發佈。
_Avoid_: 朋友持股、觀察組合
出處：`uanalyze-mcp/holdings/portfolio.py:161-162`

**本機完整庫存組合（Local Portfolio）**：
欄位與**持股**相同、含股數成本損益的代看或客製組合，只供**投委會檔案**使用，永不外發。
_Avoid_: 親友庫存、私人組合
出處：`uanalyze-mcp/holdings/portfolio.py:163`、`uanalyze-mcp/holdings/portfolio.py:166`

**觀察清單（Watchlist）**：
想每天體檢、但沒有持有的股票清單，只有名稱一欄。
_Avoid_: 自選股、追蹤清單
出處：`uanalyze-mcp/holdings/portfolio.py:164`

**有效獨立押注數（ENB）**：
以權重加權共變異數主成分的香農熵算出的組合「實際獨立押注」個數，用來揭露表面分散、實際同漲同跌的假分散；是組合共振 X 光的核心讀數。
_Avoid_: 分散度、持股檔數
出處：`uanalyze-mcp/holdings/analytics.py:160`、`uanalyze-mcp/holdings/portfolio_review.py:645`

**關鍵分點（Key Branch）**：
過去一年在某檔股票上買在相對低點、賣在相對高點，且淨買超後 20 個交易日具擇時能力的券商分點。
_Avoid_: 主力、大戶分點
出處：`uanalyze-mcp/holdings/branches.py:8-11`

**隔日沖型分點（Day-Flip Branch）**：
在自己的「大買日」（淨買超達到該分點日均成交量）中，有一半以上隔天就淨賣出當日淨買超 70% 以上的分點；它會從**關鍵分點**排除並另外標示。
_Avoid_: 當沖主力
出處：`uanalyze-mcp/holdings/branches.py:12`、`uanalyze-mcp/holdings/branches.py:148-161`、`uanalyze-mcp/holdings/branches.py:174-176`

### 市場體制與劇本

**五維全景體制（Market Regime）**：
由總經、市場寬度、槓桿情緒、日曆、類股輪動五個維度合成的大盤位階判定，結果收斂成一個體制代碼（例如 `RECESSION_BEAR`、`BULL_EXPANSION`）。
_Avoid_: 大盤多空、盤勢
出處：`uanalyze-mcp/holdings/regime.py:1343-1347`、`uanalyze-mcp/holdings/regime.py:1273-1307`

**劇本（Playbook）**：
對應某種**五維全景體制**的研究方法組合，含要啟用的模組、要封鎖的陷阱與參數調整；共有 P1 至 P6 六個實戰劇本加上 P0 常態基準。
_Avoid_: 策略、情境
出處：`uanalyze-mcp/holdings/router.py:33-35`、`uanalyze-mcp/holdings/router.py:160-161`

**策略路由（Strategy Router）**：
依目前**五維全景體制**確定性地選出主**劇本**（可人工覆寫），再用該劇本跑全市場篩選的流程。
_Avoid_: 推薦引擎、選股建議
出處：`uanalyze-mcp/holdings/router.py:4`、`uanalyze-mcp/holdings/router.py:185-203`

### 選股

**選股策略（Screen）**：
一組有名稱的全市場基本面篩選規則（如 `three_margins_up`、`roic_moat`），每條規則都會記入**選股漏斗透明帳本**。
_Avoid_: 選股條件、因子
出處：`uanalyze-mcp/holdings/fundamentals.py:1157-1162`、`AGENTS.md:43`

**選股漏斗透明帳本（Funnel Trace）**：
逐層記錄每道篩選條件刷掉幾檔、剩下幾檔的紀錄，回覆任何選股結果時必須原樣揭露。
_Avoid_: 篩選紀錄、漏斗摘要
出處：`uanalyze-mcp/holdings/ontology.py:1033-1041`、`AGENTS.md:22-24`

**門檻鬆緊梯度（Threshold Gradient）**：
把**選股策略**每道門檻各收緊與放寬 20% 後重跑的結果對照，用來看結論對門檻有多敏感。
_Avoid_: 敏感度分析
出處：`uanalyze-mcp/holdings/fundamentals.py:1376`、`AGENTS.md:25`

**差一項遺珠（Near-Miss）**：
只差一道門檻就會通過**選股策略**的股票，與通過名單一併列出，避免好公司因單一指標被無聲刷掉。
_Avoid_: 備選、候補
出處：`uanalyze-mcp/holdings/fundamentals.py:1155`、`uanalyze-mcp/holdings/fundamentals.py:1451`

**商業模式本體論（Business Model Ontology）**：
把台股公司歸入幾種商業模式、並規定每種模式該看哪些指標才有效的對照字典（例如設備股看存貨天數、循環股不看低本益比）。
_Avoid_: 產業分類
出處：`uanalyze-mcp/holdings/ontology.py:19`、`uanalyze-mcp/holdings/ontology.py:304-318`

**本業獲利純度（Core Earnings Purity）**：
近四季營業利益佔稅前淨利的百分比；本業虧損或稅前虧損時直接視為業外灌水警訊。
_Avoid_: 獲利品質
出處：`uanalyze-mcp/holdings/fundamentals.py:744-762`

**細分供應鏈（Supply Chain）**：
專案內建、可自訂擴充的台股細分產業鏈（目前 16 條，如 CoWoS 設備、水冷散熱），是同業並排 PK 的分組單位。
_Avoid_: 族群、概念股、題材
出處：`uanalyze-mcp/holdings/peers.py:79-82`、`uanalyze-mcp/holdings/peers.py:47`

**作弊工具（Cheat Tool）**：
以存銷比見頂反轉、合約負債動能與營收谷底轉折三訊號組成的選股法。
_Avoid_: 存銷比選股
出處：`README.md:16`

**崩盤事件集（Crash Event Set）**：
用來統計個股崩盤後反彈的歷次大盤崩盤清單，分「經典 4 次」（2008／2011／2015／2018）與「完整 6 次」（再加 2020／2022）兩種口徑。
_Avoid_: 股災、空頭
出處：`uanalyze-mcp/holdings/crash.py:41-50`、`uanalyze-mcp/holdings/crash.py:131`、`uanalyze-mcp/holdings/crash.py:158-159`

### 估值與思辨

**反推 DCF 隱含成長率（Implied Growth）**：
讓 DCF 價值剛好等於現價時，第 1 至 5 年必須達到的年成長率；用它取代靜態本益比門檻判斷市場預期高低。
_Avoid_: 合理價、目標價
出處：`uanalyze-mcp/holdings/card.py:57-58`、`AGENTS.md:27`

**軌道 A（Track A）**：
把 100% 會計 EPS 當成可分配現金折現的估值口徑，對應優分析教學版做法。
_Avoid_: EPS 折現法、教學版
出處：`uanalyze-mcp/holdings/valuation.py:422`、`AGENTS.md:28`

**軌道 B（Track B）**：
先扣除維持成長所需再投資（1 - g÷ROIC）再折現自由現金流、並調整淨現金的機構版估值口徑；與**軌道 A** 必須並陳。
_Avoid_: FCF 法、機構版
出處：`uanalyze-mcp/holdings/card.py:670`、`uanalyze-mcp/holdings/valuation.py:428`

**優分析共識（UA Consensus）**：
使用者自己的優分析帳號中法人對未來 EPS 的預估與上下修；屬選用的本機資料層，對外公開版不載入。
_Avoid_: 法人預估、市場預期
出處：`uanalyze-mcp/holdings/dossier.py:905`、`uanalyze-mcp/holdings/dossier.py:932`、`AGENTS.md:31`

**預期差（Expectation Gap）**：
**優分析共識**隱含的成長率減去**軌道 B** 反推隱含成長率的百分點差，正值代表法人預估高於現價隱含的門檻。
_Avoid_: 預期落差、估值缺口
出處：`uanalyze-mcp/holdings/dossier.py:225-226`、`uanalyze-mcp/holdings/dossier.py:1659`

**紅藍軍思辨（Red-Blue Debate）**：
對單一股票分別用硬數據建立多方與空方論點、再收斂出唯一關鍵勝負手（The Crux）的反討好檢驗。
_Avoid_: 多空分析、辯論
出處：`uanalyze-mcp/holdings/research_lab.py:6`

**證偽線（Kill Switch）**：
寫在研究論點旁、可用數據自動核對的量化條件；一旦觸發代表原論點已被推翻。
_Avoid_: 停損點、出場條件
出處：`uanalyze-mcp/holdings/research_lab.py:130-131`

**論點時光機（Thesis Ledger）**：
記錄研究論點與其**證偽線**、之後可隨時對答案的論點帳本。
_Avoid_: 投資日記、筆記
出處：`uanalyze-mcp/holdings/research_lab.py:6`、`uanalyze-mcp/holdings/research_lab.py:644-650`

**投委會檔案（Dossier）**：
單股或整包組合的單一入口深度報告，彙整體檢、**預期差**、同業 PK、事件勝率、**紅藍軍思辨**等模組，且必須通過**雙重守門**。
_Avoid_: 研究報告、個股報告
出處：`uanalyze-mcp/holdings/dossier.py:1-14`、`AGENTS.md:30`

**雙重守門（Dual Gate）**：
**投委會檔案**的出廠檢查：正面的機構專業度閘門要求內容完整有深度，負面的合規閘門要求不含**禁語**。
_Avoid_: 品質檢查、審稿
出處：`uanalyze-mcp/holdings/quality_gate.py:1-15`

**禁語（Banned Phrase）**：
任何個人化買賣推介、部位增減指示或價位預估的字眼，全系統輸出一律不得出現。
_Avoid_: 敏感詞
出處：`uanalyze-mcp/holdings/debate.py:31-36`、`AGENTS.md:11`

**條件式現金釋放有效前緣（Cash-Release Frontier）**：
回答「要釋放 X% 現金」時並陳三組目標函數（風險貢獻收斂、基本面證偽清理、零碎部位熵減）的反事實試算對照表，取代個人化減碼建議。
_Avoid_: 減碼建議、調倉建議
出處：`uanalyze-mcp/holdings/dossier.py:14`、`uanalyze-mcp/holdings/dossier.py:1177`、`uanalyze-mcp/holdings/dossier.py:1238`

### 量化實證

**Point-in-Time（PIT）**：
回測時每筆財報只在其法定公告日之後的第一個交易日起才可使用，用以排除前視偏差。
_Avoid_: 歷史資料、即時資料
出處：`uanalyze-mcp/holdings/factor_lab.py:133`、`uanalyze-mcp/holdings/factor_lab.py:184`

**試驗帳本（Trial Ledger）**：
只增不減、以雜湊鏈串接的研究試驗紀錄，用來可信地回答「總共試了幾組不重複參數」，作為多重比較校正的次數來源。
_Avoid_: 實驗紀錄、log
出處：`uanalyze-mcp/holdings/trial_ledger.py:1-12`

**事前登記（Pre-registration）**：
在計算任何結果之前，把規格與**鎖檔**雜湊寫進**試驗帳本**的動作；登記之後規格就不能再改。
_Avoid_: 預先設定
出處：`uanalyze-mcp/holdings/strategy_lab21.py:270`、`uanalyze-mcp/holdings/strategy_lab3.py:1107`

**鎖檔（Locked Files）**：
**事前登記**時被記下內容雜湊的程式檔與利率資料檔（目前 7 個）；登記後改到任何一個，**保留期**執行就會被擋下。
_Avoid_: 凍結檔
出處：`uanalyze-mcp/holdings/strategy_lab3.py:87-89`、`AGENTS.md:58`

**保留期（Holdout）**：
2014-03 以前、策略開發時（2014-04 起的視窗）沒用過的歷史區間，用來檢驗策略在沒看過的資料上是否仍成立；只有**事前登記**後第一次執行的結果算數。
_Avoid_: 樣本外、測試集
出處：`uanalyze-mcp/holdings/strategy_lab3.py:80-83`、`uanalyze-mcp/holdings/strategy_lab3.py:203-204`

**輪次（Round）**：
一次**事前登記**所對應、帶日期的識別碼（如 `r3_holdout_v2_20261207`）；舊輪次的登記不得改寫，要改規格只能開新輪次。
_Avoid_: 版本、批次
出處：`uanalyze-mcp/holdings/strategy_lab3.py:72-73`、`AGENTS.md:58`

**資料閘門（Data Gate）**：
**保留期**執行前的資料完整性檢查，列出還缺哪些歷史行情、月營收或還原係數；只看閘門不受**鎖檔**影響。
_Avoid_: 資料檢查
出處：`uanalyze-mcp/holdings/strategy_lab3.py:1167`、`uanalyze-mcp/holdings/strategy_lab3.py:1786`

**紙上模擬追蹤（Paper Tracking）**：
用凍結規格在本機帳本上逐日或逐月模擬策略成交、絕不實際下單的前推追蹤，依頻率分路線 A（每日）、B1（每月）、C（每季）。
_Avoid_: 實盤、模擬交易
出處：`uanalyze-mcp/holdings/paper_runner.py:1-17`

**正 2（Leveraged 2x Benchmark）**：
元大台灣 50 正 2（`00631L`），策略實證中與含息 0050 並列的槓桿基準。
_Avoid_: 槓桿 ETF
出處：`uanalyze-mcp/holdings/strategy_lab.py:84`

## 待使用者確認

這次是無人值守流程，以下是從程式碼與文件找不到單一答案、或兩處說法不一致的地方，沒有猜測，留給 Ryan 拍板。

1. **「新組合預設不發佈」到底指哪個資料夾（說法衝突）**：`AGENTS.md:30` 把「新發現組合一律預設 `enabled=False`」寫在 `private/portfolios_local/` 的脈絡裡；但程式裡 `enabled=False` 的安全預設只套用在 `private/portfolios/`（**比重組合**，`uanalyze-mcp/holdings/share.py:620-621`），而 `portfolios_local/` 依 `uanalyze-mcp/holdings/portfolio.py:163` 根本不進 `share.py`。建議把 AGENTS.md 那句改成指 `portfolios/`。
2. **劇本範圍是 P1～P6 還是 P0～P6（說法衝突）**：`README.md:184` 寫「可覆寫 P1～P6」；程式另有 P0 常態基準劇本，自動路由會選到它，也會列入全劇本對照（`uanalyze-mcp/holdings/router.py:160-161`、`uanalyze-mcp/holdings/router.py:203`、`uanalyze-mcp/holdings/regime.py:1514`）。
3. **「輪」一詞有兩種意思**：「策略實證第 3 輪」指研究迭代（`ROUND_ID = "r3_20261129"`），「保留期輪次」指一次事前登記（`HOLDOUT_ROUND_ID`），兩者並存於 `uanalyze-mcp/holdings/strategy_lab3.py:72-73`。本表暫把**輪次**定義為後者；研究迭代是否改稱「第 N 輪實證」需確認。
4. **「帳本」一詞有四種東西**：選股漏斗透明帳本、試驗帳本、紙上帳本（`uanalyze-mcp/holdings/paper_runner.py:9`）、論點帳本（Thesis Ledger）。要不要統一成「帳本只指只增不減的紀錄」，把漏斗那個改叫「漏斗紀錄」？
5. **「閘門」一詞有多種東西**：資料閘門、雙重守門（品質閘門）、四層驗證閘門（`AGENTS.md:62`）、紙上模擬的殘差防呆閘門（`uanalyze-mcp/holdings/paper_runner.py:6`）。名稱是否需要區分？
6. **A／B／C 字母標籤撞名**：估值有軌道 A／B，紙上模擬有路線 A／B1／C，現金釋放有目標函數 A／C（`uanalyze-mcp/holdings/dossier.py:1177`、`uanalyze-mcp/holdings/dossier.py:1238`），紅藍軍有情境 A（`uanalyze-mcp/holdings/research_lab.py:337`）。口頭只說「A」時容易混淆，是否要求一律帶前綴？
7. **存銷比、存貨週轉天數、近四季 ROE 的口徑**：`NOW.md:25` 註明本專案定義可能與優分析不同、待 Ryan 手動核對；本表因此沒有收這三個指標。
