import urllib.request
import json

stocks = [
    ("2929", "淘帝-KY", "2929.TW"),
    ("2314", "台揚", "2314.TW"),
    ("6274", "台燿", "6274.TWO"),
    ("4542", "科嶠", "4542.TWO"),
    ("4571", "鈞興-KY", "4571.TW"),
    ("3265", "台星科", "3265.TWO"),
    ("2467", "志聖", "2467.TW"),
    ("3026", "禾伸堂", "3026.TW"),
    ("2726", "雅茗-KY", "2726.TW"),
    ("6187", "萬潤", "6187.TWO"),
]

for code, name, sym in stocks:
    url = f"https://query2.finance.yahoo.com/v10/finance/quoteSummary/{sym}?modules=financialData,defaultKeyStatistics,summaryDetail"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req) as resp:
            data = json.loads(resp.read().decode())["quoteSummary"]["result"][0]
            fin = data.get("financialData", {})
            stats = data.get("defaultKeyStatistics", {})
            summary = data.get("summaryDetail", {})
            
            price = summary.get("previousClose", {}).get("raw", "N/A")
            pe = summary.get("trailingPE", {}).get("raw", "N/A")
            rev_growth = fin.get("revenueGrowth", {}).get("raw", "N/A")
            roe = fin.get("returnOnEquity", {}).get("raw", "N/A")
            q_growth = fin.get("earningsQuarterlyGrowth", {}).get("raw", "N/A")
            profit_margin = fin.get("profitMargins", {}).get("raw", "N/A")
            cr = fin.get("currentRatio", {}).get("raw", "N/A")
            qr = fin.get("quickRatio", {}).get("raw", "N/A")
            debt_eq = fin.get("debtToEquity", {}).get("raw", "N/A")
            fcf = fin.get("freeCashflow", {}).get("raw", "N/A")
            
            print(f"[{code} {name}] Price: {price} | PE: {pe} | RevGrowth: {rev_growth} | QGrowth: {q_growth} | ROE: {roe} | Margins: {profit_margin} | QR: {qr} | CR: {cr}")
    except Exception as e:
        print(f"[{code} {name}] Error: {e}")
