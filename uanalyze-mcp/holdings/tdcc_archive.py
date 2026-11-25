"""TDCC 集保股權分散表（opendata id=1-5）每週全市場自動存檔與本機累積器。

背景：
- 集保結算所免費開放資料 `https://opendata.tdcc.com.tw/getOD.ashx?id=1-5` 每次僅提供「最新一期（每週五）」全市場 1～17 級完整分級 CSV，
  隔週六清晨即會被新期覆蓋；官網 `qryStock` 亦僅留存最近約 51 週。
- `market.db` 的 `tdcc` 表僅保留濃縮欄位（big400_pct、big1000_pct、holders）。本模組同步將原始完整 CSV 以 gzip 壓縮歸檔至
  `private/data/tdcc_snapshots/tdcc_1-5_{YYYYMMDD}.csv.gz` 並維護 `manifest.json`，完整無損保留全市場 1～17 級人數與股數，
  同時 upsert 至 `market.db` 的 `tdcc` 表。

用法（在 uanalyze-mcp 資料夾）：
  python -X utf8 -m holdings.tdcc_archive           # 抓最新一期 → 壓縮歸檔並同步 market.db
  python -X utf8 -m holdings.tdcc_archive --list    # 零網路列出本機已累積期別與摘要
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import gzip
import hashlib
import io
import json
import sys
from pathlib import Path
from typing import Any

from .portfolio import PRIVATE
from .sources import MarketSource, TDCC_1_5, parse_tdcc
from .store import Store

DEFAULT_ARCHIVE_DIR = PRIVATE / "data" / "tdcc_snapshots"
MANIFEST_NAME = "manifest.json"


def extract_tdcc_date(raw: bytes) -> str:
    """從 TDCC id=1-5 原始 CSV 取出資料日期（YYYY-MM-DD）；空白或格式異常則拋出 ValueError。"""
    text = raw.decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames or "資料日期" not in reader.fieldnames or "證券代號" not in reader.fieldnames:
        raise ValueError("TDCC CSV 缺少必要欄位（資料日期／證券代號）")
    dates: set[str] = set()
    for r in reader:
        d = (r.get("資料日期") or "").strip()
        if len(d) == 8 and d.isdigit():
            dates.add(f"{d[:4]}-{d[4:6]}-{d[6:]}")
            if len(dates) > 1:
                break
    if not dates:
        raise ValueError("TDCC CSV 查無有效資料日期")
    # 一般整份 CSV 皆為同一期；若出現多日取最新一日作主檔名
    return max(dates)


def _load_manifest(archive_dir: Path) -> dict[str, Any]:
    mf = archive_dir / MANIFEST_NAME
    if mf.exists():
        try:
            data = json.loads(mf.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("snapshots"), dict):
                return data
        except (OSError, json.JSONDecodeError):
            pass
    return {"source": TDCC_1_5, "snapshots": {}}


def _save_manifest(archive_dir: Path, manifest: dict[str, Any]) -> None:
    archive_dir.mkdir(parents=True, exist_ok=True)
    mf = archive_dir / MANIFEST_NAME
    tmp = mf.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(mf)


def archive_tdcc_snapshot(
    raw: bytes,
    archive_dir: Path = DEFAULT_ARCHIVE_DIR,
    *,
    src: str = TDCC_1_5,
    store: Store | None = None,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """將 TDCC 原始位元組壓縮存檔、更新 manifest.json，並選擇性寫入 market.db 的 tdcc 表（離線可測）。"""
    if not raw or not raw.strip():
        raise ValueError("TDCC 原始資料為空")

    data_date = extract_tdcc_date(raw)
    parsed = parse_tdcc(raw, None, src)
    if not parsed:
        raise ValueError(f"TDCC {data_date} 解析出 0 筆股票資料，中止存檔")

    raw_sha = hashlib.sha256(raw).hexdigest()
    raw_lines = raw.count(b"\n")
    ymd_str = data_date.replace("-", "")
    fname = f"tdcc_1-5_{ymd_str}.csv.gz"
    archive_dir = Path(archive_dir)
    archive_dir.mkdir(parents=True, exist_ok=True)
    target = archive_dir / fname

    status = "archived"
    if target.exists():
        try:
            existing_sha = hashlib.sha256(gzip.decompress(target.read_bytes())).hexdigest()
        except OSError:
            existing_sha = ""
        if existing_sha == raw_sha:
            status = "unchanged"
        else:
            status = "updated"

    if status != "unchanged":
        tmp = target.with_suffix(".gz.tmp")
        with gzip.open(tmp, "wb", compresslevel=6) as gz:
            gz.write(raw)
        tmp.replace(target)

    gz_bytes = target.stat().st_size
    archived_at = now_iso or dt.datetime.now().isoformat(timespec="seconds")

    manifest = _load_manifest(archive_dir)
    manifest["updated_at"] = archived_at
    manifest["snapshots"][data_date] = {
        "date": data_date,
        "file": fname,
        "codes": len(parsed),
        "csv_lines": raw_lines,
        "raw_bytes": len(raw),
        "gz_bytes": gz_bytes,
        "sha256": raw_sha,
        "archived_at": archived_at,
        "src": src,
    }
    _save_manifest(archive_dir, manifest)

    db_rows = 0
    if store is not None:
        db_rows = store.upsert("tdcc", parsed)
        store.mark("tdcc_archive", "all", data_date, db_rows)

    return {
        "status": status,
        "date": data_date,
        "file": str(target),
        "codes": len(parsed),
        "csv_lines": raw_lines,
        "raw_bytes": len(raw),
        "gz_bytes": gz_bytes,
        "sha256": raw_sha,
        "db_rows": db_rows,
        "total_weeks_archived": len(manifest["snapshots"]),
    }


def fetch_and_archive(
    *,
    store: Store | None = None,
    src: MarketSource | None = None,
    archive_dir: Path = DEFAULT_ARCHIVE_DIR,
    force_refresh: bool = True,
) -> dict[str, Any]:
    """抓取最新官方 TDCC id=1-5 全市場 CSV 並執行壓縮歸檔與資料庫更新。"""
    src = src or MarketSource()
    store = store if store is not None else Store()
    ttl = 0 if force_refresh else 12 * 3600
    raw = src.tdcc_raw(ttl=ttl)
    return archive_tdcc_snapshot(raw, archive_dir=archive_dir, src=TDCC_1_5, store=store)


def list_archived_snapshots(archive_dir: Path = DEFAULT_ARCHIVE_DIR) -> dict[str, Any]:
    """列出本機已歸檔的所有 TDCC 週頻快照。"""
    archive_dir = Path(archive_dir)
    manifest = _load_manifest(archive_dir)
    snaps = [manifest["snapshots"][k] for k in sorted(manifest["snapshots"])]
    total_gz = sum(int(s.get("gz_bytes") or 0) for s in snaps)
    return {
        "archive_dir": str(archive_dir),
        "weeks": len(snaps),
        "first_date": snaps[0]["date"] if snaps else None,
        "last_date": snaps[-1]["date"] if snaps else None,
        "total_gz_kb": round(total_gz / 1024.0, 1),
        "snapshots": snaps,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="TDCC 集保股權分散表（全市場 1～17 級）每週自動存檔")
    ap.add_argument("--list", action="store_true", help="只列出本機已存檔期別，不連網")
    ap.add_argument("--use-cache", action="store_true", help="允許讀取 12 小時內本機快取（預設強制向官方取最新）")
    ap.add_argument("--no-db", action="store_true", help="只存壓縮檔與 manifest，不寫入 market.db")
    ap.add_argument("--archive-dir", default=str(DEFAULT_ARCHIVE_DIR), help="自訂歸檔目錄")
    ap.add_argument("--format", choices=["text", "json"], default="text")
    a = ap.parse_args(argv)

    adir = Path(a.archive_dir)
    if a.list:
        info = list_archived_snapshots(adir)
        if a.format == "json":
            print(json.dumps(info, ensure_ascii=False, indent=2))
        else:
            print(f"# TDCC 集保每週歸檔清冊：{info['weeks']} 週（{info['first_date'] or '無'} ～ {info['last_date'] or '無'}），總容量 {info['total_gz_kb']} KB")
            for s in info["snapshots"][-10:]:
                print(f"- {s['date']}：{s['file']}（{s['codes']} 檔，壓縮後 {round(s['gz_bytes']/1024, 1)} KB）")
        return 0

    store = None if a.no_db else Store()
    res = fetch_and_archive(store=store, archive_dir=adir, force_refresh=not a.use_cache)
    if a.format == "json":
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(
            f"[TDCC 歸檔 {res['status']}] 期別 {res['date']} | {res['codes']} 檔 | "
            f"壓縮檔 {round(res['gz_bytes']/1024, 1)} KB（原 {round(res['raw_bytes']/1024, 1)} KB）| "
            f"寫入 DB {res['db_rows']} 筆 | 累計 {res['total_weeks_archived']} 週"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
