"""資料來源分層標記（source_tier）與外流白名單防線。

設計原則（2026-11-26 跨家紅隊覆核定案）：
1. 不再只靠外部分享前的鍵名黑名單（如 ua_ / est_ 前綴），改於資料寫入層即強制標註 `source_tier`：
   - `public_official`：TWSE / TPEx / MOPS / TDCC / NDC / TAIFEX / US Treasury / CBOE / SEC EDGAR 官方公開資料。
   - `ua_private_data`：優分析個人訂閱結構化數值（單股共識、快速選股表、訂單能見度整表、同業池）。
   - `ua_private_ai_summary`：優分析站內第三方 AI 生成文字摘要（guides、stock-questions、ai/reports），
     除嚴禁對外分享／公開推播外，於個人私有研究介面亦強制標註「第三方 AI 摘要（未核實）」。
2. 外流防線採「預設白名單拒絕（Default-Deny Whitelist）」：
   - 任何對外分享（share.py）、公開研究頁、未授權外部通道，僅放行 `allowed_tiers = ("public_official",)`。
   - 凡帶非白名單 `source_tier` 或私有欄位鍵之巢狀節點一律遞迴剔除，並提供 `assert_no_private_leak` 供匯出前斷言。
"""
from __future__ import annotations

import copy
from typing import Any, Iterable

TIER_PUBLIC = "public_official"
TIER_UA_DATA = "ua_private_data"
TIER_UA_AI = "ua_private_ai_summary"

ALL_TIERS = frozenset({TIER_PUBLIC, TIER_UA_DATA, TIER_UA_AI})
PUBLIC_ONLY_TIERS = frozenset({TIER_PUBLIC})

UNVERIFIED_AI_NOTICE = "第三方 AI 摘要（未核實，僅供個人研究題目引導，結論須以官方財報與法說第一手數字核實）"

# 任何情況下只要屬於「僅公開」外流通道，都必須剔除的私有頂層／巢狀鍵名或前綴
PRIVATE_KEY_PREFIXES = ("ua_", "est_")
PRIVATE_EXACT_KEYS = frozenset({
    "ua", "ua_market", "ua_extras", "ua_asof", "ua_notice",
    "ua_guides", "ua_questions", "ua_peers",
    "g27", "fpe26", "fpe27",
})


def tag_record(obj: dict[str, Any], tier: str) -> dict[str, Any]:
    """回傳帶 `source_tier`（若為第三方 AI 摘要並附 `unverified_notice`）的副本。"""
    if tier not in ALL_TIERS:
        raise ValueError(f"未知 source_tier：{tier!r}（僅允許 {sorted(ALL_TIERS)}）")
    out = dict(obj)
    out["source_tier"] = tier
    if tier == TIER_UA_AI:
        out.setdefault("unverified_notice", UNVERIFIED_AI_NOTICE)
    return out


def is_tier_allowed(tier: str | None, allowed_tiers: Iterable[str] = PUBLIC_ONLY_TIERS) -> bool:
    """預設白名單檢查：未標記者視為不確定的無標籤結構（由鍵名規則處理）；已標記者必須嚴格落在白名單內。"""
    if tier is None:
        return True
    return str(tier) in set(allowed_tiers)


def _is_private_key(key: str) -> bool:
    if key in PRIVATE_EXACT_KEYS:
        return True
    return any(key.startswith(pref) for pref in PRIVATE_KEY_PREFIXES)


def strip_non_public(
    obj: Any,
    *,
    allowed_tiers: Iterable[str] = PUBLIC_ONLY_TIERS,
    drop_private_keys: bool = True,
) -> Any:
    """遞迴清理非白名單分層資料（回傳深拷貝清理結果，不修改原物件）。

    規則：
    - 若 dict 含有 `source_tier` 且值不在 `allowed_tiers`，整個節點於父層剔除（根節點則回傳空 dict）。
    - 若 `drop_private_keys=True` 且 `TIER_UA_DATA` 不在 `allowed_tiers`，同步剔除私有鍵名（`ua_*`、`est_*`、`ua`、`ua_market`、`ua_extras` 等）。
    - list 中被剔除的元素直接移除，不留 `None` 破洞。
    """
    allowed = set(allowed_tiers)
    enforce_key_drop = bool(drop_private_keys and (TIER_UA_DATA not in allowed and TIER_UA_AI not in allowed))

    def _walk(node: Any) -> tuple[bool, Any]:
        if isinstance(node, dict):
            tier = node.get("source_tier")
            if tier is not None and str(tier) not in allowed:
                return False, None
            res: dict[str, Any] = {}
            for k, v in node.items():
                if enforce_key_drop and isinstance(k, str) and _is_private_key(k):
                    continue
                keep, cleaned = _walk(v)
                if keep:
                    res[k] = cleaned
            return True, res
        if isinstance(node, list):
            arr = []
            for item in node:
                keep, cleaned = _walk(item)
                if keep:
                    arr.append(cleaned)
            return True, arr
        return True, copy.deepcopy(node)

    keep_root, cleaned_root = _walk(obj)
    if not keep_root:
        return {} if isinstance(obj, dict) else []
    return cleaned_root


def find_private_leaks(
    obj: Any,
    *,
    allowed_tiers: Iterable[str] = PUBLIC_ONLY_TIERS,
) -> list[str]:
    """掃描任意結構是否仍殘留非白名單 `source_tier` 或私有優分析欄位，回傳違規路徑清單。"""
    allowed = set(allowed_tiers)
    enforce_key_drop = (TIER_UA_DATA not in allowed and TIER_UA_AI not in allowed)
    leaks: list[str] = []

    def _scan(node: Any, path: str) -> None:
        if isinstance(node, dict):
            tier = node.get("source_tier")
            if tier is not None and str(tier) not in allowed:
                leaks.append(f"{path}.source_tier={tier}")
            for k, v in node.items():
                child_p = f"{path}.{k}" if path else str(k)
                if enforce_key_drop and isinstance(k, str) and _is_private_key(k):
                    if v is not None:
                        leaks.append(f"{child_p}(private_key)")
                    continue
                _scan(v, child_p)
        elif isinstance(node, list):
            for idx, item in enumerate(node):
                _scan(item, f"{path}[{idx}]")

    _scan(obj, "$")
    return leaks


def assert_no_private_leak(
    obj: Any,
    *,
    allowed_tiers: Iterable[str] = PUBLIC_ONLY_TIERS,
    context: str = "對外輸出",
) -> None:
    """外流硬性斷言：若偵測到任何非白名單分層或優分析私有欄位，立即拋出 ValueError 阻擋輸出。"""
    leaks = find_private_leaks(obj, allowed_tiers=allowed_tiers)
    if leaks:
        preview = ", ".join(leaks[:8])
        raise ValueError(f"{context} 偵測到非公開分層資料外流（共 {len(leaks)} 處：{preview}），已由白名單防線阻擋")
