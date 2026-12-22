"""組合風控引擎：Ledoit-Wolf 協方差收縮 × 階層風險平價（HRP）× 歷史條件風險值（CVaR 95%）。

數學方法論參考（純原創 NumPy 實作，零重型外部優化器依賴）：
- Ledoit & Wolf (2004), "Honey, I Shrunk the Sample Covariance Matrix"（常數相關目標收縮）
- Marcos López de Prado (2016), "Building Diversified Portfolios that Outperform Out-of-Sample"（HRP 準對角化與遞迴二分）
- skfolio (BSD-3-Clause) 階層風險平價搭配條件風險值（HRP-CVaR）配置設計理念

核心目的：解決台股 AI／供應鏈持股常見的高相關群組共振盲點——一般反波動率（Inverse Volatility）
會把 4 檔走勢高度同步的同族群股票當成 4 個獨立押注重複加權；HRP-CVaR 先以收縮相關距離建樹分群，
再以叢集整體尾部風險（CVaR 95%）做階層二分，自動壓抑高共振群組並平衡極端大跌尾部損失。

嚴格遵守：零買賣推介禁語、零 LaTeX、100% 離線確定性計算。
"""
from __future__ import annotations

import math
from typing import Any

import numpy as np

try:
    from scipy.cluster.hierarchy import fcluster as _scipy_fcluster
    from scipy.cluster.hierarchy import linkage as _scipy_linkage
    from scipy.spatial.distance import squareform as _scipy_squareform
    _HAS_SCIPY = True
except Exception:  # pragma: no cover
    _HAS_SCIPY = False


def ledoit_wolf_shrinkage(returns: np.ndarray) -> tuple[np.ndarray, float, np.ndarray]:
    """Ledoit-Wolf (2004) 常數相關目標協方差收縮（純 NumPy 閉式解）。

    Parameters
    ----------
    returns : np.ndarray
        形狀 (T, N) 之對齊日報酬矩陣（小數，例如 0.01 代表 +1%）。

    Returns
    -------
    cov_shrunk : np.ndarray
        形狀 (N, N) 之收縮後單日協方差矩陣（嚴格對稱半正定）。
    delta : float
        收縮強度（0.0 = 純樣本協方差，1.0 = 純常數相關目標）。
    corr_shrunk : np.ndarray
        由收縮協方差正規化得出之相關係數矩陣（對角線嚴格為 1.0）。
    """
    R = np.asarray(returns, dtype=float)
    if R.ndim != 2 or R.shape[0] < 3 or R.shape[1] < 2:
        raise ValueError("ledoit_wolf_shrinkage 需要形狀至少 (3, 2) 之二維報酬矩陣")
    if not np.all(np.isfinite(R)):
        raise ValueError("ledoit_wolf_shrinkage 不接受含 NaN 或 Inf 之報酬矩陣")

    T, N = R.shape
    X = R - np.mean(R, axis=0, keepdims=True)
    # 依 Ledoit-Wolf (2004) 採用 1/T 樣本協方差做漸近收縮估計
    S = (X.T @ X) / float(T)
    S = 0.5 * (S + S.T)

    var = np.maximum(np.diag(S), 1e-12)
    sd = np.sqrt(var)
    inv_sd = 1.0 / sd
    sample_corr = np.clip(S * np.outer(inv_sd, inv_sd), -1.0, 1.0)
    np.fill_diagonal(sample_corr, 1.0)

    # 常數相關目標矩陣 F：保留各股自身樣本變異數，非對角線改採全矩陣平均相關 r_bar
    r_bar = float((np.sum(sample_corr) - N) / max(1, N * (N - 1)))
    r_bar = float(np.clip(r_bar, -0.95, 0.99))
    F = r_bar * np.outer(sd, sd)
    np.fill_diagonal(F, var)

    # pi_hat = sum_{i,j} AsyVar(sqrt(T) * S_ij)
    Y = X * X
    phi_mat = (Y.T @ Y) / float(T) - (S * S)
    pi_hat = float(np.sum(phi_mat))

    # rho_hat = 對角項 + 非對角漸近協方差項（Ledoit-Wolf 2004 Appendix B）
    rho_diag = float(np.sum(np.diag(phi_mat)))
    # theta_ii_ij = (1/T) sum_t (X_ti^2 - S_ii)(X_ti X_tj - S_ij) = (1/T)(X^3)^T X - S_ii * S_ij
    X3 = X * Y
    theta_mat = (X3.T @ X) / float(T) - (var[:, None] * S)
    np.fill_diagonal(theta_mat, 0.0)
    sd_ratio = sd[None, :] / sd[:, None]  # ratio[i, j] = sd_j / sd_i
    rho_off = float(r_bar * np.sum(sd_ratio * theta_mat))
    rho_hat = rho_diag + rho_off

    gamma_hat = float(np.sum((F - S) ** 2))
    if gamma_hat <= 1e-16:
        delta = 0.0
    else:
        kappa = (pi_hat - rho_hat) / gamma_hat
        delta = float(np.clip(kappa / float(T), 0.0, 1.0))

    cov_shrunk = delta * F + (1.0 - delta) * S
    cov_shrunk = 0.5 * (cov_shrunk + cov_shrunk.T)

    # 特徵值極小正下限保護，確保嚴格正定
    eigvals, eigvecs = np.linalg.eigh(cov_shrunk)
    eigvals_pos = np.maximum(eigvals, 1e-10)
    cov_shrunk = (eigvecs * eigvals_pos) @ eigvecs.T
    cov_shrunk = 0.5 * (cov_shrunk + cov_shrunk.T)

    d_s = np.sqrt(np.maximum(np.diag(cov_shrunk), 1e-12))
    corr_shrunk = np.clip(cov_shrunk / np.outer(d_s, d_s), -1.0, 1.0)
    np.fill_diagonal(corr_shrunk, 1.0)
    return cov_shrunk, round(delta, 4), corr_shrunk


def portfolio_cvar(
    returns: np.ndarray,
    weights: np.ndarray,
    *,
    alpha: float = 0.05,
) -> dict[str, Any]:
    """計算組合歷史單日 VaR 與 CVaR（Expected Shortfall）及各股 Euler 尾部風險貢獻。

    回傳值皆以正損失百分比表示（例如 daily_cvar_pct = 3.25 代表最差 5% 交易日平均單日跌 3.25%），
    並保證 daily_cvar_pct >= daily_var_pct。
    """
    R = np.asarray(returns, dtype=float)
    w = np.asarray(weights, dtype=float)
    if R.ndim != 2 or w.ndim != 1 or R.shape[1] != w.shape[0] or not np.all(np.isfinite(w)):
        return {
            "alpha": alpha,
            "tail_days": 0,
            "daily_var_pct": None,
            "daily_cvar_pct": None,
            "component_cvar_pct": [],
        }
    finite_rows = np.all(np.isfinite(R), axis=1)
    R = R[finite_rows]
    if R.shape[0] < 5:
        return {
            "alpha": alpha,
            "tail_days": 0,
            "daily_var_pct": None,
            "daily_cvar_pct": None,
            "component_cvar_pct": [],
        }

    w_sum = float(np.sum(w))
    w_n = (w / w_sum) if w_sum > 1e-12 else np.full_like(w, 1.0 / len(w))
    port_r = R @ w_n
    T = len(port_r)
    k = max(1, min(T, int(math.ceil(alpha * T))))
    order = np.argsort(port_r)
    tail_idx = order[:k]

    var_loss = max(0.0, float(-port_r[tail_idx[-1]]))
    cvar_loss = max(var_loss, float(-np.mean(port_r[tail_idx])))
    # Euler 加性分解：每檔在組合最差 k 天的加權平均負報酬
    comp = -w_n * np.mean(R[tail_idx, :], axis=0)
    comp_sum = float(np.sum(comp))
    comp_share = (
        [round(float(x / comp_sum) * 100.0, 1) for x in comp]
        if abs(comp_sum) > 1e-12
        else [round(float(x) * 100.0, 1) for x in w_n]
    )
    return {
        "alpha": alpha,
        "tail_days": k,
        "daily_var_pct": round(var_loss * 100.0, 2),
        "daily_cvar_pct": round(cvar_loss * 100.0, 2),
        "component_cvar_pct": comp_share,
    }


def _numpy_average_linkage(dist_mat: np.ndarray) -> np.ndarray:
    """純 NumPy 凝聚式平均連結（UPGMA）階層聚類，作為無 SciPy 環境之確定性備援。"""
    N = dist_mat.shape[0]
    clusters: dict[int, list[int]] = {i: [i] for i in range(N)}
    next_id = N
    Z = np.zeros((N - 1, 4), dtype=float)

    for step in range(N - 1):
        cids = sorted(clusters.keys())
        best_pair = (cids[0], cids[1])
        best_d = float("inf")
        for idx_a in range(len(cids)):
            ca = cids[idx_a]
            ma = clusters[ca]
            for idx_b in range(idx_a + 1, len(cids)):
                cb = cids[idx_b]
                mb = clusters[cb]
                sub = dist_mat[np.ix_(ma, mb)]
                d = float(np.mean(sub))
                if d < best_d:
                    best_d = d
                    best_pair = (ca, cb)
        ca, cb = best_pair
        merged = clusters.pop(ca) + clusters.pop(cb)
        clusters[next_id] = merged
        Z[step] = [ca, cb, best_d, len(merged)]
        next_id += 1
    return Z


def _quasi_diag(link: np.ndarray, n_assets: int) -> list[int]:
    """依階層聚類樹執行準對角化（Quasi-Diagonalization），回傳葉節點順序。"""
    link_int = link.astype(int)
    sort_ix = [int(link_int[-1, 0]), int(link_int[-1, 1])]
    while any(x >= n_assets for x in sort_ix):
        nxt: list[int] = []
        for idx in sort_ix:
            if idx < n_assets:
                nxt.append(idx)
            else:
                row = link_int[idx - n_assets]
                nxt.append(int(row[0]))
                nxt.append(int(row[1]))
        sort_ix = nxt
    return sort_ix


def _asset_risk_floor(
    cov: np.ndarray,
    returns: np.ndarray | None,
    risk_measure: str = "cvar",
    alpha: float = 0.05,
) -> float:
    """計算退化（停牌／全 0 報酬／無下跌觀測）資產之中性風險填補值（P2-1）。

    設計原則：
    - 真實有波動的防禦股保留其自身真實 CVaR／變異數，不人為墊高。
    - 缺乏價格發現（cv <= 1e-6 或 var <= 1e-10）之停牌或全 0 報酬資產並非無風險資產，
      改以全體有觀測資產之中位數風險（1.0x median）填補，避免因風險趨近 0 而反常吞掉大多數權重。
    """
    if risk_measure == "cvar" and returns is not None and returns.shape[0] >= 10:
        T, N = returns.shape
        k = max(1, min(T, int(math.ceil(alpha * T))))
        pos = []
        for j in range(N):
            sr = np.sort(returns[:, j])
            cv = float(-np.mean(sr[:k]))
            if cv > 1e-6:
                pos.append(cv)
        if pos:
            return max(1e-3, float(np.median(pos)))
        return 1e-3
    diag = np.diag(cov)
    pos_v = [float(v) for v in diag if v > 1e-8]
    if pos_v:
        return max(1e-6, float(np.median(pos_v)))
    return 1e-6


def _cluster_risk(
    cov: np.ndarray,
    returns: np.ndarray | None,
    items: list[int],
    risk_measure: str = "cvar",
    alpha: float = 0.05,
    risk_floor: float | None = None,
) -> float:
    """計算子叢集整體風險尺規（cvar 模式用歷史 CVaR95，variance 模式用變異數），對退化停牌資產採中性風險填補。"""
    sub_cov = cov[np.ix_(items, items)]
    neutral_risk = risk_floor if risk_floor is not None else _asset_risk_floor(cov, returns, risk_measure, alpha)
    if risk_measure == "cvar" and returns is not None and returns.shape[0] >= 10:
        sub_r = returns[:, items]
        T = sub_r.shape[0]
        k = max(1, min(T, int(math.ceil(alpha * T))))
        indiv_cvar = []
        for j in range(len(items)):
            sr = np.sort(sub_r[:, j])
            cv = float(-np.mean(sr[:k]))
            # 僅針對退化（停牌／無下跌觀測）資產套用中性中位數風險；真實低波股維持其實測值
            indiv_cvar.append(cv if cv > 1e-6 else neutral_risk)
        inv_r = np.array([1.0 / max(v, 1e-4) for v in indiv_cvar], dtype=float)
        w_c = inv_r / float(np.sum(inv_r))
        pr = sub_r @ w_c
        sr_p = np.sort(pr)
        cvar_c = float(-np.mean(sr_p[:k]))
        return cvar_c if cvar_c > 1e-6 else neutral_risk
    raw_diag = np.diag(sub_cov)
    diag = np.where(raw_diag > 1e-8, raw_diag, neutral_risk)
    ivp = (1.0 / diag) / float(np.sum(1.0 / diag))
    raw_var = float(ivp @ sub_cov @ ivp)
    var_c = raw_var if raw_var > 1e-8 else neutral_risk
    return math.sqrt(var_c) if risk_measure == "cvar" else var_c


def _subtree_leaves(node_id: int, link_int: np.ndarray, n_assets: int) -> list[int]:
    """回傳階層聚類樹節點 node_id 底下之全部葉節點索引清單（維持樹序）。"""
    if node_id < n_assets:
        return [node_id]
    row = link_int[node_id - n_assets]
    return _subtree_leaves(int(row[0]), link_int, n_assets) + _subtree_leaves(int(row[1]), link_int, n_assets)


def compute_hrp_weights(
    cov: np.ndarray,
    corr: np.ndarray,
    *,
    returns: np.ndarray | None = None,
    risk_measure: str = "cvar",
    alpha: float = 0.05,
    linkage_method: str = "ward",
) -> tuple[np.ndarray, list[int], np.ndarray]:
    """階層風險平價（樹狀分支 HRP-CVaR / HRP-Var）權重計算。

    採用真實聚類樹父子分支遞迴二分（借鏡 skfolio HERC/HRP 現代階層平價精神），
    避免傳統機械對半切（len//2）將獨立分散標的與高共振族群錯切進同一半區。
    """
    cov = np.asarray(cov, dtype=float)
    corr = np.asarray(corr, dtype=float)
    if corr.ndim != 2 or corr.shape[0] != corr.shape[1] or corr.shape[0] < 1:
        raise ValueError("compute_hrp_weights 需要至少 1x1 之方陣相關矩陣")
    if cov.shape != corr.shape:
        raise ValueError("compute_hrp_weights 協方差與相關矩陣維度不一致")
    if not np.all(np.isfinite(corr)) or not np.all(np.isfinite(cov)):
        raise ValueError("compute_hrp_weights 不接受含 NaN 或 Inf 之矩陣")
    if returns is not None:
        r_arr = np.asarray(returns, dtype=float)
        if not np.all(np.isfinite(r_arr)):
            raise ValueError("compute_hrp_weights 不接受含 NaN 或 Inf 之報酬矩陣")
    N = corr.shape[0]
    if N == 1:
        return np.array([1.0]), [0], np.zeros((0, 4))

    dist = np.sqrt(np.maximum(0.0, 0.5 * (1.0 - np.clip(corr, -1.0, 1.0))))
    np.fill_diagonal(dist, 0.0)
    dist = 0.5 * (dist + dist.T)

    if _HAS_SCIPY and N >= 2:
        condensed = _scipy_squareform(dist, checks=False)
        method = linkage_method if linkage_method in ("ward", "single", "complete", "average") else "ward"
        link = _scipy_linkage(condensed, method=method)
    else:
        link = _numpy_average_linkage(dist)

    link_int = link.astype(int)
    sort_ix = _quasi_diag(link, N)
    w = np.ones(N, dtype=float)
    r_floor = _asset_risk_floor(cov, returns, risk_measure=risk_measure, alpha=alpha)

    def _split_node(node_id: int) -> None:
        if node_id < N:
            return
        row = link_int[node_id - N]
        left_id, right_id = int(row[0]), int(row[1])
        left_leaves = _subtree_leaves(left_id, link_int, N)
        right_leaves = _subtree_leaves(right_id, link_int, N)
        r_left = _cluster_risk(cov, returns, left_leaves, risk_measure=risk_measure, alpha=alpha, risk_floor=r_floor)
        r_right = _cluster_risk(cov, returns, right_leaves, risk_measure=risk_measure, alpha=alpha, risk_floor=r_floor)
        denom = r_left + r_right
        alloc_left = (1.0 - r_left / denom) if denom > 1e-12 else 0.5
        w[left_leaves] *= alloc_left
        w[right_leaves] *= (1.0 - alloc_left)
        _split_node(left_id)
        _split_node(right_id)

    root_id = 2 * N - 2
    _split_node(root_id)

    w = np.maximum(w, 0.0)
    w_sum = float(np.sum(w))
    w = (w / w_sum) if w_sum > 1e-12 else np.full(N, 1.0 / N)
    return w, sort_ix, link


def _extract_clusters(
    link: np.ndarray,
    sort_ix: list[int],
    codes: list[str],
    names: list[str],
    corr_shrunk: np.ndarray,
    w_orig: np.ndarray,
    w_hrp: np.ndarray,
) -> list[dict[str, Any]]:
    """將聚類樹切為可讀之高相關風險群組，直觀呈現 HRP 如何壓制共振群組。"""
    N = len(codes)
    if N < 2:
        return []
    k_target = min(4, max(2, N // 2))
    if _HAS_SCIPY and link.shape[0] >= 1:
        labels = _scipy_fcluster(link, t=k_target, criterion="maxclust")
        groups: dict[int, list[int]] = {}
        for idx, lbl in enumerate(labels):
            groups.setdefault(int(lbl), []).append(idx)
    else:
        # 依準對角化順序切分
        step = max(1, math.ceil(N / k_target))
        groups = {
            g_id + 1: sort_ix[i : i + step]
            for g_id, i in enumerate(range(0, N, step))
            if sort_ix[i : i + step]
        }

    out: list[dict[str, Any]] = []
    for cid, idxs in enumerate(sorted(groups.values(), key=lambda m: -float(np.sum(w_orig[m]))), 1):
        if len(idxs) >= 2:
            sub_c = corr_shrunk[np.ix_(idxs, idxs)]
            intra_corr = round(float((np.sum(sub_c) - len(idxs)) / (len(idxs) * (len(idxs) - 1))), 2)
        else:
            intra_corr = None
        out.append({
            "cluster_id": cid,
            "count": len(idxs),
            "codes": [codes[i] for i in idxs],
            "names": [names[i] for i in idxs],
            "intra_corr": intra_corr,
            "orig_weight_pct": round(float(np.sum(w_orig[idxs])) * 100.0, 1),
            "hrp_weight_pct": round(float(np.sum(w_hrp[idxs])) * 100.0, 1),
        })
    return out


def compute_hrp_cvar_analysis(
    returns: np.ndarray,
    codes: list[str],
    names: list[str],
    orig_weights: np.ndarray,
    *,
    invested_total_pct: float = 100.0,
    alpha: float = 0.05,
) -> dict[str, Any]:
    """一站式產出 Ledoit-Wolf 收縮協方差、原配置 vs HRP-CVaR 尾部風控比較與沙盒權重字典。"""
    R = np.asarray(returns, dtype=float)
    N = len(codes)
    if R.ndim != 2 or R.shape[0] < 20 or R.shape[1] != N or N < 2:
        return {"ready": False, "reason": "共同有效交易日不足 20 日或標的少於 2 檔，無法執行 Ledoit-Wolf 與 HRP-CVaR"}

    w_orig = np.asarray(orig_weights, dtype=float)
    w_orig = np.maximum(w_orig, 0.0)
    w_orig = (w_orig / float(np.sum(w_orig))) if float(np.sum(w_orig)) > 1e-12 else np.full(N, 1.0 / N)

    cov_s, delta, corr_s = ledoit_wolf_shrinkage(R)
    w_hrp_cvar, sort_ix, link = compute_hrp_weights(cov_s, corr_s, returns=R, risk_measure="cvar", alpha=alpha)
    w_hrp_var, _, _ = compute_hrp_weights(cov_s, corr_s, returns=None, risk_measure="variance", alpha=alpha)

    def _metrics(w: np.ndarray) -> dict[str, Any]:
        vol_ann = math.sqrt(max(float(w @ cov_s @ w) * 252.0, 1e-12)) * 100.0
        q_w = float(w @ np.maximum(corr_s, 0.0) @ w)
        enb = min(float(N), max(1.0, 1.0 / max(q_w, 1e-6)))
        cv = portfolio_cvar(R, w, alpha=alpha)
        return {
            "ann_vol_pct": round(vol_ann, 1),
            "effective_bets": round(enb, 1),
            "daily_var95_pct": cv["daily_var_pct"],
            "daily_cvar95_pct": cv["daily_cvar_pct"],
            "component_cvar_pct": cv["component_cvar_pct"],
        }

    orig_m = _metrics(w_orig)
    hrp_m = _metrics(w_hrp_cvar)

    # 換算成沙盒百分比權重（總和精準對齊 invested_total_pct，避免浮點誤差）
    scale = max(0.0, float(invested_total_pct))
    scaled = [round(float(x) * scale, 2) for x in w_hrp_cvar]
    if scaled and scale > 0:
        diff = round(scale - sum(scaled), 2)
        max_i = int(np.argmax(scaled))
        scaled[max_i] = round(max(0.0, scaled[max_i] + diff), 2)
    weights_pct = {codes[i]: scaled[i] for i in range(N)}
    weights_pct["CASH"] = 0.0

    scaled_var = [round(float(x) * scale, 2) for x in w_hrp_var]
    if scaled_var and scale > 0:
        diff_v = round(scale - sum(scaled_var), 2)
        max_iv = int(np.argmax(scaled_var))
        scaled_var[max_iv] = round(max(0.0, scaled_var[max_iv] + diff_v), 2)
    weights_var_pct = {codes[i]: scaled_var[i] for i in range(N)}
    weights_var_pct["CASH"] = 0.0

    clusters = _extract_clusters(link, sort_ix, codes, names, corr_s, w_orig, w_hrp_cvar)
    cvar_delta = (
        round(hrp_m["daily_cvar95_pct"] - orig_m["daily_cvar95_pct"], 2)
        if (hrp_m["daily_cvar95_pct"] is not None and orig_m["daily_cvar95_pct"] is not None)
        else None
    )

    return {
        "ready": True,
        "aligned_days": int(R.shape[0]),
        "alpha": alpha,
        "shrinkage_delta": delta,
        "linkage_backend": "scipy_ward" if _HAS_SCIPY else "numpy_average",
        "cluster_order_codes": [codes[i] for i in sort_ix],
        "cluster_order_names": [names[i] for i in sort_ix],
        "clusters": clusters,
        "orig_metrics": orig_m,
        "hrp_cvar_metrics": hrp_m,
        "cvar95_delta_pp": cvar_delta,
        "weights_hrp_cvar": weights_pct,
        "weights_hrp_var": weights_var_pct,
        "note": (
            f"以 {int(R.shape[0])} 個共同交易日執行 Ledoit-Wolf 協方差收縮（收縮係數 {delta:.2f}）"
            f"與階層風險平價 HRP-CVaR95，純歷史尾部風險試算，不構成配置建議。"
        ),
    }
