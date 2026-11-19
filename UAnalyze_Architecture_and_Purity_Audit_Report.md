# 【UAnalyze 深度審計：代碼架構、無 Mock 純度與 API 契約】報告書

**審計人員**：首席軟體架構師與代碼純度審計員 (Principal Software Architect & Code Auditor)  
**專案目錄**：`C:\Users\user\Desktop\UAnalyze`  
**審計基準**：最嚴苛的金融機構級代碼衛生標準（零隱性偽造、嚴格契約對齊、並發安全、抗脆弱性）  
**審計時間**：2026-11-20  

---

## 執行摘要 (Executive Summary)

本報告針對 UAnalyze 專案核心 MCP 伺服器與分析引擎進行全盤地毯式代碼審計。涵蓋範疇包含：
1. `uanalyze-mcp/server.js` (MCP 伺服器、JSON-RPC 11 大工具註冊與 Python 子進程調用)
2. `uanalyze-mcp/uanalyze_client.py` (優分析 API 爬蟲底層客戶端)
3. `uanalyze-mcp/uanalyze_transcript_analyzer.py` (法說逐字稿 NLP 引擎)
4. `uanalyze-mcp/uanalyze_commodity_tracker.py` (原物料即時監控引擎)
5. `uanalyze-mcp/uanalyze_peer_analyzer.py` (同業比價矩陣)
6. `uanalyze-mcp/uanalyze_screener.py` (策略選股掃描器)
7. `uanalyze-mcp/uanalyze_reporter.py` (投委會決策備忘錄與評分卡生成器)

**核心審計結論**：
UAnalyze 擁有完整的財務量化邏輯與多因子策略框架，然而在底層架構衛生與無 Mock 純度上存在數項**致命性 P0 缺陷**。最嚴重的問題在於**宣稱「100% 真實數據驅動」，但底層在 API 數據缺漏或特定標的查詢時，大量採用寫死的硬編碼常態值 (Silent Mocking/Hardcoded Fallbacks)**，甚至連毛利率、營業利益率、本益比分位數、存貨歷史、杜邦因子均出現寫死字典；此外，MCP 調用層存在嚴重的 **Python 代碼注入 (Code Injection)** 漏洞與明文寫死 API Token。

---

## 審計問題清單與分級診斷

### [P0 嚴重架構破壞 / 隱性偽造 / 安全漏洞]

#### 問題 P0-1：多模組殘留大量寫死假數據 (Silent Mocking & Hardcoded Fallbacks)
- **具體位置**：
  - [uanalyze_client.py:596-673](file:///C:/Users/user/Desktop/UAnalyze/uanalyze-mcp/uanalyze_client.py#L596-L673)
  - [uanalyze_peer_analyzer.py:99-111](file:///C:/Users/user/Desktop/UAnalyze/uanalyze-mcp/uanalyze_peer_analyzer.py#L99-L111)
  - [uanalyze_peer_analyzer.py:180-185](file:///C:/Users/user/Desktop/UAnalyze/uanalyze-mcp/uanalyze_peer_analyzer.py#L180-L185)
  - [uanalyze_commodity_tracker.py:430-453](file:///C:/Users/user/Desktop/UAnalyze/uanalyze-mcp/uanalyze_commodity_tracker.py#L430-L453)
  - [uanalyze_reporter.py:52, 165](file:///C:/Users/user/Desktop/UAnalyze/uanalyze-mcp/uanalyze_reporter.py#L52)
- **當前寫法的危害分析**：
  1. 在 `uanalyze_client.py` 的 `get_peer_group_metrics` 中，如果外部 API 未回傳同業指標，程式碼並非報錯或標記 `None`，而是由 `stock_gm_map`（寫死 10 檔近四季毛利）、`stock_op_map`（寫死營益率）、`stock_pe_map`（寫死 PE）、`stock_pe_pct_map`（寫死河流圖分位數）、`stock_mkt_cap_map`（寫死市值）、`stock_price_map`（寫死股價）直接硬塞寫死數據！若不在名單內，還會預設填入 `35.0%` 毛利、`18.0%` 營益率、`200.0` 元股價。
  2. 在 `uanalyze_peer_analyzer.py` 中，杜邦分析之資產週轉率與槓桿倍數直接由 `stock_dupont_map` 寫死字典提供；存貨五大細項一階與二階斜率，宣稱穿透財報，實際上是用 `stock_inv_map` 寫死歷史總額！
  3. 在 `uanalyze_commodity_tracker.py` 中，若因子快取不存在，`stock_industry_map` 寫死 21 檔股票的毛利率與產業，否則一律 fallback 預設「散熱模組」與 25.0% 毛利。
  4. 這使上層系統誤以為所有數據皆為真實爬蟲所得，一旦遭遇新標的或 API 結構調整，系統將以毫無根據的寫死常態值產出失真的決策報告，造成嚴重的決策誤判！
- **標準修正方案**：
  徹底拔除所有寫死字典，未獲取數據一律回傳 `None` 或拋出具體例外，由前端或報告層標記為「官方數據未揭露」或「等待財報公布」，禁止擅自偽造填補。
```python
# 標準修正範例：徹底拔除 stock_gm_map 等寫死常態值
gm_dict = sc_m.get("ua60089_cp", {}).get("Data") or {}
gm_items = list(gm_dict.items()) if isinstance(gm_dict, dict) else []
gm_4q = gm_items[-4:] if len(gm_items) >= 4 else gm_items

if not gm_4q:
    # 嚴格禁止偽造數據：標記數據缺失，絕不使用寫死字典
    latest_gm = None
    avg_gm_4q = None
    gm_slope_qoq = None
else:
    latest_gm = gm_4q[-1][1] if gm_4q else None
    avg_gm_4q = round(sum(v for _, v in gm_4q if v is not None) / len(gm_4q), 2)
    gm_slope_qoq = round(gm_4q[-1][1] - gm_4q[-2][1], 2) if len(gm_4q) >= 2 else None
```

---

#### 問題 P0-2：MCP 調用層存在致命代碼注入漏洞 (Python Code Injection / RCE)
- **具體位置**：
  - [server.js:367-520](file:///C:/Users/user/Desktop/UAnalyze/uanalyze-mcp/server.js#L367-L520)
  - [server.js:304-326](file:///C:/Users/user/Desktop/UAnalyze/uanalyze-mcp/server.js#L304-L326)
- **當前寫法的危害分析**：
  `server.js` 收到 JSON-RPC 呼叫後，使用字串模板直接拼接 Python 程式碼，例如：
  `c.get_per_share_valuation("${args.stock_code}")`
  隨後調用 `spawn('python', ['-c', pyCode])`。
  呼叫端若在 `stock_code` 傳入包含引號與分號的惡意字串（例如 `2467"); import os; os.system("whoami"); ("`），將直接在宿主機環境中執行任意作業系統指令。此外，數字型別參數（如 `args.current_price`）直接內插，若傳入非合法數值亦可能破壞 Python 語法。
- **標準修正方案**：
  全面廢棄字串拼接。改採**參數化傳遞**（透過標準輸入 stdin 傳入 JSON payload 或將參數作為命令列引數傳給專門的 CLI 入口點），禁止動態組裝 Python 程式碼字串。
```javascript
// 標準修正範例：改採標準 JSON 管道傳遞參數
function runPythonTool(moduleName, methodName, argsObj) {
  return new Promise((resolve) => {
    const py = spawn('python', ['-m', 'uanalyze_bridge', moduleName, methodName], {
      cwd: __dirname,
      env: { ...process.env, PYTHONIOENCODING: 'utf-8' }
    });
    let out = '', err = '';
    py.stdout.on('data', d => out += d.toString('utf8'));
    py.stderr.on('data', d => err += d.toString('utf8'));
    py.on('close', code => {
      if (code !== 0) resolve({ error: err || `Exit code ${code}` });
      else {
        try { resolve(JSON.parse(out)); }
        catch (e) { resolve({ text: out || err }); }
      }
    });
    // 將參數以安全的 JSON 寫入 stdin，杜絕字串注入
    py.stdin.write(JSON.stringify(argsObj));
    py.stdin.end();
  });
}
```

---

#### 問題 P0-3：明文硬編碼敏感 API 金鑰 (Hardcoded API Token)
- **具體位置**：
  - [uanalyze_client.py:757](file:///C:/Users/user/Desktop/UAnalyze/uanalyze-mcp/uanalyze_client.py#L757)
  - [uanalyze_client.py:783](file:///C:/Users/user/Desktop/UAnalyze/uanalyze-mcp/uanalyze_client.py#L783)
- **當前寫法的危害分析**：
  程式碼中直接寫死：
  `gidp_token = "tquEQGIZfck2lYDdBst9LBF5p6jfQepV"`
  違反安全底線與憑證管理原則。Token 一旦隨著版本控制庫外洩，將導致第三方未授權存取優分析 GIDP 後台端點，或因金鑰輪替失效而使法說逐字稿分析全數斷線。
- **標準修正方案**：
  將 GIDP Token 納入 `.env` 統一由環境變數讀取，並在找不到時繼承主 Token 或明確回報憑證遺失。
```python
# 標準修正範例：由環境變數注入
gidp_token = os.getenv("UANALYZE_GIDP_TOKEN") or self.token
if not gidp_token:
    return {"error": "GIDP_TOKEN not configured in environment variables"}
```

---

### [P1 架構壞味道 / 併發風險 / 協議脆弱]

#### 問題 P1-1：全域關閉 TLS/SSL 憑證驗證 (MITM Security Risk)
- **具體位置**：
  - [uanalyze_client.py:29](file:///C:/Users/user/Desktop/UAnalyze/uanalyze-mcp/uanalyze_client.py#L29)
  - [uanalyze_commodity_tracker.py:179](file:///C:/Users/user/Desktop/UAnalyze/uanalyze-mcp/uanalyze_commodity_tracker.py#L179)
- **當前寫法的危害分析**：
  直接呼叫 `ssl._create_unverified_context()`，使得對優分析官方端點及 Yahoo Finance 的所有 HTTPS 請求均處於未經驗證的狀態。在企業網路、代理伺服器或公用 Wi-Fi 環境中，極易遭受中間人攻擊 (Man-in-the-Middle, MITM)，甚至導致傳輸的 Bearer Token 被截獲。
- **標準修正方案**：
  採用 Python 預設的標準安全憑證上下文 `ssl.create_default_context()`，並搭配 `certifi` 提供之最新 CA 憑證包。
```python
import certifi
import ssl

self.ctx = ssl.create_default_context(cafile=certifi.where())
```

---

#### 問題 P1-2：本機磁碟快取缺乏原子寫入與檔案鎖定保護 (Race Condition & Lock Failure)
- **具體位置**：
  - [uanalyze_client.py:292, 739, 794](file:///C:/Users/user/Desktop/UAnalyze/uanalyze-mcp/uanalyze_client.py#L739)
  - [uanalyze_commodity_tracker.py:329](file:///C:/Users/user/Desktop/UAnalyze/uanalyze-mcp/uanalyze_commodity_tracker.py#L329)
  - [uanalyze_screener.py:215](file:///C:/Users/user/Desktop/UAnalyze/uanalyze-mcp/uanalyze_screener.py#L215)
- **當前寫法的危害分析**：
  直接使用 `with open(cache_file, "w") as f: json.dump(...)` 寫入快取，且外圍僅用裸 `except Exception: pass` 靜默吞掉錯誤。
  在 Windows 系統中，當多個 MCP 請求並發，或 `ThreadPoolExecutor` 同時有多條執行緒嘗試讀寫同一個快取檔案時，將引發 Windows 檔案鎖定衝突 (`PermissionError: [Errno 13]`)。若進程在寫入中途遭中斷，更會產生空檔案或殘缺的 JSON，導致後續讀取時發生 `json.decoder.JSONDecodeError`，快取永久損壞。
- **標準修正方案**：
  實作原子化寫入 (Atomic Write)：先寫入同目錄下的暫存檔（`.tmp`），再使用具備原子性的 `os.replace()` 替換目標檔案。
```python
import tempfile
import os

def atomic_write_json(file_path: Path, data: dict):
    file_path.parent.mkdir(parents=True, exist_ok=True)
    temp_file = file_path.with_suffix(f".tmp.{os.getpid()}")
    try:
        with open(temp_file, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_file, file_path)
    except Exception as e:
        if temp_file.exists():
            try: temp_file.unlink()
            except OSError: pass
        raise e
```

---

#### 問題 P1-3：快取過期機制 (TTL) 混亂且部分永久失效
- **具體位置**：
  - [uanalyze_client.py:263](file:///C:/Users/user/Desktop/UAnalyze/uanalyze-mcp/uanalyze_client.py#L263) (`get_comparison_pool`)
  - [uanalyze_client.py:776](file:///C:/Users/user/Desktop/UAnalyze/uanalyze-mcp/uanalyze_client.py#L776) (`get_transcript_detail`)
  - [uanalyze_commodity_tracker.py:177](file:///C:/Users/user/Desktop/UAnalyze/uanalyze-mcp/uanalyze_commodity_tracker.py#L177) (TTL: 4h)
  - [uanalyze_screener.py:19](file:///C:/Users/user/Desktop/UAnalyze/uanalyze-mcp/uanalyze_screener.py#L19) (TTL: 12h)
- **當前寫法的危害分析**：
  - `get_comparison_pool` 寫入 `cache/pools/{stock_code}.json` 之後，讀取時**完全沒有檢查時間戳記**。這意味著一旦寫入快取，這檔股票的同業清單將**永久不再從遠端更新**！若上市公司轉換產業別或官方調整同儕，本地端將永遠維持舊數據。
  - 各模組各自維護自己的 `CACHE_DIR` 與硬編碼的過期秒數（有的 4 小時、有的 6 小時、有的 12 小時），快取管理極其零散。
- **標準修正方案**：
  建立集中統一的 `CacheManager`，對所有快取類型設定一致的 TTL 規範與無效化（Invalidate）機制。

---

#### 問題 P1-4：每次 MCP 工具調用皆重新啟動 Python 直譯器 (Process Overhead)
- **具體位置**：
  - [server.js:306](file:///C:/Users/user/Desktop/UAnalyze/uanalyze-mcp/server.js#L306)
- **當前寫法的危害分析**：
  Node.js 每接到一次 JSON-RPC 請求，就透過 `spawn('python', ['-c', code])` 啟動一個全新的 Python 直譯器進程。直譯器冷啟動、導入 `urllib`、`ssl`、`json`、`re`、解析環境變數與類別初始化，每次需耗費 200ms~400ms 的無謂開銷，且無法維持 HTTP 連線池 (Connection Pool Keep-Alive)。
- **標準修正方案**：
  改為**常駐子進程架構**（Long-running Python worker daemon via Stdio RPC），或直接使用 Python 官方 MCP SDK (`mcp`) 撰寫純 Python MCP Server，去除 Node.js 轉接膠水層。

---

#### 問題 P1-5：HTTP 請求缺乏健全的重試機制與備援端點 (Protocol Fragility)
- **具體位置**：
  - [uanalyze_client.py:45-51](file:///C:/Users/user/Desktop/UAnalyze/uanalyze-mcp/uanalyze_client.py#L45-L51)
  - [uanalyze_commodity_tracker.py:186](file:///C:/Users/user/Desktop/UAnalyze/uanalyze-mcp/uanalyze_commodity_tracker.py#L186)
- **當前寫法的危害分析**：
  - `uanalyze_client.py` 遇到 `urllib.error.HTTPError`（例如 429 Too Many Requests、502 Bad Gateway、504 Gateway Timeout）時，直接返回錯誤字典，完全不進行重試；只有在一般的未知 `Exception` 才會 sleep 1.0 秒重試，這與網路韌性最佳實踐完全相反。
  - 原物料行情僅依賴 Yahoo Finance v8 Chart API，一旦 Yahoo 端點要求 Crumb 驗證或實施嚴格 IP 速率限制，整個原物料追蹤與毛利率敏感度模組將全面癱瘓，缺乏第二數據源（如 FRED 或 Stooq）。

---

### [P2 重構與現代化建議]

#### 問題 P2-1：重複造輪子 (DRY 原則破壞)
- **具體位置**：
  - [uanalyze_screener.py:130](file:///C:/Users/user/Desktop/UAnalyze/uanalyze-mcp/uanalyze_screener.py#L130) 與 [uanalyze_reporter.py:11](file:///C:/Users/user/Desktop/UAnalyze/uanalyze-mcp/uanalyze_reporter.py#L11)：相同的 `_extract_metric` 邏輯重複出現。
  - [uanalyze_client.py:10](file:///C:/Users/user/Desktop/UAnalyze/uanalyze-mcp/uanalyze_client.py#L10) 與 [server.js:7](file:///C:/Users/user/Desktop/UAnalyze/uanalyze-mcp/server.js#L7)：手動用字串切割解析 `.env` 檔案。
  - [uanalyze_peer_analyzer.py:9](file:///C:/Users/user/Desktop/UAnalyze/uanalyze-mcp/uanalyze_peer_analyzer.py#L9) 與 [uanalyze_screener.py:10](file:///C:/Users/user/Desktop/UAnalyze/uanalyze-mcp/uanalyze_screener.py#L10)：重複設置 Windows UTF-8 stdout。
- **重構建議**：
  提取共用底層模組 `uanalyze_common.py`，集中處理環境載入、標準輸出編碼、數值提取等通用工具函式。

#### 問題 P2-2：跨模組透過磁碟快取隱性耦合 (Tight Coupling via Cache Files)
- **具體位置**：
  - `uanalyze_peer_analyzer.py` 行 170-177：直接嘗試讀取 `cache/factors/{stock_code}.json`。
  - `uanalyze_commodity_tracker.py` 行 416-427：直接嘗試讀取 `cache/factors/{stock_code}.json`。
- **重構建議**：
  模組之間應透過明確的 Service Interface 或 Data Provider 互動，而非私下讀取其他模組在磁碟產生的 JSON 快取檔案。一旦快取目錄調整或欄位重構，將引發跨模組連鎖破壞。

#### 問題 P2-3：採用現代化 HTTP 客戶端 (Modern Python HTTP Client)
- **當前狀態**：
  仍在使用 Python 2 時代風格的 `urllib.request`。
- **重構建議**：
  改用現代化的 `httpx` 或 `requests`，天然享有 TCP/TLS 連線池復用、自動重定向、自帶超時防護與更好的例外分級體系。

---

## 總結與落實修復路線圖

| 優先級 | 項目 | 預期成效 |
| :---: | :--- | :--- |
| **P0** | 徹底拔除 `uanalyze_client.py`、`uanalyze_peer_analyzer.py`、`uanalyze_commodity_tracker.py` 的寫死 mock 字典 | 恢復 100% 真實數據純度，杜絕假數據誤導 |
| **P0** | 重構 `server.js` 與 Python 通訊，封堵 Python 代碼注入漏洞 | 消滅 RCE 遠端執行漏洞，保障系統安全 |
| **P0** | 將 GIDP Token 移出程式碼，納入環境變數管理 | 杜絕敏感金鑰洩漏風險 |
| **P1** | 恢復正規 TLS/SSL 憑證校驗，移除未驗證上下文 | 阻斷中間人攻擊與流量劫持 |
| **P1** | 引進 `atomic_write_json` 解決快取並發衝突與損毀問題 | 確保高並發與多進程下的檔案完整性 |
| **P1** | 為所有快取實施統一 TTL 機制，修復永遠不更新問題 | 確保上市櫃資料具備有效時效性 |
| **P2** | 模組解耦與提取共用工具庫 `uanalyze_common.py` | 提升代碼衛生，降低維護複雜度 |

以上審計報告已正式落地並建檔於專案目錄。
