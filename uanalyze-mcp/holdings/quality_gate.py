"""UAnalyze 6.0 雙重守門員：正面機構專業度硬閘門（Competence Gate）× 負面合規紅線閘門（Compliance Gate）。

設計動機（借鏡 rollingSirius/equity-research-skill MIT check_research_output.py 架構模式並針對台股本體論內化）：
- 單純只靠 `debate.assert_clean_debate()` 檢查負面禁語，會產生「越空洞、越像免費財經網站廢話越容易過關」的單邊獎懲偏誤。
- 本模組強制對單股與投資組合複合檔案（Dossier）執行正面深度完整性檢查：
  1. 商業模式本體論與林區分類定錨
  2. 雙軌反推 DCF（軌道 A 會計 EPS vs 軌道 B ROIC 再投資校準 FCF）與法人共識預期差 Gap
  3. Stage B 資產負債／現金流先行指標（存銷比、合約負債、應收 DSO、CAPEX÷折舊；金融租賃業自動切換為 ROE/PB）
  4. 同業細分供應鏈橫向市占 PK
  5. 13 年無前視 TRI 歷史事件勝率研究
  6. 反討好紅藍軍 `[e#]` 證據與唯一關鍵勝負手（The Crux）及量化證偽線
  7. 組合調倉需求必備「多目標函數 × 條件式有效前緣權衡表」與本機離線互動網頁實體驗證
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import math
from pathlib import Path
import re
from typing import Any

from .debate import assert_clean_debate
from .os_ui import MARKER as OS_UI_MARKER

_LATEX_BLOCK_RE = re.compile(r"\$\$|\\[\[\]\(\)]")
_LATEX_CMD_RE = re.compile(
    r"\\(?:frac|dfrac|tfrac|sqrt|sum|prod|int|times|div|pm|mp|approx|neq|ne|le|ge|leq|geq|"
    r"cdot|cdots|ldots|alpha|beta|gamma|delta|Delta|sigma|Sigma|mu|lambda|theta|pi|infty|"
    r"text|mathrm|mathbf|mathbb|left|right|begin|end)\b"
)
_LATEX_INLINE_MATH_RE = re.compile(
    r"(?<!\$)\$(?!\$)(?:"
    r"[^$\n\u4e00-\u9fff]{0,40}[\\^_=][^$\n\u4e00-\u9fff]{0,40}"
    r"|[A-Za-z][^$\n\u4e00-\u9fff]{0,30}[+\-*/][^$\n\u4e00-\u9fff]{0,30}"
    r")(?<!\$)\$(?!\$)"
)


_WIN_PATH_RE = re.compile(r"[A-Za-z]:\\[^\s\"'`<>|()]+")
_FILE_URI_RE = re.compile(r"file:///[^\s\"'`<>|()]+")
_DIRTY_LITERAL_RE = re.compile(
    r"(?<![A-Za-z_])(?:None|NaN|undefined)\s*(?:%|倍|元|天|點|pp|x|億|萬)"
    r"|\bDOL\s+None\b"
    r"|(?:毛利率|營益率|淨利率|ROE|ROIC|PE|PB|EPS|年增|年減)\s*[:：]?\s*(?:None|NaN)\b"
    r"|（(?:None|NaN)%?）"
)


def assert_no_latex(text: str) -> None:
    """嚴格阻擋 LaTeX 數學語法（$$...$$、\\[...\\]、\\(...\\)、反斜線數學巨集與行內數學公式），同時排除本機檔案路徑誤報。"""
    s = str(text or "")
    if not s:
        return
    s = _FILE_URI_RE.sub(" ", s)
    s = _WIN_PATH_RE.sub(" ", s)
    m = _LATEX_BLOCK_RE.search(s) or _LATEX_CMD_RE.search(s) or _LATEX_INLINE_MATH_RE.search(s)
    if m:
        raise ValueError(f"內容觸及禁止之 LaTeX 數學語法（{m.group(0)}），請改用純文字數值表示")


def find_dirty_literals(text: str) -> list[str]:
    """掃描渲染後文本是否外洩 Python/JS 髒字面量（如 DOL None 倍、None%、NaN%）。"""
    return [m.group(0) for m in _DIRTY_LITERAL_RE.finditer(str(text or ""))]


def _extract_section_table_rows(md_text: str, heading_keyword: str) -> list[list[str]]:
    """擷取指定 ## 章節下第一張 Markdown 表格之資料列（排除表頭與分隔線）。"""
    lines = str(md_text or "").splitlines()
    in_sec = False
    tbl_rows: list[list[str]] = []
    seen_sep = False
    for ln in lines:
        s = ln.strip()
        if s.startswith("## "):
            if in_sec:
                break
            if heading_keyword in s:
                in_sec = True
            continue
        if not in_sec:
            continue
        if s.startswith("|"):
            if re.match(r"^\|\s*[:\-]", s):
                seen_sep = True
                continue
            if seen_sep:
                cols = [c.strip().strip("`* ") for c in s.strip("|").split("|")]
                tbl_rows.append(cols)
        elif seen_sep and tbl_rows:
            break
    return tbl_rows


def _validate_pdf_file(
    pdf_path: Path,
    issues: list[QualityIssue],
    target: str,
    *,
    max_pages: int | None = None,
) -> None:
    if not pdf_path.exists():
        issues.append(QualityIssue("P0", "DOSSIER_INVALID_PDF", f"指定 PDF 檔案未產出：{pdf_path}", target))
        return
    raw = pdf_path.read_bytes()
    if not raw.startswith(b"%PDF-") or len(raw) < 10_000:
        issues.append(QualityIssue("P0", "DOSSIER_INVALID_PDF", f"PDF 檔頭異常或檔案過小（{len(raw)} bytes）：{pdf_path}", target))
        return
    pages = len(re.findall(rb"/Type\s*/Page\b", raw))
    if pages < 1:
        issues.append(QualityIssue("P0", "DOSSIER_INVALID_PDF", f"PDF 有效頁數為 0：{pdf_path}", target))
    elif max_pages is not None and pages > max_pages:
        issues.append(QualityIssue(
            "P0",
            "DOSSIER_BRIEF_EXCEEDS_ONE_PAGE",
            f"精簡版 PDF 超過硬頁數上限（實得 {pages} 頁 > 上限 {max_pages} 頁），拒絕交卷：{pdf_path}",
            target,
        ))

FINANCIAL_OR_LEASING_CODES = frozenset({
    "2880", "2881", "2882", "2883", "2884", "2885", "2886", "2887", "2889", "2890",
    "2891", "2892", "5880", "2801", "2812", "2834", "2836", "2838", "2845", "2849",
    "2897", "5871", "5876", "6005", "6024",
})


class ShallowReportError(ValueError):
    """當報告或複合檔案缺失核心機構級深度模組（P0/P1 未過）時拋出，阻斷膚淺輸出交卷。"""


@dataclass(frozen=True)
class QualityIssue:
    severity: str   # "P0" | "P1" | "P2"
    code: str
    message: str
    target: str = ""


def _is_financial_model(code: str, bm_id: str | None, industry: str | None) -> bool:
    if code in FINANCIAL_OR_LEASING_CODES:
        return True
    if bm_id and "financial" in bm_id:
        return True
    ind = industry or ""
    return ("金融" in ind) or ("銀行" in ind) or ("金控" in ind) or ("保險" in ind)


def validate_stock_dossier(
    dossier: dict[str, Any],
    *,
    require_ua: bool = False,
    require_stage_b: bool = False,
    require_chart_html: Path | None = None,
    require_pdf_path: Path | None = None,
    max_pdf_pages: int | None = None,
    md_text: str | None = None,
) -> dict[str, Any]:
    """檢驗單一個股複合檔案是否滿足機構級深度契約與合規紅線。"""
    issues: list[QualityIssue] = []
    code = str(dossier.get("code") or "").strip()
    mkt = str(dossier.get("market") or "").strip()

    # Gate 1：負面合規紅線（零買賣喊單禁語、零討好詞、零 LaTeX）
    if md_text is not None:
        assert_clean_debate(md_text)
        assert_no_latex(md_text)
        dirty = find_dirty_literals(md_text)
        if dirty:
            issues.append(QualityIssue("P0", "RENDER_DIRTY_LITERAL", f"渲染正文外洩未格式化空值：{', '.join(dirty[:5])}", code))
    if dossier.get("debate"):
        assert_clean_debate(dossier["debate"])

    # Gate 2：正面專業度底線
    if not code or not dossier.get("name"):
        issues.append(QualityIssue("P0", "DOSSIER_MISSING_IDENTITY", "缺少股票代號或公司名稱", code))

    is_special_instrument = (not code.isdigit()) or code.startswith("00") or mkt == "esb"
    if is_special_instrument:
        return {
            "ok": not any(x.severity == "P0" for x in issues),
            "code": code,
            "issues": [asdict(x) for x in issues],
        }

    if not dossier.get("bm_label") or not dossier.get("lynch_class"):
        issues.append(QualityIssue("P0", "DOSSIER_MISSING_ONTOLOGY", "漏載商業模式本體論標籤或林區分類", code))

    # 正獲利且非轉機股必須具備反推 DCF（防止字典鍵名寫錯導致靜默歸零）
    ttm_eps = dossier.get("ttm_eps")
    lynch = dossier.get("lynch_class")
    def _has_finite_num(v: Any) -> bool:
        if v is None or isinstance(v, bool):
            return False
        try:
            return math.isfinite(float(v))
        except (TypeError, ValueError):
            return False

    if (_has_finite_num(ttm_eps) and float(ttm_eps) > 0) and lynch != "轉機":
        if not _has_finite_num(dossier.get("implied_a")) and not _has_finite_num(dossier.get("implied_b")):
            issues.append(QualityIssue(
                "P0",
                "DOSSIER_MISSING_DUAL_DCF",
                "正獲利個股缺少軌道 A 與軌道 B 反推 DCF 隱含成長率（疑似字典鍵錯讀或未呼叫 card/valuation）",
                code,
            ))

    if require_ua and not dossier.get("ua_market"):
        issues.append(QualityIssue(
            "P0",
            "DOSSIER_MISSING_UA_EXPECTATIONS",
            "已要求優分析預期差層，但未載入 ua_tables 全市場預估成長率與訂單能見度",
            code,
        ))

    is_fin = _is_financial_model(code, dossier.get("bm_id"), dossier.get("industry"))
    if is_fin:
        if dossier.get("pb") is None and dossier.get("roe") is None:
            issues.append(QualityIssue("P1", "DOSSIER_FIN_MISSING_PB_ROE", "金融／租賃標的缺少 PB 與 ROE 核心估值錨點", code))
    else:
        if not dossier.get("deep_ok"):
            sev = "P0" if require_stage_b else "P2"
            issues.append(QualityIssue(
                sev,
                "DOSSIER_STAGE_B_UNHYDRATED",
                "一般業標的尚未同步 Stage B 細項季財報（存銷比／合約負債／DSO／CAPEX÷折舊），可加 --hydrate 公開補齊",
                code,
            ))

    peers = dossier.get("peers") or {}
    if not peers.get("ok"):
        issues.append(QualityIssue("P0", "DOSSIER_MISSING_PEERS", "漏跑 holdings.peers 同業供應鏈橫向 PK", code))

    if not dossier.get("event_study_ready"):
        issues.append(QualityIssue("P1", "DOSSIER_MISSING_EVENT_STUDY", "缺少 sim_engine 13 年無前視歷史事件勝率研究", code))

    if not dossier.get("the_crux") or dossier.get("kill_switches") is None:
        issues.append(QualityIssue("P0", "DOSSIER_MISSING_CRUX", "漏跑 research_lab 紅藍軍唯一關鍵勝負手 The Crux 或證偽線", code))

    if require_chart_html is not None:
        if not require_chart_html.exists() or require_chart_html.stat().st_size < 10_000:
            issues.append(QualityIssue("P0", "DOSSIER_MISSING_CHART_HTML", f"7 圖離線網頁未產出或檔案異常：{require_chart_html}", code))

    if require_pdf_path is not None:
        _validate_pdf_file(require_pdf_path, issues, code, max_pages=max_pdf_pages)

    p0_cnt = sum(1 for x in issues if x.severity == "P0")
    p1_cnt = sum(1 for x in issues if x.severity == "P1")
    return {
        "ok": p0_cnt == 0 and p1_cnt == 0,
        "code": code,
        "p0_count": p0_cnt,
        "p1_count": p1_cnt,
        "issues": [asdict(x) for x in issues],
    }


def validate_portfolio_dossier(
    bundle: dict[str, Any],
    *,
    style: str | None = None,
    require_ua: bool = False,
    require_stage_b: bool = False,
    require_html: bool = True,
    require_pdf_path: Path | None = None,
    max_pdf_pages: int | None = None,
) -> dict[str, Any]:
    """檢驗投資組合複合檔案是否滿足核心深度契約、渲染非空契約、條件式有效前緣與網頁／PDF 頁數契約。"""
    issues: list[QualityIssue] = []
    md_text = str(bundle.get("markdown") or "")
    eff_style = str(style or bundle.get("style") or "full").strip().lower()

    # Gate 1：負面合規紅線（零買賣喊單禁語、零討好詞、零 LaTeX、零髒字面量）
    assert_clean_debate(md_text)
    assert_no_latex(md_text)
    dirty = find_dirty_literals(md_text)
    if dirty:
        issues.append(QualityIssue("P0", "RENDER_DIRTY_LITERAL", f"渲染正文外洩未格式化空值：{', '.join(dirty[:5])}", "markdown"))

    # Gate 2：組合層正面專業度底線
    rows = bundle.get("rows") or []
    sii_otc_ord = [
        r for r in rows
        if r.get("code") and r.get("market") in ("sii", "otc")
        and str(r["code"]).isdigit() and not str(r["code"]).startswith("00")
    ]
    an = bundle.get("analytics") or {}
    if len(sii_otc_ord) >= 2 and not an.get("effective_bets"):
        issues.append(QualityIssue(
            "P0",
            "PORT_MISSING_XRAY",
            "上市櫃持股 >= 2 檔卻未產出共變異數共振 X 光與有效獨立押注數 ENB（疑似價格孤島斷裂）",
            "portfolio",
        ))

    frontier = bundle.get("frontier") or []
    if len(frontier) < 4:
        issues.append(QualityIssue(
            "P0",
            "PORT_MISSING_FRONTIER",
            "缺少多目標函數條件式有效前緣權衡表（需含現況基準、等比例對照與至少兩組正交風險／基本面目標函數）",
            "portfolio",
        ))

    if eff_style == "brief":
        required_headings = (
            "核心結論",
            "核心重倉一頁總覽",
            "有效前緣對照",
        )
    else:
        required_headings = (
            "預期差定錨總表",
            "Stage B 三表勾稽與訂單能見度深剖",
            "細分供應鏈橫向市占 PK",
            "歷史事件勝率與四宮格",
            "反討好紅藍軍交鋒與唯一關鍵勝負手",
            "條件式有效前緣對照表",
        )
    for h in required_headings:
        if h not in md_text:
            issues.append(QualityIssue("P0", "PORT_MISSING_SECTION", f"組合深度報告缺少必備專業章節：{h}", "markdown"))

    top_dossiers = bundle.get("top_dossiers") or []
    if sii_otc_ord and not top_dossiers:
        issues.append(QualityIssue("P0", "PORT_MISSING_TOP_DOSSIERS", "未產出核心重倉股全模組深剖明細", "top_dossiers"))

    chart_map: dict[str, Path] = {Path(p).stem.replace("chart_", ""): Path(p) for p in (bundle.get("chart_files") or [])}
    for td in top_dossiers:
        c = td.get("code") or ""
        c_html = chart_map.get(c) if require_html else None
        sub = validate_stock_dossier(
            td,
            require_ua=require_ua,
            require_stage_b=require_stage_b,
            require_chart_html=c_html,
        )
        for it in sub["issues"]:
            issues.append(QualityIssue(it["severity"], it["code"], it["message"], it["target"]))
        if require_html and c_html is None:
            is_special = (not c.isdigit()) or c.startswith("00") or (td.get("market") or "").lower() == "esb"
            if not is_special:
                issues.append(QualityIssue("P0", "DOSSIER_MISSING_CHART_HTML", f"7 圖離線網頁未產出（缺少 chart_files 項目：{c}）", c))

    # Gate 2B：渲染後反假綠燈硬檢核（防字典鍵名猜錯導致整張表格全空 — 或金融股錯套製造業存貨）
    if eff_style == "brief":
        brief_rows = _extract_section_table_rows(md_text, "核心重倉一頁總覽")
        if brief_rows:
            if any(td.get("event_study_ready") for td in top_dossiers):
                if not any((len(r) >= 5 and "%" in r[4]) for r in brief_rows):
                    issues.append(QualityIssue(
                        "P0",
                        "PORT_RENDER_EMPTY_EVENT_TABLE",
                        "精簡版「13年事件勝率」欄全數為空（疑似 sim_engine 回傳鍵名失配導致假綠燈）",
                        "markdown",
                    ))
            if any((td.get("peers") or {}).get("ok") for td in top_dossiers):
                if not any((len(r) >= 4 and r[3] not in ("", "—", "-")) for r in brief_rows):
                    issues.append(QualityIssue(
                        "P0",
                        "PORT_RENDER_EMPTY_PEER_QUADRANT",
                        "精簡版「同業四象限」欄全數為空（疑似 peers 回傳鍵名失配導致假綠燈）",
                        "markdown",
                    ))
    else:
        if any(td.get("event_study_ready") for td in top_dossiers):
            ev_rows = _extract_section_table_rows(md_text, "歷史事件勝率與四宮格")
            if ev_rows and not any((len(r) >= 4 and "%" in r[3]) for r in ev_rows):
                issues.append(QualityIssue(
                    "P0",
                    "PORT_RENDER_EMPTY_EVENT_TABLE",
                    "第五章「13 年歷史事件勝率」渲染表格全欄為空（疑似 sim_engine 回傳鍵名讀取錯誤導致假綠燈）",
                    "markdown",
                ))

        if any((td.get("peers") or {}).get("ok") for td in top_dossiers):
            pk_rows = _extract_section_table_rows(md_text, "細分供應鏈橫向市占 PK")
            if pk_rows and not any((len(r) >= 5 and r[4] not in ("", "—", "-")) for r in pk_rows):
                issues.append(QualityIssue(
                    "P0",
                    "PORT_RENDER_EMPTY_PEER_QUADRANT",
                    "第四章「細分供應鏈 PK」四象限定位欄全數為空（疑似 peers 回傳鍵名讀取錯誤導致假綠燈）",
                    "markdown",
                ))

    for td in top_dossiers:
        c = str(td.get("code") or "")
        if _is_financial_model(c, td.get("bm_id"), td.get("industry")):
            sec_m = re.search(rf"^###\s+{re.escape(c)}\b[\s\S]*?(?=^###\s+|^##\s+|\Z)", md_text, re.MULTILINE)
            if sec_m:
                sec_txt = sec_m.group(0)
                if "尚未補抓該股 Stage B 個股存貨細項" in sec_txt or "一般營運製造／綜合商業型" in sec_txt:
                    issues.append(QualityIssue(
                        "P0",
                        "PORT_FIN_ONTOLOGY_MISMATCH",
                        f"金融／租賃標的 {c} 被誤套製造業本體論或誤報缺存貨細項",
                        c,
                    ))

    if require_html:
        for key, label in (("dashboard_html", "3 模式主儀表板 index.html"), ("hub_html", "戰情總控台 hub.html")):
            p_raw = bundle.get(key)
            p_obj = Path(p_raw) if p_raw else None
            if p_obj is None or not p_obj.exists() or p_obj.stat().st_size < 5_000:
                issues.append(QualityIssue("P0", "PORT_MISSING_HTML", f"離線互動網頁未產出或內容殘缺：{label}", key))
            else:
                txt = p_obj.read_text(encoding="utf-8")
                if OS_UI_MARKER not in txt:
                    issues.append(QualityIssue("P1", "PORT_HTML_NO_OS_UI", f"{label} 未注入 OS 個人化主題層", key))

    if require_pdf_path is not None:
        eff_max_pages = max_pdf_pages if max_pdf_pages is not None else (1 if eff_style == "brief" else None)
        _validate_pdf_file(require_pdf_path, issues, "pdf", max_pages=eff_max_pages)

    p0_cnt = sum(1 for x in issues if x.severity == "P0")
    p1_cnt = sum(1 for x in issues if x.severity == "P1")
    return {
        "ok": p0_cnt == 0 and p1_cnt == 0,
        "p0_count": p0_cnt,
        "p1_count": p1_cnt,
        "checked_stocks": len(top_dossiers),
        "issues": [asdict(x) for x in issues],
    }


def assert_dossier_quality(report: dict[str, Any], *, strict_p1: bool = True) -> dict[str, Any]:
    """若品質檢驗存在 P0（或 strict_p1=True 時存在 P1）缺漏，立即拋出 ShallowReportError 阻斷交卷。"""
    blocking = [
        it for it in (report.get("issues") or [])
        if it["severity"] == "P0" or (strict_p1 and it["severity"] == "P1")
    ]
    if blocking:
        summary = "；".join(f"[{it['severity']}:{it['code']}] {it['target']} {it['message']}".strip() for it in blocking)
        raise ShallowReportError(f"未通過機構級正面專業度硬閘門（共 {len(blocking)} 項阻斷）：{summary}")
    return report
