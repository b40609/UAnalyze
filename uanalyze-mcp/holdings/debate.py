"""多代理投委會「紅藍軍辯論＋單一勝負手（Key Debate / The Crux）」模組（模組 C）。

功能：
1. 讀取本機 private/data/ic_debates.json（gitignore）中經買方三角色（多方分析師 / 空方做空研究員 / 風控長）
   審理並附一手數據出處的結構化辯論紀要。
2. 尚未審理的持股自動提供透明的「數據爭議初稿（mode='data_draft'）」，絕不留空白、也絕不冒充 AI 辯論。
3. 提供 CLI（`python -X utf8 -m holdings.debate <代號>`）：
   - 若設定 GEMINI_API_KEY，優先走 Gemini 4 Hydrogen（無權限/429/403 才退 Gemini 3.8 Flash，思考程度固定 high 以上）
     執行真實三角色投委會紅藍軍交鋒並寫回 private/data/ic_debates.json。
   - 支援 `--import-json <檔案>` 匯入經人工／子代理查證的辯論紀要。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .portfolio import PRIVATE

DEBATES_PATH = PRIVATE / "data" / "ic_debates.json"

BANNED_PHRASES = (
    "強力買進", "建議買進", "建議賣出", "停損價", "買進訊號", "賣出訊號", "目標價",
    "減碼", "加碼", "攤平", "淘汰", "設上限", "轉現金", "轉強股",
    "收斂比例", "續抱", "出清", "汰弱", "降低持股", "收斂或換股",
    "別再買", "優先改看", "分批處理", "分批判斷", "亂砍", "亂賣",
)

# 反討好／反個人操作臆測黑名單：禁止替虧損找藉口、豁免高風險或假設讀者歷史買賣紀錄
SYCOPHANCY_PHRASES = (
    "虧損很正常", "不要拿本季獲利誤殺", "別拿本季獲利誤殺",
    "若先前高檔", "高檔波段已先獲利", "留底倉", "已提醒先賣",
)


def assert_clean_debate(obj: Any) -> None:
    """執行期合規與反討好守門：寫入或匯入辯論資料前即刻阻擋禁語，不只依賴離線測試。"""
    txt = json.dumps(obj, ensure_ascii=False)
    hit_ban = [w for w in BANNED_PHRASES if w in txt]
    if hit_ban:
        raise ValueError(f"內容觸及合規禁語（{', '.join(hit_ban)}），拒絕寫入")
    hit_syc = [w for w in SYCOPHANCY_PHRASES if w in txt]
    if hit_syc:
        raise ValueError(f"內容觸及討好或假設性緩頰禁語（{', '.join(hit_syc)}），拒絕寫入")


def load_debates(path: Path = DEBATES_PATH) -> dict[str, dict]:
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw.get("stocks", raw) if isinstance(raw, dict) else {}
    except Exception:
        return {}


def save_debates(stocks: dict[str, dict], path: Path = DEBATES_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"updated_at": dt.datetime.now().isoformat(timespec="seconds"), "stocks": stocks}
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _mv(m: dict | None, k: str):
    x = (m or {}).get(k)
    return x.get("v") if isinstance(x, dict) else None


def build_data_draft(row: dict, risk_info: dict | None = None) -> dict[str, Any]:
    """對尚未跑過 AI 紅藍軍辯論的個股，從現有本機數據組出透明的「數據爭議初稿」。"""
    m = row.get("m") or {}
    c = row.get("card") or {}
    dcf = c.get("dcf") or {}
    fin = c.get("fin") or {}
    fcf = fin.get("fcf") or {}
    cyc = fin.get("cycle") or {}
    rev = c.get("revenue") or m.get("revenue") or {}
    cls = (c.get("lynch") or {}).get("class") or "未分類"
    ind = rev.get("industry") or ("興櫃" if row.get("market") == "esb" else "未分類")

    bull, bear = [], []
    if rev.get("cum_yoy") is not None and rev["cum_yoy"] > 0:
        bull.append({"point": f"累計月營收年增 {rev['cum_yoy']:+.1f}%，營收動能維持擴張", "cite": f"公開月營收 {rev.get('date') or ''}"})
    elif rev.get("cum_yoy") is not None and rev["cum_yoy"] < 0:
        bear.append({"point": f"累計月營收年減 {rev['cum_yoy']:+.1f}%，成長動能轉弱", "cite": f"公開月營收 {rev.get('date') or ''}"})

    if dcf.get("implied") is not None and dcf.get("consensus_cagr") is not None:
        gap = round(dcf["consensus_cagr"] - dcf["implied"], 1)
        if gap >= 10:
            bull.append({"point": f"反推 DCF 隱含成長僅 {dcf['implied']}%，明顯低於法人預估 {dcf['consensus_cagr']}%", "cite": "反推 DCF 模型"})
        elif gap <= -10:
            bear.append({"point": f"股價隱含成長 {dcf['implied']}% 高於法人預估 {dcf['consensus_cagr']}%，估值容錯率偏低", "cite": "反推 DCF 模型"})

    if fcf.get("fcf") is not None:
        if fcf["fcf"] > 0:
            bull.append({"point": f"近四季自由現金流為正（轉化率 {fcf.get('conversion')}%），獲利有真實現金支撐", "cite": f"MOPS 季財報 {fin.get('quarter') or ''}"})
        else:
            bear.append({"point": f"近四季自由現金流為負（{fcf['fcf'] / 1e5:.1f} 億），持續消耗現金或高資本支出", "cite": f"MOPS 季財報 {fin.get('quarter') or ''}"})

    if "警戒" in (cyc.get("stage") or ""):
        bear.append({"point": f"存貨循環亮起「{cyc['stage']}」（{cyc.get('basis', '')}）", "cite": f"MOPS 季財報 {fin.get('quarter') or ''}"})

    vs240, f20 = _mv(m, "vs_ma240"), _mv(m, "foreign_20d")
    if vs240 is not None and vs240 < 0:
        bear.append({"point": f"股價位處年線之下（{vs240:+.1f}%）" + (f"，近 20 日外資賣超 {f20:+,.0f} 張" if f20 and f20 < 0 else ""), "cite": "證交所／櫃買日 K 與籌碼"})
    elif vs240 is not None and vs240 >= 0:
        bull.append({"point": f"股價站穩年線之上（{vs240:+.1f}%），長線趨勢維持多頭結構", "cite": "證交所／櫃買日 K"})

    if not bull:
        bull.append({"point": "目前公開量化數據缺乏明顯多方優勢訊號，需搭配法說或產業一手資訊判斷", "cite": "本機公開資料庫"})
    if not bear:
        bear.append({"point": "目前未見重大量化紅燈，主要留意總體修正與跨持股高相關帶來的系統性波動", "cite": "本機公開資料庫"})

    risk_note = "一般常態追蹤"
    if risk_info:
        risk_note = f"對本組合總風險貢獻 {risk_info['risk_pct']}%（60 日波動 {risk_info['vol60']}%，均相關 {risk_info['avg_corr']:+.2f}）"
    elif row.get("market") == "esb":
        risk_note = "興櫃流動性與資訊揭露有限，波動與成交風險高於上市櫃"

    stance = "資料不足（初稿）" if row.get("market") == "esb" else ("空方訊號較強（初稿）" if len(bear) > len(bull) else "多空分歧（初稿）")
    key_debate = (
        f"{row['name']}（{cls}）目前數據面主要拉鋸在於：「{bull[0]['point']}」與「{bear[0]['point']}」何者主導未來兩季走勢。"
    )
    # 同步產出零黑話白話摘要（給白話重點模式使用）
    p_pro = (
        f"今年累計營收比去年成長 {rev['cum_yoy']:.0f}%" if (rev.get("cum_yoy") is not None and rev["cum_yoy"] > 0)
        else "近期股價站穩近一年平均價之上" if (vs240 is not None and vs240 >= 0)
        else "目前公開資料尚未見到明顯的成長亮點"
    )
    p_con = (
        "興櫃公司公開資料與成交量較少，震盪沒有漲跌幅保護" if row.get("market") == "esb"
        else f"今年累計營收比去年減少 {abs(rev['cum_yoy']):.0f}%" if (rev.get("cum_yoy") is not None and rev["cum_yoy"] < 0)
        else "股價落在近一年平均價以下，近期走勢偏弱" if (vs240 is not None and vs240 < 0)
        else "本業現金流偏緊，擴產或庫存壓力需持續留意" if (fcf.get("fcf") is not None and fcf["fcf"] < 0)
        else "容易跟著大盤與同族群一起上下震盪"
    )
    p_why = (
        f"興櫃標的公開資料少、成交量較小，判斷容易失準。" if row.get("market") == "esb"
        else f"{p_con}，短期走勢與基本面仍需持續確認。"
    )
    return {
        "mode": "data_draft",
        "asof": dt.date.today().isoformat(),
        "theme_tags": [ind],
        "industry_position": f"屬「{ind}」；尚未完成一手產業護城河與主要客戶深調，以下僅就公開財報與籌碼提供客觀初稿。",
        "competitive_threats": "尚未完成同業競爭對手與商業化瓶頸查核，完整判斷前需先補充產業調查。",
        "stance": stance,
        "key_debate": key_debate,
        "bull": bull[:3],
        "bear": bear[:3],
        "risk_officer": {"verdict": "依公開財報與走勢條件追蹤", "note": risk_note, "cite": "跨持股風險分解"},
        "the_crux": {
            "metric": "下季財報毛利率、自由現金流與月營收年增方向",
            "timeline": "未來 1～2 個月月營收與下季季報",
            "bull_trigger": "累計營收維持成長且守穩關鍵均線／法人轉買",
            "bear_trigger": "營收年增轉負或基本面證偽條件續亮紅燈",
        },
        "plain": {
            "why_watch": p_why,
            "pro": p_pro,
            "con": p_con,
            "watch_next": "每月 10 號看月營收方向，以及下季財報獲利與毛利率有沒有改善。",
        },
    }


def attach_debates(rows: list[dict], debates: dict[str, dict],
                   analytics: dict | None = None) -> list[dict]:
    """將紅藍軍辯論（正式審理或數據初稿）掛載進每檔 row['debate'] 並回傳精選摘要清單。"""
    rc_map = {x["code"]: x for x in ((analytics or {}).get("risk_contrib") or [])}
    summary_list = []
    for r in rows:
        code = r.get("code")
        rc = rc_map.get(code) if code else None
        if code and code in debates:
            db = dict(debates[code])
            db["mode"] = db.get("mode") or "ic_debate"
            # 即時注入本組合專屬的動態風險貢獻數據（讓同一檔在不同朋友的組合裡顯示各自真實風險占比！）
            if rc:
                ro = dict(db.get("risk_officer") or {})
                w_desc = (
                    f"上市櫃權重 {rc['weight_norm']}%（全組合原比重 {rc['raw_weight']}%）"
                    if abs(rc["weight_norm"] - rc["raw_weight"]) >= 0.5
                    else f"在本組合佔權重 {rc['weight_norm']}%"
                )
                ro["portfolio_risk"] = f"{w_desc}，實際製造 {rc['risk_pct']}% 總波動風險（60 日波動 {rc['vol60']}%，與他股均相關 {rc['avg_corr']:+.2f}）"
                db["risk_officer"] = ro
        else:
            db = build_data_draft(r, rc)
        r["debate"] = db
        summary_list.append({
            "code": code,
            "name": r["name"],
            "weight": r.get("weight", 0.0),
            "mode": db["mode"],
            "stance": db.get("stance", ""),
            "theme_tags": db.get("theme_tags") or [],
            "industry_position": db.get("industry_position", ""),
            "competitive_threats": db.get("competitive_threats", ""),
            "key_debate": db.get("key_debate", ""),
            "bull": db.get("bull") or [],
            "bear": db.get("bear") or [],
            "risk_officer": db.get("risk_officer") or {},
            "the_crux": db.get("the_crux") or {},
            "plain": db.get("plain") or {},
            "asof": db.get("asof", ""),
        })
    return summary_list


def _call_gemini_debate(prompt: str, api_key: str) -> dict:
    """依個人規則直呼 Gemini API：優先 gemini-4-hydrogen，無權限/429/403 退 gemini-3.8-flash，思考程度 high。"""
    models = ("gemini-4-hydrogen", "gemini-3.8-flash")
    last_err = None
    for model in models:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
        body = json.dumps({
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "responseMimeType": "application/json",
                "thinkingConfig": {"thinkingLevel": "HIGH"},
            },
        }).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=90) as resp:
                j = json.loads(resp.read().decode("utf-8"))
                txt = j["candidates"][0]["content"]["parts"][-1]["text"]
                return json.loads(txt)
        except urllib.error.HTTPError as e:
            last_err = f"{model} HTTP {e.code}"
            if e.code in (403, 404, 429):
                continue
            raise
    raise RuntimeError(f"Gemini API 調用失敗：{last_err}")


def build_debate_dossier(card: dict[str, Any], max_chars: int = 12000) -> dict[str, Any]:
    """依優先級組裝合法 JSON 辯論卷宗，永遠不從字串中間硬切（取代 json.dumps(card)[:12000]）。"""
    # 依投資研究決策權重排序：由最重要到次要，超過上限時整欄移除並誠實列於 _omitted_fields
    ordered_keys = (
        "code", "name", "market", "industry", "close", "close_date",
        "lynch", "business_model", "core_check", "dcf", "forward",
        "fin_market", "fin", "revenue", "pe_pos", "pb_pos",
        "industry_bench", "uncertainty", "kill_switches", "checks",
        "football", "dcf_causal", "ua", "sensitivity",
    )
    dossier: dict[str, Any] = {}
    omitted: list[str] = []

    def _size(obj: dict[str, Any]) -> int:
        return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))

    # 先放入不可省略的最小核心識別
    for core_k in ("code", "name", "market", "industry", "close"):
        if core_k in card and card[core_k] is not None:
            dossier[core_k] = card[core_k]

    for k in ordered_keys:
        if k in dossier or k not in card or card[k] is None:
            continue
        val = card[k]
        # 針對特別肥大的明細子欄做結構化瘦身（保持合法 JSON）
        if k == "dcf_causal" and isinstance(val, dict):
            val = {
                sk: val[sk]
                for sk in ("applicable", "reason", "implied_growth_pct", "tv_breakdown", "dual_track_dcf", "base_rate", "critic_flags")
                if sk in val
            }
        elif k == "football" and isinstance(val, dict):
            val = {
                "close": val.get("close"),
                "bars": [
                    {bk: b[bk] for bk in ("id", "label", "low", "mid", "high") if bk in b}
                    for b in (val.get("bars") or [])
                ],
            }
        cand = dict(dossier)
        cand[k] = val
        if omitted:
            cand["_omitted_fields"] = omitted
        if _size(cand) <= max_chars:
            dossier[k] = val
        else:
            omitted.append(k)

    if omitted:
        dossier["_omitted_fields"] = omitted
    return dossier


def run_debate_for_code(code: str, store=None) -> dict:
    """為單一代號執行 AI 多代理投委會紅藍軍辯論並寫回 private/data/ic_debates.json。"""
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("未設定環境變數 GEMINI_API_KEY；可設定後重跑，或用 --import-json 匯入辯論結果。")
    from .card import build_card
    from .store import Store

    st = store or Store()
    card = build_card(code, st)
    dossier = build_debate_dossier(card, max_chars=12000)
    dossier_json = json.dumps(dossier, ensure_ascii=False)
    prompt = (
        "你是獨立、公正客觀的買方研究投委會（由多方分析師、空方做空研究員、風控長三人組成）。"
        "必須主動同時剖析公司的「真實產業定位、技術護城河、市占與客戶」以及「主要競爭對手、量產瓶頸、財報與估值硬傷」，"
        "絕不可只靠單季 EPS 盲殺，也絕不可因題材光環替虧損找藉口（嚴禁寫『虧損很正常』『不用看獲利』『假設已獲利減壓』等討好語氣）；"
        "凡市場流傳『壟斷／獨家』宣稱，無全球市占證據須直接拆解並點名海內外競爭對手。"
        "請根據以下真實財務、估值與籌碼 JSON，用繁體中文（台灣用語）輸出嚴格 JSON 物件，欄位包含："
        "theme_tags(陣列,2-3個真實產業敘事標籤), "
        "industry_position(一句講清真實產業定位、核心技術護城河、市占與主要客戶), "
        "competitive_threats(一句講清主要海內外競爭對手、技術量產瓶頸與商業化硬傷), "
        "stance(短句如'多空高度分歧'/'空方佔優'/'多方佔優'/'高風險早期研發'), "
        "key_debate(一句直擊市場核心矛盾), bull(陣列3項,{point,cite}), bear(陣列3項,{point,cite}), "
        "risk_officer({verdict,note,cite}), the_crux({metric,timeline,bull_trigger,bear_trigger}), "
        "plain({why_watch,pro,con,watch_next}，全白話且零專業縮寫)。"
        "嚴禁使用買進、賣出、目標價、停損價等推介禁語，嚴禁編造 JSON 外數字。\n\n"
        + dossier_json
    )
    out = _call_gemini_debate(prompt, api_key)
    out["mode"] = "ic_debate"
    out["asof"] = dt.date.today().isoformat()
    assert_clean_debate(out)
    all_d = load_debates()
    all_d[code] = out
    save_debates(all_d)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description="多代理投委會紅藍軍辯論管理工具")
    ap.add_argument("codes", nargs="*", help="要執行 AI 投委會辯論的股票代號")
    ap.add_argument("--import-json", help="從指定 JSON 檔合併匯入投委會辯論紀要")
    ap.add_argument("--list", action="store_true", help="列出目前已收錄的投委會辯論清單")
    a = ap.parse_args(argv)

    if a.import_json:
        inc = json.loads(Path(a.import_json).read_text(encoding="utf-8"))
        inc_stocks = inc.get("stocks", inc)
        assert_clean_debate(inc_stocks)
        cur = load_debates()
        cur.update(inc_stocks)
        save_debates(cur)
        print(f"已匯入 {len(inc_stocks)} 檔投委會辯論至 {DEBATES_PATH}（累計 {len(cur)} 檔）")
        return 0

    if a.list or not a.codes:
        cur = load_debates()
        print(f"目前收錄 {len(cur)} 檔投委會紅藍軍辯論（{DEBATES_PATH}）：")
        for c, v in cur.items():
            print(f"  {c}: [{v.get('stance', '')}] {v.get('key_debate', '')[:50]}...")
        return 0

    for code in a.codes:
        res = run_debate_for_code(code)
        print(f"完成 {code} 投委會紅藍軍辯論：[{res.get('stance')}] {res.get('key_debate')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
