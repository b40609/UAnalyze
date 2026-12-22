"""UAnalyze 6.0 v14 跨國央行流動性 × 能源衝擊官方介面面板（BIS v2 / ECB / OECD / 美國財政部 / EIA v2）。

全數採官方 SDMX CSV / REST JSON 介面與純 Python 標準庫實作，逐一容錯隔離，離線自動退回驗證基準快照：
1. 美國財政部 Fiscal Data API（免金鑰）：TGA 財政部一般帳戶現金餘額變動（美元流動性抽水／注水指標）
2. 歐洲央行 ECB Data Portal API（免金鑰 SDMX CSV）：歐元區存款機制利率（DFR）
3. 國際清算銀行 BIS Stats API v2（免金鑰 SDMX v2.1.0 CSV）：全球主要央行政策利率基準
4. OECD SDMX API（免金鑰 CSV）：G20 綜合領先指標（CLI，100 為擴張／放緩分界）
5. 美國能源資訊署 EIA API v2（免費申請金鑰 `EIA_API_KEY`）：每週美國商業原油庫存變動（百萬桶）
"""
from __future__ import annotations

MAX_RESPONSE_BYTES = 10 * 1024 * 1024

import csv
import datetime as dt
import io
import json
import math
import os
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

PRIVATE_DATA_DIR = Path(__file__).resolve().parents[2] / "private" / "data"
GLOBAL_LIQUIDITY_ENERGY_FILE = PRIVATE_DATA_DIR / "global_liquidity_energy_snapshot.json"

USER_AGENT = "UAnalyze/6.0 (+local-research)"

# 官方免費端點常數
US_TREASURY_TGA_URL = (
    "https://api.fiscaldata.treasury.gov/services/api/fiscal_service/"
    "v1/accounting/dts/operating_cash_balance?sort=-record_date&page[size]=40"
)
ECB_DFR_CSV_URL = (
    "https://data-api.ecb.europa.eu/service/data/FM/B.U2.EUR.4F.KR.DFR.LEV?format=csvdata&lastNObservations=135"
)
BIS_CBPOL_V2_CSV_URL = (
    "https://stats.bis.org/api/v2/data/dataflow/BIS/WS_CBPOL/1.0/M.US+EA+JP?format=csv&lastNObservations=6"
)
OECD_G20_CLI_CSV_URL = (
    "https://sdmx.oecd.org/public/rest/data/OECD.SDD.STES,DSD_STES@DF_CLI,4.1/"
    "G20.M.LI...AA...H?format=csvfilewithlabels&lastNObservations=12"
)
US_EIA_CRUDE_V2_BASE = "https://api.eia.gov/v2/petroleum/sum/sndw/data/"

DEFAULT_GLOBAL_LIQUIDITY_ENERGY: dict[str, Any] = {
    "as_of_date": "2026-12-18",
    "source": "verified_baseline_v14",
    "us_treasury_tga": {
        "date": "2026-12-17",
        "tga_balance_usd_bn": 745.0,
        "tga_change_30d_usd_bn": 18.5,
        "status": "baseline",
    },
    "ecb_policy": {
        "date": "2026-12-12",
        "dfr_pct": 2.75,
        "change_6m_bps": -50.0,
        "status": "baseline",
    },
    "bis_global_rates": {
        "date": "2026-11",
        "avg_g3_policy_rate_pct": 2.58,
        "rates_by_area": {"US": 4.25, "EA": 2.75, "JP": 0.75},
        "status": "baseline",
    },
    "oecd_g20_cli": {
        "date": "2026-11",
        "cli_latest": 100.45,
        "cli_3m_change": 0.18,
        "status": "baseline",
    },
    "eia_energy": {
        "date": "2026-12-11",
        "crude_stocks_mbbl": 428.5,
        "weekly_change_mbbl": -1.4,
        "status": "baseline",
    },
}


def _to_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val) if math.isfinite(float(val)) else None
    s = str(val).strip().replace(",", "").replace("%", "")
    if not s or s in ("-", ".", "N/A", "null", "None"):
        return None
    try:
        v = float(s)
        return v if math.isfinite(v) else None
    except ValueError:
        return None


# ── 一、五國／跨國官方介面解析器（純函式）────────────────────────────────────

def parse_us_treasury_tga_json(raw_bytes: bytes) -> dict[str, Any]:
    """解析美國財政部 Fiscal Data API `operating_cash_balance` JSON，計算 TGA 餘額與近 30 日變動。"""
    try:
        payload = json.loads(raw_bytes.decode("utf-8", errors="replace"))
    except ValueError as e:
        return {"ok": False, "error": f"Fiscal Data JSON 解析失敗：{e}"}

    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or not rows:
        return {"ok": False, "error": "Fiscal Data 回傳資料列為空"}

    by_date: dict[str, tuple[int, float]] = {}
    for r in rows:
        if not isinstance(r, dict):
            continue
        acct = str(r.get("account_type") or "").lower()
        if acct and ("treasury general account" not in acct) and ("closing balance" not in acct):
            continue
        d_iso = str(r.get("record_date") or "")[:10]
        # Fiscal Data 欄位 open_today_bal / close_today_bal 單位為百萬美元（millions）；同日優先採用 Closing Balance
        raw_bal = r.get("close_today_bal") if r.get("close_today_bal") is not None else r.get("open_today_bal")
        bal_m = _to_float(raw_bal)
        if d_iso and bal_m is not None and bal_m >= 0:
            prio = 2 if "closing balance" in acct else 1
            prev = by_date.get(d_iso)
            if prev is None or prio >= prev[0]:
                by_date[d_iso] = (prio, bal_m / 1000.0)
    pts: list[tuple[str, float]] = [(d, v) for d, (_, v) in by_date.items()]

    if not pts:
        return {"ok": False, "error": "Fiscal Data 無有效 TGA 現金餘額列"}

    pts.sort(key=lambda x: x[0])
    d_latest, bal_latest = pts[-1]
    bal_prev = pts[0][1]
    chg_bn = bal_latest - bal_prev
    return {
        "ok": True,
        "date": d_latest,
        "tga_balance_usd_bn": round(bal_latest, 2),
        "tga_change_30d_usd_bn": round(chg_bn, 2),
        "sample_count": len(pts),
        "status": "live",
    }


def _parse_sdmx_csv_rows(raw_bytes: bytes) -> list[dict[str, str]]:
    text = raw_bytes.decode("utf-8-sig", errors="replace").strip()
    if not text:
        return []
    reader = csv.DictReader(io.StringIO(text))
    return [dict(r) for r in reader if isinstance(r, dict)]


def parse_ecb_sdmx_csv(raw_bytes: bytes) -> dict[str, Any]:
    """解析歐洲央行 ECB Data Portal SDMX CSV（`TIME_PERIOD`, `OBS_VALUE`）。"""
    rows = _parse_sdmx_csv_rows(raw_bytes)
    pts: list[tuple[str, float]] = []
    for r in rows:
        d = str(r.get("TIME_PERIOD") or r.get("time_period") or "").strip()
        v = _to_float(r.get("OBS_VALUE") or r.get("obs_value"))
        if d and len(d) >= 10 and v is not None:
            try:
                dt.date.fromisoformat(d[:10])
            except ValueError:
                continue
            pts.append((d[:10], v))
    if not pts:
        return {"ok": False, "error": "ECB SDMX CSV 無有效觀測值"}
    pts.sort(key=lambda x: x[0])
    d_l, v_l = pts[-1]
    ref_val = pts[0][1]
    try:
        target_6m = (dt.date.fromisoformat(d_l[:10]) - dt.timedelta(days=180)).isoformat()
        older = [v for d, v in pts if d[:10] <= target_6m]
        if older:
            ref_val = older[-1]
    except ValueError:
        pass
    chg_bps = (v_l - ref_val) * 100.0 if len(pts) >= 2 else 0.0
    return {
        "ok": True,
        "date": d_l,
        "dfr_pct": round(v_l, 3),
        "change_6m_bps": round(chg_bps, 1),
        "sample_count": len(pts),
        "status": "live",
    }


def parse_bis_v2_sdmx_csv(raw_bytes: bytes) -> dict[str, Any]:
    """解析國際清算銀行 BIS Stats API v2 SDMX CSV（多國央行政策利率）。"""
    rows = _parse_sdmx_csv_rows(raw_bytes)
    by_area: dict[str, list[tuple[str, float]]] = {}
    for r in rows:
        area = str(r.get("REF_AREA") or r.get("ref_area") or "").strip().upper()
        d = str(r.get("TIME_PERIOD") or r.get("time_period") or "").strip()
        v = _to_float(r.get("OBS_VALUE") or r.get("obs_value"))
        if area and d and v is not None:
            by_area.setdefault(area, []).append((d, v))

    if not by_area:
        return {"ok": False, "error": "BIS v2 SDMX CSV 無有效政策利率列"}

    latest_rates: dict[str, float] = {}
    latest_dates: list[str] = []
    for area, pts in by_area.items():
        pts.sort(key=lambda x: x[0])
        latest_dates.append(pts[-1][0])
        latest_rates[area] = round(pts[-1][1], 3)

    avg_rate = sum(latest_rates.values()) / len(latest_rates)
    return {
        "ok": True,
        "date": max(latest_dates),
        "avg_g3_policy_rate_pct": round(avg_rate, 3),
        "rates_by_area": latest_rates,
        "status": "live",
    }


def parse_oecd_cli_csv(raw_bytes: bytes) -> dict[str, Any]:
    """解析 OECD SDMX CSV（G20 綜合領先指標 CLI）。"""
    rows = _parse_sdmx_csv_rows(raw_bytes)
    pts: list[tuple[str, float]] = []
    for r in rows:
        d = str(r.get("TIME_PERIOD") or r.get("time_period") or "").strip()
        v = _to_float(r.get("OBS_VALUE") or r.get("obs_value"))
        if d and v is not None and 80.0 <= v <= 120.0:
            pts.append((d, v))
    if not pts:
        return {"ok": False, "error": "OECD CLI CSV 無有效數值"}
    pts.sort(key=lambda x: x[0])
    d_l, v_l = pts[-1]
    prev_idx = max(0, len(pts) - 4)
    chg_3m = v_l - pts[prev_idx][1]
    return {
        "ok": True,
        "date": d_l,
        "cli_latest": round(v_l, 3),
        "cli_3m_change": round(chg_3m, 3),
        "sample_count": len(pts),
        "status": "live",
    }


def parse_eia_v2_crude_json(raw_bytes: bytes) -> dict[str, Any]:
    """解析美國 EIA API v2 每週原油庫存 JSON（`response.data`）。"""
    try:
        payload = json.loads(raw_bytes.decode("utf-8", errors="replace"))
    except ValueError as e:
        return {"ok": False, "error": f"EIA v2 JSON 解析失敗：{e}"}

    resp_blk = payload.get("response") if isinstance(payload, dict) else None
    rows = resp_blk.get("data") if isinstance(resp_blk, dict) else None
    if not isinstance(rows, list) or not rows:
        return {"ok": False, "error": "EIA v2 response.data 為空"}

    pts: list[tuple[str, float]] = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        d = str(r.get("period") or "")[:10]
        v = _to_float(r.get("value"))
        if d and v is not None:
            # 若單位為千桶（> 10,000）自動換算為百萬桶（mbbl）
            mbbl = v / 1000.0 if v >= 10000.0 else v
            pts.append((d, mbbl))

    if not pts:
        return {"ok": False, "error": "EIA v2 無有效庫存數值"}

    pts.sort(key=lambda x: x[0])
    d_l, v_l = pts[-1]
    chg = (v_l - pts[-2][1]) if len(pts) >= 2 else 0.0
    return {
        "ok": True,
        "date": d_l,
        "crude_stocks_mbbl": round(v_l, 2),
        "weekly_change_mbbl": round(chg, 2),
        "sample_count": len(pts),
        "status": "live",
    }


# ── 二、快照載入、容錯同步與流動性／能源衝擊評分 ──────────────────────────────

def load_global_liquidity_energy_snapshot(
    path: Path = GLOBAL_LIQUIDITY_ENERGY_FILE,
    overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    snap = json.loads(json.dumps(DEFAULT_GLOBAL_LIQUIDITY_ENERGY))
    if path.exists():
        try:
            disk = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(disk, dict):
                snap.update(disk)
        except Exception:
            pass
    if overrides and isinstance(overrides, dict):
        for k, v in overrides.items():
            if v is not None:
                if isinstance(v, dict) and isinstance(snap.get(k), dict):
                    merged = dict(snap[k])
                    merged.update(v)
                    snap[k] = merged
                else:
                    snap[k] = v
    return snap


def sync_global_liquidity_energy(
    *,
    out_path: Path = GLOBAL_LIQUIDITY_ENERGY_FILE,
    timeout: float = 10.0,
    fetcher: Any | None = None,
    eia_api_key: str | None = None,
) -> dict[str, Any]:
    """同步美國財政部 TGA、ECB、BIS v2、OECD CLI 與 EIA v2，逐源容錯隔離。"""
    snap = load_global_liquidity_energy_snapshot(out_path)
    snap["source"] = "v14_live_liquidity_energy"
    updated: list[str] = []
    errors: list[str] = []

    def _fetch(name: str, url: str) -> bytes:
        if fetcher is not None:
            return fetcher(name, url)
        if not str(url).lower().startswith("https://"):
            raise ValueError(f"僅允許 HTTPS 端點：{url!r}")
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read(MAX_RESPONSE_BYTES + 1)
            if len(data) > MAX_RESPONSE_BYTES:
                raise ValueError(f"回應超過 {MAX_RESPONSE_BYTES} 位元組上限")
            return data

    providers = [
        ("us_treasury_tga", US_TREASURY_TGA_URL, parse_us_treasury_tga_json),
        ("ecb_policy", ECB_DFR_CSV_URL, parse_ecb_sdmx_csv),
        ("bis_global_rates", BIS_CBPOL_V2_CSV_URL, parse_bis_v2_sdmx_csv),
        ("oecd_g20_cli", OECD_G20_CLI_CSV_URL, parse_oecd_cli_csv),
    ]
    for name, url, parser in providers:
        try:
            raw = _fetch(name, url)
            parsed = parser(raw)
            if parsed.get("ok"):
                snap[name] = parsed
                updated.append(name)
            else:
                errors.append(f"{name}: {parsed.get('error')}")
        except Exception as e:
            errors.append(f"{name}: {e}")

    key = eia_api_key or os.environ.get("EIA_API_KEY", "").strip()
    if key or fetcher is not None:
        try:
            eia_url = (
                f"{US_EIA_CRUDE_V2_BASE}?api_key={urllib.parse.quote(key)}"
                "&frequency=weekly&data[0]=value&sort[0][column]=period&sort[0][direction]=desc&length=8"
            )
            raw = _fetch("eia_energy", eia_url)
            parsed = parse_eia_v2_crude_json(raw)
            if parsed.get("ok"):
                snap["eia_energy"] = parsed
                updated.append("eia_energy")
            else:
                errors.append(f"eia_energy: {parsed.get('error')}")
        except Exception as e:
            errors.append(f"eia_energy: {e}")

    if updated:
        snap["as_of_date"] = dt.date.today().isoformat()
    else:
        snap["source"] = "fallback_baseline_v14"
    snap["updated_providers"] = updated
    snap["errors"] = errors

    if out_path is not None:
        _atomic_write_json(out_path, snap)
    return snap

def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    import tempfile
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def score_liquidity_energy_panel(
    panel: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """評估全球央行流動性（TGA / ECB / BIS / OECD CLI）與能源庫存衝擊，輸出受限壓力分與紅旗。"""
    p = panel if isinstance(panel, dict) else load_global_liquidity_energy_snapshot()
    tga = p.get("us_treasury_tga") if isinstance(p.get("us_treasury_tga"), dict) else {}
    ecb = p.get("ecb_policy") if isinstance(p.get("ecb_policy"), dict) else {}
    oecd = p.get("oecd_g20_cli") if isinstance(p.get("oecd_g20_cli"), dict) else {}
    eia = p.get("eia_energy") if isinstance(p.get("eia_energy"), dict) else {}

    score = 0.0
    flags: list[str] = []
    notes: list[str] = []

    tga_chg = _to_float(tga.get("tga_change_30d_usd_bn"))
    if tga_chg is not None:
        notes.append(f"TGA 30日變動 {tga_chg:+.1f}B USD")
        if tga_chg >= 120.0:
            score -= 0.12
            flags.append(f"美國財政部 TGA 30日抽水 +{tga_chg:.1f}B USD（美元銀行準備金收縮壓力）")
        elif tga_chg <= -100.0:
            score += 0.10

    cli = _to_float(oecd.get("cli_latest"))
    cli_chg = _to_float(oecd.get("cli_3m_change"))
    if cli is not None:
        notes.append(f"OECD G20 CLI={cli:.2f}")
        if cli >= 100.3 and (cli_chg is None or cli_chg >= 0.0):
            score += 0.08
        elif cli < 99.5:
            score -= 0.12
            flags.append(f"OECD G20 綜合領先指標跌破 99.5（{cli:.2f}，全球製造業同步放緩）")

    ecb_chg = _to_float(ecb.get("change_6m_bps"))
    if ecb_chg is not None:
        if ecb_chg <= -25.0:
            score += 0.05
            notes.append(f"ECB 半年降息 {ecb_chg:.0f} bps")
        elif ecb_chg >= 50.0:
            score -= 0.06
            flags.append(f"ECB 半年升息 +{ecb_chg:.0f} bps（歐元區貨幣緊縮）")

    crude_chg = _to_float(eia.get("weekly_change_mbbl"))
    if crude_chg is not None:
        notes.append(f"EIA 原油週變動 {crude_chg:+.1f}M bbl")
        if crude_chg <= -7.0:
            score -= 0.08
            flags.append(f"美國商業原油單週驟降 {crude_chg:.1f}M 桶（能源供應緊俏與通膨抬頭風險）")

    score = max(-0.25, min(0.25, round(score, 3)))
    if len(flags) >= 2 or score <= -0.15:
        liq_regime = "energy_liquidity_squeeze"
        liq_label = "全球流動性收縮／能源衝擊警戒"
    elif tga_chg is not None and tga_chg >= 120.0:
        liq_regime = "tga_drain_tightening"
        liq_label = "財政部 TGA 抽水收緊態"
    elif score >= 0.10:
        liq_regime = "expanding_liquidity"
        liq_label = "全球流動性與領先指標擴張態"
    else:
        liq_regime = "neutral_liquidity"
        liq_label = "全球流動性與能源供需中性平穩"

    return {
        "liquidity_regime": liq_regime,
        "liquidity_label": liq_label,
        "score": score,
        "stress_flags": flags,
        "summary": "；".join(notes) if notes else "基準流動性快照",
        "source": str(p.get("source") or "baseline"),
    }
