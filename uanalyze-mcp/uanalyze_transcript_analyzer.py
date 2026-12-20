# -*- coding: utf-8 -*-
"""
UAnalyze 法說會逐字稿 NLP 與管理層指引分析引擎 (Work Package D)
針對美股、台股龍頭與產業供應鏈法說會逐字稿，進行：
1. 資本支出 (CAPEX)、訂單能見度與財務 Guidance 結構化提取
2. 管理層多空語意情感 (Bullish / Bearish / Neutral) 與信心指數評分
3. 關鍵字強度與次數統計 (CoWoS、液冷、ASIC、車用、庫存週期等)
4. 重點 Q&A 分析師問答精華提煉
5. 買方投委會級 Markdown 視覺化研報輸出
"""

import os
import sys
import json
import re
from pathlib import Path
from typing import Dict, List, Any, Optional

try:
    from .public_client import make_client
except ImportError:
    from public_client import make_client

class UAnalyzeTranscriptAnalyzer:
    def __init__(self, client: Optional[Any] = None):
        self.client = client or make_client()

        # 關鍵主題字典庫 (支援中英文關鍵字)
        self.keyword_taxonomy = {
            "CoWoS與先進封裝": [
                "cowos", "cowos-s", "cowos-l", "soic", "advanced packaging", 
                "2.5d", "3d packaging", "interposer", "chiplet", "先進封裝"
            ],
            "液冷與水冷散熱": [
                "liquid cooling", "cold plate", "cdu", "manifold", "immersion", 
                "thermal", "heat pipe", "vapor chamber", "散熱", "水冷", "液冷"
            ],
            "ASIC與客製晶片": [
                "asic", "custom silicon", "custom chip", "accelerator", "npu", "客製晶片"
            ],
            "車用與工控": [
                "automotive", "ev", "electric vehicle", "industrial", "sic", "gan", "車用", "電動車", "工控"
            ],
            "庫存調整週期": [
                "inventory", "inventory correction", "inventory digestion", "de-stocking", 
                "channel inventory", "replenishment", "doih", "庫存調整", "去庫存", "補庫存"
            ],
            "AI伺服器與次世代製程": [
                "ai server", "gb200", "blackwell", "b200", "2nm", "3nm", "n2", "n3", 
                "hyperscaler", "hpc", "gpu", "先進製程", "伺服器"
            ]
        }

        # 情感詞庫字典 (多空信號與信心加權，支援中英文法說逐字稿與簡報摘要)
        self.bullish_strong = [
            "unprecedented", "tremendous", "surge", "breakout", "sold out",
            "record high", "highly confident", "robust acceleration", "triple digit",
            "outperform", "tight supply", "expanding aggressively",
            "產能滿載", "供不應求", "倍數成長", "創歷史新高", "大幅上修", "訂單滿手"
        ]
        self.bullish_moderate = [
            "solid", "strong", "positive", "increase", "resilient", "momentum",
            "ramp", "expand", "healthy", "on track", "exceed", "growth",
            "optimistic", "favorable", "upside", "better than expected",
            "逐季成長", "毛利率提升", "毛利率改善", "優於預期", "正向", "穩健成長", "擴產", "量產"
        ]
        self.bearish_strong = [
            "collapse", "severe", "slump", "sharp decline", "massive cancellation",
            "cut guidance", "impaired", "freeze capex", "crash", "plunge",
            "大幅下修", "砍單", "暫停擴產", "庫存過高", "需求急凍"
        ]
        self.bearish_moderate = [
            "headwind", "soften", "sluggish", "digestion", "weakness", "delay",
            "cautious", "uncertainty", "drop", "drag", "pressure", "downside",
            "slower", "slight decrease", "challenging", "conservative", "lower",
            "保守", "觀望", "承壓", "遞延", "庫存去化", "毛利率下滑", "逆風", "放緩", "能見度低"
        ]
        self.confidence_firm = [
            "we expect", "we are confident", "clearly", "definitely", "committed",
            "on track", "high visibility", "we firmly believe", "guarantee",
            "明確", "如期", "有信心", "確定"
        ]
        self.confidence_hesitant = [
            "hard to predict", "might", "maybe", "depends on", "volatile",
            "low visibility", "unpredictable", "it remains to be seen", "difficult to say",
            "仍待觀察", "不確定", "難以預測", "視客戶"
        ]

        # 台灣衛星廠對應之龍頭鏈映射表 (當衛星廠在 GIDP 無直接逐字稿時，提供產業外溢連動)
        self.supply_chain_leaders = {
            "2467": {"leader": "2330", "leader_name": "台積電 (TSM)", "reason": "CoWoS 烘烤設備供應商，高度連動台積電先進封裝擴產 CAPEX"},
            "6187": {"leader": "2330", "leader_name": "台積電 (TSM)", "reason": "點膠與貼合設備市佔 80%，直接受惠台積電 CoWoS 產能倍增計畫"},
            "6274": {"leader": "3017", "leader_name": "奇鋐 (AVC)", "reason": "高階 CCL 銅箔基板，與散熱水冷及 AI 伺服器出貨緊密聯動"},
            "2449": {"leader": "3711", "leader_name": "日月光投控 (ASX)", "reason": "封測同業，成熟封裝產能利用率受全球半導體景氣循環影響"}
        }

    def fetch_transcript(self, stock_code: str, transcript_id: Optional[str] = None) -> Dict[str, Any]:
        """
        抓取個股最新法說會逐字稿
        若 stock_code 在 GIDP 未收錄，自動啟動供應鏈龍頭外溢關聯
        """
        is_spillover = False
        spillover_info = None
        target_code = stock_code.strip().upper()

        if not transcript_id:
            res = self.client.get_transcripts_list(target_code, limit=3)
            items = res.get("data", [])
            
            # 若找不到且屬於已知供應鏈衛星廠，自動查詢關聯龍頭
            if not items and target_code in self.supply_chain_leaders:
                is_spillover = True
                spillover_info = self.supply_chain_leaders[target_code]
                leader_code = spillover_info["leader"]
                res = self.client.get_transcripts_list(leader_code, limit=3)
                items = res.get("data", [])

            if not items:
                return {
                    "success": False,
                    "error": f"找不到代碼 {stock_code} 的法說會逐字稿。請確認該股票是否有收錄，或傳入自訂逐字稿文字。",
                    "stock_code": stock_code
                }

            transcript_id = str(items[0]["id"])
            latest_meta = items[0]
        else:
            latest_meta = {}

        # 抓取全文
        detail_res = self.client.get_transcript_detail(transcript_id)
        if "data" not in detail_res:
            return {
                "success": False,
                "error": f"無法載入逐字稿詳細內容 (ID: {transcript_id})",
                "stock_code": stock_code
            }

        data = detail_res["data"]
        return {
            "success": True,
            "stock_code": stock_code,
            "transcript_id": transcript_id,
            "title": data.get("title", latest_meta.get("title", "")),
            "date": data.get("date", latest_meta.get("date", "")),
            "fiscalYear": data.get("fiscalYear", latest_meta.get("fiscalYear", "")),
            "fiscalPeriod": data.get("fiscalPeriod", latest_meta.get("fiscalPeriod", "")),
            "pdf_url": data.get("pdf", ""),
            "lines": data.get("transcript", []),
            "is_spillover": is_spillover,
            "spillover_info": spillover_info
        }

    def extract_guidance(self, lines: List[str]) -> Dict[str, Any]:
        """提取管理層重要指引：CAPEX、訂單能見度、財務預估"""
        capex_items = []
        visibility_items = []
        financial_guidance = []

        capex_patterns = [r"\bcapex\b", r"capital expenditure", r"invest heavily", r"investment from", r"capacity expansion", r"new fab", r"資本支出", r"擴產", r"建廠", r"新廠"]
        visibility_patterns = [r"backlog", r"visibility", r"lead time", r"order", r"ramp-up", r"ramp up", r"pipeline", r"sold out", r"tight supply", r"訂單", r"能見度", r"滿載", r"排單", r"交期"]
        financial_patterns = [r"guidance", r"expect.*revenue", r"gross margin", r"operating margin", r"basis points", r"sequential increase", r"毛利率", r"營益率", r"營收", r"指引", r"展望"]

        for idx, line in enumerate(lines):
            l_lower = line.lower()
            
            # CAPEX 檢索
            if any(re.search(p, l_lower) for p in capex_patterns):
                capex_items.append({
                    "line_no": idx + 1,
                    "text": line.strip()
                })

            # 訂單能見度
            if any(re.search(p, l_lower) for p in visibility_patterns):
                # 排除單純的免責聲明與客套話
                if not any(k in l_lower for k in ["safe harbor", "forward-looking statement", "risk factors"]):
                    visibility_items.append({
                        "line_no": idx + 1,
                        "text": line.strip()
                    })

            # 財務指標指引
            if any(re.search(p, l_lower) for p in financial_patterns):
                financial_guidance.append({
                    "line_no": idx + 1,
                    "text": line.strip()
                })

        # 判定 CAPEX 戰略屬性
        capex_summary = "持平維持"
        capex_text_all = " ".join([c["text"] for c in capex_items]).lower()
        if any(w in capex_text_all for w in ["significantly higher", "increase", "heavily", "expansion", "growth", "擴產", "上修", "建廠", "加碼投資"]):
            capex_summary = "積極擴張 (Expansionary)"
        elif any(w in capex_text_all for w in ["cut", "reduce", "cautious", "lower", "disciplined", "下修", "縮減", "保守", "暫緩"]):
            capex_summary = "審慎縮減 (Conservative)"

        # 判定能見度長度
        vis_summary = "維持常態 (1~2 季度)"
        vis_text_all = " ".join([v["text"] for v in visibility_items]).lower()
        if any(w in vis_text_all for w in ["beyond 2026", "2027", "full year", "several quarters", "multi-year", "sold out", "滿載", "年底", "明年", "供不應求"]):
            vis_summary = "極高 (排單至下半年或未來年度)"
        elif any(w in vis_text_all for w in ["soft", "low visibility", "short lead time", "sluggish", "短單", "能見度低", "保守", "去化"]):
            vis_summary = "偏低 (短期訂單為主)"

        return {
            "capex_stance": capex_summary,
            "capex_highlights": capex_items[:5],
            "order_visibility_stance": vis_summary,
            "visibility_highlights": visibility_items[:5],
            "financial_guidance_highlights": financial_guidance[:5]
        }

    def analyze_sentiment_and_confidence(self, lines: List[str]) -> Dict[str, Any]:
        """多空情緒語意與管理層信心指數評估"""
        total_score = 0.0
        bull_count = 0
        bear_count = 0
        firm_count = 0
        hesitant_count = 0
        
        evidence_sentences = []

        for idx, line in enumerate(lines):
            l_lower = line.lower()
            line_score = 0.0
            signals = []

            # 多方詞彙加權
            for w in self.bullish_strong:
                if w in l_lower:
                    line_score += 2.5
                    bull_count += 2
                    signals.append(f"+2.5({w})")
            for w in self.bullish_moderate:
                if w in l_lower:
                    line_score += 1.0
                    bull_count += 1
                    signals.append(f"+1.0({w})")

            # 空方詞彙扣分
            for w in self.bearish_strong:
                if w in l_lower:
                    line_score -= 2.5
                    bear_count += 2
                    signals.append(f"-2.5({w})")
            for w in self.bearish_moderate:
                if w in l_lower:
                    line_score -= 1.0
                    bear_count += 1
                    signals.append(f"-1.0({w})")

            # 信心詞彙
            for w in self.confidence_firm:
                if w in l_lower:
                    firm_count += 1
            for w in self.confidence_hesitant:
                if w in l_lower:
                    hesitant_count += 1

            if line_score != 0:
                total_score += line_score
                if len(evidence_sentences) < 8:
                    evidence_sentences.append({
                        "line_no": idx + 1,
                        "score": round(line_score, 1),
                        "signals": signals,
                        "text": line.strip()
                    })

        # 正規化得分到 -100 ~ +100
        denom = max(1, bull_count + bear_count)
        net_score = round((total_score / (denom * 1.5)) * 100, 1)
        net_score = max(-100.0, min(100.0, net_score))

        # 定調 Label 與純代碼 (Code)
        if net_score >= 20.0:
            sentiment_label = "Bullish (強烈樂觀)"
            sentiment_code = "BULLISH"
        elif net_score >= 5.0:
            sentiment_label = "Moderately Bullish (偏多正向)"
            sentiment_code = "MODERATELY_BULLISH"
        elif net_score <= -20.0:
            sentiment_label = "Bearish (保守悲觀)"
            sentiment_code = "BEARISH"
        elif net_score <= -5.0:
            sentiment_label = "Moderately Bearish (偏空謹慎)"
            sentiment_code = "MODERATELY_BEARISH"
        else:
            sentiment_label = "Neutral (持平審慎)"
            sentiment_code = "NEUTRAL"

        # 信心指數計算 (0 ~ 100)
        conf_total = firm_count + hesitant_count
        if conf_total == 0:
            confidence_score = 65.0
        else:
            confidence_score = round((firm_count / conf_total) * 100, 1)

        return {
            "net_sentiment_score": net_score,
            "sentiment_label": sentiment_label,
            "sentiment_code": sentiment_code,
            "label": sentiment_label,
            "confidence_score": confidence_score,
            "bull_signal_count": bull_count,
            "bear_signal_count": bear_count,
            "firm_statement_count": firm_count,
            "hesitant_statement_count": hesitant_count,
            "scored_evidence": evidence_sentences
        }

    def analyze_keyword_intensity(self, lines: List[str]) -> Dict[str, Any]:
        """關鍵字次數統計與主題密度追蹤"""
        stats = {}
        full_text = " ".join(lines).lower()

        for theme, words in self.keyword_taxonomy.items():
            count = 0
            matched_snippets = []
            
            for line_idx, line in enumerate(lines):
                l_lower = line.lower()
                matched_words = [w for w in words if w in l_lower]
                if matched_words:
                    count += len(matched_words)
                    if len(matched_snippets) < 3:
                        matched_snippets.append({
                            "line_no": line_idx + 1,
                            "words": matched_words,
                            "text": line.strip()
                        })

            # 計算關鍵字熱度評級
            if count >= 8:
                intensity = "極高 (核心焦點)"
            elif count >= 3:
                intensity = "高 (重點提及)"
            elif count >= 1:
                intensity = "中 (局部涉及)"
            else:
                intensity = "無 (未提及)"

            stats[theme] = {
                "count": count,
                "intensity": intensity,
                "snippets": matched_snippets
            }

        # 依出現次數降序排列
        sorted_themes = sorted(stats.items(), key=lambda x: x[1]["count"], reverse=True)
        return {
            "themes": stats,
            "ranking": [{"theme": t, "count": d["count"], "intensity": d["intensity"]} for t, d in sorted_themes]
        }

    def extract_qa_highlights(self, lines: List[str]) -> List[Dict[str, Any]]:
        """提煉問答環節重點 (Q&A Highlights)"""
        qa_pairs = []
        is_qa_section = False
        current_speaker = "Unknown"
        
        for idx, line in enumerate(lines):
            l_lower = line.lower()
            if any(q in l_lower for q in ["question and answer", "q&a", "open the floor", "first question"]):
                is_qa_section = True

            # 抓取包含問句或分析師提問標記的語句
            is_question = "?" in line or any(k in l_lower for k in ["could you talk about", "my question is", "wondering if"])
            is_management_answer = any(k in l_lower for k in ["thank you for the question", "as we mentioned", "to answer your question", "let me address"])

            if is_question or is_management_answer:
                qa_pairs.append({
                    "line_no": idx + 1,
                    "type": "Question" if is_question else "Management Answer",
                    "text": line.strip()
                })

        return qa_pairs[:6]

    def analyze_full_transcript(self, stock_code: str, transcript_id: Optional[str] = None, custom_text: Optional[str] = None) -> Dict[str, Any]:
        """端對端完整執行逐字稿 NLP 分析"""
        if custom_text:
            lines = [l.strip() for l in custom_text.split("\n") if l.strip()]
            fetch_meta = {
                "success": True,
                "stock_code": stock_code,
                "transcript_id": "CUSTOM_TEXT",
                "title": f"{stock_code} 自訂法說會逐字稿",
                "date": "最新",
                "lines": lines,
                "is_spillover": False
            }
        else:
            fetch_meta = self.fetch_transcript(stock_code, transcript_id)
            if not fetch_meta["success"]:
                return fetch_meta

            lines = fetch_meta["lines"]

        guidance = self.extract_guidance(lines)
        sentiment = self.analyze_sentiment_and_confidence(lines)
        keywords = self.analyze_keyword_intensity(lines)
        qa = self.extract_qa_highlights(lines)

        result = {
            "success": True,
            "stock_code": fetch_meta["stock_code"],
            "transcript_id": fetch_meta["transcript_id"],
            "title": fetch_meta.get("title", ""),
            "date": fetch_meta.get("date", ""),
            "fiscalYear": fetch_meta.get("fiscalYear", ""),
            "fiscalPeriod": fetch_meta.get("fiscalPeriod", ""),
            "pdf_url": fetch_meta.get("pdf_url", ""),
            "total_lines": len(lines),
            "is_spillover": fetch_meta.get("is_spillover", False),
            "spillover_info": fetch_meta.get("spillover_info"),
            "guidance": guidance,
            "sentiment": sentiment,
            "keyword_intensity": keywords,
            "qa_highlights": qa
        }

        return result

    def format_markdown_report(self, analysis_result: Dict[str, Any]) -> str:
        """產生機構級多空語意與管理層指引分析報告 (純文字/Markdown，無 LaTeX)"""
        stock = analysis_result.get("stock_code", "")
        if not analysis_result.get("success", True) or "sentiment" not in analysis_result:
            err_msg = analysis_result.get("error") or "缺少法說會分析結果（無逐字稿或情緒欄位）"
            return f"# 【優分析】法說會逐字稿剖析（{stock or '未知標的'}）\n\n> 無法產出報告：{err_msg}"
        title = analysis_result.get("title", "")
        date = analysis_result.get("date", "")
        sent = analysis_result["sentiment"]
        guid = analysis_result["guidance"]
        kw = analysis_result["keyword_intensity"]
        qa = analysis_result["qa_highlights"]

        md = []
        md.append(f"# 【優分析】法說會逐字稿 NLP 與管理層指引深度剖析")
        md.append(f"**分析標的**：`{stock}` | **法說標題**：{title} | **法說日期**：{date}")

        if analysis_result.get("is_spillover"):
            sp = analysis_result.get("spillover_info", {})
            md.append(f"> [!NOTE]")
            md.append(f"> **供應鏈龍頭外溢連動模式**：標的 `{stock}` 在手訂單與產業景氣與龍頭 `{sp.get('leader_name')}` 高度依存。以下指引採用龍頭法說會第一手管理層展望進行產業外溢推估。")
            md.append(f"> **連動成因**：{sp.get('reason')}\n")

        md.append("---")
        md.append("## 一、 管理層語氣情緒與信心指數評估 (Tone & Sentiment)")
        md.append(f"* **整體情緒定調**：**`{sent['sentiment_label']}`**")
        md.append(f"* **多空淨得分 (Net Sentiment Score)**：`{sent['net_sentiment_score']} / 100.0`")
        md.append(f"* **管理層信心指數 (Confidence Index)**：`{sent['confidence_score']} / 100.0`")
        md.append(f"* **語意信號統計**：多方正向詞彙 `{sent['bull_signal_count']}` 次 vs 空方保守詞彙 `{sent['bear_signal_count']}` 次")
        md.append(f"* **肯定度詞彙比**：確定承諾 `{sent['firm_statement_count']}` 次 vs 模糊避重就輕 `{sent['hesitant_statement_count']}` 次\n")

        md.append("### 核心情緒語意證據句：")
        for s in sent["scored_evidence"][:4]:
            signals_str = " ".join(s["signals"])
            md.append(f"- **[行號 {s['line_no']}]** (評分 `{s['score']}` | {signals_str})：\n  > \"{s['text']}\"")

        md.append("\n---")
        md.append("## 二、 管理層核心營運指引 (Management Guidance)")
        md.append(f"* **資本支出展望 (CAPEX Stance)**：**`{guid['capex_stance']}`**")
        md.append(f"* **訂單能見度 (Order Visibility)**：**`{guid['order_visibility_stance']}`**\n")

        md.append("### 1. 資本支出 (CAPEX) 與產能擴張摘要：")
        if guid["capex_highlights"]:
            for c in guid["capex_highlights"][:3]:
                md.append(f"- **[行號 {c['line_no']}]**：{c['text']}")
        else:
            md.append("- 未特別提及具體資本支出異動。")

        md.append("\n### 2. 訂單能見度與客戶需求摘要：")
        if guid["visibility_highlights"]:
            for v in guid["visibility_highlights"][:3]:
                md.append(f"- **[行號 {v['line_no']}]**：{v['text']}")
        else:
            md.append("- 訂單需求維持既有季度指引節奏。")

        md.append("\n### 3. 財務預估 (營收/毛利率/獲利目標)：")
        if guid["financial_guidance_highlights"]:
            for f in guid["financial_guidance_highlights"][:3]:
                md.append(f"- **[行號 {f['line_no']}]**：{f['text']}")
        else:
            md.append("- 未提供額外財務預估數據。")

        md.append("\n---")
        md.append("## 三、 產業關鍵字強度與次數統計 (Theme Intensity)")
        md.append("| 核心產業主題 | 出現次數 | 討論強度評級 | 關鍵意涵摘要 |")
        md.append("| :--- | :---: | :---: | :--- |")
        for rank in kw["ranking"]:
            t_name = rank["theme"]
            t_count = rank["count"]
            t_int = rank["intensity"]
            snippets = kw["themes"][t_name]["snippets"]
            sample_txt = (snippets[0]["text"][:60] + "...") if snippets else "無顯著討論"
            # 替換換行以防破壞表格
            sample_txt = sample_txt.replace("\n", " ")
            md.append(f"| **{t_name}** | `{t_count}` 次 | {t_int} | {sample_txt} |")

        if qa:
            md.append("\n---")
            md.append("## 四、 法人問答重點精華 (Q&A Highlights)")
            for q_item in qa[:4]:
                md.append(f"- **[{q_item['type']} - 行號 {q_item['line_no']}]**：\n  {q_item['text']}")

        md.append("\n---")
        md.append("## 五、 買方研究觀察重點 (Objective Research Takeaways)")
        score = sent["net_sentiment_score"]
        if score >= 15.0 and "積極擴張" in guid["capex_stance"]:
            takeaway = "管理層展現強烈擴張口吻，後續須以 1～2 季實際月營收年增、毛利率與資本支出兌現度進行反覆交叉驗證，防範過度樂觀預期落空。"
        elif score < 0 or "審慎縮減" in guid["capex_stance"]:
            takeaway = "管理層口吻趨於謹慎，透露庫存消化或終端需求雜訊，資本支出轉向防禦，重點追蹤後續存銷比與訂單能見度是否出現明確止穩訊號。"
        else:
            takeaway = "營運口吻維持穩健節奏，重點觀察後續季度訂單轉化為營業收入之進度，以及毛利率是否受到折舊或新製程稀釋衝擊。"
        md.append(f"> **客觀摘要**：{takeaway}")
        md.append("\n*免責聲明：本法說語意與指引核對結果僅供客觀研究參考，不構成任何投資推介或買賣建議。*")

        return "\n".join(md)

    # ── 5.5 B1 升級：管理層言行兌現度帳本與財報自動交叉核驗 ──────────────────

    @staticmethod
    def _default_ledger_path() -> Path:
        return Path(__file__).resolve().parent.parent / "private" / "data" / "guidance_ledger.json"

    @classmethod
    def load_guidance_claims(cls, path: Optional[Path] = None) -> List[Dict[str, Any]]:
        p = path or cls._default_ledger_path()
        if not p.exists():
            return []
        try:
            obj = json.loads(p.read_text(encoding="utf-8"))
            return obj if isinstance(obj, list) else []
        except Exception:
            return []

    @staticmethod
    def _next_quarters(base_q: str, count: int = 2) -> List[str]:
        m = re.fullmatch(r"(\d{4})Q([1-4])", str(base_q or "").strip().upper())
        if not m:
            return []
        y, s = int(m.group(1)), int(m.group(2))
        out: List[str] = []
        for _ in range(count):
            y, s = (y, s + 1) if s < 4 else (y + 1, 1)
            out.append(f"{y}Q{s}")
        return out

    @staticmethod
    def _yoy_quarter(q: str) -> Optional[str]:
        m = re.fullmatch(r"(\d{4})Q([1-4])", str(q or "").strip().upper())
        return f"{int(m.group(1)) - 1}Q{m.group(2)}" if m else None

    @classmethod
    def record_guidance_claim(
        cls,
        stock_code: str,
        base_quarter: str,
        *,
        rev_direction: str = "up",
        gm_direction: str = "up",
        inventory_stance: str = "normal",
        summary: str = "",
        source_note: str = "法說會指引",
        path: Optional[Path] = None,
    ) -> Dict[str, Any]:
        """記錄管理層於 base_quarter 法說會提出之未來 1～2 季指引方向（同股同季 upsert、原子寫入、UUID 編號）。"""
        import datetime as _dt
        import uuid as _uuid
        p = path or cls._default_ledger_path()
        claims = cls.load_guidance_claims(p)
        code = str(stock_code).strip()
        bq = str(base_quarter).strip().upper()
        if not re.fullmatch(r"\d{4}Q[1-4]", bq):
            raise ValueError(f"base_quarter 格式須為 YYYYQ[1-4]，收到：{base_quarter}")
        existing = next((c for c in claims if str(c.get("code", "")).strip() == code and str(c.get("base_quarter", "")).strip().upper() == bq), None)
        entry = {
            "id": existing["id"] if existing and existing.get("id") else f"gc_{code}_{bq}_{_uuid.uuid4().hex[:8]}",
            "code": code,
            "base_quarter": bq,
            "rev_direction": rev_direction if rev_direction in ("up", "flat", "down") else "up",
            "gm_direction": gm_direction if gm_direction in ("up", "flat", "down") else "up",
            "inventory_stance": inventory_stance,
            "summary": summary.strip(),
            "source_note": source_note,
            "recorded_at": _dt.datetime.now().isoformat(timespec="seconds"),
        }
        if existing is not None:
            claims = [entry if c is existing else c for c in claims]
        else:
            claims.append(entry)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp_p = p.with_suffix(p.suffix + ".tmp")
        tmp_p.write_text(json.dumps(claims, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp_p, p)
        return entry

    def extract_claim_from_text(
        self, stock_code: str, base_quarter: str, custom_text: str, *, save: bool = False, path: Optional[Path] = None
    ) -> Dict[str, Any]:
        """從法說會逐字稿或新聞摘要自動萃取結構化指引方向（營收／毛利／庫存），可選存檔至 guidance_ledger。"""
        res = self.analyze_full_transcript(stock_code, custom_text=custom_text)
        sent_score = res["sentiment"]["net_sentiment_score"]
        txt = custom_text.lower()
        rev_dir = "up" if (sent_score >= 5 or any(w in txt for w in ("revenue growth", "sequential increase", "營收成長", "逐季成長", "創高"))) else (
            "down" if (sent_score <= -5 or any(w in txt for w in ("revenue decline", "營收下滑", "衰退", "砍單"))) else "flat"
        )
        gm_dir = "up" if any(w in txt for w in ("margin expansion", "higher gross margin", "gross margin improve", "毛利率提升", "毛利率改善", "毛利上揚")) else (
            "down" if any(w in txt for w in ("margin pressure", "margin compression", "dilut", "毛利率下滑", "毛利承壓", "折舊稀釋")) else "flat"
        )
        inv_st = "digesting" if any(w in txt for w in ("inventory correction", "de-stock", "digestion", "去庫存", "庫存調整")) else (
            "replenish" if any(w in txt for w in ("replenish", "build inventory", "補庫存", "備料")) else "normal"
        )
        summary = (
            f"語意得分 {sent_score}｜CAPEX {res['guidance']['capex_stance']}｜"
            f"能見度 {res['guidance']['order_visibility_stance']}"
        )
        if save:
            return self.record_guidance_claim(
                stock_code, base_quarter, rev_direction=rev_dir, gm_direction=gm_dir,
                inventory_stance=inv_st, summary=summary, source_note="法說逐字稿自動萃取", path=path
            )
        return {
            "code": str(stock_code).strip(),
            "base_quarter": str(base_quarter).strip().upper(),
            "rev_direction": rev_dir,
            "gm_direction": gm_dir,
            "inventory_stance": inv_st,
            "summary": summary,
            "nlp": res,
        }

    @classmethod
    def verify_management_credibility(
        cls,
        stock_code: str,
        *,
        store=None,
        claims: Optional[List[Dict[str, Any]]] = None,
        path: Optional[Path] = None,
    ) -> Dict[str, Any]:
        """管理層言行兌現度交叉核驗：將 base_quarter 法說指引對照本機 fin_market/fin 後續 1～2 季真實財報。"""
        owned = False
        if store is None:
            try:
                from holdings.store import Store
            except ImportError:
                from .holdings.store import Store
            store = Store()
            owned = True
        try:
            code = str(stock_code).strip()
            nm = (store.names().get(code) or {}).get("name", code)
            fm_rows = store.series("fin_market", code, 16)
            fin_rows = store.series("fin", code, 16)
            fm_by_q = {r["date"]: r for r in fm_rows}
            fin_by_q = {r["date"]: r for r in fin_rows}
            all_qs = sorted(fm_by_q.keys())

            target_claims = [
                c for c in (claims if claims is not None else cls.load_guidance_claims(path))
                if str(c.get("code", "")).strip() == code
            ]
            if not target_claims:
                return {
                    "ok": True, "code": code, "name": nm, "checked_count": 0,
                    "overall_rating": "尚未建立該股法說指引紀錄",
                    "results": [],
                    "note": "可透過 record_guidance_claim 或傳入法說逐字稿自動萃取並登錄後再核驗。",
                }

            verified_list: List[Dict[str, Any]] = []
            pass_total = 0
            eval_total = 0

            for cl in target_claims:
                bq = str(cl.get("base_quarter", "")).strip().upper()
                base_r = fm_by_q.get(bq)
                # 嚴格只核對基準季後相鄰之第 1、2 季，絕不跳季誤比
                expected_next = cls._next_quarters(bq, count=2)
                follow_qs = [q for q in expected_next if q in fm_by_q]
                if not base_r or not follow_qs:
                    verified_list.append({
                        **cl,
                        "status": "pending",
                        "verdict": "待後續相鄰季報公告後核驗",
                        "follow_quarters": follow_qs,
                        "checks": [],
                    })
                    continue

                checks: List[Dict[str, Any]] = []
                base_rev = base_r.get("revenue_q")
                base_gm = (
                    round(base_r["gross_q"] / base_rev * 100.0, 2)
                    if (base_rev and base_rev > 0 and base_r.get("gross_q") is not None)
                    else None
                )
                last_fq = follow_qs[-1]
                fut_r = fm_by_q[last_fq]
                fut_rev = fut_r.get("revenue_q")
                fut_gm = (
                    round(fut_r["gross_q"] / fut_rev * 100.0, 2)
                    if (fut_rev and fut_rev > 0 and fut_r.get("gross_q") is not None)
                    else None
                )

                # 1. 核驗營收方向：優先改採後續季單季 YoY（排除 Q4→Q1 淡旺季失真），無去年同季基期才退回季對季並加註
                yoy_rates: List[float] = []
                for fq in follow_qs:
                    fr = fm_by_q[fq]
                    ly_q = cls._yoy_quarter(fq)
                    ly_r = fm_by_q.get(ly_q) if ly_q else None
                    if fr.get("revenue_q") is not None and ly_r and ly_r.get("revenue_q") and ly_r["revenue_q"] > 0:
                        yoy_rates.append((fr["revenue_q"] - ly_r["revenue_q"]) / ly_r["revenue_q"] * 100.0)

                if yoy_rates:
                    avg_yoy = round(sum(yoy_rates) / len(yoy_rates), 1)
                    exp_rev = cl.get("rev_direction", "up")
                    if exp_rev == "up":
                        hit = avg_yoy >= 3.0
                    elif exp_rev == "down":
                        hit = avg_yoy <= -3.0
                    else:
                        hit = abs(avg_yoy) <= 8.0
                    checks.append({
                        "metric": "營收 YoY 兌現（排除季節性）",
                        "promised": exp_rev,
                        "actual": f"後續均年增 {avg_yoy:+.1f}%（{'/'.join(follow_qs)} vs 去年同季）",
                        "fulfilled": hit,
                    })
                else:
                    fut_revs = [fm_by_q[q]["revenue_q"] for q in follow_qs if fm_by_q[q].get("revenue_q") is not None]
                    if base_rev and base_rev > 0 and fut_revs:
                        avg_fut_rev = sum(fut_revs) / len(fut_revs)
                        rev_chg_pct = round((avg_fut_rev - base_rev) / base_rev * 100.0, 1)
                        exp_rev = cl.get("rev_direction", "up")
                        if exp_rev == "up":
                            hit = rev_chg_pct >= 2.0
                        elif exp_rev == "down":
                            hit = rev_chg_pct <= -2.0
                        else:
                            hit = abs(rev_chg_pct) <= 8.0
                        checks.append({
                            "metric": "營收兌現（無去年同季基期，採季比）",
                            "promised": exp_rev,
                            "actual": f"{rev_chg_pct:+.1f}%（{bq} → {'/'.join(follow_qs)}）",
                            "fulfilled": hit,
                        })

                # 2. 核驗毛利率方向（後續最新季毛利率 vs 基準季）
                if base_gm is not None and fut_gm is not None:
                    gm_diff = round(fut_gm - base_gm, 2)
                    exp_gm = cl.get("gm_direction", "flat")
                    if exp_gm == "up":
                        hit_gm = gm_diff >= 0.3
                    elif exp_gm == "down":
                        hit_gm = gm_diff <= -0.3
                    else:
                        hit_gm = abs(gm_diff) <= 1.5
                    checks.append({
                        "metric": "毛利率兌現",
                        "promised": exp_gm,
                        "actual": f"{gm_diff:+.2f} 個百分點（{base_gm}% → {fut_gm}%）",
                        "fulfilled": hit_gm,
                    })

                # 3. 若有 Stage B 存貨資料且曾表態去庫存，核驗後續存貨是否下降
                if cl.get("inventory_stance") == "digesting" and bq in fin_by_q and last_fq in fin_by_q:
                    bi = fin_by_q[bq].get("inventory")
                    fi = fin_by_q[last_fq].get("inventory")
                    if bi and fi is not None:
                        inv_chg = round((fi - bi) / abs(bi) * 100.0, 1)
                        checks.append({
                            "metric": "去庫存兌現",
                            "promised": "庫存下降",
                            "actual": f"{inv_chg:+.1f}%（{bq} → {last_fq}）",
                            "fulfilled": inv_chg <= -2.0,
                        })

                hits = sum(1 for ck in checks if ck["fulfilled"])
                tot = len(checks)
                pass_total += hits
                eval_total += tot
                if tot == 0:
                    verdict = "資料缺席無法核對"
                    status = "insufficient"
                elif hits == tot:
                    verdict = f"高度兌現（{hits}/{tot} 項達標）"
                    status = "fulfilled"
                elif hits > 0:
                    verdict = f"部分兌現（{hits}/{tot} 項達標）"
                    status = "partial"
                else:
                    verdict = f"言過其實警示（0/{tot} 項達標，管理層口吻與財報背離）"
                    status = "missed"

                verified_list.append({
                    **cl,
                    "status": status,
                    "verdict": verdict,
                    "follow_quarters": follow_qs,
                    "checks": checks,
                })

            rate = round(pass_total / eval_total * 100.0, 1) if eval_total > 0 else None
            if rate is None:
                overall = "尚無已完成後續季報之可核對紀錄"
            elif rate >= 75.0:
                overall = f"言行高度一致（歷史兌現率 {rate}%）"
            elif rate >= 45.0:
                overall = f"言行中等偏分歧（歷史兌現率 {rate}%，須折價看待樂觀指引）"
            else:
                overall = f"言行落差偏大警示（歷史兌現率僅 {rate}%，對管理層口頭展望應從嚴驗證）"

            return {
                "ok": True,
                "code": code,
                "name": nm,
                "checked_count": len(verified_list),
                "fulfillment_rate_pct": rate,
                "overall_rating": overall,
                "results": verified_list,
                "disclaimer": "免責聲明：管理層言行兌現度由歷史法說指引與後續官方財報確定性對照產生，僅供客觀研究，不構成任何投資推介。",
            }
        finally:
            if owned:
                store.db.close()

    @classmethod
    def format_credibility_markdown(cls, res: Dict[str, Any]) -> str:
        L = [
            f"# UAnalyze 5.5 法說會管理層言行兌現度檢驗｜{res['code']} {res['name']}",
            f"> **總體信譽評估**：**{res['overall_rating']}**（共核對 {res['checked_count']} 筆法說紀錄）",
            "",
        ]
        if not res.get("results"):
            L.append(res.get("note", "尚無紀錄。"))
            return "\n".join(L)
        for item in res["results"]:
            L.append(f"### 基準季 `{item['base_quarter']}`｜判定：**{item['verdict']}**")
            if item.get("summary"):
                L.append(f"- 當時法說摘要：{item['summary']}")
            for ck in item.get("checks") or []:
                mark = "【兌現】" if ck["fulfilled"] else "【未達標】"
                L.append(f"  - {mark} {ck['metric']}（指引 `{ck['promised']}`）：實際 {ck['actual']}")
            L.append("")
        L.append(f"*{res.get('disclaimer', '')}*")
        return "\n".join(L)

if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="UAnalyze 法說會逐字稿 NLP 與管理層指引分析器")
    ap.add_argument("stock_code", nargs="?", default="2330", help="股票代號（預設 2330）")
    args = ap.parse_args()
    analyzer = UAnalyzeTranscriptAnalyzer()
    res = analyzer.analyze_full_transcript(args.stock_code)
    print(analyzer.format_markdown_report(res)[:2000])
