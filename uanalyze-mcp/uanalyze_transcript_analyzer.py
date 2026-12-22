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

import math
import os
import sys
import json
import re
import tempfile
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

            def _is_negated(text_l: str, kw: str) -> bool:
                pos = text_l.find(kw)
                if pos <= 0:
                    return False
                window = text_l[max(0, pos - 28):pos]
                neg_tokens = (
                    "not ", "no longer", "never ", "unlikely", "without ", "hardly ",
                    "fail to", "unable to", "don't ", "doesn't ", "didn't ", "won't ",
                    "不再", "不認為", "不預期", "無法", "難以", "並非", "未能", "沒有", "沒辦法", "不見", "不及",
                )
                return any(nt in window for nt in neg_tokens)

            # 多方詞彙加權（含否定詞視窗反轉防護）
            for w in self.bullish_strong:
                if w in l_lower:
                    if _is_negated(l_lower, w):
                        line_score -= 1.5
                        bear_count += 1
                        signals.append(f"-1.5(NEG:{w})")
                    else:
                        line_score += 2.5
                        bull_count += 2
                        signals.append(f"+2.5({w})")
            for w in self.bullish_moderate:
                if w in l_lower:
                    if _is_negated(l_lower, w):
                        line_score -= 0.8
                        bear_count += 1
                        signals.append(f"-0.8(NEG:{w})")
                    else:
                        line_score += 1.0
                        bull_count += 1
                        signals.append(f"+1.0({w})")

            # 空方詞彙扣分（含否定詞視窗反轉防護）
            for w in self.bearish_strong:
                if w in l_lower:
                    if _is_negated(l_lower, w):
                        line_score += 1.0
                        bull_count += 1
                        signals.append(f"+1.0(NEG:{w})")
                    else:
                        line_score -= 2.5
                        bear_count += 2
                        signals.append(f"-2.5({w})")
            for w in self.bearish_moderate:
                if w in l_lower:
                    if _is_negated(l_lower, w):
                        line_score += 0.5
                        bull_count += 1
                        signals.append(f"+0.5(NEG:{w})")
                    else:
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
        if not analysis_result.get("success", True) or not isinstance(analysis_result.get("sentiment"), dict):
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
            sp = analysis_result.get("spillover_info") or {}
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
        obj = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(obj, list):
            raise ValueError(f"guidance ledger 格式損毀（預期 list）：{p.name}")
        return obj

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
        payload = json.dumps(claims, ensure_ascii=False, indent=2, allow_nan=False).encode("utf-8")
        tmp_name = None
        try:
            with tempfile.NamedTemporaryFile(dir=str(p.parent), prefix=f".{p.name}.", suffix=".tmp", delete=False) as tf:
                tmp_name = tf.name
                tf.write(payload)
                tf.flush()
                os.fsync(tf.fileno())
            os.replace(tmp_name, p)
        finally:
            if tmp_name and os.path.exists(tmp_name):
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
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


def diff_transcripts(
    prev_analysis: Dict[str, Any],
    curr_analysis: Dict[str, Any],
) -> Dict[str, Any]:
    """跨季法說逐字稿語氣與焦點偏移比較（QoQ Transcript Diff）。"""
    p_sent = prev_analysis.get("sentiment") or {}
    c_sent = curr_analysis.get("sentiment") or {}
    prev_score = float(p_sent.get("net_sentiment_score", 0.0) or 0.0)
    curr_score = float(c_sent.get("net_sentiment_score", 0.0) or 0.0)
    sent_delta = round(curr_score - prev_score, 1)

    prev_conf = float(p_sent.get("confidence_score", 65.0) or 65.0)
    curr_conf = float(c_sent.get("confidence_score", 65.0) or 65.0)
    conf_delta = round(curr_conf - prev_conf, 1)

    if sent_delta >= 12.0:
        stance_shift = "明顯轉樂觀"
    elif sent_delta >= 4.0:
        stance_shift = "溫和轉多"
    elif sent_delta <= -12.0:
        stance_shift = "明顯轉保守"
    elif sent_delta <= -4.0:
        stance_shift = "溫和轉謹慎"
    else:
        stance_shift = "語氣持平"

    def _extract_themes(a: Dict[str, Any]) -> Dict[str, Any]:
        kw = a.get("keyword_intensity")
        if isinstance(kw, dict):
            if isinstance(kw.get("themes"), dict):
                return kw["themes"]
            if "themes" not in kw and "ranking" not in kw:
                return kw
        th = a.get("themes")
        return th if isinstance(th, dict) else {}

    p_kw = _extract_themes(prev_analysis)
    c_kw = _extract_themes(curr_analysis)
    all_themes = sorted(set(p_kw.keys()) | set(c_kw.keys()))

    def _cnt(d: Dict[str, Any], k: str) -> int:
        v = d.get(k)
        if isinstance(v, dict):
            v = v.get("count", 0)
        if v is None or isinstance(v, bool):
            return 0
        try:
            fv = float(v)
            return int(fv) if math.isfinite(fv) else 0
        except (TypeError, ValueError):
            return 0

    topic_deltas: List[Dict[str, Any]] = []
    emerging: List[Dict[str, Any]] = []
    fading: List[Dict[str, Any]] = []
    for th in all_themes:
        pc = _cnt(p_kw, th)
        cc = _cnt(c_kw, th)
        delta = cc - pc
        row = {"topic": th, "prev_count": pc, "curr_count": cc, "delta": delta}
        topic_deltas.append(row)
        if cc > pc and (pc == 0 or delta >= 2):
            emerging.append(row)
        elif cc < pc and (cc == 0 or delta <= -2):
            fading.append(row)

    emerging.sort(key=lambda x: (-x["delta"], -x["curr_count"], x["topic"]))
    fading.sort(key=lambda x: (x["delta"], x["curr_count"], x["topic"]))

    em_txt = "、".join(f"{x['topic']}({x['prev_count']}→{x['curr_count']})" for x in emerging[:3]) or "無顯著新增焦點"
    fd_txt = "、".join(f"{x['topic']}({x['prev_count']}→{x['curr_count']})" for x in fading[:3]) or "無顯著淡出焦點"
    summary = (
        f"語氣{stance_shift}（情緒分數 {prev_score:+.1f} → {curr_score:+.1f}，變動 {sent_delta:+.1f}；"
        f"信心 {prev_conf:.1f} → {curr_conf:.1f}）；升溫主題：{em_txt}；降溫主題：{fd_txt}。"
    )
    vanished_major = [x["topic"] for x in fading if x["prev_count"] >= 3 and x["curr_count"] == 0]
    diversion_warning: Optional[str] = None
    if sent_delta >= 10.0 and vanished_major:
        diversion_warning = (
            f"管理層話術轉移警示：語氣大幅轉多（{sent_delta:+.1f}），但上季高頻議題「{'、'.join(vanished_major[:3])}」"
            "本季突然歸零，請人工查核原文是否刻意淡化既有風險，並以下季財報硬數據驗證。"
        )

    evidence_snippets: Dict[str, List[str]] = {}
    for row in (emerging[:3] + fading[:2]):
        th = row["topic"]
        c_box = c_kw.get(th) if isinstance(c_kw.get(th), dict) else {}
        snips = [s.get("text", "") for s in (c_box.get("snippets") or []) if isinstance(s, dict) and s.get("text")]
        if snips:
            evidence_snippets[th] = snips[:2]

    return {
        "prev_sentiment_score": prev_score,
        "curr_sentiment_score": curr_score,
        "sentiment_delta": sent_delta,
        "prev_confidence_score": prev_conf,
        "curr_confidence_score": curr_conf,
        "confidence_delta": conf_delta,
        "stance_shift": stance_shift,
        "emerging_topics": emerging,
        "fading_topics": fading,
        "topic_deltas": topic_deltas,
        "diversion_warning": diversion_warning,
        "evidence_snippets": evidence_snippets,
        "executive_summary": summary,
    }


def auto_verify_guidance_against_db(
    code: str,
    guided_metric: str,
    guided_low: float,
    guided_high: float,
    period: str,
    store: Any,
    *,
    path: Optional[Path] = None,
) -> Dict[str, Any]:
    """將管理層法說指引直接對照 market.db 實際季報／月營收，自動判定 beat/meet/miss 並寫入誠信帳本。"""
    from holdings.catalyst_engine import CATALYST_FILE, get_management_credibility, record_guidance_check

    code_s = str(code).strip()
    metric_key = str(guided_metric).strip().lower()
    period_s = str(period).strip().upper()
    actual: Optional[float] = None
    unit = "%"

    if metric_key in ("gm", "gross_margin", "毛利率", "opm", "op_margin", "營益率", "eps"):
        row = store.db.execute(
            "SELECT revenue_q, gross_q, op_inc_q, eps_q FROM fin_market WHERE code=? AND date=?",
            (code_s, period_s),
        ).fetchone()
        if row:
            rev_q, gross_q, op_q, eps_q = row
            if metric_key in ("gm", "gross_margin", "毛利率") and rev_q and gross_q is not None:
                actual = round(float(gross_q) / float(rev_q) * 100.0, 2)
            elif metric_key in ("opm", "op_margin", "營益率") and rev_q and op_q is not None:
                actual = round(float(op_q) / float(rev_q) * 100.0, 2)
            elif metric_key == "eps" and eps_q is not None:
                actual = round(float(eps_q), 2)
                unit = "元"
    elif metric_key in ("rev_yoy", "revenue_yoy", "營收年增", "cum_yoy"):
        if re.fullmatch(r"\d{4}-\d{2}", period_s):
            col = "cum_yoy" if metric_key == "cum_yoy" else "yoy"
            row = store.db.execute(
                f"SELECT {col} FROM revenue WHERE code=? AND date=?",
                (code_s, period_s),
            ).fetchone()
            if row and row[0] is not None:
                actual = round(float(row[0]), 2)
        elif re.fullmatch(r"\d{4}Q[1-4]", period_s):
            prev_p = f"{int(period_s[:4]) - 1}{period_s[4:]}"
            r_cur = store.db.execute(
                "SELECT revenue_q FROM fin_market WHERE code=? AND date=?",
                (code_s, period_s),
            ).fetchone()
            r_prv = store.db.execute(
                "SELECT revenue_q FROM fin_market WHERE code=? AND date=?",
                (code_s, prev_p),
            ).fetchone()
            if r_cur and r_prv and r_cur[0] is not None and r_prv[0]:
                actual = round((float(r_cur[0]) - float(r_prv[0])) / abs(float(r_prv[0])) * 100.0, 2)

    if actual is None:
        return {
            "ok": False,
            "code": code_s,
            "period": period_s,
            "metric": guided_metric,
            "error": f"market.db 尚無 {code_s} 於 {period_s} 之 {guided_metric} 實際財報資料",
        }

    if isinstance(guided_low, bool) or isinstance(guided_high, bool):
        return {
            "ok": False,
            "code": code_s,
            "period": period_s,
            "metric": guided_metric,
            "error": "指引區間不可為布林值，拒絕寫入誠信帳本",
        }
    try:
        g_lo = float(guided_low)
        g_hi = float(guided_high)
    except (TypeError, ValueError):
        return {
            "ok": False,
            "code": code_s,
            "period": period_s,
            "metric": guided_metric,
            "error": "指引區間須為有效數值，拒絕寫入誠信帳本",
        }
    if not (math.isfinite(g_lo) and math.isfinite(g_hi) and math.isfinite(actual)):
        return {
            "ok": False,
            "code": code_s,
            "period": period_s,
            "metric": guided_metric,
            "error": "指引區間或實際數值非有限數值（NaN/Inf），拒絕寫入誠信帳本",
        }
    lo = min(g_lo, g_hi)
    hi = max(g_lo, g_hi)
    if actual > hi:
        verdict = "beat"
    elif actual < lo:
        verdict = "miss"
    else:
        verdict = "meet"

    target_path = path if path is not None else CATALYST_FILE
    guided_str = f"{lo:g}~{hi:g}{unit}" if lo != hi else f"{lo:g}{unit}"
    actual_str = f"{actual:g}{unit}"
    rec = record_guidance_check(
        code=code_s,
        period=period_s,
        metric=guided_metric,
        guided=guided_str,
        actual=actual_str,
        verdict=verdict,
        note="auto_verify_guidance_against_db 自動對帳",
        path=target_path,
    )
    cred = get_management_credibility(code_s, path=target_path)
    return {
        "ok": True,
        "code": code_s,
        "period": period_s,
        "metric": guided_metric,
        "guided_low": lo,
        "guided_high": hi,
        "actual": actual,
        "unit": unit,
        "verdict": verdict,
        "record": rec,
        "credibility": cred,
    }


def _quarter_to_months(q: str) -> List[str]:
    m = re.fullmatch(r"(\d{4})Q([1-4])", str(q or "").strip().upper())
    if not m:
        return []
    y, s = int(m.group(1)), int(m.group(2))
    start_m = (s - 1) * 3 + 1
    return [f"{y}-{mm:02d}" for mm in range(start_m, start_m + 3)]


def backtest_management_credibility(
    store: Any,
    stock_code: str,
    *,
    claims: Optional[List[Dict[str, Any]]] = None,
    guidance_path: Optional[Path] = None,
    catalyst_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """跨季法說承諾 × 季報 × 月營收 QTD 自動回測打分器（含過度樂觀偏誤率）。

    解決單看季報時的空窗盲區：
    1. 若後續季報（fin_market）已公告 → 以單季營收 YoY 與毛利率變動正式打分（權重 1.0）。
    2. 若後續季報尚未公告 → 自動退回 revenue 表抓取該季已公告之月營收（QTD）計算暫評分數（權重 0.6），標註 provisional_qtd。
    3. 同時彙整 catalysts.json 內之數值型 guidance_checks（beat/meet/miss），輸出 0~100 綜合誠信分與過度樂觀偏誤率（optimism_bias_pct）。
    """
    from holdings.catalyst_engine import CATALYST_FILE, get_management_credibility

    code = str(stock_code).strip()
    nm = (store.names().get(code) or {}).get("name", code) if hasattr(store, "names") else code
    base_res = UAnalyzeTranscriptAnalyzer.verify_management_credibility(
        code, store=store, claims=claims, path=guidance_path
    )

    # 讀取月營收索引供季報空窗期 QTD 暫評使用
    rev_by_ym: Dict[str, Dict[str, Any]] = {}
    try:
        for r in store.db.execute(
            "SELECT date, revenue, yoy, cum_yoy FROM revenue WHERE code=? ORDER BY date DESC LIMIT 36",
            (code,),
        ).fetchall():
            rev_by_ym[str(r[0])] = {
                "revenue": float(r[1]) if r[1] is not None else None,
                "yoy": float(r[2]) if r[2] is not None else None,
                "cum_yoy": float(r[3]) if r[3] is not None else None,
            }
    except Exception:
        pass

    weighted_hits = 0.0
    weighted_total = 0.0
    verified_count = 0
    qtd_provisional_count = 0
    pending_count = 0
    bull_eval_total = 0
    bull_miss_total = 0
    enriched_results: List[Dict[str, Any]] = []

    for item in (base_res.get("results") or []):
        status = item.get("status")
        if status != "pending":
            verified_count += 1
            for ck in (item.get("checks") or []):
                weighted_total += 1.0
                if ck.get("fulfilled"):
                    weighted_hits += 1.0
                if ck.get("promised") == "up":
                    bull_eval_total += 1
                    if not ck.get("fulfilled"):
                        bull_miss_total += 1
            enriched_results.append(item)
            continue

        # 季報尚未公告：改用目標下一季之已公告月營收（QTD）暫評
        bq = str(item.get("base_quarter", "")).strip().upper()
        next_qs = UAnalyzeTranscriptAnalyzer._next_quarters(bq, count=1)
        qtd_checks: List[Dict[str, Any]] = []
        if next_qs:
            tq = next_qs[0]
            months = _quarter_to_months(tq)
            hits_m = [(ym, rev_by_ym[ym]) for ym in months if ym in rev_by_ym and rev_by_ym[ym].get("yoy") is not None]
            if hits_m:
                avg_qtd_yoy = round(sum(x[1]["yoy"] for x in hits_m) / len(hits_m), 1)
                exp_rev = item.get("rev_direction", "up")
                if exp_rev == "up":
                    hit = avg_qtd_yoy >= 3.0
                elif exp_rev == "down":
                    hit = avg_qtd_yoy <= -3.0
                else:
                    hit = abs(avg_qtd_yoy) <= 8.0
                qtd_checks.append({
                    "metric": f"月營收 QTD 暫評（{tq} 已公告 {len(hits_m)}/3 個月）",
                    "promised": exp_rev,
                    "actual": f"已公告月均年增 {avg_qtd_yoy:+.1f}%（{','.join(x[0] for x in hits_m)}）",
                    "fulfilled": hit,
                    "provisional": True,
                })
                weighted_total += 0.6
                if hit:
                    weighted_hits += 0.6
                if exp_rev == "up":
                    bull_eval_total += 1
                    if not hit:
                        bull_miss_total += 1

        if qtd_checks:
            qtd_provisional_count += 1
            hit_flag = qtd_checks[0]["fulfilled"]
            enriched_results.append({
                **item,
                "status": "provisional_qtd",
                "verdict": "月營收 QTD 暫評達標（季報未出，權重 0.6）" if hit_flag else "月營收 QTD 暫評落後警示（季報未出，權重 0.6）",
                "checks": qtd_checks,
            })
        else:
            pending_count += 1
            enriched_results.append(item)

    # 併入 catalysts.json 數值型 guidance_checks
    cat_cred = get_management_credibility(code, path=(catalyst_path or CATALYST_FILE))
    num_records = cat_cred.get("records") or []
    for nr in num_records:
        v = nr.get("verdict")
        if v in ("beat", "meet", "miss"):
            verified_count += 1
            weighted_total += 1.0
            if v in ("beat", "meet"):
                weighted_hits += 1.0
            bull_eval_total += 1
            if v == "miss":
                bull_miss_total += 1

    composite_score = round(weighted_hits / weighted_total * 100.0, 1) if weighted_total > 0 else None
    optimism_bias_pct = round(bull_miss_total / bull_eval_total * 100.0, 1) if bull_eval_total > 0 else None

    if composite_score is None:
        tier = "樣本不足（尚無可核對之歷史法說指引）"
    elif composite_score >= 75.0:
        tier = f"高可信度（綜合誠信分 {composite_score}/100）"
    elif composite_score >= 45.0:
        tier = f"中性偏分歧（綜合誠信分 {composite_score}/100，建議對樂觀指引打折）"
    else:
        tier = f"畫餅警示（綜合誠信分僅 {composite_score}/100，歷史承諾屢次落空）"

    return {
        "ok": True,
        "code": code,
        "name": nm,
        "composite_score": composite_score,
        "tier": tier,
        "optimism_bias_pct": optimism_bias_pct,
        "verified_count": verified_count,
        "qtd_provisional_count": qtd_provisional_count,
        "pending_count": pending_count,
        "numeric_guidance_summary": cat_cred,
        "results": enriched_results,
        "disclaimer": "免責聲明：跨季誠信回測由歷史法說指引對照官方季報與月營收確定性計算，僅供研究參考，不構成任何投資推介。",
    }


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="UAnalyze 法說會逐字稿 NLP 與管理層指引分析器")
    ap.add_argument("stock_code", nargs="?", default="2330", help="股票代號（預設 2330）")
    args = ap.parse_args()
    analyzer = UAnalyzeTranscriptAnalyzer()
    res = analyzer.analyze_full_transcript(args.stock_code)
    print(analyzer.format_markdown_report(res)[:2000])
