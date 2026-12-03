"""ETF 配息評比：找出「配息率 × 配息次數 × 穩定度」綜合起來拿到最多現金股利的 ETF。

和 5 年殖利率排行不同，這裡納入上市滿 1 年的 ETF（00919、00929、00940 等新的高股息 ETF 才看得到），
並檢查「是不是賺股息賠價差」。

輸出 output/dashboard/etf_eval.csv（所有合格 ETF，依綜合分數排序）。

指標（股價與股利都已依分割調整到同一基準）：
- ttm_div / ttm_yield：近 12 個月每股現金股利、÷ 最新收盤 = 現價買進的年化現金殖利率
- avg_yield / min_yield：最多近 5 個 12 個月區間，各區間股利 ÷ 區間平均價的平均與最低
- freq：近 12 個月配息次數（月配 12、季配 4、半年配 2、年配 1）
- div_growth：近 12 個月股利 ÷ 前 12 個月股利 − 1
- tr_1y / tr_ann：近 1 年含息報酬、可得期間（最多 5 年）年化含息報酬
- price_1y：近 1 年價格變化（不含息）。殖利率高但價格持續下跌 = 賺股息賠價差
- cash_per_1m：以 100 萬元在最新收盤價買進，照近 12 個月配息算每年拿到的現金
- lots：近 1 年日均成交量（張）
- ttm_events：近 12 個月每次除息「月份:每股金額」，以分號分隔

- exp_yield：預估殖利率 = (現價殖利率 + 平均殖利率) ÷ 2；有 2 年以上紀錄時，現價殖利率最多採計平均的 1.3 倍，
  避免某一年配出大量資本利得而高估。exp_cash_1m = 100 萬元照預估殖利率一年拿到的現金

配息頻率分組 freq_group：依近 12 個月配息次數分成 月配（≥7）/ 季配（3～6）/ 半年配（2）/ 年配（1），
  各組分開排名（rank_grp = 同頻率內名次；rank_cat = 同類別內名次）。頻率本身不再加分——
  同樣殖利率下，月配跟年配一年拿到的現金一樣多，只是入帳節奏不同。

綜合分數（0～100）：
  預估殖利率 50%、配息穩定度（最低 ÷ 平均殖利率 70%、股利成長 30%）25%、年化含息報酬 15%（避免賺息賠價）
  → 以上三項為「同頻率組內」的百分位；
  流動性 10%：日均量的飽和分數 = log10(張數/50) ÷ log10(1000/50)，日均 1000 張以上就拿滿分，
  不會因為成交量特別大（例如 00878、0056）而一直加分。
排除：槓桿 / 反向 / 期貨 ETF、上市未滿 1 年、近 12 個月沒配息、日均量 < 50 張（太冷門價差大、可能溢價）。
"""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
EXCLUDE_WORDS = ("正2", "反1", "反向", "槓桿", "期貨", "2X", "-1X", "正向", "VIX", "原油", "黃金", "白銀", "美元指數")
WEIGHTS = {"exp_yield": .50, "stability": .25, "tr_ann": .15, "lots": .10}
FREQ_ORDER = ["月配", "季配", "半年配", "年配"]


def freq_group(n: int) -> str:
    return "月配" if n >= 7 else "季配" if n >= 3 else "半年配" if n == 2 else "年配"


def category(sid: str, name: str) -> str:
    if sid.endswith("B") or "債" in name:
        return "債券型"
    if any(w in name for w in ("高股息", "高息", "股利", "優息", "收益", "高填息", "息")):
        return "台股高股息" if not any(w in name for w in ("美國", "全球", "日本", "中國", "亞", "歐", "印度", "越南")) else "海外股票"
    if any(w in name for w in ("美國", "全球", "日本", "中國", "亞", "歐", "印度", "越南", "S&P", "那斯達克", "NASDAQ", "費城", "標普", "道瓊")):
        return "海外股票"
    return "台股市值 / 主題"


def evaluate() -> pd.DataFrame:
    stocks = pd.read_csv(ROOT / "data" / "stock_list.csv", dtype={"stock_id": str})
    etfs = stocks[stocks.stock_id.str.startswith("00")]
    dv = pd.read_csv(ROOT / "data" / "dividends.csv", dtype={"stock_id": str}, parse_dates=["date"])
    dg = {k: g.sort_values("date") for k, g in dv.groupby("stock_id")}
    rows = []
    for e in etfs.itertuples():
        if any(w in e.stock_name for w in EXCLUDE_WORDS):
            continue
        p = ROOT / "data" / "prices" / f"{e.stock_id}.csv.gz"
        if not p.exists():
            continue
        px = pd.read_csv(p, parse_dates=["date"])
        px = px[px["close"] > 0]
        if px.empty:
            continue
        end = px["date"].iloc[-1]
        if (pd.Timestamp.today() - end).days > 20 or (end - px["date"].iloc[0]).days < 365:
            continue
        d = dg.get(e.stock_id, pd.DataFrame(columns=["date", "cash_dividend"]))
        close = px["close"].iloc[-1]
        win = []
        for k in range(5):
            hi, lo = end - pd.DateOffset(years=k), end - pd.DateOffset(years=k + 1)
            if lo < px["date"].iloc[0] - pd.Timedelta(days=7):
                break
            dd = d[(d.date > lo) & (d.date <= hi)]["cash_dividend"]
            pp = px[(px.date > lo) & (px.date <= hi)]["close"]
            win.append({"div": dd.sum(), "n": len(dd), "yield": dd.sum() / pp.mean() * 100 if len(pp) else np.nan})
        if not win or win[0]["n"] == 0:
            continue
        y1 = px[px.date > end - pd.DateOffset(years=1)]
        lots = (y1["volume"].mean() or 0) / 1000
        if lots < 50:
            continue
        yrs = min(len(win), 5)
        start_px = px[px.date <= end - pd.DateOffset(years=yrs)]
        base = start_px.iloc[-1] if len(start_px) else px.iloc[0]
        tr_ann = ((px["adjclose"].iloc[-1] / base["adjclose"]) ** (1 / yrs) - 1) * 100
        b1 = px[px.date <= end - pd.DateOffset(years=1)].iloc[-1]
        ys = [w["yield"] for w in win if not np.isnan(w["yield"])]
        last = d[d.date <= end].tail(1)
        rows.append({
            "id": e.stock_id, "name": e.stock_name, "asof": end.strftime("%Y-%m-%d"), "category": category(e.stock_id, e.stock_name),
            "market": "上市" if e.type == "twse" else "上櫃",
            "listed": px["date"].iloc[0].strftime("%Y-%m-%d"), "years": round((end - px["date"].iloc[0]).days / 365.25, 1),
            "close": round(close, 2), "ttm_div": round(win[0]["div"], 4), "freq": win[0]["n"],
            "ttm_yield": round(win[0]["div"] / close * 100, 2),
            "avg_yield": round(float(np.mean(ys)), 2), "min_yield": round(float(np.min(ys)), 2), "yield_years": len(ys),
            "div_growth": round((win[0]["div"] / win[1]["div"] - 1) * 100, 1) if len(win) > 1 and win[1]["div"] > 0 else "",
            "last_ex": last["date"].iloc[0].strftime("%Y-%m-%d") if len(last) else "",
            "last_amt": round(float(last["cash_dividend"].iloc[0]), 4) if len(last) else "",
            # 近 12 個月每次除息的「月份:每股金額」，供試算表推估每月入帳
            "ttm_events": ";".join(f"{t.month}:{a:.4f}" for t, a in zip(
                d[(d.date > end - pd.DateOffset(years=1)) & (d.date <= end)]["date"],
                d[(d.date > end - pd.DateOffset(years=1)) & (d.date <= end)]["cash_dividend"])),
            "tr_1y": round((px["adjclose"].iloc[-1] / b1["adjclose"] - 1) * 100, 1),
            "tr_ann": round(tr_ann, 1), "tr_years": yrs,
            "price_1y": round((close / b1["close"] - 1) * 100, 1),
            "cash_per_1m": int(round(1_000_000 / (close * 1.001425) // 1 * win[0]["div"])),
            "lots": int(round(lots)),
        })
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    cap = np.where(df["yield_years"] >= 2, np.minimum(df["ttm_yield"], df["avg_yield"] * 1.3), df["ttm_yield"])
    df["exp_yield"] = ((cap + df["avg_yield"]) / 2).round(2)
    df["exp_cash_1m"] = (1_000_000 / 1.001425 * df["exp_yield"] / 100).round(-2).astype(int)
    g = df["div_growth"].replace("", np.nan).astype(float)
    df["stability_raw"] = (df["min_yield"] / df["avg_yield"]).clip(0, 1) * 0.7 + (g.clip(-30, 30).fillna(0) + 30) / 60 * 0.3
    df.loc[df["yield_years"] < 2, "stability_raw"] *= 0.8  # 歷史太短，穩定度打折
    df["freq_group"] = df["freq"].map(freq_group)
    parts = {"exp_yield": "exp_yield", "stability": "stability_raw", "tr_ann": "tr_ann"}
    df["score"] = 0.0
    for k, col in parts.items():
        df[f"s_{k}"] = df.groupby("freq_group")[col].rank(pct=True) * 100
        df["score"] += df[f"s_{k}"] * WEIGHTS[k]
    df["s_lots"] = (np.log10(df["lots"].clip(lower=50) / 50) / np.log10(1000 / 50)).clip(0, 1) * 100
    df["score"] += df["s_lots"] * WEIGHTS["lots"]
    df["score"] = df["score"].round(1)
    notes = []
    for r in df.itertuples():
        n = []
        if r.price_1y < -10 and r.tr_1y < 0:
            n.append("近一年含息仍虧損，留意賺股息賠價差")
        if isinstance(r.div_growth, float) and r.div_growth <= -20:
            n.append(f"股利比前一年少 {abs(r.div_growth):.0f}%")
        if r.yield_years < 2:
            n.append("上市未滿 2 年，歷史短")
        if r.ttm_yield >= r.avg_yield * 1.4 and r.yield_years >= 2:
            n.append("近一年殖利率明顯高於過去，可能不易持續")
        notes.append("；".join(n))
    df["note"] = notes
    df["rank_cat"] = df.groupby("category")["score"].rank(ascending=False, method="first").astype(int)
    df["rank_grp"] = df.groupby("freq_group")["score"].rank(ascending=False, method="first").astype(int)
    keep = ["id", "name", "asof", "category", "market", "listed", "years", "close", "ttm_div", "freq", "ttm_yield", "avg_yield",
            "min_yield", "yield_years", "div_growth", "last_ex", "last_amt", "tr_1y", "tr_ann", "tr_years", "price_1y",
            "cash_per_1m", "exp_yield", "exp_cash_1m", "lots", "score", "rank_cat", "s_exp_yield", "s_stability", "s_tr_ann", "s_lots", "note",
            "ttm_events", "freq_group", "rank_grp"]
    for c in [c for c in keep if c.startswith("s_")]:
        df[c] = df[c].round(0).astype(int)
    df["_g"] = df["freq_group"].map(FREQ_ORDER.index)
    return df.sort_values(["_g", "score"], ascending=[True, False])[keep]


def main():
    df = evaluate()
    out = ROOT / "output" / "dashboard" / "etf_eval.csv"
    df.to_csv(out, index=False)
    print(f"ETF 評比：{len(df)} 檔 → {out}")
    print(df["freq_group"].value_counts().to_string())
    for g in FREQ_ORDER:
        print(g, df[df.freq_group == g].head(5)[["id", "name", "exp_yield", "lots", "score"]].to_string(index=False))


if __name__ == "__main__":
    main()
