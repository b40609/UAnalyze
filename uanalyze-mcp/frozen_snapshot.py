"""路線 B1 凍結程式快照：把 private/（不進版控）裡實際在跑的 B1 程式，與 repo 內的凍結快照對照（A-06＋B-05 最小版）。

實際執行的程式在 `private/research/route_b1_monthly/`，整個 `private/` 被 .gitignore 忽略，改了沒有任何紀錄。
`frozen/route_b1/` 是進版控的快照，`MANIFEST.json` 記每個檔的內容雜湊（換行統一成 LF 後的 SHA-256）。

用法（repo 根目錄）：
    python -X utf8 uanalyze-mcp/frozen_snapshot.py --check     # 對照，不一致回 1
    python -X utf8 uanalyze-mcp/frozen_snapshot.py --update    # 改了實際程式之後，把快照與 MANIFEST 更新成現況（之後要 commit）
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
LIVE_DIR = REPO / "private" / "research" / "route_b1_monthly"
FROZEN_DIR = REPO / "frozen" / "route_b1"
MANIFEST = FROZEN_DIR / "MANIFEST.json"

# 前四支會影響名單與帳本（與 paper_tracker.FROZEN_CODE_FILES 相同），第五支是它們的離線測試
CODE_FILES: tuple[str, ...] = ("paper_tracker.py", "b1_monthly_lab.py", "b1_audit_and_engine.py", "fetch_b1_data.py")
EXTRA_FILES: tuple[str, ...] = ("test_paper_tracker.py",)


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    import os
    import tempfile
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def file_sha(p: Path) -> str | None:
    if p.is_symlink() or not p.is_file():
        return None
    return hashlib.sha256(p.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def combined_sha(files: dict[str, str | None]) -> str:
    """與 paper_tracker.code_fingerprint 相同的算法：寫進帳本的 code_sha256 可以直接跟這裡比。"""
    h = hashlib.sha256()
    for name in CODE_FILES:
        digest = files.get(name)
        h.update(f"{name}:{digest if digest else 'MISSING'}\n".encode())
    return h.hexdigest()[:16]


def snapshot(base: Path) -> dict[str, str | None]:
    return {name: file_sha(base / name) for name in CODE_FILES + EXTRA_FILES}


def check(live_dir: Path = LIVE_DIR, frozen_dir: Path = FROZEN_DIR, manifest_path: Path = MANIFEST) -> dict:
    """回傳 {ok, problems, live_present, code_sha256}。live 目錄不存在（例如另一台電腦）只檢查快照自身。"""
    problems: list[str] = []
    if manifest_path.is_symlink() or not manifest_path.is_file():
        return {"ok": False, "problems": [f"找不到 {manifest_path}"], "live_present": live_dir.exists(), "code_sha256": None}
    try:
        man = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError, ValueError) as e:
        return {"ok": False, "problems": [f"MANIFEST 損毀或無法解析：{e}"], "live_present": live_dir.exists(), "code_sha256": None}
    if not isinstance(man, dict):
        return {"ok": False, "problems": ["MANIFEST 格式錯誤（非 JSON 物件）"], "live_present": live_dir.exists(), "code_sha256": None}
    want: dict[str, str] = man.get("files") if isinstance(man.get("files"), dict) else {}
    if not want:
        problems.append("MANIFEST 缺少有效的 files 清單")
    frozen = snapshot(frozen_dir)
    for name, digest in want.items():
        if frozen.get(name) != digest:
            problems.append(f"快照檔 {name} 與 MANIFEST 不一致")
    if combined_sha(want) != man.get("code_sha256"):
        problems.append("MANIFEST 的 code_sha256 與各檔雜湊對不上")
    live_present = all((live_dir / n).exists() for n in CODE_FILES)
    if live_present:
        live = snapshot(live_dir)
        for name, digest in want.items():
            if live.get(name) != digest:
                problems.append(f"實際在跑的 {name} 與凍結快照不同（改過程式但沒更新快照）")
    return {"ok": not problems, "problems": problems, "live_present": live_present, "code_sha256": man.get("code_sha256")}


def update(live_dir: Path = LIVE_DIR, frozen_dir: Path = FROZEN_DIR, manifest_path: Path = MANIFEST,
           note: str = "") -> dict:
    frozen_dir.mkdir(parents=True, exist_ok=True)
    for name in CODE_FILES + EXTRA_FILES:
        src = live_dir / name
        if src.is_symlink() or not src.is_file():
            raise FileNotFoundError(src)
        _atomic_write_bytes(frozen_dir / name, src.read_bytes().replace(b"\r\n", b"\n"))
    files = snapshot(frozen_dir)
    prev = {}
    if not manifest_path.is_symlink() and manifest_path.is_file():
        try:
            loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                prev = loaded
        except (OSError, json.JSONDecodeError, UnicodeDecodeError, ValueError):
            prev = {}
    hist = list(prev.get("history") or []) if isinstance(prev.get("history"), list) else []
    new_sha = combined_sha(files)
    if prev.get("code_sha256") != new_sha:
        hist.append({"date": dt.date.today().isoformat(), "code_sha256": new_sha, "note": note})
    man = {
        "strategy_id": "B1_S5c_Frozen_v1",
        "spec_sha256": "edb22f0e49238925",
        "code_sha256": new_sha,
        "hash": "sha256，換行統一成 LF；code_sha256 是前四支的合併指紋取前 16 碼",
        "files": files,
        "history": hist,
    }
    manifest_bytes = (json.dumps(man, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
    _atomic_write_bytes(manifest_path, manifest_bytes)
    return man


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="路線 B1 凍結程式快照對照")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--update", action="store_true")
    ap.add_argument("--note", default="", help="搭配 --update：這次為什麼改")
    a = ap.parse_args(argv)
    if a.update:
        man = update(note=a.note)
        print(f"已更新快照：code_sha256={man['code_sha256']}（記得 commit frozen/route_b1/）")
        return 0
    res = check()
    print(f"凍結快照 code_sha256={res['code_sha256']}｜實際程式{'存在' if res['live_present'] else '不在這台（只檢查快照自身）'}"
          f"｜{'一致' if res['ok'] else '不一致'}")
    for p in res["problems"]:
        print(f"- {p}")
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
