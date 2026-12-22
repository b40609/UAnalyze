"""FRED 官方 API（series/observations）共用抓取與解析。

金鑰只讀環境變數 FRED_API_KEY；沒有金鑰就不連線，由呼叫端記成缺資料、不計分。
官方 API 只接受把金鑰放在網址參數，因此含金鑰的網址只存在 fetch_observations 內，
例外訊息只留類別或 HTTP 狀態碼，不帶網址，避免金鑰流進快照或紀錄。
文件：https://fred.stlouisfed.org/docs/api/fred/series_observations.html
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request

from . import snapshot_provenance as prov

API_KEY_ENV = "FRED_API_KEY"
OBSERVATIONS_URL = "https://api.stlouisfed.org/fred/series/observations"
USER_AGENT = "UAnalyze/6.0 (+local-research)"
MAX_RESPONSE_BYTES = 10 * 1024 * 1024
HISTORY_DAYS = 3 * 366  # 最長的計算窗口是 24 期週資料，三年綽綽有餘


class FredApiError(RuntimeError):
    """訊息保證不含金鑰與完整網址。"""


def observations_url(series_id: str) -> str:
    """不含金鑰的查詢網址。"""
    start = (dt.date.today() - dt.timedelta(days=HISTORY_DAYS)).isoformat()
    return OBSERVATIONS_URL + "?" + urllib.parse.urlencode(
        {"series_id": series_id, "file_type": "json", "sort_order": "asc", "observation_start": start})


def fetch_observations(series_id: str, timeout: float = 10.0) -> bytes:
    key = os.environ.get(API_KEY_ENV, "").strip()
    if not key:
        raise FredApiError(f"未設定環境變數 {API_KEY_ENV}，略過 FRED")
    if not re.fullmatch(r"[a-z0-9]{32}", key):
        raise FredApiError(f"環境變數 {API_KEY_ENV} 格式不符（應為 32 碼小寫英數字）")
    req = urllib.request.Request(
        observations_url(series_id) + "&" + urllib.parse.urlencode({"api_key": key}),
        headers={"User-Agent": USER_AGENT},
    )
    failure = ""
    data = b""
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as e:
        failure = f"FRED API 回應 HTTP {e.code}"
    except Exception as e:
        failure = f"FRED API 連線失敗（{type(e).__name__}）"
    if failure:  # 在 except 之外拋出，不把原例外（可能含網址）串進來
        raise FredApiError(failure)
    if len(data) > MAX_RESPONSE_BYTES:
        raise FredApiError(f"FRED API 回應超過 {MAX_RESPONSE_BYTES} 位元組上限")
    return data


def parse_observations(raw: bytes) -> list[tuple[str, float]]:
    """解析 JSON 觀測值，濾掉 "." 缺值與非有限數，依日期遞增。格式不符回空清單。"""
    try:
        obs = json.loads(raw.decode("utf-8-sig"))["observations"]
    except (ValueError, KeyError, TypeError):
        return []
    pts: list[tuple[str, float]] = []
    for o in obs if isinstance(obs, list) else []:
        if not isinstance(o, dict):
            continue
        d = str(o.get("date") or "")
        try:
            dt.date.fromisoformat(d)
            v = prov.finite(float(o["value"]))
        except (KeyError, TypeError, ValueError):
            continue
        if v is not None:
            pts.append((d, v))
    return sorted(pts)
