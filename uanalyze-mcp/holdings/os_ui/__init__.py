"""OS 個人化層：所有 UAnalyze 單檔 HTML 共用的底色／輔色／漲跌色慣例與共用元件。

屬性契約照 CatOS v1（`personalOsStore.ts`）：
- `data-surface-tone`：noir／oled／titanium／midnight／carbon／emerald-dark
- `data-accent`：cyan／silver／emerald／blue／violet／gold／amber／rose
- `data-color-conv`：red-up／green-up／blue-up／gold-up
UAnalyze 預設組合「台股墨黑紅漲」＝ noir＋cyan＋red-up。

做法：建置時把 `os_ui.css`（含由下方色票產生的 token 規則）、`os_boot.js`（同步套用設定，避免閃色）、
`risk_math.js` 與 `os_ui.js`（面板、熱力矩陣、四問、計算器）全部內嵌進單檔 HTML 的 </head> 前，不連 CDN，在 `local_server.HTML_CSP`
（允許行內 script／style）下可跑。

變數對應（不必改模板既有規則）：模板原本的 `--bg --surface --raised --line --text --muted --accent --accent-weak
--up --down --warn --good --bad`、`regime_dashboard.html` 的 `--panel --border` 都由這層覆寫；另外輸出 CatOS 同名 token
（`--background --sidebar --surface-raised --border --primary --accent-hex`）。差異：UAnalyze 模板的 `--accent` 一直是
實色輔色，CatOS 的 `--accent` 是混色背景，這裡維持 UAnalyze 語意，混色背景用 `--accent-weak`。

漲跌方向色（價格、報酬正負）一律 `--up／--down`，跟著漲跌慣例切換；好壞判斷色（通過／未過、警示）
用 `--good／--bad／--warn`，固定不隨漲跌慣例改變。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
STORAGE_KEY = "ua_os_settings_v1"
MARKER = "data-ua-os-injected"

DEFAULTS: dict[str, str] = {"tone": "noir", "accent": "cyan", "conv": "red-up"}

# 底色（CatOS SURFACE_PALETTE 原值）
SURFACES: dict[str, dict[str, str]] = {
    "noir": {"name": "Noir 黑曜墨黑", "desc": "深邃黑曜石，預設旗艦底色",
             "bg": "#101114", "sidebar": "#141519", "surface": "#181a1f", "raised": "#21232a", "border": "rgba(255,255,255,.08)"},
    "oled": {"name": "OLED 極致純黑", "desc": "純黑底，暗房看盤零雜光",
             "bg": "#000000", "sidebar": "#070709", "surface": "#0f0f13", "raised": "#16161c", "border": "rgba(255,255,255,.10)"},
    "titanium": {"name": "Titanium 冷鈦灰", "desc": "太空冷灰，工程質感",
                 "bg": "#15171c", "sidebar": "#1a1d24", "surface": "#20242c", "raised": "#2a2f3a", "border": "rgba(255,255,255,.09)"},
    "midnight": {"name": "Midnight 幽藍深空", "desc": "冷空幽藍，深夜看盤",
                 "bg": "#0a0e17", "sidebar": "#0f1420", "surface": "#141b2b", "raised": "#1c263c", "border": "rgba(56,189,248,.12)"},
    "carbon": {"name": "Carbon 碳纖暗黑", "desc": "炭黑啞光，高密度數據",
               "bg": "#0d0d0f", "sidebar": "#121215", "surface": "#17171c", "raised": "#202026", "border": "rgba(255,255,255,.07)"},
    "emerald-dark": {"name": "Void 墨玉深玄", "desc": "極暗墨玉綠底",
                     "bg": "#07100b", "sidebar": "#0b1710", "surface": "#102017", "raised": "#162c20", "border": "rgba(16,185,129,.12)"},
}

# 輔色（CatOS ACCENT_PALETTE 的 hex 與前景色；用 hex 讓 canvas 圖表也能直接吃）
ACCENTS: dict[str, dict[str, str]] = {
    "cyan": {"name": "賽博青", "hex": "#06b6d4", "fg": "#000000"},
    "silver": {"name": "鈦晶銀", "hex": "#cbd5e1", "fg": "#000000"},
    "emerald": {"name": "科技翠", "hex": "#10b981", "fg": "#000000"},
    "blue": {"name": "電光藍", "hex": "#3b82f6", "fg": "#ffffff"},
    "violet": {"name": "紫羅蘭", "hex": "#a855f7", "fg": "#ffffff"},
    "gold": {"name": "經典金", "hex": "#f59e0b", "fg": "#000000"},
    "amber": {"name": "琥珀橙", "hex": "#f97316", "fg": "#000000"},
    "rose": {"name": "緋紅玫", "hex": "#f43f5e", "fg": "#ffffff"},
}

# 漲跌色慣例（CatOS COLOR_CONVENTIONS 的 upHex／downHex）
CONVENTIONS: dict[str, dict[str, str]] = {
    "red-up": {"name": "紅漲綠跌（台股慣例）", "up": "#ef4444", "down": "#10b981"},
    "green-up": {"name": "綠漲紅跌（國際慣例）", "up": "#10b981", "down": "#f43f5e"},
    "blue-up": {"name": "藍漲珊瑚跌（色盲友善）", "up": "#38bdf8", "down": "#fb7185"},
    "gold-up": {"name": "金漲紫跌（高對比）", "up": "#fbbf24", "down": "#c084fc"},
}

PRESETS: list[dict[str, str]] = [
    {"id": "ua-noir-redup", "name": "台股墨黑紅漲（預設）", "desc": "Noir 底＋賽博青輔色＋紅漲綠跌",
     "tone": "noir", "accent": "cyan", "conv": "red-up"},
    {"id": "ua-oled-silver", "name": "純黑銀白", "desc": "OLED 純黑＋鈦晶銀＋紅漲綠跌",
     "tone": "oled", "accent": "silver", "conv": "red-up"},
    {"id": "ua-carbon-amber", "name": "碳纖琥珀", "desc": "Carbon 炭黑＋琥珀橙＋紅漲綠跌",
     "tone": "carbon", "accent": "amber", "conv": "red-up"},
    {"id": "ua-titanium-intl", "name": "冷鈦國際綠漲", "desc": "Titanium＋科技翠＋綠漲紅跌（看美股）",
     "tone": "titanium", "accent": "emerald", "conv": "green-up"},
    {"id": "ua-midnight-cvd", "name": "幽藍色盲友善", "desc": "Midnight＋電光藍＋藍漲珊瑚跌",
     "tone": "midnight", "accent": "blue", "conv": "blue-up"},
    {"id": "catos-obsidian-cyan", "name": "與 CatOS 同步", "desc": "CatOS 預設：Noir＋賽博青＋綠漲紅跌",
     "tone": "noir", "accent": "cyan", "conv": "green-up"},
]

# 好壞判斷色：固定，不隨漲跌慣例切換
JUDGEMENT = {"good": "#34d399", "bad": "#f87171", "warn": "#fbbf24"}
# 漲跌慣例是金漲時，警示色改走橘色，避免跟上漲色撞色
WARN_ALT = "#fb923c"
TEXT = {"text": "#e7e9ec", "text2": "#b6bbc3", "muted": "#979ca5"}
# 圖表序列色（均線等非方向性序列），深色底上都有足夠對比
SERIES = {"ma20": "#fbbf24", "ma60": "#60a5fa", "ma120": "#f472b6", "ma240": "#c084fc", "neutral": "#94a3b8"}


def _rgba(hex_color: str, alpha: float) -> str:
    h = hex_color.lstrip("#")
    r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    return f"rgba({r},{g},{b},{alpha})"


def _strong_line(border: str) -> str:
    """把邊線色的透明度加倍，當模板的 --line2（較明顯的分隔線）。"""
    if border.startswith("rgba(") and border.endswith(")"):
        parts = border[5:-1].split(",")
        if len(parts) == 4:
            a = min(1.0, float(parts[3]) * 2)
            return f"rgba({parts[0]},{parts[1]},{parts[2]},{round(a, 2)})"
    return border


def build_token_css() -> str:
    """由色票產生 token 規則；選擇器用 `html:root[...]`（權重 0,2,1）蓋過模板的 `:root[data-theme]` 與深色媒體查詢。"""
    lines: list[str] = []
    d_s = SURFACES[DEFAULTS["tone"]]
    d_a = ACCENTS[DEFAULTS["accent"]]
    d_c = CONVENTIONS[DEFAULTS["conv"]]
    base = {
        "color-scheme": "dark",
        "--text": TEXT["text"], "--text2": TEXT["text2"], "--muted": TEXT["muted"],
        "--foreground": TEXT["text"], "--muted-foreground": TEXT["muted"],
        "--good": JUDGEMENT["good"], "--good-weak": _rgba(JUDGEMENT["good"], 0.14),
        "--bad": JUDGEMENT["bad"], "--bad-weak": _rgba(JUDGEMENT["bad"], 0.14),
        "--warn": JUDGEMENT["warn"], "--warn-weak": _rgba(JUDGEMENT["warn"], 0.14),
        "--ok": JUDGEMENT["good"], "--err": JUDGEMENT["bad"],
        "--chart-ma20": SERIES["ma20"], "--chart-ma60": SERIES["ma60"], "--chart-ma120": SERIES["ma120"],
        "--chart-ma240": SERIES["ma240"], "--chart-neutral": SERIES["neutral"],
        "--panel": "var(--surface)", "--card": "var(--surface)", "--popover": "var(--raised)",
        "--surface-raised": "var(--raised)", "--line": "var(--border)", "--sidebar-bg": "var(--sidebar)",
    }
    lines.append("html:root:not([data-ua-os-off]){" + ";".join(f"{k}:{v}" for k, v in base.items()) + "}")

    def surf_rule(sel: str, s: dict[str, str]) -> str:
        v = {"--bg": s["bg"], "--background": s["bg"], "--sidebar": s["sidebar"], "--surface": s["surface"],
             "--raised": s["raised"], "--border": s["border"], "--line2": _strong_line(s["border"])}
        return sel + "{" + ";".join(f"{k}:{val}" for k, val in v.items()) + "}"

    def acc_rule(sel: str, a: dict[str, str]) -> str:
        v = {"--accent": a["hex"], "--primary": a["hex"], "--accent-hex": a["hex"], "--primary-foreground": a["fg"],
             "--accent-fg": a["fg"], "--accent-weak": _rgba(a["hex"], 0.14), "--ring": _rgba(a["hex"], 0.45)}
        return sel + "{" + ";".join(f"{k}:{val}" for k, val in v.items()) + "}"

    def conv_rule(sel: str, c: dict[str, str], key: str) -> str:
        v = {"--up": c["up"], "--down": c["down"], "--up-weak": _rgba(c["up"], 0.14), "--down-weak": _rgba(c["down"], 0.14)}
        if key == "gold-up":
            v["--warn"] = WARN_ALT
            v["--warn-weak"] = _rgba(WARN_ALT, 0.14)
        return sel + "{" + ";".join(f"{k}:{val}" for k, val in v.items()) + "}"

    # 預設值（沒有屬性或屬性值不認得時照預設顯示）
    lines.append(surf_rule("html:root:not([data-ua-os-off])", d_s))
    lines.append(acc_rule("html:root:not([data-ua-os-off])", d_a))
    lines.append(conv_rule("html:root:not([data-ua-os-off])", d_c, DEFAULTS["conv"]))
    for k, s in SURFACES.items():
        lines.append(surf_rule(f'html:root[data-surface-tone="{k}"]', s))
    for k, a in ACCENTS.items():
        lines.append(acc_rule(f'html:root[data-accent="{k}"]', a))
    for k, c in CONVENTIONS.items():
        lines.append(conv_rule(f'html:root[data-color-conv="{k}"]', c, k))
    return "\n".join(lines)


def os_meta() -> dict[str, Any]:
    """給前端面板用的色票清單（單一來源：本檔）。"""
    return {
        "storageKey": STORAGE_KEY,
        "defaults": DEFAULTS,
        "surfaces": [{"id": k, **v} for k, v in SURFACES.items()],
        "accents": [{"id": k, **v} for k, v in ACCENTS.items()],
        "conventions": [{"id": k, **v} for k, v in CONVENTIONS.items()],
        "presets": PRESETS,
    }


def _read(name: str) -> str:
    return (HERE / name).read_text(encoding="utf-8")


def _script_safe(js: str) -> str:
    return js.replace("</script", "<\\/script").replace("<!--", "<\\!--")


def os_head_html() -> str:
    """放在 </head> 前：token＋元件樣式，以及同步執行的腳本（boot、風險算術、面板與共用渲染器）。

    腳本全放 head：各模板的主腳本在 body 內同步執行，第一次渲染就要用到 `UAOS.renderBrief()` 等函式。
    """
    meta = json.dumps(os_meta(), ensure_ascii=False, separators=(",", ":")).replace("<", "\u003c")
    css = build_token_css() + "\n" + _read("os_ui.css")
    boot = _read("os_boot.js").replace("/*__UA_OS_META__*/null", meta)
    js = "\n".join((boot, _read("risk_math.js"), _read("plan_audit.js"), _read("os_ui.js")))
    return (f'<style id="ua-os-css">\n{css}\n</style>\n'
            f'<script id="ua-os-js">\n{_script_safe(js)}\n</script>\n')


def inject_os_ui(html: str) -> str:
    """把 OS 個人化層嵌進單檔 HTML 模板的 </head> 前；請在塞入資料／vendor 腳本之前呼叫（避免誤判 payload 內的標籤字串）。

    重複呼叫不會重複嵌入。找不到 </head> 時原樣回傳。
    """
    if MARKER in html:
        return html
    head_i = html.find("</head>")
    if head_i < 0:
        return html
    marker = f'<meta name="ua-os" {MARKER}="1">\n'
    return html[:head_i] + marker + os_head_html() + html[head_i:]


__all__ = [
    "ACCENTS", "CONVENTIONS", "DEFAULTS", "PRESETS", "STORAGE_KEY", "SURFACES",
    "build_token_css", "inject_os_ui", "os_head_html", "os_meta",
]
