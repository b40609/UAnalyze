import urllib.request
import json
import ssl

ctx = ssl._create_unverified_context()

# 1. TWSE
try:
    url_twse = "https://www.twse.com.tw/rwd/zh/afterTrading/BWIBBU_d?response=json"
    req = urllib.request.Request(url_twse, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, context=ctx) as resp:
        data = json.loads(resp.read().decode())
        targets = {'2929', '2314', '4571', '2467', '3026', '2726'}
        print("=== TWSE STOCKS ===")
        for row in data.get('data', []):
            if row[0] in targets:
                print(f"Code: {row[0]} | Name: {row[1]} | PE: {row[4]} | PB: {row[5]} | Yield: {row[2]}")
except Exception as e:
    print("TWSE error:", e)

# 2. TPEx
try:
    url_tpex = "https://www.tpex.org.tw/web/stock/aftertrading/peratio_analysis/pera_result.php?l=zh-tw&o=json"
    req = urllib.request.Request(url_tpex, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, context=ctx) as resp:
        data = json.loads(resp.read().decode())
        targets = {'6274', '4542', '3265', '6187'}
        print("=== TPEx STOCKS ===")
        for row in data.get('aaData', []):
            if row[0] in targets:
                print(f"Code: {row[0]} | Name: {row[1]} | PE: {row[2]} | PB: {row[5]} | Yield: {row[4]}")
except Exception as e:
    print("TPEx error:", e)
