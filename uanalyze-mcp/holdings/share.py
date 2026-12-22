"""匯出給朋友的互動報告（乾淨單檔＋前端 AES-256-GCM 密碼保護靜態站）。

設計重點：
1. 清理本機與他人資訊：移除頂部多組合切換的 nav 連結、優分析本機登入提醒與內部備註。
2. 支援 --public-only：可選擇完全剔除優分析付費共識，只留 100% 公開資料。
3. 前端 AES-256-GCM 加密（PBKDF2-HMAC-SHA256 600,000 次迭代）：
   - 密碼與對應 slug 只存本機 private/share_config.json（gitignore，不進 git、不印在螢幕）。
   - 靜態站（如 GitHub Pages）上完全不存明文，只有加密後的 HTML；每位朋友用不透明隨機 slug 網址。
   - 瀏覽器端用原生 Web Crypto API 解密並載入完整互動儀表板（支援手機與電腦，可記住密碼）。

用法（在 uanalyze-mcp 目錄）：
  python -X utf8 -m holdings.share --init            # 建立/補齊 private/share_config.json（不印密碼）
  python -X utf8 -m holdings.share --export          # 產出加密靜態站 + 乾淨單檔到 private/share/
  python -X utf8 -m holdings.share --publish         # 匯出並推送加密靜態站到設定的 GitHub Pages repo
  python -X utf8 -m holdings.share --publish-if-auto # 給 run_daily.ps1 排程用：僅在 auto_publish=true 時推送
"""
from __future__ import annotations

import argparse
import base64
import copy
import datetime as dt
import html as _html
import json
import os
import secrets
import shutil
import subprocess
import sys
from pathlib import Path

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

from . import ops_status
from .build import HERE, UA_DIR, build
from .debate import build_data_draft
from .os_ui import inject_os_ui
from .portfolio import PRIVATE, other_portfolios
from .source_tier import (
    PUBLIC_ONLY_TIERS,
    TIER_PUBLIC,
    TIER_UA_DATA,
    assert_no_private_leak,
    strip_non_public,
)
from .stock_brief import build_stock_brief
from .store import Store
from .win_security import find_secret_leaks, set_protected_owner_dacl
from .workbench import build_research_payload


def _collect_local_secrets_for_leak_check(cfg: dict | None = None) -> dict[str, str]:
    """收集本機行程與分享設定檔中之機密值，僅供發佈前記憶體內子字串防洩比對（絕不寫檔、絕不印出）。"""
    out: dict[str, str] = {}
    for k in ("TELEGRAM_BOT_TOKEN", "GEMINI_API_KEY", "UANALYZE_TOKEN", "UANALYZE_GIDP_TOKEN"):
        v = os.environ.get(k, "").strip()
        if len(v) >= 8:
            out[f"env:{k}"] = v
    if isinstance(cfg, dict):
        for name, info in (cfg.get("portfolios") or {}).items():
            if isinstance(info, dict):
                for fk in ("password", "link_key"):
                    v = str(info.get(fk) or "").strip()
                    if len(v) >= 8:
                        out[f"share:{name}.{fk}"] = v
        r = cfg.get("research")
        if isinstance(r, dict):
            for fk in ("password", "link_key"):
                v = str(r.get(fk) or "").strip()
                if len(v) >= 8:
                    out[f"share:research.{fk}"] = v
    return out


def assert_no_secret_leak(html_text: str, *, cfg: dict | None = None, context: str = "share") -> None:
    """發佈前強制檢查輸出 HTML 是否夾帶任何本機金鑰或分享密鑰（僅報鍵名，絕不印值）。"""
    leaked = find_secret_leaks(html_text, _collect_local_secrets_for_leak_check(cfg))
    if leaked:
        raise RuntimeError(f"[{context}] 安全阻擋：輸出內容疑似夾帶本機機密鍵（{', '.join(leaked)}），拒絕發佈")


def lock_share_config_acl(config_path: Path | None = None) -> dict:
    """以 Win32 SE_DACL_PROTECTED（非 Windows 為 0600）鎖定 share_config.json 並立即讀回驗證。"""
    return set_protected_owner_dacl(config_path or CONFIG_PATH)

SHARE_DIR = PRIVATE / "share"
SITE_DIR = SHARE_DIR / "site"
FILES_DIR = SHARE_DIR / "files"
REPO_CACHE_DIR = SHARE_DIR / "pages_repo"
CONFIG_PATH = PRIVATE / "share_config.json"

PBKDF2_ITERATIONS = 600_000
# 易讀不混淆字元集（避開 0/O、1/I/l）
_PW_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"


def generate_password() -> str:
    """產生 4 組 4 碼易輸入強密碼（約 79 bits 熵，手機也好打）。"""
    groups = ["".join(secrets.choice(_PW_ALPHABET) for _ in range(4)) for _ in range(4)]
    return "-".join(groups)


def generate_slug() -> str:
    """產生 12 碼不透明隨機路徑，避免網址暴露朋友姓名。"""
    return secrets.token_hex(6)


def generate_link_key() -> str:
    """產生 256-bit URL-safe 隨機分享金鑰（放網址 # 後端，不傳給伺服器）。"""
    return base64.urlsafe_b64encode(os.urandom(32)).decode("ascii").rstrip("=")


def sanitize_for_share(data: dict, *, public_only: bool = False) -> dict:
    """清理不應出現在外部分享報告中的本機／他人／內部資訊。"""
    d = copy.deepcopy(data)
    d["nav"] = []
    d["ua_notice"] = None
    d["ops_status"] = None  # 本機排程健康狀態（含 log 檔名與失敗細節）不對外
    d["shared"] = True
    d["public_only"] = bool(public_only)

    # 只保留針對此份清單有意義、不洩漏他人清單與本機實作細節的說明
    notes = [
        "分點：關鍵分點以過去一年逐日進出估算，當日動作僅含進入當日前 15 大買賣超的分點",
    ]
    esb_names = [r["name"] for r in d.get("rows", []) if r.get("market") == "esb"]
    if esb_names:
        notes.append(f"興櫃（{'、'.join(esb_names)}）：公開市場無三大法人、融資融券與本益比資料")
    if public_only:
        d["ua_asof"] = None
        notes.append("資料範圍：本報告僅使用證交所、櫃買中心、公開資訊觀測站、集保與公開分點等 100% 公開資料")
    d["pending"] = notes

    # 移除本機擁有人私有筆記（private/thesis.json），避免個人歷史操作或主觀理由混入給他人看的客觀報告
    rv = d.get("review")
    if isinstance(rv, dict):
        for b in rv.get("buckets") or []:
            for it in b.get("items") or []:
                it.pop("thesis", None)
        for it in rv.get("matrix") or []:
            it.pop("thesis", None)

    # P0-1 外流防線：依允許白名單檢查 AI 辯論（無標記之歷史 ic_debate 視同 ua_private_data），超權者一律退回純公開數據初稿
    allowed_debate_tiers = set(PUBLIC_ONLY_TIERS) if public_only else {TIER_PUBLIC, TIER_UA_DATA}
    replaced_drafts: dict[str, dict] = {}
    for r in d.get("rows", []):
        db = r.get("debate")
        if isinstance(db, dict):
            db_tier = db.get("source_tier") or (TIER_UA_DATA if db.get("mode") == "ic_debate" else TIER_PUBLIC)
            if db_tier not in allowed_debate_tiers:
                draft = build_data_draft(r, public_only=True)
                r["debate"] = draft
                if r.get("code"):
                    replaced_drafts[str(r["code"])] = {
                        "code": r.get("code"),
                        "name": r.get("name", ""),
                        "weight": r.get("weight", 0.0),
                        **draft,
                    }

    if isinstance(d.get("debates"), list):
        clean_debates = []
        for item in d["debates"]:
            if not isinstance(item, dict):
                continue
            code_k = str(item.get("code") or "")
            if code_k in replaced_drafts:
                clean_debates.append(replaced_drafts[code_k])
                continue
            item_tier = item.get("source_tier") or (TIER_UA_DATA if item.get("mode") == "ic_debate" else TIER_PUBLIC)
            if item_tier in allowed_debate_tiers:
                clean_debates.append(item)
        d["debates"] = clean_debates

    if public_only:
        # 預設白名單防線：任何帶非 public_official source_tier 或私有鍵（含 card.ua / card.ua_market / card.ua_extras）一律遞迴剔除
        for r in d.get("rows", []):
            m = r.get("m") or {}
            for k in list(m.keys()):
                if k.startswith("ua_") or k.startswith("est_") or k in ("g27", "fpe26", "fpe27"):
                    m.pop(k, None)
            r["alerts"] = [a for a in r.get("alerts", []) if not str(a.get("rule", "")).startswith("ua_")]
        d["changes"] = [a for a in d.get("changes", []) if not str(a.get("rule", "")).startswith("ua_")]
        d["watch"] = [a for a in d.get("watch", []) if not str(a.get("rule", "")).startswith("ua_")]
        d = strip_non_public(d, allowed_tiers=PUBLIC_ONLY_TIERS, drop_private_keys=True)
        d["ua_notice"] = None
        d["ua_asof"] = None
        assert_no_private_leak(d, allowed_tiers=PUBLIC_ONLY_TIERS, context="sanitize_for_share(public_only=True)")
    else:
        # 非 public_only 分享頁仍嚴禁輸出優分析第三方 AI 生成摘要（ua_private_ai_summary）
        d = strip_non_public(d, allowed_tiers=(TIER_PUBLIC, TIER_UA_DATA), drop_private_keys=False)
        assert_no_private_leak(d, allowed_tiers=(TIER_PUBLIC, TIER_UA_DATA), context="sanitize_for_share(ai_summary_guard)")
    return d


def render_html(data: dict) -> str:
    """將資料 dict 塞入 dashboard.html 模板，回傳完整單檔 HTML。"""
    from .charts import load_lwc_vendor_js
    tpl = inject_os_ui((HERE / "dashboard.html").read_text(encoding="utf-8"))
    tpl = tpl.replace("/*__VENDOR_LWC__*/", load_lwc_vendor_js().replace("</script>", "<\\/script>"))
    tpl = tpl.replace(ops_status.SCRIPT_PLACEHOLDER, "")  # 對外頁面不引用本機的 ops_status.js
    payload = json.dumps(data, ensure_ascii=False).replace("<", "\\u003c").replace("</", "<\\/")
    return tpl.replace("/*__DATA__*/null", payload)


def sanitize_research_for_share(
    payload: dict,
    *,
    include_ledger: bool = False,
    store: Store | None = None,
) -> dict:
    """清理 5.0 全市場研究工作檯外部分享載荷：移除本機連結與分享者私有筆記，保留 100% 公開研究功能。"""
    from .charts import _build_kline_chip_chart, _build_river

    d = copy.deepcopy(payload)
    d["shared"] = True
    d["public_only"] = True
    d["optional_links"] = {
        "has_holdings": False,
        "holdings_href": None,
        "has_regime": False,
        "regime_href": None,
        "has_crash": False,
        "crash_href": None,
    }
    if not include_ledger:
        d["ledger"] = {
            "ok": True,
            "audited_at": d.get("generated_at"),
            "total": 0,
            "falsified_count": 0,
            "strengthened_count": 0,
            "entries": [],
            "disclaimer": d.get("disclaimer", ""),
        }
        if isinstance(d.get("ic_scorecard"), dict):
            d["ic_scorecard"]["ledger_scorecard"] = {
                "total_entries": 0, "scored_entries": 0, "direction_hit_rate_pct": None,
                "mean_signed_excess_pct": None, "falsified_count": 0,
                "status": "公開分享模式不顯示個人論點帳本統計",
            }

    # F-01 持股側通道根除防線：將 chart_packs 全面切換為純 market_quotes＋crash_adj 公開序列，絕不殘留 prices 痕跡
    cp = d.get("chart_packs")
    if isinstance(cp, dict):
        clean_packs: dict[str, dict] = {}
        for code_k, pack in cp.items():
            if not isinstance(pack, dict):
                continue
            if "_public_kline_chip" in pack:
                pack["kline_chip"] = pack.pop("_public_kline_chip")
            elif store is not None:
                pack["kline_chip"] = _build_kline_chip_chart(store, str(code_k), days=120, public_only=True)
            if "_public_river" in pack:
                pack["river"] = pack.pop("_public_river")
            elif store is not None:
                pack["river"] = _build_river(store, str(code_k), max_points=100, public_only=True)
            # 四問簡報同樣換成純公開序列版（不讀個人持股日 K）
            if "_public_brief" in pack:
                pack["brief"] = pack.pop("_public_brief")
            elif store is not None:
                pack["brief"] = build_stock_brief(store, str(code_k), public_only=True, name=str(pack.get("name") or code_k))
            else:
                pack.pop("brief", None)

            kc = pack.get("kline_chip")
            if isinstance(kc, dict):
                if kc.get("ready"):
                    kc["ohlc_source"] = "market_quotes_close_only"
                    for b in kc.get("bars") or []:
                        if isinstance(b, dict) and b.get("close") is not None:
                            cf = b["close"]
                            b["open"] = cf
                            b["high"] = cf
                            b["low"] = cf
                    pv = kc.get("provenance")
                    if isinstance(pv, dict):
                        pv["ohlc_source"] = "market_quotes_close_only"
                        pv["source_tables"] = ["market_quotes", "crash_adj", "insti"]
                elif "provenance" in kc and isinstance(kc["provenance"], dict):
                    kc["provenance"]["ohlc_source"] = "market_quotes_close_only"
                    kc["provenance"]["source_tables"] = [
                        t for t in (kc["provenance"].get("source_tables") or []) if t != "prices"
                    ]

            # 必須在 kline_chip 壓平收盤價之後處理 kline_layers，避免 store=None 備援分支殘留私有 OHLC 數值
            if "_public_kline_layers" in pack:
                pack["kline_layers"] = pack.pop("_public_kline_layers")
            elif store is not None:
                from .phase2_views import build_kline_layers
                kc_pub = pack.get("kline_chip") or {}
                pack["kline_layers"] = build_kline_layers(
                    store, str(code_k), kc_pub.get("bars") or [], kc_pub.get("ma20") or [],
                    kc_pub.get("ma60") or [], kc_pub.get("ma240") or [],
                    ohlc_source="market_quotes_close_only", public_only=True,
                )
            elif "kline_layers" in pack:
                from .phase2_views import sanitize_kline_layers_close_only
                kc_pub = pack.get("kline_chip") or {}
                pack["kline_layers"] = sanitize_kline_layers_close_only(
                    pack.get("kline_layers"),
                    kc_pub.get("bars") or [],
                    kc_pub.get("ma20") or [],
                    kc_pub.get("ma60") or [],
                    kc_pub.get("ma240") or [],
                )

            rv = pack.get("river")
            if isinstance(rv, dict) and isinstance(rv.get("provenance"), dict):
                rv["provenance"]["source_tables"] = [
                    t for t in (rv["provenance"].get("source_tables") or []) if t != "prices"
                ]

            if any(
                isinstance(pack.get(sec), dict) and pack[sec].get("ready")
                for sec in ("kline_chip", "river", "revenue", "margins")
            ):
                clean_packs[code_k] = pack
        d["chart_packs"] = clean_packs

    fr = d.get("freshness")
    if isinstance(fr, dict):
        pub_dp = fr.pop("_public_daily_price", None)
        if isinstance(pub_dp, dict) and isinstance(fr.get("items"), list):
            fr["items"] = [pub_dp if (isinstance(it, dict) and it.get("key") == "daily_price") else it for it in fr["items"]]
            if pub_dp.get("date"):
                fr["ref_date"] = pub_dp["date"]
            st_order = {"pass": 0, "warn": 1, "block": 2}
            pub_sts = [it.get("status", "pass") for it in fr["items"] if isinstance(it, dict) and it.get("source_tier") == TIER_PUBLIC]
            if pub_sts:
                fr["status"] = max(pub_sts, key=lambda s: st_order.get(s, 0))

    # 5.0/6.0 公開研究工作檯分享強制白名單僅放行 public_official，絕不外洩任何優分析整表、共識軌跡或個人覆盤
    d.pop("consensus_radar", None)
    d = strip_non_public(d, allowed_tiers=PUBLIC_ONLY_TIERS, drop_private_keys=True)
    # 剔除私有表後重算 data_health 彙總計數，避免數字透露曾移除優分析表
    dh = d.get("data_health")
    if isinstance(dh, dict) and isinstance(dh.get("tables"), list):
        tbls = dh["tables"]
        fcks = [x for x in (dh.get("failed_checks") or []) if isinstance(x, dict)]
        dh["total_tables"] = len(tbls)
        dh["passed_tables"] = sum(1 for t in tbls if isinstance(t, dict) and t.get("status") == "pass")
        dh["failed_count"] = len(fcks)
        st_order = {"pass": 0, "warn": 1, "block": 2}
        dh["status"] = max((t.get("status", "pass") for t in tbls if isinstance(t, dict)), key=lambda s: st_order.get(s, 0), default="pass")
    assert_no_private_leak(d, allowed_tiers=PUBLIC_ONLY_TIERS, context="sanitize_research_for_share")
    for code_k, pack in (d.get("chart_packs") or {}).items():
        kc = (pack or {}).get("kline_chip") or {}
        kl = (pack or {}).get("kline_layers") or {}
        rv = (pack or {}).get("river") or {}
        if kc.get("ohlc_source") == "prices_ohlc":
            raise ValueError(f"sanitize_research_for_share 偵測到 {code_k} 殘留 prices_ohlc 持股側通道")
        for sec_name, sec in (("kline_chip", kc), ("kline_layers", kl), ("river", rv)):
            stbls = ((sec.get("provenance") or {}).get("source_tables")) or []
            if "prices" in stbls:
                raise ValueError(f"sanitize_research_for_share 偵測到 {code_k}.{sec_name} 殘留 prices 來源表")
        if kl.get("ready"):
            kl_al = kl.get("active_levels") or {}
            kl_pv = kl.get("provenance") or {}
            if kl_pv.get("ohlc_mode") == "ohlc" or kl_al.get("atr_basis") == "true_range_14d" or (kl_al.get("gaps") or []):
                raise ValueError(f"sanitize_research_for_share 偵測到 {code_k}.kline_layers 殘留私有 OHLC 雙圖層資訊")
    return d


def render_research_html(payload: dict) -> str:
    """將清理後之 5.0 研究工作檯載荷塞入 research_workbench.html 模板，回傳完整單檔 HTML。"""
    from .charts import (
        load_echarts_vendor_js,
        load_klinecharts_vendor_js,
        load_lwc_vendor_js,
    )
    tpl = inject_os_ui((HERE / "research_workbench.html").read_text(encoding="utf-8"))
    blob = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c").replace("</", "<\\/")
    echarts_js = load_echarts_vendor_js().replace("</script>", "<\\/script>")
    lwc_js = load_lwc_vendor_js().replace("</script>", "<\\/script>")
    klc_js = load_klinecharts_vendor_js().replace("</script>", "<\\/script>")
    return (
        tpl.replace("/*__ECHARTS_VENDOR__*/", echarts_js)
        .replace("/*__LWC_VENDOR__*/", lwc_js)
        .replace("/*__KLINECHARTS_VENDOR__*/", klc_js)
        .replace("/*__WORKBENCH_DATA__*/null", blob)
    )


def encrypt_payload(plaintext: bytes, password: str, *, iterations: int = PBKDF2_ITERATIONS) -> dict:
    """以 PBKDF2-HMAC-SHA256 + AES-256-GCM 加密位元組，回傳可給 Web Crypto 解密的字典。"""
    salt = os.urandom(16)
    iv = os.urandom(12)
    kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=iterations)
    key = kdf.derive(password.encode("utf-8"))
    ct = AESGCM(key).encrypt(iv, plaintext, None)
    return {
        "v": 1,
        "alg": "AES-256-GCM",
        "kdf": "PBKDF2-SHA256",
        "iter": iterations,
        "salt": base64.b64encode(salt).decode("ascii"),
        "iv": base64.b64encode(iv).decode("ascii"),
        "ct": base64.b64encode(ct).decode("ascii"),
    }


def decrypt_payload(blob: dict, password: str) -> bytes:
    """反向解密 encrypt_payload 產出（供離線驗證測試）。"""
    salt = base64.b64decode(blob["salt"])
    iv = base64.b64decode(blob["iv"])
    ct = base64.b64decode(blob["ct"])
    kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=int(blob["iter"]))
    key = kdf.derive(password.encode("utf-8"))
    return AESGCM(key).decrypt(iv, ct, None)


def _decode_b64url(s: str) -> bytes:
    pad = "=" * ((4 - len(s) % 4) % 4)
    return base64.urlsafe_b64decode(s + pad)


def encrypt_link_payload(plaintext: bytes, link_key: str) -> dict:
    """以 256-bit 隨機金鑰直接 AES-256-GCM 加密（供免輸密碼的 # 專屬連結秒開）。"""
    raw_key = _decode_b64url(link_key)
    iv = os.urandom(12)
    ct = AESGCM(raw_key).encrypt(iv, plaintext, None)
    return {
        "v": 2,
        "alg": "AES-256-GCM",
        "iv": base64.b64encode(iv).decode("ascii"),
        "ct": base64.b64encode(ct).decode("ascii"),
    }


def decrypt_link_payload(blob: dict, link_key: str) -> bytes:
    """反向解密 encrypt_link_payload 產出（供離線驗證測試）。"""
    raw_key = _decode_b64url(link_key)
    iv = base64.b64decode(blob["iv"])
    ct = base64.b64decode(blob["ct"])
    return AESGCM(raw_key).decrypt(iv, ct, None)


_LINK_UNLOCK_TEMPLATE = """<!doctype html>
<html lang="zh-Hant-TW">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow, noarchive">
<link rel="icon" href="data:,">
<title>載入中</title>
<style>
:root{--bg:#f6f6f4;--text:#686d75;--sans:"Noto Sans TC","Microsoft JhengHei UI","PingFang TC",system-ui,sans-serif}
@media (prefers-color-scheme:dark){:root{--bg:#141517;--text:#8e949d}}
body.unlock-shell{margin:0;min-height:100dvh;display:grid;place-items:center;padding:24px;background:var(--bg);color:var(--text);font:14px/1.6 var(--sans);text-align:center;overscroll-behavior:contain}
</style>
</head>
<body class="unlock-shell">
<p id="msg">載入中…</p>
<script>
(() => {
'use strict';
const BLOB = /*__BLOB__*/null;
const STORE_KEY = 'ua_share_lk_' + (location.pathname || 'default');
const b64 = s => Uint8Array.from(atob(s), c => c.charCodeAt(0));
const b64u = s => {
  const p = s.replace(/-/g, '+').replace(/_/g, '/');
  return b64(p + '='.repeat((4 - p.length % 4) % 4));
};
async function unlock() {
  const raw = (location.hash || '').replace(/^#/, '').trim();
  const k = raw || (() => { try { return localStorage.getItem(STORE_KEY) || ''; } catch (e) { return ''; } })();
  if (!k) {
    document.getElementById('msg').textContent = '請使用完整專屬連結開啟。';
    return;
  }
  if (!window.crypto || !window.crypto.subtle) {
    document.getElementById('msg').textContent = '請透過 HTTPS 網址開啟（不支援直接開本機檔案）。';
    return;
  }
  try {
    const key = await crypto.subtle.importKey('raw', b64u(k), {name: 'AES-GCM'}, false, ['decrypt']);
    const buf = await crypto.subtle.decrypt({name: 'AES-GCM', iv: b64(BLOB.iv)}, key, b64(BLOB.ct));
    const html = new TextDecoder('utf-8').decode(buf);
    try { localStorage.setItem(STORE_KEY, k); } catch (e) {}
    if (document.readyState === 'loading') {
      await new Promise(r => document.addEventListener('DOMContentLoaded', r, {once: true}));
    }
    document.open();
    document.write(html);
    document.close();
  } catch (e) {
    try { localStorage.removeItem(STORE_KEY); } catch (_) {}
    document.getElementById('msg').textContent = '連結無效或已更新，請向分享者取得最新連結。';
  }
}
window.addEventListener('hashchange', unlock);
unlock();
})();
</script>
</body>
</html>
"""


def encrypt_link_html(plain_html: str, link_key: str) -> str:
    """將完整互動 HTML 以隨機金鑰加密，回傳支援 # 專屬連結免密碼秒開的單頁 HTML。"""
    blob = encrypt_link_payload(plain_html.encode("utf-8"), link_key)
    blob_json = json.dumps(blob, ensure_ascii=True).replace("</", "<\\/")
    return _LINK_UNLOCK_TEMPLATE.replace("/*__BLOB__*/null", blob_json)


_UNLOCK_TEMPLATE = """<!doctype html>
<html lang="zh-Hant-TW">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow, noarchive">
<link rel="icon" href="data:,">
<title>__PAGE_TITLE__</title>
<style>
:root{--bg:#f6f6f4;--surface:#ffffff;--line:rgba(28,30,33,.14);--text:#1c1e21;--muted:#686d75;--accent:#22477a;--err:#b8382a;--sans:"Noto Sans TC","Microsoft JhengHei UI","PingFang TC",system-ui,sans-serif}
@media (prefers-color-scheme:dark){:root{--bg:#141517;--surface:#1b1c1f;--line:rgba(230,232,235,.15);--text:#e7e8ea;--muted:#8e949d;--accent:#8fb0dc;--err:#e06a5a}}
*{box-sizing:border-box}
body.unlock-shell{margin:0;min-height:100dvh;display:grid;place-items:center;padding:20px;background:var(--bg);color:var(--text);font:15px/1.5 var(--sans);overscroll-behavior:contain}
.box{width:min(380px,100%);background:var(--surface);border:1px solid var(--line);border-radius:14px;padding:28px 24px;box-shadow:0 4px 20px rgba(0,0,0,.04)}
h1{font-size:18px;font-weight:600;margin:0 0 6px}
p.sub{margin:0 0 18px;font-size:13px;color:var(--muted)}
label{display:block;font-size:13px;margin-bottom:6px;color:var(--muted)}
input[type=password],input[type=text]{width:100%;height:44px;border:1px solid var(--line);border-radius:9px;padding:0 12px;background:var(--bg);color:var(--text);font:16px var(--sans)}
input:focus{outline:2px solid var(--accent);outline-offset:1px}
.row{display:flex;align-items:center;justify-content:space-between;margin:12px 0 16px;font-size:13px;color:var(--muted)}
.row label{display:flex;align-items:center;gap:6px;margin:0;cursor:pointer;color:var(--muted);min-height:44px}
.toggle{background:none;border:0;color:var(--accent);font:14px var(--sans);cursor:pointer;padding:0 8px;min-height:44px}
button.primary{width:100%;height:44px;border:0;border-radius:9px;background:var(--accent);color:#fff;font:500 16px var(--sans);cursor:pointer}
button.primary:disabled{opacity:.6;cursor:wait}
.msg{margin:12px 0 0;font-size:13px;min-height:20px;color:var(--muted)}
.msg.err{color:var(--err)}
</style>
</head>
<body class="unlock-shell">
<main class="box">
  <h1>存取驗證</h1>
  <p class="sub">此報告已於瀏覽器端加密保護，請輸入專屬密碼開啟。</p>
  <form id="f" autocomplete="off">
    <label for="pw">密碼</label>
    <input id="pw" type="password" placeholder="請輸入密碼" autocomplete="current-password" autofocus required>
    <div class="row">
      <label><input id="rem" type="checkbox" checked>在此裝置記住密碼</label>
      <button type="button" class="toggle" id="vis">顯示</button>
    </div>
    <button type="submit" class="primary" id="btn">解密開啟</button>
    <div class="msg" id="msg" role="status" aria-live="polite"></div>
  </form>
</main>
<script>
(() => {
'use strict';
const BLOB = /*__BLOB__*/null;
const STORE_KEY = 'ua_share_pw_' + (location.pathname || 'default');
const $ = s => document.querySelector(s);
const b64 = s => Uint8Array.from(atob(s), c => c.charCodeAt(0));

async function decrypt(pw) {
  if (!window.crypto || !window.crypto.subtle) {
    throw new Error('NO_WEBCRYPTO');
  }
  const enc = new TextEncoder();
  const baseKey = await crypto.subtle.importKey('raw', enc.encode(pw), 'PBKDF2', false, ['deriveKey']);
  const key = await crypto.subtle.deriveKey(
    {name: 'PBKDF2', salt: b64(BLOB.salt), iterations: BLOB.iter, hash: 'SHA-256'},
    baseKey,
    {name: 'AES-GCM', length: 256},
    false,
    ['decrypt']
  );
  const buf = await crypto.subtle.decrypt({name: 'AES-GCM', iv: b64(BLOB.iv)}, key, b64(BLOB.ct));
  return new TextDecoder('utf-8').decode(buf);
}

function setMsg(text, isErr) {
  const el = $('#msg');
  el.textContent = text;
  el.className = 'msg' + (isErr ? ' err' : '');
}

async function openWith(pw, save) {
  const btn = $('#btn');
  btn.disabled = true;
  setMsg('解密中，請稍候…', false);
  try {
    const html = await decrypt(pw.trim());
    try {
      if (save) localStorage.setItem(STORE_KEY, pw.trim());
      else localStorage.removeItem(STORE_KEY);
    } catch (e) {}
    if (document.readyState === 'loading') {
      await new Promise(r => document.addEventListener('DOMContentLoaded', r, {once: true}));
    }
    document.open();
    document.write(html);
    document.close();
  } catch (e) {
    btn.disabled = false;
    if (e && e.message === 'NO_WEBCRYPTO') {
      setMsg('此環境不支援瀏覽器加密（請透過 HTTPS 網址開啟，不要直接開本機檔案）。', true);
    } else {
      try { localStorage.removeItem(STORE_KEY); } catch (_) {}
      setMsg('密碼錯誤或已更新，請重新輸入。', true);
      $('#pw').focus();
      $('#pw').select();
    }
  }
}

$('#vis').onclick = () => {
  const inp = $('#pw');
  const show = inp.type === 'password';
  inp.type = show ? 'text' : 'password';
  $('#vis').textContent = show ? '隱藏' : '顯示';
};

$('#f').onsubmit = e => {
  e.preventDefault();
  const pw = $('#pw').value;
  if (!pw.trim()) return;
  openWith(pw, $('#rem').checked);
};

try {
  const saved = localStorage.getItem(STORE_KEY);
  if (saved) openWith(saved, true);
} catch (e) {}
})();
</script>
</body>
</html>
"""


def _safe_child_path(base: Path, name: str, *, kind: str = "path") -> Path:
    s = str(name or "").strip()
    if not s or "/" in s or "\\" in s or "\x00" in s or s in (".", "..") or ".." in s:
        raise ValueError(f"不合法的匯出路徑名稱（{kind}）：{name!r}")
    base_res = base.resolve()
    target = (base_res / s).resolve()
    if not target.is_relative_to(base_res):
        raise ValueError(f"路徑超出目標目錄範圍（{kind}）：{name!r}")
    return target


def encrypt_html(plain_html: str, password: str, *, page_title: str = "存取驗證",
                 iterations: int = PBKDF2_ITERATIONS) -> str:
    """將完整互動 HTML 加密並封裝成前端自動解密的單頁 HTML。"""
    blob = encrypt_payload(plain_html.encode("utf-8"), password, iterations=iterations)
    blob_json = json.dumps(blob, ensure_ascii=True).replace("</", "<\\/")
    safe_title = _html.escape(str(page_title or ""), quote=True)
    return (_UNLOCK_TEMPLATE
            .replace("/*__BLOB__*/null", blob_json)
            .replace("__PAGE_TITLE__", safe_title))


_ROOT_INDEX_HTML = """<!doctype html>
<html lang="zh-Hant-TW">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow, noarchive">
<title>Private</title>
<style>body{margin:0;min-height:100dvh;display:grid;place-items:center;font:14px system-ui,sans-serif;color:#777;background:#f6f6f4}</style>
</head>
<body><p>請透過專屬連結開啟。</p></body>
</html>
"""


def load_or_init_config(config_path: Path = CONFIG_PATH, portfolio_names: list[str] | None = None,
                        *, repo: str | None = None, enable_auto: bool = False,
                        auth: str | None = None, with_research: bool = False,
                        enable_new: bool = False) -> dict:
    """讀取或初始化本機 private/share_config.json（自動為新清單與研究工作檯補隨機 slug 與金鑰）。
    安全預設（Fail-Closed）：新出現在 portfolios/ 的未登記組合預設 enabled=False 且 public_only=True，
    防止私下代看組合或優分析個人訂閱資料未經顯式核准即隨排程外發。
    """
    if config_path.exists():
        cfg = json.loads(config_path.read_text(encoding="utf-8"))
    else:
        cfg = {
            "repo": repo or "",
            "branch": "main",
            "base_url": "",
            "auto_publish": False,
            "portfolios": {},
        }
    changed = not config_path.exists()
    if repo and (cfg.get("repo") != repo or not cfg.get("base_url")):
        cfg["repo"] = repo
        if "/" in repo:
            owner, name = repo.split("/", 1)
            cfg["base_url"] = f"https://{owner}.github.io/{name}"
        changed = True
    if enable_auto and not cfg.get("auto_publish"):
        cfg["auto_publish"] = True
        changed = True

    names = portfolio_names if portfolio_names is not None else [n for n, _ in other_portfolios()]
    ports = cfg.setdefault("portfolios", {})
    for n in names:
        if n not in ports:
            ports[n] = {
                "slug": generate_slug(),
                "auth": auth or "link",
                "link_key": generate_link_key(),
                "password": generate_password(),
                "public_only": True,
                "enabled": bool(enable_new),
            }
            if not enable_new:
                print(
                    f"[share] 偵測到新組合「{n}」，已依安全預設登記為 enabled=False / public_only=True（不對外發佈）；"
                    "若確認要公開分享請以 --init --enable-new 或編輯 share_config.json 啟用。",
                    file=sys.stderr,
                )
            changed = True
        else:
            p = ports[n]
            if auth and p.get("auth") != auth:
                p["auth"] = auth
                changed = True
            if not p.get("auth"):
                p["auth"] = "password"
                changed = True
            if not p.get("link_key"):
                p["link_key"] = generate_link_key()
                changed = True

    # 5.0 免持股全市場研究工作檯（research.html）加密分享區段
    if with_research or isinstance(cfg.get("research"), dict):
        r = cfg.get("research")
        if not isinstance(r, dict):
            cfg["research"] = {
                "slug": generate_slug(),
                "auth": auth or "link",
                "link_key": generate_link_key(),
                "password": generate_password(),
                "include_ledger": False,
                "enabled": True,
            }
            changed = True
        else:
            if not r.get("slug"):
                r["slug"] = generate_slug()
                changed = True
            if with_research and auth and r.get("auth") != auth:
                r["auth"] = auth
                changed = True
            if not r.get("auth"):
                r["auth"] = "link"
                changed = True
            if not r.get("link_key"):
                r["link_key"] = generate_link_key()
                changed = True
            if not r.get("password"):
                r["password"] = generate_password()
                changed = True
            if "include_ledger" not in r:
                r["include_ledger"] = False
                changed = True
            if with_research and not r.get("enabled", True):
                r["enabled"] = True
                changed = True
            elif "enabled" not in r:
                r["enabled"] = True
                changed = True

    if changed:
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            lock_share_config_acl(config_path)
        except Exception as e:
            print(f"[share] 警告：設定 share_config.json 受保護權限失敗（{e}）", file=sys.stderr)
    return cfg


def build_share_data(name: str, holdings, store: Store, *, ua_dir: Path = UA_DIR,
                     public_only: bool = False, out_tmp: Path | None = None) -> dict:
    """為單一朋友清單建立並清理分享資料（不污染本機 dashboard，統一走 build(..., with_cards=True)）。"""
    tmp = out_tmp or (SHARE_DIR / "_tmp" / name)
    empty_ua = SHARE_DIR / "_empty_ua"
    if public_only:
        empty_ua.mkdir(parents=True, exist_ok=True)
    raw = build(store=store, out=tmp, ua_dir=(empty_ua if public_only else ua_dir),
                holdings=holdings, title=f"{name} 持股健檢", nav=[], with_cards=True)
    return sanitize_for_share(raw, public_only=public_only)


def render_guide_html() -> str:
    """朋友版使用說明頁（靜態、不含任何持股或個人資料；匯出時用各頁同一把金鑰加密）。"""
    return inject_os_ui((HERE / "friend_guide.html").read_text(encoding="utf-8"))


def _write_guide(slug_dir: Path, auth_mode: str, info: dict, *, cfg: dict, context: str) -> Path:
    """在 <slug>/guide/ 寫入使用說明；連結模式沿用同一把 # 金鑰，密碼模式沿用同一組密碼。"""
    plain = render_guide_html()
    if auth_mode == "link":
        enc = encrypt_link_html(plain, info["link_key"])
    else:
        enc = encrypt_html(plain, info["password"], page_title="使用說明驗證")
    assert_no_secret_leak(enc, cfg=cfg, context=f"{context}:guide")
    gdir = slug_dir / "guide"
    gdir.mkdir(parents=True, exist_ok=True)
    path = gdir / "index.html"
    path.write_text(enc, encoding="utf-8")
    return path


def export_all(config_path: Path = CONFIG_PATH, *, only: str | None = None,
               force_public_only: bool = False, site_dir: Path = SITE_DIR,
               files_dir: Path = FILES_DIR, store: Store | None = None,
               with_research: bool = False, research_only: bool = False) -> list[dict]:
    """匯出加密靜態站（site_dir）與乾淨單檔（files_dir），支援朋友持股頁與 5.0 研究工作檯。絕不印出密碼。"""
    others = dict(other_portfolios())
    cfg = load_or_init_config(
        config_path, list(others.keys()), with_research=(with_research or research_only)
    )
    store = store or Store()
    today_str = dt.date.today().isoformat()

    site_dir.mkdir(parents=True, exist_ok=True)
    files_dir.mkdir(parents=True, exist_ok=True)
    (site_dir / "index.html").write_text(_ROOT_INDEX_HTML, encoding="utf-8")
    (site_dir / "robots.txt").write_text("User-agent: *\nDisallow: /\n", encoding="utf-8")
    (site_dir / ".nojekyll").write_text("", encoding="utf-8")

    # 清除已停用或不在清單中的舊 slug 目錄（保留啟用中的朋友組合與 5.0 研究工作檯 slug）
    active_slugs = {
        info["slug"] for name, info in cfg.get("portfolios", {}).items()
        if info.get("enabled", True) and name in others
    }
    r_info = cfg.get("research")
    research_enabled = isinstance(r_info, dict) and r_info.get("enabled", True) and bool(r_info.get("slug"))
    if research_enabled:
        active_slugs.add(r_info["slug"])

    for child in site_dir.iterdir():
        if child.is_dir() and child.name not in active_slugs:
            shutil.rmtree(child)

    results = []
    base_url = (cfg.get("base_url") or "").rstrip("/")
    if not research_only:
        for name, info in cfg.get("portfolios", {}).items():
            if only and name != only:
                continue
            if not info.get("enabled", True) or name not in others:
                continue
            pub_only = bool(force_public_only or info.get("public_only"))
            data = build_share_data(name, others[name], store, public_only=pub_only)
            plain_html = render_html(data)
            assert_no_secret_leak(plain_html, cfg=cfg, context=f"portfolio:{name}:plain")

            # 乾淨單檔（供偶爾私下直接傳檔）
            plain_path = _safe_child_path(files_dir, f"{name}-{today_str}.html", kind="portfolio_file")
            plain_path.write_text(plain_html, encoding="utf-8")

            # 加密網頁（依 auth 模式：link=免密碼 # 專屬連結秒開；password=密碼輸入頁）
            auth_mode = info.get("auth") or "password"
            if auth_mode == "link":
                enc_html = encrypt_link_html(plain_html, info["link_key"])
            else:
                enc_html = encrypt_html(plain_html, info["password"])
            assert_no_secret_leak(enc_html, cfg=cfg, context=f"portfolio:{name}:encrypted")
            slug_dir = _safe_child_path(site_dir, info["slug"], kind="portfolio_slug")
            slug_dir.mkdir(parents=True, exist_ok=True)
            enc_path = slug_dir / "index.html"
            enc_path.write_text(enc_html, encoding="utf-8")
            guide_path = _write_guide(slug_dir, auth_mode, info, cfg=cfg, context=f"portfolio:{name}")

            base_link = f"{base_url}/{info['slug']}/" if base_url else f"/{info['slug']}/"
            url = f"{base_link}#{info['link_key']}" if auth_mode == "link" else base_link
            results.append({
                "name": name,
                "kind": "portfolio",
                "slug": info["slug"],
                "auth": auth_mode,
                "url": url,
                "public_only": pub_only,
                "plain_file": str(plain_path),
                "encrypted_file": str(enc_path),
                "encrypted_kb": round(enc_path.stat().st_size / 1024, 1),
                "guide_file": str(guide_path),
            })

    # 匯出 5.0 免持股全市場研究工作檯（research.html）；多頁匯出時研究區段異常不阻斷朋友持股頁發佈
    want_research = research_only or (not only) or (only == "research" and "research" not in others)
    if research_enabled and want_research:
        try:
            raw_res = build_research_payload(store, public_only=True)
            clean_res = sanitize_research_for_share(
                raw_res, include_ledger=bool(r_info.get("include_ledger", False)), store=store
            )
            r_plain_html = render_research_html(clean_res)
            assert_no_secret_leak(r_plain_html, cfg=cfg, context="research:plain")
            r_plain_path = files_dir / f"research-{today_str}.html"
            r_plain_path.write_text(r_plain_html, encoding="utf-8")

            r_auth = r_info.get("auth") or "link"
            if r_auth == "link":
                r_enc_html = encrypt_link_html(r_plain_html, r_info["link_key"])
            else:
                r_enc_html = encrypt_html(r_plain_html, r_info["password"], page_title="UAnalyze 5.0 研究工作檯驗證")
            assert_no_secret_leak(r_enc_html, cfg=cfg, context="research:encrypted")
            r_slug_dir = _safe_child_path(site_dir, r_info["slug"], kind="research_slug")
            r_slug_dir.mkdir(parents=True, exist_ok=True)
            r_enc_path = r_slug_dir / "index.html"
            r_enc_path.write_text(r_enc_html, encoding="utf-8")
            r_guide_path = _write_guide(r_slug_dir, r_auth, r_info, cfg=cfg, context="research")

            r_base = f"{base_url}/{r_info['slug']}/" if base_url else f"/{r_info['slug']}/"
            r_url = f"{r_base}#{r_info['link_key']}" if r_auth == "link" else r_base
            results.append({
                "name": "research",
                "kind": "research",
                "slug": r_info["slug"],
                "auth": r_auth,
                "url": r_url,
                "public_only": True,
                "plain_file": str(r_plain_path),
                "encrypted_file": str(r_enc_path),
                "encrypted_kb": round(r_enc_path.stat().st_size / 1024, 1),
                "guide_file": str(r_guide_path),
            })
        except Exception as e:
            if research_only or only == "research":
                raise
            # 朋友持股頁照常發佈，但這次失敗要留在結果裡：線上的研究頁仍是上一版，不能當成已更新（F-04）
            print(f"[share] 5.0 研究工作檯匯出失敗（朋友持股頁照常發佈，研究頁維持上一版）：{e}", file=sys.stderr)
            results.append({"name": "research", "kind": "research", "error": str(e)})

    return results


EXIT_STALE_NO_PUBLISH = 4  # --publish-if-auto：新鮮度沒通過，沒有發佈
EXIT_PARTIAL_PUBLISH = 5  # 朋友持股頁已發佈，但研究工作檯匯出失敗（線上研究頁仍是上一版）


def freshness_gate(store: Store | None = None) -> dict:
    """自動發佈的前置條件：日更表新鮮度不得為 block（任一張日更表落後 >= 2 個交易日）。

    落後 1 個交易日（18:30 時融資融券、借券還沒公布）屬 warn，照常發佈並在 reason 帶出各表日期。
    檢查本身出錯也視為沒通過（寧可少發一次，不發一份查不出新鮮度的頁面）。
    """
    from .data_integrity import check_table_freshness

    try:
        fr = check_table_freshness(store or Store())
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "status": "error", "reason": f"新鮮度檢查失敗：{e}", "freshness": None}
    kd = fr.get("key_dates") or {}
    dates = "、".join(f"{k} {v or '無資料'}" for k, v in kd.items())
    if fr.get("status") == "block":
        bad = [f"{e['table']}（{e['detail']}）" for e in fr.get("tables", []) if e.get("status") == "block"]
        return {"ok": False, "status": "block", "reason": "；".join(bad) or "日更表斷檔", "freshness": fr}
    return {"ok": True, "status": fr.get("status"), "reason": f"基準日 {fr.get('ref_date')}；{dates}", "freshness": fr}


GIT_TIMEOUT_SECONDS = 180


def _run(cmd: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess:
    """跑 git 指令。背景排程沒有人可以按視窗，所以關掉所有互動式帳密詢問並設逾時（審查 F-08）：
    憑證失效時會直接失敗、由 run_daily 推異常，而不是卡住整個排程。"""
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GCM_INTERACTIVE"] = "never"
    return subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, text=True, encoding="utf-8",
                          timeout=GIT_TIMEOUT_SECONDS, env=env)


def publish_site(config_path: Path = CONFIG_PATH, *, force_public_only: bool = False,
                 with_research: bool = False) -> list[dict]:
    """匯出並推送加密靜態站到設定的 GitHub Pages repo（只推密文，不用 force push）。"""
    cfg = load_or_init_config(config_path, with_research=with_research)
    repo = (cfg.get("repo") or "").strip()
    if not repo:
        raise RuntimeError(f"尚未在 {config_path} 設定 repo（例如 b40609/ua-reports）")
    branch = cfg.get("branch") or "main"

    results = export_all(config_path, force_public_only=force_public_only, with_research=with_research)

    if not (REPO_CACHE_DIR / ".git").exists():
        REPO_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        _run(["gh", "repo", "clone", repo, str(REPO_CACHE_DIR)])
        _run(["git", "checkout", "-B", branch], cwd=REPO_CACHE_DIR)
    else:
        _run(["git", "fetch", "origin"], cwd=REPO_CACHE_DIR)
        heads = _run(["git", "branch", "-r"], cwd=REPO_CACHE_DIR).stdout
        if f"origin/{branch}" in heads:
            _run(["git", "checkout", "-B", branch, f"origin/{branch}"], cwd=REPO_CACHE_DIR)
        else:
            _run(["git", "checkout", "-B", branch], cwd=REPO_CACHE_DIR)

    # 繼承主 repo 的個人 git 身分，避免套到公司全域設定
    main_repo = PRIVATE.parent
    for key in ("user.name", "user.email"):
        r = subprocess.run(["git", "config", "--local", key], cwd=main_repo, capture_output=True, text=True, encoding="utf-8")
        if r.returncode == 0 and r.stdout.strip():
            _run(["git", "config", "--local", key, r.stdout.strip()], cwd=REPO_CACHE_DIR)

    # 同步檔案（保留 .git）
    for item in REPO_CACHE_DIR.iterdir():
        if item.name == ".git":
            continue
        if item.is_dir():
            shutil.rmtree(item)
        else:
            item.unlink()
    for item in SITE_DIR.iterdir():
        dst = REPO_CACHE_DIR / item.name
        if item.is_dir():
            shutil.copytree(item, dst)
        else:
            shutil.copy2(item, dst)

    _run(["git", "add", "-A"], cwd=REPO_CACHE_DIR)
    st = _run(["git", "status", "--porcelain"], cwd=REPO_CACHE_DIR)
    if st.stdout.strip():
        ts = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
        _run(["git", "commit", "-m", f"chore: update encrypted reports ({ts})"], cwd=REPO_CACHE_DIR)
        _run(["git", "push", "origin", branch], cwd=REPO_CACHE_DIR)
    return results


def main(argv=None):
    ap = argparse.ArgumentParser(description="匯出與發佈密碼保護互動報告")
    ap.add_argument("--init", action="store_true", help="初始化或補齊 private/share_config.json")
    ap.add_argument("--repo", help="指定 GitHub Pages repo（如 b40609/r-brief）")
    ap.add_argument("--auth", choices=("link", "password"), help="存取方式：link（免密碼專屬連結）或 password（密碼輸入）")
    ap.add_argument("--enable-auto", action="store_true", help="開啟 18:30 排程自動更新（auto_publish=true）")
    ap.add_argument("--enable-new", action="store_true", help="配合 --init 使用：讓本次新發現之 portfolios/ 組合立即啟用對外分享（預設停用）")
    ap.add_argument("--export", action="store_true", help="匯出加密站與乾淨單檔到 private/share/")
    ap.add_argument("--publish", action="store_true", help="匯出並推送到 GitHub Pages repo")
    ap.add_argument("--publish-if-auto", action="store_true", help="僅在 share_config.json auto_publish=true 時推送")
    ap.add_argument("--public-only", action="store_true", help="只用 100%% 公開資料（剔除優分析共識）")
    ap.add_argument("--with-research", action="store_true", help="一併啟用並發佈 5.0 免持股全市場研究工作檯（research.html）")
    ap.add_argument("--research-only", action="store_true", help="僅匯出 5.0 研究工作檯（避免與同名朋友清單撞名）")
    ap.add_argument("--only", help="只匯出指定清單名稱（僅匯出研究工作檯請優先用 --research-only）")
    a = ap.parse_args(argv)

    if a.publish_if_auto:
        if not CONFIG_PATH.exists():
            return 0
        cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        if not cfg.get("auto_publish"):
            return 0
        gate = freshness_gate()
        if not gate["ok"]:
            # 資料斷檔時不發佈：朋友看到的頁面不能看起來像今天的、數字卻停在好幾天前
            print(f"[auto-publish] 新鮮度沒通過，這次不發佈：{gate['reason']}", file=sys.stderr)
            return EXIT_STALE_NO_PUBLISH
        print(f"[auto-publish] 新鮮度通過（{gate['reason']}）")
        res = publish_site(CONFIG_PATH, force_public_only=a.public_only, with_research=a.with_research)
        failed = [r for r in res if r.get("error")]
        for r in res:
            if r.get("error"):
                print(f"[auto-publish] {r['name']} 匯出失敗，線上維持上一版：{r['error']}", file=sys.stderr)
            else:
                print(f"[auto-publish] {r['name']} ({r['auth']}) -> slug={r['slug']} ({r['encrypted_kb']} KB)")
        return EXIT_PARTIAL_PUBLISH if failed else 0

    if a.init or a.repo or a.enable_auto or a.enable_new or a.auth or ((a.with_research or a.research_only) and not (a.export or a.publish)):
        cfg = load_or_init_config(
            CONFIG_PATH, repo=a.repo, enable_auto=a.enable_auto, auth=a.auth,
            with_research=(a.with_research or a.research_only),
            enable_new=a.enable_new,
        )
        print(f"設定檔已就緒：{CONFIG_PATH}")
        base = (cfg.get("base_url") or "").rstrip("/")
        for n, info in cfg.get("portfolios", {}).items():
            am = info.get("auth") or "password"
            link = f"{base}/{info['slug']}/#{info['link_key']}" if am == "link" else f"{base}/{info['slug']}/"
            print(f"  - {n} ({am}): {link} (enabled={info.get('enabled', True)}, public_only={info.get('public_only', False)})")
        if isinstance(cfg.get("research"), dict):
            ri = cfg["research"]
            ram = ri.get("auth") or "link"
            rlink = f"{base}/{ri['slug']}/#{ri['link_key']}" if ram == "link" else f"{base}/{ri['slug']}/"
            print(f"  - research [5.0 全市場研究工作檯] ({ram}): {rlink} (enabled={ri.get('enabled', True)})")
        if not (a.export or a.publish):
            return 0

    if a.publish:
        res = publish_site(CONFIG_PATH, force_public_only=a.public_only, with_research=(a.with_research or a.research_only))
    else:
        res = export_all(
            CONFIG_PATH, only=a.only, force_public_only=a.public_only,
            with_research=a.with_research, research_only=a.research_only,
        )

    failed = [r for r in res if r.get("error")]
    for r in failed:
        print(f"{r['name']} 匯出失敗，線上維持上一版：{r['error']}", file=sys.stderr)
    res = [r for r in res if not r.get("error")]
    has_pw = any(r["auth"] == "password" for r in res)
    for r in res:
        if r.get("kind") == "research":
            mode_s = "5.0 全市場公開研究（已加密）"
        else:
            mode_s = "純公開" if r["public_only"] else "完整研究（已加密）"
        print(f"{r['name']} [{mode_s}｜{r['auth']}] -> {r['url']}（加密頁 {r['encrypted_kb']} KB）｜單檔：{r['plain_file']}")
    if has_pw:
        print(f"密碼請至本機設定檔查看或修改：{CONFIG_PATH}")
    return EXIT_PARTIAL_PUBLISH if failed else 0


if __name__ == "__main__":
    sys.exit(main())
