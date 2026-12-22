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

// K1 瘦身收斂（Phase 3）：以下舊版 v1–v3 冗餘工具已自 tools/list 暴露清單下架以降低 LLM 選工具雜訊，
// 但仍透過 LEGACY_BRIDGE_TOOLS 保留 tools/call 向下相容轉發至 bridge.py（不破壞既有呼叫端）。
const LEGACY_BRIDGE_TOOLS = new Set([
  "uanalyze_monetary_plumbing",
  "uanalyze_global_forecast",
  "uanalyze_get_valuation_metrics",
  "uanalyze_get_consensus_revisions",
  "uanalyze_get_contract_liabilities",
  "uanalyze_get_peer_pool",
  "uanalyze_calculate_dcf",
  "uanalyze_generate_decision_report",
  "uanalyze_screener",
  "uanalyze_peer_matrix",
  "uanalyze_analyze_transcript",
  "uanalyze_calculate_margin_sensitivity",
  "uanalyze_causal_dcf",
]);

const TOOLS = [
  {
    name: "uanalyze_get_commodity_trends",
    description: "全球關鍵原物料行情監控（銅、金、銀、鋁、原油、天然氣等近 30/90 天斜率與歷史分位）",
    inputSchema: {
      type: "object",
      properties: {
        commodities: { type: "string", description: "選填：原物料代碼逗號分隔（如 'COPPER,GOLD,OIL_WTI'），留空為全清單" },
        force_refresh: { type: "boolean", description: "選填：是否強制重抓，預設 false" },
        format: { type: "string", enum: ["markdown", "json"], description: "選填：輸出格式，預設 'markdown'" }
      }
    }
  },
  {
    name: "uanalyze_get_realtime_quote",
    description: "取得台股上市 (TWSE) 與上櫃 (TPEX) 即時現貨行情 (含雙源容災與 60 秒快取)",
    inputSchema: {
      type: "object",
      properties: {
        stock_code: { type: "string", description: "台股股票代號，例如 '6187'、'2330'" }
      },
      required: ["stock_code"]
    }
  },
  {
    name: "uanalyze_stock_charts",
    description: "（5.5 Chart Studio）以本機公開 market.db 產出優分析同款 6 大離線互動圖表（PE/PB 河流圖、月營收 3M/12M 均線、單季三率與費用率、存貨與存銷比、合約負債 5% 線、年度 EPS 軌跡＋選配法人預估虛線）",
    inputSchema: {
      type: "object",
      properties: {
        stock_code: { type: "string", description: "台股股票代號，例如 '3017'、'2330'、'6187'" },
        html: { type: "boolean", description: "是否輸出單檔離線互動網頁 private/dashboard/chart_<代號>.html，預設 false" },
        include_ua: { type: "boolean", description: "是否於本機疊加個人法人預估虛線（標記 ua_private_data），預設 true" },
        format: { type: "string", enum: ["markdown", "json"], description: "未開 html 時之輸出格式，預設 json" }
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
        mode: { type: "string", enum: ["plain", "standard", "pro", "memo"], description: "呈現版本：memo（6.0 買方投資備忘錄：預期差＋產業專屬KPI＋全球驅動＋催化劑）、plain（白話重點）、standard（標準散戶）、pro（專業操盤），預設 standard" },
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
    description: "（新版主力）查詢個股權證小哥量化關鍵分點、122 家台灣分點性格標籤庫與隔日沖倒貨預警、買賣均價、20 日擇時能力與 1 日／20 日籌碼集中度",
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
        exclude_non_op_trap: { type: "boolean", description: "選填：是否強制排除業外灌水（業外佔稅前 > 20% 或本業／稅前虧損），預設 false" },
        exclude_cyclical_peak: { type: "boolean", description: "選填：是否排除景氣循環／通路低 PE 高 ROE 高峰警戒股（如記憶體循環頂部），預設 false" },
        exclude_construction: { type: "boolean", description: "選填：是否排除營建一次性交屋脈衝暴衝股，預設 true" },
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
    name: "uanalyze_full_dossier",
    description: "（6.0 頂層複合編譯器 Megatool）單一呼叫強制組裝全 8 大模組（本體論體檢卡 × 雙軌反推 DCF 與法人預估預期差 Gap × Stage B 存貨/合約負債/DSO/CAPEX深剖 × 細分供應鏈同業市占 PK 與美股 SEC EDGAR 錨點 × 13 年無前視歷史事件勝率 × 反討好紅藍軍 The Crux × 多目標函數條件式現金釋放有效前緣對照表），通過正面機構專業度閘門（quality_gate）與負面合規閘門後，同步產出投委會深度研報與離線互動工作檯（index.html + hub.html + chart_*.html）",
    inputSchema: {
      type: "object",
      properties: {
        mode: { type: "string", enum: ["stock", "portfolio"], description: "編譯模式：stock（單股全模組檔案與 7 圖 Studio）或 portfolio（整包持股／外部親友組合診斷、條件式有效前緣與互動工作檯）" },
        style: { type: "string", enum: ["brief", "full"], description: "報告篇幅模式：brief（預設，後端跑滿全 8 大引擎、前端鎖死 1 頁 A4 核心結論）或 full（完整 8 頁投委會明細附錄）" },
        stock_code: { type: "string", description: "mode='stock' 時必填：台股代號，例如 '6187'、'3017'、'8299'" },
        portfolio_name: { type: "string", description: "mode='portfolio' 選填：private/portfolios_local/<名稱>.csv 名稱或輸出子資料夾識別名" },
        csv_path: { type: "string", description: "mode='portfolio' 選填：本機庫存 CSV 路徑（僅接受 .csv 檔案）" },
        csv_text: { type: "string", description: "mode='portfolio' 選填：直接傳入庫存 CSV 文字內容（適合從截圖轉成標準 CSV 後直傳）" },
        cash_target_pct: { type: "number", description: "mode='portfolio' 選填：條件式有效前緣之目標現金釋放比例 %，預設 20" },
        top_n: { type: "number", description: "mode='portfolio' 選填：執行全模組深剖與產出獨立 7 圖之重倉檔數（1～25），預設 10" },
        include_ua: { type: "boolean", description: "是否載入本機優分析訂閱預估層（Ryan 本機軍師檢視預設 true；產出給外部親友看之純公開版設 false）" },
        hydrate: { type: "boolean", description: "是否先按需連 TWSE/TPEx/MOPS 官方公開端點補齊缺口日 K 與 Stage B 細項季財報，預設 false" },
        render_html: { type: "boolean", description: "是否同步產出離線互動 HTML 工作檯與 7 圖 Studio，預設 true" },
        pdf_out: { type: "string", description: "選填：直接產出 A4 橫式投委會 PDF 檔名或路徑（僅限輸出至 private/reports/*.pdf）" },
        format: { type: "string", enum: ["markdown", "json"], description: "輸出格式，預設 markdown" }
      },
      required: ["mode"]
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
    description: "（5.0/6.3 免綁持股）研究論點時光機（Thesis Ledger）與活知識證據鏈衰退狀態機：儲存含原文依據（source_quote）、證據等級（EXTRACTED/INFERRED）與證偽線的個股論點卡與原子活規則，並以最新財報、因子 IC、回測或實盤對帳驅動 active→monitoring→decayed→disabled 確定性衰退評估（低頻 < 15 筆保護不自動停用，改到期人工覆審）",
    inputSchema: {
      type: "object",
      properties: {
        action: { type: "string", enum: ["audit", "list", "add", "delete", "rules_audit", "rule_add", "rule_evidence", "rule_revive"], description: "動作：audit（對論點卡對帳，預設）、list、add（新增論點卡）、delete（刪除論點卡）、rules_audit（稽核活規則衰退狀態）、rule_add（新增活規則）、rule_evidence（灌入實績證據驅動狀態機）、rule_revive（人工覆審重啟規則）" },
        stock_code: { type: "string", description: "add 時必填：台股代號" },
        thesis: { type: "string", description: "add 時必填：核心研究假設摘要" },
        stance: { type: "string", enum: ["bull", "bear"], description: "add 時選填：bull 或 bear，預設 bull" },
        notes: { type: "string", description: "add 時選填：補充備註" },
        entry_id: { type: "string", description: "delete 時必填：論點卡片 id" },
        source_quote: { type: "string", description: "add/rule_add/rule_evidence 選填（rule_add 必填）：原文出處、回測摘要或財報依據" },
        evidence_type: { type: "string", enum: ["EXTRACTED", "INFERRED"], description: "證據等級：EXTRACTED（實證硬數據）或 INFERRED（經驗推論）" },
        confidence: { type: "number", description: "初始信心值（0.10～0.95），預設 0.6" },
        rule_ids: { type: "string", description: "add 時選填：論點卡綁定之活規則編號（逗號分隔，供對帳單實績歸因連動）" },
        rule_id: { type: "string", description: "rule_evidence/rule_revive 必填、rule_add 選填：活規則編號" },
        rule_name: { type: "string", description: "rule_add 必填：活規則名稱" },
        rule_text: { type: "string", description: "rule_add 必填：活規則具體條件內容" },
        category: { type: "string", enum: ["screening", "risk_filter", "exit", "regime", "discipline"], description: "rule_add 選填：規則分類，預設 screening" },
        outcome: { type: "string", enum: ["win", "loss", "neutral", "metric_update"], description: "rule_evidence 選填：單次實績結果類別，預設 neutral" },
        excess_pct: { type: "number", description: "rule_evidence 選填：超額或實盤報酬率 (%)" },
        rolling_ic: { type: "number", description: "rule_evidence 選填：滾動 Spearman Rank IC" },
        rolling_sharpe: { type: "number", description: "rule_evidence 選填：滾動 Sharpe" },
        reason: { type: "string", description: "rule_revive 必填：人工覆審重啟理由" },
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
    description: "（4.0/6.2 核心 Step 0）五維全景市場體制感知雷達：整合國發會景氣燈號、美債與匯率、TAIEX/TPEx回撤與 Jump Model、除權息還原寬度、融資維持率/外資期貨/PCR/TXO造市商GEX與Zero Gamma/TWVIX/自營商雙軌(自行vs避險)Z-Score/CBOE VIX、財報日曆狀態機與 30+ 產業 RRG 輪動熱圖",
    inputSchema: {
      type: "object",
      properties: {
        update: { type: "boolean", description: "是否先從免費官方公開端點（TWSE/TPEx/TAIFEX/國發會/美財政部/CBOE）更新五維資料，預設 false" },
        width_days: { type: "number", description: "更新時回補全市場收盤寬度之交易日數，預設 25" },
        include_v15_plumbing: { type: "boolean", description: "是否同步附上 v15 全球貨幣管道、OFR FSI、日圓套利與造市商微結構 8 項證偽狀態機（預設 true）" },
        html: { type: "boolean", description: "是否同步產出互動網頁 private/dashboard/regime.html，預設 false" },
        driver_id: { type: "string", description: "選填（6.0 全球驅動傳導模擬）：如 tsmc_cowos_capex / hyperscaler_ai_capex / hbm4_memory_supercycle / cpo_silicon_photonics / megawatt_wall_power / starlink_v3_space / physical_ai_robotics / fed_rates_higher_for_longer" },
        shock_direction: { type: "string", enum: ["positive", "negative"], description: "選填：搭配 driver_id 模擬正向強化（positive）或負向衝擊（negative），預設 positive" },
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
    description: "（5.5/6.2 治理、處置股與公司行事曆）全市場或單股董監高質押警戒、處置有價證券分盤交易與注意股累計警戒、每日內部人事前轉讓申報、未來 30 日上市櫃法說會行事曆與除權除息預告表",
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
  },
  {
    name: "uanalyze_sim_backtest",
    description: "（6.1 通用跨頻與開放式防誤讀回測引擎）執行全市場 21 年日／週／月／季頻多因子回測或強型別自訂規格回測（含 Spec Echo 單位防呆、stat_guard DSR／叢集自助法／極端事件剝離、台股費稅與漲跌停鎖死、含息 0050 基準、防前視截斷自檢與一鍵向量 PDF 匯出）",
    inputSchema: {
      type: "object",
      properties: {
        preset: { type: "string", enum: ["monthly_rev_quality", "three_margins_up", "roic_moat", "revenue_breakout", "forensic_turnaround", "custom"], description: "策略模板，預設 monthly_rev_quality" },
        custom_spec: { type: "object", description: "選填：強型別宣告式自訂策略規格（CustomStrategySpec dict，含 name/universe/exec_timing/exit_mode/conditions/unit 等），啟用開放式全市場回測並強制輸出 Spec Echo 與 stat_guard" },
        start_date: { type: "string", description: "起始日 YYYY-MM-DD，預設 2015-01-01" },
        end_date: { type: "string", description: "結束日 YYYY-MM-DD，預設最新日" },
        rebalance: { type: "string", enum: ["monthly", "quarterly", "biweekly", "weekly"], description: "換倉頻率" },
        max_positions: { type: "number", description: "最大持股檔數（1～100），預設 15" },
        weight_scheme: { type: "string", enum: ["equal", "inv_vol", "hrp_cvar"], description: "權重配置模式" },
        min_rev_yoy: { type: "number", description: "選填：單月營收年增率下限 (%)" },
        min_op_margin: { type: "number", description: "選填：單季營益率下限 (%)" },
        min_roic: { type: "number", description: "選填：ROIC 下限 (%)" },
        stop_loss_pct: { type: "number", description: "選填：單檔固定停損 (%)" },
        trail_stop_activation_pct: { type: "number", description: "選填：移動停利啟動門檻 (%)" },
        trail_stop_drawdown_pct: { type: "number", description: "選填：移動停利自峰值回吐 (%)" },
        verify_pit: { type: "boolean", description: "設為 true 時執行截斷防前視偏誤自檢" },
        html_out: { type: "string", description: "選填：輸出單檔離線互動 HTML 報表之路徑（僅限 private/dashboard/*.html）" },
        pdf_out: { type: "string", description: "選填：直接輸出原生 Playwright 向量 PDF 報表（僅限 private/reports/*.pdf）" },
        pdf_mode: { type: "string", enum: ["telegram_2page", "committee_full"], description: "選填：PDF 版面模式（telegram_2page 2 頁精簡分享版或 committee_full 完整投委會版），預設 telegram_2page" }
      }
    }
  },
  {
    name: "uanalyze_event_study",
    description: "（6.0 個股歷史事件勝率研究）計算單一台股 13 年歷次觸發月營收爆發、創 12 月新高、三率雙升與站上年線後 5/20/60/120 日真實勝率、對含息 0050 超額報酬與動能×獲利四宮格",
    inputSchema: {
      type: "object",
      properties: {
        stock_code: { type: "string", description: "台股代號（如 3017、2330）" }
      },
      required: ["stock_code"]
    }
  },
  {
    name: "uanalyze_consensus_radar",
    description: "（6.0 本機私有）查詢優分析法人共識 EPS／預估成長率上修與下修軌跡雷達及導航員細產業景氣廣度排行",
    inputSchema: {
      type: "object",
      properties: {
        limit: { type: "number", description: "最多顯示筆數（5～100），預設 25" }
      }
    }
  },
  {
    name: "uanalyze_trade_review",
    description: "（6.0 個人對帳單唯讀覆盤與統計顯著性檢定）解析台灣券商歷史交割 CSV，執行 FIFO 損益、五級統計顯著性檢定（t 檢定＋置中 Bootstrap＋時序樣本外）、處置效應診斷、同期 0050 對照、Thesis Ledger 紀律對帳與外部高勝率宣稱驗算",
    inputSchema: {
      type: "object",
      properties: {
        csv_path: { type: "string", description: "選填：本機券商對帳單 CSV 檔案路徑（未提供則執行範例展示）" },
        csv_text: { type: "string", description: "選填：直接傳入 CSV 純文字" },
        verify_claim: {
          type: "object",
          description: "選填：離線驗算外部勝率／連勝／月報酬宣稱（如 {claimed_win_rate: 0.9259, claimed_trades: 27}）"
        }
      }
    }
  }
];

function resolvePythonBin() {
  return process.env.UANALYZE_PYTHON || process.env.PYTHON || (process.platform === 'win32' ? 'python' : 'python3');
}

const PYTHON_TOOL_TIMEOUT_MS = Number(process.env.UANALYZE_TOOL_TIMEOUT_MS) > 0
  ? Number(process.env.UANALYZE_TOOL_TIMEOUT_MS)
  : 120000;

function runPythonTool(toolName, argsObj) {
  return new Promise((resolve) => {
    const bridgeScript = path.join(__dirname, 'bridge.py');
    const pythonBin = resolvePythonBin();
    const py = spawn(pythonBin, [bridgeScript], {
      cwd: __dirname,
      env: { ...process.env, PYTHONIOENCODING: 'utf-8' }
    });
    let out = '';
    let err = '';
    let settled = false;
    let timer = null;
    const done = (val) => {
      if (!settled) {
        settled = true;
        if (timer) {
          clearTimeout(timer);
          timer = null;
        }
        resolve(val);
      }
    };
    timer = setTimeout(() => {
      try { py.kill('SIGTERM'); } catch (_) {}
      done({ error: `工具 ${toolName} 執行逾時（>${PYTHON_TOOL_TIMEOUT_MS}ms）` });
    }, PYTHON_TOOL_TIMEOUT_MS);
    if (typeof timer.unref === 'function') timer.unref();
    py.on('error', (spawnErr) => {
      done({ error: `無法啟動 Python (${pythonBin}): ${spawnErr.message}（可透過環境變數 UANALYZE_PYTHON 指定執行檔路徑）` });
    });
    if (py.stdin) {
      py.stdin.on('error', () => {});
    }
    py.stdout.setEncoding('utf8');
    py.stderr.setEncoding('utf8');
    py.stdout.on('data', d => out += d);
    py.stderr.on('data', d => err += d);
    py.on('close', code => {
      if (code !== 0) {
        done({ error: err || out || `Process exited with code ${code}` });
      } else {
        try {
          done(JSON.parse(out));
        } catch (e) {
          done({ text: out || err });
        }
      }
    });

    const payload = JSON.stringify({ tool: toolName, args: (argsObj && typeof argsObj === 'object' && !Array.isArray(argsObj)) ? argsObj : {} });
    try {
      py.stdin.write(payload);
      py.stdin.end();
    } catch (_) {}
  });
}

// 處理 JSON-RPC 訊息
rl.on('line', async (line) => {
  if (!line.trim()) return;
  let reqId = null;
  try {
    let msg;
    try {
      msg = JSON.parse(line);
    } catch (parseErr) {
      process.stdout.write(JSON.stringify({
        jsonrpc: "2.0",
        id: null,
        error: { code: -32700, message: `Parse error: ${parseErr.message}` }
      }) + '\n');
      return;
    }
    if (!msg || typeof msg !== 'object' || Array.isArray(msg)) {
      process.stdout.write(JSON.stringify({
        jsonrpc: "2.0",
        id: null,
        error: { code: -32600, message: "Invalid Request: message must be a JSON object" }
      }) + '\n');
      return;
    }
    const { id, method, params } = msg;
    reqId = id !== undefined ? id : null;

    if (method === 'initialize') {
      const resp = {
        jsonrpc: "2.0",
        id,
        result: {
          protocolVersion: "2024-11-05",
          serverInfo: {
            name: "uanalyze-mcp",
            version: "6.0.0"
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
      const isNotification = (id === undefined);
      if (params !== undefined && (params === null || typeof params !== 'object' || Array.isArray(params))) {
        if (!isNotification) {
          process.stdout.write(JSON.stringify({
            jsonrpc: "2.0",
            id,
            error: { code: -32602, message: "Invalid params: expected JSON object" }
          }) + '\n');
        }
        return;
      }
      const { name, arguments: args } = params || {};

      const matchedTool = TOOLS.find(t => t.name === name);
      if (!matchedTool && !LEGACY_BRIDGE_TOOLS.has(name)) {
        if (!isNotification) {
          const resp = {
            jsonrpc: "2.0",
            id,
            error: { code: -32601, message: `Tool not found: ${name}` }
          };
          process.stdout.write(JSON.stringify(resp) + '\n');
        }
        return;
      }

      const requiredFields = matchedTool?.inputSchema?.required || [];
      if (requiredFields.length > 0) {
        const provided = (args && typeof args === 'object' && !Array.isArray(args)) ? args : {};
        const missing = requiredFields.filter(f => provided[f] === undefined || provided[f] === null || String(provided[f]).trim() === '');
        if (missing.length > 0) {
          if (!isNotification) {
            const resp = {
              jsonrpc: "2.0",
              id,
              result: {
                content: [{ type: "text", text: JSON.stringify({ error: `工具 ${name} 缺少必要參數：${missing.join(', ')}` }, null, 2) }],
                isError: true
              }
            };
            process.stdout.write(JSON.stringify(resp) + '\n');
          }
          return;
        }
      }

      const result = await runPythonTool(name, args);
      if (isNotification) return;
      const isErr = Boolean(result && typeof result === 'object' && result.error);
      const textOutput = typeof result === 'string'
        ? result
        : ((result && typeof result === 'object' && typeof result.text === 'string') ? result.text : JSON.stringify(result, null, 2));
      const resp = {
        jsonrpc: "2.0",
        id,
        result: {
          content: [{ type: "text", text: textOutput }],
          ...(isErr ? { isError: true } : {})
        }
      };
      process.stdout.write(JSON.stringify(resp) + '\n');
    }
  } catch (err) {
    if (reqId !== null) {
      const resp = {
        jsonrpc: "2.0",
        id: reqId,
        error: { code: -32603, message: String(err && err.message ? err.message : err) }
      };
      process.stdout.write(JSON.stringify(resp) + '\n');
    }
  }
});
