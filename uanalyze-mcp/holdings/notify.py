"""盤後例外推播（Telegram）：只通知「今天有變化的持股」與同步異常，平時無變化不洗版。

設計原則：
- Token 與 Chat ID 只從環境變數讀取（TELEGRAM_BOT_TOKEN、TELEGRAM_CHAT_ID），不寫死、不印出。
- 未設定環境變數時直接靜默跳過（exit 0），不影響每日排程。
- 只傳送客觀事實提醒（不含個人資產總額／損益，不含任何買賣推介字眼）。

用法（在 uanalyze-mcp 目錄）：
  python -X utf8 -m holdings.notify --dry-run    # 離線預覽訊息文字（不送出）
  python -X utf8 -m holdings.notify              # 若環境變數齊全且有變化，送出 Telegram 通知
"""
from __future__ import annotations

import argparse
import json
import os
import ssl
import sys
import urllib.parse
import urllib.request
from pathlib import Path

from .build import OUT

MAX_ITEMS = 12


def format_message(data: dict) -> str | None:
    """從 dashboard data.json 組裝例外通知文字；沒有任何變化與異常時回傳 None。"""
    changes = data.get("changes") or []
    notice = data.get("ua_notice")
    if not changes and not notice:
        return None

    day = data.get("last_trading_day") or ""
    lines = [f"【UAnalyze 盤後異常追蹤】{day}"]
    if notice:
        lines.append(f"⚠️ 同步提示：{notice}")

    if changes:
        lines.append(f"\n📌 今日有變化（共 {len(changes)} 則）：")
        for a in changes[:MAX_ITEMS]:
            code = f" {a['code']}" if a.get("code") else ""
            lines.append(f"• {a['name']}{code}：{a['text']}")
        if len(changes) > MAX_ITEMS:
            lines.append(f"…其餘 {len(changes) - MAX_ITEMS} 則請開儀表板查看")

    rv = data.get("review") or {}
    xray = rv.get("xray") or {}
    if rv.get("buckets"):
        bm = {b["key"]: b for b in rv["buckets"]}
        lines.append(
            f"\n📊 組合快照：優先檢視 {bm.get('review', {}).get('count', 0)} 檔｜"
            f"緊盯 {bm.get('watch', {}).get('count', 0)} 檔｜"
            f"核心 {bm.get('core', {}).get('count', 0)} 檔｜"
            f"盲區 {bm.get('blind', {}).get('count', 0)} 檔"
        )
    if xray.get("enb_weighted"):
        lines.append(f"🔗 有效獨立押注：{xray['enb_weighted']} 檔（平均相關 {xray.get('avg_corr', '—')}）")

    lines.append("\n※ 純屬公開數據客觀提醒，非買賣建議。")
    return "\n".join(lines)


def send_telegram(text: str, token: str, chat_id: str, opener=None) -> dict:
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    body = urllib.parse.urlencode({"chat_id": chat_id, "text": text, "disable_web_page_preview": "true"}).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST")
    ctx = ssl.create_default_context()
    fn = opener or urllib.request.urlopen
    with fn(req, context=ctx, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="盤後異常變化 Telegram 推播")
    ap.add_argument("--data", default=str(OUT / "data.json"), help="儀表板 data.json 路徑")
    ap.add_argument("--dry-run", action="store_true", help="只印出推播內容，不對外發送")
    a = ap.parse_args(argv)

    fp = Path(a.data)
    if not fp.exists():
        print(f"找不到 {fp}，略過推播")
        return 0
    data = json.loads(fp.read_text(encoding="utf-8"))
    msg = format_message(data)
    if not msg:
        print("今天沒有異常變化或系統提醒，無需推播")
        return 0
    if a.dry_run:
        print(msg)
        return 0

    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        print("未設定 TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID，靜默略過推播")
        return 0
    res = send_telegram(msg, token, chat_id)
    print(f"Telegram 推播完成：ok={res.get('ok')}")
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
