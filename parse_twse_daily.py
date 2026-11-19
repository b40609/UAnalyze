import urllib.request
import json
import ssl

ctx = ssl._create_unverified_context()

# 抓取 TWSE Table 8 (每日收盤行情)
url = "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?response=json&type=ALLBUT0999"
req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
twse_stocks = []
try:
    with urllib.request.urlopen(req, context=ctx) as resp:
        data = json.loads(resp.read().decode())
        table = data['tables'][8]
        fields = table['fields']
        # 欄位通常包含: 證券代號, 證券名稱, 成交股數, 成交筆數, 成交金額, 開盤價, 最高價, 最低價, 收盤價, 漲跌(+/-), 漲跌價差, 最後買價, ...
        print("TWSE Table 8 fields:", fields)
        for row in table['data']:
            code = row[0]
            name = row[1]
            close = row[8]
            change_sign = row[9] # <p style=color:green>-</p> or similar
            change = row[10]
            twse_stocks.append((code, name, close, change_sign, change))
        print("Total TWSE stocks:", len(twse_stocks))
except Exception as e:
    print("TWSE error:", e)
