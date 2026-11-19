import urllib.request
import json
import ssl

ctx = ssl._create_unverified_context()

stocks_25 = [
    ("2929", "淘帝-KY", "TSE"),
    ("2314", "台揚", "TSE"),
    ("6274", "台燿", "OTC"),
    ("4542", "科嶠", "OTC"),
    ("4571", "鈞興-KY", "TSE"),
    ("3265", "台星科", "OTC"),
    ("2467", "志聖", "TSE"),
    ("3026", "禾伸堂", "TSE"),
    ("2726", "雅茗-KY", "TSE"),
    ("6187", "萬潤", "OTC"),
    ("2449", "京元電子", "TSE"),
    ("2313", "華通", "TSE"),
    ("3711", "日月光投控", "TSE"),
    ("4958", "臻鼎-KY", "TSE"),
    ("8210", "勤誠", "TSE"),
    ("5351", "鈺創", "OTC"),
    ("3583", "辛耘", "TSE"),
    ("3131", "弘塑", "OTC"),
    ("3017", "奇鋐", "TSE"),
    ("3324", "雙鴻", "OTC"),
    ("6669", "緯穎", "TSE"),
    ("3443", "創意", "TSE"),
    ("6515", "穎崴", "TSE"),
    ("3037", "欣興", "TSE"),
    ("1519", "華城", "TSE"),
]

# 抓取 TWSE BWIBBU
twse_dict = {}
try:
    url_twse = "https://www.twse.com.tw/rwd/zh/afterTrading/BWIBBU_d?response=json"
    req = urllib.request.Request(url_twse, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, context=ctx) as resp:
        data = json.loads(resp.read().decode())
        for row in data.get('data', []):
            twse_dict[row[0]] = {
                "name": row[1],
                "price": row[2],
                "yield": row[3],
                "pe": row[5],
                "pb": row[6]
            }
except Exception as e:
    print("TWSE error:", e)

# 抓取 TPEx PERA
tpex_dict = {}
try:
    url_tpex = "https://www.tpex.org.tw/web/stock/aftertrading/peratio_analysis/pera_result.php?l=zh-tw&o=json"
    req = urllib.request.Request(url_tpex, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, context=ctx) as resp:
        data = json.loads(resp.read().decode())
        for row in data.get('aaData', []):
            code = row[0].strip()
            tpex_dict[code] = {
                "name": row[1].strip(),
                "pe": row[2].strip(),
                "yield": row[4].strip(),
                "pb": row[5].strip()
            }
except Exception as e:
    print("TPEx error:", e)

results = []
for code, name, market in stocks_25:
    res = {"code": code, "name": name, "market": market}
    if market == "TSE" and code in twse_dict:
        res.update(twse_dict[code])
    elif market == "OTC" and code in tpex_dict:
        res.update(tpex_dict[code])
    results.append(res)

with open("stocks_25_data.json", "w", encoding="utf-8") as f:
    json.dump(results, f, ensure_ascii=False, indent=2)

print(f"Successfully processed {len(results)} stocks!")
