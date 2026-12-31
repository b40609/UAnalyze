# 財報核對與研究實驗

在 uanalyze-mcp 目錄執行。使用已有的本機資料與 NumPy，無須新增行情帳號。以下指令不啟動每日同步、不發佈、不送出訂單。

## 個股檔案

完整檔案中的「財報更新與假設核對」列出資產負債等式、近四季現金流加總、折舊攤銷資料狀態、月營收偏差與同一年度 EPS 快照修訂。摘要版只列核對狀態與模型偏差。

```powershell
python -X utf8 -m holdings.filing_review
python -X utf8 -m holdings.dossier stock 6187 --style full --no-ua
```

- 第一條指令只列最新季覆蓋數。第二條用公開資料製作個股檔案。個人檢視可省略 --no-ua。EPS 修訂採最近兩次單股快照都存在的最遠共同年度。
- 月營收基線使用待驗月以前最多 36 個連續月份，最少 12 個月。依目前資料重建的估計可能含事後修訂。年度法人共識、單月模型偏差與市場隱含成長差距各自列示。
- 資產負債檢查使用權益總額。現金流以仟元為單位，營業現金流加上帶符號的資本支出，允許 1 仟元差額。它只檢查儲存一致性。缺前期資料時不推算單季現金流。敏感度表的中心格對應本次設定的軌道 A 情境。

## 即時 SEC 下載與三表預測

以下第一條指令直接向 [SEC Company Facts](https://www.sec.gov/search-filings/edgar-application-programming-interfaces) 下載追蹤中的 10 家美股原件，更新每家最近 12 季並產生年度三表。可用 --tickers MSFT,NVDA 限定下載與推演名單。供應鏈摘要仍列整體追蹤名單，只有 receipts 內的公司是本次完成驗證的下載。第二條直接抓取單家公司，後兩條使用本機資料。

~~~powershell
python -X utf8 -m holdings.us_supply_chain --live --forecasts --format json
python -X utf8 -m holdings.statements --ticker MSFT --live --json
python -X utf8 -m holdings.statements --code 6187
python -X utf8 -m holdings.statements --code 2330 --years 5 --growth 5 --margin-shift -2 --capex-pct 25 --payout-pct 40 --tax-pct 18
~~~

- SEC 直連沿用 UANALYZE_SEC_CONTACT 聯絡識別與既有限流。--live 每次重新請求，核對公司識別碼、最新季及申報日，留下時間、來源、位元組數與 SHA-256。失敗時不以舊摘要冒充新資料，已成功的公司會保留更新。--sync 維持原本的 12 小時快取。選用 --segments 另抓部門資料，缺件或期末不一致時不納入同期比較。
- MCP 的 uanalyze_us_customers 支援 live、forecasts、tickers、format。前兩者預設關閉，分別控制直連和三年推演。台股 uanalyze_full_dossier 的 stock 完整版自動附三表，精簡版保持原樣。台股已有季別但缺原件時，可在 holdings.statements 加 --hydrate 補抓該公司公開資訊觀測站原件。
- 台股一般業以最新財報季末為起點，存量採期末，流量用本年累計加上前一整年再扣去年同期，單位為新台幣仟元。金融及租賃公司另走產業情境。美股以同一份最新 10-K 的年度流量及期末存量為基期，單位為百萬美元。即時更新季度摘要不會把最新一季當成年度數據。年度更正待核、關鍵科目不足或基期無法勾稽時列出原因。
- 預設每年營收成長 0%，各年沿用基期毛利率、扣除折舊的費用占比、營運資金週轉、資本支出占比與有效稅率。折舊以期初固定資產乘基期折舊率，差額反映在營業費用。原有業外損益固定，未推演額外併購、庫藏股、匯率及其他權益變動。缺少歷史配息率時預設不分配並註明。基期稅前損益非正時須指定稅率。
- --years 可用 1 到 5。--growth 以百分比表示，--margin-shift 為相對基期的百分點變化。--borrowing 為每年淨借款金額，負值為償還，需有可分列借款並指定 --rate-pct 年利率百分比，按年中發生計息。負現金代表未融資缺口，不會自動補借款。--json 列出基期來源、假設與逐年勾稽差額。所有推演皆為條件式情境，不回寫評分。

## 全市場三表原件與美股部門補件

~~~powershell
python -X utf8 -m holdings.tifrs --live
python -X utf8 -m holdings.tifrs --rebuild
python -X utf8 -m holdings.tifrs --tax-pct 20 --json
python -X utf8 -m holdings.tifrs --code 3718
python -X utf8 -m holdings.us_supply_chain --sync --segments --tickers GOOGL,AVGO --format json
~~~

第一條指令從[公開資訊觀測站整批下載](https://mopsov.twse.com.tw/mops/web/t203sb02)取得本機最新季與所需前期的 iXBRL 原件。第二條只讀已下載的壓縮檔，重建科目索引。保留整季原件、下載時間及 SHA-256，無須逐檔重抓。預測優先用整季索引，沒有整季資料才讀個別原件。每份原件取同公司、同幣別、無維度的期末存量及年初至期末流量，金額轉為新台幣仟元。

第三條分開列出當季原件與前期核對通過數 verified、原一般業模型通過數 forecast、只有指定稅率情境才通過的額外家數 sensitivity，以及補充模型家數 supplemental。最後三組互斥，未通過原因另外列在 unresolved。20% 是示範假設，不代表個別公司有效稅率。第四條可查單一公司原件中的主要科目代碼，current 是當期，prior 是比較欄。金融、租賃與異業綜合報表均可核對原件，保留一般業模型的限制。資產負債不符、期初無法銜接、合併範圍改變或折舊與固定資產口徑異常時，不以調整數補平。

2026 年第三季的 3718 依[櫃買中心換股公告](https://dsp.tpex.org.tw/web/announcement/announcement_detail.php?content_file=MTE1MDAwNTU0NDEuaHRtbA%3D%3D&content_number=MTE1MDAwNTU0NDE%3D)核對原代號 5371，僅在前一年度同期營收、淨利、總資產、營業現金流、期末現金及前後年度現金銜接相符時採用。

最後一條使用 SEC 的申報清單與 XBRL 明細，僅採用單獨的業務部門軸。GOOGL 分列合約營收與非合約調節項，交叉維度及調節項均不計為獨立部門。AVGO 在年報期末採全年扣除同起點前三季，去年同期也採相同算法。每次核對單季營收總額，若不符就不寫入。其他公司的選配部門解析沿用 edgartools。

## 補充三表情境

單股完整檔案、CLI 與全市場核對共用分流規則。一般業原模型仍可用 --standard-only 單獨重算。升級後如已有整季原件，先用上一節的 --rebuild 離線建立含產業明細的新索引，缺科目時不會自動連網。

~~~powershell
python -X utf8 -m holdings.statements --code 1437 --json
python -X utf8 -m holdings.statements --code 1314
python -X utf8 -m holdings.statements --code 2801 --growth 3 --years 3
~~~

- 廣義資產情境沿用可銜接的近四季。若折舊大於固定資產淨額，但不超過固定資產、使用權資產與投資性不動產合計，另以合計淨額估算折舊強度。JSON 的 asset_components 保留各項原值，這條路徑的 ppe 為廣義合計。此為敏感度推演，不表示每項資產皆須折舊。
- 當期年化情境用於跨期合併範圍改變、現金未銜接、差分方向異常或必要分項不足。基期欄仍為當期累計，推演才以 12 除以涵蓋月數年化，無季節性校正。當設備支出或折舊不適合外推時，採維持規模假設，未列報的歷史數字保留空值。
- 銀行、金控與票券以利息淨收益為核心，票券使用金融資產及附買回負債。證券用經紀手續費、保險用保險服務結果並分列淨投資損益，租賃用租賃收入，異業綜合用收入合計。這些情境不代表法定資本、精算或信用風險預測。
- 當期模型的 --growth 同時調整核心收益與對應資產、負債，其他稅前損益固定。只接受年數、成長率、稅率與配息率。補充模型缺可沿用的有效稅率時另列 20% 正稅前損益假設，可指定 --tax-pct 覆寫。未來現金不足直接列出差額，權益轉負後視為壓力試算。原件勾稽失敗不會改走其他模型。

## 美國申報與台股事件

```powershell
python -X utf8 -m holdings.us_supply_chain --as-of 2026-08-31 --tickers MSFT,NVDA
python -X utf8 -m holdings.filing_events
python -X utf8 -m holdings.filing_events --cooling
```

回放使用目前本機 Company Facts 快取內留存的版本，按申報日截止，預設最近 12 季。缺快取或無合格申報時回傳 no_history。provenance 裡的原始 val 為美元，季度數值為百萬美元。前期重編晚於本期累計數時，受影響欄位留空並列入 conflicts。資料庫摘要仍只存每季最新值。部門期末與主表不同時只供參考。

事件以找到購置科目的首次 10-Q 或 10-K 申報日為準，和財測宣布日可能不同。僅有美國日期時，從次一台北日開始找台股開市日。若已有帶時區的 accepted_at，研究函式以台北 09:00 開盤作界線。前 5 日、反應日及收盤後 5、20 日分別計算等權含息報酬，扣除對照組及含息 0050，單位為百分點。

水冷範例採用 [2026-11-24 供應鏈名單](../uanalyze-mcp/holdings/filing_events.py) 與伺服器機構件對照組。兩組可能共同受事件影響。研究只採觀察期前已知的名單，同日合併，重疊視窗保留較早者。少於 5 個獨立視窗只列覆蓋數，達門檻仍只做描述統計。

自訂名單以 --mapping 指向本機 JSON 陣列，每筆提供 ticker、known_on、members、peers、source，選填 valid_until。兩組代號用台股四碼字串陣列，日期用 YYYY-MM-DD。每個客戶每個版本應保留唯一來源與日期。不得把現有名單回填為過去已知。

## 公開資料滾動實驗

```powershell
python -X utf8 -m holdings.rolling_lab --register
python -X utf8 -m holdings.rolling_lab --run
```

在 private/research/rolling_lab 中保存試驗帳本、規格、資料指紋與逐期樣本外預測。兩組共用 2015 至 2026 年的公開資料、每月 10 日起首個交易日訊號、次日收盤模擬、20 日均成交額至少 1,500 萬元、前 15 名等權及原引擎的流動性與費稅規則。基準組只按月營收年增排序，並非現行完整選股策略。

模型每月使用最近 36 個已結束且未跨入訊號日的有效訓練月份。特徵為營收年增、月增與 20 日價格動能，標準化只用訓練資料。標籤涵蓋次日收盤到下一訊號次日收盤。缺任一端報價的樣本不算訓練及 Rank IC，交易模擬仍沿用原引擎的下市處理。首尾未完成的區間會使訊號月數與 IC 月數不同。

輸出比較一般及雙倍成本。p 值是各組相對基準的原始值，不能用來宣稱兩組差異顯著。資料或程式指紋變更須另行登記，相同登記重跑沿用既有結果。結果不寫入正式評分與排程。

以上為公開財報情境研究與資料品質檢查，歷史模擬不保證未來表現，不構成投資建議。
