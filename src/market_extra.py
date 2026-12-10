"""台股每日總覽的延伸資料：三大法人、融資融券、國際行情、52 週新高新低。

資料來源：
- 證交所 BFI82U（三大法人買賣金額）、T86（個股三大法人買賣超）、MI_MARGN（信用交易統計）
- 櫃買中心 insti/summary、insti/dailyTrade、margin/balance
- Yahoo spark（國際指數、匯率、利率、商品，近 1 個月日線）
- data/prices/*.csv.gz（52 週高低）

輸出（output/dashboard/）：
- market_inst.csv：近 10 個交易日三大法人買賣超（億元，上市＋上櫃）
- market_inst_top.csv：最新一日個股三大法人買賣超（張，上市＋上櫃）
- market_margin.csv：近 10 個交易日融資餘額（億元）與融券餘額（張），上市＋上櫃
- market_world.csv：國際行情最新價、漲跌幅與近 1 個月走勢
法人與融資資料分別在收盤後約 15 點、晚上約 21 點公布；當天還沒公布時保留前一個交易日。
已抓過的日期會沿用舊檔，不重抓。
"""
from __future__ import annotations

import datetime as dt
import time
from pathlib import Path

import numpy as np
import pandas as pd
import requests

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "output" / "dashboard"
TZ = dt.timezone(dt.timedelta(hours=8))
S = requests.Session()
S.headers["User-Agent"] = "Mozilla/5.0"


def _json(url: str, params: dict | None = None):
    for k in range(3):
        try:
            r = S.get(url, params=params, timeout=30)
            if r.status_code == 200:
                return r.json()
        except Exception:  # noqa: BLE001
            pass
        time.sleep(2 * (k + 1))
    return None


def _n(x) -> float:
    try:
        return float(str(x).replace(",", "").strip())
    except ValueError:
        return np.nan


def trading_days(upto: str, n: int = 10) -> list[str]:
    """近 n 個交易日（取自 market_index.csv 的日期，含 upto 當天）。"""
    p = OUT / "market_index.csv"
    days = pd.read_csv(p).date.astype(str).tolist() if p.exists() else []
    days = sorted({d for d in days if d <= upto} | {upto})
    return days[-n:]


# ---------- 三大法人 ----------
def inst_day(d: str) -> dict | None:
    """某日三大法人買賣超（億元）；當天尚未公布回傳 None。"""
    tw = _json("https://www.twse.com.tw/rwd/zh/fund/BFI82U", {"type": "day", "dayDate": d.replace("-", ""), "response": "json"})
    if not tw or tw.get("stat") != "OK":
        return None
    t = {r[0]: _n(r[3]) for r in tw["data"]}
    tp = _json("https://www.tpex.org.tw/www/zh-tw/insti/summary", {"type": "Daily", "date": d.replace("-", "/"), "response": "json"})
    o = {}
    if tp and tp.get("tables") and tp["tables"][0].get("data"):
        o = {r[0].strip().replace("　", ""): _n(r[3]) for r in tp["tables"][0]["data"]}
    fx = t.get("外資及陸資(不含外資自營商)", 0) + t.get("外資自營商", 0) + o.get("外資及陸資合計", 0)
    tr = t.get("投信", 0) + o.get("投信", 0)
    de = t.get("自營商(自行買賣)", 0) + t.get("自營商(避險)", 0) + o.get("自營商合計", 0)
    return {"date": d, "foreign": round(fx / 1e8, 2), "trust": round(tr / 1e8, 2), "dealer": round(de / 1e8, 2),
            "total": round((fx + tr + de) / 1e8, 2), "otc_ok": int(bool(o))}


def write_inst(D: str) -> str | None:
    p = OUT / "market_inst.csv"
    old = pd.read_csv(p, dtype={"date": str}) if p.exists() else pd.DataFrame()
    have = set(old.date[old.otc_ok == 1]) if len(old) and "otc_ok" in old else set()
    rows = [r for _, r in old.iterrows()] if len(old) else []
    rows = [r.to_dict() for r in rows if r["date"] in have]
    for d in trading_days(D, 10):
        if d in have:
            continue
        r = inst_day(d)
        if r:
            rows.append(r)
        time.sleep(0.6)
    if not rows:
        return None
    df = pd.DataFrame(rows).drop_duplicates("date", keep="last").sort_values("date").tail(10)
    df.to_csv(p, index=False)
    return df.date.iloc[-1]


def write_inst_top(D: str, close: dict) -> str | None:
    """最新已公布那天的個股三大法人買賣超（張）。"""
    for d in reversed(trading_days(D, 3)):
        tw = _json("https://www.twse.com.tw/rwd/zh/fund/T86", {"date": d.replace("-", ""), "selectType": "ALLBUT0999", "response": "json"})
        if not tw or tw.get("stat") != "OK":
            continue
        f = tw["fields"]
        ix = {k: f.index(k) for k in ("外陸資買賣超股數(不含外資自營商)", "外資自營商買賣超股數", "投信買賣超股數", "自營商買賣超股數", "三大法人買賣超股數")}
        rows = []
        for r in tw["data"]:
            sid = r[0].strip()
            rows.append({"id": sid, "name": r[1].strip(),
                         "foreign": _n(r[ix["外陸資買賣超股數(不含外資自營商)"]]) + _n(r[ix["外資自營商買賣超股數"]]),
                         "trust": _n(r[ix["投信買賣超股數"]]), "dealer": _n(r[ix["自營商買賣超股數"]]), "total": _n(r[ix["三大法人買賣超股數"]])})
        tp = _json("https://www.tpex.org.tw/www/zh-tw/insti/dailyTrade", {"type": "Daily", "sect": "EW", "date": d.replace("-", "/"), "response": "json"})
        if tp and tp.get("tables"):
            for r in tp["tables"][0].get("data", []):
                if len(r) < 24:
                    continue
                rows.append({"id": r[0].strip(), "name": r[1].strip(), "foreign": _n(r[10]), "trust": _n(r[13]), "dealer": _n(r[22]), "total": _n(r[23])})
        df = pd.DataFrame(rows)
        df = df[df.id.isin(close.keys())]
        for c in ("foreign", "trust", "dealer", "total"):
            df[c] = (df[c] / 1000).round(0)  # 股 → 張
        px = df.id.map(close)
        df["value"] = (df.total * 1000 * px / 1e8).round(2)  # 估計金額（億）＝張數 × 收盤價
        df["foreign_value"] = (df.foreign * 1000 * px / 1e8).round(2)
        df["trust_value"] = (df.trust * 1000 * px / 1e8).round(2)
        df.insert(0, "date", d)
        df[(df.total != 0) | (df.foreign != 0) | (df.trust != 0)].to_csv(OUT / "market_inst_top.csv", index=False)
        return d
    return None


# ---------- 融資融券 ----------
def margin_day(d: str) -> dict | None:
    tw = _json("https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN", {"date": d.replace("-", ""), "selectType": "MS", "response": "json"})
    if not tw or tw.get("stat") != "OK" or not tw.get("tables") or not tw["tables"][0].get("data"):
        return None
    t = {r[0]: r for r in tw["tables"][0]["data"]}
    amt, amt0 = _n(t["融資金額(仟元)"][5]), _n(t["融資金額(仟元)"][4])
    sh, sh0 = _n(t["融券(交易單位)"][5]), _n(t["融券(交易單位)"][4])
    tp = _json("https://www.tpex.org.tw/www/zh-tw/margin/balance", {"date": d.replace("-", "/"), "response": "json"})
    ok = 0
    if tp and tp.get("tables") and tp["tables"][0].get("summary"):
        sm = {r[1]: r for r in tp["tables"][0]["summary"]}
        if "融資金(仟元)" in sm and "合計(張)" in sm:
            amt += _n(sm["融資金(仟元)"][6]); amt0 += _n(sm["融資金(仟元)"][2])
            sh += _n(sm["合計(張)"][14]); sh0 += _n(sm["合計(張)"][10])
            ok = 1
    return {"date": d, "margin": round(amt / 1e5, 1), "margin_chg": round((amt - amt0) / 1e5, 1),
            "short": int(sh), "short_chg": int(sh - sh0), "otc_ok": ok}


def write_margin(D: str) -> str | None:
    p = OUT / "market_margin.csv"
    old = pd.read_csv(p, dtype={"date": str}) if p.exists() else pd.DataFrame()
    have = set(old.date[old.otc_ok == 1]) if len(old) and "otc_ok" in old else set()
    rows = [r.to_dict() for _, r in old.iterrows() if r["date"] in have] if len(old) else []
    for d in trading_days(D, 10):
        if d in have:
            continue
        r = margin_day(d)
        if r:
            rows.append(r)
        time.sleep(0.6)
    if not rows:
        return None
    df = pd.DataFrame(rows).drop_duplicates("date", keep="last").sort_values("date").tail(10)
    df.to_csv(p, index=False)
    return df.date.iloc[-1]


# ---------- 國際行情 ----------
WORLD = [
    ("^DJI", "道瓊工業", "美股"), ("^GSPC", "標普 500", "美股"), ("^IXIC", "那斯達克", "美股"), ("^SOX", "費城半導體", "美股"),
    ("TSM", "台積電 ADR", "美股"), ("^VIX", "VIX 恐慌指數", "美股"),
    ("^N225", "日經 225", "亞洲"), ("^KS11", "韓國綜合", "亞洲"), ("^HSI", "香港恆生", "亞洲"), ("000001.SS", "上證指數", "亞洲"),
    ("TWD=X", "美元兌台幣", "匯率利率"), ("^TNX", "美國 10 年債殖利率", "匯率利率"), ("JPY=X", "美元兌日圓", "匯率利率"),
    ("CL=F", "西德州原油", "商品"), ("GC=F", "黃金", "商品"), ("BTC-USD", "比特幣", "商品"),
]


def write_world() -> int:
    r = _json("https://query1.finance.yahoo.com/v7/finance/spark",
              {"symbols": ",".join(s for s, _, _ in WORLD), "range": "1mo", "interval": "1d"})
    if not r:
        return 0
    res = {x["symbol"]: x["response"][0] for x in r.get("spark", {}).get("result", []) if x.get("response")}
    rows = []
    for sym, name, grp in WORLD:
        x = res.get(sym)
        if not x:
            continue
        ts = x.get("timestamp") or []
        cl = (x.get("indicators", {}).get("quote") or [{}])[0].get("close") or []
        pts = [(t, c) for t, c in zip(ts, cl) if c is not None]
        if len(pts) < 2:
            continue
        m = x.get("meta", {})
        last = m.get("regularMarketPrice") or pts[-1][1]
        # 最新價若比最後一根日線新（盤中），以前一根日線收盤為比較基準
        lt = m.get("regularMarketTime") or pts[-1][0]
        off = dt.timedelta(seconds=m.get("gmtoffset") or 0)  # 用交易所當地日期比對，避免美股收盤跨日
        day = lambda t: (dt.datetime.fromtimestamp(t, dt.timezone.utc) + off).date()  # noqa: E731
        base = pts[-2][1] if day(lt) == day(pts[-1][0]) else pts[-1][1]
        rows.append({"symbol": sym, "name": name, "group": grp, "close": round(last, 4), "chg_pct": round((last / base - 1) * 100, 2),
                     "time": dt.datetime.fromtimestamp(lt, TZ).strftime("%m/%d %H:%M"),
                     "month_pct": round((last / pts[0][1] - 1) * 100, 2),
                     "series": ";".join(f"{c:.4g}" for _, c in pts)})
    if rows:
        pd.DataFrame(rows).to_csv(OUT / "market_world.csv", index=False)
    return len(rows)


# ---------- 52 週新高新低 ----------
def add_hilo(df: pd.DataFrame, D: str) -> pd.DataFrame:
    """market_all 加上 hi52 / lo52（前一年最高、最低，不含今天）與 hilo（1 創新高、-1 創新低）。"""
    start = (pd.Timestamp(D) - pd.DateOffset(years=1)).strftime("%Y-%m-%d")
    hi, lo = {}, {}
    for sid in df.id.astype(str):
        p = ROOT / "data" / "prices" / f"{sid}.csv.gz"
        if not p.exists():
            continue
        try:
            x = pd.read_csv(p, usecols=["date", "high", "low", "close"])
        except Exception:  # noqa: BLE001
            continue
        x = x[(x.date.astype(str) >= start) & (x.date.astype(str) < D)]
        if len(x) < 120:  # 上市不到半年不算
            continue
        hi[sid], lo[sid] = float(x.high.max()), float(x.low.min())
    ids = df.id.astype(str)
    df["hi52"] = ids.map(hi)
    df["lo52"] = ids.map(lo)
    c = pd.to_numeric(df.close, errors="coerce")
    df["hilo"] = np.where(c > df.hi52, 1, np.where(c < df.lo52, -1, 0))
    df.loc[df.hi52.isna() | pd.to_numeric(df.chg_pct, errors="coerce").isna(), "hilo"] = 0
    df.loc[(c < df.lo52 * 0.6) | (c > df.hi52 * 1.6), "hilo"] = 0  # 多半是分割、減資造成的價格跳動，不算
    return df


def run_close(D: str, close: dict) -> None:
    """收盤後（含隔天早上）跑：法人、融資、國際行情。任何一項失敗都不影響其他。"""
    for name, fn in (("三大法人", lambda: write_inst(D)), ("個股法人", lambda: write_inst_top(D, close)),
                     ("融資融券", lambda: write_margin(D)), ("國際行情", write_world)):
        try:
            print(f"{name}：{fn()}", flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"{name} 失敗：{e}", flush=True)


if __name__ == "__main__":
    d = dt.datetime.now(TZ).date().isoformat()
    a = pd.read_csv(OUT / "market_all.csv", dtype={"id": str})
    run_close(a.date.iloc[0], dict(zip(a.id, pd.to_numeric(a.close, errors="coerce"))))
