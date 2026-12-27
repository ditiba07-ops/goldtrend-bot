"""
Second round of research: do interest-rate ("carry"), value, momentum and trend ideas make money?
Ideas were fixed before running. Judge them on 2013+, not on the years used for choosing.

  pip install pandas
  B=https://raw.githubusercontent.com/datasets
  mkdir data
  curl -o data/fx.csv    $B/exchange-rates/main/data/daily.csv
  curl -o data/rates.csv $B/central-bank-policy-rates/main/data/monthly.csv
  curl -o data/cpi.csv   $B/cpi/main/data/cpi.csv
  curl -o data/gold.csv  $B/gold-prices/main/data/monthly.csv
  curl -o data/sp.csv    $B/s-and-p-500/main/data/data.csv
  python forex_research.py data

All results are returns on top of cash interest, scaled to about 10% volatility.
Sources: Federal Reserve H.10, BIS policy rates, World Bank CPI and gold, Shiller S&P 500.
"""
import sys

import numpy as np
import pandas as pd

# currency: (name in FX file, BIS code, CPI code, one-way trading cost)
CCY = {"EUR": ("Euro", "XM", "DEU", 1e-4), "GBP": ("United Kingdom", "GB", "GBR", 1e-4),
       "JPY": ("Japan", "JP", "JPN", 1e-4), "AUD": ("Australia", "AU", "AUS", 1e-4),
       "NZD": ("New Zealand", "NZ", "NZL", 1.5e-4), "CAD": ("Canada", "CA", "CAN", 1e-4),
       "CHF": ("Switzerland", "CH", "CHE", 1e-4), "NOK": ("Norway", "NO", "NOR", 3e-4),
       "SEK": ("Sweden", "SE", "SWE", 3e-4), "MXN": ("Mexico", "MX", "MEX", 5e-4),
       "ZAR": ("South Africa", "ZA", "ZAF", 7e-4)}
MAIN = list(CCY)[:9]
SPLIT = "2013"


def load(d):
    fx = pd.read_csv(f"{d}/fx.csv", parse_dates=["Date"]).pivot(index="Date", columns="Country", values="Exchange rate")
    px = pd.DataFrame({c: 1 / fx[v[0]] for c, v in CCY.items()}).loc["1999":].ffill().dropna(how="all")
    r = pd.read_csv(f"{d}/rates.csv")
    r["date"] = pd.to_datetime(r["date"]) + pd.offsets.MonthEnd(0)
    r = r.pivot(index="date", columns="country_code", values="rate") / 100
    rates = pd.DataFrame({c: r[v[1]] for c, v in CCY.items()}).ffill(limit=3)
    cpi = pd.read_csv(f"{d}/cpi.csv")
    cpi.columns = ["name", "code", "year", "cpi"]
    cpi = cpi.pivot(index="year", columns="code", values="cpi")
    rel = pd.DataFrame({c: cpi[v[2]] / cpi["USA"] for c, v in CCY.items()})
    return px, rates, r["US"].ffill(limit=3), rel


def ranked(s):
    """Long the highest, short the lowest; weights sum to zero, gross size 1."""
    k = s.rank(axis=1)
    k = k.sub(k.mean(axis=1), axis=0)
    return k.div(k.abs().sum(axis=1), axis=0)


def simulate(px, rates, us, w, cost, markup):
    """Monthly weights, traded one day after month end; daily returns at ~10% volatility."""
    ret = px.pct_change()
    diff = rates.sub(us, axis=0).reindex(px.index, method="ffill")
    w = w.reindex(px.index, method="ffill").shift(2).fillna(0)
    raw = (w * ret).sum(axis=1)
    vol = raw.rolling(120, min_periods=60).std().shift(1) * np.sqrt(252)
    month = px.index.to_period("M")
    first = pd.Series(month != month.to_series().shift().values, px.index)
    scale = (0.10 / vol).clip(upper=6).where(first).ffill().fillna(0)
    pos = w.mul(scale, axis=0)
    trade = pos.diff().abs().mul(pd.Series({c: v[3] for c, v in CCY.items()})[px.columns]).sum(axis=1)
    return (pos * (ret + diff / 252)).sum(axis=1) - cost * trade - markup * pos.abs().sum(axis=1) / 252


def monthly_trend(price, income, us, markup):
    """Own it while above its level 12 months ago. Input prices are monthly AVERAGES,
    so one month is skipped between signal and return to avoid false predictability."""
    ex = price.pct_change() + income - us.reindex(price.index).ffill() / 12 - markup / 12
    hold = (price > price.shift(12)).astype(float).shift(2)
    size = (0.10 / (ex.rolling(36).std() * np.sqrt(12))).clip(upper=2).shift(2)
    return (hold * size * ex).loc["1999":], (size * ex).loc["1999":]


def line(name, r):
    out = f"{name:<34}"
    for part in (r[:str(int(SPLIT) - 1)], r[SPLIT:]):
        part = part.loc["2000-06":].dropna()
        n = 252 if len(part) > 1500 else 12
        c = (1 + part).cumprod()
        years = len(part) / n
        sh = part.mean() / part.std() * np.sqrt(n)
        out += f" | {c.iloc[-1] ** (1 / years) - 1:>6.1%} {1 - (c / c.cummax()).min():>6.1%} {sh:>5.2f} ±{2 / np.sqrt(years):.1f}"
    print(out)


def main():
    d = sys.argv[1]
    px, rates, us, rel = load(d)
    ends = px.groupby(px.index.to_period("M")).tail(1).index
    m = px.loc[ends]
    mr = rates.reindex(ends, method="ffill")
    usm = us.reindex(ends, method="ffill")
    # Annual inflation is used only from the middle of the following year, when it is known.
    relm = rel.set_axis(pd.to_datetime([f"{y + 1}-07-01" for y in rel.index])).reindex(ends, method="ffill")
    total = (1 + m.pct_change() + mr.sub(usm, axis=0) / 12).cumprod()
    real = m * relm
    sig = {"carry": mr, "momentum 12m": total / total.shift(12), "value": -(real / real.rolling(60, min_periods=24).mean())}
    print(f"{'':<34} |      up to 2012           |      2013 onwards (unseen)")
    print(f"{'':<34} |  /year   drop Sharpe      |  /year   drop Sharpe")
    keep = {}
    for label, names in (("9 currencies", MAIN), ("11 currencies", list(CCY))):
        ws = {k: ranked(s[names]) for k, s in sig.items()}
        ws["carry+momentum+value"] = sum(w.fillna(0) for w in ws.values()) / 3
        for k, w in ws.items():
            keep[label, k] = r = simulate(px[names], rates[names], us, w, 1, 0.01)
            line(f"{k}, {label}", r)
        line(f"  same, no costs, {label}", simulate(px[names], rates[names], us, w, 0, 0))
    g = pd.read_csv(f"{d}/gold.csv")
    g = g.set_axis(["date", "p"], axis=1).assign(date=lambda x: pd.to_datetime(x.date) + pd.offsets.MonthEnd(0)).set_index("date").p
    s = pd.read_csv(f"{d}/sp.csv").iloc[:, :3].set_axis(["date", "p", "div"], axis=1)
    s = s.assign(date=pd.to_datetime(s.date) + pd.offsets.MonthEnd(0)).set_index("date")
    s["div"] = s["div"].ffill()
    gt, gh = monthly_trend(g, 0, us, 0.01)
    st, sh = monthly_trend(s.p, s["div"] / 12 / s.p, us, 0.01)
    for n, r in (("gold 12m trend", gt), ("gold always held", gh), ("US stocks 12m trend", st), ("US stocks always held", sh)):
        line(n, r)
    fx = keep["9 currencies", "carry+momentum+value"].groupby(lambda x: x + pd.offsets.MonthEnd(0)).apply(lambda x: (1 + x).prod() - 1)
    mix = pd.concat([fx, gt, st], axis=1).dropna().mean(axis=1)
    line("mix: currencies + gold + stocks", mix)
    line("  mix without currencies", pd.concat([gt, st], axis=1).dropna().mean(axis=1))
    line("  mix without currencies, held", pd.concat([gh, sh], axis=1).dropna().mean(axis=1))


if __name__ == "__main__":
    main()
