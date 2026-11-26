"""holdings 套件：任何 `python -m holdings.*` 入口在這裡先經單一設定載入點讀 repo 根目錄 `.env`（UA-X-02）。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import app_config  # noqa: E402

app_config.load_env()
