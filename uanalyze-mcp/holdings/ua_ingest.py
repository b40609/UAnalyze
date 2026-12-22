"""看盤被動側錄匯入器（Passive Capture Ingestor）：零額外請求、100% 重用真人看盤已下載之優分析 JSON。

設計原則：
1. 零網路請求、零瀏覽器控制：只讀取使用者從 Edge/Chrome DevTools 匯出的 `.har` 檔，或由本機未封裝擴充
   `uanalyze-mcp/browser_extension/ua_passive_capture/` 匯出的乾淨 `.json` 側錄包。
2. 嚴格憑證隔離與即時清理：
   - 比照 `ua_sync.SKIP_BODY`，一律丟棄任何含 `auth|token|login|session|user|member|account|payment` 的 URL。
   - 嚴格不讀取、不留存任何 Request/Response Headers、Cookie、Authorization 或帳密欄位。
   - 匯入 `.har` 檔完成後（因 DevTools 匯出的 HAR 可能包含 Cookie），預設自動安全移除原 `.har` 檔
     （除非顯式傳入 `--keep-source`）。
3. 100% 複用 Phase 1a 解析與來源分級防線：
   - 單股年度／季度法人共識 → `ua_sync.parse_consensus` + `merge_snapshot`（標記 `ua_private_data`）。
   - 2 張全市場整表（成長率／訂單能見度）＋ 120/240 日新高 → `ua_tables.py` 嚴格 `column_title` 驗證（遇改版拋 `UASchemaError`）。
   - 隨頁免費 3 件套（`guides`、`stock-questions`、`StockComparisonStockPool`）→ `save_stock_extras`（標記 `ua_private_ai_summary`）。

用法（在 uanalyze-mcp 資料夾）：
  python -X utf8 -m holdings.ua_ingest                         # 批次匯入 private/ua_inbox/ 下所有 .har / .json
  python -X utf8 -m holdings.ua_ingest path/to/capture.har     # 匯入指定 HAR 或擴充側錄 JSON
  python -X utf8 -m holdings.ua_ingest --keep-source file.har  # 除錯用：保留原 HAR 檔不自動刪除
"""
from __future__ import annotations

import tempfile

import os

import argparse
import base64
import datetime as dt
import glob
import json
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .portfolio import PRIVATE
from .ua_sync import SKIP_BODY, UA_DIR, merge_snapshot, parse_consensus
from .ua_tables import (
    EXTRAS_DIR,
    MARKET_TABLES_DIR,
    UASchemaError,
    load_market_tables,
    merge_and_save_market_tables,
    parse_eps_growth_rankings,
    parse_guides,
    parse_high_rankings,
    parse_order_visibility_rankings,
    parse_stock_pool,
    parse_stock_questions,
    save_stock_extras,
)

INBOX_DIR = PRIVATE / "ua_inbox"

_VALID_CODE_RE = re.compile(r"^[0-9A-Za-z]{4,6}$")
_VALID_ASOF_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ANNUAL_RE = re.compile(r"/EPSRevenueConsensusEstimate/([0-9A-Za-z]{4,6})(?:\?|$|/)")
_QUARTER_RE = re.compile(r"/QEPSRevenueConsensusEstimateRoute/([0-9A-Za-z]{4,6})(?:\?|$|/)")
_GUIDES_RE = re.compile(r"/api/guides/([0-9A-Za-z]{4,6})(?:\?|$|/)")
_POOL_RE = re.compile(r"/StockComparisonStockPool/([0-9A-Za-z]{4,6})(?:\?|$|/)")

ALLOWED_HOSTS_SUFFIX = "uanalyze.com.tw"


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _parse_iso_date(raw: Any) -> str | None:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if len(s) >= 10 and _VALID_ASOF_RE.match(s[:10]):
        try:
            dt.date.fromisoformat(s[:10])
            return s[:10]
        except ValueError:
            return None
    return None


def _is_ua_host_url(url: str) -> bool:
    if not url or not isinstance(url, str):
        return False
    host = (urlparse(url).netloc or "").lower().split(":")[0]
    return host == ALLOWED_HOSTS_SUFFIX or host.endswith("." + ALLOWED_HOSTS_SUFFIX)


def _is_safe_ua_url(url: str) -> bool:
    """只接受優分析網域且非帳密／權杖／個人資訊端點之 URL。"""
    if not _is_ua_host_url(url):
        return False
    if SKIP_BODY.search(url):
        return False
    return True


def _decode_har_body(content: dict[str, Any]) -> Any | None:
    """僅解碼 HAR entry 的 JSON response body（完全不碰 request/response headers 與 cookies）。"""
    text = content.get("text")
    if not text or not isinstance(text, str):
        return None
    if content.get("encoding") == "base64":
        try:
            text = base64.b64decode(text).decode("utf-8", errors="strict")
        except Exception:
            return None
    s = text.lstrip()
    if not s or s[0] not in "{[":
        return None
    try:
        return json.loads(s)
    except ValueError:
        return None


def extract_safe_items_from_har(har_obj: dict[str, Any]) -> tuple[list[dict[str, Any]], int]:
    """從 HAR 1.2 結構萃取白名單安全 JSON 項目，回傳 (safe_items, skipped_count)。"""
    entries = ((har_obj.get("log") or {}).get("entries") or []) if isinstance(har_obj, dict) else []
    items: list[dict[str, Any]] = []
    skipped = 0
    for ent in entries:
        if not isinstance(ent, dict):
            skipped += 1
            continue
        url = (ent.get("request") or {}).get("url") or ""
        resp = ent.get("response") or {}
        status = _safe_int(resp.get("status"), 0)
        if status != 200 or not _is_safe_ua_url(url):
            skipped += 1
            continue
        body = _decode_har_body(resp.get("content") or {})
        if body is None:
            skipped += 1
            continue
        item: dict[str, Any] = {"url": url, "status": status, "body": body}
        cap_d = _parse_iso_date(ent.get("startedDateTime"))
        if cap_d:
            item["captured_at"] = str(ent.get("startedDateTime"))
        items.append(item)
    return items, skipped


def _har_has_any_ua_entry(har_obj: dict[str, Any]) -> bool:
    entries = ((har_obj.get("log") or {}).get("entries") or []) if isinstance(har_obj, dict) else []
    for ent in entries:
        if isinstance(ent, dict) and _is_ua_host_url((ent.get("request") or {}).get("url") or ""):
            return True
    return False


def extract_safe_items_from_bundle(bundle_obj: Any) -> tuple[list[dict[str, Any]], int]:
    """從本機擴充匯出之 ua_passive_capture_v1 JSON 包萃取安全項目。"""
    top_cap = bundle_obj.get("captured_at") if isinstance(bundle_obj, dict) else None
    if isinstance(bundle_obj, dict) and isinstance(bundle_obj.get("items"), list):
        raw_list = bundle_obj["items"]
    elif isinstance(bundle_obj, list):
        raw_list = bundle_obj
    else:
        return [], 0
    items: list[dict[str, Any]] = []
    skipped = 0
    for ent in raw_list:
        if not isinstance(ent, dict):
            skipped += 1
            continue
        url = ent.get("url") or ""
        status = _safe_int(ent.get("status"), 200)
        body = ent.get("body")
        if status != 200 or not _is_safe_ua_url(url) or body is None:
            skipped += 1
            continue
        if isinstance(body, str):
            try:
                body = json.loads(body)
            except ValueError:
                skipped += 1
                continue
        if not isinstance(body, (dict, list)):
            skipped += 1
            continue
        item: dict[str, Any] = {"url": url, "status": status, "body": body}
        cap = ent.get("captured_at") or top_cap
        if cap:
            item["captured_at"] = str(cap)
        items.append(item)
    return items, skipped


def _infer_asof_from_items(items: list[dict[str, Any]], fallback_obj: Any = None) -> str:
    dates: list[str] = []
    if isinstance(fallback_obj, dict):
        d_top = _parse_iso_date(fallback_obj.get("captured_at"))
        if d_top:
            dates.append(d_top)
    for it in items:
        d = _parse_iso_date(it.get("captured_at"))
        if d:
            dates.append(d)
    return max(dates) if dates else dt.date.today().isoformat()


def _latest_snapshot_info(ua_dir: Path) -> tuple[str | None, Path | None]:
    if not ua_dir.exists():
        return None, None
    cands: list[tuple[str, Path]] = []
    for f in sorted(ua_dir.glob("*.json")):
        if _VALID_ASOF_RE.match(f.stem):
            cands.append((f.stem, f))
    return cands[-1] if cands else (None, None)


def _carry_forward_base_stocks(ua_dir: Path, asof: str) -> dict[str, dict]:
    """寫入單股局部側錄快照前，從最近一份不晚於 asof 的既有快照帶入其餘持股，避免 1 檔側錄遮蔽整份持股清單。"""
    if not ua_dir.exists():
        return {}
    cands = sorted(f for f in ua_dir.glob("*.json") if _VALID_ASOF_RE.match(f.stem) and f.stem <= asof)
    if not cands:
        return {}
    try:
        j = json.loads(cands[-1].read_text(encoding="utf-8"))
        return dict(j.get("stocks") or {}) if isinstance(j, dict) else {}
    except (OSError, ValueError):
        return {}


def ingest_items(
    items: list[dict[str, Any]],
    *,
    asof: str | None = None,
    ua_dir: Path = UA_DIR,
    tables_dir: Path = MARKET_TABLES_DIR,
    extras_dir: Path = EXTRAS_DIR,
    strict_schema: bool = True,
    allow_older: bool = False,
) -> dict[str, Any]:
    """將萃取出的乾淨優分析回應列表分類解析並增量寫入對應本機快取層。"""
    asof_resolved = asof if asof is not None else _infer_asof_from_items(items)
    if not _VALID_ASOF_RE.match(str(asof_resolved)):
        raise ValueError(f"無效 --asof 日期格式（須為 YYYY-MM-DD）：{asof_resolved!r}")
    asof = str(asof_resolved)

    annual_by_code: dict[str, dict] = {}
    quarter_by_code: dict[str, dict] = {}
    extras_by_code: dict[str, dict[str, Any]] = {}
    eps_table_body: dict | None = None
    ov_table_body: dict | None = None
    hi120_body: dict | None = None
    hi240_body: dict | None = None
    ignored_unmapped = 0

    for it in items:
        url = it.get("url") or ""
        body = it.get("body")
        if not _is_safe_ua_url(url) or not isinstance(body, dict):
            ignored_unmapped += 1
            continue

        m_ann = _ANNUAL_RE.search(url)
        if m_ann:
            annual_by_code[m_ann.group(1)] = body
            continue

        m_q = _QUARTER_RE.search(url)
        if m_q:
            quarter_by_code[m_q.group(1)] = body
            continue

        if "/EPSGrowthRankings" in url:
            eps_table_body = body
            continue
        if "/OrderVisibilitySingleRankings" in url:
            ov_table_body = body
            continue
        if "/DynamicTable2_120HighRankings" in url:
            hi120_body = body
            continue
        if "/DynamicTable2_240HighRankings" in url:
            hi240_body = body
            continue

        m_g = _GUIDES_RE.search(url)
        if m_g:
            extras_by_code.setdefault(m_g.group(1), {})["guides"] = body
            continue

        if "/api/stock-questions" in url:
            qs = parse_qs(urlparse(url).query)
            code_list = qs.get("stock_code") or []
            cand_code = code_list[0].strip() if code_list else ""
            if _VALID_CODE_RE.match(cand_code):
                extras_by_code.setdefault(cand_code, {})["questions"] = body
                continue
            ignored_unmapped += 1
            continue

        m_p = _POOL_RE.search(url)
        if m_p:
            extras_by_code.setdefault(m_p.group(1), {})["pool"] = body
            continue

        ignored_unmapped += 1

    # 1. 單股法人共識（帶前值防遮蔽 + 防舊檔覆蓋新快照）
    src = f"優分析 法人共識（{asof} 看盤被動側錄 ua_ingest，零額外請求）"
    consensus_parsed: dict[str, dict] = {}
    for code, ann_body in annual_by_code.items():
        if _VALID_CODE_RE.match(code):
            consensus_parsed[code] = parse_consensus(ann_body, quarter_by_code.get(code), src)
    # 僅抓到季度共識（無年度）時，若既有底稿有該股，保留原年度並更新季度欄位
    base_stocks = _carry_forward_base_stocks(ua_dir, asof)
    for code, q_body in quarter_by_code.items():
        if code in consensus_parsed or not _VALID_CODE_RE.match(code):
            continue
        q_only = parse_consensus(None, q_body, src)
        if code in base_stocks:
            merged_q = dict(base_stocks[code])
            if q_only.get("q_eps"):
                merged_q["q_eps"] = q_only["q_eps"]
            if q_only.get("q_revenue_m"):
                merged_q["q_revenue_m"] = q_only["q_revenue_m"]
            consensus_parsed[code] = merged_q
        elif q_only.get("q_eps") or q_only.get("q_revenue_m"):
            q_only["code"] = code
            consensus_parsed[code] = q_only

    snapshot_path: Path | None = None
    skipped_older_consensus = False
    if consensus_parsed:
        latest_snap_date, _ = _latest_snapshot_info(ua_dir)
        if (not allow_older) and latest_snap_date and asof < latest_snap_date:
            skipped_older_consensus = True
        else:
            snapshot_path = ua_dir / f"{asof}.json"
            if not snapshot_path.exists() and base_stocks:
                # 預寫承接底稿，確保今日只側錄 1 檔時不遮蔽其餘持股
                ua_dir.mkdir(parents=True, exist_ok=True)
                _tmp0: Path | None = None
                try:
                    with tempfile.NamedTemporaryFile(
                        mode="w", encoding="utf-8", dir=snapshot_path.parent, suffix=".tmp", delete=False
                    ) as _tf:
                        _tmp0 = Path(_tf.name)
                        json.dump({"asof": asof, "stocks": base_stocks}, _tf, ensure_ascii=False, indent=1)
                        _tf.flush()
                        os.fsync(_tf.fileno())
                    os.replace(_tmp0, snapshot_path)
                    _tmp0 = None
                finally:
                    if _tmp0 is not None:
                        _tmp0.unlink(missing_ok=True)
            snap = merge_snapshot(snapshot_path, asof, consensus_parsed)
            snap["read_by"] = "ua_ingest（看盤被動側錄，零額外請求）"
            _tmp1: Path | None = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", dir=snapshot_path.parent, suffix=".tmp", delete=False
                ) as _tf:
                    _tmp1 = Path(_tf.name)
                    json.dump(snap, _tf, ensure_ascii=False, indent=1)
                    _tf.flush()
                    os.fsync(_tf.fileno())
                os.replace(_tmp1, snapshot_path)
                _tmp1 = None
            finally:
                if _tmp1 is not None:
                    _tmp1.unlink(missing_ok=True)

    # 2. 全市場 2 張整表與新高名單（嚴格驗證 column_title ＋ 增量合併防覆蓋 ＋ 防舊檔覆新）
    eps_parsed = parse_eps_growth_rankings(eps_table_body, strict=strict_schema) if eps_table_body else None
    ov_parsed = parse_order_visibility_rankings(ov_table_body, strict=strict_schema) if ov_table_body else None
    hi120 = parse_high_rankings(hi120_body, label="DynamicTable2_120HighRankings", strict=False) if hi120_body else None
    hi240 = parse_high_rankings(hi240_body, label="DynamicTable2_240HighRankings", strict=False) if hi240_body else None
    market_tables_total = 0
    skipped_older_tables = False
    if any(x is not None for x in (eps_parsed, ov_parsed, hi120, hi240)):
        prev_mt = load_market_tables(tables_dir)
        prev_asof = str((prev_mt or {}).get("asof") or "")
        if (not allow_older) and _VALID_ASOF_RE.match(prev_asof) and asof < prev_asof:
            skipped_older_tables = True
        else:
            merged = merge_and_save_market_tables(
                asof,
                eps_parsed,
                ov_parsed,
                high120=hi120,
                high240=hi240,
                tables_dir=tables_dir,
                incremental=True,
            )
            market_tables_total = int(merged.get("total_codes") or 0)

    # 3. 隨頁免費 3 件套
    extras_saved_codes: list[str] = []
    for code, ex in extras_by_code.items():
        if not _VALID_CODE_RE.match(code):
            continue
        g = parse_guides(ex["guides"], code) if "guides" in ex else None
        q = parse_stock_questions(ex["questions"], code) if "questions" in ex else None
        p = parse_stock_pool(ex["pool"], code) if "pool" in ex else None
        if save_stock_extras(code, guides=g, questions=q, pool=p, asof=asof, extras_dir=extras_dir) is not None:
            extras_saved_codes.append(code)

    return {
        "asof": asof,
        "consensus_codes": sorted(consensus_parsed.keys()) if not skipped_older_consensus else [],
        "consensus_count": 0 if skipped_older_consensus else len(consensus_parsed),
        "eps_growth_count": (eps_parsed or {}).get("count", 0),
        "order_visibility_count": (ov_parsed or {}).get("count", 0),
        "market_tables_total": market_tables_total,
        "extras_codes": sorted(extras_saved_codes),
        "extras_count": len(extras_saved_codes),
        "ignored_unmapped": ignored_unmapped,
        "skipped_older_consensus": skipped_older_consensus,
        "skipped_older_tables": skipped_older_tables,
        "snapshot_path": str(snapshot_path) if snapshot_path else None,
    }


def _delete_source_file(path: Path) -> bool:
    """清空並刪除可能含敏感 Header/Cookie 的暫存 HAR 檔。"""
    try:
        path.write_bytes(b"")
        path.unlink()
        return True
    except OSError:
        return False


def ingest_file(
    path: Path,
    *,
    asof: str | None = None,
    ua_dir: Path = UA_DIR,
    tables_dir: Path = MARKET_TABLES_DIR,
    extras_dir: Path = EXTRAS_DIR,
    keep_source: bool = False,
    delete_json_source: bool = False,
    strict_schema: bool = True,
    allow_older: bool = False,
) -> dict[str, Any]:
    """讀取單一 .har 或 .json 側錄檔並匯入本機快取。
    安全底線：凡含優分析網域紀錄之 `.har` 檔（可能帶登入 Cookie），即使匯入中途拋 UASchemaError，
    於 `finally` 階段仍必刪除原檔（除非明確 `--keep-source`）；與優分析完全無關之 HAR 不會誤刪。
    """
    raw_text = path.read_text(encoding="utf-8-sig")
    obj = json.loads(raw_text)
    is_har = path.suffix.lower() == ".har" or (isinstance(obj, dict) and isinstance(obj.get("log"), dict))
    has_ua_entries = _har_has_any_ua_entry(obj) if is_har else True
    if is_har:
        items, skipped = extract_safe_items_from_har(obj)
    else:
        items, skipped = extract_safe_items_from_bundle(obj)

    inferred_asof = asof if asof is not None else _infer_asof_from_items(items, fallback_obj=obj)
    deleted = False
    should_delete_har = bool(is_har and has_ua_entries and not keep_source)
    try:
        res = ingest_items(
            items,
            asof=inferred_asof,
            ua_dir=ua_dir,
            tables_dir=tables_dir,
            extras_dir=extras_dir,
            strict_schema=strict_schema,
            allow_older=allow_older,
        )
    finally:
        if should_delete_har:
            deleted = _delete_source_file(path)

    if (not is_har) and delete_json_source and not keep_source and items:
        deleted = _delete_source_file(path)

    res["source_file"] = str(path)
    res["source_type"] = "har" if is_har else "bundle_json"
    res["safe_items"] = len(items)
    res["skipped_entries"] = skipped
    res["unrelated_har_warning"] = bool(is_har and not has_ua_entries)
    res["source_deleted"] = deleted
    return res


def ingest_inbox(
    inbox_dir: Path = INBOX_DIR,
    *,
    asof: str | None = None,
    ua_dir: Path = UA_DIR,
    tables_dir: Path = MARKET_TABLES_DIR,
    extras_dir: Path = EXTRAS_DIR,
    keep_source: bool = False,
    delete_json_source: bool = False,
    allow_older: bool = False,
) -> list[dict[str, Any]]:
    """批次掃描並匯入 inbox 目錄中所有 .har / .json 側錄檔。"""
    if not inbox_dir.exists():
        return []
    files = sorted(
        p for p in inbox_dir.iterdir()
        if p.is_file() and p.suffix.lower() in (".har", ".json")
    )
    results: list[dict[str, Any]] = []
    for f in files:
        results.append(
            ingest_file(
                f,
                asof=asof,
                ua_dir=ua_dir,
                tables_dir=tables_dir,
                extras_dir=extras_dir,
                keep_source=keep_source,
                delete_json_source=delete_json_source,
                allow_older=allow_older,
            )
        )
    return results


def inspect_capture_file(path: Path) -> list[dict[str, Any]]:
    """列出側錄檔內所有通過安全過濾之優分析 JSON 端點與頂層鍵名（借鏡 mitmproxy2swagger：先盤點再決定是否納入，不寫入、不刪檔）。"""
    obj = json.loads(path.read_text(encoding="utf-8-sig"))
    is_har = path.suffix.lower() == ".har" or (isinstance(obj, dict) and isinstance(obj.get("log"), dict))
    items, _ = extract_safe_items_from_har(obj) if is_har else extract_safe_items_from_bundle(obj)
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for it in items:
        u = urlparse(it["url"])
        ep = f"{u.netloc}{u.path}"
        if ep in seen:
            continue
        seen.add(ep)
        body = it["body"]
        keys = sorted(body.keys())[:8] if isinstance(body, dict) else [type(body).__name__]
        out.append({"endpoint": ep, "query_keys": sorted(parse_qs(u.query).keys()), "top_keys": keys})
    return out


def _expand_cli_targets(raw_paths: list[str]) -> tuple[list[Path], list[str]]:
    targets: list[Path] = []
    missing: list[str] = []
    for raw in raw_paths:
        if any(ch in raw for ch in ("*", "?", "[")):
            matched = sorted(Path(m) for m in glob.glob(raw) if Path(m).is_file())
            if matched:
                targets.extend(matched)
            else:
                missing.append(raw)
            continue
        p = Path(raw)
        if p.is_dir():
            targets.extend(sorted(x for x in p.iterdir() if x.is_file() and x.suffix.lower() in (".har", ".json")))
        elif p.is_file():
            targets.append(p)
        else:
            missing.append(raw)
    return targets, missing


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="優分析看盤被動側錄匯入器（解析 DevTools .har 或本機擴充 JSON，零額外請求、不存 Cookie）"
    )
    ap.add_argument("paths", nargs="*", help="欲匯入之 .har／.json 檔案、資料夾或萬用字元（留空預設掃描 private/ua_inbox/）")
    ap.add_argument("--asof", default=None, help="資料日期 YYYY-MM-DD（預設自動取側錄檔時間，無則今天）")
    ap.add_argument("--inspect", action="store_true", help="唯讀盤點端點清單與欄位結構（不寫入快取、不刪除原檔）")
    ap.add_argument("--keep-source", action="store_true", help="匯入 .har 後保留原檔不自動刪除（預設自動刪除以防殘留 Cookie）")
    ap.add_argument("--delete-json", action="store_true", help="匯入擴充 .json 包後一併刪除原檔")
    ap.add_argument("--allow-older", action="store_true", help="允許以較舊側錄日期覆寫較新快取（預設拒絕舊覆新）")
    a = ap.parse_args(argv)

    if a.paths:
        targets, missing = _expand_cli_targets(a.paths)
        if missing:
            print(f"找不到路徑：{', '.join(missing)}", file=sys.stderr)
            return 2
    else:
        INBOX_DIR.mkdir(parents=True, exist_ok=True)
        targets = sorted(x for x in INBOX_DIR.iterdir() if x.is_file() and x.suffix.lower() in (".har", ".json"))

    if not targets:
        print(f"沒有待匯入的 .har 或 .json 檔案（可將檔案放進 {INBOX_DIR} 後重跑）。")
        return 0

    if a.inspect:
        for f in targets:
            eps = inspect_capture_file(f)
            print(f"=== {f.name} 安全端點盤點（共 {len(eps)} 個） ===")
            for ep in eps:
                print(f"  - {ep['endpoint']} | query={ep['query_keys']} | keys={ep['top_keys']}")
        return 0

    had_error = False
    for f in targets:
        try:
            r = ingest_file(
                f,
                asof=a.asof,
                keep_source=a.keep_source,
                delete_json_source=a.delete_json,
                allow_older=a.allow_older,
            )
            notes: list[str] = []
            if r["source_deleted"]:
                notes.append("已刪除原檔")
            if r.get("unrelated_har_warning"):
                notes.append("非優分析 HAR，未刪除")
            if r.get("skipped_older_consensus") or r.get("skipped_older_tables"):
                notes.append("日期早於既有快照，已拒絕舊覆新")
            note_s = f"（{'；'.join(notes)}）" if notes else ""
            print(
                f"[OK] {f.name} ({r['source_type']}, asof={r['asof']})：共識 {r['consensus_count']} 檔 {r['consensus_codes']}｜"
                f"整表 {r['market_tables_total']} 檔｜隨頁3件套 {r['extras_count']} 檔｜"
                f"濾除無關/敏感 {r['skipped_entries']} 筆{note_s}"
            )
        except UASchemaError as e:
            had_error = True
            print(f"[SCHEMA ERROR] {f.name}：{e}（若原為優分析 HAR 已自動刪除防 Cookie 殘留）", file=sys.stderr)
        except Exception as e:
            had_error = True
            print(f"[ERROR] {f.name}：{e}", file=sys.stderr)
    return 1 if had_error else 0


if __name__ == "__main__":
    sys.exit(main())
