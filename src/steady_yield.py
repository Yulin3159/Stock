"""穩健存股篩選：近三年平均現金股利 ÷ 最新收盤價，加上穩定度條件。

三年 = 以最新交易日 END 往回切 3 個滾動 12 個月區間：(END-k 年, END-(k-1) 年]，k=3,2,1。
殖利率 = 三個區間現金股利的平均 ÷ 最新收盤價。

通過「穩健條件」須全部符合（任一不符就寫進 reason）：
  - 上市櫃滿 3 年、仍在交易
  - 近三年每年都有配息
  - 股利沒有大幅縮水：每一年都不低於前面年度最高值的 6 成（成長不扣分），且最近一年 ≥ 三年平均的 8 成
  - 沒有單年殖利率（區間股利 ÷ 區間均價）≥ 12%（多半是一次性配發或減資退錢）
  - 三年股價跌幅不超過 20%，且三年含息報酬為正
  - 近一年日均量 ≥ 500 張
  - 近 8 年至少 7 年有配息

輸出 output/dashboard/steady.csv（全部有配息紀錄的標的，含未通過原因）。
"""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
OUT = ROOT / "output" / "dashboard"


def main():
    stocks = pd.read_csv(DATA / "stock_list.csv", dtype={"stock_id": str})
    stocks = stocks[stocks["type"].isin(["twse", "tpex"])]
    divs = pd.read_csv(DATA / "dividends.csv", dtype={"stock_id": str}, parse_dates=["date"])
    divs = divs[divs["cash_dividend"] > 0]
    by = {k: g for k, g in divs.groupby("stock_id")}

    px_all = {}
    for s in stocks.itertuples():
        p = DATA / "prices" / f"{s.stock_id}.csv.gz"
        if s.stock_id not in by or not p.exists():
            continue
        px = pd.read_csv(p, parse_dates=["date"])
        px = px[px["close"] > 0]
        if not px.empty:
            px_all[s.stock_id] = px
    end = max(px["date"].max() for px in px_all.values())
    b = [end - pd.DateOffset(years=k) for k in range(9)]

    rows = []
    for s in stocks.itertuples():
        px = px_all.get(s.stock_id)
        if px is None:
            continue
        if px["date"].max() < end - pd.Timedelta(days=20) or px["date"].min() > b[3] + pd.Timedelta(days=10):
            continue  # 已下市或上市未滿 3 年
        d = by[s.stock_id]
        win = lambda k: (d["date"] > b[k]) & (d["date"] <= b[k - 1])
        sums = [d.loc[win(k), "cash_dividend"].sum() for k in (3, 2, 1)]  # 舊→新
        avgp = [px.loc[(px["date"] > b[k]) & (px["date"] <= b[k - 1]), "close"].mean() for k in (3, 2, 1)]
        paid8 = sum(1 for k in range(1, 9) if d.loc[win(k), "cash_dividend"].sum() > 0)
        last = px.iloc[-1]
        y1 = px[px["date"] > b[1]]
        y3 = px[px["date"] > b[3]]
        avg = float(np.mean(sums))
        y_hi = max((x / a if a > 0 else 0) for x, a in zip(sums, avgp))
        ret3 = y3["adjclose"].iloc[-1] / y3["adjclose"].iloc[0] - 1
        px3 = y3["close"].iloc[-1] / y3["close"].iloc[0] - 1
        lots = y1["volume"].mean() / 1000 if len(y1) else 0.0

        why = []
        if min(sums) <= 0:
            why.append("近三年有一年沒配息")
        elif sums[1] < 0.6 * sums[0] or sums[2] < 0.6 * max(sums[:2]):
            why.append("股利曾大幅縮水")
        if sums[-1] > 0 and sums[-1] < 0.8 * avg:
            why.append("最近一年股利減少")
        if y_hi >= 0.12:
            why.append("單年殖利率 ≥12%")
        if px3 < -0.2:
            why.append("三年股價跌超過 2 成")
        if ret3 <= 0:
            why.append("三年含息報酬為負")
        if lots < 500:
            why.append("成交量不足 500 張")
        if paid8 < 7:
            why.append("近 8 年配息不到 7 年")

        rows.append({
            "id": s.stock_id, "name": s.stock_name,
            "kind": "ETF" if s.stock_id.startswith("00") else "個股",
            "industry": "" if pd.isna(s.industry) else s.industry,
            "d1": round(sums[0], 3), "d2": round(sums[1], 3), "d3": round(sums[2], 3),
            "avg_div": round(avg, 3), "close": round(float(last["close"]), 2),
            "yield3": round(avg / last["close"] * 100, 2),
            "y_hi": round(y_hi * 100, 2),
            "ret3": round(ret3 * 100, 1), "px3": round(px3 * 100, 1),
            "lots": int(round(lots)), "paid8": paid8,
            "ok": int(not why), "reason": "、".join(why),
            "end": end.strftime("%Y-%m-%d"),
        })

    df = pd.DataFrame(rows).sort_values("yield3", ascending=False)
    df["rank"] = pd.array([pd.NA] * len(df), dtype="Int64")
    for kind in ("個股", "ETF"):
        m = (df["kind"] == kind) & (df["ok"] == 1)
        df.loc[m, "rank"] = range(1, int(m.sum()) + 1)
    OUT.mkdir(parents=True, exist_ok=True)
    df.to_csv(OUT / "steady.csv", index=False)
    ok = df[df["ok"] == 1]
    print(f"穩健存股：資料截止 {end.date()}，{len(df)} 檔有配息紀錄，通過 {len(ok)} 檔"
          f"（個股 {int((ok.kind == '個股').sum())}、ETF {int((ok.kind == 'ETF').sum())}）")


if __name__ == "__main__":
    main()
