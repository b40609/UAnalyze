"""跨持股隱性共振 X 光（模組 A）與瀏覽器即時反事實調倉沙盒資料引擎（模組 B）。

使用本機 market.db 近 2 年真實日 K 與 numpy 線性代數計算：
1. 兩兩日報酬相關係數矩陣（Correlation Matrix）與大跌日條件傳染矩陣（Tail Co-Drop）
2. 真實權重加權共變異數矩陣 → 每檔對組合總風險的邊際貢獻比（Risk Contribution %）
3. PCA 特徵值香農熵「有效獨立押注數（Effective Number of Bets）」與第一主成分解釋變異比（PC1 %）
4. 跨產業「隱性敘事主題重疊」統計（從 ic_debates.json 讀取各股核心賽道標籤）
5. 精簡近 2 年對齊淨值序列與一鍵反事實調倉劇本（給瀏覽器端毫秒級 What-If Replay）
"""
from __future__ import annotations

import math
from typing import Any

import numpy as np

from .store import Store


def _load_close_maps(store: Store, codes: list[str], limit: int = 500) -> dict[str, dict[str, float]]:
    out: dict[str, dict[str, float]] = {}
    for code in codes:
        px = store.series("prices", code, limit)
        cmap = {r["date"]: float(r["close"]) for r in px if r.get("close") and r["close"] > 0}
        if len(cmap) >= 40:
            out[code] = cmap
    return out


def _pair_stats(r1: dict[str, float], r2: dict[str, float]) -> tuple[float, float | None, float | None, int]:
    """回傳 (相關係數, 當 A 大跌 <= -2% 時 B 平均報酬 %, 同步下跌機率 %, 重疊天數)。"""
    common = sorted(set(r1) & set(r2))
    n = len(common)
    if n < 30:
        return 0.0, None, None, n
    x = np.array([r1[d] for d in common], dtype=float)
    y = np.array([r2[d] for d in common], dtype=float)
    sx, sy = float(np.std(x, ddof=1)), float(np.std(y, ddof=1))
    corr = float(np.corrcoef(x, y)[0, 1]) if (sx > 1e-12 and sy > 1e-12) else 0.0
    if not math.isfinite(corr):
        corr = 0.0
    # 大跌日條件傳染（當 x <= -2% 時 y 的表現）
    mask = x <= -0.02
    if int(mask.sum()) >= 5:
        ys = y[mask]
        tail_avg = round(float(np.mean(ys)) * 100, 2)
        co_drop = round(float(np.mean(ys < 0)) * 100, 0)
    else:
        tail_avg, co_drop = None, None
    return round(corr, 3), tail_avg, co_drop, n


def compute_portfolio_analytics(rows: list[dict], store: Store | None,
                                debates: dict[str, dict] | None = None,
                                review: dict | None = None) -> dict[str, Any]:
    """產出模組 A（共振 X 光）與模組 B（反事實調倉沙盒）所需之完整資料。"""
    debates = debates or {}
    if not rows or not store:
        return {}

    # ── 隱性敘事主題重疊（涵蓋全部持股，包含興櫃） ──
    theme_map: dict[str, list[dict]] = {}
    for r in rows:
        code = r.get("code")
        db = debates.get(code or "") or {}
        tags = db.get("theme_tags") or []
        if not tags:
            ind = ((r.get("m") or {}).get("revenue") or {}).get("industry")
            if ind:
                tags = [ind]
        for t in tags:
            theme_map.setdefault(t, []).append({"code": code, "name": r["name"], "weight": r.get("weight", 0.0)})
    theme_clusters = []
    for t, members in theme_map.items():
        if len(members) >= 2:
            tw = round(sum(x["weight"] for x in members), 1)
            theme_clusters.append({
                "theme": t, "count": len(members), "weight": tw,
                "members": [x["name"] for x in members],
            })
    theme_clusters.sort(key=lambda x: (-x["weight"], -x["count"]))

    # ── 篩選有 >= 40 日真實日 K 的上市櫃持股 ──
    elig = [r for r in rows if r.get("code") and r.get("market") != "esb"]
    close_maps = _load_close_maps(store, [r["code"] for r in elig])
    stocks = [r for r in elig if r["code"] in close_maps]
    if len(stocks) < 2:
        return {"theme_clusters": theme_clusters, "insufficient": True}

    codes = [r["code"] for r in stocks]
    names = [r["name"] for r in stocks]
    raw_w = np.array([max(0.0, float(r.get("weight", 0.0))) for r in stocks], dtype=float)
    w_sum = float(raw_w.sum()) or 1.0
    w_norm = raw_w / w_sum  # 歸一化權重（總和 1）

    # 計算各股對數日報酬與簡單日報酬
    ret_maps: dict[str, dict[str, float]] = {}
    vols: list[float] = []
    for code in codes:
        cm = close_maps[code]
        ds = sorted(cm)
        rm = {}
        for i in range(1, len(ds)):
            c0, c1 = cm[ds[i - 1]], cm[ds[i]]
            if c0 > 0 and c1 > 0:
                rm[ds[i]] = (c1 / c0) - 1.0
        ret_maps[code] = rm
        recent = [rm[d] for d in sorted(rm)[-60:]]
        v = float(np.std(recent, ddof=1) * math.sqrt(252)) if len(recent) >= 15 else 0.35
        vols.append(max(0.08, v))

    n = len(codes)
    corr_mat = np.eye(n, dtype=float)
    tail_mat: list[list[float | None]] = [[None] * n for _ in range(n)]
    co_drop_mat: list[list[float | None]] = [[None] * n for _ in range(n)]
    edges = []
    pair_corrs = []

    for i in range(n):
        for j in range(n):
            if i == j:
                continue
            c_ij, td_ij, cd_ij, ov = _pair_stats(ret_maps[codes[i]], ret_maps[codes[j]])
            if j > i:
                corr_mat[i, j] = corr_mat[j, i] = c_ij
                pair_corrs.append(c_ij)
                if c_ij >= 0.30:
                    edges.append({
                        "i": i, "j": j, "a": names[i], "b": names[j],
                        "code_a": codes[i], "code_b": codes[j],
                        "corr": round(c_ij, 2),
                        "tail_drop_pct": td_ij,
                        "co_drop_prob": cd_ij,
                        "days": ov,
                    })
            tail_mat[i][j] = td_ij
            co_drop_mat[i][j] = cd_ij

    edges.sort(key=lambda e: -e["corr"])

    # 確保半正定共變異數矩陣（因各股上市日期不同，pairwise 相關矩陣偶爾微負特徵值，做 eigenvalue clip）
    eigvals, eigvecs = np.linalg.eigh(corr_mat)
    eigvals_pos = np.maximum(eigvals, 1e-6)
    corr_psd = (eigvecs * eigvals_pos) @ eigvecs.T
    d_scale = np.sqrt(np.diag(corr_psd))
    corr_psd = corr_psd / np.outer(d_scale, d_scale)

    # PCA 第一主成分解釋變異比與有效獨立押注數（香農熵 ENB，依權重加權之共變異數主成分風險分解）
    vol_vec = np.array(vols, dtype=float)
    cov = np.outer(vol_vec, vol_vec) * corr_psd
    port_var = float(w_norm @ cov @ w_norm)
    port_vol = math.sqrt(max(port_var, 1e-12))

    # 邊際風險貢獻（Risk Contribution %）
    mrc = (cov @ w_norm) / max(port_vol, 1e-12)
    rc = w_norm * mrc
    rc_pct = (rc / max(float(rc.sum()), 1e-12)) * 100.0

    # 風險貢獻加權有效獨立押注數（Risk-Weighted Effective Number of Bets）
    # 取絕對風險貢獻歸一化（避免負相關避險股讓負 rc 導致值 < 1），數學恆保證 1.0 <= ENB <= N
    abs_rc = np.abs(rc)
    rc_w = abs_rc / max(float(abs_rc.sum()), 1e-12)
    q_rc = float(rc_w @ np.maximum(corr_psd, 0.0) @ rc_w)
    enb_risk = min(float(n), max(1.0, 1.0 / max(q_rc, 1e-6)))

    # 相關矩陣第一主成分解釋變異比（PCA PC1：全組合共同市場/景氣軸）
    ev_corr = np.sort(eigvals_pos)[::-1]
    pc1_var_pct = round(float(ev_corr[0] / np.sum(ev_corr)) * 100, 1)
    avg_corr = round(float(np.mean(pair_corrs)), 2) if pair_corrs else 0.0

    risk_contrib = []
    for i in range(n):
        avg_c_i = round(float(np.mean([corr_mat[i, j] for j in range(n) if j != i])), 2) if n > 1 else 0.0
        w_pct = round(float(w_norm[i] * 100), 1)
        r_pct = round(float(rc_pct[i]), 1)
        risk_contrib.append({
            "code": codes[i], "name": names[i],
            "raw_weight": round(float(raw_w[i]), 1),
            "weight_norm": w_pct,
            "risk_pct": r_pct,
            "risk_diff": round(r_pct - w_pct, 1),
            "vol60": round(vols[i] * 100, 1),
            "avg_corr": avg_c_i,
        })
    risk_contrib.sort(key=lambda x: -x["risk_pct"])

    # ── 模組 B：反事實調倉沙盒（近 2 年對齊時間序列＋一鍵劇本） ──
    all_dates = sorted({d for cm in close_maps.values() for d in cm})
    # 只取所有上市櫃中至少有半數有交易價的日期（通常近 499 天全滿）
    valid_dates = [d for d in all_dates if sum(1 for c in codes if d in close_maps[c]) >= max(2, n // 2)]
    series = {}
    for code in codes:
        cm = close_maps[code]
        series[code] = [round(cm[d], 2) if d in cm else None for d in valid_dates]

    # 定位近 1 年（最近 250 天）最大回撤區間（用於「最近急跌段」一鍵重播）
    recent_start = max(0, len(valid_dates) - 250)
    # 快速算原始組合歸一化淨值找最大回撤波段
    eq = [1.0]
    for t in range(1, len(valid_dates)):
        num, den = 0.0, 0.0
        for i, c in enumerate(codes):
            p0, p1 = series[c][t - 1], series[c][t]
            if p0 and p1 and p0 > 0:
                num += w_norm[i] * (p1 / p0 - 1.0)
                den += w_norm[i]
        r_day = (num / den) if den > 0 else 0.0
        eq.append(eq[-1] * (1.0 + r_day))
    # 找近 250 天內最大峰谷回撤起點
    best_pk_i, best_tr_i, max_dd = recent_start, len(valid_dates) - 1, 0.0
    run_pk, run_pk_i = eq[recent_start], recent_start
    for t in range(recent_start, len(valid_dates)):
        if eq[t] > run_pk:
            run_pk, run_pk_i = eq[t], t
        dd = (eq[t] / run_pk - 1.0) if run_pk > 0 else 0.0
        if dd < max_dd:
            max_dd, best_pk_i, best_tr_i = dd, run_pk_i, t
    crash_from = max(0, best_pk_i - 5)

    # 自動生成 5 個一鍵反事實劇本（權重百分比，含 cash）
    bucket_by_code = {}
    if review and review.get("matrix"):
        for it in review["matrix"]:
            if it.get("code"):
                bucket_by_code[it["code"]] = it["bucket"]

    orig_w = {codes[i]: round(float(w_norm[i] * 100), 1) for i in range(n)}
    # 劇本 1：汰弱轉現金（review 歸 0 轉現金）
    w_cut_cash = dict(orig_w)
    freed = 0.0
    for c in codes:
        if bucket_by_code.get(c) == "review":
            freed += w_cut_cash[c]
            w_cut_cash[c] = 0.0
    if freed < 1.0:
        # 若無 review，把風險貢獻最高 2 檔各減半轉現金
        for rc_item in risk_contrib[:max(1, n // 4)]:
            cut = round(w_cut_cash[rc_item["code"]] * 0.5, 1)
            w_cut_cash[rc_item["code"]] = round(w_cut_cash[rc_item["code"]] - cut, 1)
            freed += cut
    w_cut_cash["CASH"] = round(freed, 1)

    # 劇本 2：汰弱轉核心（review 歸 0，挪給 core 或品質較佳者）
    w_cut_core = dict(orig_w)
    freed2 = 0.0
    targets = [c for c in codes if bucket_by_code.get(c) in ("core", "watch")]
    for c in codes:
        if bucket_by_code.get(c) == "review":
            freed2 += w_cut_core[c]
            w_cut_core[c] = 0.0
    if freed2 > 0 and targets:
        add_each = freed2 / len(targets)
        for c in targets:
            w_cut_core[c] = round(w_cut_core[c] + add_each, 1)
    w_cut_core["CASH"] = 0.0

    # 劇本 3：反波動風險平價（Inverse Volatility，壓制高波動股）
    inv_v = np.array([1.0 / v for v in vols], dtype=float)
    inv_v = inv_v / float(inv_v.sum()) * 100.0
    w_rp = {codes[i]: round(float(inv_v[i]), 1) for i in range(n)}
    w_rp["CASH"] = 0.0

    # 劇本 4：去高共振＋20% 現金緩衝（以目前上市櫃覆蓋總權重 w_sum 為滿倉基準，權重與平均相關性成反比並精準留 20.0% 現金）
    de_c = np.array([1.0 / max(0.15, float(np.mean([max(0.0, corr_mat[i, j]) for j in range(n) if j != i])) + 0.15) for i in range(n)])
    target_invested = round(w_sum * 0.8, 2)
    de_c = de_c / float(de_c.sum()) * target_invested
    w_dec = {codes[i]: round(float(de_c[i]), 2) for i in range(n)}
    # 補償四捨五入誤差，確保股票總和精準等於 target_invested、現金精準為 20.0%
    if codes:
        diff = round(target_invested - sum(w_dec.values()), 2)
        w_dec[codes[0]] = round(max(0.0, w_dec[codes[0]] + diff), 2)
    w_dec["CASH"] = round(w_sum - target_invested, 2)

    orig_w["CASH"] = 0.0

    return {
        "eligible_count": n,
        "total_count": len(rows),
        "excluded_names": [r["name"] for r in rows if r["code"] not in close_maps],
        "codes": codes,
        "names": names,
        "avg_corr": avg_corr,
        "effective_bets": round(enb_risk, 1),
        "pc1_var_pct": pc1_var_pct,
        "port_vol_pct": round(port_vol * 100, 1),
        "corr_matrix": [[round(float(corr_mat[i, j]), 2) for j in range(n)] for i in range(n)],
        "tail_matrix": tail_mat,
        "co_drop_matrix": co_drop_mat,
        "edges": edges[:20],
        "risk_contrib": risk_contrib,
        "theme_clusters": theme_clusters,
        "replay_meta": {
            "crash_from": crash_from,
            "crash_dd_pct": round(max_dd * 100, 1),
            "total_days": len(valid_dates),
            "extra_preset": {"id": "de_correlate", "label": "降共振＋20% 現金", "desc": "壓低高共振重疊股並留 20% 現金安全墊", "weights": w_dec},
        },
    }
