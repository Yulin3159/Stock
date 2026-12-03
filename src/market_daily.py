"""每日市場總覽：上市櫃全部個股與 ETF 的當日行情，並和前一個交易日比較。

資料來源（皆為證交所 / 櫃買中心官方公開資料）：
- 證交所 MI_INDEX（依日期）：各類指數、大盤成交統計、全部上市證券收盤行情
- 櫃買 dailyQuotes（依日期）：全部上櫃證券收盤行情與總成交金額
- 櫃買 tpex_index：櫃買指數
- 證交所 TWT48U_ALL / 櫃買 tpex_exright_prepost：除權息預告
- Yahoo ^TWII / ^TWOII：近 6 個月指數走勢

輸出（output/dashboard/）：
- market_all.csv：每檔一列（個股 + ETF），今日與前一交易日的收盤、漲跌幅、成交量；ETF 另含類別、
  近 12 個月配息、配息頻率、下次除息、評比分數或未列入評比的原因
- market_summary.csv：大盤指標（key, label, today, prev）
- market_sector.csv：上市各類股指數今日與前一日漲跌幅
- market_index.csv：近 6 個月加權指數與櫃買指數收盤
"""
from __future__ import annotations

import datetime as dt
import re
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd
import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
from etf_eval import category as etf_category, freq_group  # noqa: E402
from fetch_data import fetch_one, parse  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "output" / "dashboard"
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"}
TZ = dt.timezone(dt.timedelta(hours=8))


def get_json(url: str, tries: int = 4):
    for k in range(tries):
        try:
            r = requests.get(url, headers=UA, timeout=60)
            if r.status_code == 200:
                return r.json()
        except Exception:  # noqa: BLE001
            pass
        time.sleep(3 * (k + 1))
    return None


def f(x):
    """'1,234.5' → 1234.5；'--'、'X'、空白 → NaN"""
    if x is None:
        return np.nan
    s = re.sub(r"<[^>]+>", "", str(x)).replace(",", "").strip()
    try:
        return float(s)
    except ValueError:
        return np.nan


def twse_day(d: dt.date):
    j = get_json(f"https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date={d:%Y%m%d}&type=ALLBUT0999&response=json")
    if not j or j.get("stat") != "OK":
        return None
    out = {"index": {}, "quotes": {}, "value": np.nan}
    for t in j.get("tables", []):
        title, fields, data = t.get("title") or "", t.get("fields") or [], t.get("data") or []
        if "價格指數" in title:
            for r in data:
                out["index"][r[0]] = {"close": f(r[1]), "pct": f(r[4])}
        elif "大盤統計資訊" in title:
            for r in data:
                if "總計" in r[0]:
                    out["value"] = f(r[1])
        elif "每日收盤行情" in title and data:
            ix = {k: i for i, k in enumerate(fields)}
            for r in data:
                sign = -1 if "-" in re.sub(r"<[^>]+>", "", r[ix["漲跌(+/-)"]]) else 1
                chg = f(r[ix["漲跌價差"]])
                out["quotes"][r[0].strip()] = {
                    "name": r[1].strip(), "vol": f(r[ix["成交股數"]]), "value": f(r[ix["成交金額"]]),
                    "open": f(r[ix["開盤價"]]), "high": f(r[ix["最高價"]]), "low": f(r[ix["最低價"]]),
                    "close": f(r[ix["收盤價"]]), "chg": sign * chg if not np.isnan(chg) else np.nan, "market": "上市",
                }
    return out if out["quotes"] else None


def tpex_day(d: dt.date):
    j = get_json(f"https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes?date={d:%Y/%m/%d}&response=json")
    if not j or j.get("stat", "ok").lower() != "ok":
        return None
    out = {"quotes": {}, "value": np.nan}
    for t in j.get("tables", []):
        if t.get("title") != "上櫃股票行情" or not t.get("data"):
            continue
        out["value"] = f(t.get("totalTradingAmount"))
        ix = {k: i for i, k in enumerate(t["fields"])}
        for r in t["data"]:
            out["quotes"][r[0].strip()] = {
                "name": r[1].strip(), "vol": f(r[ix["成交股數"]]), "value": f(r[ix["成交金額(元)"]]),
                "open": f(r[ix["開盤"]]), "high": f(r[ix["最高"]]), "low": f(r[ix["最低"]]),
                "close": f(r[ix["收盤"]]), "chg": f(r[ix["漲跌"]]), "market": "上櫃",
            }
    return out if out["quotes"] else None


def last_two_days(today: dt.date):
    """往回找最近兩個有收盤資料的交易日（上市、上櫃都要有）。"""
    days = []
    d = today
    for _ in range(15):
        if d.weekday() < 5:
            tw = twse_day(d)
            if tw:
                tp = tpex_day(d)
                if tp:
                    days.append((d, tw, tp))
                    if len(days) == 2:
                        return days
            time.sleep(1)
        d -= dt.timedelta(days=1)
    raise SystemExit("找不到最近兩個交易日的收盤資料")


def etf_kind(sid: str, name: str) -> str:
    if any(w in name for w in ("正2", "反1", "反向", "槓桿", "2X", "-1X", "正向")):
        return "槓桿 / 反向"
    if any(w in name for w in ("期貨", "原油", "黃金", "白銀", "VIX", "美元指數", "礦業", "黃豆", "農產")):
        return "商品 / 期貨"
    return etf_category(sid, name)


def roc_date(s: str) -> str:
    s = str(s).strip()
    if len(s) == 7:
        return f"{int(s[:3]) + 1911}-{s[3:5]}-{s[5:]}"
    if len(s) == 8:
        return f"{s[:4]}-{s[4:6]}-{s[6:]}"
    return ""


def upcoming_ex(since: str) -> dict[str, dict]:
    out = {}
    for r in get_json("https://openapi.twse.com.tw/v1/exchangeReport/TWT48U_ALL") or []:
        d = roc_date(r.get("Date", ""))
        if d >= since and "息" in r.get("Exdividend", ""):
            out.setdefault(r["Code"].strip(), {"next_ex": d, "next_amt": f(r.get("CashDividend"))})
    for r in get_json("https://www.tpex.org.tw/openapi/v1/tpex_exright_prepost") or []:
        d = roc_date(r.get("ExRrightsExDividendDate", ""))
        if d >= since and "息" in r.get("ExRrightsExDividend", ""):
            amt = f(r.get("CashDividend"))
            out.setdefault(r["SecuritiesCompanyCode"].strip(), {"next_ex": d, "next_amt": amt if amt > 0 else np.nan})
    return out


def otc_index(d: str, p: str):
    """櫃買指數今日 / 前一日收盤與漲跌幅（漲跌幅 = 漲跌 ÷ (收盤 − 漲跌)）。"""
    rows = get_json("https://www.tpex.org.tw/openapi/v1/tpex_index") or []
    m = {roc_date(r["Date"]): (f(r["Close"]), f(r["Change"])) for r in rows}
    def one(k):
        c, ch = m.get(k, (np.nan, np.nan))
        return c, round(ch / (c - ch) * 100, 2) if c == c and ch == ch and c - ch else np.nan
    return one(d), one(p)


def index_history() -> pd.DataFrame:
    s = requests.Session()
    out = None
    for col, sym in (("taiex", "^TWII"), ("otc", "^TWOII")):
        res, _ = fetch_one(col, sym, "6mo", s)
        if not res:
            continue
        px, _, _ = parse(col, res)
        if px is None:
            continue
        px = px[["date", "close"]].rename(columns={"close": col})
        out = px if out is None else out.merge(px, on="date", how="outer")
    return out.sort_values("date") if out is not None else pd.DataFrame(columns=["date", "taiex", "otc"])


def main():
    today = dt.datetime.now(TZ).date()
    (d, tw, tp), (p, tw0, tp0) = last_two_days(today)
    D, P = d.isoformat(), p.isoformat()
    print(f"交易日 {D}，前一交易日 {P}", flush=True)

    stocks = pd.read_csv(ROOT / "data" / "stock_list.csv", dtype={"stock_id": str})
    ind = dict(zip(stocks.stock_id, stocks.industry))
    now_q = {**tw["quotes"], **tp["quotes"]}
    prev_q = {**tw0["quotes"], **tp0["quotes"]}

    # ETF 近 12 個月配息
    dv = pd.read_csv(ROOT / "data" / "dividends.csv", dtype={"stock_id": str}, parse_dates=["date"])
    dv = dv[dv.date <= pd.Timestamp(D)]
    ttm = dv[dv.date > pd.Timestamp(D) - pd.DateOffset(years=1)].groupby("stock_id")["cash_dividend"].agg(["sum", "count"])
    last = dv.sort_values("date").groupby("stock_id").tail(1).set_index("stock_id")
    ev = pd.read_csv(OUT / "etf_eval.csv", dtype={"id": str}).set_index("id") if (OUT / "etf_eval.csv").exists() else pd.DataFrame()
    nxt = upcoming_ex(D)

    rows = []
    for sid, q in now_q.items():
        is_etf = sid.startswith("00")
        if not is_etf and not (sid in ind and re.fullmatch(r"\d{4}", sid)):
            continue  # 只收個股與 ETF（排除權證、特別股、債券等）
        if is_etf and sid.endswith(("L", "R")) and sid not in ind:
            continue  # ETN 等
        pq = prev_q.get(sid, {})
        close, chg = q["close"], q["chg"]
        prev_close = close - chg if not (np.isnan(close) or np.isnan(chg)) else np.nan
        pchg = pq.get("chg", np.nan)
        pprev = pq.get("close", np.nan) - pchg if pq else np.nan
        r = {
            "id": sid, "name": q["name"], "market": q["market"], "kind": "ETF" if is_etf else "個股",
            "industry": "ETF" if is_etf else ind.get(sid, ""),
            "close": close, "chg": chg, "chg_pct": round(chg / prev_close * 100, 2) if prev_close and prev_close > 0 else np.nan,
            "open": q["open"], "high": q["high"], "low": q["low"],
            "lots": round(q["vol"] / 1000) if not np.isnan(q["vol"]) else 0, "value_m": round(q["value"] / 1e6, 1) if not np.isnan(q["value"]) else 0,
            "prev_close": pq.get("close", np.nan), "prev_chg_pct": round(pchg / pprev * 100, 2) if pprev and pprev > 0 else np.nan,
            "prev_lots": round(pq["vol"] / 1000) if pq and not np.isnan(pq["vol"]) else np.nan,
        }
        r["vol_ratio"] = round(r["lots"] / r["prev_lots"], 2) if r["prev_lots"] and r["prev_lots"] > 0 else np.nan
        if is_etf:
            r["etf_cat"] = etf_kind(sid, q["name"])
            r["active"] = "主動" if sid.endswith("A") or q["name"].startswith("主動") else ""
            if sid in ttm.index:
                s, n = ttm.loc[sid]
                r.update(ttm_div=round(s, 4), freq=int(n), freq_group=freq_group(int(n)),
                         ttm_yield=round(s / close * 100, 2) if close > 0 else np.nan)
            if sid in last.index:
                r.update(last_ex=last.loc[sid, "date"].strftime("%Y-%m-%d"), last_amt=round(float(last.loc[sid, "cash_dividend"]), 4))
            if sid in nxt:
                r.update(nxt[sid])
            if len(ev) and sid in ev.index:
                e = ev.loc[sid]
                r.update(score=e["score"], rank_grp=e["rank_grp"], freq_group=e["freq_group"], exp_yield=e["exp_yield"], eval_status="已評比")
            else:
                pf = ROOT / "data" / "prices" / f"{sid}.csv.gz"
                first = pd.read_csv(pf, usecols=["date"], nrows=1)["date"].iloc[0] if pf.exists() else D
                young = pd.Timestamp(first) > pd.Timestamp(D) - pd.DateOffset(years=1)
                r["eval_status"] = ("槓桿 / 反向 / 商品型" if r["etf_cat"] in ("槓桿 / 反向", "商品 / 期貨")
                                    else "上市未滿 1 年" if young
                                    else "近 12 個月沒配息" if sid not in ttm.index
                                    else "成交量太小（日均 < 50 張）")
        rows.append(r)
    df = pd.DataFrame(rows)
    df.insert(0, "date", D)
    df.insert(1, "prev_date", P)
    cols = ["date", "prev_date", "id", "name", "market", "kind", "industry", "etf_cat", "active", "close", "chg", "chg_pct", "open", "high", "low",
            "lots", "value_m", "prev_close", "prev_chg_pct", "prev_lots", "vol_ratio", "ttm_div", "freq", "freq_group", "ttm_yield",
            "last_ex", "last_amt", "next_ex", "next_amt", "exp_yield", "score", "rank_grp", "eval_status"]
    df = df.reindex(columns=cols).sort_values(["kind", "id"])
    df.to_csv(OUT / "market_all.csv", index=False)

    # 大盤摘要
    def breadth(q: dict, etf: bool):
        c = [v["chg"] for k, v in q.items() if (k.startswith("00") if etf else (k in ind and re.fullmatch(r"\d{4}", k) is not None)) and not np.isnan(v["close"])]
        c = [x for x in c if not np.isnan(x)]
        return sum(x > 0 for x in c), sum(x < 0 for x in c), sum(x == 0 for x in c)
    up, dn, fl = breadth(now_q, False)
    up0, dn0, fl0 = breadth(prev_q, False)
    eup, edn, efl = breadth(now_q, True)
    eup0, edn0, efl0 = breadth(prev_q, True)
    etf_val = sum(v["value"] for k, v in now_q.items() if k.startswith("00") and not np.isnan(v["value"])) / 1e8
    etf_val0 = sum(v["value"] for k, v in prev_q.items() if k.startswith("00") and not np.isnan(v["value"])) / 1e8
    tx, tx0 = tw["index"].get("發行量加權股價指數", {}), tw0["index"].get("發行量加權股價指數", {})
    (otc, otc_p), (otc0, otc_p0) = otc_index(D, P)
    hist = index_history()
    hist = hist[hist.date.astype(str) <= D]
    summ = [
        ("date", "資料日期", D, P),
        ("taiex", "加權指數", tx.get("close"), tx0.get("close")),
        ("taiex_pct", "加權指數漲跌幅 %", tx.get("pct"), tx0.get("pct")),
        ("otc", "櫃買指數", otc, otc0),
        ("otc_pct", "櫃買指數漲跌幅 %", otc_p, otc_p0),
        ("value_twse", "上市成交金額（億）", round(tw["value"] / 1e8, 1), round(tw0["value"] / 1e8, 1)),
        ("value_otc", "上櫃成交金額（億）", round(tp["value"] / 1e8, 1), round(tp0["value"] / 1e8, 1)),
        ("up", "上漲家數（上市櫃個股）", up, up0), ("down", "下跌家數", dn, dn0), ("flat", "平盤家數", fl, fl0),
        ("etf_up", "ETF 上漲檔數", eup, eup0), ("etf_down", "ETF 下跌檔數", edn, edn0), ("etf_flat", "ETF 平盤檔數", efl, efl0),
        ("etf_value", "ETF 成交金額（億）", round(etf_val, 1), round(etf_val0, 1)),
    ]
    pd.DataFrame(summ, columns=["key", "label", "today", "prev"]).to_csv(OUT / "market_summary.csv", index=False)

    sec = [{"sector": k.replace("類指數", ""), "close": v["close"], "pct": v["pct"], "prev_pct": tw0["index"].get(k, {}).get("pct", np.nan)}
           for k, v in tw["index"].items() if k.endswith("類指數") and "兩倍" not in k and "反向" not in k]
    pd.DataFrame(sec).sort_values("pct", ascending=False).to_csv(OUT / "market_sector.csv", index=False)
    hist.assign(date=hist.date.astype(str)).round(2).to_csv(OUT / "market_index.csv", index=False)
    print(f"市場總覽：{len(df)} 檔（個股 {int((df.kind == '個股').sum())}、ETF {int((df.kind == 'ETF').sum())}）、類股 {len(sec)}、指數 {len(hist)} 天")


if __name__ == "__main__":
    main()
