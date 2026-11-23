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
        "effective_bets": round(enb_weighted, 1),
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
            "extra_preset": {"id": "de_correlate", "label": "分散同向重疊＋留 2 成現金", "desc": "降低同方向高重疊比重並保留 20% 現金安全墊（純歷史試算）", "weights": w_dec},
        },
    }


def _plain_strength_score(row: dict, bucket: str, rc: dict | None) -> tuple[float, str]:
    """依公開財報與籌碼給出客觀體質排序分數與一句簡評（用於同題材強弱對決，非買賣評級）。"""
    c = row.get("card") or {}
    m = row.get("m") or {}
    fin = c.get("fin") or {}
    fcf = (fin.get("fcf") or {}).get("fcf")
    ttm = c.get("ttm_eps")
    rev = c.get("revenue") or m.get("revenue") or {}
    cum_yoy = rev.get("cum_yoy")
    db = row.get("debate") or {}
    stance = db.get("stance") or ""
    market = row.get("market")

    sc = 0.0
    if bucket == "core":
        sc += 45
    elif bucket == "watch":
        sc += 25
    elif bucket == "blind":
        sc += 10
    else:
        sc -= 15

    if market == "esb":
        if db.get("role") == "moonshot":
            sc += 12
            note = "前瞻核心設計卡位（研發期）"
        elif "獲利" in stance:
            sc += 18
            note = "興櫃但本業已賺錢、營收創高"
        else:
            sc -= 20
            note = "興櫃且還在虧損、資料少"
        return sc, note

    if ttm is not None:
        if ttm >= 3.0:
            sc += 20
        elif ttm > 0.5:
            sc += 10
        elif ttm > 0:
            sc -= 5
        else:
            sc -= 25
    if fcf is not None:
        sc += 12 if fcf > 0 else -12
    if cum_yoy is not None:
        if cum_yoy >= 20:
            sc += 10
        elif cum_yoy < 0:
            sc -= 10
    if rc and rc.get("vol60", 0) >= 80:
        sc -= 8

    if ttm is not None and ttm < 0:
        note = "近一年還在虧損"
    elif ttm is not None and ttm <= 0.5 and fcf is not None and fcf < 0:
        note = "近一年幾乎沒賺、現金流出"
    elif fcf is not None and fcf > 0 and (cum_yoy is None or cum_yoy >= 15):
        note = "本業有賺錢、現金流穩"
    elif fcf is not None and fcf > 0:
        note = "獲利與現金流較穩"
    elif cum_yoy is not None and cum_yoy >= 20:
        note = "營收高成長、現金偏緊"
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
    """產出「1+3 行動導向決策劇本」：
    - 3 組明確處理節奏（action_first 先決定去留與比重 / hold_watch 先別亂砍等開獎 / anchor 相對穩或抗震緩衝）
    - 同題材體質強弱排序（回答重疊這麼多到底先看誰）
    - 3 種用戶心態一鍵劇本（protect 怕再大跌 / upgrade 精簡重疊調體質 / wait 先不動看底線）
    純白話、不含投顧下單禁詞、全動態由本組合真實數據生成。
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
    cushion_codes = {x.get("code") or x.get("name") for x in ((rv.get("stress") or {}).get("cushion") or [])}

    action_first, moonshot, hold_watch, anchor = [], [], [], []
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
        stance = db.get("stance") or ""
        role = db.get("role") or ""
        s_val, s_note = _plain_strength_score(r, bkt, rc)
        row_strength[r["name"]] = (s_val, s_note)

        why = pl.get("why_watch") or "近期波動或基本面訊號需持續留意。"
        watch_next = pl.get("watch_next") or "看每月 10 號月營收與下季財報。"

        # 分入 4 種實戰處理節奏（不把有真實技術護城河的早期前瞻卡位跟失血股混為一談）
        is_loss_esb = (r.get("market") == "esb" and "獲利" not in stance and role != "moonshot")
        is_low_vol_cushion = (rc is not None and rc.get("vol60", 99) <= 35 and rc.get("avg_corr", 1) <= 0.32 and (yld or 0) >= 3.0)
        if role == "moonshot":
            moonshot.append({
                "code": r.get("code"), "name": r["name"], "weight": r.get("weight", 0.0),
                "tag": "前瞻核心卡位", "why": why, "line": watch_next, "_sc": s_val,
            })
        elif bkt == "review" or is_loss_esb or (ttm is not None and ttm < 0):
            if r.get("market") == "esb":
                tag = "興櫃・還在虧損"
            elif r.get("code") == top_risk_code and rc and rc.get("risk_diff", 0) >= 2.0:
                tag = "整包波動最大"
            elif ttm is not None and ttm < 0:
                tag = "轉機・待本業轉盈"
            else:
                tag = "財務與波動偏高"
            action_first.append({
                "code": r.get("code"), "name": r["name"], "weight": r.get("weight", 0.0),
                "tag": tag, "why": why, "line": watch_next, "_sc": s_val,
            })
        elif bkt == "core" or is_low_vol_cushion:
            tag = "整包抗震緩衝" if is_low_vol_cushion else "基本面最強"
            why_a = (
                f"整包裡最抗震的一檔，波動明顯小於科技股，且近一年殖利率約 {yld:.1f}%。"
                if is_low_vol_cushion else why
            )
            anchor.append({
                "code": r.get("code"), "name": r["name"], "weight": r.get("weight", 0.0),
                "tag": tag, "why": why_a, "line": watch_next, "_sc": s_val,
            })
        else:
            if r.get("market") == "esb":
                tag = "興櫃・已有獲利"
            elif rc and rc.get("risk_diff", 0) >= 2.5:
                tag = "本業穩・但晃動大"
            else:
                tag = "本業未壞・等開獎"
            hold_watch.append({
                "code": r.get("code"), "name": r["name"], "weight": r.get("weight", 0.0),
                "tag": tag, "why": why, "line": watch_next, "_sc": s_val,
            })

    action_first.sort(key=lambda x: (x["_sc"], -x["weight"]))
    moonshot.sort(key=lambda x: -x["weight"])
    hold_watch.sort(key=lambda x: (-x["weight"], -x["_sc"]))
    anchor.sort(key=lambda x: (-x["_sc"], -x["weight"]))

    # 同題材強弱排序（對重疊 >= 2 檔的主題排出體質高低，讓用戶知道重疊要精簡時先看誰）
    theme_rankings = []
    for cl in (an.get("theme_clusters") or [])[:3]:
        mems = []
        for nm in cl["members"]:
            sv, sn = row_strength.get(nm, (0.0, "體質一般"))
            mems.append({"name": nm, "score": sv, "note": sn})
        mems.sort(key=lambda x: -x["score"])
        chain = " ＞ ".join(f"{x['name']}（{x['note']}）" for x in mems)
        weak_tail = [x["name"] for x in mems[1:] if x["score"] < mems[0]["score"] - 10]
        tip = (
            f"若不想把資金重複壓在「{cl['theme']}」，依目前財報體質排序可優先從 {'、'.join(weak_tail[:2])} 檢討比重。"
            if weak_tail else f"這 {cl['count']} 檔走勢高度綁定，適合一起算在同一個題材總比重裡看。"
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
    ms_names = [x["name"] for x in moonshot]
    ms_w = round(sum(x["weight"] for x in moonshot), 1)
    hw_names = [x["name"] for x in hold_watch]
    an_names = [x["name"] for x in anchor]
    total_n = len(rows)

    # 組合缺口一句話
    if not anchor:
        gap_line = "你整包目前沒有半檔抗震防禦股（0 檔）。未來只要挪出資金，別再買同題材的熱門科技股，優先改看「跟 AI 走勢脫鉤、有穩定獲利與股息」的方向。"
    else:
        gap_line = f"你整包目前有 {'、'.join(an_names[:2])} 撐住底盤；若未來要挪動資金，重點是分散掉過度集中的熱門題材，不要把所有資金壓在同一邊。"

    # ── 心態 1：怕再大跌，想先降風險 ──
    mdd_hint = ""
    if orig_mdd is not None and dec_mdd is not None and abs(orig_mdd) - abs(dec_mdd) >= 2.0:
        less_drop = round(abs(orig_mdd) - abs(dec_mdd), 0)
        mdd_hint = f"（歷史試算：把高重疊部位往下降並留 2 成現金，過去兩年最慘跌幅可從 {abs(orig_mdd):.0f}% 降到 {abs(dec_mdd):.0f}%，少跌約 {less_drop:.0f} 個百分點）"
    p_steps = []
    if af_names:
        p_steps.append({
            "title": f"先檢討波動最大／還沒靠財報轉穩的 {len(af_names)} 檔比重（{'、'.join(af_names[:4])}，共 {af_w:.0f}%）",
            "detail": f"這幾檔目前現金流出或還在等本業轉盈、震盪最劇烈。如果再遇急跌會睡不著，先決定這裡最多願意承受多少比重（若先前高檔已先獲利降過成本、只剩底倉，就照底倉節奏盯開獎即可）{mdd_hint}。",
        })
    else:
        p_steps.append({
            "title": "目前沒有嚴重財務失血股，降風險重點是「別把籌碼全壓在同一個題材」",
            "detail": f"可適度調整波動最高個股的比重、保留部分現金緩衝{mdd_hint}。",
        })
    if ms_names:
        p_steps.append({
            "title": f"前瞻技術卡位用「能陪它跑長線的衛星比重」拿著（{'、'.join(ms_names[:2])}，目前 {ms_w:.0f}%）",
            "detail": f"{'、'.join(ms_names[:2])} 勝在核心技術門檻與大廠結盟，目前還在研發期虧損很正常，不要拿本季獲利標準誤殺，只要確認比重在自己願意長放的範圍內即可。",
        })
    if hw_names:
        p_steps.append({
            "title": f"這 {len(hw_names)} 檔本業沒壞，先別在急跌時情緒亂砍（{'、'.join(hw_names[:4])}）",
            "detail": "這幾檔都有真實獲利或大訂單撐腰，近期下跌主要是大盤修正或短期籌碼逆風，急著一起砍掉容易砍在低點，先不動、照下方開獎日盯數字就好。",
        })
    if len(p_steps) < 3:
        p_steps.append({
            "title": "挪出來的資金怎麼擺？先留現金或補防禦缺口",
            "detail": gap_line,
        })

    # ── 心態 2：想精簡重疊、調整體質 ──
    u_steps = []
    if theme_rankings:
        top_tr = theme_rankings[0]
        u_steps.append({
            "title": f"同題材先分清產業鏈分工，別盲目重複押 {top_tr['count']} 檔：「{top_tr['theme']}」（共 {top_tr['weight']:.0f}%）",
            "detail": f"各檔定位對照：{top_tr['ranking_text']}。{top_tr['tip']}",
        })
        if len(theme_rankings) >= 2 and theme_rankings[1]["count"] >= 3:
            tr2 = theme_rankings[1]
            u_steps.append({
                "title": f"第二大重疊「{tr2['theme']}」也佔 {tr2['weight']:.0f}%（{tr2['count']} 檔）",
                "detail": f"各檔定位對照：{tr2['ranking_text']}。同題材留下各環節最有護城河或體質最紮實的標的，比全部平均壓更能抗震。",
            })
    if af_names:
        u_steps.append({
            "title": f"把「還在驗證期」與「本業已賺錢」的比重拉開（檢視 {'、'.join(af_names[:4])}）",
            "detail": "還沒靠財報證明穩定賺錢或現金流還在流出的標的，當作衛星部位看待，把主要比重放在獲利與訂單最紮實的核心股上，整包體質會穩非常多。",
        })
    peer_samples = []
    for ps in ((rv.get("rebalance") or {}).get("peer_swaps") or [])[:2]:
        for pp in (ps.get("peers") or [])[:2]:
            peer_samples.append(f"{pp['name']}（{ps['industry']}，今年營收 {pp['cum_yoy']:+.0f}%）")
    peer_note = f" 若想做功課比對同業體質，公開資料裡營收與獲利較強的對照樣本如：{'、'.join(peer_samples[:3])}（僅供研究對照，非推薦）。" if peer_samples else ""
    u_steps.append({
        "title": "下一步調整方向：補齊組合最缺的那塊拼圖",
        "detail": gap_line + peer_note,
    })

    # ── 心態 3：先不想動，告訴我底線在哪 ──
    w_steps = [
        {
            "title": "先把 2 個最重要的「開獎日」設進手機行事曆",
            "detail": "① 每月 10 號（看月營收有沒有續強，特別盯前瞻卡位與轉機股）；② 明年 3 月（第 4 季正式季報，確認庫存、毛利率與本業轉盈進度）。",
        },
        {
            "title": f"把高波動／轉機標的的「重審底線」先寫下來（{'、'.join((af_names or hw_names)[:3])}）",
            "detail": "不想現在動沒關係，但要約好「破底線就不再硬抱」：" + "；".join(
                f"{x['name']}：{x['line']}" for x in (action_first or hold_watch)[:3]
            ),
        },
        {
            "title": f"長線卡位與本業穩健股，照里程碑耐心等（{'、'.join([x['name'] for x in (moonshot + anchor + hold_watch)[:3]])}）",
            "detail": "；".join(f"{x['name']}：{x['line']}" for x in (moonshot + anchor + hold_watch)[:3]) or "定期對照每月營收與季報即可。",
        },
    ]

    clean_grp = lambda lst: [{k: v for k, v in x.items() if k != "_sc"} for x in lst]
    return {
        "groups": {
            "action_first": clean_grp(action_first),
            "moonshot": clean_grp(moonshot),
            "hold_watch": clean_grp(hold_watch),
            "anchor": clean_grp(anchor),
        },
        "gap_line": gap_line,
        "theme_rankings": theme_rankings,
        "modes": [
            {
                "id": "protect",
                "label": "怕再大跌，想先降風險",
                "headline": (
                    f"先檢討波動最大／財報待驗證的 {len(af_names)} 檔比重（{'、'.join(af_names[:3])}，共 {af_w:.0f}%），前瞻卡位留衛星比例、本業沒壞的先別急著砍{mdd_hint}。"
                    if af_names else f"重點是降低同題材過度集中、適度保留現金緩衝{mdd_hint}。"
                ),
                "steps": p_steps[:3],
            },
            {
                "id": "upgrade",
                "label": "想精簡重疊、調整體質",
                "headline": (
                    f"先看清楚同題材各自的產業鏈分工，把主力比重留在護城河最硬的標的，並補上整包最缺的{'抗震防禦股' if not anchor else '低相關分散部位'}。"
                ),
                "steps": u_steps[:3],
            },
            {
                "id": "wait",
                "label": "先不想動，告訴我底線在哪",
                "headline": "現在不動作也行，但先約好開獎鬧鐘與失守底線，才不會從「再等等看」變成一路硬撐。",
                "steps": w_steps[:3],
            },
        ],
    }
