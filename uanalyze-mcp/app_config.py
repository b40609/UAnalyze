"""單一設定載入點：全專案只有這裡解析 repo 根目錄的 `.env`（UA-X-02）。

為什麼需要：排程只執行 `pwsh -File run_daily.ps1`，Windows 的 User／Machine 環境變數都沒有設定；
過去只有 `server.js` 與 `uanalyze_client.py` 會讀 `.env`，所以 `python -m holdings.*` 這條路永遠拿不到
推播與 SEC 聯絡資訊，同一份 `.env` 從不同入口進來效果不同。

規則：
- 不覆寫行程裡已經存在的環境變數（含空字串）：排程或測試明確指定的值優先。
- 測試行程（已載入 unittest 或 pytest）預設不讀 `.env`，維持全離線、不會誤用真實推播管道；
  要強制讀取設 `UANALYZE_DOTENV=1`，要強制不讀設 `UANALYZE_DOTENV=0`。
- 只回報鍵名，不印出、不回傳任何值。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
ENV_PATH = REPO_ROOT / ".env"

# 各鍵由誰讀（給 .env.example 與 `python -m app_config` 對照用；不含任何值）
KNOWN_KEYS: dict[str, str] = {
    "TELEGRAM_BOT_TOKEN": "holdings/notify.py：盤後例外推播",
    "TELEGRAM_CHAT_ID": "holdings/notify.py：盤後例外推播",
    "UANALYZE_SEC_CONTACT": "public_data.py：SEC EDGAR 要求 User-Agent 帶聯絡信箱，沒設會被 403",
    "UANALYZE_PUBLIC_MIN_INTERVAL": "public_data.py：公開資料同主機最小請求間隔（秒）",
    "GEMINI_API_KEY": "holdings/debate.py：紅藍軍思辨（選用）",
    "UANALYZE_REMOTE_ENABLED": "uanalyze_client.py：優分析遠端存取總開關，預設 0",
    "UANALYZE_TOKEN": "uanalyze_client.py（總開關開啟時才會用到）",
    "UANALYZE_API_BASE": "uanalyze_client.py",
    "UANALYZE_GIDP_TOKEN": "uanalyze_client.py（已停用的殘留端點）",
}

_loaded_from: Path | None = None
_loaded_keys: list[str] = []


def _under_test() -> bool:
    return "unittest" in sys.modules or "pytest" in sys.modules


def parse_env_text(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
            v = v[1:-1]
        if k:
            out[k] = v
    return out


def load_env(path: Path | None = None, *, force: bool = False) -> list[str]:
    """把 `.env` 的鍵灌進 os.environ（不覆寫既有值），回傳這次實際設定的鍵名。可重複呼叫。"""
    global _loaded_from, _loaded_keys
    flag = os.getenv("UANALYZE_DOTENV", "").strip()
    if flag == "0":
        return []
    if _under_test() and flag != "1" and not force:
        return []
    p = Path(path) if path else ENV_PATH
    if _loaded_from == p and not force:
        return list(_loaded_keys)
    if not p.exists():
        _loaded_from, _loaded_keys = p, []
        return []
    try:
        pairs = parse_env_text(p.read_text(encoding="utf-8-sig"))
    except OSError:
        return []
    applied: list[str] = []
    for k, v in pairs.items():
        if k not in os.environ:
            os.environ[k] = v
            applied.append(k)
    _loaded_from, _loaded_keys = p, applied
    return applied


def status(keys=None) -> dict[str, bool]:
    """各鍵目前有沒有值（只回 True／False）。"""
    return {k: bool(os.getenv(k, "").strip()) for k in (keys or KNOWN_KEYS)}


def main(argv=None) -> int:
    load_env()
    print(f".env：{'存在' if ENV_PATH.exists() else '不存在'}（{ENV_PATH}）")
    for k, has in status().items():
        print(f"- {k}：{'已設定' if has else '未設定'}｜{KNOWN_KEYS[k]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
