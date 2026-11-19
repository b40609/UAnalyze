import urllib.request
import json
import ssl

ctx = ssl._create_unverified_context()
stocks = ['2929', '2314', '6274', '4542', '4571', '3265', '2467', '3026', '2726', '6187']

for s in stocks:
    # 鉅亨網台股代碼，上市是 TWS:代碼，上櫃是 OTC:代碼
    for prefix in ['TWS', 'OTC']:
        url = f"https://api.cnyes.com/media/api/v1/stock/financial/revenue?symbol={prefix}:{s}"
        try:
            req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
            with urllib.request.urlopen(req, context=ctx) as resp:
                data = json.loads(resp.read().decode())
                items = data.get('data', {}).get('items', [])
                if items:
                    latest = items[0]
                    yoy = latest.get("yoy")
                    mom = latest.get("mom")
                    date = latest.get("date")
                    rev = latest.get("revenue")
                    print(f"[{s}] Date: {date} | YoY: {yoy}% | MoM: {mom}% | Rev: {rev}")
                    break
        except Exception as e:
            continue
