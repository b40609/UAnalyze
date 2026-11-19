import urllib.request
import json
import ssl

ctx = ssl._create_unverified_context()

# 測試從富果或證交所/櫃買抓取漲跌排行
# 證交所外資/自營商或每日排行
url = "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?response=json&type=ALLBUT0999"
req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
try:
    with urllib.request.urlopen(req, context=ctx) as resp:
        data = json.loads(resp.read().decode())
        print("MI_INDEX loaded successfully. Tables:", len(data.get('tables', [])))
        for i, t in enumerate(data.get('tables', [])):
            print(f"Table {i}: {t.get('title')}")
except Exception as e:
    print("Error:", e)
