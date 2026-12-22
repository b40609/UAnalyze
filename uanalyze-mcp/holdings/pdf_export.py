"""UAnalyze 6.1 原生 Playwright 向量 PDF 統一渲染引擎（`pdf_export.py`）。

設計目標（100% 離線確定性、零外部網路、零重型繪圖依賴）：
1. 統一承接全專案之向量 PDF 交付需求：
   - `render_report_pdf(md_or_html, out_path, *, charts=..., mode=...)`：
     支援三種專業版面模式：
     * `dossier_landscape`：A4 橫式投委會報告（支援 `compact=True` 1 頁決策版面，完全相容 `dossier.py`）
     * `telegram_2page`：A4 直式 2 頁精簡分享版（專為手機／Telegram 轉傳設計：一句話白話結論＋核心 KPI＋向量 SVG 圖表＋規格確認卡與統計防自欺表，強制零空白尾頁、零孤立標題）
     * `committee_full`：A4 直式完整投委會深度版（跨頁表頭自動重複、表格列與圖表盒不跨頁切斷）
   - `render_backtest_report_pdf(result, pdf_path, *, mode="telegram_2page")`：
     直接吃 `sim_engine.run_backtest()` 或 `strategy_spec.run_custom_signals()`／`run_custom_weights()` 結果，
     自動生成純向量 SVG 淨值回撤圖與逐年柱狀圖，一鍵輸出 A4 向量 PDF。
2. 內建三道硬守衛（Fail-Closed）：
   - 嚴禁 `file://` 或外部未嵌入圖片路徑（杜絕死圖，強制使用 inline `<svg>` 或 `data:image/...;base64,...`）。
   - 嚴禁台灣投顧法買賣推介禁語（`debate.BANNED_PHRASES`）與 LaTeX 數學語法。
   - 寫入後自動驗證 `%PDF-` 檔頭並回傳精確頁數與檔案位元組數。
"""
from __future__ import annotations

import base64
import html as html_lib
import json
import math
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from .debate import BANNED_PHRASES
from .portfolio import PRIVATE

_LATEX_FORBIDDEN_RE = re.compile(
    r"\$\$[\s\S]+?\$\$|(?<!\\)\$[^$\n<>]{1,120}\$|\\(?:frac|times|approx|geq|leq|sum|sqrt)\b"
)
_IMG_SRC_RE = re.compile(r"""<img\b[^>]*\bsrc\s*=\s*(?:"([^"]+)"|'([^']+)'|([^\s>]+))""", re.IGNORECASE)
_EXT_TAG_ASSET_RE = re.compile(
    r"""<(?:link|script|iframe|embed|object|source|audio|video)\b[^>]*\b(?:href|src|data)\s*=\s*(?:"([^"]+)"|'([^']+)'|([^\s>]+))""",
    re.IGNORECASE,
)
_CSS_URL_RE = re.compile(r"""url\(\s*["']?([^"')]+)["']?\s*\)""", re.IGNORECASE)
_CSS_IMPORT_RE = re.compile(r"""@import\s+(?:url\(\s*)?["']([^"']+)["']""", re.IGNORECASE)


def _strip_tags_for_compliance(html_text: str) -> str:
    """剝除 <style>/<script> 與標籤，僅檢核使用者可見內文。"""
    s = re.sub(r"<(style|script)\b[^>]*>[\s\S]*?</\1>", " ", html_text, flags=re.IGNORECASE)
    s = re.sub(r"<[^>]+>", " ", s)
    return html_lib.unescape(s)


def _assert_inline_only_asset(ref: str, *, kind: str) -> None:
    s = ref.strip()
    low = s.lower()
    if not s or low.startswith("#"):
        return
    if low.startswith(("file://", "http://", "https://", "//")):
        raise ValueError(f"PDF {kind} 禁止外部或 file:// 參照（防止死圖或外連）：{s[:80]}")
    if not low.startswith("data:"):
        raise ValueError(f"PDF {kind} 禁止外部或相對路徑參照，須內嵌為 inline 或 data URI：{s[:80]}")


def assert_pdf_content_safe(html_doc: str, *, validate_no_broken_assets: bool = True) -> None:
    """PDF 渲染前雙重安全守衛：零外部／file://／相對資源參照、零買賣禁語、零 LaTeX 數學語法。"""
    if validate_no_broken_assets:
        for m in _IMG_SRC_RE.finditer(html_doc):
            src = next((g for g in m.groups() if g is not None), "").strip()
            low = src.lower()
            if low.startswith(("file://", "http://", "https://", "//")):
                raise ValueError(f"PDF 內嵌圖片禁止外部或 file:// 路徑（防止死圖或連網）：{src[:80]}")
            if not low.startswith("data:image/"):
                raise ValueError(f"PDF 內嵌圖片必須採用 data:image/... base64 或 inline <svg>：{src[:80]}")
        for m in _EXT_TAG_ASSET_RE.finditer(html_doc):
            ref = next((g for g in m.groups() if g is not None), "")
            _assert_inline_only_asset(ref, kind="標籤外部資源")
        for m in _CSS_URL_RE.finditer(html_doc):
            _assert_inline_only_asset(m.group(1), kind="CSS url() 資源")
        for m in _CSS_IMPORT_RE.finditer(html_doc):
            _assert_inline_only_asset(m.group(1), kind="CSS @import 資源")

    visible = _strip_tags_for_compliance(html_doc)
    for ph in BANNED_PHRASES:
        if ph in visible:
            raise ValueError(f"PDF 內容觸犯投顧法買賣禁語：{ph}")
    if m_lx := _LATEX_FORBIDDEN_RE.search(visible):
        raise ValueError(f"PDF 內容觸犯零 LaTeX 規範：{m_lx.group(0)[:60]}")


def _inline_md_fmt(s: str) -> str:
    s = html_lib.escape(s)
    s = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r"<span class='lnk'>\1</span>", s)
    s = re.sub(r"\*\*`([^`]+)`\*\*", r"<b><code>\1</code></b>", s)
    s = re.sub(r"\*\*([^*]+)\*\*", r"<b>\1</b>", s)
    s = re.sub(r"`([^`]+)`", r"<code>\1</code>", s)
    return s


def _markdown_to_body_html(md_text: str, *, subtitle: str = "", kicker: str = "UANALYZE 6.1 INSTITUTIONAL RESEARCH") -> str:
    """純 Python 確定性 Markdown → 結構化列印 HTML 主體（跨頁表頭、色標對比、零外部依賴）。"""
    lines = md_text.splitlines()
    out: list[str] = []
    i = 0
    while i < len(lines):
        s = lines[i].strip()
        if not s:
            i += 1
            continue
        if s == "---":
            out.append("<hr>")
            i += 1
            continue
        if s.startswith("# "):
            out.append(
                f"<div class='doc-banner'><div class='doc-kicker'>{html_lib.escape(kicker)}</div>"
                f"<h1>{_inline_md_fmt(s[2:])}</h1>"
                + (f"<div class='doc-sub'>{html_lib.escape(subtitle)}</div>" if subtitle else "")
                + "</div>"
            )
            i += 1
            continue
        if s.startswith("## "):
            out.append(f"<h2>{_inline_md_fmt(s[3:])}</h2>")
            i += 1
            continue
        if s.startswith("### "):
            out.append(f"<h3>{_inline_md_fmt(s[4:])}</h3>")
            i += 1
            continue
        if s.startswith(">"):
            q_lines = []
            while i < len(lines) and lines[i].strip().startswith(">"):
                q_lines.append(_inline_md_fmt(lines[i].strip().lstrip(">").strip()))
                i += 1
            out.append("<div class='callout'>" + "<br>".join(q_lines) + "</div>")
            continue
        if s.startswith("|") and i + 1 < len(lines) and re.match(r"^\|\s*[:\-]", lines[i + 1].strip()):
            hdr = [c.strip() for c in s.strip("|").split("|")]
            align_raw = [c.strip() for c in lines[i + 1].strip().strip("|").split("|")]
            aligns = [
                "right" if (a.endswith(":") and not a.startswith(":"))
                else ("center" if (a.startswith(":") and a.endswith(":")) else "left")
                for a in align_raw
            ]
            i += 2
            body_rows = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                cols = [c.strip() for c in lines[i].strip().strip("|").split("|")]
                tds = []
                for idx, col in enumerate(cols):
                    al = aligns[idx] if idx < len(aligns) else "left"
                    cls = ""
                    em_m = re.search(r"\*\*`([+-]\d+(?:\.\d+)?\s*(?:pp|%))`\*\*", col)
                    if em_m:
                        cls = " class='pos'" if em_m.group(1).startswith("+") else " class='neg'"
                    elif re.search(r"\+\d+(?:\.\d+)?\s*(?:pp|%)", col):
                        cls = " class='pos'"
                    elif re.search(r"-\d+(?:\.\d+)?\s*(?:pp|%)", col):
                        cls = " class='neg'"
                    tds.append(f"<td{cls} style='text-align:{al}'>{_inline_md_fmt(col)}</td>")
                body_rows.append(f"<tr>{''.join(tds)}</tr>")
                i += 1
            ths = "".join(
                f"<th style='text-align:{aligns[idx] if idx < len(aligns) else 'left'}'>{_inline_md_fmt(h)}</th>"
                for idx, h in enumerate(hdr)
            )
            out.append(f"<table><thead><tr>{ths}</tr></thead><tbody>{''.join(body_rows)}</tbody></table>")
            continue
        if re.match(r"^(?:- |\d+\.\s)", s):
            ul_items = []
            while i < len(lines) and re.match(r"^\s*(?:- |\d+\.\s)", lines[i]):
                raw_li = re.sub(r"^(?:\-|\d+\.)\s+", "", lines[i].strip())
                cls = "sub-li" if lines[i].startswith("  ") else ""
                ul_items.append(f"<li class='{cls}'>{_inline_md_fmt(raw_li)}</li>")
                i += 1
            out.append(f"<ul>{''.join(ul_items)}</ul>")
            continue
        if s.startswith("※"):
            out.append(f"<div class='disclaimer'>{_inline_md_fmt(s)}</div>")
            i += 1
            continue
        out.append(f"<p>{_inline_md_fmt(s)}</p>")
        i += 1
    return "".join(out)


def _render_chart_card(ch: dict[str, Any]) -> str:
    """將單張圖表物件（inline SVG、base64 PNG 或本機 PNG 轉 base64）封裝為不跨頁切斷之列印圖卡。"""
    title = html_lib.escape(str(ch.get("title") or ""))
    caption = html_lib.escape(str(ch.get("caption") or ""))
    body = ""
    if ch.get("svg"):
        body = str(ch["svg"])
    elif ch.get("data_uri"):
        uri = str(ch["data_uri"]).strip()
        if not re.fullmatch(r"data:image/(?:png|jpeg|jpg|webp|gif|svg\+xml);base64,[A-Za-z0-9+/=\r\n]+", uri, flags=re.I):
            raise ValueError("chart.data_uri 格式不合法（僅接受安全 base64 image data URI）")
        safe_uri = html_lib.escape(re.sub(r"\s+", "", uri), quote=True)
        body = f"<img src='{safe_uri}' alt='{title}' style='width:100%;height:auto;display:block;border-radius:4px'/>"
    elif ch.get("image_path"):
        p = Path(ch["image_path"])
        if not p.is_file():
            raise FileNotFoundError(f"找不到欲內嵌之圖表檔案：{p}")
        ext = p.suffix.lower().lstrip(".") or "png"
        mime = "svg+xml" if ext == "svg" else ("jpeg" if ext in ("jpg", "jpeg") else "png")
        b64 = base64.b64encode(p.read_bytes()).decode("ascii")
        body = f"<img src='data:image/{mime};base64,{b64}' alt='{title}' style='width:100%;height:auto;display:block;border-radius:4px'/>"
    else:
        return ""
    parts = ["<div class='chart-box'>"]
    if title:
        parts.append(f"<div class='chart-title'>{title}</div>")
    parts.append(body)
    if caption:
        parts.append(f"<div class='chart-cap'>{caption}</div>")
    parts.append("</div>")
    return "".join(parts)


# ── 純 Python 向量 SVG 圖表引擎（無 matplotlib 依賴、無限放大不失真） ─────────

def svg_equity_drawdown_chart(
    dates: list[str],
    curves: list[dict[str, Any]],
    *,
    dd_series: list[float] | None = None,
    bm_dd_series: list[float] | None = None,
    title: str = "固定資金淨值曲線（起點 1.0 倍）與水下回撤",
    width: int = 740,
    height: int = 238,
) -> str:
    """純向量 SVG：上方多曲線淨值對照（如 含息0050 / 20槽 / 10槽 / 剔除極端事件），下方水下回撤。"""
    if not dates or len(dates) < 2 or not curves:
        return "<div class='mut'>（淨值序列資料不足）</div>"
    n = len(dates)
    L, R, T1, H1 = 48, 86, 26, 122
    has_dd = bool(dd_series and len(dd_series) == n)
    T2, H2 = (T1 + H1 + 24), (50 if has_dd else 0)
    H_tot = (T2 + H2 + 20) if has_dd else (T1 + H1 + 26)
    PW = width - L - R

    all_v = [float(v) for c in curves for v in (c.get("values") or []) if v is not None and math.isfinite(float(v))]
    if not all_v:
        return "<div class='mut'>（淨值數值異常）</div>"
    mn = min(all_v)
    mx = max(all_v)
    if mx - mn < 0.05:
        mn -= 0.1
        mx += 0.1
    pad = (mx - mn) * 0.08
    y_lo = max(0.0, mn - pad) if mn >= 0 else (mn - pad)
    y_hi = mx + pad

    def px(i: int) -> float:
        return L + (i / max(1, n - 1)) * PW

    def py1(v: float) -> float:
        return T1 + (1.0 - (v - y_lo) / max(1e-9, y_hi - y_lo)) * H1

    parts = [
        f"<svg viewBox='0 0 {width} {H_tot}' xmlns='http://www.w3.org/2000/svg' style='width:100%;height:auto;display:block;font-family:\"Microsoft JhengHei\",sans-serif'>",
        f"<rect x='0' y='0' width='{width}' height='{H_tot}' fill='#ffffff' rx='4'/>",
        f"<text x='{L}' y='14' font-size='10.5' font-weight='700' fill='#0f172a'>{html_lib.escape(title)}</text>",
    ]

    # 上圖橫向格線與 Y 軸刻度
    for k in range(5):
        yv = y_lo + (y_hi - y_lo) * k / 4.0
        yy = py1(yv)
        parts.append(f"<line x1='{L}' y1='{yy:.1f}' x2='{width - R}' y2='{yy:.1f}' stroke='#e2e8f0' stroke-width='0.8'/>")
        parts.append(f"<text x='{L - 5}' y='{yy + 3:.1f}' text-anchor='end' font-size='8.5' fill='#64748b'>{yv:.1f}x</text>")

    # 1.0x 基準線
    if y_lo < 1.0 < y_hi:
        y10 = py1(1.0)
        parts.append(f"<line x1='{L}' y1='{y10:.1f}' x2='{width - R}' y2='{y10:.1f}' stroke='#94a3b8' stroke-width='0.8' stroke-dasharray='3 3'/>")

    # 繪製各曲線與末端標籤（支援各曲線獨立日期軸對齊；避免右側標籤重疊：依末值排序微調 Y）
    date_to_pos = {d: i for i, d in enumerate(dates)}
    end_labels: list[tuple[float, str, str]] = []
    for c in curves:
        vals = c.get("values") or []
        c_dates = c.get("dates")
        pts: list[tuple[float, float]] = []
        if c_dates and len(c_dates) == len(vals):
            for cd, v in zip(c_dates, vals, strict=True):
                if v is None or not math.isfinite(float(v)):
                    continue
                pos = date_to_pos.get(cd)
                if pos is None:
                    # 依日期字串二分對齊至主軸最接近位置
                    lo_i, hi_i = 0, n - 1
                    while lo_i < hi_i:
                        mid = (lo_i + hi_i) // 2
                        if dates[mid] < cd:
                            lo_i = mid + 1
                        else:
                            hi_i = mid
                    pos = lo_i
                pts.append((px(pos), py1(float(v))))
            fin_vals = [float(v) for v in vals if v is not None and math.isfinite(float(v))]
            last_v = fin_vals[-1] if fin_vals else None
        elif len(vals) == n:
            pts = [(px(i), py1(float(v))) for i, v in enumerate(vals) if v is not None and math.isfinite(float(v))]
            fin_vals = [float(v) for v in vals if v is not None and math.isfinite(float(v))]
            last_v = fin_vals[-1] if fin_vals else None
        else:
            continue
        if len(pts) < 2 or last_v is None:
            continue
        raw_col = str(c.get("color") or "#0284c7").strip()
        col = raw_col if re.fullmatch(r"#[0-9a-fA-F]{3,8}|[a-zA-Z]{3,20}", raw_col) else "#0284c7"
        sw = float(c.get("width") or 1.8)
        raw_dash = str(c.get("dash") or "").strip()
        dash = f" stroke-dasharray='{raw_dash}'" if (raw_dash and re.fullmatch(r"[0-9.\s,]+", raw_dash)) else ""
        d_str = " ".join(f"{'M' if i == 0 else 'L'}{x:.1f},{y:.1f}" for i, (x, y) in enumerate(pts))
        parts.append(f"<path d='{d_str}' fill='none' stroke='{col}' stroke-width='{sw}'{dash} stroke-linejoin='round'/>")
        end_labels.append((py1(last_v), f"{c.get('label', '')} {last_v:.2f}x", col))

    end_labels.sort(key=lambda x: x[0])
    last_y = -999.0
    for yy, lbl, col in end_labels:
        adj_y = max(T1 + 7, yy)
        if adj_y - last_y < 10.5:
            adj_y = last_y + 10.5
        last_y = adj_y
        parts.append(f"<text x='{width - R + 4}' y='{adj_y + 3:.1f}' font-size='8.2' font-weight='700' fill='{col}'>{html_lib.escape(lbl)}</text>")

    # 水下回撤區
    if has_dd and dd_series is not None:
        dd_pts = [(i, float(x)) for i, x in enumerate(dd_series) if x is not None and math.isfinite(float(x))]
        bm_dd_pts = (
            [(i, float(x)) for i, x in enumerate(bm_dd_series) if x is not None and math.isfinite(float(x))]
            if bm_dd_series and len(bm_dd_series) == n else []
        )
        if dd_pts:
            dd_vals = [v for _, v in dd_pts] + [v for _, v in bm_dd_pts]
            min_dd = min(-10.0, min(dd_vals))
            min_strat_dd = min(v for _, v in dd_pts)
            parts.append(f"<text x='{L}' y='{T2 - 5}' font-size='8.8' font-weight='600' fill='#475569'>主策略水下回撤（最低 {min_strat_dd:.1f}%）</text>")
            parts.append(f"<line x1='{L}' y1='{T2}' x2='{width - R}' y2='{T2}' stroke='#cbd5e1' stroke-width='0.9'/>")

            def py2(v: float) -> float:
                return T2 + (float(v) / min_dd) * H2

            for tick_dd in (0.0, min_dd * 0.5, min_dd):
                yt = py2(tick_dd)
                parts.append(f"<line x1='{L}' y1='{yt:.1f}' x2='{width - R}' y2='{yt:.1f}' stroke='#f1f5f9' stroke-width='0.7'/>")
                parts.append(f"<text x='{L - 5}' y='{yt + 3:.1f}' text-anchor='end' font-size='8' fill='#64748b'>{tick_dd:.0f}%</text>")

            if len(bm_dd_pts) >= 2:
                d_bm = " ".join(f"{'M' if k == 0 else 'L'}{px(i):.1f},{py2(v):.1f}" for k, (i, v) in enumerate(bm_dd_pts))
                parts.append(f"<path d='{d_bm}' fill='none' stroke='#94a3b8' stroke-width='1.1' stroke-dasharray='3 2'/>")
            d_dd = " ".join(f"{'M' if k == 0 else 'L'}{px(i):.1f},{py2(v):.1f}" for k, (i, v) in enumerate(dd_pts))
            area_dd = f"M{px(dd_pts[0][0]):.1f},{T2:.1f} " + " ".join(f"L{px(i):.1f},{py2(v):.1f}" for i, v in dd_pts) + f" L{px(dd_pts[-1][0]):.1f},{T2:.1f} Z"
            parts.append(f"<path d='{area_dd}' fill='#ef4444' fill-opacity='0.14'/>")
            parts.append(f"<path d='{d_dd}' fill='none' stroke='#dc2626' stroke-width='1.3'/>")

    # X 軸起迄與中段日期
    tick_idx = sorted({0, n // 4, n // 2, (3 * n) // 4, n - 1})
    y_lbl_x = H_tot - 5
    for ti in tick_idx:
        anchor = "start" if ti == 0 else ("end" if ti == n - 1 else "middle")
        parts.append(f"<text x='{px(ti):.1f}' y='{y_lbl_x}' text-anchor='{anchor}' font-size='8.2' fill='#64748b'>{html_lib.escape(dates[ti][:7])}</text>")

    parts.append("</svg>")
    return "".join(parts)


def svg_yearly_bar_chart(
    yearly_rows: list[dict[str, Any]],
    *,
    mode: str = "trades_and_ret",
    title: str = "逐年樣本集中度與績效對照",
    width: int = 740,
    height: int = 168,
) -> str:
    """純向量 SVG 逐年柱狀圖：支援 `trades_and_ret`（筆數＋平均淨報酬）或 `strat_vs_bm`（策略 vs 基準年度報酬）。"""
    if not yearly_rows:
        return "<div class='mut'>（無逐年統計資料）</div>"
    L, R, T, B = 46, 16, 26, 26
    PW = width - L - R
    PH = height - T - B
    n = len(yearly_rows)
    step = PW / max(1, n)

    parts = [
        f"<svg viewBox='0 0 {width} {height}' xmlns='http://www.w3.org/2000/svg' style='width:100%;height:auto;display:block;font-family:\"Microsoft JhengHei\",sans-serif'>",
        f"<rect x='0' y='0' width='{width}' height='{height}' fill='#ffffff' rx='4'/>",
        f"<text x='{L}' y='15' font-size='10.5' font-weight='700' fill='#0f172a'>{html_lib.escape(title)}</text>",
    ]

    if mode == "trades_and_ret":
        counts = [int(r.get("trades") or 0) for r in yearly_rows]
        max_c = max(1, max(counts))
        for k in range(4):
            val = max_c * k / 3.0
            yy = T + PH - (k / 3.0) * PH
            parts.append(f"<line x1='{L}' y1='{yy:.1f}' x2='{width - R}' y2='{yy:.1f}' stroke='#e2e8f0' stroke-width='0.7'/>")
            parts.append(f"<text x='{L - 5}' y='{yy + 3:.1f}' text-anchor='end' font-size='8' fill='#64748b'>{round(val)}</text>")
        bw = max(6.0, min(26.0, step * 0.62))
        for i, r in enumerate(yearly_rows):
            cnt = int(r.get("trades") or 0)
            mr = r.get("mean_net_ret_pct")
            cx = L + (i + 0.5) * step
            bh = (cnt / max_c) * PH
            yy = T + PH - bh
            # 紅＝正報酬、綠＝負報酬、灰＝無交易（台灣色票習慣）
            mr_ok = (mr is not None and math.isfinite(float(mr)))
            col = "#cbd5e1" if cnt == 0 else ("#dc2626" if (mr_ok and float(mr) > 0) else "#0d9488")
            parts.append(f"<rect x='{cx - bw / 2:.1f}' y='{yy:.1f}' width='{bw:.1f}' height='{max(1.0, bh):.1f}' fill='{col}' rx='2' fill-opacity='0.85'/>")
            if cnt > 0:
                lbl_top = f"{cnt}筆" if cnt >= 100 else (f"{float(mr):+.0f}%" if mr_ok else str(cnt))
                parts.append(f"<text x='{cx:.1f}' y='{max(T + 8, yy - 3):.1f}' text-anchor='middle' font-size='7.2' font-weight='600' fill='#334155'>{lbl_top}</text>")
            yr_short = str(r.get("year") or "")[-2:]
            parts.append(f"<text x='{cx:.1f}' y='{height - 9}' text-anchor='middle' font-size='7.8' fill='#475569'>{html_lib.escape(yr_short)}</text>")
        parts.append(f"<text x='{width - R}' y='15' text-anchor='end' font-size='8' fill='#64748b'>柱高＝交易筆數｜紅＝當年平均正報酬｜綠＝負報酬</text>")
    else:
        vals = [
            float(v)
            for r in yearly_rows
            for v in (r.get("strat_ret_pct"), r.get("bm_ret_pct"))
            if v is not None and math.isfinite(float(v))
        ]
        mx = max(10.0, max(abs(x) for x in vals)) if vals else 20.0
        y0 = T + PH * 0.5
        parts.append(f"<line x1='{L}' y1='{y0:.1f}' x2='{width - R}' y2='{y0:.1f}' stroke='#94a3b8' stroke-width='0.9'/>")
        for tv in (-mx, 0.0, mx):
            yy = y0 - (tv / mx) * (PH * 0.46)
            parts.append(f"<text x='{L - 5}' y='{yy + 3:.1f}' text-anchor='end' font-size='8' fill='#64748b'>{tv:+.0f}%</text>")
        bw = max(4.0, min(14.0, step * 0.34))
        for i, r in enumerate(yearly_rows):
            cx = L + (i + 0.5) * step
            raw_sv = r.get("strat_ret_pct")
            raw_bv = r.get("bm_ret_pct")
            for off, rv, col in ((-bw - 1, raw_sv, "#0284c7"), (1, raw_bv, "#94a3b8")):
                if rv is None or not math.isfinite(float(rv)):
                    continue
                v = float(rv)
                h = abs(v) / mx * (PH * 0.46)
                yy = y0 - h if v >= 0 else y0
                parts.append(f"<rect x='{cx + off:.1f}' y='{yy:.1f}' width='{bw:.1f}' height='{max(1.0, h):.1f}' fill='{col}' rx='1.5'/>")
            parts.append(f"<text x='{cx:.1f}' y='{height - 9}' text-anchor='middle' font-size='7.8' fill='#475569'>{html_lib.escape(str(r.get('year') or '')[-2:])}</text>")
        parts.append(f"<text x='{width - R}' y='15' text-anchor='end' font-size='8' fill='#64748b'>藍＝策略年度報酬｜灰＝基準年度報酬</text>")

    parts.append("</svg>")
    return "".join(parts)


# ── CSS 樣式系統與 HTML 組裝 ─────────────────────────────────────────────────

def render_markdown_to_print_html(
    md_text: str,
    *,
    title: str = "UAnalyze 6.1 量化研究報告",
    subtitle: str = "",
    compact: bool = False,
    mode: str = "dossier_landscape",
    charts: list[dict[str, Any]] | None = None,
    kicker: str = "UANALYZE 6.0 INSTITUTIONAL RESEARCH DOSSIER",
    extra_css: str = "",
) -> str:
    """將 Markdown 與選填向量圖表編譯為高密度列印 HTML（支援 dossier_landscape / telegram_2page / committee_full）。"""
    body_html = _markdown_to_body_html(md_text, subtitle=subtitle, kicker=kicker)
    charts_html = "".join(_render_chart_card(ch) for ch in (charts or []))

    is_landscape = mode == "dossier_landscape"
    page_orient = "A4 landscape" if is_landscape else "A4 portrait"
    if compact and is_landscape:
        page_margin = "7.5mm 9mm 10.5mm 9mm"
    elif mode == "telegram_2page":
        page_margin = "8.5mm 10mm 11mm 10mm"
    else:
        page_margin = "11mm 12mm 14mm 12mm"

    compact_css = """
  body { font-size: 7.6pt; line-height: 1.32; }
  .doc-banner { padding: 7px 12px 6px; margin-bottom: 6px; }
  .doc-kicker { font-size: 6.5pt; margin-bottom: 1px; }
  .doc-banner h1 { font-size: 12.2pt; }
  .doc-sub { font-size: 7.4pt; margin-top: 2px; }
  h2 { font-size: 9.2pt; margin: 7px 0 3px; padding: 2px 7px; }
  h3 { font-size: 8.2pt; margin: 5px 0 2px; padding: 2px 6px; }
  ul { margin: 1px 0 4px 14px; }
  li { margin-bottom: 1.5px; }
  code { font-size: 7.1pt; padding: 0 2.5px; }
  table { margin: 3px 0 5px; font-size: 6.85pt; }
  th { padding: 3px 4.5px; }
  td { padding: 2.6px 4.5px; line-height: 1.28; }
  .callout { padding: 4px 8px; font-size: 7.4pt; margin-bottom: 5px; }
  .disclaimer { margin-top: 5px; padding: 4px 8px; font-size: 6.7pt; }
""" if compact else ""

    return f"""<!doctype html>
<html lang="zh-Hant">
<head>
<meta charset="utf-8">
<title>{html_lib.escape(title)}</title>
<style>
  @page {{ size: {page_orient}; margin: {page_margin}; }}
  * {{ box-sizing: border-box; }}
  body {{ font-family: "Microsoft JhengHei", "Noto Sans TC", "PingFang TC", sans-serif; color: #0f172a; font-size: 8.8pt; line-height: 1.44; margin: 0; -webkit-print-color-adjust: exact; print-color-adjust: exact; }}
  .doc-banner {{ background: linear-gradient(135deg, #0f172a 0%, #1e3a5f 100%); color: #f8fafc; padding: 11px 15px 10px; border-radius: 6px; margin-bottom: 10px; border-bottom: 3px solid #0284c7; }}
  .doc-kicker {{ font-size: 7.2pt; letter-spacing: .14em; color: #38bdf8; font-weight: 700; margin-bottom: 3px; }}
  .doc-banner h1 {{ font-size: 14.5pt; color: #ffffff; margin: 0; border: none; padding: 0; }}
  .doc-sub {{ font-size: 8.1pt; color: #cbd5e1; margin-top: 4px; }}
  h2 {{ font-size: 11pt; color: #0c4a6e; margin: 13px 0 5px; padding: 3px 8px; border-left: 3.5px solid #0284c7; background: #f0f9ff; border-radius: 0 4px 4px 0; page-break-after: avoid; break-after: avoid; }}
  h3 {{ font-size: 9.4pt; color: #0f172a; margin: 8px 0 3px; background: #f1f5f9; border-left: 3px solid #475569; padding: 3px 8px; border-radius: 3px; page-break-after: avoid; break-after: avoid; }}
  p {{ margin: 3px 0 5px; }}
  hr {{ border: none; border-top: 1px solid #cbd5e1; margin: 9px 0; }}
  .callout {{ background: #f8fafc; border: 1px solid #cbd5e1; border-left: 3.5px solid #0284c7; border-radius: 4px; padding: 6px 10px; font-size: 8.3pt; color: #334155; margin-bottom: 8px; break-inside: avoid; page-break-inside: avoid; }}
  ul {{ margin: 2px 0 6px 16px; padding: 0; }}
  li {{ margin-bottom: 2px; }}
  li.sub-li {{ margin-left: 14px; font-size: 8.4pt; color: #334155; }}
  code {{ font-family: Consolas, ui-monospace, monospace; background: #f1f5f9; padding: 0.5px 3.5px; border-radius: 3px; font-size: 8.1pt; color: #0f172a; }}
  .lnk {{ color: #0369a1; font-weight: 600; }}
  table {{ width: 100%; border-collapse: collapse; margin: 5px 0 9px; font-size: 7.8pt; table-layout: auto; }}
  thead {{ display: table-header-group; }}
  tr {{ page-break-inside: avoid; break-inside: avoid; }}
  th {{ background: #0f172a; color: #f8fafc; padding: 4.5px 5.5px; font-weight: 600; border: 1px solid #334155; white-space: nowrap; }}
  td {{ padding: 4px 5.5px; border: 1px solid #cbd5e1; vertical-align: top; }}
  tbody tr:nth-child(even) {{ background: #f8fafc; }}
  td.pos b code {{ color: #b91c1c; background: #fef2f2; }}
  td.neg b code {{ color: #15803d; background: #f0fdf4; }}
  .chart-box {{ border: 1px solid #cbd5e1; border-radius: 6px; padding: 6px 8px; margin: 6px 0 8px; background: #ffffff; break-inside: avoid; page-break-inside: avoid; }}
  .chart-title {{ font-size: 8.6pt; font-weight: 700; color: #0c4a6e; margin-bottom: 4px; }}
  .chart-cap {{ font-size: 7.4pt; color: #64748b; margin-top: 3px; }}
  .kpi-grid {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 7px; margin: 7px 0 9px; break-inside: avoid; page-break-inside: avoid; }}
  .kpi-card {{ background: #f8fafc; border: 1px solid #cbd5e1; border-top: 2.5px solid #0284c7; border-radius: 5px; padding: 6px 8px; }}
  .kpi-k {{ font-size: 7.1pt; color: #475569; font-weight: 600; }}
  .kpi-v {{ font-size: 13pt; font-weight: 800; color: #0f172a; margin-top: 2px; font-variant-numeric: tabular-nums; }}
  .kpi-d {{ font-size: 7pt; color: #64748b; margin-top: 2px; }}
  .risk-grid {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 7px; margin: 6px 0 8px; break-inside: avoid; page-break-inside: avoid; }}
  .risk-card {{ background: #fffbeb; border: 1px solid #fde68a; border-left: 3px solid #d97706; border-radius: 5px; padding: 6px 8px; font-size: 7.6pt; }}
  .risk-card b {{ color: #92400e; display: block; margin-bottom: 2px; }}
  .page-break {{ page-break-before: always; break-before: page; }}
  .disclaimer {{ margin-top: 10px; padding: 6px 9px; font-size: 7.3pt; color: #475569; background: #f8fafc; border: 1px solid #cbd5e1; border-radius: 4px; page-break-inside: avoid; break-inside: avoid; }}
  .mut {{ color: #64748b; font-size: 8pt; }}
  {compact_css}
  {extra_css}
</style>
</head>
<body>
{body_html}
{charts_html}
</body>
</html>"""


def _find_playwright_python() -> Path | None:
    repo_root = PRIVATE.parent
    for cand in (
        repo_root / ".venv" / "Scripts" / "python.exe",
        repo_root / ".venv" / "bin" / "python",
    ):
        if cand.is_file():
            return cand
    return None


def render_html_to_pdf(
    html_doc: str,
    pdf_path: Path | str,
    *,
    landscape: bool = False,
    margin: dict[str, str] | None = None,
    footer_text: str = "UAnalyze 6.1 確定性量化編譯器產出 · 僅供客觀研究參考，非投資推介",
    validate_no_broken_assets: bool = True,
) -> dict[str, Any]:
    """透過本機 Playwright Chromium 將自包含 HTML 確定性渲染為 A4 向量 PDF 並驗證實體完整性。"""
    assert_pdf_content_safe(html_doc, validate_no_broken_assets=validate_no_broken_assets)
    out_p = Path(pdf_path)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    margin_cfg = margin or (
        {"top": "11mm", "right": "12mm", "bottom": "14mm", "left": "12mm"}
        if landscape
        else {"top": "8.5mm", "right": "10mm", "bottom": "11mm", "left": "10mm"}
    )
    ft_esc = html_lib.escape(footer_text)
    footer_tpl = (
        '<div style="width:100%;font-family:\'Microsoft JhengHei\',sans-serif;font-size:6.8pt;'
        'color:#64748b;padding:0 10mm;display:flex;justify-content:space-between;align-items:center;">'
        f"<span>{ft_esc}</span>"
        '<span>第 <span class="pageNumber"></span> / <span class="totalPages"></span> 頁</span>'
        "</div>"
    )

    with tempfile.TemporaryDirectory() as td:
        tmp_html = Path(td) / "report_print.html"
        tmp_html.write_text(html_doc, encoding="utf-8")
        target_uri = tmp_html.resolve().as_uri()
        try:
            from playwright.sync_api import sync_playwright

            with sync_playwright() as p:
                import shutil
                try:
                    browser = p.chromium.launch(headless=True)
                except Exception as launch_exc:
                    sys_bin = next(
                        (shutil.which(c) for c in ("chromium", "chromium-browser", "google-chrome", "msedge") if shutil.which(c)),
                        None,
                    )
                    if not sys_bin:
                        raise RuntimeError(
                            f"無法啟動 Playwright Chromium（請執行 playwright install chromium 或安裝系統 Chromium）：{launch_exc}"
                        ) from launch_exc
                    browser = p.chromium.launch(headless=True, executable_path=sys_bin)
                try:
                    context = browser.new_context(offline=True)
                    page = context.new_page()
                    page.route(
                        "**/*",
                        lambda route: (
                            route.continue_()
                            if (route.request.url == target_uri or route.request.url.startswith("data:"))
                            else route.abort()
                        ),
                    )
                    page.goto(target_uri, wait_until="load", timeout=30000)
                    page.pdf(
                        path=str(out_p),
                        format="A4",
                        landscape=landscape,
                        print_background=True,
                        display_header_footer=True,
                        header_template="<div></div>",
                        footer_template=footer_tpl,
                        margin=margin_cfg,
                    )
                    context.close()
                finally:
                    browser.close()
        except ImportError as exc:
            venv_py = _find_playwright_python()
            if venv_py is None or venv_py.resolve() == Path(sys.executable).resolve():
                raise RuntimeError(
                    "本環境未安裝 Playwright Chromium，無法直接渲染 PDF（請執行 uv pip install playwright && playwright install chromium）"
                ) from exc
            helper = (
                "import json, sys; from playwright.sync_api import sync_playwright; "
                "html_u, pdf_p, ft, mg, ls = sys.argv[1], sys.argv[2], sys.argv[3], json.loads(sys.argv[4]), sys.argv[5] == '1'; "
                "p = sync_playwright().start(); "
                "b = p.chromium.launch(headless=True); "
                "ctx = b.new_context(offline=True); "
                "pg = ctx.new_page(); "
                "pg.route('**/*', lambda rt: rt.continue_() if (rt.request.url == html_u or rt.request.url.startswith('data:')) else rt.abort()); "
                "pg.goto(html_u, wait_until='load', timeout=30000); "
                "pg.pdf(path=pdf_p, format='A4', landscape=ls, print_background=True, "
                "display_header_footer=True, header_template='<div></div>', footer_template=ft, margin=mg); "
                "ctx.close(); b.close(); p.stop()"
            )
            r = subprocess.run(
                [
                    str(venv_py),
                    "-X",
                    "utf8",
                    "-c",
                    helper,
                    target_uri,
                    str(out_p),
                    footer_tpl,
                    json.dumps(margin_cfg),
                    "1" if landscape else "0",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
                check=False,
            )
            if r.returncode != 0:
                raise RuntimeError(f"Playwright PDF 渲染失敗 (exit {r.returncode}): {r.stderr.strip()}") from exc

    raw = out_p.read_bytes()
    if not raw.startswith(b"%PDF-"):
        raise RuntimeError(f"產出檔案非有效 PDF 格式：{out_p}")
    pages = len(re.findall(rb"/Type\s*/Page\b", raw))
    return {"path": str(out_p), "bytes": len(raw), "pages": pages}


def render_report_pdf(
    md_or_html: str,
    out_path: Path | str,
    *,
    charts: list[dict[str, Any]] | None = None,
    title: str = "UAnalyze 6.1 量化研究報告",
    subtitle: str = "",
    mode: str = "committee_full",
    compact: bool = False,
    kicker: str = "UANALYZE 6.0 INSTITUTIONAL RESEARCH DOSSIER",
    footer_text: str | None = None,
    validate_no_broken_assets: bool = True,
) -> dict[str, Any]:
    """統一向量 PDF 交付入口（接受 Markdown 或完整 HTML ＋ 向量 SVG/PNG 圖表卡片）。"""
    stripped = md_or_html.lstrip()
    is_html = stripped.lower().startswith("<!doctype") or stripped.lower().startswith("<html")
    is_landscape = mode == "dossier_landscape"
    if is_html:
        html_doc = md_or_html
    else:
        html_doc = render_markdown_to_print_html(
            md_or_html,
            title=title,
            subtitle=subtitle,
            compact=compact,
            mode=mode,
            charts=charts,
            kicker=kicker,
        )
    if compact and is_landscape:
        margin_cfg = {"top": "7.5mm", "right": "9mm", "bottom": "10.5mm", "left": "9mm"}
    elif mode == "telegram_2page":
        margin_cfg = {"top": "8mm", "right": "9.5mm", "bottom": "10.5mm", "left": "9.5mm"}
    elif is_landscape:
        margin_cfg = {"top": "11mm", "right": "12mm", "bottom": "14mm", "left": "12mm"}
    else:
        margin_cfg = {"top": "10mm", "right": "11mm", "bottom": "13mm", "left": "11mm"}

    ft = footer_text or "UAnalyze 6.0 確定性複合編譯器自動產出 · 僅供客觀研究參考，非投資推介"
    return render_html_to_pdf(
        html_doc,
        out_path,
        landscape=is_landscape,
        margin=margin_cfg,
        footer_text=ft,
        validate_no_broken_assets=validate_no_broken_assets,
    )


# ── 回測報告專用 2 頁 Telegram 精簡版 / 完整投委會版 HTML 與 PDF 編譯 ─────────

def build_backtest_print_html(
    res: dict[str, Any],
    *,
    mode: str = "telegram_2page",
    title: str | None = None,
) -> str:
    """將 `sim_engine.run_backtest()` 或 `strategy_spec.run_custom_*()` 結果編譯為高密度向量列印 HTML。"""
    rep_title = str(title or res.get("title") or "UAnalyze 6.1 全市場量化回測報告")
    res_mode = str(res.get("mode") or "sim_backtest")

    if res_mode == "custom_signals":
        return _build_custom_signals_print_html(res, rep_title=rep_title, mode=mode)
    if res_mode == "custom_weights":
        return _build_custom_weights_print_html(res, rep_title=rep_title, mode=mode)
    return _build_sim_engine_print_html(res, rep_title=rep_title, mode=mode)


def _fmt_num(v: Any, digits: int = 2, signed: bool = False, suffix: str = "") -> str:
    if v is None:
        return "—"
    try:
        fv = float(v)
    except (TypeError, ValueError):
        return "—"
    if not math.isfinite(fv):
        return "—"
    fmt = f"{fv:+.{digits}f}" if signed else f"{fv:.{digits}f}"
    return f"{fmt}{suffix}"


def _fmt_int(v: Any) -> str:
    if v is None:
        return "0"
    try:
        return f"{int(v):,}"
    except (TypeError, ValueError):
        return "—"


def _fmt_pct(v: Any, digits: int = 2, signed: bool = False) -> str:
    if v is None:
        return "—"
    try:
        fv = float(v)
        if not math.isfinite(fv):
            return "—"
        return f"{fv:+.{digits}f}%" if signed else f"{fv:.{digits}f}%"
    except (TypeError, ValueError):
        return str(v)


def _build_custom_signals_print_html(res: dict[str, Any], *, rep_title: str, mode: str) -> str:
    esc = html_lib.escape
    ts = res.get("trade_stats") or {}
    cb = res.get("cluster_bootstrap") or {}
    ex = res.get("extreme_strip_test") or {}
    pp = res.get("primary_portfolio") or {}
    ports = res.get("portfolios") or {}
    sg = res.get("stat_guard") or {}
    dsr_info = sg.get("deflated_sharpe") or {}
    cs2 = res.get("cost_stress_2x") or {}
    echo = res.get("spec_echo") or {}
    bm_lbl = str(pp.get("benchmark_name") or "含息 0050")
    max_slots = int(pp.get("max_slots") or 10)

    # 圖 1：多槽位固定資金淨值曲線 vs 0050
    cs_main = pp.get("chart_series") or {}
    dates_p = cs_main.get("dates") or []
    curves: list[dict[str, Any]] = []
    if cs_main.get("benchmark_eq"):
        curves.append({"label": bm_lbl, "values": cs_main["benchmark_eq"], "color": "#475569", "width": 1.7, "dash": "4 3"})
    for sl_key, col in (("slots_20", "#0284c7"), (f"slots_{max_slots}", "#dc2626")):
        if sl_key in ports and (ports[sl_key].get("chart_series") or {}).get("strategy_eq"):
            if sl_key == f"slots_{max_slots}" and any(c["label"].startswith(f"{max_slots}槽") for c in curves):
                continue
            sl_n = ports[sl_key].get("max_slots")
            cs_s = ports[sl_key]["chart_series"]
            curves.append({"label": f"{sl_n}槽", "dates": cs_s.get("dates"), "values": cs_s["strategy_eq"], "color": col, "width": 2.0})
    ex_p = ex.get("ex_top_k_portfolio_main") or {}
    if (ex_p.get("chart_series") or {}).get("strategy_eq"):
        cs_ex = ex_p["chart_series"]
        curves.append({"label": f"除前{ex.get('top_k', 3)}事件", "dates": cs_ex.get("dates"), "values": cs_ex["strategy_eq"], "color": "#d97706", "width": 1.6, "dash": "2 2"})

    eq_svg = svg_equity_drawdown_chart(
        dates_p,
        curves,
        dd_series=cs_main.get("strategy_dd"),
        bm_dd_series=cs_main.get("benchmark_dd"),
        title=f"固定資金淨值曲線（{pp.get('from_date', '')} ～ {pp.get('to_date', '')}，起點 1.0x）與水下回撤",
        height=230 if mode == "telegram_2page" else 255,
    )
    yr_svg = svg_yearly_bar_chart(
        res.get("yearly_breakdown") or [],
        mode="trades_and_ret",
        title="逐年事件樣本集中度與平均單筆報酬",
        height=158 if mode == "telegram_2page" else 185,
    )

    # 選股漏斗表
    funnel_rows = "".join(
        f"<tr><td>{esc(str(f['step']))}</td><td style='text-align:right'>{int(f['remaining_signals']):,}</td>"
        f"<td style='text-align:right'>{int(f['dropped_signals']):,}</td><td style='text-align:right'>{int(f['active_days']):,}</td></tr>"
        for f in (res.get("funnel_trace") or [])
    )

    # 極端事件剝離表
    tk_only = ex.get("top_k_only") or {}
    ex_only = ex.get("ex_top_k") or {}
    strip_rows = (
        f"<tr><td><b>全期實戰基準</b></td><td style='text-align:right'>{_fmt_int(ts.get('n'))}</td>"
        f"<td style='text-align:right'>{_fmt_pct(ts.get('win_rate_pct'), 1)}</td><td style='text-align:right'>{_fmt_pct(ts.get('mean_net_ret_pct'), 2, True)}</td>"
        f"<td style='text-align:right'>{ts.get('profit_factor', '—')}</td><td style='text-align:right'>{_fmt_pct(pp.get('cagr_pct'), 2, True)}</td></tr>"
        f"<tr><td>前 {ex.get('top_k', 3)} 大事件叢集（佔 {_fmt_num(ex.get('top_k_share_pct'), 1, False, '%')}）</td><td style='text-align:right'>{_fmt_int(tk_only.get('n'))}</td>"
        f"<td style='text-align:right'>{_fmt_pct(tk_only.get('win_rate_pct'), 1)}</td><td style='text-align:right'>{_fmt_pct(tk_only.get('mean_net_ret_pct'), 2, True)}</td>"
        f"<td style='text-align:right'>{tk_only.get('profit_factor', '—')}</td><td style='text-align:right'>—</td></tr>"
        f"<tr><td><b>剔除前 {ex.get('top_k', 3)} 大事件後（常態樣本）</b></td><td style='text-align:right'>{_fmt_int(ex_only.get('n'))}</td>"
        f"<td style='text-align:right'>{_fmt_pct(ex_only.get('win_rate_pct'), 1)}</td><td style='text-align:right'>{_fmt_pct(ex_only.get('mean_net_ret_pct'), 2, True)}</td>"
        f"<td style='text-align:right'>{ex_only.get('profit_factor', '—')}</td><td style='text-align:right'>{_fmt_pct(ex_p.get('cagr_pct'), 2, True)}</td></tr>"
    )

    # Spec Echo 條件單位表
    cond_rows = "".join(
        f"<tr><td>{esc(c['name'])}</td><td>{'大盤' if c['scope'] == 'market' else '個股'}</td>"
        f"<td><code>{esc(c['metric'])} {esc(c['operator'])} {esc(str(c['threshold']))}</code></td>"
        f"<td><b>{esc(c['unit_label'])}</b> (<code>{esc(c['unit'])}</code>)</td></tr>"
        for c in (echo.get("unit_summary") or [])
    )
    warns_html = "".join(
        f"<li><b>[{esc(w['code'])}]</b> {esc(w['message'])}</li>"
        for w in (echo.get("warnings") or [])
    )

    # stat_guard 表
    ho = sg.get("temporal_holdout") or {}
    bm_p = (sg.get("monthly_excess_bootstrap") or {}).get("p_one_sided")
    sh2_s = _fmt_num(cs2.get("portfolio_sharpe"), 2)
    sg_rows = (
        f"<tr><td>Deflated Sharpe Ratio (DSR, trials={sg.get('n_trials_used', 1)})</td><td style='text-align:right'><b>{dsr_info.get('dsr', '—')}</b></td>"
        f"<td>PSR vs 0 = {sg.get('psr_vs_zero', '—')}｜MinTRL = {sg.get('min_trl_years', '—')} 年</td></tr>"
        f"<tr><td>事件叢集 Bootstrap（Kish N_eff = {_fmt_num(cb.get('kish_n_eff_events'), 2)}）</td><td style='text-align:right'><b>{_fmt_pct(cb.get('event_equal_weighted_mean_pct'), 2, True)}</b></td>"
        f"<td>事件等權 p = {cb.get('event_equal_weighted_p_val', '—')}｜95% CI {cb.get('event_equal_weighted_ci95_pct', '—')}</td></tr>"
        f"<tr><td>時序前後期切分 / 對基準月超額檢定</td><td style='text-align:right'><b>{'通過' if ho.get('passed') else '未通過'}</b></td>"
        f"<td>對 {esc(bm_lbl)} 月超額單尾 p = {bm_p if bm_p is not None else '—'}</td></tr>"
        f"<tr><td>2 倍費稅壓力測試（{cs2.get('roundtrip_cost_2x_pct', '—')}%）</td><td style='text-align:right'><b>{_fmt_pct(cs2.get('portfolio_cagr_pct'), 2, True)}</b></td>"
        f"<td>單筆均值 {_fmt_pct(cs2.get('trade_mean_net_ret_pct'), 2, True)}｜組合 Sharpe {sh2_s}</td></tr>"
    )

    esem = echo.get("execution_semantics") or {}
    sl_avg = ts.get("stop_loss_avg_ret_pct")
    page2_cls = "page-break" if mode == "telegram_2page" else ""

    html_body = f"""
<div class="doc-banner">
  <div class="doc-kicker">UANALYZE 6.1 PIT 全市場開放式回測報告 · ZERO-LOOKAHEAD VERIFIED</div>
  <h1>{esc(rep_title)}</h1>
  <div class="doc-sub">區間 {esc(str(pp.get('from_date', '')))} ～ {esc(str(pp.get('to_date', '')))}（{pp.get('years', 0)} 年）｜基準：{esc(bm_lbl)}｜進場：{esc(str(esem.get('entry', '')))}｜雙邊成本 {_fmt_num(esem.get('roundtrip_cost_pct'), 3, False, '%')}</div>
</div>

<div class="callout"><b>一句話核心結論：</b>{esc(str(res.get('verdict_summary') or ''))}</div>

<div class="kpi-grid">
  <div class="kpi-card">
    <div class="kpi-k">單筆實戰勝率 / 淨報酬</div>
    <div class="kpi-v">{_fmt_pct(ts.get('win_rate_pct'), 1)} / {_fmt_pct(ts.get('mean_net_ret_pct'), 2, True)}</div>
    <div class="kpi-d">共 {_fmt_int(ts.get('n'))} 筆（PF {ts.get('profit_factor', '—')}）</div>
  </div>
  <div class="kpi-card">
    <div class="kpi-k">有效獨立事件 / 事件等權</div>
    <div class="kpi-v">N_eff {_fmt_num(cb.get('kish_n_eff_events'), 2)} / {_fmt_pct(cb.get('event_equal_weighted_mean_pct'), 2, True)}</div>
    <div class="kpi-d">共 {cb.get('n_clusters', 0)} 叢集（p = {cb.get('event_equal_weighted_p_val', '—')}）</div>
  </div>
  <div class="kpi-card">
    <div class="kpi-k">{max_slots} 槽年化 vs {esc(bm_lbl)}</div>
    <div class="kpi-v">{_fmt_pct(pp.get('cagr_pct'), 2, True)} vs {_fmt_pct(pp.get('bm_cagr_pct'), 2, True)}</div>
    <div class="kpi-d">超額 {_fmt_num(pp.get('excess_cagr_pp'), 2, True)} pp/年｜Sharpe {_fmt_num(pp.get('sharpe'), 2)}</div>
  </div>
  <div class="kpi-card">
    <div class="kpi-k">最大回撤 / 資金利用率</div>
    <div class="kpi-v">{_fmt_pct(pp.get('mdd_pct'), 1)} / {_fmt_num(pp.get('avg_capital_utilization_pct'), 1, False, '%')}</div>
    <div class="kpi-d">接單率 {_fmt_num(pp.get('acceptance_rate_pct'), 1, False, '%')}（{pp.get('accepted_trades', 0)} 筆成交）</div>
  </div>
</div>

<div class="chart-box">{eq_svg}</div>
<div class="chart-box">{yr_svg}</div>

<div class="{page2_cls}"></div>
<h2>一、無 LLM 確定性規格確認卡（Spec Echo｜鎖定單位與出場語意）</h2>
<div class="callout" style="margin-bottom:5px">
  <b>出場語意：</b>{esc(str(esem.get('exit', '')))}<br/>
  <b>漲跌停鎖死防呆：</b>{'啟用' if esem.get('respect_limit_locks') else '關閉'}（跳過漲停鎖死 {ts.get('skipped_limit_up', 0)} 筆、跌停順延賣出 {ts.get('delayed_limit_down', 0)} 次）｜<b>同股重疊：</b>{'允許' if esem.get('allow_overlap') else '禁止'}
</div>
{f"<table><thead><tr><th>條件名稱</th><th>層級</th><th>公式門檻</th><th>鎖定單位</th></tr></thead><tbody>{cond_rows}</tbody></table>" if cond_rows else ""}
{f"<ul style='font-size:7.4pt;color:#92400e;margin-bottom:5px'>{warns_html}</ul>" if warns_html else ""}

<h2>二、選股漏斗透明帳本與前 {ex.get('top_k', 3)} 大極端事件剝離</h2>
<table><thead><tr><th>篩選層級</th><th style='text-align:right'>剩餘訊號</th><th style='text-align:right'>該層刷除</th><th style='text-align:right'>觸發天數</th></tr></thead><tbody>{funnel_rows}</tbody></table>
<table><thead><tr><th>樣本切片</th><th style='text-align:right'>筆數</th><th style='text-align:right'>勝率</th><th style='text-align:right'>單筆淨報酬</th><th style='text-align:right'>獲利因子</th><th style='text-align:right'>{max_slots} 槽年化</th></tr></thead><tbody>{strip_rows}</tbody></table>

<h2>三、stat_guard 防自欺統計檢定與實戰微結構盲點</h2>
<table><thead><tr><th>檢定項目</th><th style='text-align:right'>主指標</th><th>細項判讀</th></tr></thead><tbody>{sg_rows}</tbody></table>

<div class="risk-grid">
  <div class="risk-card"><b>停損實際滑價風險</b>觸及停損 {ts.get('stop_loss_count', 0)} 筆，含跳空與費稅平均實損 {_fmt_pct(sl_avg, 2) if sl_avg is not None else '無觸發'}。</div>
  <div class="risk-card"><b>長尾卡倉時間成本</b>持有 &gt; 60 日佔 {_fmt_num(ts.get('hold_gt_60d_pct'), 1, False, '%')}、&gt; 250 日佔 {_fmt_num(ts.get('hold_gt_250d_pct'), 1, False, '%')}，最長單筆達 {ts.get('max_hold_days', 0)} 交易日。</div>
  <div class="risk-card"><b>集中爆發槽位瓶頸</b>{max_slots} 槽僅承接 {pp.get('accepted_trades', 0)} / {ts.get('n', 0)} 筆（{_fmt_num(pp.get('acceptance_rate_pct'), 1, False, '%')}），平均資金利用率 {_fmt_num(pp.get('avg_capital_utilization_pct'), 1, False, '%')}。</div>
</div>

<div class="disclaimer">{esc(str(res.get('disclaimer') or ''))}</div>
"""
    extra_css = """
  body { font-size: 7.8pt; line-height: 1.34; }
  .doc-banner { padding: 8px 12px 7px; margin-bottom: 7px; }
  .doc-banner h1 { font-size: 13pt; }
  h2 { font-size: 9.2pt; margin: 7px 0 4px; padding: 2.5px 7px; }
  table { margin: 3px 0 6px; font-size: 7.2pt; }
  th { padding: 3px 5px; }
  td { padding: 2.6px 5px; }
  .chart-box { padding: 4px 6px; margin: 5px 0 6px; }
  .callout { padding: 5px 8px; font-size: 7.6pt; margin-bottom: 6px; }
""" if mode == "telegram_2page" else ""

    return f"""<!doctype html>
<html lang="zh-Hant">
<head><meta charset="utf-8"><title>{esc(rep_title)}</title>
<style>
  @page {{ size: A4 portrait; margin: {'8mm 9.5mm 10.5mm 9.5mm' if mode == 'telegram_2page' else '10mm 11mm 13mm 11mm'}; }}
  * {{ box-sizing: border-box; }}
  body {{ font-family: "Microsoft JhengHei", "Noto Sans TC", "PingFang TC", sans-serif; color: #0f172a; font-size: 8.5pt; line-height: 1.42; margin: 0; -webkit-print-color-adjust: exact; print-color-adjust: exact; }}
  .doc-banner {{ background: linear-gradient(135deg, #0f172a 0%, #1e3a5f 100%); color: #f8fafc; padding: 10px 14px 9px; border-radius: 6px; margin-bottom: 9px; border-bottom: 3px solid #0284c7; }}
  .doc-kicker {{ font-size: 6.8pt; letter-spacing: .12em; color: #38bdf8; font-weight: 700; margin-bottom: 2px; }}
  .doc-banner h1 {{ font-size: 14pt; color: #ffffff; margin: 0; }}
  .doc-sub {{ font-size: 7.6pt; color: #cbd5e1; margin-top: 3px; }}
  h2 {{ font-size: 10.2pt; color: #0c4a6e; margin: 10px 0 5px; padding: 3px 8px; border-left: 3.5px solid #0284c7; background: #f0f9ff; border-radius: 0 4px 4px 0; page-break-after: avoid; break-after: avoid; }}
  .callout {{ background: #f8fafc; border: 1px solid #cbd5e1; border-left: 3.5px solid #0284c7; border-radius: 4px; padding: 6px 9px; font-size: 8pt; color: #1e293b; margin-bottom: 7px; break-inside: avoid; }}
  .kpi-grid {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 6px; margin: 6px 0 7px; break-inside: avoid; }}
  .kpi-card {{ background: #f8fafc; border: 1px solid #cbd5e1; border-top: 2.5px solid #0284c7; border-radius: 5px; padding: 5px 7px; }}
  .kpi-k {{ font-size: 6.8pt; color: #475569; font-weight: 600; }}
  .kpi-v {{ font-size: 10.6pt; font-weight: 800; color: #0f172a; margin-top: 2px; font-variant-numeric: tabular-nums; }}
  .kpi-d {{ font-size: 6.6pt; color: #64748b; margin-top: 2px; }}
  .chart-box {{ border: 1px solid #cbd5e1; border-radius: 6px; padding: 5px 7px; margin: 6px 0 7px; background: #ffffff; break-inside: avoid; }}
  table {{ width: 100%; border-collapse: collapse; margin: 4px 0 7px; font-size: 7.5pt; }}
  thead {{ display: table-header-group; }}
  tr {{ break-inside: avoid; page-break-inside: avoid; }}
  th {{ background: #0f172a; color: #f8fafc; padding: 4px 5px; font-weight: 600; border: 1px solid #334155; text-align: left; }}
  td {{ padding: 3.2px 5px; border: 1px solid #cbd5e1; vertical-align: top; }}
  tbody tr:nth-child(even) {{ background: #f8fafc; }}
  code {{ font-family: Consolas, ui-monospace, monospace; background: #f1f5f9; padding: 0.5px 3px; border-radius: 3px; font-size: 7pt; }}
  .risk-grid {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 6px; margin: 6px 0 7px; break-inside: avoid; }}
  .risk-card {{ background: #fffbeb; border: 1px solid #fde68a; border-left: 3px solid #d97706; border-radius: 5px; padding: 5px 7px; font-size: 7.2pt; }}
  .risk-card b {{ color: #92400e; display: block; margin-bottom: 2px; }}
  .page-break {{ page-break-before: always; break-before: page; }}
  .disclaimer {{ margin-top: 7px; padding: 5px 8px; font-size: 6.9pt; color: #475569; background: #f8fafc; border: 1px solid #cbd5e1; border-radius: 4px; break-inside: avoid; }}
  {extra_css}
</style>
</head>
<body>{html_body}</body>
</html>"""


def _build_custom_weights_print_html(res: dict[str, Any], *, rep_title: str, mode: str) -> str:
    m = res.get("metrics") or {}
    sg = res.get("stat_guard") or {}
    dsr_info = sg.get("deflated_sharpe") or {}
    cs2 = res.get("cost_stress_2x") or {}
    echo = res.get("spec_echo") or {}
    bm_lbl = str(m.get("benchmark_name") or "含息 0050")
    cs = m.get("chart_series") or {}

    eq_svg = svg_equity_drawdown_chart(
        cs.get("dates") or [],
        [
            {"label": bm_lbl, "values": cs.get("benchmark_eq") or [], "color": "#475569", "width": 1.6, "dash": "4 3"},
            {"label": "策略淨值", "values": cs.get("strategy_eq") or [], "color": "#0284c7", "width": 2.1},
        ],
        dd_series=cs.get("strategy_dd"),
        bm_dd_series=cs.get("benchmark_dd"),
        title=f"開放權重淨值曲線（{m.get('from_date', '')} ～ {m.get('to_date', '')}）與水下回撤",
    )
    yr_svg = svg_yearly_bar_chart(m.get("yearly") or [], mode="strat_vs_bm", title=f"逐年報酬對照（策略 vs {bm_lbl}）")
    md_extra = (
        f"# {rep_title}\n\n"
        f"> **一句話結論**：{res.get('verdict_summary', '')}\n\n"
        f"{echo.get('markdown', '')}\n\n"
        f"## 績效與 stat_guard 防自欺摘要\n\n"
        f"| 指標 | 策略數值 | {bm_lbl} / 判讀 |\n"
        f"| :--- | ---: | :--- |\n"
        f"| 年化報酬 (CAGR) | **`{_fmt_pct(m.get('cagr_pct'), 2, True)}`** | 基準 {_fmt_pct(m.get('bm_cagr_pct'), 2, True)}（超額 {_fmt_num(m.get('excess_cagr_pp'), 2, True)} pp） |\n"
        f"| 夏普 / 索提諾 | `{_fmt_num(m.get('sharpe'), 2)} / {_fmt_num(m.get('sortino'), 2)}` | 年化波動 {_fmt_pct(m.get('ann_vol_pct'), 1)} |\n"
        f"| 最大水下回撤 (MDD) | `{_fmt_pct(m.get('mdd_pct'), 2)}` | 基準 {_fmt_pct(m.get('bm_mdd_pct'), 2)} |\n"
        f"| Deflated Sharpe (DSR) | `{dsr_info.get('dsr', '—')}` | PSR = {sg.get('psr_vs_zero', '—')}｜MinTRL = {sg.get('min_trl_years', '—')} 年 |\n"
        f"| 2 倍費稅壓力測試 | `{_fmt_pct(cs2.get('portfolio_cagr_pct'), 2, True)}` | 雙邊 2x 費稅 {cs2.get('roundtrip_cost_2x_pct', '—')}% |\n\n"
        f"{res.get('disclaimer', '')}"
    )
    return render_markdown_to_print_html(
        md_extra,
        title=rep_title,
        subtitle=f"{m.get('from_date', '')} ～ {m.get('to_date', '')}｜基準：{bm_lbl}",
        mode="telegram_2page" if mode == "telegram_2page" else "committee_full",
        charts=[{"title": "淨值曲線與水下回撤", "svg": eq_svg}, {"title": "逐年報酬對照", "svg": yr_svg}],
        kicker="UANALYZE 6.1 OPEN WEIGHTS BACKTEST REPORT",
    )


def _build_sim_engine_print_html(res: dict[str, Any], *, rep_title: str, mode: str) -> str:
    m = res.get("metrics") or {}
    ts = res.get("trade_summary") or {}
    gates = res.get("three_gates") or {}
    rc = res.get("report_card") or {}
    rc_lights = rc.get("lights") or {}
    bm_lbl = str(res.get("benchmark_name") or "含息 0050")
    cs = m.get("chart_series") or {}
    s_eq = [float(x) / 100.0 if (x is not None and math.isfinite(float(x))) else None for x in (cs.get("strategy_eq") or [])]
    b_eq = [float(x) / 100.0 if (x is not None and math.isfinite(float(x))) else None for x in (cs.get("benchmark_eq") or [])]

    eq_svg = svg_equity_drawdown_chart(
        cs.get("dates") or [],
        [
            {"label": bm_lbl, "values": b_eq, "color": "#475569", "width": 1.6, "dash": "4 3"},
            {"label": "策略淨值", "values": s_eq, "color": "#0284c7", "width": 2.1},
        ],
        dd_series=cs.get("strategy_dd"),
        bm_dd_series=cs.get("benchmark_dd"),
        title=f"策略淨值曲線（{m.get('from_date', '')} ～ {m.get('to_date', '')}，起點 1.0x）與水下回撤",
    )
    hm = m.get("monthly_heatmap") or {}
    yr_rows = [
        {"year": yr, "strat_ret_pct": hm[yr].get("YTD"), "bm_ret_pct": None}
        for yr in sorted(hm.keys())
        if hm[yr].get("YTD") is not None
    ]
    yr_svg = svg_yearly_bar_chart(yr_rows, mode="strat_vs_bm", title="策略年度扣費淨報酬（YTD %）") if yr_rows else ""

    light_lines = [
        f"- **{lbl}**：`{lt.get('label', '—')}` — {lt.get('summary', '')}"
        for k, lbl in (("honest_cost", "誠實成本"), ("significance", "統計顯著"), ("robustness", "參數與時點穩健"))
        if (lt := rc_lights.get(k))
    ]
    md = (
        f"# {rep_title}\n\n"
        f"> **報告卡總評**：{rc.get('overall_label', '—')}｜年化報酬 `{_fmt_pct(m.get('cagr_pct'), 2, True)}` vs {bm_lbl} `{_fmt_pct(m.get('bm_cagr_pct'), 2, True)}`（超額 `{_fmt_num(m.get('excess_cagr_pp'), 2, True)} pp/年`）\n\n"
        f"## 核心績效與三關防自欺檢驗\n\n"
        f"| 構面 | 策略數值 | 對照與說明 |\n"
        f"| :--- | ---: | :--- |\n"
        f"| 年化報酬 (CAGR) | **`{_fmt_pct(m.get('cagr_pct'), 2, True)}`** | {bm_lbl} {_fmt_pct(m.get('bm_cagr_pct'), 2, True)} |\n"
        f"| 累積總報酬 | `{_fmt_pct(m.get('total_return_pct'), 1, True)}` | {bm_lbl} {_fmt_pct(m.get('bm_total_return_pct'), 1, True)} |\n"
        f"| 夏普 / 索提諾 | `{_fmt_num(m.get('sharpe'), 2)} / {_fmt_num(m.get('sortino'), 2)}` | 年化波動 {_fmt_pct(m.get('ann_vol_pct'), 1)} |\n"
        f"| 最大水下回撤 (MDD) | `{_fmt_pct(m.get('max_drawdown_pct'), 2)}` | {bm_lbl} {_fmt_pct(m.get('bm_max_drawdown_pct'), 2)} |\n"
        f"| 2 倍成本壓力 | `{_fmt_pct(gates.get('stress_2x_cagr_pct'), 2, True)}` | 前後期切分：{'通過' if gates.get('temporal_holdout_pass') else '待觀察'} |\n"
        f"| 已平倉勝率 / 換手 | `{_fmt_pct(ts.get('win_rate_pct'), 1)}` | 共 {ts.get('closed_trades', 0)} 筆｜年化單邊換手 {_fmt_pct(ts.get('annualized_one_way_turnover_pct'), 1)} |\n\n"
        + ("## 報告卡三燈明細\n\n" + "\n".join(light_lines) + "\n\n" if light_lines else "")
        + f"{res.get('disclaimer', '')}"
    )
    charts = [{"title": "淨值曲線與水下回撤", "svg": eq_svg}]
    if yr_svg:
        charts.append({"title": "逐年扣費淨報酬", "svg": yr_svg})
    return render_markdown_to_print_html(
        md,
        title=rep_title,
        subtitle=f"區間 {m.get('from_date', '')} ～ {m.get('to_date', '')}｜基準：{bm_lbl}",
        mode="telegram_2page" if mode == "telegram_2page" else "committee_full",
        charts=charts,
        kicker="UANALYZE 6.1 PIT BACKTEST REPORT",
    )


def render_backtest_report_pdf(
    res: dict[str, Any],
    pdf_path: Path | str,
    *,
    mode: str = "telegram_2page",
    title: str | None = None,
) -> dict[str, Any]:
    """將回測結果 dict 直接渲染為乾淨 A4 向量 PDF（支援 telegram_2page 與 committee_full）。"""
    html_doc = build_backtest_print_html(res, mode=mode, title=title)
    return render_report_pdf(
        html_doc,
        pdf_path,
        mode=mode,
        title=str(title or res.get("title") or "UAnalyze 6.1 量化回測報告"),
        footer_text="UAnalyze 6.1 PIT 量化回測引擎自動產出 · 僅供客觀研究參考，非投資推介",
    )
