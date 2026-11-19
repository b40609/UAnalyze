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
    from .uanalyze_client import UAnalyzeClient
except ImportError:
    from uanalyze_client import UAnalyzeClient

class UAnalyzeTranscriptAnalyzer:
    def __init__(self, client: Optional[UAnalyzeClient] = None):
        self.client = client or UAnalyzeClient()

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

        # 情感詞庫字典 (多空信號與信心加權)
        self.bullish_strong = [
            "unprecedented", "tremendous", "surge", "breakout", "sold out", 
            "record high", "highly confident", "robust acceleration", "triple digit", 
            "outperform", "tight supply", "expanding aggressively"
        ]
        self.bullish_moderate = [
            "solid", "strong", "positive", "increase", "resilient", "momentum", 
            "ramp", "expand", "healthy", "on track", "exceed", "growth", 
            "optimistic", "favorable", "upside", "better than expected"
        ]
        self.bearish_strong = [
            "collapse", "severe", "slump", "sharp decline", "massive cancellation", 
            "cut guidance", "impaired", "freeze capex", "crash", "plunge"
        ]
        self.bearish_moderate = [
            "headwind", "soften", "sluggish", "digestion", "weakness", "delay", 
            "cautious", "uncertainty", "drop", "drag", "pressure", "downside", 
            "slower", "slight decrease", "challenging", "conservative", "lower"
        ]
        self.confidence_firm = [
            "we expect", "we are confident", "clearly", "definitely", "committed", 
            "on track", "high visibility", "we firmly believe", "guarantee"
        ]
        self.confidence_hesitant = [
            "hard to predict", "might", "maybe", "depends on", "volatile", 
            "low visibility", "unpredictable", "it remains to be seen", "difficult to say"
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

        capex_patterns = [r"\bcapex\b", r"capital expenditure", r"invest heavily", r"investment from", r"capacity expansion", r"new fab"]
        visibility_patterns = [r"backlog", r"visibility", r"lead time", r"order", r"ramp-up", r"ramp up", r"pipeline", r"sold out", r"tight supply"]
        financial_patterns = [r"guidance", r"expect.*revenue", r"gross margin", r"operating margin", r"basis points", r"sequential increase"]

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
        if any(w in capex_text_all for w in ["significantly higher", "increase", "heavily", "expansion", "growth"]):
            capex_summary = "積極擴張 (Expansionary)"
        elif any(w in capex_text_all for w in ["cut", "reduce", "cautious", "lower", "disciplined"]):
            capex_summary = "審慎縮減 (Conservative)"

        # 判定能見度長度
        vis_summary = "維持常態 (1~2 季度)"
        vis_text_all = " ".join([v["text"] for v in visibility_items]).lower()
        if any(w in vis_text_all for w in ["beyond 2026", "2027", "full year", "several quarters", "multi-year", "sold out"]):
            vis_summary = "極高 (排單至下半年或未來年度)"
        elif any(w in vis_text_all for w in ["soft", "low visibility", "short lead time", "sluggish"]):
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
        stock = analysis_result["stock_code"]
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
        md.append("## 五、 買方投委會決策意涵 (Institutional Takeaways)")
        score = sent["net_sentiment_score"]
        if score >= 15.0 and "積極擴張" in guid["capex_stance"]:
            takeaway = "管理層展現極高戰略擴張意志，且供需缺口持續擴大，配合高強度關鍵字放量，處於獲利主升段或成長擴張期。適合順勢續抱或逢回加碼。"
        elif score < 0 or "審慎縮減" in guid["capex_stance"]:
            takeaway = "管理層口吻趨於謹慎，透露庫存消化或終端需求雜訊，資本支出轉向防禦，建議嚴控安全邊際，靜待存銷比明確反轉信號。"
        else:
            takeaway = "營運維持穩健節奏，重點觀察後續季度訂單轉化為營業收入之進度，以及毛利率是否受到折舊或新製程稀釋衝擊。"
        md.append(f"> **結論**：{takeaway}")

        return "\n".join(md)

if __name__ == "__main__":
    analyzer = UAnalyzeTranscriptAnalyzer()
    print("Testing 2330 (TSMC)...")
    res_2330 = analyzer.analyze_full_transcript("2330")
    print("2330 Sentiment:", res_2330["sentiment"]["sentiment_label"])
    print("2330 CAPEX:", res_2330["guidance"]["capex_stance"])
    print("\n" + analyzer.format_markdown_report(res_2330)[:1200])
