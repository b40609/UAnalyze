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
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
ENV_PATH = REPO_ROOT / ".env"

# 各鍵由誰讀（給 .env.example 與 `python -m app_config` 對照用；不含任何值）
KNOWN_KEYS: dict[str, str] = {
    "TELEGRAM_BOT_TOKEN": "holdings/notify.py：盤後例外推播",
    "TELEGRAM_CHAT_ID": "holdings/notify.py：盤後例外推播",
    "TELEGRAM_CREDENTIAL_SOURCE": "app_config.py：上面兩個沒設定時，改從這個路徑的 .env 借（共用另一個專案的 Bot）",
    "NOTIFY_QUIET_HOURS": "holdings/notify.py：推播靜音時段（選用）",
    "OPENCIO_SEC_CONTACT": "public_data.py：SEC EDGAR 要求 User-Agent 帶聯絡信箱，沒設會被 403",
    "OPENCIO_PUBLIC_MIN_INTERVAL": "public_data.py：公開資料同主機最小請求間隔（秒）",
    "GEMINI_API_KEY": "holdings/debate.py：紅藍軍思辨（選用）",
    "UANALYZE_REMOTE_ENABLED": "uanalyze_client.py：優分析遠端存取總開關，預設 0",
    "UANALYZE_TOKEN": "uanalyze_client.py（總開關開啟時才會用到）",
    "UANALYZE_API_BASE": "uanalyze_client.py",
    "UANALYZE_GIDP_TOKEN": "uanalyze_client.py（已停用的殘留端點）",
    "UANALYZE_MIN_INTERVAL": "uanalyze_client.py：優分析請求最小間隔（秒，選用）",
    "UANALYZE_PROXY": "早期設定留下的鍵，目前沒有程式在讀（登記在這裡只是避免被當成打錯的鍵）",
}

# 借用另一個專案 .env 的 Telegram 設定：來源檔的鍵 → 這邊要補的鍵。只借這兩個，來源檔其他鍵一律不碰。
CREDENTIAL_SOURCE_KEY = "TELEGRAM_CREDENTIAL_SOURCE"
_SOURCE_TOKEN_KEY = "TELEGRAM_BOT_TOKEN"
_SOURCE_USERS_KEY = "TELEGRAM_ALLOWED_USER_IDS"

_loaded_from: Path | None = None
_loaded_keys: list[str] = []
_borrowed_keys: list[str] = []
_wincred_keys: list[str] = []

# 允許從 Windows Credential Manager（UAnalyze/secret/<key>）補讀之高敏金鑰
WINCRED_SECRET_KEYS: tuple[str, ...] = (
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_CHAT_ID",
    "GEMINI_API_KEY",
    "UANALYZE_TOKEN",
)


def _load_from_wincred(applied: list[str]) -> list[str]:
    """從 Windows Credential Manager（UAnalyze/secret/<key>）補讀 `.env` 與環境變數皆未設定之高敏鍵。

    - 嚴格遵守第 8 行規則：行程原本就存在的環境變數（含刻意設成的空字串）一律絕不覆寫。
    - 載入順序：行程環境變數 > `.env` > Windows Credential Manager > 借用來源，確保改 `.env` 立即生效。
    - 僅當 UANALYZE_WINCRED != '0' 且非測試行程（或顯式設為 '1'）時啟用；失敗安全略過、絕不印值。
    """
    flag = os.getenv("UANALYZE_WINCRED", "").strip()
    if flag == "0":
        return []
    if _under_test() and flag != "1":
        return []
    try:
        from holdings.win_security import is_windows, win_cred_read
    except Exception:
        return []
    if not is_windows():
        return []
    loaded: list[str] = []
    for k in WINCRED_SECRET_KEYS:
        if k in os.environ:
            # 只有本次從 .env 剛讀入的空白佔位列才允許補位；行程原本就有的環境變數（含空字串）絕不動
            if not (k in applied and not os.environ[k].strip()):
                continue
        val = win_cred_read(k)
        if val is not None and val.strip():
            os.environ[k] = val.strip()
            loaded.append(k)
    return loaded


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


def _borrow_telegram_credentials(applied: list[str]) -> list[str]:
    """`TELEGRAM_BOT_TOKEN`／`TELEGRAM_CHAT_ID` 還沒設定時，從 `TELEGRAM_CREDENTIAL_SOURCE` 指到的 .env 補上。

    - 「還沒設定」＝行程環境沒有這個鍵，或是這次從自己的 .env 載進來但值是空的（照 .env.example 留的空白列）。
      行程原本就有的環境變數（含空字串）一律不動。
    - 對象取來源檔 `TELEGRAM_ALLOWED_USER_IDS` 逗號分隔的第一筆，而且必須是數字（個人或群組 id）。
    - 只在記憶體裡傳遞，不寫回任何檔案、不印出任何值；回傳補上的鍵名。
    """
    def unset(key: str) -> bool:
        if key not in os.environ:
            return True
        return key in applied and not os.environ[key].strip()

    need_token, need_chat = unset("TELEGRAM_BOT_TOKEN"), unset("TELEGRAM_CHAT_ID")
    if not (need_token or need_chat):
        return []
    src = os.environ.get(CREDENTIAL_SOURCE_KEY, "").strip()
    if not src:
        return []
    try:
        src_path = Path(src)
        if src_path.is_symlink() or not src_path.is_file():
            return []
        if src_path.stat().st_size > 64 * 1024:
            return []
        pairs = parse_env_text(src_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return []
    borrowed: list[str] = []
    token = pairs.get(_SOURCE_TOKEN_KEY, "").strip()
    if need_token and token:
        os.environ["TELEGRAM_BOT_TOKEN"] = token
        borrowed.append("TELEGRAM_BOT_TOKEN")
    first_user = pairs.get(_SOURCE_USERS_KEY, "").split(",")[0].strip()
    if need_chat and re.fullmatch(r"-?[0-9]+", first_user):
        os.environ["TELEGRAM_CHAT_ID"] = first_user
        borrowed.append("TELEGRAM_CHAT_ID")
    return borrowed


# 僅對公開資料與研究路徑提供別名。遠端授權、憑證與測試隔離開關維持原契約。
PUBLIC_SETTINGS = {"DB_PATH", "US_DB_PATH", "TAIFEX_DB_PATH", "TRIAL_LEDGER",
                   "SEC_CONTACT", "PUBLIC_MIN_INTERVAL"}


def public_setting(name: str, default: str = "") -> str:
    if name not in PUBLIC_SETTINGS:
        raise ValueError(name)
    return os.getenv("OPENCIO_" + name, os.getenv("UANALYZE_" + name, default))


def load_env(path: Path | None = None, *, force: bool = False) -> list[str]:
    """把 `.env` 與 Windows Credential Manager（選用補位）的鍵灌進 os.environ（不覆寫既有值），回傳這次實際設定的鍵名。"""
    global _loaded_from, _loaded_keys, _borrowed_keys, _wincred_keys
    flag = os.getenv("UANALYZE_DOTENV", "").strip()
    if flag == "0":
        return []
    if _under_test() and flag != "1" and not force:
        return []
    p = Path(path) if path else ENV_PATH
    if _loaded_from == p and not force:
        return list(_loaded_keys)
    applied: list[str] = []
    if p.exists():
        try:
            pairs = parse_env_text(p.read_text(encoding="utf-8-sig"))
        except OSError:
            pairs = {}
        # 行程設定優先於檔案，即使行程仍使用舊鍵。
        for name in PUBLIC_SETTINGS:
            if "UANALYZE_" + name in os.environ:
                pairs.pop("OPENCIO_" + name, None)
        for k, v in pairs.items():
            if k not in os.environ:
                os.environ[k] = v
                applied.append(k)
    _wincred_keys = _load_from_wincred(applied)
    for k in _wincred_keys:
        if k not in applied:
            applied.append(k)
    _borrowed_keys = _borrow_telegram_credentials(applied)
    _loaded_from, _loaded_keys = p, applied
    return applied


def status(keys=None) -> dict[str, bool]:
    """各鍵目前有沒有值（只回 True／False）。"""
    def configured(key: str) -> bool:
        name = key.removeprefix("OPENCIO_")
        if name != key and name in PUBLIC_SETTINGS:
            return bool(public_setting(name).strip())
        return bool(os.getenv(key, "").strip())

    return {k: configured(k) for k in (keys or KNOWN_KEYS)}


def main(argv=None) -> int:
    load_env()
    print(f".env：{'存在' if ENV_PATH.exists() else '不存在'}（{ENV_PATH}）")
    for k, has in status().items():
        print(f"- {k}：{'已設定' if has else '未設定'}｜{KNOWN_KEYS[k]}")
    src = os.environ.get(CREDENTIAL_SOURCE_KEY, "").strip()
    if src:
        try:
            src_ok = Path(src).is_file()
        except (OSError, ValueError):
            src_ok = False
        print(f"{CREDENTIAL_SOURCE_KEY} 指到的檔案：{'存在' if src_ok else '不存在'}；"
              f"這次從它補上的鍵：{'、'.join(_borrowed_keys) if _borrowed_keys else '無'}")
    print(f"Windows Credential Manager 這次補上的鍵：{'、'.join(_wincred_keys) if _wincred_keys else '無'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
