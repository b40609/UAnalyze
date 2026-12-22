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

from .data_integrity import adjusted_daily_returns, load_ev_factors
from .portfolio_hrp import compute_hrp_cvar_analysis
from .store import Store


def _load_close_maps(store: Store, codes: list[str], limit: int = 500) -> dict[str, dict[str, float]]:
    """載入各股收盤價時序（優先使用 unified_prices 合併全市場 market_quotes，消除非主持股價格孤島）。"""
    out: dict[str, dict[str, float]] = {}
    for code in codes:
        px = (
            store.unified_prices(code, limit, include_crash_prices=False)
            if hasattr(store, "unified_prices")
            else store.series("prices", code, limit)
        )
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
            theme_map.setdefault(t, []).append({"code": code, "name": r["name"], "weight": float(r.get("weight") or 0.0)})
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
    raw_w = np.array([max(0.0, float(r.get("weight") or 0.0)) for r in stocks], dtype=float)
    w_sum = float(raw_w.sum()) or 1.0
    w_norm = raw_w / w_sum  # 歸一化權重（總和 1）

    # 計算各股官方除權息／減資／分割還原後簡單日報酬（P1-1：防除權息與分割日被誤計為尾部大跌）
    ret_maps: dict[str, dict[str, float]] = {}
    vols: list[float] = []
    for code in codes:
        cm = close_maps[code]
        ds = sorted(cm)
        px_seq = [{"date": d, "close": cm[d]} for d in ds]
        try:
            ev_fac = load_ev_factors(store, code)
        except Exception:
            ev_fac = {}
        rm = {
            d: float(r)
            for d, r in adjusted_daily_returns(px_seq, ev_fac)
            if r is not None and math.isfinite(float(r))
        }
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

    # 權重加權有效獨立押注數（Effective Number of Bets）
    # 與 portfolio_review.xray.enb_weighted 及瀏覽器沙盒採完全相同口徑 1 / (w^T Corr_+ w)，避免同頁數字打架
    q_w = float(w_norm @ np.maximum(corr_psd, 0.0) @ w_norm)
    enb_weighted = min(float(n), max(1.0, 1.0 / max(q_w, 1e-6)))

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

    # ── 模組 B：反事實調倉沙盒（近 2 年對齊時間序列＋一鍵劇本；使用除權息／分割還原價，錨定最新真實收盤） ──
    all_dates = sorted({d for cm in close_maps.values() for d in cm})
    # 只取所有上市櫃中至少有半數有交易價的日期（通常近 499 天全滿）
    valid_dates = [d for d in all_dates if sum(1 for c in codes if d in close_maps[c]) >= max(2, n // 2)]
    series = {}
    for code in codes:
        cm = close_maps[code]
        rm = ret_maps[code]
        ds = sorted(cm)
        adj_cm: dict[str, float] = {}
        if ds:
            # 錨定最後一日真實收盤價，沿除權息／分割還原日報酬往回反推連續序列，消除除息／拆股假斷崖
            adj_cm[ds[-1]] = float(cm[ds[-1]])
            for idx in range(len(ds) - 1, 0, -1):
                d_cur = ds[idx]
                d_prev = ds[idx - 1]
                r_cur = rm.get(d_cur)
                if r_cur is not None and (1.0 + r_cur) > 1e-6:
                    adj_cm[d_prev] = adj_cm[d_cur] / (1.0 + r_cur)
                else:
                    adj_cm[d_prev] = float(cm[d_prev])
        series[code] = [round(adj_cm[d], 2) if d in adj_cm else None for d in valid_dates]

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

    # 劇本 5（候選 2）：Ledoit-Wolf 協方差收縮 × 階層風險平價 HRP-CVaR95（解決高共振群組重複加權）
    common_ret_dates = sorted(set.intersection(*(set(ret_maps[c]) for c in codes))) if codes else []
    hrp_cvar: dict[str, Any] = {"ready": False, "reason": "共同有效交易日不足 20 日"}
    if len(common_ret_dates) >= 20:
        try:
            ret_mat = np.array([[ret_maps[c][d] for c in codes] for d in common_ret_dates], dtype=float)
            hrp_cvar = compute_hrp_cvar_analysis(
                ret_mat, codes, names, w_norm, invested_total_pct=w_sum, alpha=0.05
            )
        except Exception as exc:
            hrp_cvar = {"ready": False, "reason": f"階層風險平價計算異常：{exc}"}

    de_corr_preset = {
        "id": "de_correlate",
        "label": "分散同向重疊＋留 2 成現金",
        "plain_label": "分散同向重疊＋留 2 成現金",
        "desc": "降低同方向高重疊比重並保留 20% 現金安全墊（純歷史試算）",
        "weights": w_dec,
    }
    extra_presets = [de_corr_preset]
    if hrp_cvar.get("ready") and hrp_cvar.get("weights_hrp_cvar"):
        extra_presets.append({
            "id": "hrp_cvar",
            "label": "階層風險平價（HRP-CVaR）",
            "plain_label": "依風險分組平均分配",
            "desc": (
                f"以 Ledoit-Wolf 收縮協方差（δ={hrp_cvar['shrinkage_delta']:.2f}）與階層聚類 CVaR95 "
                "自動壓制高共振群組重複加權（純歷史尾部風險試算）"
            ),
            "plain_desc": "把走勢常一起漲跌的同類股先歸成同一組，避免重押同方向（純歷史試算）",
            "weights": hrp_cvar["weights_hrp_cvar"],
        })

    return {
        "eligible_count": n,
        "total_count": len(rows),
        "excluded_names": [r["name"] for r in rows if r["code"] not in close_maps],
        "codes": codes,
        "names": names,
        "avg_corr": avg_corr,
        "effective_bets": round(enb_weighted, 1),
        "pc1_var_pct": pc1_var_pct,
        "port_vol_pct": round(port_vol * 100, 1),
        "corr_matrix": [[round(float(corr_mat[i, j]), 2) for j in range(n)] for i in range(n)],
        "tail_matrix": tail_mat,
        "co_drop_matrix": co_drop_mat,
        "edges": edges[:20],
        "risk_contrib": risk_contrib,
        "theme_clusters": theme_clusters,
        "hrp_cvar": hrp_cvar,
        "replay_meta": {
            "crash_from": crash_from,
            "crash_dd_pct": round(max_dd * 100, 1),
            "total_days": len(valid_dates),
            "extra_preset": de_corr_preset,
            "extra_presets": extra_presets,
        },
    }


def _fmt_pct(v: float) -> str:
    """比重格式化：整數不帶 .0，有小數保留 1 位，避免銀行家捨入（62.5→62、37.5→38）。"""
    r = round(float(v), 1)
    return f"{int(r)}%" if r.is_integer() else f"{r:.1f}%"


def _is_esb_profitable(db: dict | None) -> bool:
    """興櫃是否已有實質獲利：僅採信結構化財報欄位 esb_profit，絕不從 stance 文字關鍵字推測。"""
    ep = (db or {}).get("esb_profit")
    if not isinstance(ep, dict):
        return False
    eps = ep.get("eps")
    return bool(ep.get("profitable") is True and eps is not None and float(eps) > 0 and ep.get("period") and ep.get("source"))


def _plain_strength_score(row: dict, bucket: str, rc: dict | None) -> tuple[float, str]:
    """純依公開財報與商業化成熟度計算客觀體質排序分數與一句簡評（不靠分流桶灌分，非買賣評級）。"""
    c = row.get("card") or {}
    m = row.get("m") or {}
    fin = c.get("fin") or {}
    fcf = (fin.get("fcf") or {}).get("fcf")
    fcf_conv = (fin.get("fcf") or {}).get("conversion")
    ttm = c.get("ttm_eps")
    rev = c.get("revenue") or m.get("revenue") or {}
    cum_yoy = rev.get("cum_yoy")
    db = row.get("debate") or {}
    market = row.get("market")

    if market == "esb":
        ep = db.get("esb_profit") or {}
        if _is_esb_profitable(db):
            return 28.0, f"興櫃已獲利、{ep.get('period')}每股賺 {ep.get('eps')} 元，留意低流動性"
        return -15.0, "興櫃早期研發且仍在虧損、資訊與流動性有限"

    sc = 20.0  # 上市櫃公開資訊透明基礎分
    if ttm is not None:
        if ttm >= 10.0:
            sc += 26
        elif ttm >= 3.0:
            sc += 18
        elif ttm > 0.5:
            sc += 10
        elif ttm > 0:
            sc -= 8
        elif ttm == 0:
            sc -= 14
        else:
            sc -= 30
    if fcf is not None:
        if fcf > 0:
            if fcf_conv is None or fcf_conv >= 60:
                sc += 24
            elif fcf_conv >= 40:
                sc += 14
            else:
                sc += 4
        else:
            sc -= 20
    if cum_yoy is not None:
        if cum_yoy >= 25:
            sc += 10
        elif cum_yoy >= 10:
            sc += 6
        elif cum_yoy < 0:
            sc -= 10
    if rc and rc.get("vol60", 0) >= 80:
        sc -= 6

    if ttm is not None and ttm < 0:
        note = "近一年仍在虧損"
    elif ttm is not None and ttm <= 0.5 and fcf is not None and fcf < 0:
        note = "近一年幾乎沒賺、現金流出"
    elif fcf is not None and fcf > 0 and (fcf_conv is None or fcf_conv >= 60):
        note = f"本業獲利、現金流轉化 {fcf_conv:.0f}%" if fcf_conv is not None else "本業獲利、現金流穩"
    elif fcf is not None and fcf > 0 and fcf_conv >= 40:
        note = f"本業獲利、現金流轉化 {fcf_conv:.0f}%"
    elif fcf is not None and fcf > 0:
        note = f"本業有獲利、現金轉化偏低 {fcf_conv:.0f}%"
    elif cum_yoy is not None and cum_yoy >= 20:
        note = "營收成長但現金流出"
    else:
        note = "體質中性、波動偏大"
    return sc, note


def _quick_sandbox_mdd(sandbox: dict | None, weights_override: dict[str, float] | None = None) -> tuple[float | None, float | None]:
    """快算原組合與指定權重組合近 2 年最大跌幅（%）與累計報酬（%），供行動劇本舉實例。"""
    if not sandbox or not sandbox.get("series"):
        return None, None
    series = sandbox["series"]
    T = len(sandbox.get("dates") or [])
    if T < 30:
        return None, None
    orig_w = [float(s["weight"]) for s in series]
    orig_sum = sum(orig_w) or 100.0
    ws = [float((weights_override or {}).get(s["code"], s["weight"])) for s in series]
    base = max(orig_sum, sum(ws))
    eq, peak, mdd = 100.0, 100.0, 0.0
    for t in range(1, T):
        avail, wret = 0.0, 0.0
        for i, s in enumerate(series):
            p0, p1 = s["prices"][t - 1], s["prices"][t]
            if p0 and p1 and p0 > 0:
                avail += ws[i]
                wret += (ws[i] / base) * (p1 / p0 - 1.0)
        denom = max(avail, base)
        r = (wret * base / denom) if avail > 0 else 0.0
        eq *= (1.0 + r)
        if eq > peak:
            peak = eq
        dd = (eq / peak - 1.0) * 100.0
        if dd < mdd:
            mdd = dd
    return round(mdd, 1), round(eq - 100.0, 1)


def build_action_playbook(rows: list[dict], analytics: dict | None, review: dict | None,
                          changes: list[dict] | None = None) -> dict[str, Any]:
    """產出「1+3 行動導向決策劇本」（純客觀風險×波動分級，不為任何題材開特赦後門）：
    - 4 組語意完全不矛盾的客觀分級：
      * action_first：風險最高・待財報驗證（虧損、現金流出或興櫃未證實獲利一律納入）
      * hold_watch：本業已有獲利・但有逆風或變數
      * solid_high_vol：基本面較紮實・但股價波動仍大（例如剛上櫃高波動股，絕不放進低波動緩衝）
      * cushion：低波動緩衝（僅真正低波動且低相關、具股息者進入）
    - 同題材純財報體質排序（無分流桶灌分）
    - 3 種用戶心態一鍵劇本（protect / upgrade / wait）
    純白話、零買賣推介禁詞與同義詞、零討好或假設性個人操作語句。
    """
    if not rows:
        return {}
    an = analytics or {}
    rv = review or {}
    changes = changes or []
    bkt_map = {(x.get("code") or x.get("name")): x.get("bucket", "watch") for x in (rv.get("matrix") or [])}
    rc_list = an.get("risk_contrib") or []
    top_risk_code = rc_list[0]["code"] if rc_list else None
    rc_map = {x["code"]: x for x in rc_list}

    action_first, hold_watch, solid_high_vol, cushion = [], [], [], []
    row_strength: dict[str, tuple[float, str]] = {}

    for r in rows:
        key = r.get("code") or r["name"]
        bkt = bkt_map.get(key, "watch")
        rc = rc_map.get(r.get("code"))
        db = r.get("debate") or {}
        pl = db.get("plain") or {}
        c = r.get("card") or {}
        m = r.get("m") or {}
        ttm = c.get("ttm_eps")
        yld = (m.get("yield") or {}).get("v") if isinstance(m.get("yield"), dict) else None
        s_val, s_note = _plain_strength_score(r, bkt, rc)
        row_strength[r["name"]] = (s_val, s_note)

        why = pl.get("why_watch") or "近期波動或基本面訊號需持續留意。"
        watch_next = pl.get("watch_next") or "看每月 10 號月營收與下季財報。"

        # 純客觀風險分流：興櫃只採結構化財報欄位 esb_profit；虧損／現金流偏弱一律進 action_first
        esb_profitable = _is_esb_profitable(db)
        is_loss_esb = (r.get("market") == "esb" and not esb_profitable)
        is_low_vol_cushion = (rc is not None and rc.get("vol60", 99) <= 35 and rc.get("avg_corr", 1) <= 0.32 and (yld or 0) >= 3.0)

        if bkt == "review" or is_loss_esb or (ttm is not None and ttm < 0):
            if r.get("market") == "esb":
                tag = "興櫃・早期研發虧損"
            elif r.get("code") == top_risk_code and rc and rc.get("risk_diff", 0) >= 2.0:
                tag = "整包波動最大"
            elif ttm is not None and ttm < 0:
                tag = "轉機・季報仍虧損"
            else:
                tag = "財務與波動偏高"
            action_first.append({
                "code": r.get("code"), "name": r["name"], "weight": float(r.get("weight") or 0.0),
                "tag": tag, "why": why, "line": watch_next, "_sc": s_val,
            })
        elif is_low_vol_cushion:
            cushion.append({
                "code": r.get("code"), "name": r["name"], "weight": float(r.get("weight") or 0.0),
                "tag": "近 60 日低波動緩衝", "why": why, "line": watch_next, "_sc": s_val,
            })
        elif bkt == "core":
            tag = "基本面較紮實・但波動大" if (rc and rc.get("vol60", 0) >= 50) else "基本面較紮實"
            solid_high_vol.append({
                "code": r.get("code"), "name": r["name"], "weight": float(r.get("weight") or 0.0),
                "tag": tag, "why": why, "line": watch_next, "_sc": s_val,
            })
        else:
            # 採絕對門檻保持同一檔跨組合標籤一致
            if r.get("market") == "esb":
                tag = "興櫃・已有獲利"
            elif rc and rc.get("vol60", 0) >= 70:
                tag = "本業已賺・波動偏大"
            else:
                tag = "本業已賺・有逆風"
            hold_watch.append({
                "code": r.get("code"), "name": r["name"], "weight": float(r.get("weight") or 0.0),
                "tag": tag, "why": why, "line": watch_next, "_sc": s_val,
            })

    action_first.sort(key=lambda x: (x["_sc"], -x["weight"]))
    hold_watch.sort(key=lambda x: (-x["weight"], -x["_sc"]))
    solid_high_vol.sort(key=lambda x: (-x["_sc"], -x["weight"]))
    cushion.sort(key=lambda x: (-x["_sc"], -x["weight"]))

    # 同題材純財報體質排序（嚴格從尾部挑最弱，不給買賣指令）
    theme_rankings = []
    for cl in (an.get("theme_clusters") or [])[:3]:
        mems = []
        for nm in cl["members"]:
            sv, sn = row_strength.get(nm, (0.0, "體質一般"))
            mems.append({"name": nm, "score": sv, "note": sn})
        mems.sort(key=lambda x: -x["score"])
        chain = " ＞ ".join(f"{x['name']}（{x['note']}）" for x in mems)
        weak_tail = [x["name"] for x in reversed(mems[1:]) if x["score"] < mems[0]["score"] - 10]
        tip = (
            f"在「{cl['theme']}」內，目前財報體質或商業化成熟度相對落後的是{'、'.join(weak_tail[:2])}（比重計入上若跨多業務可能重複計算）。"
            if weak_tail else f"這 {cl['count']} 檔走勢高度綁定，適合合併計算在同一個題材總比重裡檢視。"
        )
        theme_rankings.append({
            "theme": cl["theme"], "count": cl["count"], "weight": cl["weight"],
            "members": cl["members"], "ranking_text": chain, "tip": tip,
        })

    # 計算具體試算範例（原本最慘跌幅 vs 降重疊留 2 成現金）
    sb = rv.get("sandbox")
    extra_pre = (an.get("replay_meta") or {}).get("extra_preset") or {}
    orig_mdd, orig_ret = _quick_sandbox_mdd(sb, None)
    dec_mdd, dec_ret = _quick_sandbox_mdd(sb, extra_pre.get("weights")) if extra_pre.get("weights") else (None, None)

    af_names = [x["name"] for x in action_first]
    af_w = round(sum(x["weight"] for x in action_first), 1)
    hw_names = [x["name"] for x in hold_watch]
    shv_names = [x["name"] for x in solid_high_vol]
    cush_names = [x["name"] for x in cushion]

    # 組合低波動緩衝缺口一句話（純描述現況，不給買進方向指令）
    if not cush_names and not shv_names:
        gap_line = "這包目前沒有近 60 日低波動且與科技股低相關的緩衝部位（0 檔），遇大盤修正時整體跌幅容易同步放大。"
    elif not cush_names:
        gap_line = f"雖然{'、'.join(shv_names[:2])}本業訂單與獲利較紮實，但股價波動依然劇烈；這包目前缺乏真正低波動的緩衝底盤（0 檔）。"
    else:
        extra = f"（{'、'.join(shv_names[:2])}本業紮實但屬高波動，不計入低波動緩衝）" if shv_names else ""
        gap_line = f"目前近 60 日低波動緩衝部位只有{'、'.join(cush_names[:2])}{extra}；整包其餘比重仍高度受單一科技題材景氣連動。"

    # ── 心態 1：怕再大跌，想先降風險 ──
    mdd_hint = ""
    if orig_mdd is not None and dec_mdd is not None and abs(orig_mdd) - abs(dec_mdd) >= 2.0:
        less_drop = round(abs(orig_mdd) - abs(dec_mdd), 0)
        mdd_hint = f"（歷史試算：把高重疊部位往下降並留 2 成現金，過去兩年最慘跌幅可從 {abs(orig_mdd):.0f}% 降到 {abs(dec_mdd):.0f}%，少跌約 {less_drop:.0f} 個百分點）"
    p_steps = []
    if af_names:
        p_steps.append({
            "title": f"先核對風險最高的 {len(af_names)} 檔比重（{'、'.join(af_names[:4])}，共 {_fmt_pct(af_w)}）",
            "detail": f"這 {len(af_names)} 檔雖然各有題材或大廠合作，但客觀財報都還在虧損、毛利偏低或現金流出（含興櫃無漲跌停保護）。先確認這幾檔合計比重是否超過自己能承受的波動範圍{mdd_hint}。",
        })
    else:
        p_steps.append({
            "title": "目前沒有財報嚴重失血股，降風險重點在控管同題材集中度",
            "detail": f"可優先檢視波動貢獻最高個股的比重，並評估是否保留現金緩衝{mdd_hint}。",
        })
    if hw_names:
        p_steps.append({
            "title": f"這 {len(hw_names)} 檔本業已有獲利，先對照關鍵數字再評估（{'、'.join(hw_names[:5])}）",
            "detail": "這幾檔都有真實獲利或大廠訂單，但也各有籌碼賣壓、存貨、成本競爭或興櫃流動性等具體變數；急跌日可先逐檔核對下方檢查條件，不必只看單日漲跌作判斷。",
        })
    p_steps.append({
        "title": "檢視整包的低波動緩衝與現金比例",
        "detail": gap_line,
    })

    # ── 心態 2：想精簡重疊、調整體質 ──
    u_steps = []
    if theme_rankings:
        top_tr = theme_rankings[0]
        u_steps.append({
            "title": f"同題材集中度偏高（{top_tr['count']} 檔押在「{top_tr['theme']}」，共 {_fmt_pct(top_tr['weight'])}）",
            "detail": f"純財報體質排序：{top_tr['ranking_text']}。{top_tr['tip']}",
        })
        if len(theme_rankings) >= 2 and theme_rankings[1]["count"] >= 3:
            tr2 = theme_rankings[1]
            u_steps.append({
                "title": f"第二大重疊「{tr2['theme']}」也達 {_fmt_pct(tr2['weight'])}（{tr2['count']} 檔）",
                "detail": f"純財報體質排序：{tr2['ranking_text']}。{tr2['tip']}",
            })
    if af_names:
        u_steps.append({
            "title": f"把「尚未靠財報轉穩」與「本業已賺錢」的比重清楚區隔（{'、'.join(af_names[:4])}）",
            "detail": "無論題材想像空間多大，還沒靠正式財報證明穩定獲利與正向現金流的公司，本質都屬於高風險部位，承受度需與成熟獲利股分開評估。",
        })
    peer_samples = []
    for ps in ((rv.get("rebalance") or {}).get("peer_swaps") or [])[:2]:
        for pp in (ps.get("peers") or [])[:2]:
            cy = pp.get("cum_yoy")
            cy_s = f"今年營收 {cy:+.0f}%" if cy is not None else "今年營收未揭露"
            peer_samples.append(f"{pp['name']}（{ps['industry']}，{cy_s}）")
    peer_note = f" 若想做功課比對同業體質，公開資料裡營收與獲利較強的對照樣本如：{'、'.join(peer_samples[:3])}（僅供研究對照，非推薦）。" if peer_samples else ""
    u_steps.append({
        "title": "結構缺口盤點",
        "detail": gap_line + peer_note,
    })

    # ── 心態 3：先不想動，告訴我底線在哪 ──
    profitable_all = cushion + solid_high_vol + hold_watch
    prof_preview = profitable_all[:3]
    prof_rest = [x["name"] for x in profitable_all[3:]]
    prof_rest_note = f"；其餘 {len(prof_rest)} 檔（{'、'.join(prof_rest)}）的檢查條件請直接對照下方各股卡片" if prof_rest else ""

    if action_first:
        w_step2 = {
            "title": f"把高風險標的的「重審底線」寫下來（{'、'.join(af_names[:4])}）",
            "detail": "暫時不動可以，但題材再好也要有明確底線，避免無限期等待：" + "；".join(
                f"{x['name']}：{x['line'].rstrip('。')}" for x in action_first[:4]
            ) + "。",
        }
    else:
        w_step2 = {
            "title": f"把重點追蹤標的的「重審底線」寫下來（{'、'.join(hw_names[:3])}）",
            "detail": "；".join(f"{x['name']}：{x['line'].rstrip('。')}" for x in hold_watch[:3]) + "。" if hold_watch else "按月追蹤各檔營收與季報即可。",
        }

    w_steps = [
        {
            "title": "先把 2 個最重要的「定期檢查日」設進手機行事曆",
            "detail": "① 每月 10 號（核對月營收有沒有續強，特別盯虧損轉機與早期研發股）；② 明年 3 月（第 4 季正式季報，確認毛利率、庫存消化與本業獲利進度）。",
        },
        w_step2,
        {
            "title": f"全部 {len(profitable_all)} 檔本業已獲利標的，照關鍵指標定期檢查",
            "detail": ("；".join(f"{x['name']}：{x['line'].rstrip('。')}" for x in prof_preview) + prof_rest_note + "。") if prof_preview else "定期對照每月營收與季報即可。",
        },
    ]

    clean_grp = lambda lst: [{k: v for k, v in x.items() if k != "_sc"} for x in lst]
    return {
        "groups": {
            "action_first": clean_grp(action_first),
            "hold_watch": clean_grp(hold_watch),
            "solid_high_vol": clean_grp(solid_high_vol),
            "cushion": clean_grp(cushion),
        },
        "gap_line": gap_line,
        "theme_rankings": theme_rankings,
        "modes": [
            {
                "id": "protect",
                "label": "怕再大跌，想先降風險",
                "headline": (
                    f"先核對風險最高的 {len(af_names)} 檔比重（{'、'.join(af_names[:3])}，共 {_fmt_pct(af_w)}），本業已獲利標的逐檔對照檢查條件，並盤點低波動緩衝缺口。"
                    if af_names else "重點在控管同題材集中度，並評估低波動緩衝與現金比例。"
                ),
                "steps": p_steps[:3],
            },
            {
                "id": "upgrade",
                "label": "想精簡重疊、調整體質",
                "headline": (
                    f"同題材先用純財報體質排序比較成熟度，把尚未穩定獲利的高風險部位與本業獲利股分開評估，並盤點{'低波動緩衝缺口' if not cush_names else '題材集中度'}。"
                ),
                "steps": u_steps[:3],
            },
            {
                "id": "wait",
                "label": "先不想動，告訴我底線在哪",
                "headline": "暫時不動也可以，但先記下定期檢查日與每檔重審底線，條件失守時才不會無限期硬撐。",
                "steps": w_steps[:3],
            },
        ],
    }
