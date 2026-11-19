const { spawn } = require('child_process');
const path = require('path');
const readline = require('readline');
const fs = require('fs');

// 讀取 .env 中的 token
function loadEnv() {
  const envPath = path.join(__dirname, '..', '.env');
  if (fs.existsSync(envPath)) {
    const lines = fs.readFileSync(envPath, 'utf8').split('\n');
    for (const line of lines) {
      const trimmed = line.trim();
      if (trimmed && !trimmed.startsWith('#') && trimmed.includes('=')) {
        const [k, ...v] = trimmed.split('=');
        process.env[k.trim()] = v.join('=').trim();
      }
    }
  }
}
loadEnv();

const rl = readline.createInterface({
  input: process.stdin,
  output: process.stdout,
  terminal: false
});

const TOOLS = [
  {
    name: "uanalyze_get_stock_guide",
    description: "取得優分析個股 3 階段 20 步深度導航指南（含產品線拆解、資本支出、客戶集中度、法人上修下修記錄）",
    inputSchema: {
      type: "object",
      properties: {
        stock_code: {
          type: "string",
          description: "台股股票代號，例如 '2449' (京元電) 或 '2467' (志聖)"
        }
      },
      required: ["stock_code"]
    }
  },
  {
    name: "uanalyze_calculate_dcf",
    description: "執行優分析兩階段 DCF 折現估值模型（試算每股合理價、股價隱含成長率、安全邊際與上檔空間）",
    inputSchema: {
      type: "object",
      properties: {
        base_param: {
          type: "number",
          description: "每股基礎參數 (本業EPS或自由現金流)"
        },
        growth_1_5: {
          type: "number",
          description: "前 1~5 年複合年成長率 (%)，例如 15 或 25"
        },
        growth_6_10: {
          type: "number",
          description: "後 6~10 年複合成長率 (%)，通常保守設 3~5"
        },
        discount_rate: {
          type: "number",
          description: "折現率/長期預期年化報酬率 (%)，預設 10"
        },
        terminal_growth: {
          type: "number",
          description: "永續成長率 (%)，預設 2"
        },
        current_price: {
          type: "number",
          description: "當前股票價格，用於計算潛在報酬空間與評級"
        }
      },
      required: ["base_param", "growth_1_5", "growth_6_10"]
    }
  },
  {
    name: "uanalyze_generate_decision_report",
    description: "一鍵產生優分析雙循環量化投資決策報告（支援快速評分卡與機構級深度實戰報告）",
    inputSchema: {
      type: "object",
      properties: {
        stock_code: {
          type: "string",
          description: "台股股票代號，例如 '2449' 或 '2467'"
        },
        report_type: {
          type: "string",
          enum: ["scorecard", "institutional", "both"],
          description: "報告類型：scorecard (快速評分卡), institutional (機構級深度報告), both (兩者皆產出)"
        },
        growth_1_5: {
          type: "number",
          description: "選填：自訂 1~5 年成長率 (%)"
        }
      },
      required: ["stock_code"]
    }
  }
];

function runPythonHelper(scriptName, args) {
  return new Promise((resolve, reject) => {
    const scriptPath = path.join(__dirname, scriptName);
    const py = spawn('python', [scriptPath, ...args], {
      env: { ...process.env, PYTHONIOENCODING: 'utf-8' }
    });

    let stdout = '';
    let stderr = '';

    py.stdout.on('data', (d) => { stdout += d.toString('utf8'); });
    py.stderr.on('data', (d) => { stderr += d.toString('utf8'); });

    py.on('close', (code) => {
      if (code !== 0) {
        resolve({ error: `Python process exited with code ${code}: ${stderr}` });
      } else {
        try {
          resolve(JSON.parse(stdout));
        } catch (e) {
          resolve({ text: stdout });
        }
      }
    });
  });
}

// 處理 JSON-RPC 訊息
rl.on('line', async (line) => {
  if (!line.trim()) return;
  try {
    const msg = JSON.parse(line);
    const { id, method, params } = msg;

    if (method === 'initialize') {
      const resp = {
        jsonrpc: "2.0",
        id,
        result: {
          protocolVersion: "2024-11-05",
          serverInfo: {
            name: "uanalyze-mcp",
            version: "1.0.0"
          },
          capabilities: {
            tools: {}
          }
        }
      };
      process.stdout.write(JSON.stringify(resp) + '\n');
    } else if (method === 'notifications/initialized') {
      // 握手確認，不需回傳
    } else if (method === 'tools/list') {
      const resp = {
        jsonrpc: "2.0",
        id,
        result: {
          tools: TOOLS
        }
      };
      process.stdout.write(JSON.stringify(resp) + '\n');
    } else if (method === 'tools/call') {
      const { name, arguments: args } = params;
      let toolResult = null;

      if (name === 'uanalyze_get_stock_guide') {
        const clientPy = path.join(__dirname, 'uanalyze_client.py');
        const code = `
import json, sys
from uanalyze_client import UAnalyzeClient
c = UAnalyzeClient()
res = c.get_stock_guide("${args.stock_code}")
print(json.dumps(res, ensure_ascii=False))
`;
        const py = spawn('python', ['-c', code], {
          cwd: __dirname,
          env: { ...process.env, PYTHONIOENCODING: 'utf-8' }
        });
        let out = '';
        py.stdout.on('data', d => out += d.toString('utf8'));
        py.on('close', () => {
          const resp = {
            jsonrpc: "2.0",
            id,
            result: {
              content: [{ type: "text", text: out }]
            }
          };
          process.stdout.write(JSON.stringify(resp) + '\n');
        });
        return;
      } else if (name === 'uanalyze_calculate_dcf') {
        const code = `
import json, sys
from uanalyze_client import UAnalyzeClient
c = UAnalyzeClient()
res = c.calculate_dcf(
    base_param=${args.base_param},
    growth_1_5=${args.growth_1_5},
    growth_6_10=${args.growth_6_10},
    discount_rate=${args.discount_rate || 10.0},
    terminal_growth=${args.terminal_growth || 2.0},
    current_price=${args.current_price || 'None'}
)
print(json.dumps(res, ensure_ascii=False))
`;
        const py = spawn('python', ['-c', code], {
          cwd: __dirname,
          env: { ...process.env, PYTHONIOENCODING: 'utf-8' }
        });
        let out = '';
        py.stdout.on('data', d => out += d.toString('utf8'));
        py.on('close', () => {
          const resp = {
            jsonrpc: "2.0",
            id,
            result: {
              content: [{ type: "text", text: out }]
            }
          };
          process.stdout.write(JSON.stringify(resp) + '\n');
        });
        return;
      } else if (name === 'uanalyze_generate_decision_report') {
        const type = args.report_type || 'both';
        const growth = args.growth_1_5 ? args.growth_1_5 : 'None';
        const code = `
import sys
from uanalyze_reporter import UAnalyzeReporter
r = UAnalyzeReporter()
out = []
if "${type}" in ["scorecard", "both"]:
    out.append(r.generate_scorecard("${args.stock_code}", custom_growth_1_5=${growth}))
if "${type}" in ["institutional", "both"]:
    out.append(r.generate_institutional_report("${args.stock_code}"))
print("\\n\\n" + "\\n\\n".join(out))
`;
        const py = spawn('python', ['-c', code], {
          cwd: __dirname,
          env: { ...process.env, PYTHONIOENCODING: 'utf-8' }
        });
        let out = '';
        py.stdout.on('data', d => out += d.toString('utf8'));
        py.on('close', () => {
          const resp = {
            jsonrpc: "2.0",
            id,
            result: {
              content: [{ type: "text", text: out }]
            }
          };
          process.stdout.write(JSON.stringify(resp) + '\n');
        });
        return;
      }

      // 未知工具
      const resp = {
        jsonrpc: "2.0",
        id,
        error: { code: -32601, message: `Tool not found: ${name}` }
      };
      process.stdout.write(JSON.stringify(resp) + '\n');
    }
  } catch (err) {
    // 忽略格式錯誤
  }
});
