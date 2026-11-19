import os
import sys
from reportlab.lib.pagesizes import A4
from reportlab.lib import colors
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfbase.pdfmetrics import registerFontFamily
from reportlab.platypus import (
    SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, PageBreak, KeepTogether, HRFlowable
)
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.pdfgen import canvas

# 註冊中文字型 (微軟正黑體)
font_path_regular = 'C:/Windows/Fonts/msjh.ttc'
font_path_bold = 'C:/Windows/Fonts/msjhbd.ttc'

pdfmetrics.registerFont(TTFont('MSJH', font_path_regular, subfontIndex=0))
pdfmetrics.registerFont(TTFont('MSJH-Bold', font_path_bold, subfontIndex=0))
registerFontFamily('MSJH', normal='MSJH', bold='MSJH-Bold')

# 兩階段計算總頁數的 NumberedCanvas
class NumberedCanvas(canvas.Canvas):
    def __init__(self, *args, **kwargs):
        super(NumberedCanvas, self).__init__(*args, **kwargs)
        self._saved_page_states = []

    def showPage(self):
        self._saved_page_states.append(dict(self.__dict__))
        self._startPage()

    def save(self):
        num_pages = len(self._saved_page_states)
        for state in self._saved_page_states:
            self.__dict__.update(state)
            self.draw_page_decorations(num_pages)
            super(NumberedCanvas, self).showPage()
        super(NumberedCanvas, self).save()

    def draw_page_decorations(self, page_count):
        self.saveState()
        self.setFont('MSJH', 8)
        self.setFillColor(colors.HexColor('#6B7280'))

        page_w, page_h = A4

        # 頁首裝飾線與文字
        if self._pageNumber > 1:
            self.setStrokeColor(colors.HexColor('#CBD5E1'))
            self.setLineWidth(0.75)
            self.line(36, page_h - 28, page_w - 36, page_h - 28)
            self.drawString(36, page_h - 22, "優分析產業資料庫 · 跨產業多元旗艦兩階段DCF折現估值與深度分析報告")
            self.drawRightString(page_w - 36, page_h - 22, "機密等級：PROPRIETARY · 多元資產配置專題")

        # 頁尾裝飾線與頁碼
        self.setStrokeColor(colors.HexColor('#E2E8F0'))
        self.setLineWidth(0.5)
        self.line(36, 32, page_w - 36, 32)

        footer_text = f"第 {self._pageNumber} 頁 / 共 {page_count} 頁"
        self.drawRightString(page_w - 36, 20, footer_text)
        self.drawString(36, 20, "本報告基於優分析產業資料庫 Pro 官方後台 API 直連數據演算 · 嚴禁未經授權對外散佈")
        self.restoreState()

def build_pdf():
    pdf_path = "C:/Users/user/Desktop/UAnalyze/優分析跨產業多元標的兩階段折現估值與深度分析報告.pdf"
    
    # 邊距設定為 36pt (0.5 inch)，使 A4 空間最大化
    doc = SimpleDocTemplate(
        pdf_path,
        pagesize=A4,
        leftMargin=36,
        rightMargin=36,
        topMargin=36,
        bottomMargin=42
    )

    styles = getSampleStyleSheet()
    
    # 建立精確設計樣式
    title_style = ParagraphStyle(
        'DocTitle',
        parent=styles['Normal'],
        fontName='MSJH-Bold',
        fontSize=20,
        leading=24,
        textColor=colors.HexColor('#0F172A'),
        spaceAfter=4
    )
    
    subtitle_style = ParagraphStyle(
        'DocSubTitle',
        parent=styles['Normal'],
        fontName='MSJH',
        fontSize=9.5,
        leading=14,
        textColor=colors.HexColor('#475569'),
        spaceAfter=10
    )

    h1_style = ParagraphStyle(
        'SectionH1',
        parent=styles['Normal'],
        fontName='MSJH-Bold',
        fontSize=12.5,
        leading=16,
        textColor=colors.HexColor('#1E3A8A'),
        spaceBefore=8,
        spaceAfter=6
    )

    body_style = ParagraphStyle(
        'DocBody',
        parent=styles['Normal'],
        fontName='MSJH',
        fontSize=8.5,
        leading=12.5,
        textColor=colors.HexColor('#334155')
    )

    body_bold = ParagraphStyle(
        'DocBodyBold',
        parent=styles['Normal'],
        fontName='MSJH-Bold',
        fontSize=8.5,
        leading=12.5,
        textColor=colors.HexColor('#0F172A')
    )

    callout_style = ParagraphStyle(
        'DocCallout',
        parent=styles['Normal'],
        fontName='MSJH',
        fontSize=8.5,
        leading=12.5,
        textColor=colors.HexColor('#1E293B')
    )

    table_header_style = ParagraphStyle(
        'TH',
        parent=styles['Normal'],
        fontName='MSJH-Bold',
        fontSize=8,
        leading=10.5,
        textColor=colors.white,
        alignment=1
    )

    table_cell_style = ParagraphStyle(
        'TD',
        parent=styles['Normal'],
        fontName='MSJH',
        fontSize=8,
        leading=11,
        textColor=colors.HexColor('#1E293B'),
        alignment=1
    )

    table_cell_bold = ParagraphStyle(
        'TDBold',
        parent=styles['Normal'],
        fontName='MSJH-Bold',
        fontSize=8,
        leading=11,
        textColor=colors.HexColor('#0F172A'),
        alignment=1
    )

    story = []

    # ==================== PAGE 1 ====================
    story.append(Paragraph("優分析產業資料庫 · 跨產業多元標的兩階段 DCF 估值與量化分析", title_style))
    story.append(Paragraph("打破單一半導體設備集中度 · 橫跨伺服器機殼、雲端系統、生技CDMO、IC測試與重電變壓器五大板塊", subtitle_style))
    story.append(HRFlowable(width="100%", thickness=1.5, color=colors.HexColor('#1E3A8A'), spaceAfter=8))

    # 宏觀配置 callout
    macro_text = """<b>【資產配置核心宗旨】</b> 針對投資人對單一族群（CoWoS 與 CCL）過度集中之疑慮，本報告直接連線優分析 Pro 後台端點，自跌幅排行第 10 名以後及自選池中篩選出五大具備<b>實質合約負債支撐</b>、<b>法人共識獲利高成長</b>或<b>高殖利率抗跌防護</b>之不同產業旗艦。透過統一參數之兩階段現金流折現模型（WACC 9.2%~10.2%，終值永續成長率 2.0%），剔除情緒性踩踏雜訊，確立嚴格之安全邊際與估值定錨。"""
    
    macro_table = Table([[Paragraph(macro_text, callout_style)]], colWidths=[523])
    macro_table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor('#F1F5F9')),
        ('BOX', (0, 0), (-1, -1), 1, colors.HexColor('#CBD5E1')),
        ('TOPPADDING', (0, 0), (-1, -1), 6),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
        ('LEFTPADDING', (0, 0), (-1, -1), 8),
        ('RIGHTPADDING', (0, 0), (-1, -1), 8),
    ]))
    story.append(macro_table)
    story.append(Spacer(1, 10))

    story.append(Paragraph("一、跨產業五大旗艦標的 DCF 估值與評價定位總覽矩陣", h1_style))

    # 矩陣表格
    table_data = [
        [
            Paragraph("標的代號與名稱", table_header_style),
            Paragraph("核心產業板塊", table_header_style),
            Paragraph("目前現價", table_header_style),
            Paragraph("DCF基準合理價", table_header_style),
            Paragraph("安全邊際(折價)", table_header_style),
            Paragraph("樂觀目標價", table_header_style),
            Paragraph("悲觀防守價", table_header_style),
            Paragraph("2027前瞻PE", table_header_style),
            Paragraph("同業中位PE", table_header_style),
        ],
        [
            Paragraph("<b>8210 勤誠</b>", table_cell_bold),
            Paragraph("AI伺服器機殼/機構", table_cell_style),
            Paragraph("471.0 元", table_cell_style),
            Paragraph("<b>1,272.6 元</b>", table_cell_bold),
            Paragraph("<font color='#059669'><b>折價 63.0% (37折)</b></font>", table_cell_style),
            Paragraph("1,708.1 元", table_cell_style),
            Paragraph("784.0 元", table_cell_style),
            Paragraph("<b>9.84 倍</b>", table_cell_bold),
            Paragraph("13.7 倍", table_cell_style),
        ],
        [
            Paragraph("<b>6669 緯穎</b>", table_cell_bold),
            Paragraph("雲端伺服器系統ODM", table_cell_style),
            Paragraph("1,410.0 元", table_cell_style),
            Paragraph("<b>2,838.3 元</b>", table_cell_bold),
            Paragraph("<font color='#059669'><b>折價 50.3% (50折)</b></font>", table_cell_style),
            Paragraph("3,773.0 元", table_cell_style),
            Paragraph("1,774.1 元", table_cell_style),
            Paragraph("<b>6.95 倍</b>", table_cell_bold),
            Paragraph("13.7 倍", table_cell_style),
        ],
        [
            Paragraph("<b>6472 保瑞</b>", table_cell_bold),
            Paragraph("生技CDMO/藥品外銷", table_cell_style),
            Paragraph("311.0 元", table_cell_style),
            Paragraph("<b>714.5 元</b>", table_cell_bold),
            Paragraph("<font color='#059669'><b>折價 56.5% (43折)</b></font>", table_cell_style),
            Paragraph("947.5 元", table_cell_style),
            Paragraph("445.9 元", table_cell_style),
            Paragraph("<b>11.21 倍</b>", table_cell_bold),
            Paragraph("14.7 倍", table_cell_style),
        ],
        [
            Paragraph("<b>2449 京元電子</b>", table_cell_bold),
            Paragraph("晶圓針測/預燒Burn-in", table_cell_style),
            Paragraph("175.0 元", table_cell_style),
            Paragraph("<b>242.7 元</b>", table_cell_bold),
            Paragraph("<font color='#059669'><b>折價 27.9% (72折)</b></font>", table_cell_style),
            Paragraph("326.1 元", table_cell_style),
            Paragraph("149.7 元", table_cell_style),
            Paragraph("<b>13.02 倍</b>", table_cell_bold),
            Paragraph("20.3 倍", table_cell_style),
        ],
        [
            Paragraph("<b>1519 華城</b>", table_cell_bold),
            Paragraph("重電/變壓器電網外銷", table_cell_style),
            Paragraph("468.0 元", table_cell_style),
            Paragraph("<b>445.0 元</b>", table_cell_bold),
            Paragraph("<b>合理防守區間</b>", table_cell_style),
            Paragraph("600.1 元", table_cell_style),
            Paragraph("273.0 元", table_cell_style),
            Paragraph("<b>23.13 倍</b>", table_cell_bold),
            Paragraph("20.4 倍", table_cell_style),
        ],
    ]

    t = Table(table_data, colWidths=[62, 75, 48, 62, 76, 50, 50, 50, 50])
    t.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#1E3A8A')),
        ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#CBD5E1')),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#F8FAFC')]),
        ('TOPPADDING', (0, 0), (-1, -1), 5),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
        ('LEFTPADDING', (0, 0), (-1, -1), 3),
        ('RIGHTPADDING', (0, 0), (-1, -1), 3),
        ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
    ]))
    story.append(t)
    story.append(Spacer(1, 12))

    story.append(Paragraph("二、多元產業防禦與攻擊特徵量化解讀", h1_style))
    analysis_p1 = """
    <b>1. 估值空間最大之極端錯殺標的（8210 勤誠 & 6669 緯穎）：</b><br/>
    兩檔皆受惠全球 AI 資料中心資本支出爆發，且直接供應美系四大 CSP（微軟、亞馬遜、Meta、Google）。勤誠在歷史高點達 1,365 元，現價 471 元暴跌 65.5%，對應 2027 前瞻本益比僅 9.84 倍、2028 前瞻 PE 更降至 7.24 倍；緯穎 2027 年法人共識 EPS 超過 202 元，目前現價對應前瞻 PE 跌破 7 倍，且具備逾 11% 殖利率支撐。兩者 DCF 折現空間均達 50%~63% 以上。<br/><br/>
    <b>2. 剛性脫鉤景氣循環之避險旗艦（6472 保瑞）：</b><br/>
    生技醫藥不受半導體產能去化影響。保瑞在陸續完成美國無菌針劑與眼藥水工廠收購後，代工毛利綜效預計於 2027~2028 年全面爆發（法人預估 2028 EPS 飆升至 53.88 元，年增 94.3%）。目前股價自 903 元重挫至 311 元，本益比河流圖已滑落至歷史最下緣。<br/><br/>
    <b>3. 在手訂單最清晰之合約負債冠軍（1519 華城）：</b><br/>
    2026Q3 合約負債高達 <b>61.21 億元</b>，佔季營收比重達到驚人的 <b>102.1%</b>。現價 468 元已完全消除過去破千元的估值泡沫，精確落在 DCF 基準合理價 445 元附近，具備強大下檔支撐。
    """
    story.append(Paragraph(analysis_p1, body_style))

    story.append(PageBreak())

    # ==================== PAGE 2 ====================
    story.append(Paragraph("三、AI 伺服器供應鏈雙雄深度估值：8210 勤誠 與 6669 緯穎", h1_style))
    story.append(HRFlowable(width="100%", thickness=1, color=colors.HexColor('#CBD5E1'), spaceAfter=8))

    p2_content = """
    <b>【標的拆解 A：8210 勤誠（全球 AI 伺服器高密度機殼絕對霸主）】</b><br/>
    • <b>產業核心護城河</b>：勤誠在伺服器機殼領域市佔率全球第一，具備與晶片原廠（Nvidia MGX、GB200）共同開發專利機構件能力，能有效解決液冷快接頭漏液防護與高承載散熱機構變形痛點。<br/>
    • <b>優分析後台法人共識預估</b>：
      - 2026(估) EPS：<b>38.86 元</b>（成長 +33.74%），前瞻 PE 12.12 倍。<br/>
      - 2027(估) EPS：<b>47.87 元</b>（成長 +23.16%），前瞻 PE 9.84 倍。<br/>
      - 2028(估) EPS：<b>65.08 元</b>（成長 +35.96%），前瞻 PE 7.24 倍。<br/>
      - 2029(估) EPS：<b>110.79 元</b>（成長 +70.24%），前瞻 PE 4.25 倍。<br/>
    • <b>兩階段 DCF 估值結論</b>（WACC 9.5%，Terminal g 2.0%）：
      - <b>基準合理價：1,272.6 元</b>（現價 471 元，折價幅度 <b>63.0%</b>，現價相當於合理價 <b>37 折</b>）。<br/>
      - 樂觀情境：<b>1,708.1 元</b>；悲觀防守安全底價：<b>784.0 元</b>（悲觀底價仍顯著高於目前股價 66.5%）。<br/>
    • <b>同業中位數對比</b>：電腦週邊同業 PE 中位數為 13.7 倍，勤誠 2027 前瞻本益比僅 9.8 倍，評價遭無差別錯殺。<br/><br/>
    
    <b>【標的拆解 B：6669 緯穎（全球純度最高之雲端伺服器 ODM 巨頭）】</b><br/>
    • <b>產業核心護城河</b>：100% 業務專注於超大型公有雲資料中心，無 PC/消費電子包袱。主要客戶 Meta 與微軟資本支出維持年增 30%~40%，ASIC 與 GPU 伺服器同步放量。<br/>
    • <b>優分析後台一手財務數據</b>：
      - 在手合約負債：<b>56.90 億元</b>，高檔持續穩定交貨。<br/>
      - 2026(估) EPS：<b>153.84 元</b>，前瞻 PE 9.17 倍。<br/>
      - 2027(估) EPS：<b>202.94 元</b>（成長 +31.91%），前瞻 PE 6.95 倍。<br/>
      - 2028(估) EPS：<b>239.69 元</b>，前瞻 PE 5.88 倍。<br/>
    • <b>兩階段 DCF 估值結論</b>（WACC 9.5%，Terminal g 2.0%）：
      - <b>基準合理價：2,838.3 元</b>（現價 1,410 元，折價幅度 <b>50.3%</b>，相當於 <b>5 折</b>）。<br/>
      - 樂觀情境：<b>3,773.0 元</b>；悲觀防守安全底價：<b>1,774.1 元</b>。<br/>
    • <b>財務評價綜述</b>：股價自歷史最高 7,095 元回檔超過 80%，本益比跌破 7 倍，為歷史罕見的防禦性高現金流標的。
    """
    story.append(Paragraph(p2_content, body_style))
    story.append(Spacer(1, 8))

    # 伺服器雙雄財務對照表
    server_table_data = [
        [Paragraph("財務與估值指標", table_header_style), Paragraph("8210 勤誠", table_header_style), Paragraph("6669 緯穎", table_header_style)],
        [Paragraph("目前股價 / 歷史高點", table_cell_style), Paragraph("471.0 元 / 1,365 元 (-65.5%)", table_cell_style), Paragraph("1,410.0 元 / 7,095 元 (-80.1%)", table_cell_style)],
        [Paragraph("2026 預估 EPS / 前瞻 PE", table_cell_style), Paragraph("38.86 元 / 12.12 倍", table_cell_style), Paragraph("153.84 元 / 9.17 倍", table_cell_style)],
        [Paragraph("2027 預估 EPS / 前瞻 PE", table_cell_style), Paragraph("47.87 元 / 9.84 倍", table_cell_style), Paragraph("202.94 元 / 6.95 倍", table_cell_style)],
        [Paragraph("2028 預估 EPS / 前瞻 PE", table_cell_style), Paragraph("65.08 元 / 7.24 倍", table_cell_style), Paragraph("239.69 元 / 5.88 倍", table_cell_style)],
        [Paragraph("兩階段 DCF 基準合理價", table_cell_bold), Paragraph("<b>1,272.6 元 (折價 63.0%)</b>", table_cell_bold), Paragraph("<b>2,838.3 元 (折價 50.3%)</b>", table_cell_bold)],
        [Paragraph("悲觀情境防守底價", table_cell_style), Paragraph("784.0 元", table_cell_style), Paragraph("1,774.1 元", table_cell_style)],
    ]
    st = Table(server_table_data, colWidths=[160, 180, 183])
    st.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#1E3A8A')),
        ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#CBD5E1')),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#F8FAFC')]),
        ('TOPPADDING', (0, 0), (-1, -1), 4),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
        ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
    ]))
    story.append(st)

    story.append(PageBreak())

    # ==================== PAGE 3 ====================
    story.append(Paragraph("四、生技CDMO、晶圓測試與重電變壓器：6472、2449、1519", h1_style))
    story.append(HRFlowable(width="100%", thickness=1, color=colors.HexColor('#CBD5E1'), spaceAfter=8))

    p3_content = """
    <b>【標的拆解 C：6472 保瑞（台灣生技市值王與全球 CDMO 霸主）】</b><br/>
    • <b>產業角色</b>：完成收購美國 Upsher-Smith 與 Camden 廠後，成為亞洲少數兼具小分子與大分子針劑代工之跨國藥廠，完全不受科技業庫存與景氣回檔影響。<br/>
    • <b>法人預估</b>：2026 EPS 14.90 元（收購過渡期）；2027 EPS 飆升至 <b>27.73 元</b>（+86.1%）；2028 EPS 挑戰 <b>53.88 元</b>（+94.3%）。<br/>
    • <b>DCF 估值</b>（WACC 10.2%，Terminal g 2.0%）：<b>基準合理價 714.5 元</b>（現價 311 元，折價 <b>56.5%</b>，相當於 <b>43 折</b>）；樂觀 947.5 元，悲觀底價 445.9 元。<br/><br/>

    <b>【標的拆解 D：2449 京元電子（全球先進測試龍頭）】</b><br/>
    • <b>產業角色</b>：非設備廠，屬於晶片量產必經之「測試耗材與工時」。Nvidia Blackwell/Rubin 晶片功耗大增，測試時間翻倍，毛利率將顯著擴張。<br/>
    • <b>法人預估</b>：處分中國子公司底期確立後，2027 EPS 回升至 <b>13.44 元</b>（+67.88%），2028 EPS 上看 18.33 元。<br/>
    • <b>DCF 估值</b>（WACC 9.2%，Terminal g 2.0%）：<b>基準合理價 242.7 元</b>（現價 175 元，折價 <b>27.9%</b>）；樂觀 326.1 元，悲觀底價 149.7 元。<br/><br/>

    <b>【標的拆解 E：1519 華城（美國電網基建超高壓變壓器外銷霸主）】</b><br/>
    • <b>合約負債爆發</b>：2026Q3 合約負債達 <b>61.21 億元</b>，佔季營收比重達到 <b>102.1%</b>，在手外銷訂單能見度直通 2028 年。<br/>
    • <b>法人預估</b>：2026 EPS 14.69 元；2027 EPS 20.23 元；2028 EPS 27.01 元；2029 EPS 35.08 元。<br/>
    • <b>DCF 估值</b>（WACC 9.2%，Terminal g 2.0%）：<b>基準合理價 445.0 元</b>（現價 468 元，已精確落入合理定錨區間）；樂觀 600.1 元，悲觀底價 273.0 元。
    """
    story.append(Paragraph(p3_content, body_style))
    story.append(Spacer(1, 8))

    # 總結表格
    non_elec_data = [
        [Paragraph("標的與代號", table_header_style), Paragraph("所屬非設備產業", table_header_style), Paragraph("目前股價", table_header_style), Paragraph("2027 預估 EPS", table_header_style), Paragraph("DCF 基準合理價", table_header_style), Paragraph("安全邊際折價", table_header_style), Paragraph("在手核心資產/護城河", table_header_style)],
        [Paragraph("<b>6472 保瑞</b>", table_cell_bold), Paragraph("生技製藥代工", table_cell_style), Paragraph("311.0 元", table_cell_style), Paragraph("27.73 元", table_cell_style), Paragraph("<b>714.5 元</b>", table_cell_bold), Paragraph("<b>折價 56.5%</b>", table_cell_style), Paragraph("美國針劑廠併購毛利綜效", table_cell_style)],
        [Paragraph("<b>2449 京元電子</b>", table_cell_bold), Paragraph("半導體晶圓測試", table_cell_style), Paragraph("175.0 元", table_cell_style), Paragraph("13.44 元", table_cell_style), Paragraph("<b>242.7 元</b>", table_cell_bold), Paragraph("<b>折價 27.9%</b>", table_cell_style), Paragraph("Blackwell Burn-in 時長翻倍", table_cell_style)],
        [Paragraph("<b>1519 華城</b>", table_cell_bold), Paragraph("重電變壓器基建", table_cell_style), Paragraph("468.0 元", table_cell_style), Paragraph("20.23 元", table_cell_style), Paragraph("<b>445.0 元</b>", table_cell_bold), Paragraph("<b>合理防守區間</b>", table_cell_style), Paragraph("合約負債 61.2 億 (佔比 102%)", table_cell_style)],
    ]
    net = Table(non_elec_data, colWidths=[65, 80, 52, 68, 80, 78, 100])
    net.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#1E3A8A')),
        ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#CBD5E1')),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#F8FAFC')]),
        ('TOPPADDING', (0, 0), (-1, -1), 4),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
        ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
    ]))
    story.append(net)
    story.append(Spacer(1, 10))

    final_callout = """<b>【機構級多元配置決策結論】</b><br/>
    若欲降低半導體設備單一產業之持股震盪風險，建議首選<b>8210 勤誠（折價 63.0%）</b>與<b>6669 緯穎（折價 50.3%）</b>作為攻擊型錯殺核心；並納入<b>6472 保瑞（折價 56.5%）</b>作為剛性脫鉤之非電子防禦資產；而<b>1519 華城</b>則以 61 億元合約負債提供最扎實之實質營收護城河。五檔標的均具備獨立驅動邏輯，能有效分散產業集中風險。"""
    
    final_table = Table([[Paragraph(final_callout, callout_style)]], colWidths=[523])
    final_table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor('#EFF6FF')),
        ('BOX', (0, 0), (-1, -1), 1, colors.HexColor('#93C5FD')),
        ('TOPPADDING', (0, 0), (-1, -1), 6),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
        ('LEFTPADDING', (0, 0), (-1, -1), 8),
        ('RIGHTPADDING', (0, 0), (-1, -1), 8),
    ]))
    story.append(final_table)

    doc.build(story, canvasmaker=NumberedCanvas)
    print(f"PDF 產出完成：{pdf_path}")

if __name__ == '__main__':
    build_pdf()
