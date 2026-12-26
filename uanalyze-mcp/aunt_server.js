// UAnalyze 阿姨版精簡 MCP 伺服器（純公開資料、零私有工具、跨平台防呆）
// 只暴露 8 支阿姨日常問台股專用白話工具，完全藏起持股／優分析共識／對帳單／發佈等私人工具。
const { spawn } = require('child_process');
const path = require('path');
const readline = require('readline');

const rl = readline.createInterface({
  input: process.stdin,
  output: process.stdout,
  terminal: false
});

const TOOLS = [
  {
    name: "aunt_find_stock",
    description: "用中文股名、簡稱或代號查詢正確台股代號（例如「台積電」「鴻海」「0056」）；找不到或打錯字時直接說找不到並列出最相近的股票。",
    inputSchema: {
      type: "object",
      properties: {
        query: { type: "string", description: "股票中文名稱、簡稱或數字代號，例如 '台積電'、'鴻海'、'2330'、'0056'" }
      },
      required: ["query"]
    }
  },
  {
    name: "aunt_stock_check",
    description: "查詢單一台股或 ETF 的白話體檢摘要（貴不貴、賺不賺錢、外資買賣、正方優點、反方風險與後續觀察重點；ETF 自動切換 ETF 專用檢視，不拿公司毛利率硬比；皆附資料日期與合規免責聲明）。也支援一次查詢最多 30 檔（query 用逗號／頓號／換行分隔，或傳 queries 陣列），一次回傳每檔精簡結論、資料日期與好壞各一點。",
    inputSchema: {
      type: "object",
      properties: {
        query: { type: "string", description: "單一股票名稱或代號，或以逗號／頓號／換行分隔最多 30 檔（例如 '台積電' 或 '2330, 2317, 2891'）" },
        queries: { type: "array", items: { type: "string" }, description: "選填：多檔股票名稱或代號清單（最多 30 檔）" }
      }
    }
  },
  {
    name: "aunt_chips_check",
    description: "查詢個股或 ETF 最近外資、投信、自營商（最近 1／5／20 個交易日，缺報或停牌時限制顯示）買賣超張數、外資連續買賣天數與大戶持股比例。",
    inputSchema: {
      type: "object",
      properties: {
        query: { type: "string", description: "股票中文名稱、簡稱或數字代號，例如 '鴻海'、'2317'" }
      },
      required: ["query"]
    }
  },
  {
    name: "aunt_dividend_info",
    description: "查詢股票或 ETF 的除息日預告、近兩年歷史除息紀錄與參考殖利率；若本機查不到股利發放日（入帳日）會明確直說查不到並告訴使用者去哪裡查。",
    inputSchema: {
      type: "object",
      properties: {
        query: { type: "string", description: "股票中文名稱、簡稱或數字代號，例如 '0056'、'台積電'" }
      },
      required: ["query"]
    }
  },
  {
    name: "aunt_realtime_price",
    description: "即時連線台灣證交所／櫃買官方查詢最新成交價或最近一個交易日收盤價與漲跌幅（收盤需已核對官方日報價差）。",
    inputSchema: {
      type: "object",
      properties: {
        query: { type: "string", description: "股票中文名稱、簡稱或數字代號，例如 '台積電'、'2330'" }
      },
      required: ["query"]
    }
  },
  {
    name: "aunt_market_weather",
    description: "查詢台灣大盤白話天氣報告（加權指數點數、距高點回檔幅度、國發會景氣燈號、美債利率、恐慌指數與市場溫度；若資料庫為空或過期會直接提醒）。",
    inputSchema: {
      type: "object",
      properties: {}
    }
  },
  {
    name: "aunt_compare_stocks",
    description: "兩檔並排比較，含近 5、20 交易日外資，普通公司列單月與累計營收年增，ETF 含息需有基期及權息資料（例如「0050 跟 0056」「奇鋐跟雙鴻」；ETF 自動用含息漲跌與外資動向對照，絕不拿公司毛利率亂比）。",
    inputSchema: {
      type: "object",
      properties: {
        stock_a: { type: "string", description: "第一檔股票名稱或代號" },
        stock_b: { type: "string", description: "第二檔股票名稱或代號" }
      },
      required: ["stock_a", "stock_b"]
    }
  },
  {
    name: "aunt_check_data_status",
    description: "檢查本機台股資料庫目前最新收盤日、月營收期別、季報期別與上次自動更新是否成功。",
    inputSchema: {
      type: "object",
      properties: {}
    }
  }
];

function resolvePythonBin() {
  return process.env.UANALYZE_PYTHON || process.env.PYTHON || (process.platform === 'win32' ? 'python' : 'python3');
}

function runAuntPython(toolName, argsObj) {
  return new Promise((resolve) => {
    const pythonBin = resolvePythonBin();
    // 強制隔離：絕不讀 .env、不讀 Windows Credential Manager、不啟用優分析遠端存取
    const safeEnv = {
      ...process.env,
      PYTHONUTF8: '1',
      PYTHONIOENCODING: 'utf-8',
      UANALYZE_DOTENV: '0',
      UANALYZE_WINCRED: '0',
      UANALYZE_REMOTE_ENABLED: '0',
    };
    delete safeEnv.UANALYZE_TOKEN;
    delete safeEnv.UANALYZE_GIDP_TOKEN;
    delete safeEnv.UANALYZE_AUNT_MCP_TOKEN;
    delete safeEnv.TELEGRAM_CREDENTIAL_SOURCE;
    delete safeEnv.FRED_API_KEY;
    delete safeEnv.TELEGRAM_BOT_TOKEN;
    delete safeEnv.TELEGRAM_CHAT_ID;
    delete safeEnv.GEMINI_API_KEY;

    const py = spawn(pythonBin, ['-X', 'utf8', '-m', 'holdings.aunt_edition', '--mcp-stdin'], {
      cwd: __dirname,
      env: safeEnv
    });
    let out = '';
    let err = '';
    let settled = false;
    const done = (val) => {
      if (!settled) {
        settled = true;
        resolve(val);
      }
    };
    py.stdout.setEncoding('utf8');
    py.stderr.setEncoding('utf8');
    py.stdout.on('data', d => out += d);
    py.stderr.on('data', d => err += d);
    py.on('error', (spawnErr) => {
      done({ error: `無法啟動 Python（${pythonBin}）：${spawnErr.message}。請確認已安裝 Python 3.11 以上。` });
    });
    py.on('close', (code) => {
      if (code !== 0 && !out) {
        done({ error: err || `Python 執行異常結束（代碼 ${code}）` });
      } else {
        try {
          done(JSON.parse(out));
        } catch (_e) {
          done({ text: out || err });
        }
      }
    });

    py.stdin.write(JSON.stringify({ tool: toolName, args: argsObj || {} }));
    py.stdin.end();
  });
}

rl.on('line', async (line) => {
  if (!line.trim()) return;
  let reqId = null;
  try {
    const msg = JSON.parse(line);
    const { id, method, params } = msg;
    reqId = id !== undefined ? id : null;

    if (method === 'initialize') {
      process.stdout.write(JSON.stringify({
        jsonrpc: "2.0",
        id,
        result: {
          protocolVersion: "2024-11-05",
          serverInfo: { name: "uanalyze-aunt-mcp", version: "1.0.0" },
          capabilities: { tools: {} }
        }
      }) + '\n');
    } else if (method === 'notifications/initialized') {
      // 握手完成
    } else if (method === 'tools/list') {
      process.stdout.write(JSON.stringify({
        jsonrpc: "2.0",
        id,
        result: { tools: TOOLS }
      }) + '\n');
    } else if (method === 'tools/call') {
      const { name, arguments: args } = params || {};
      const matched = TOOLS.find(t => t.name === name);
      if (!matched) {
        process.stdout.write(JSON.stringify({
          jsonrpc: "2.0",
          id,
          error: { code: -32601, message: `阿姨版未提供工具：${name}` }
        }) + '\n');
        return;
      }
      const required = (matched.inputSchema && matched.inputSchema.required) || [];
      const provided = (args && typeof args === 'object') ? args : {};
      const missing = required.filter(f => provided[f] === undefined || provided[f] === null || String(provided[f]).trim() === '');
      if (name === 'aunt_stock_check') {
        const hasQ = typeof provided.query === 'string' && provided.query.trim() !== '';
        const hasQs = Array.isArray(provided.queries) && provided.queries.some(x => typeof x === 'string' && x.trim() !== '');
        if (!hasQ && !hasQs) missing.push('query');
      }
      if (missing.length > 0) {
        process.stdout.write(JSON.stringify({
          jsonrpc: "2.0",
          id,
          result: {
            content: [{ type: "text", text: `缺少必要參數：${missing.join(', ')}` }],
            isError: true
          }
        }) + '\n');
        return;
      }
      const result = await runAuntPython(name, provided);
      const isErr = Boolean(result && typeof result === 'object' && result.error);
      const textOut = typeof result === 'string' ? result : (result.text || JSON.stringify(result, null, 2));
      process.stdout.write(JSON.stringify({
        jsonrpc: "2.0",
        id,
        result: {
          content: [{ type: "text", text: textOut }],
          ...(isErr ? { isError: true } : {})
        }
      }) + '\n');
    }
  } catch (err) {
    if (reqId !== null) {
      process.stdout.write(JSON.stringify({
        jsonrpc: "2.0",
        id: reqId,
        error: { code: -32603, message: String(err && err.message ? err.message : err) }
      }) + '\n');
    }
  }
});
