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
    name: "uanalyze_get_valuation_metrics",
    description: "取得官方折現模型專用每股財務數據（含每股本業EPS、自由現金流、EBITDA、ROE、ROIC）",
    inputSchema: {
      type: "object",
      properties: {
        stock_code: {
          type: "string",
          description: "台股股票代號，例如 '2467' (志聖) 或 '6187' (萬潤)"
        }
      },
      required: ["stock_code"]
    }
  },
  {
    name: "uanalyze_get_consensus_revisions",
    description: "取得外資與本土法人 EPS 預估修正動態矩陣（含 2026/2027 共識平均與 30天 vs 90天修正斜率）",
    inputSchema: {
      type: "object",
      properties: {
        stock_code: {
          type: "string",
          description: "台股股票代號，例如 '2467' 或 '6274'"
        }
      },
      required: ["stock_code"]
    }
  },
  {
    name: "uanalyze_get_contract_liabilities",
    description: "取得合約負債（預收款）與每季營收之滾動對照表與佔比趨勢",
    inputSchema: {
      type: "object",
      properties: {
        stock_code: {
          type: "string",
          description: "台股股票代號，例如 '2467'"
        }
      },
      required: ["stock_code"]
    }
  },
  {
    name: "uanalyze_get_peer_pool",
    description: "取得標的之所屬產業同儕比較群體與上下游標的池",
    inputSchema: {
      type: "object",
      properties: {
        stock_code: {
          type: "string",
          description: "台股股票代號，例如 '2449'"
        }
      },
      required: ["stock_code"]
    }
  },
  {
    name: "uanalyze_calculate_dcf",
    description: "執行機構級兩階段 DCF 折現估值模型（含二維敏感度矩陣、Reverse DCF 隱含成長率逆推與終值佔比檢驗）",
    inputSchema: {
      type: "object",
      properties: {
        base_param: {
          type: "number",
          description: "每股基礎參數 (建議採用本業核心EPS或自由現金流)"
        },
        growth_1_5: {
          type: "number",
          description: "前 1~5 年複合年成長率 (%)，例如 18 或 28"
        },
        growth_6_10: {
          type: "number",
          description: "後 6~10 年複合成長率 (%)，預設 5"
        },
        discount_rate: {
          type: "number",
          description: "加權平均資金成本 WACC / 折現率 (%)，預設 10"
        },
        terminal_growth: {
          type: "number",
          description: "永續成長率 (%)，預設 2"
        },
        current_price: {
          type: "number",
          description: "當前股票價格，用於計算安全邊際與 Reverse DCF"
        }
      },
      required: ["base_param", "growth_1_5"]
    }
  },
  {
    name: "uanalyze_generate_decision_report",
    description: "一鍵產生 100% 真實數據驅動的決策評分卡或買方投委會 IC 投資備忘錄",
    inputSchema: {
      type: "object",
      properties: {
        stock_code: {
          type: "string",
          description: "台股股票代號，例如 '2449'、'2467'、'6187'、'6274'"
        },
        report_type: {
          type: "string",
          enum: ["scorecard", "institutional", "both"],
          description: "報告類型：scorecard (快速評分卡), institutional (買方投委會深度備忘錄), both (兩者皆產出)"
        },
        growth_1_5: {
          type: "number",
          description: "選填：自訂 1~5 年複合成長率 (%)"
        },
        discount_rate: {
          type: "number",
          description: "選填：自訂折現率 WACC (%)"
        },
        current_price: {
          type: "number",
          description: "選填：自訂當前股價"
        }
      },
      required: ["stock_code"]
    }
  },
  {
    name: "uanalyze_screener",
    description: "優分析全市場策略選股掃描器（作弊工具 ALT+3、訂單能見度 ALT+4、ROIC選股 ALT+5、營收快報 ALT+1、快速選股表與多因子自訂篩選）",
    inputSchema: {
      type: "object",
      properties: {
        strategy: {
          type: "string",
          enum: ["cheat_tool", "order_visibility", "roic_growth", "revenue_flash", "quick_screener", "custom"],
          description: "選股策略模式：cheat_tool (作弊工具 ALT+3: 存銷比見頂反轉+訂單轉正), order_visibility (訂單能見度 ALT+4: 合約負債季增>15%), roic_growth (ROIC選股 ALT+5: ROIC>10%+法人上修), revenue_flash (營收快報 ALT+1: 合約負債>10%+ROE>12%), quick_screener (快速選股表), custom (自訂多因子)"
        },
        stock_pool: {
          type: "string",
          description: "選填：股票池類型，預設 'focus' (核心25檔龍頭池)，亦可填 'all' (全市場上市櫃) 或自訂代號如 '2467,6187,6274'"
        },
        min_contract_liabilities_growth_qoq: {
          type: "number",
          description: "選填：合約負債季增率下限 (%)"
        },
        min_revision_slope: {
          type: "number",
          description: "選填：法人 30 天 vs 90 天上修斜率下限 (%)"
        },
        min_roe: {
          type: "number",
          description: "選填：股東權益報酬率 ROE 下限 (%)"
        },
        min_roic: {
          type: "number",
          description: "選填：資本回報率 ROIC 下限 (%)"
        },
        require_inventory_reversal: {
          type: "boolean",
          description: "選填：是否強制要求存銷比見頂反轉"
        }
      }
    }
  },
  {
    name: "uanalyze_peer_matrix",
    description: "同業橫斷面比價矩陣與財報熱圖（含 Cross-Sectional 比價矩陣、毛利率 vs 存貨週轉率四象限定位、杜邦三因子族群散佈、存貨五大細項一階與二階斜率追蹤）",
    inputSchema: {
      type: "object",
      properties: {
        stock_code: {
          type: "string",
          description: "台股股票代號，例如 '2467' (志聖)、'6187' (萬潤)、'3017' (奇鋐)"
        },
        max_peers: {
          type: "number",
          description: "選填：最多對比同業數量，預設 5"
        },
        format: {
          type: "string",
          enum: ["markdown", "json"],
          description: "選填：輸出格式，預設 'markdown'"
        }
      },
      required: ["stock_code"]
    }
  },
  {
    name: "uanalyze_analyze_transcript",
    description: "優分析法說會逐字稿 NLP 與管理層指引分析引擎（含資本支出 CAPEX 展望、訂單能見度、多空語意情緒 Bullish/Bearish/Neutral 與信心指數評分、CoWoS/液冷/ASIC/車用/庫存週期關鍵字強度追蹤、法人問答 Q&A 提煉與供應鏈外溢連動）",
    inputSchema: {
      type: "object",
      properties: {
        stock_code: {
          type: "string",
          description: "股票代號，例如 '2330' (台積電)、'3017' (奇鋐)、'2467' (志聖)、'6187' (萬潤)、'NVDA' (輝達)"
        },
        transcript_id: {
          type: "string",
          description: "選填：指定之法說會逐字稿 ID (留空則自動載入最新一季)"
        },
        custom_text: {
          type: "string",
          description: "選填：自訂法說會逐字稿文字或外部會議摘要"
        },
        format: {
          type: "string",
          enum: ["markdown", "json"],
          description: "選填：輸出格式，預設 'markdown'"
        }
      },
      required: ["stock_code"]
    }
  },
  {
    name: "uanalyze_get_commodity_trends",
    description: "優分析全球關鍵原物料行情監控（含紐約期銅、黃金、白銀、鋁、WTI/布蘭特原油、天然氣、鈀金、白金、錫產業即時行情、近30/90天斜率、歷史1年分位點與趨勢研判）",
    inputSchema: {
      type: "object",
      properties: {
        commodities: {
          type: "string",
          description: "選填：原物料代碼，例如 'COPPER'、'GOLD'、'SILVER'、'ALUMINUM'、'OIL_WTI' 或逗號分隔 'COPPER,GOLD,OIL_WTI'，留空則追蹤全清單"
        },
        force_refresh: {
          type: "boolean",
          description: "選填：是否強制穿透重新抓取最新線上行情，預設 false (使用快取)"
        },
        format: {
          type: "string",
          enum: ["markdown", "json"],
          description: "選填：輸出格式，預設 'markdown'"
        }
      }
    }
  },
  {
    name: "uanalyze_calculate_margin_sensitivity",
    description: "原物料價格波動對個股/產業毛利率成本敏感度連動模型（輸出銷貨成本COGS結構拆解、二維敏感度矩陣、實際30/90天趨勢衝擊與抗震防禦力評級）",
    inputSchema: {
      type: "object",
      properties: {
        stock_code: {
          type: "string",
          description: "選填：台股股票代號，例如 '3017' (奇鋐)、'3324' (雙鴻)、'2351' (順德)、'3533' (嘉澤)、'2383' (台光電)、'2467' (志聖)"
        },
        industry_name: {
          type: "string",
          description: "選填：產業名稱，例如 '散熱模組'、'導線架'、'連接器與線束'、'CCL與PCB'、'被動元件'、'特用化學與塑化'"
        },
        commodity: {
          type: "string",
          description: "選填：連動關鍵原物料代碼，例如 'COPPER'、'GOLD'、'SILVER'、'ALUMINUM'、'OIL_WTI'"
        },
        base_margin: {
          type: "number",
          description: "選填：自訂基準毛利率 (%)，未指定則自動由個股最新財報或產業常模代入"
        },
        material_ratio: {
          type: "number",
          description: "選填：原材料佔營業成本比重 (0.0~1.0)，例如 0.65 代表 65%"
        },
        commodity_weight: {
          type: "number",
          description: "選填：關鍵原物料佔總原料比重 (0.0~1.0)，例如 0.40 代表 40%"
        },
        pass_through_rate: {
          type: "number",
          description: "選填：客戶成本轉嫁能力 (0.0~1.0)，例如 0.50 代表 50%"
        },
        format: {
          type: "string",
          enum: ["markdown", "json"],
          description: "選填：輸出格式，預設 'markdown'"
        }
      }
    }
  }
];

function runPythonSnippet(code) {
  return new Promise((resolve) => {
    const py = spawn('python', ['-c', code], {
      cwd: __dirname,
      env: { ...process.env, PYTHONIOENCODING: 'utf-8' }
    });
    let out = '';
    let err = '';
    py.stdout.on('data', d => out += d.toString('utf8'));
    py.stderr.on('data', d => err += d.toString('utf8'));
    py.on('close', code => {
      if (code !== 0 && !out) {
        resolve({ error: err || `Process exited with code ${code}` });
      } else {
        try {
          resolve(JSON.parse(out));
        } catch (e) {
          resolve({ text: out || err });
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
            version: "2.0.0"
          },
          capabilities: {
            tools: {}
          }
        }
      };
      process.stdout.write(JSON.stringify(resp) + '\n');
    } else if (method === 'notifications/initialized') {
      // 握手確認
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

      let pyCode = '';
      if (name === 'uanalyze_get_valuation_metrics') {
        pyCode = `
import json, sys
from uanalyze_client import UAnalyzeClient
c = UAnalyzeClient()
res = c.get_per_share_valuation("${args.stock_code}")
print(json.dumps(res, ensure_ascii=False))
`;
      } else if (name === 'uanalyze_get_consensus_revisions') {
        pyCode = `
import json, sys
from uanalyze_client import UAnalyzeClient
c = UAnalyzeClient()
res = c.get_consensus_revisions("${args.stock_code}")
print(json.dumps(res, ensure_ascii=False))
`;
      } else if (name === 'uanalyze_get_contract_liabilities') {
        pyCode = `
import json, sys
from uanalyze_client import UAnalyzeClient
c = UAnalyzeClient()
res = c.get_contract_liabilities("${args.stock_code}")
print(json.dumps(res, ensure_ascii=False))
`;
      } else if (name === 'uanalyze_get_peer_pool') {
        pyCode = `
import json, sys
from uanalyze_client import UAnalyzeClient
c = UAnalyzeClient()
res = c.get_comparison_pool("${args.stock_code}")
print(json.dumps(res, ensure_ascii=False))
`;
      } else if (name === 'uanalyze_calculate_dcf') {
        pyCode = `
import json, sys
from uanalyze_client import UAnalyzeClient
c = UAnalyzeClient()
res = c.calculate_advanced_dcf(
    base_param=${args.base_param},
    growth_1_5=${args.growth_1_5},
    growth_6_10=${args.growth_6_10 || 5.0},
    discount_rate=${args.discount_rate || 10.0},
    terminal_growth=${args.terminal_growth || 2.0},
    current_price=${args.current_price || 'None'}
)
print(json.dumps(res, ensure_ascii=False))
`;
      } else if (name === 'uanalyze_generate_decision_report') {
        const type = args.report_type || 'both';
        const growth = args.growth_1_5 ? args.growth_1_5 : 'None';
        const discount = args.discount_rate ? args.discount_rate : '10.0';
        const price = args.current_price ? args.current_price : 'None';
        pyCode = `
import sys
from uanalyze_reporter import UAnalyzeReporter
r = UAnalyzeReporter()
out = []
if "${type}" in ["scorecard", "both"]:
    out.append(r.generate_scorecard("${args.stock_code}", custom_growth_1_5=${growth}, custom_discount=${discount}, current_price=${price}))
if "${type}" in ["institutional", "both"]:
    out.append(r.generate_institutional_report("${args.stock_code}", custom_growth_1_5=${growth}, custom_discount=${discount}, current_price=${price}))
print("\\n\\n" + "\\n\\n".join(out))
`;
      } else if (name === 'uanalyze_screener') {
        const strategy = args.strategy || 'cheat_tool';
        const pool = args.stock_pool || 'focus';
        const c_growth = args.min_contract_liabilities_growth_qoq !== undefined ? args.min_contract_liabilities_growth_qoq : 'None';
        const r_slope = args.min_revision_slope !== undefined ? args.min_revision_slope : 'None';
        const r_roe = args.min_roe !== undefined ? args.min_roe : 'None';
        const r_roic = args.min_roic !== undefined ? args.min_roic : 'None';
        const req_rev = args.require_inventory_reversal ? 'True' : 'False';

        pyCode = `
import sys
from uanalyze_screener import UAnalyzeScreener
s = UAnalyzeScreener()
res = s.screen_stocks(
    strategy="${strategy}",
    min_contract_liabilities_growth_qoq=${c_growth},
    min_revision_slope=${r_slope},
    min_roe=${r_roe},
    min_roic=${r_roic},
    require_inventory_reversal=${req_rev},
    stock_pool_type="${pool}"
)
print(s.generate_markdown_report(res))
`;
      } else if (name === 'uanalyze_peer_matrix') {
        const maxPeers = args.max_peers || 5;
        const fmt = args.format || 'markdown';
        pyCode = `
import sys, json
from uanalyze_peer_analyzer import UAnalyzePeerAnalyzer
analyzer = UAnalyzePeerAnalyzer()
res = analyzer.generate_peer_matrix("${args.stock_code}", max_peers=${maxPeers})
if "${fmt}" == "json":
    print(json.dumps(res, ensure_ascii=False))
else:
    print(analyzer.format_markdown_report(res))
`;
      } else if (name === 'uanalyze_analyze_transcript') {
        const tid = args.transcript_id ? `"${args.transcript_id}"` : 'None';
        const txt = args.custom_text ? JSON.stringify(args.custom_text) : 'None';
        const fmt = args.format || 'markdown';
        pyCode = `
import sys, json
from uanalyze_transcript_analyzer import UAnalyzeTranscriptAnalyzer
analyzer = UAnalyzeTranscriptAnalyzer()
res = analyzer.analyze_full_transcript("${args.stock_code}", transcript_id=${tid}, custom_text=${txt})
if "${fmt}" == "json":
    print(json.dumps(res, ensure_ascii=False))
else:
    print(analyzer.format_markdown_report(res))
`;
      } else if (name === 'uanalyze_get_commodity_trends') {
        const commList = args.commodities ? JSON.stringify(args.commodities.split(',').map(s => s.trim().toUpperCase())) : 'None';
        const refresh = args.force_refresh ? 'True' : 'False';
        const fmt = args.format || 'markdown';
        pyCode = `
import sys, json
from uanalyze_commodity_tracker import CommodityTracker
tracker = CommodityTracker()
res = tracker.get_all_commodity_trends(keys=${commList}, force_refresh=${refresh})
if "${fmt}" == "json":
    print(json.dumps(res, ensure_ascii=False))
else:
    print(tracker.format_trends_markdown(res))
`;
      } else if (name === 'uanalyze_calculate_margin_sensitivity') {
        const stock = args.stock_code ? `"${args.stock_code}"` : 'None';
        const ind = args.industry_name ? `"${args.industry_name}"` : 'None';
        const comm = args.commodity ? `"${args.commodity.toUpperCase()}"` : 'None';
        const baseMg = args.base_margin !== undefined ? args.base_margin : 'None';
        const matRatio = args.material_ratio !== undefined ? args.material_ratio : 'None';
        const commWeight = args.commodity_weight !== undefined ? args.commodity_weight : 'None';
        const passRate = args.pass_through_rate !== undefined ? args.pass_through_rate : 'None';
        const fmt = args.format || 'markdown';
        pyCode = `
import sys, json
from uanalyze_commodity_tracker import MarginSensitivityModel
model = MarginSensitivityModel()
res = model.calculate_sensitivity(
    stock_code=${stock},
    industry_name=${ind},
    commodity=${comm},
    base_margin=${baseMg},
    material_ratio=${matRatio},
    commodity_weight=${commWeight},
    pass_through_rate=${passRate}
)
if "${fmt}" == "json":
    print(json.dumps(res, ensure_ascii=False))
else:
    print(model.format_sensitivity_markdown(res))
`;
      } else {
        const resp = {
          jsonrpc: "2.0",
          id,
          error: { code: -32601, message: `Tool not found: ${name}` }
        };
        process.stdout.write(JSON.stringify(resp) + '\n');
        return;
      }

      const result = await runPythonSnippet(pyCode);
      const textOutput = typeof result === 'string' ? result : (result.text ? result.text : JSON.stringify(result, null, 2));
      const resp = {
        jsonrpc: "2.0",
        id,
        result: {
          content: [{ type: "text", text: textOutput }]
        }
      };
      process.stdout.write(JSON.stringify(resp) + '\n');
    }
  } catch (err) {
    // 忽略格式錯誤
  }
});
