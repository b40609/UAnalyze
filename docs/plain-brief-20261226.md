# 單檔白話簡報實測　2026-12-26

工作檯選「白話簡報」，輸入完整名稱或代號。也可在「個股互動 7 圖」按「查看白話簡報」。
MCP 沿用 uanalyze_stock_card，只有指定 mode 為 brief 時才回傳本機公開白話簡報（文字與 JSON 一致，忽略 fetch）。輸入保留開頭的零，例如 0050。省略 mode 仍是 standard 體檢卡，fetch=True 會補抓一次。plain 是原白話重點卡，pro 是專業版。
離線網頁只查得到製作當時內嵌的標的。日期是當時的資料日期，重新開檔不會更新。

## 核對方式

本次只把官方公開表匯入隔離的 SQLite。用工作檯 API、MCP 的 Node JSON-RPC 呼叫及 390 像素寬的無頭瀏覽器比對下列全文，略去換行格式差異。瀏覽器攔截請求後交給同一個本機 API 路由，未啟動服務。

- [證交所市場成交資訊](https://www.twse.com.tw/rwd/zh/afterTrading/FMTQIK?date=20261201&response=json) 最後一列為 2026-12-24。上市與上櫃行情、法人資料均核對當日原表。股數以原表最後的合計欄核對，保留到股或受益權單位。
- 公司營收年增率用 2026 年及 2025 年 11 月營收重算，四捨五入至小數兩位。上市公司的累計每股盈餘比對公開資訊觀測站 t163sb04 民國 115 年第 3 季與證交所對應業別綜合損益表。上櫃公司使用櫃買中心綜合損益表。OpenAPI 會隨公告更新。
- [證交所本益比說明](https://investoredu.twse.com.tw/pages/TWSE_InvestmentQA.aspx?ID=1)採近四季獲利。本次比對兩張官方表，不拿今年前九月獲利當近四季。沒有匯入多年歷史，不作歷史高低判斷。
- 這次只核對當日法人合計。更新程式對修訂數字的處理另用離線模擬，沒有回寫正式庫。

## 2330 台積電（股票）

核對[收盤與本益比](https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date=20261224&type=ALLBUT0999&response=json)、[本益比專表](https://www.twse.com.tw/rwd/zh/afterTrading/BWIBBU_d?date=20261224&selectType=ALL&response=json)、[法人合計](https://www.twse.com.tw/rwd/zh/fund/T86?date=20261224&selectType=ALLBUT0999&response=json)、[月營收](https://openapi.twse.com.tw/v1/opendata/t187ap05_L)、[累計每股盈餘](https://openapi.twse.com.tw/v1/opendata/t187ap06_L_ci)。

```text
2330 台積電（股票）
2026-12-24 證交所收盤 2,120.00 元。這是收盤紀錄，並非即時報價。
2026-11 營收比去年同月多 63.53%。營收是生意做了多少，還沒扣成本。
2026 年 1 至 9 月，平均每股賺 78.75 元。
2026-12-24 股價是近四季每股獲利的 21.58 倍，這個倍數叫本益比。獲利很少時，倍數會被放大。
2026-12-24 外資、投信和自營商合計多買 3,801,919 股。這只反映當天的交易。
僅整理公開資料，不構成投資建議。
```

## 2317 鴻海（股票）

核對[收盤與本益比](https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date=20261224&type=ALLBUT0999&response=json)、[本益比專表](https://www.twse.com.tw/rwd/zh/afterTrading/BWIBBU_d?date=20261224&selectType=ALL&response=json)、[法人合計](https://www.twse.com.tw/rwd/zh/fund/T86?date=20261224&selectType=ALLBUT0999&response=json)、[月營收](https://openapi.twse.com.tw/v1/opendata/t187ap05_L)、[累計每股盈餘](https://openapi.twse.com.tw/v1/opendata/t187ap06_L_ci)。

```text
2317 鴻海（股票）
2026-12-24 證交所收盤 225.00 元。這是收盤紀錄，並非即時報價。
2026-11 營收比去年同月多 49.33%。營收是生意做了多少，還沒扣成本。
2026 年 1 至 9 月，平均每股賺 13.35 元。
2026-12-24 股價是近四季每股獲利的 13.61 倍，這個倍數叫本益比。獲利很少時，倍數會被放大。
2026-12-24 外資、投信和自營商合計多買 6,246,045 股。這只反映當天的交易。
僅整理公開資料，不構成投資建議。
```

## 2002 中鋼（股票）

核對[收盤與本益比](https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date=20261224&type=ALLBUT0999&response=json)、[本益比專表](https://www.twse.com.tw/rwd/zh/afterTrading/BWIBBU_d?date=20261224&selectType=ALL&response=json)、[法人合計](https://www.twse.com.tw/rwd/zh/fund/T86?date=20261224&selectType=ALLBUT0999&response=json)、[月營收](https://openapi.twse.com.tw/v1/opendata/t187ap05_L)、[累計每股盈餘](https://openapi.twse.com.tw/v1/opendata/t187ap06_L_ci)。

```text
2002 中鋼（股票）
2026-12-24 證交所收盤 17.35 元。這是收盤紀錄，並非即時報價。
2026-11 營收比去年同月多 26.39%。營收是生意做了多少，還沒扣成本。
2026 年 1 至 9 月，平均每股賺 0.05 元。
2026-12-24 股價是近四季每股獲利的 433.75 倍，這個倍數叫本益比。獲利很少時，倍數會被放大。
2026-12-24 外資、投信和自營商合計多賣 176,172 股。這只反映當天的交易。
僅整理公開資料，不構成投資建議。
```

## 0050 元大台灣50（ETF）

核對[收盤](https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date=20261224&type=ALLBUT0999&response=json)及[法人合計](https://www.twse.com.tw/rwd/zh/fund/T86?date=20261224&selectType=ALLBUT0999&response=json)。另核對[基金分割公告](https://wwwc.twse.com.tw/zh/ETFortune/announcement?company=A00005&date=20250617&fund=0050&seq=1&type=other)，未將分割價差列為配息。

```text
0050 元大台灣50（ETF）
2026-12-24 證交所收盤 89.25 元。這是收盤紀錄，並非即時報價。
這是一籃子資產組成的基金。要了解它的表現，可對照追蹤指數和基金費用。
2026-12-24 外資、投信和自營商合計多買 20,025,956 個受益權單位。這只反映當天的交易。
僅整理公開資料，不構成投資建議。
```

## 0056 元大高股息（ETF）

核對[收盤](https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date=20261224&type=ALLBUT0999&response=json)及[法人合計](https://www.twse.com.tw/rwd/zh/fund/T86?date=20261224&selectType=ALLBUT0999&response=json)。

```text
0056 元大高股息（ETF）
2026-12-24 證交所收盤 44.76 元。這是收盤紀錄，並非即時報價。
這是一籃子資產組成的基金。要了解它的表現，可對照追蹤指數和基金費用。
2026-12-24 外資、投信和自營商合計多賣 8,648,641 個受益權單位。這只反映當天的交易。
僅整理公開資料，不構成投資建議。
```

## 00679B 元大美債20年（債券 ETF）

核對[櫃買收盤](https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes?date=2026/12/24&response=json)、[法人合計](https://www.tpex.org.tw/www/zh-tw/insti/dailyTrade?type=Daily&sect=EW&date=2026/12/24&response=json)及[元大投信基金類別](https://www.yuantaetfs.com/product/detail/00679B/Basic_information)。

```text
00679B 元大美債20年（債券 ETF）
2026-12-24 櫃買中心收盤 26.29 元。這是收盤紀錄，並非即時報價。
這檔基金持有一籃子債券。市場利率上升時，債券價格通常會下跌。
2026-12-24 外資、投信和自營商合計多買 1,552,051 個受益權單位。這只反映當天的交易。
僅整理公開資料，不構成投資建議。
```

## 23399 錯誤代號

[上市](https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date=20261224&type=ALLBUT0999&response=json)、[上櫃](https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes?date=2026/12/24&response=json)兩份當日行情表均無精確對應。API 回傳 404，沒有改查 2330，也沒有產生任何行情數字。

```text
查無此股（23399）。請核對上市、上櫃股票或 ETF 的代號或完整名稱。
僅整理公開資料，不構成投資建議。
```

## 補查金融股、虧損公司與上櫃公司

### 2884 玉山金（股票）

核對[收盤](https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date=20261224&type=ALLBUT0999&response=json)、[本益比](https://www.twse.com.tw/rwd/zh/afterTrading/BWIBBU_d?date=20261224&selectType=ALL&response=json)、[法人合計](https://www.twse.com.tw/rwd/zh/fund/T86?date=20261224&selectType=ALLBUT0999&response=json)、[月營收與產業別](https://openapi.twse.com.tw/v1/opendata/t187ap05_L)及[金控損益表](https://openapi.twse.com.tw/v1/opendata/t187ap06_L_fh)。金融業不使用一般製造業的成本說明或毛利率評語。

```text
2884 玉山金（股票）
2026-12-24 證交所收盤 36.70 元。這是收盤紀錄，並非即時報價。
2026-11 營收比去年同月少 39.43%。金融業的收入包含利息等項目，營收變動不等於獲利變動。
2026 年 1 至 9 月，平均每股賺 1.99 元。
2026-12-24 股價是近四季每股獲利的 15.96 倍，這個倍數叫本益比。獲利很少時，倍數會被放大。
2026-12-24 外資、投信和自營商合計多賣 8,007,797 股。這只反映當天的交易。
僅整理公開資料，不構成投資建議。
```

### 2498 宏達電（股票）

核對[收盤](https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date=20261224&type=ALLBUT0999&response=json)、[法人合計](https://www.twse.com.tw/rwd/zh/fund/T86?date=20261224&selectType=ALLBUT0999&response=json)、[月營收](https://openapi.twse.com.tw/v1/opendata/t187ap05_L)及[累計每股盈餘](https://openapi.twse.com.tw/v1/opendata/t187ap06_L_ci)。[本益比專表](https://www.twse.com.tw/rwd/zh/afterTrading/BWIBBU_d?date=20261224&selectType=ALL&response=json)填「-」，行情表的 0.00 不作倍數解讀。只列虧損金額，不計本業占比。

```text
2498 宏達電（股票）
資料缺漏或過期，不作判斷。以下資料無法確認。
2026-12-24 沒有可用的本益比，不能用它判斷股價高低。
2026-12-24 證交所收盤 32.85 元。這是收盤紀錄，並非即時報價。
2026-11 營收比去年同月少 23.81%。營收是生意做了多少，還沒扣成本。
2026 年 1 至 9 月，平均每股虧 0.36 元。
2026-12-24 外資、投信和自營商合計多買 26,342 股。這只反映當天的交易。
僅整理公開資料，不構成投資建議。
```

### 8069 元太（股票）

核對[櫃買收盤](https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes?date=2026/12/24&response=json)、[本益比](https://www.tpex.org.tw/www/zh-tw/afterTrading/peQryDate?date=2026/12/24&response=json)、[法人合計](https://www.tpex.org.tw/www/zh-tw/insti/dailyTrade?type=Daily&sect=EW&date=2026/12/24&response=json)、[月營收](https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap05_O)及[累計每股盈餘](https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap06_O_ci)。簡報沒有配息查詢功能，不推斷是否有配息，也不把年度股利當成單次配息。

```text
8069 元太（股票）
2026-12-24 櫃買中心收盤 145.00 元。這是收盤紀錄，並非即時報價。
2026-11 營收比去年同月多 61.82%。營收是生意做了多少，還沒扣成本。
2026 年 1 至 9 月，平均每股賺 7.94 元。
2026-12-24 股價是近四季每股獲利的 16.27 倍，這個倍數叫本益比。獲利很少時，倍數會被放大。
2026-12-24 外資、投信和自營商合計多賣 1,899,104 股。這只反映當天的交易。
僅整理公開資料，不構成投資建議。
```

以上僅為公開資料核對，不構成投資建議。
