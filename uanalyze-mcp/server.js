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
          enum: ["auto_regime", "three_margins_up", "opex_flywheel", "roic_moat", "revenue_breakout", "forensic_turnaround", "cheat_tool", "order_visibility", "roic_growth", "revenue_flash", "quick_screener", "crash_rebound", "custom"],
          description: "選股策略模式：auto_regime (體制自動路由), three_margins_up (5.0 全市場三率雙升＋本業純度排雷), opex_flywheel (5.0 全市場營業費用飛輪), roic_moat (5.0 全市場高ROIC/ROE護城河), revenue_breakout (5.0 全市場月營收爆發共振), forensic_turnaround (5.0 全市場F-Score體質排雷), cheat_tool (作弊工具), order_visibility (訂單能見度), roic_growth, revenue_flash, quick_screener, crash_rebound (崩盤選股), custom (自訂多因子)"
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
  },
  {
    name: "uanalyze_get_realtime_quote",
    description: "取得台股上市 (TWSE) 與上櫃 (TPEX) 即時現貨行情 (含雙源容災、60秒快取、現價、漲跌幅、跌停判定、交易時間戳記)",
    inputSchema: {
      type: "object",
      properties: {
        stock_code: {
          type: "string",
          description: "台股股票代號，例如 '6187' (萬潤), '2330' (台積電), '2327' (國巨)"
        }
      },
      required: ["stock_code"]
    }
  },
  {
    name: "uanalyze_stock_card",
    description: "（新版主力）產出單一專家底層 × 三版本個股體檢卡（林區分類、反推 DCF 四基準、估值足球場、不確定性等級、存貨循環、證偽條件；零買賣推介禁語）",
    inputSchema: {
      type: "object",
      properties: {
        stock_code: { type: "string", description: "台股股票代號，例如 '2330'、'2308'、'6187'" },
        mode: { type: "string", enum: ["plain", "standard", "pro"], description: "呈現版本：plain（白話重點）、standard（標準散戶）、pro（專業操盤），預設 standard" },
        fetch: { type: "boolean", description: "是否先從公開來源補抓該股日 K、5 年本益比與季財報，預設 false（直接讀本機 market.db）" },
        format: { type: "string", enum: ["markdown", "json"], description: "輸出格式，預設 markdown" }
      },
      required: ["stock_code"]
    }
  },
  {
    name: "uanalyze_portfolio_review",
    description: "（新版主力）讀取最新組合 6 構面診斷、四桶行動分診、跨持股共振 X 光（有效獨立押注數 ENB）、同業公開標竿與 30 天紀律追蹤卡",
    inputSchema: {
      type: "object",
      properties: {
        portfolio: { type: "string", description: "組合名稱（預設 'default' 讀取主持股組合，亦可填 private/portfolios/<名稱>.csv 的組合名稱）" },
        format: { type: "string", enum: ["markdown", "json"], description: "輸出格式，預設 markdown" }
      }
    }
  },
  {
    name: "uanalyze_key_branches",
    description: "（新版主力）查詢個股權證小哥量化關鍵分點、隔日沖分點、買賣均價、20 日擇時能力與 1 日／20 日籌碼集中度",
    inputSchema: {
      type: "object",
      properties: {
        stock_code: { type: "string", description: "台股股票代號，例如 '2330'、'6239'" },
        format: { type: "string", enum: ["markdown", "json"], description: "輸出格式，預設 markdown" }
      },
      required: ["stock_code"]
    }
  },
  {
    name: "uanalyze_market_screen",
    description: "（5.0 主力免持股）零外網、毫秒級全市場 1,989 檔基本面策略選股與多因子篩選（支援三率雙升、營業費用飛輪、ROIC 護城河、月營收爆發、F-Score 體質排雷、本業純度隔離業外灌水，自動附 ±20% 梯度與 Near-Misses 遺珠診斷）",
    inputSchema: {
      type: "object",
      properties: {
        strategy: {
          type: "string",
          enum: ["custom", "three_margins_up", "opex_flywheel", "roic_moat", "revenue_breakout", "forensic_turnaround", "cheat_tool", "order_visibility"],
          description: "選填：預設策略（custom / three_margins_up / opex_flywheel / roic_moat / revenue_breakout / forensic_turnaround / cheat_tool / order_visibility），預設 custom"
        },
        industry: { type: "string", description: "選填：官方產業別關鍵字，例如 '半導體'、'電子零組件'、'電機機械'" },
        theme: { type: "string", description: "選填：細分供應鏈題材詞，例如 '水冷'、'CoWoS'、'CPO'、'重電'、'CCL'、'AI伺服器'、'記憶體'" },
        min_cum_yoy: { type: "number", description: "選填：累計月營收年增率下限 (%)" },
        min_yoy: { type: "number", description: "選填：單月月營收年增率下限 (%)" },
        min_gross_margin: { type: "number", description: "選填：最新單季毛利率下限 (%)" },
        min_op_margin: { type: "number", description: "選填：最新單季營益率下限 (%)" },
        min_roe: { type: "number", description: "選填：近四季 TTM ROE 下限 (%)" },
        min_roic: { type: "number", description: "選填：投入資本近似 ROIC 下限 (%)" },
        min_fscore: { type: "number", description: "選填：Piotroski F-Score 下限（公開版滿分 7、含現金流滿分 9）" },
        min_core_purity: { type: "number", description: "選填：本業獲利純度（營業利益÷稅前淨利）下限 (%)" },
        max_debt_ratio: { type: "number", description: "選填：負債比率上限 (%)" },
        max_pe: { type: "number", description: "選填：本益比上限（僅含正本益比）" },
        max_pb: { type: "number", description: "選填：股價淨值比上限" },
        min_yield: { type: "number", description: "選填：殖利率下限 (%)" },
        min_foreign_20d: { type: "number", description: "選填：外資近 20 日累計買超張數下限" },
        exclude_non_op_trap: { type: "boolean", description: "選填：是否強制排除業外灌水（業外佔稅前 > 20% 或本業虧損），預設 false" },
        exclude_cyclical_peak: { type: "boolean", description: "選填：是否排除景氣循環低 PE 高 ROE 高峰警戒股（如記憶體循環頂部），預設 false" },
        revenue_new_high: { type: "boolean", description: "選填：是否只保留最新月營收創庫內近 N 月新高標的，預設 false" },
        limit: { type: "number", description: "最多回傳筆數（1～50），預設 20" },
        format: { type: "string", enum: ["markdown", "json"], description: "輸出格式，預設 markdown" }
      }
    }
  },
  {
    name: "uanalyze_fundamental_profile",
    description: "（5.0 主力免持股）零外網查詢任意台股代號之多季基本面體質檔（近 8 季單季三率與營業費用率軌跡、營運槓桿飛輪 DOL、杜邦三因子、ROIC 近似、本業純度排雷、Piotroski F-Score 與多月營收季節性常模）",
    inputSchema: {
      type: "object",
      properties: {
        stock_code: { type: "string", description: "台股股票代號，例如 '2330'、'3324'、'6187'" },
        format: { type: "string", enum: ["markdown", "json"], description: "輸出格式，預設 markdown" }
      },
      required: ["stock_code"]
    }
  },
  {
    name: "uanalyze_peer_pk",
    description: "（5.0 Stage 2 主力免持股）零外網、毫秒級台股細分供應鏈與同業並排 PK 擂台：輸入題材詞（如 '水冷'、'CoWoS'、'重電'、'CPO'）、單一代號（自動配對供應鏈或同產業相近規模同業）或 2～8 檔代號清單，輸出相對營收市占消長、毛利×週轉四象限、杜邦三因子、反推隱含成長、龍頭 vs 二線定位與原物料 +20% 壓力測試",
    inputSchema: {
      type: "object",
      properties: {
        query: { type: "string", description: "選填：細分題材關鍵字（如 '水冷'、'CoWoS'、'CCL'、'CPO'、'重電'、'記憶體'）或單一股票代號（如 '3324'）" },
        stock_codes: { type: "string", description: "選填：自訂 2～8 檔並排 PK 代號，逗號分隔（如 '3017,3324,3653,8996'）" },
        max_peers: { type: "number", description: "選填：最多並排檔數（2～12），預設 8" },
        list_chains: { type: "boolean", description: "選填：設為 true 列出內建 16 條細分產業鏈圖譜" },
        format: { type: "string", enum: ["markdown", "json"], description: "輸出格式，預設 markdown" }
      }
    }
  },
  {
    name: "uanalyze_valuation_sandbox",
    description: "（5.0 Stage 2 主力免持股）互動式反推 DCF 驅動因子沙盒（What-If）：輸入個股代號與自訂假設（前 5 年增速、毛利率變動點數、營業費用率變動點數、WACC、g2），即時試算新基準 EPS、DCF 估值、終值比重、現價隱含成長、同產業歷史基準率（Base-Rate）與 5×5 敏感度矩陣",
    inputSchema: {
      type: "object",
      properties: {
        stock_code: { type: "string", description: "台股股票代號，例如 '3324'、'2330'、'2383'" },
        rev_cagr_pct: { type: "number", description: "選填：推演前 5 年年複合成長率 (%)，留空則帶入最新累計營收年增（夾在 -10%～30%）" },
        delta_gm_pp: { type: "number", description: "選填：推演目標毛利率變動（百分點，例如 +2.5 代表毛利率升 2.5 點），預設 0" },
        delta_opex_pp: { type: "number", description: "選填：推演目標營業費用率變動（百分點，例如 -1.0 代表費用率稀釋 1 點），預設 0" },
        wacc_pct: { type: "number", description: "選填：折現率 WACC (%)，預設 10" },
        g2_pct: { type: "number", description: "選填：第 6～10 年成長率 (%)，預設 2（高護城河成長賽道可填 5）" },
        gt_pct: { type: "number", description: "選填：第 10 年後永續成長率 (%)，預設 2" },
        custom_price: { type: "number", description: "選填：自訂對照股價" },
        custom_base_eps: { type: "number", description: "選填：自訂基期 EPS（例如景氣循環股手動代入近 5 年平均 EPS）" },
        format: { type: "string", enum: ["markdown", "json"], description: "輸出格式，預設 markdown" }
      },
      required: ["stock_code"]
    }
  },
  {
    name: "uanalyze_segment_valuation",
    description: "（5.0 Stage 2）兩業務分段估值（SOTP）與 TAM 飽和度檢驗（方法庫第 39、40 節）：拆分「成熟既有業務（保守倍數）」與「新成長／規格升級業務（兩段 DCF 或成長倍數）」，對比單一歷史本益比之結構重估幅度與展店／市占天花板飽和警訊",
    inputSchema: {
      type: "object",
      properties: {
        name: { type: "string", description: "標的名或研究情境名稱" },
        current_price: { type: "number", description: "選填：參考現價" },
        legacy_eps: { type: "number", description: "成熟既有業務每股盈餘貢獻（元）" },
        legacy_pe: { type: "number", description: "成熟業務保守本益比倍數，預設 12" },
        new_biz_eps: { type: "number", description: "新成長／規格升級業務每股盈餘貢獻（元）" },
        new_biz_growth_5y_pct: { type: "number", description: "新業務前 5 年預期複合成長率 (%)，預設 25" },
        new_biz_pe: { type: "number", description: "選填：若欲直接對新業務採本益比倍數法而非兩段 DCF，填入倍數" },
        wacc_pct: { type: "number", description: "選填：新業務 DCF 折現率 WACC (%)，預設 10" },
        g2_pct: { type: "number", description: "選填：新業務第 6～10 年成長率 (%)，預設 5" },
        current_market_share_pct: { type: "number", description: "選填：新業務目前市占率或滲透率 (%)" },
        tam_ceiling_share_pct: { type: "number", description: "選填：該賽道合理市占／滲透率天花板 (%)" },
        historical_blended_pe: { type: "number", description: "選填：過去單一歷史平均本益比，供對照結構重估幅度" },
        format: { type: "string", enum: ["markdown", "json"], description: "輸出格式，預設 markdown" }
      },
      required: ["legacy_eps", "new_biz_eps"]
    }
  },
  {
    name: "uanalyze_stock_debate",
    description: "（5.0 Stage 3 主力免持股）單股買方圓桌紅藍軍思辨：強制正反對決＋三級證據標註（硬數據 Fact / 推論 Inference / 假設 Assumption）＋唯一關鍵勝負手（The Crux）＋事前驗屍（Pre-Mortem）＋3 條建議證偽線",
    inputSchema: {
      type: "object",
      properties: {
        stock_code: { type: "string", description: "台股股票代號，例如 '3324'、'3017'、'2467'" },
        format: { type: "string", enum: ["markdown", "json"], description: "輸出格式，預設 markdown" }
      },
      required: ["stock_code"]
    }
  },
  {
    name: "uanalyze_head_to_head",
    description: "（5.0 Stage 3 主力免持股）雙股二選一 PK 辯論（如 3017 奇鋐 vs 3324 雙鴻）：8 維硬數據正面計分板（營收成長、毛利、營益、ROIC、本業純度、F-Score、反推隱含成長、外資籌碼）與雙方 The Crux 勝負手對照",
    inputSchema: {
      type: "object",
      properties: {
        stock_a: { type: "string", description: "第一檔台股代號，例如 '3017'" },
        stock_b: { type: "string", description: "第二檔台股代號，例如 '3324'" },
        format: { type: "string", enum: ["markdown", "json"], description: "輸出格式，預設 markdown" }
      },
      required: ["stock_a", "stock_b"]
    }
  },
  {
    name: "uanalyze_devils_advocate",
    description: "（5.0 Stage 3 反討好協議）蘇格拉底反詰引擎：輸入你對某檔股票的看多或看空假設，系統嚴禁順風附和，強制優先調出對立面硬數據反證與 3 條直擊盲點之反問句",
    inputSchema: {
      type: "object",
      properties: {
        stock_code: { type: "string", description: "台股股票代號" },
        user_thesis: { type: "string", description: "使用者的投資假設或理由，例如 '我覺得本益比17倍很便宜且水冷滲透率翻倍'" },
        stance: { type: "string", enum: ["bull", "bear"], description: "使用者立場：bull（偏多，系統改站空方反詰）或 bear（偏空，系統改站多方反詰），預設 bull" },
        format: { type: "string", enum: ["markdown", "json"], description: "輸出格式，預設 markdown" }
      },
      required: ["stock_code", "user_thesis"]
    }
  },
  {
    name: "uanalyze_thesis_ledger",
    description: "（5.0 Stage 3 免綁持股）研究論點時光機（Thesis Ledger）：儲存討論結論與 3 條量化證偽線（不需持有），並可隨時以最新 market.db 財報與月營收自動亮燈驗收「假設強化 / 持平觀察 / 已觸發證偽」",
    inputSchema: {
      type: "object",
      properties: {
        action: { type: "string", enum: ["audit", "list", "add", "delete"], description: "動作：audit（對全部論點自動對帳，預設）、list、add（新增論點卡）、delete（刪除單筆）" },
        stock_code: { type: "string", description: "add 時必填：台股代號" },
        thesis: { type: "string", description: "add 時必填：核心研究假設摘要" },
        stance: { type: "string", enum: ["bull", "bear"], description: "add 時選填：bull 或 bear，預設 bull" },
        notes: { type: "string", description: "add 時選填：補充備註" },
        entry_id: { type: "string", description: "delete 時必填：論點卡片 id" },
        format: { type: "string", enum: ["markdown", "json"], description: "輸出格式，預設 markdown" }
      }
    }
  },
  {
    name: "uanalyze_crash_screen",
    description: "（新版主力 M3）台股崩盤漲跌統計全市場排序與單股查詢：以 TWSE/TPEx 官方歷史日收盤＋官方除權息/減資還原計算 4 次（2008/11/15/18）或 6 次（加 2020/22）大崩盤後 1 年反彈幅度、歷史勝率（排除單次極端扭曲）、大盤三分回檔進度（-9%/-18%/-27%）與林區三條件檢驗",
    inputSchema: {
      type: "object",
      properties: {
        events: { type: "string", enum: ["classic4", "all6"], description: "歷史崩盤組：classic4（2008/11/15/18，預設）或 all6（加 2020/2022）" },
        stock_codes: { type: "string", description: "選填：查詢指定股票代號（逗號分隔如 '2330,6187,2467'）；留空則排序全市場" },
        strict: { type: "boolean", description: "選填：是否套用林區完整三條件交集（科技上游＋歷史勝率達標無扭曲＋本次跌深＋營收正成長合理PE），預設 false" },
        tech_only: { type: "boolean", description: "選填：是否只顯示科技與硬體上游循環族群，預設 false" },
        deep_only: { type: "boolean", description: "選填：是否只顯示本次波段跌幅深於大盤之標的，預設 false" },
        holdings_only: { type: "boolean", description: "選填：是否只檢視本機持股清單之歷史崩盤彈性（空頭換股對照），預設 false" },
        min_price: { type: "number", description: "選填：最低股價門檻（建議 20 排除低價地雷）" },
        limit: { type: "number", description: "最多回傳筆數（1～50），預設 20" },
        update: { type: "boolean", description: "是否先從 TWSE/TPEx 官方更新歷史與近期崩盤資料（首次約 2～3 分鐘，之後快取），預設 false" },
        format: { type: "string", enum: ["markdown", "json"], description: "輸出格式，預設 markdown" }
      }
    }
  },
  {
    name: "uanalyze_market_regime",
    description: "（4.0 核心 Step 0）五維全景市場體制感知雷達：整合國發會景氣燈號與領先÷落後比、美債10Y/2Y與匯率、TAIEX/TPEx回撤與 Jump Model 防假切換體制、除權息還原全市場寬度分、融資維持率/外資期貨/PCR/CBOE VIX、台股財報日曆狀態機與 30+ 產業 RRG 輪動熱圖",
    inputSchema: {
      type: "object",
      properties: {
        update: { type: "boolean", description: "是否先從免費官方公開端點（TWSE/TPEx/TAIFEX/國發會/美財政部/CBOE）更新五維資料，預設 false" },
        width_days: { type: "number", description: "更新時回補全市場收盤寬度之交易日數，預設 25" },
        html: { type: "boolean", description: "是否同步產出互動網頁 private/dashboard/regime.html，預設 false" },
        format: { type: "string", enum: ["markdown", "json"], description: "輸出格式，預設 markdown" }
      }
    }
  },
  {
    name: "uanalyze_strategy_router",
    description: "（4.0 核心 Step 1）動態情境策略路由器：依當下五維全景體制自動路由優分析劇本（P1～P6/P0）、自動執行全市場配適模組交集、標紅當下會誤導之陷阱模組、輸出 ±20% 門檻梯度、差一項遺珠（Near-Misses）診斷與盲點巡查三欄",
    inputSchema: {
      type: "object",
      properties: {
        override_playbook: { type: "string", enum: ["P1", "P2", "P3", "P4", "P5", "P6", "P0"], description: "選填：手動覆寫劇本代號以進行情境對照（留空則依當前體制自動判斷）" },
        limit: { type: "number", description: "最多顯示筆數（1～50），預設 15" },
        format: { type: "string", enum: ["markdown", "json"], description: "輸出格式，預設 markdown" }
      }
    }
  },
  {
    name: "uanalyze_causal_dcf",
    description: "（4.0 核心 Step 2-3）商業模式本體論適配 × 白盒 DCF 參數因果定錨、終值比重、ΔWACC/Δg1/Δg2 邊際彈性模擬、同產業 Base-Rate 現實檢驗與 Critic 反詰關卡",
    inputSchema: {
      type: "object",
      properties: {
        stock_code: { type: "string", description: "台股股票代號，例如 '2330'、'6187'、'2327'" },
        format: { type: "string", enum: ["markdown", "json"], description: "輸出格式，預設 markdown（輸出完整專業操盤因果版）" }
      },
      required: ["stock_code"]
    }
  },
  {
    name: "uanalyze_regime_backtest",
    description: "（4.0 核心 Verification Loop）台股歷次系統性崩盤（2008～2022）Walk-Forward 參數消融回測驗證：實證對比盲目抄底 vs 低價防呆 vs 科技上游 vs Walk-Forward M3 之真實勝率、中位數報酬、擊敗大盤率與踩雷率，並附參數調校敏感度表",
    inputSchema: {
      type: "object",
      properties: {
        format: { type: "string", enum: ["markdown", "json"], description: "輸出格式，預設 markdown" }
      }
    }
  },
  {
    name: "uanalyze_factor_lab",
    description: "（5.0 Stage 4 實證實驗室）嚴格 Point-in-Time（無前視偏差）全市場基本面因子與策略歷史勝率實驗室：對齊台股法定財報公告日後首交易日，以官方除權息／減資還原報酬實證對比全市場基準、未排雷高 ROE、排雷 ROIC 護城河、三率雙升、營業費用飛輪、F-Score 防禦與業外／循環高峰警戒池於 1Q／2Q／4Q 持有期之真實勝率、中位數報酬、超額 Alpha 與踩雷率",
    inputSchema: {
      type: "object",
      properties: {
        horizon: { type: "string", enum: ["all", "1Q", "2Q", "4Q"], description: "選填：檢視持有期（all 全部 / 1Q 一季 / 2Q 兩季 / 4Q 一年），預設 all" },
        update: { type: "boolean", description: "選填：是否先從官方公開來源斷點續抓補齊多季財報與公告日歷史收盤（永久快取），預設 false" },
        quarters: { type: "number", description: "選填：update=true 時目標補齊之財報季數（6～20），預設 16" },
        format: { type: "string", enum: ["markdown", "json"], description: "輸出格式，預設 markdown" }
      }
    }
  },
  {
    name: "uanalyze_us_customers",
    description: "（5.5 B1 美股領先指標）直連美國 SEC EDGAR 免費官方 XBRL 公開 API，精準還原四大 CSP（MSFT/GOOGL/AMZN/META）單季 CAPEX 斜率與三大晶片龍頭（NVDA/AMD/AVGO）存銷比，作為台股 AI 伺服器／CoWoS／水冷／CCL 供應鏈景氣校準",
    inputSchema: {
      type: "object",
      properties: {
        sync: { type: "boolean", description: "是否先從 SEC EDGAR 更新最新 10-Q/10-K（吃 12 小時快取），預設 false" },
        tickers: { type: "string", description: "選填：指定美股代號（逗號分隔，如 'MSFT,NVDA'），留空為全部 7 家" },
        format: { type: "string", enum: ["markdown", "json"], description: "輸出格式，預設 markdown" }
      }
    }
  },
  {
    name: "uanalyze_transcript_credibility",
    description: "（5.5 B1 法說言行兌現度）記錄或從中英文法說逐字稿自動萃取管理層指引方向，並自動拿本機 fin_market/fin 後續 1～2 季真實財報對答案，檢驗管理層言行一致性與歷史兌現率",
    inputSchema: {
      type: "object",
      properties: {
        action: { type: "string", enum: ["verify", "record", "extract_from_text"], description: "動作：verify（核驗兌現度，預設）、record（手動登記指引）、extract_from_text（從法說文字自動萃取並存檔）" },
        stock_code: { type: "string", description: "台股股票代號" },
        base_quarter: { type: "string", description: "record/extract_from_text 必填：法說基準季（如 '2026Q1'）" },
        rev_direction: { type: "string", enum: ["up", "flat", "down"], description: "record 選填：管理層對營收方向指引" },
        gm_direction: { type: "string", enum: ["up", "flat", "down"], description: "record 選填：管理層對毛利率方向指引" },
        inventory_stance: { type: "string", enum: ["normal", "digesting", "replenish"], description: "record 選填：庫存狀態表態" },
        summary: { type: "string", description: "record 選填：法說摘要" },
        custom_text: { type: "string", description: "extract_from_text 必填：中英文法說逐字稿或摘要全文" },
        save: { type: "boolean", description: "extract_from_text 選填：是否存檔至本機指引帳本，預設 true" },
        format: { type: "string", enum: ["markdown", "json"], description: "輸出格式，預設 markdown" }
      },
      required: ["stock_code"]
    }
  },
  {
    name: "uanalyze_deep_structure",
    description: "（5.5 B2 Stage B 財報結構深剖）深度拆解個股存貨結構（支援財報附註原料／WIP／製成品匯入）、合約負債季增、應收週轉天數 DSO（塞貨偵測）與 CAPEX／折舊攤銷時滯壓力曲線及 EBITDA 估算",
    inputSchema: {
      type: "object",
      properties: {
        stock_code: { type: "string", description: "台股股票代號，例如 '2330'、'6187'" },
        fetch: { type: "boolean", description: "是否先向 MOPS 按需補抓該股精細財報（永久快取），預設 false" },
        quarter: { type: "string", description: "選填：匯入附註存貨三細項之季別（如 '2026Q3'）" },
        inv_raw: { type: "number", description: "選填：附註原料存貨（仟元）" },
        inv_wip: { type: "number", description: "選填：附註在製品 WIP（仟元）" },
        inv_fg: { type: "number", description: "選填：附註製成品（仟元）" },
        inv_note: { type: "string", description: "選填：附註來源說明" },
        format: { type: "string", enum: ["markdown", "json"], description: "輸出格式，預設 markdown" }
      },
      required: ["stock_code"]
    }
  },
  {
    name: "uanalyze_earnings_radar",
    description: "（5.5 B2 S3 開獎夜事件轉折榜）全市場去季節性月營收 Z-Score 轉強榜（濾除營建交屋與業外陷阱）＋ 16 條細分供應鏈 >=3 家集體共振偵測 ＋ 季報三率雙升費用飛輪真爆發 vs 業外灌水假低 PE 隔離池",
    inputSchema: {
      type: "object",
      properties: {
        limit: { type: "number", description: "最多顯示筆數（1～50），預設 15" },
        exclude_construction: { type: "boolean", description: "是否濾除單季交屋波動大之建材營造，預設 true" },
        format: { type: "string", enum: ["markdown", "json"], description: "輸出格式，預設 markdown" }
      }
    }
  },
  {
    name: "uanalyze_governance_events",
    description: "（5.5 B2 治理與公司行事曆）全市場或單股董監高質押警戒、每日內部人事前轉讓申報、未來 30 日上市櫃法說會行事曆（含簡報檔名）與除權除息預告表",
    inputSchema: {
      type: "object",
      properties: {
        stock_code: { type: "string", description: "選填：查詢指定單股治理質押與近期事件；留空查全市場總覽" },
        sync: { type: "boolean", description: "是否先從 TWSE/TPEx/MOPS 免費公開端點同步最新資料，預設 false" },
        days_ahead: { type: "number", description: "行事曆往後查詢天數（1～90），預設 30" },
        min_pledge_pct: { type: "number", description: "全市場高質押警戒門檻（%），預設 40" },
        limit: { type: "number", description: "每類事件最多顯示筆數（1～50），預設 20" },
        format: { type: "string", enum: ["markdown", "json"], description: "輸出格式，預設 markdown" }
      }
    }
  }
];

function runPythonTool(toolName, argsObj) {
  return new Promise((resolve) => {
    const bridgeScript = path.join(__dirname, 'bridge.py');
    const py = spawn('python', [bridgeScript], {
      cwd: __dirname,
      env: { ...process.env, PYTHONIOENCODING: 'utf-8' }
    });
    let out = '';
    let err = '';
    py.stdout.setEncoding('utf8');
    py.stderr.setEncoding('utf8');
    py.stdout.on('data', d => out += d);
    py.stderr.on('data', d => err += d);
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

    const payload = JSON.stringify({ tool: toolName, args: argsObj || {} });
    py.stdin.write(payload);
    py.stdin.end();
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
            version: "5.5.0"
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

      const matchedTool = TOOLS.find(t => t.name === name);
      if (!matchedTool) {
        const resp = {
          jsonrpc: "2.0",
          id,
          error: { code: -32601, message: `Tool not found: ${name}` }
        };
        process.stdout.write(JSON.stringify(resp) + '\n');
        return;
      }

      const result = await runPythonTool(name, args);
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
