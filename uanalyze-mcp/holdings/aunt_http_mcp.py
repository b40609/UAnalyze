"""UAnalyze 阿姨版獨立唯讀 Streamable HTTP MCP 伺服器（`aunt_http_mcp.py`）。

安全與隔離設計（預設僅綁 127.0.0.1，嚴禁未授權對外開埠）：
1. **純公開唯讀行程**：
   - 僅讀取純公開資料副本（預設 `private/data/aunt_public.db`，透過 `Store(readonly=True)` 與 `_PublicOnlyStore` 雙層唯讀隔離），
     強制關閉 `.env`（`UANALYZE_DOTENV=0`）、Windows Credential Manager（`UANALYZE_WINCRED=0`）與優分析遠端存取（`UANALYZE_REMOTE_ENABLED=0`）。
   - 完全沒有讀取 Kai 持股、優分析共識、對帳單、執行系統指令或讀寫檔案的任何工具。
2. **嚴格白名單工具（8 支）**：
   - `aunt_find_stock`、`aunt_stock_check`、`aunt_chips_check`、`aunt_dividend_info`、
     `aunt_realtime_price`、`aunt_market_weather`、`aunt_compare_stocks`、`aunt_check_data_status`。
   - 任何不在白名單的 `tools/call` 一律回 JSON-RPC `-32601` 拒絕。
3. **強制 Bearer Token 驗證（Fail-Closed）**：
   - 權杖只從環境變數 `UANALYZE_AUNT_MCP_TOKEN` 讀取（未設定或長度 < 16 拒絕啟動）。
   - 使用 `hmac.compare_digest` 常數時間比對 `Authorization: Bearer <token>`；缺權杖或錯誤權杖回 `401 Unauthorized`。
   - 權杖絕不印於 stdout、stderr、HTTP 回應或稽核紀錄。
4. **限速與稽核紀錄**：
   - 滑動視窗限速（已授權請求預設每 60 秒最多 360 次，足以應付單次查詢 30 檔×每檔多支工具，仍防無限迴圈），超限回 `429 Too Many Requests` ＋ `Retry-After` 與白話提示。
   - 錯誤通行碼另設獨立嚴格防猜上限（每 60 秒最多 20 次失敗，絕不隨正常查詢放寬），超限直接回 `429 Too Many Requests` ＋ `Retry-After`。
   - 每次請求記錄精簡 JSONL 至 `private/data/aunt_mcp_audit.log`（僅含時間、來源 IP、HTTP 狀態、method、工具名、耗時 ms 與驗證結果，嚴禁記錄權杖或 Authorization 標頭）。
5. **集中式規則注入**：
   - 在 MCP `initialize.result.instructions` 與每支工具回傳內建白話／合規／日期／查無直說規則，
     Kai 只要改入口端一次，阿姨電腦上的 Codex 立即生效。

用法（僅綁本機 127.0.0.1 測試）：
  $env:UANALYZE_AUNT_MCP_TOKEN = "<至少16字元高強度權杖>"
  python -X utf8 -m holdings.aunt_http_mcp --port 8777
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import hmac
import http.server
import json
import os
import secrets
import socket
import sys
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

# 啟動瞬間先鎖死隔離環境變數（在載入其他模組前阻斷 .env 與 WinCred）
os.environ["UANALYZE_DOTENV"] = "0"
os.environ["UANALYZE_WINCRED"] = "0"
os.environ["UANALYZE_REMOTE_ENABLED"] = "0"
for _secret_k in (
    "UANALYZE_TOKEN",
    "UANALYZE_GIDP_TOKEN",
    "FRED_API_KEY",
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_CHAT_ID",
    "TELEGRAM_CREDENTIAL_SOURCE",
    "GEMINI_API_KEY",
):
    os.environ.pop(_secret_k, None)

from .aunt_edition import DEFAULT_PUBLIC_DB, dispatch_aunt_tool
from .portfolio import PRIVATE

TOKEN_ENV_VAR = "UANALYZE_AUNT_MCP_TOKEN"
MIN_TOKEN_LEN = 16
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8777
DEFAULT_AUDIT_LOG = PRIVATE / "data" / "aunt_mcp_audit.log"
MAX_POST_BYTES = 256 * 1024  # 256 KB 上限（純查詢 JSON-RPC 綽綽有餘）
REQUEST_TIMEOUT_S = 10
DEFAULT_RATE_LIMIT_MAX = 360
DEFAULT_RATE_LIMIT_WINDOW_S = 60.0
DEFAULT_AUTH_FAIL_MAX = 20
DEFAULT_AUTH_FAIL_WINDOW_S = 60.0
MAX_BATCH_QUERY_LEN = 600
MCP_PROTOCOL_VERSION = "2025-03-26"

# 集中式入口規則：透過 MCP initialize.instructions 下發給 Codex，Kai 改入口端一次即全局生效
AUNT_SERVER_INSTRUCTIONS = (
    "你是給台灣長輩用的客觀台股資料小幫手。全程必須遵守：\n"
    "1. 一律用台灣繁體中文白話回答，先把結論講在最前面；避免專業術語（如 DCF、WACC、ROIC、RRG、The Crux、F-Score），若不得不提到務必用一句白話解釋。\n"
    "2. 所有股價、營收、外資張數、除息日與大盤數字只能來自本 MCP 工具回傳，嚴禁自行捏造或憑記憶補數字。\n"
    "3. 每次回答都必須明確寫出工具回傳的「資料基準日」；若工具回傳顯示資料庫為空、已過期或上次更新失敗，第一行就必須如實提醒她，絕不可把空白或過期資料說成正常多頭。\n"
    "4. 查不到股票、代號打錯或某項欄位（例如股利發放／入帳日）工具回傳查不到時，直接老實說「查不到」並照工具提供的相近股票或官方查詢管道回答，絕不猜測。\n"
    "5. 遇到「要不要買、要不要賣、賠了怎麼辦、目標價多少」，絕不可替她下買賣指令，也不可保證賺錢；一律整理「好的地方（正方理由）」「要注意的風險（反方提醒）」「接下來可以再看什麼」，最後提醒由她本人決定。\n"
    "6. 她沒主動提到的持股、成本或部位不要自己猜測。ETF（如 0050、0056）不要拿一般公司的毛利率或本益比去評分。\n"
    "7. 若她一次傳多檔股票或整份持股清單（最多 30 檔），請優先將全部代號或股名以逗號串接（或使用 queries 陣列）透過單次 `aunt_stock_check` 批次查詢，避免逐檔重複呼叫造成等待。"
)

AUNT_TOOLS: list[dict[str, Any]] = [
    {
        "name": "aunt_find_stock",
        "description": "用中文股名、簡稱或代號查詢正確台股代號（如台積電、鴻海、0056）；找不到或打錯字時直接回傳查無此股並附相近股票清單。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "股票中文名稱、簡稱或數字代號"}
            },
            "required": ["query"],
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
    },
    {
        "name": "aunt_stock_check",
        "description": (
            "查詢單一台股或 ETF 的白話體檢摘要（貴不貴、賺不賺錢、外資買賣、好的地方、風險與後續觀察重點；"
            "ETF 自動切換 ETF 專用檢視，不比公司毛利率；附資料基準日與免責聲明）。"
            "也支援一次查詢最多 30 檔：在 query 用逗號／頓號／換行分隔（如 '2330, 2317, 2891'）或傳 queries 陣列，一次回傳每檔精簡結論、資料日期與好壞各一點。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "單一股票中文名稱／代號，或以逗號／頓號／換行分隔最多 30 檔（例如 '台積電' 或 '2330, 2317, 2891'）",
                },
                "queries": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "選填：多檔股票名稱或代號清單（最多 30 檔），與 query 擇一提供即可",
                },
            },
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
    },
    {
        "name": "aunt_chips_check",
        "description": "查詢個股或 ETF 最近外資、投信、自營商（最近 1／5／20 個交易日，缺報或停牌時限制顯示）買賣超張數、外資連續買賣天數與集保大戶比例。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "股票中文名稱、簡稱或數字代號"}
            },
            "required": ["query"],
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
    },
    {
        "name": "aunt_dividend_info",
        "description": "查詢股票或 ETF 的除息日預告、近兩年歷史除息紀錄與參考殖利率；若本機查不到股利發放日（實際入帳以券商為準）會明確回報查不到並附官方查詢處。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "股票中文名稱、簡稱或數字代號"}
            },
            "required": ["query"],
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
    },
    {
        "name": "aunt_realtime_price",
        "description": "查詢台灣證交所／櫃買官方最新成交價或最近一個交易日收盤價與漲跌幅（收盤需已核對官方日報價差）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "股票中文名稱、簡稱或數字代號"}
            },
            "required": ["query"],
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
    },
    {
        "name": "aunt_market_weather",
        "description": "查詢台股大盤白話天氣報告（加權指數、距高點回檔幅度、景氣燈號、美債利率、恐慌指數；空庫或資料不足直接說明，不亂判多頭）。",
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
    },
    {
        "name": "aunt_compare_stocks",
        "description": "兩檔並排比較，含近 5、20 交易日外資，普通公司列單月與累計營收年增，ETF 含息需有基期及權息資料（含 ETF 時自動改比收盤價、含息漲跌與外資動向，不拿公司毛利率亂比）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "stock_a": {"type": "string", "description": "第一檔股票名稱或代號"},
                "stock_b": {"type": "string", "description": "第二檔股票名稱或代號"},
            },
            "required": ["stock_a", "stock_b"],
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
    },
    {
        "name": "aunt_check_data_status",
        "description": "檢查本機純公開台股資料庫的最新收盤日、月營收期別、季報期別與上次自動更新是否成功。",
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
    },
]

ALLOWED_TOOL_NAMES: frozenset[str] = frozenset(t["name"] for t in AUNT_TOOLS)
_TOOL_SCHEMA_MAP: dict[str, dict[str, Any]] = {t["name"]: t for t in AUNT_TOOLS}


class SlidingWindowRateLimiter:
    """執行緒安全之滑動視窗限速器（同時限制單一來源 IP 與全域上限）。"""

    def __init__(
        self,
        *,
        max_requests: int = DEFAULT_RATE_LIMIT_MAX,
        window_seconds: float = DEFAULT_RATE_LIMIT_WINDOW_S,
        clock=time.monotonic,
    ):
        self.max_requests = max(1, int(max_requests))
        self.window_seconds = max(1.0, float(window_seconds))
        self._clock = clock
        self._lock = threading.Lock()
        self._by_key: dict[str, collections.deque[float]] = {}

    def allow(self, key: str) -> tuple[bool, int]:
        """回傳 (是否放行, 若被擋需等待幾秒)。"""
        now = self._clock()
        cutoff = now - self.window_seconds
        with self._lock:
            dq = self._by_key.setdefault(key, collections.deque())
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if len(dq) >= self.max_requests:
                retry_after = max(1, int(self.window_seconds - (now - dq[0])) + 1)
                return False, retry_after
            dq.append(now)
            return True, 0


def verify_bearer_token(auth_header: str | None, expected_token: str) -> bool:
    """常數時間比對 Bearer Token，防止計時側通道與空字串繞過。"""
    if not expected_token or len(expected_token) < MIN_TOKEN_LEN:
        return False
    if not auth_header:
        return False
    parts = auth_header.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return False
    provided = parts[1].strip()
    if not provided:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected_token.encode("utf-8"))


def _is_safe_origin(origin_hdr: str | None) -> bool:
    """防範跨站瀏覽器 DNS Rebinding／CSRF：非瀏覽器 MCP 客戶端不帶 Origin 一律放行；有帶 Origin 限本機或 Tailscale 網域。"""
    if not origin_hdr:
        return True
    try:
        parsed = urllib.parse.urlsplit(origin_hdr.strip())
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    if host in ("127.0.0.1", "localhost", "::1"):
        return True
    if host.endswith(".ts.net"):
        return True
    return False


class AuditLogger:
    """精簡 JSONL 稽核紀錄器（絕不寫入權杖或 Authorization 標頭）。"""

    def __init__(self, path: Path | None = DEFAULT_AUDIT_LOG):
        self.path = path
        self._lock = threading.Lock()

    def write(self, record: dict[str, Any]) -> None:
        if self.path is None:
            return
        safe_rec = {
            k: v
            for k, v in record.items()
            if k.lower() not in ("authorization", "token", "bearer", "password", "secret")
        }
        safe_rec.setdefault("ts", dt.datetime.now().isoformat(timespec="seconds"))
        line = json.dumps(safe_rec, ensure_ascii=False)
        with self._lock:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except OSError:
                pass


def process_mcp_jsonrpc(
    payload: Any,
    *,
    db_path: Path | str = DEFAULT_PUBLIC_DB,
    session_id: str | None = None,
) -> tuple[int, dict[str, Any] | None, dict[str, str], str]:
    """純函式 MCP Streamable HTTP JSON-RPC 處理核心（可直接於離線單元測試無網路呼叫）。

    回傳：(http_status, json_body_or_None, extra_headers, audit_tag)
    """
    if not isinstance(payload, dict):
        return (
            400,
            {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request: must be JSON object"}},
            {},
            "invalid_request",
        )

    req_id = payload.get("id")
    method = str(payload.get("method") or "")
    params = payload.get("params") if isinstance(payload.get("params"), dict) else {}

    # JSON-RPC Notification（無 id）→ 依 MCP Streamable HTTP 規範回 202 Accepted
    if req_id is None and method.startswith("notifications/"):
        return 202, None, {}, "notification"

    if method == "initialize":
        new_sid = session_id or secrets.token_hex(16)
        client_ver = str(params.get("protocolVersion") or "").strip()
        proto_ver = client_ver if client_ver in ("2025-03-26", "2024-11-05") else MCP_PROTOCOL_VERSION
        resp = {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": proto_ver,
                "serverInfo": {"name": "uanalyze-aunt-http-mcp", "version": "1.0.0"},
                "capabilities": {"tools": {"listChanged": False}},
                "instructions": AUNT_SERVER_INSTRUCTIONS,
            },
        }
        return 200, resp, {"MCP-Session-Id": new_sid}, "initialize"

    if method == "ping":
        return 200, {"jsonrpc": "2.0", "id": req_id, "result": {}}, {}, "ping"

    if method == "tools/list":
        return 200, {"jsonrpc": "2.0", "id": req_id, "result": {"tools": AUNT_TOOLS}}, {}, "tools/list"

    if method == "tools/call":
        tool_name = str(params.get("name") or "").strip()
        args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        if tool_name not in ALLOWED_TOOL_NAMES:
            return (
                200,
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {
                        "code": -32601,
                        "message": f"工具未開放（阿姨版僅提供公開台股查詢白名單）：{tool_name}",
                    },
                },
                {},
                f"tools/call:DENIED:{tool_name[:64]}",
            )
        schema = _TOOL_SCHEMA_MAP[tool_name].get("inputSchema") or {}
        required = schema.get("required") or []
        if tool_name == "aunt_stock_check":
            raw_q = args.get("query")
            raw_qs = args.get("queries")
            has_q = isinstance(raw_q, str) and bool(raw_q.strip())
            has_qs = isinstance(raw_qs, list) and any(isinstance(x, str) and x.strip() for x in raw_qs)
            if not has_q and not has_qs:
                return (
                    200,
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": "缺少必要參數：query"}],
                            "isError": True,
                        },
                    },
                    {},
                    f"tools/call:MISSING:{tool_name}",
                )
            if raw_q is not None and (not isinstance(raw_q, str) or len(raw_q) > MAX_BATCH_QUERY_LEN):
                return 200, {"jsonrpc": "2.0", "id": req_id, "error": {
                    "code": -32602, "message": f"批次查詢字串不可超過 {MAX_BATCH_QUERY_LEN} 字（單次最多 30 檔）"}}, {}, "invalid_args"
            if raw_qs is not None:
                if (
                    not isinstance(raw_qs, list)
                    or len(raw_qs) > 60
                    or any(not isinstance(x, str) or len(x) > 80 for x in raw_qs)
                ):
                    return 200, {"jsonrpc": "2.0", "id": req_id, "error": {
                        "code": -32602, "message": "queries 必須為字串陣列（每檔 80 字以內，單次最多 30 檔）"}}, {}, "invalid_args"
        else:
            missing = [f for f in required if args.get(f) is None or not str(args.get(f)).strip()]
            if missing:
                return (
                    200,
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": f"缺少必要參數：{', '.join(missing)}"}],
                            "isError": True,
                        },
                    },
                    {},
                    f"tools/call:MISSING:{tool_name}",
                )
            if any(not isinstance(args[k], str) or len(args[k]) > 80 for k in required):
                return 200, {"jsonrpc": "2.0", "id": req_id, "error": {
                    "code": -32602, "message": "查詢請用 80 字以內的名稱或代號"}}, {}, "invalid_args"
        res = dispatch_aunt_tool(tool_name, args, db_path=db_path)
        is_err = bool(res.get("error"))
        text_out = str(res.get("text") or res.get("error") or "")
        return (
            200,
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": text_out}],
                    **({"isError": True} if is_err else {}),
                },
            },
            {},
            f"tools/call:{tool_name}",
        )

    return (
        200,
        {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}},
        {},
        "unknown",
    )


def make_http_handler(
    *,
    expected_token: str,
    db_path: Path | str = DEFAULT_PUBLIC_DB,
    rate_limiter: SlidingWindowRateLimiter | None = None,
    auth_fail_limiter: SlidingWindowRateLimiter | None = None,
    audit_logger: AuditLogger | None = None,
):
    limiter = rate_limiter or SlidingWindowRateLimiter()
    fail_limiter = auth_fail_limiter or SlidingWindowRateLimiter(
        max_requests=DEFAULT_AUTH_FAIL_MAX,
        window_seconds=DEFAULT_AUTH_FAIL_WINDOW_S,
    )
    auditor = audit_logger if audit_logger is not None else AuditLogger()

    class AuntMcpHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = REQUEST_TIMEOUT_S

        def log_message(self, fmt: str, *args: Any) -> None:
            return  # 靜音預設 stderr log，統一交由脫敏後的 AuditLogger

        def _client_ip(self) -> str:
            return str(self.client_address[0]) if self.client_address else "unknown"

        def _send_bytes(
            self,
            status: int,
            body: bytes,
            *,
            content_type: str = "application/json; charset=utf-8",
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            self.send_response(status)
            # 每條連線由一個 worker 負責。回應後釋放名額，MCP 會話不依賴 TCP 連線。
            self.close_connection = True
            self.send_header("Connection", "close")
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            for hk, hv in (extra_headers or {}).items():
                self.send_header(hk, hv)
            self.end_headers()
            if body:
                self.wfile.write(body)
            if self.command == "POST" and status >= 400:
                # Windows 若帶著未讀本文關閉 socket，已送出的 401/429 可能變成 10053。
                # 先送 FIN，再限時丟棄尾端資料。拒絕路徑不解析本文，也不等待下一個請求。
                try:
                    self.connection.shutdown(socket.SHUT_WR)
                    deadline = time.monotonic() + 0.15
                    budget = MAX_POST_BYTES
                    while budget and (remaining := deadline - time.monotonic()) > 0:
                        self.connection.settimeout(remaining)
                        chunk = self.connection.recv(min(8192, budget))
                        if not chunk:
                            break
                        budget -= len(chunk)
                except OSError:
                    pass

        def _send_json(self, status: int, obj: dict[str, Any], *, extra_headers: dict[str, str] | None = None) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self._send_bytes(status, raw, extra_headers=extra_headers)

        def _check_auth_and_rate(self, path_route: str) -> tuple[bool, int]:
            ip = self._client_ip()
            if not _is_safe_origin(self.headers.get("Origin")):
                auditor.write({"ip": ip, "route": path_route, "status": 403, "auth": "bad_origin"})
                self._send_json(403, {"error": "Forbidden Origin"})
                return False, 403
            if not verify_bearer_token(self.headers.get("Authorization"), expected_token):
                fail_ok, fail_retry = fail_limiter.allow(ip)
                if not fail_ok:
                    auditor.write({"ip": ip, "route": path_route, "status": 429, "auth": "denied", "rate_limited": True})
                    self._send_json(
                        429,
                        {"error": f"驗證失敗次數過多，請等 {fail_retry} 秒再試"},
                        extra_headers={"Retry-After": str(fail_retry)},
                    )
                    return False, 429
                auditor.write({"ip": ip, "route": path_route, "status": 401, "auth": "denied"})
                self._send_json(
                    401,
                    {"error": "Unauthorized: missing or invalid Bearer token"},
                    extra_headers={"WWW-Authenticate": 'Bearer realm="uanalyze-aunt-mcp"'},
                )
                return False, 401
            allowed, retry_after = limiter.allow(ip)
            if not allowed:
                auditor.write({"ip": ip, "route": path_route, "status": 429, "auth": "ok", "rate_limited": True})
                self._send_json(
                    429,
                    {"error": f"查詢太頻繁，請等 {retry_after} 秒再查"},
                    extra_headers={"Retry-After": str(retry_after)},
                )
                return False, 429
            return True, 200

        def do_GET(self) -> None:  # noqa: N802
            route = urllib.parse.urlsplit(self.path).path.rstrip("/") or "/"
            if route == "/health":
                self._send_json(200, {"ok": True, "service": "uanalyze-aunt-http-mcp"})
                return
            if route == "/mcp":
                ok, _ = self._check_auth_and_rate(route)
                if not ok:
                    return
                # Streamable HTTP：未啟用伺服器主動推播 SSE 流時依規格回 405
                self._send_json(405, {"error": "Method Not Allowed: use POST /mcp"}, extra_headers={"Allow": "POST, DELETE"})
                return
            self._send_json(404, {"error": "Not Found"})

        def do_DELETE(self) -> None:  # noqa: N802
            route = urllib.parse.urlsplit(self.path).path.rstrip("/") or "/"
            if route != "/mcp":
                self._send_json(404, {"error": "Not Found"})
                return
            ok, _ = self._check_auth_and_rate(route)
            if not ok:
                return
            auditor.write({"ip": self._client_ip(), "route": route, "method": "DELETE", "status": 200, "auth": "ok"})
            self._send_json(200, {"ok": True})

        def _read_body(self) -> bytes:
            lengths = self.headers.get_all("Content-Length", [])
            encodings = self.headers.get_all("Transfer-Encoding", [])
            if not encodings:
                if len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdigit():
                    raise ValueError
                size = int(lengths[0])
                if size > MAX_POST_BYTES:
                    raise OverflowError
                data = self.rfile.read(size)
                if not size or len(data) != size:
                    raise ValueError
                return data
            if lengths or len(encodings) != 1 or encodings[0].lower().strip() != "chunked":
                raise ValueError
            # 僅接受單一分塊編碼；同時限制解碼總量與分塊數，不接受擴充與尾端欄位。
            body = bytearray()
            for _ in range(1024):
                line = self.rfile.readline(24)
                if not line.endswith(b"\r\n") or not line[:-2] or line[:-2].strip(b"0123456789abcdefABCDEF"):
                    raise ValueError
                size = int(line[:-2], 16)
                if len(body) + size > MAX_POST_BYTES:
                    raise OverflowError
                chunk = self.rfile.read(size)
                if len(chunk) != size or self.rfile.read(2) != b"\r\n":
                    raise ValueError
                if size == 0:
                    return bytes(body)
                body.extend(chunk)
            raise OverflowError

        def do_POST(self) -> None:  # noqa: N802
            t0 = time.monotonic()
            route = urllib.parse.urlsplit(self.path).path.rstrip("/") or "/"
            if route != "/mcp":
                self._send_json(404, {"error": "Not Found"})
                return
            ok, _ = self._check_auth_and_rate(route)
            if not ok:
                return
            try:
                raw = self._read_body()
            except (ValueError, OverflowError) as exc:
                self._send_json(413 if isinstance(exc, OverflowError) else 400, {"error": "Invalid request body"})
                return
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                self._send_json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
                return

            status, resp_obj, extra_hdrs, tag = process_mcp_jsonrpc(
                payload,
                db_path=db_path,
                session_id=self.headers.get("MCP-Session-Id"),
            )
            ms = round((time.monotonic() - t0) * 1000, 1)
            auditor.write({
                "ip": self._client_ip(),
                "route": route,
                "method": "POST",
                "rpc": tag,
                "status": status,
                "auth": "ok",
                "ms": ms,
            })
            if resp_obj is None:
                self._send_bytes(status, b"", extra_headers=extra_hdrs)
            else:
                self._send_json(status, resp_obj, extra_headers=extra_hdrs)

    return AuntMcpHandler


class BoundedAuntServer(http.server.ThreadingHTTPServer):
    """滿載時在建立執行緒前回應，避免堆積等鎖的查詢。"""

    max_workers = 8

    def __init__(self, *args, **kwargs):
        self.slots = threading.BoundedSemaphore(self.max_workers)
        super().__init__(*args, **kwargs)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            try:
                body = "服務忙線，請稍後再試。".encode()
                request.settimeout(0.5)
                request.sendall(b"HTTP/1.1 503 Service Unavailable\r\nConnection: close\r\n"
                                b"Content-Type: text/plain; charset=utf-8\r\nRetry-After: 2\r\n"
                                + f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
            except OSError:
                pass
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


def check_runtime() -> None:
    """換版後可獨立執行，不讀取權杖、開埠或開啟資料庫。"""
    from inspect import signature
    from .sources import MarketSource

    try:
        signature(MarketSource.day).bind(None, "per", "sii", None, revised=True, validate_report=None)
    except TypeError as exc:
        raise RuntimeError("sources.py 版本不相容，請確認六個檔案皆來自同一版 PR") from exc
    from . import aunt_reconcile, card  # noqa: F401  同時確認延遲載入的模組可用


def create_server(
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    expected_token: str,
    db_path: Path | str = DEFAULT_PUBLIC_DB,
    rate_limit_max: int = DEFAULT_RATE_LIMIT_MAX,
    rate_limit_window_s: float = DEFAULT_RATE_LIMIT_WINDOW_S,
    auth_fail_max: int = DEFAULT_AUTH_FAIL_MAX,
    auth_fail_window_s: float = DEFAULT_AUTH_FAIL_WINDOW_S,
    audit_log_path: Path | None = DEFAULT_AUDIT_LOG,
) -> http.server.ThreadingHTTPServer:
    if not expected_token or len(expected_token) < MIN_TOKEN_LEN:
        raise ValueError(f"必須設定環境變數 {TOKEN_ENV_VAR}（至少 {MIN_TOKEN_LEN} 字元高強度隨機權杖）")
    check_runtime()
    limiter = SlidingWindowRateLimiter(max_requests=rate_limit_max, window_seconds=rate_limit_window_s)
    fail_limiter = SlidingWindowRateLimiter(max_requests=auth_fail_max, window_seconds=auth_fail_window_s)
    auditor = AuditLogger(audit_log_path)
    handler = make_http_handler(
        expected_token=expected_token,
        db_path=db_path,
        rate_limiter=limiter,
        auth_fail_limiter=fail_limiter,
        audit_logger=auditor,
    )
    return BoundedAuntServer((host, int(port)), handler)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="啟動 UAnalyze 阿姨版唯讀 Streamable HTTP MCP 入口（預設僅綁 127.0.0.1）")
    ap.add_argument("--host", default=DEFAULT_HOST, help=f"監聽位址（預設 {DEFAULT_HOST}，對外請經由 Tailscale Serve 代理）")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"監聽埠號（預設 {DEFAULT_PORT}）")
    ap.add_argument("--db", default=str(DEFAULT_PUBLIC_DB), help="純公開唯讀資料庫路徑（預設 private/data/aunt_public.db）")
    ap.add_argument("--rate-limit", type=int, default=DEFAULT_RATE_LIMIT_MAX, help=f"每分鐘每 IP 上限次數（預設 {DEFAULT_RATE_LIMIT_MAX}）")
    ap.add_argument("--audit-log", default=str(DEFAULT_AUDIT_LOG), help="稽核紀錄檔路徑")
    args = ap.parse_args(argv)

    token = os.environ.get(TOKEN_ENV_VAR, "").strip()
    if len(token) < MIN_TOKEN_LEN:
        print(
            f"[ERROR] 拒絕啟動：未設定環境變數 {TOKEN_ENV_VAR} 或長度不足 {MIN_TOKEN_LEN} 字元。\n"
            f"請先在目前終端機設定高強度隨機權杖，例如：\n"
            f'  $env:{TOKEN_ENV_VAR} = [Convert]::ToBase64String((1..24 | ForEach-Object {{ Get-Random -Max 256 }}))',
            file=sys.stderr,
        )
        return 2

    if args.host not in ("127.0.0.1", "localhost", "::1"):
        print(
            f"[WARN] 您指定了非本機位址 {args.host}。強烈建議維持 127.0.0.1 並透過 Tailscale Serve 代理 + ACL 限單一連接埠。",
            file=sys.stderr,
        )

    db_p = Path(args.db)
    server = create_server(
        host=args.host,
        port=args.port,
        expected_token=token,
        db_path=db_p,
        rate_limit_max=args.rate_limit,
        audit_log_path=Path(args.audit_log),
    )
    print("============================================================")
    print(" UAnalyze 阿姨版唯讀 Streamable HTTP MCP 已啟動")
    print(f" 監聽端點：http://{args.host}:{args.port}/mcp")
    print(f" 資料庫（唯讀）：{db_p}（存在：{db_p.exists()}）")
    print(f" 白名單工具數：{len(AUNT_TOOLS)} 支｜限速：{args.rate_limit} 次/分鐘｜Bearer Token：已啟用（不顯示）")
    print(" 按 Ctrl+C 停止服務。")
    print("============================================================")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止 UAnalyze 阿姨版 MCP 入口。")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
