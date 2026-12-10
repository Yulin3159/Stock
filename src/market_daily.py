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
- 另由 market_extra.py 輸出 market_inst / market_inst_top / market_margin / market_world，
  並在 market_all 加上 52 週高低（hi52 / lo52 / hilo）

--live（盤中模式，交易日 9:00～13:30 每小時跑）：今日行情改用 Yahoo 批次報價（約 2 秒拿到上市櫃全部），
前一交易日仍用證交所 / 櫃買官方收盤；並把兩天的收盤寫進 data/prices、重跑 export_dashboard.py 與 etf_eval.py，
讓持股、配息評比等頁面一起更新；成交金額為盤中累計（個股 + ETF 價量估算），量比依盤中經過時間換算成
全日預估，類股漲跌以同產業個股平均估算。非交易日或不在交易時段時不輸出任何檔案。
"""
from __future__ import annotations

import datetime as dt
import re
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd
import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
from etf_eval import category as etf_category, freq_group  # noqa: E402
from fetch_data import fetch_one, parse  # noqa: E402
import market_extra  # noqa: E402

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


def last_day_before(day: dt.date):
    """day 之前（不含）最近一個有官方收盤資料的交易日。"""
    d = day - dt.timedelta(days=1)
    for _ in range(15):
        if d.weekday() < 5:
            tw = twse_day(d)
            if tw:
                tp = tpex_day(d)
                if tp:
                    return d, tw, tp
            time.sleep(1)
        d -= dt.timedelta(days=1)
    raise SystemExit("找不到前一交易日的收盤資料")


def yahoo_spark(symbols: list[str]) -> dict[str, dict]:
    """Yahoo 批次報價（每次最多 20 檔）：回傳 symbol → meta。"""
    from concurrent.futures import ThreadPoolExecutor
    s = requests.Session()
    def one(b):
        for k in range(4):
            try:
                # 完整瀏覽器 UA 容易被 Yahoo 限流（429），用精簡 UA
                r = s.get("https://query1.finance.yahoo.com/v7/finance/spark",
                          params={"symbols": ",".join(b), "range": "1d", "interval": "1d"}, headers={"User-Agent": "Mozilla/5.0"}, timeout=30)
                if r.status_code == 200:
                    return [(x["symbol"], x["response"][0]["meta"]) for x in r.json()["spark"]["result"] if x.get("response")]
            except Exception:  # noqa: BLE001
                pass
            time.sleep(2 * (k + 1))
        return []
    batches = [symbols[i:i + 20] for i in range(0, len(symbols), 20)]
    with ThreadPoolExecutor(4) as ex:
        return {sym: m for res in ex.map(one, batches) for sym, m in res}


def keep_id(sid: str, ind: dict) -> bool:
    if sid.startswith("00"):
        return not (sid.endswith(("L", "R")) and sid not in ind)  # 排除 ETN 等
    return sid in ind and re.fullmatch(r"\d{4}", sid) is not None  # 只收個股（排除權證、特別股、債券）


def make_rows(now_q: dict, prev_q: dict, D: str, P: str, ind: dict, frac: float = 1.0) -> pd.DataFrame:
    # ETF 近 12 個月配息
    dv = pd.read_csv(ROOT / "data" / "dividends.csv", dtype={"stock_id": str}, parse_dates=["date"])
    dv = dv[dv.date <= pd.Timestamp(D)]
    ttm = dv[dv.date > pd.Timestamp(D) - pd.DateOffset(years=1)].groupby("stock_id")["cash_dividend"].agg(["sum", "count"])
    last = dv.sort_values("date").groupby("stock_id").tail(1).set_index("stock_id")
    ev = pd.read_csv(OUT / "etf_eval.csv", dtype={"id": str}).set_index("id") if (OUT / "etf_eval.csv").exists() else pd.DataFrame()
    nxt = upcoming_ex(D)
    rows = []
    for sid, q in now_q.items():
        if not keep_id(sid, ind):
            continue
        is_etf = sid.startswith("00")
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
        # 量比 = 今日成交量 ÷ 前一日；盤中依經過時間換算成全日預估
        r["vol_ratio"] = round(r["lots"] / (r["prev_lots"] * frac), 2) if r["prev_lots"] and r["prev_lots"] > 0 else np.nan
        if is_etf:
            r["etf_cat"] = etf_kind(sid, q["name"])
            r["active"] = "主動" if sid.endswith("A") or q["name"].startswith("主動") else ""
            if sid in ttm.index:
                tot, n = ttm.loc[sid]
                r.update(ttm_div=round(tot, 4), freq=int(n), freq_group=freq_group(int(n)),
                         ttm_yield=round(tot / close * 100, 2) if close > 0 else np.nan)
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
    return df.reindex(columns=cols).sort_values(["kind", "id"])


def breadth(q: dict, ind: dict, etf: bool):
    c = [v["chg"] for k, v in q.items() if keep_id(k, ind) and k.startswith("00") == etf and not np.isnan(v["close"])]
    c = [x for x in c if not np.isnan(x)]
    return sum(x > 0 for x in c), sum(x < 0 for x in c), sum(x == 0 for x in c)


def qsum(q: dict, ind: dict, cond) -> float:
    return sum(v["value"] for k, v in q.items() if keep_id(k, ind) and cond(k, v) and not np.isnan(v["value"])) / 1e8


def write_summary(rows: list, session: str, updated: str):
    pd.DataFrame([("session", "時段", session, ""), ("updated", "更新時間", updated, "")] + rows,
                 columns=["key", "label", "today", "prev"]).to_csv(OUT / "market_summary.csv", index=False)


def avg_chg(q: dict, ind: dict, market: str) -> float:
    x = [v["chg"] / (v["close"] - v["chg"]) * 100 for k, v in q.items()
         if keep_id(k, ind) and not k.startswith("00") and v["market"] == market and not np.isnan(v["chg"]) and v["close"] - v["chg"] > 0]
    return round(float(np.mean(x)), 2) if x else np.nan


def sector_avg(q: dict, ind: dict) -> dict:
    g = {}
    for k, v in q.items():
        if keep_id(k, ind) and not k.startswith("00") and not np.isnan(v["chg"]) and v["close"] - v["chg"] > 0:
            name = str(ind.get(k, "")).split("/")[0].removesuffix("業").removesuffix("類") or "其他"
            g.setdefault(name, []).append(v["chg"] / (v["close"] - v["chg"]) * 100)
    return {k: round(float(np.mean(x)), 2) for k, x in g.items() if len(x) >= 3}


def write_prices(q: dict, day: str) -> int:
    """把 {代號: 行情} 寫成 data/prices/<代號>.csv.gz 的 day 那一列（已有同日資料就覆蓋）；沒有股價檔的略過。"""
    n = 0
    for k, v in q.items():
        p = ROOT / "data" / "prices" / f"{k}.csv.gz"
        c = v.get("close", np.nan)
        if not p.exists() or c is None or np.isnan(c):
            continue
        hi, lo, op = (v.get(x, np.nan) for x in ("high", "low", "open"))
        row = {"date": day, "open": op if op == op else c, "high": hi if hi == hi else c, "low": lo if lo == lo else c,
               "close": c, "adjclose": c, "volume": v.get("vol", 0) or 0}
        old = pd.read_csv(p)
        df = pd.concat([old[old["date"].astype(str) != day], pd.DataFrame([row])]).sort_values("date")
        df.to_csv(p, index=False, compression="gzip")
        n += 1
    return n


def backfill_prices(D: str, skip: set) -> None:
    """最近 15 個交易日裡，股價檔（以 2330 為準）沒有的日子，用官方收盤補上。"""
    ref = ROOT / "data" / "prices" / "2330.csv.gz"
    have = set(pd.read_csv(ref).date.astype(str)) if ref.exists() else set()
    idx = OUT / "market_index.csv"
    days = sorted(d for d in pd.read_csv(idx).date.astype(str) if d <= D)[-15:] if idx.exists() else []
    for d in days:
        if d in have or d in skip:
            continue
        day = dt.date.fromisoformat(d)
        tw, tp = twse_day(day), tpex_day(day)
        if tw and tp:
            print(f"補股價 {d}：{write_prices({**tw['quotes'], **tp['quotes']}, d)} 檔", flush=True)
        time.sleep(1)


def run_live():
    now = dt.datetime.now(TZ)
    today = now.date()
    if today.weekday() >= 5 or not (dt.time(8, 55) <= now.time() <= dt.time(14, 40)):
        print("SKIP 非交易時段")
        return
    stocks = pd.read_csv(ROOT / "data" / "stock_list.csv", dtype={"stock_id": str})
    ind = dict(zip(stocks.stock_id, stocks.industry))
    p, tw0, tp0 = last_day_before(today)
    P, D = p.isoformat(), today.isoformat()
    prev_q = {**tw0["quotes"], **tp0["quotes"]}
    ids = [k for k in prev_q if keep_id(k, ind)]
    sym = {k: f"{k}.TW" if prev_q[k]["market"] == "上市" else f"{k}.TWO" for k in ids}
    meta = yahoo_spark(["^TWII", "^TWOII"] + list(sym.values()))
    tx = meta.get("^TWII")
    if not tx or dt.datetime.fromtimestamp(tx.get("regularMarketTime", 0), TZ).date() != today:
        print("SKIP 今天沒有開盤（休市或資料尚未開始）")
        return
    # Yahoo 台股報價約延遲 20 分鐘：時間以報價時間為準
    qt = dt.datetime.fromtimestamp(tx["regularMarketTime"], TZ)
    elapsed = (min(qt, qt.replace(hour=13, minute=30)) - qt.replace(hour=9, minute=0)).total_seconds() / 60
    frac = min(1.0, max(0.05, elapsed / 270))
    session = "收盤" if qt.time() >= dt.time(13, 30) else "盤中"
    now_q = {}
    for k in ids:
        m = meta.get(sym[k])
        if not m:
            continue
        traded = dt.datetime.fromtimestamp(m.get("regularMarketTime", 0), TZ).date() == today
        # 漲跌一律對照官方前一交易日收盤（Yahoo 的 chartPreviousClose 有時不是前一日）
        px, pc = m.get("regularMarketPrice"), prev_q[k].get("close")
        pc = pc if pc and pc == pc else m.get("chartPreviousClose")
        vol = float(m.get("regularMarketVolume") or 0) if traded else 0.0
        now_q[k] = {"name": prev_q[k]["name"], "market": prev_q[k]["market"], "open": np.nan,
                    "high": m.get("regularMarketDayHigh", np.nan) if traded else np.nan, "low": m.get("regularMarketDayLow", np.nan) if traded else np.nan,
                    "close": float(px) if px else np.nan, "chg": round(float(px - pc), 4) if traded and px and pc else np.nan,  # 今天還沒成交：不算漲跌
                    "vol": vol, "value": vol * float(px or 0)}
    # 讓「我的持股」「ETF 配息評比」等頁面一起更新：把前一交易日官方收盤與今天盤中價寫進股價檔，再重算
    write_prices(prev_q, P)
    write_prices({k: v for k, v in now_q.items() if not np.isnan(v["chg"])}, D)
    for script in ("export_dashboard.py", "etf_eval.py"):
        r = subprocess.run([sys.executable, script], cwd=ROOT / "src", stdout=subprocess.DEVNULL)
        print(f"{script} {'完成' if r.returncode == 0 else '失敗'}", flush=True)
    df = market_extra.add_hilo(make_rows(now_q, prev_q, D, P, ind, frac), D)
    df.to_csv(OUT / "market_all.csv", index=False)
    try:
        print(f"國際行情：{market_extra.write_world()} 項", flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"國際行情失敗：{e}", flush=True)

    def pct(m, base=None):
        base = base if base and base == base else (m or {}).get("chartPreviousClose")
        return round((m["regularMarketPrice"] / base - 1) * 100, 2) if m and base else np.nan
    tx_prev = tw0["index"].get("發行量加權股價指數", {}).get("close")
    to = meta.get("^TWOII") or {}
    (otc0, otc_p0), _ = otc_index(P, P)
    up, dn, fl = breadth(now_q, ind, False); up0, dn0, fl0 = breadth(prev_q, ind, False)
    eup, edn, efl = breadth(now_q, ind, True); eup0, edn0, efl0 = breadth(prev_q, ind, True)
    tw_c = lambda k, v: v["market"] == "上市"  # noqa: E731
    tp_c = lambda k, v: v["market"] == "上櫃"  # noqa: E731
    et_c = lambda k, v: k.startswith("00")  # noqa: E731
    write_summary([
        ("date", "資料日期", D, P),
        ("taiex", "加權指數", tx.get("regularMarketPrice"), tw0["index"].get("發行量加權股價指數", {}).get("close")),
        ("taiex_pct", "加權指數漲跌幅 %", pct(tx, tx_prev), tw0["index"].get("發行量加權股價指數", {}).get("pct")),
        ("otc", "櫃買指數", to.get("regularMarketPrice", np.nan), otc0),
        ("otc_pct", "櫃買指數漲跌幅 %", pct(to, otc0), otc_p0),
        # Yahoo 沒有櫃買指數即時值時，改提供上櫃個股平均漲跌幅
        ("otc_avg", "上櫃個股平均漲跌幅 %", avg_chg(now_q, ind, "上櫃"), avg_chg(prev_q, ind, "上櫃")),
        ("value_twse", "上市成交金額（億，個股＋ETF 估算）", round(qsum(now_q, ind, tw_c), 1), round(qsum(prev_q, ind, tw_c), 1)),
        ("value_otc", "上櫃成交金額（億，個股＋ETF 估算）", round(qsum(now_q, ind, tp_c), 1), round(qsum(prev_q, ind, tp_c), 1)),
        ("up", "上漲家數（上市櫃個股）", up, up0), ("down", "下跌家數", dn, dn0), ("flat", "平盤家數", fl, fl0),
        ("etf_up", "ETF 上漲檔數", eup, eup0), ("etf_down", "ETF 下跌檔數", edn, edn0), ("etf_flat", "ETF 平盤檔數", efl, efl0),
        ("etf_value", "ETF 成交金額（億）", round(qsum(now_q, ind, et_c), 1), round(qsum(prev_q, ind, et_c), 1)),
        ("elapsed", "盤中經過比例", round(frac, 3), 1),
    ], session, qt.strftime("%H:%M"))
    a, b = sector_avg(now_q, ind), sector_avg(prev_q, ind)
    pd.DataFrame([{"sector": k, "close": "", "pct": v, "prev_pct": b.get(k, np.nan)} for k, v in a.items()]
                 ).sort_values("pct", ascending=False).to_csv(OUT / "market_sector.csv", index=False)
    hist = index_history()
    if len(hist):
        hist = hist[hist.date.astype(str) <= D]
        hist.assign(date=hist.date.astype(str)).round(2).to_csv(OUT / "market_index.csv", index=False)
    print(f"盤中總覽（{session}，報價時間 {qt:%H:%M}）：{len(df)} 檔，與 {P} 收盤比較；加權指數 {tx.get('regularMarketPrice')}（{pct(tx, tx_prev)}%）")


def main():
    if "--live" in sys.argv:
        run_live()
        return
    today = dt.datetime.now(TZ).date()
    (d, tw, tp), (p, tw0, tp0) = last_two_days(today)
    D, P = d.isoformat(), p.isoformat()
    print(f"交易日 {D}，前一交易日 {P}", flush=True)
    stocks = pd.read_csv(ROOT / "data" / "stock_list.csv", dtype={"stock_id": str})
    ind = dict(zip(stocks.stock_id, stocks.industry))
    now_q = {**tw["quotes"], **tp["quotes"]}
    prev_q = {**tw0["quotes"], **tp0["quotes"]}
    # 股價檔補齊：今天、前一日，以及最近 15 個交易日中缺漏的日子（52 週高低要用到）
    write_prices(prev_q, P)
    write_prices(now_q, D)
    backfill_prices(D, {P, D})
    df = market_extra.add_hilo(make_rows(now_q, prev_q, D, P, ind), D)
    df.to_csv(OUT / "market_all.csv", index=False)

    up, dn, fl = breadth(now_q, ind, False); up0, dn0, fl0 = breadth(prev_q, ind, False)
    eup, edn, efl = breadth(now_q, ind, True); eup0, edn0, efl0 = breadth(prev_q, ind, True)
    et_c = lambda k, v: k.startswith("00")  # noqa: E731
    tx, tx0 = tw["index"].get("發行量加權股價指數", {}), tw0["index"].get("發行量加權股價指數", {})
    (otc, otc_p), (otc0, otc_p0) = otc_index(D, P)
    write_summary([
        ("date", "資料日期", D, P),
        ("taiex", "加權指數", tx.get("close"), tx0.get("close")),
        ("taiex_pct", "加權指數漲跌幅 %", tx.get("pct"), tx0.get("pct")),
        ("otc", "櫃買指數", otc, otc0),
        ("otc_pct", "櫃買指數漲跌幅 %", otc_p, otc_p0),
        ("value_twse", "上市成交金額（億）", round(tw["value"] / 1e8, 1), round(tw0["value"] / 1e8, 1)),
        ("value_otc", "上櫃成交金額（億）", round(tp["value"] / 1e8, 1), round(tp0["value"] / 1e8, 1)),
        ("up", "上漲家數（上市櫃個股）", up, up0), ("down", "下跌家數", dn, dn0), ("flat", "平盤家數", fl, fl0),
        ("etf_up", "ETF 上漲檔數", eup, eup0), ("etf_down", "ETF 下跌檔數", edn, edn0), ("etf_flat", "ETF 平盤檔數", efl, efl0),
        ("etf_value", "ETF 成交金額（億）", round(qsum(now_q, ind, et_c), 1), round(qsum(prev_q, ind, et_c), 1)),
        ("elapsed", "盤中經過比例", 1, 1),
    ], "收盤總匯", dt.datetime.now(TZ).strftime("%H:%M"))

    sec = [{"sector": k.replace("類指數", ""), "close": v["close"], "pct": v["pct"], "prev_pct": tw0["index"].get(k, {}).get("pct", np.nan)}
           for k, v in tw["index"].items() if k.endswith("類指數") and "兩倍" not in k and "反向" not in k]
    pd.DataFrame(sec).sort_values("pct", ascending=False).to_csv(OUT / "market_sector.csv", index=False)
    hist = index_history()
    hist = hist[hist.date.astype(str) <= D]
    hist.assign(date=hist.date.astype(str)).round(2).to_csv(OUT / "market_index.csv", index=False)
    market_extra.run_close(D, dict(zip(df.id.astype(str), pd.to_numeric(df.close, errors="coerce"))))
    print(f"市場總覽：{len(df)} 檔（個股 {int((df.kind == '個股').sum())}、ETF {int((df.kind == 'ETF').sum())}）、類股 {len(sec)}、指數 {len(hist)} 天")


if __name__ == "__main__":
    main()
