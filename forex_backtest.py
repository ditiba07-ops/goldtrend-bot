"""
Backtest of the rules in forex.py on daily prices (Yahoo Finance), from 2001.

  python forex_backtest.py download prices      # once: saves the price files in ./prices
  curl -o prices/rates.csv \\
    https://raw.githubusercontent.com/datasets/central-bank-policy-rates/main/data/monthly.csv
  python forex_backtest.py prices

Every open position pays the central-bank rate of its currency plus MARKUP a year, and
SPREAD on every buy and sell. Index positions earn a rough average dividend.
Decisions use one day's close and are carried out at the NEXT day's close.
Not included: the currency effect on profits made in EUR, GBP, HKD and AUD.
Gold is the futures price, which already contains the interest, so gold pays only MARKUP.
"""
import bisect
import csv
import json
import math
import os
import sys
import urllib.request
from datetime import date, datetime, timezone

from forex import DEFAULT_INSTRUMENTS, MIN_CLOSES, STOP, make_plan, shares

# market: (Yahoo symbol, BIS code for the interest rate, dividend per year)
MARKETS = {"XAU_USD": ("GC=F", None, 0), "SPX500_USD": ("^GSPC", "US", .017), "NAS100_USD": ("^NDX", "US", .007),
           "DE30_EUR": ("^GDAXI", "XM", 0), "UK100_GBP": ("^FTSE", "GB", .033), "FR40_EUR": ("^FCHI", "XM", .028),
           "EU50_EUR": ("^STOXX50E", "XM", .028), "JP225_USD": ("^N225", "US", .014),
           "HK33_HKD": ("^HSI", "HK", .03), "AU200_AUD": ("^AXJO", "AU", .035)}
MARKUP, SPREAD = 0.025, 0.0003


def download(folder):
    os.makedirs(folder, exist_ok=True)
    for name, (symbol, _, _) in MARKETS.items():
        url = ("https://query1.finance.yahoo.com/v8/finance/chart/" + urllib.request.quote(symbol)
               + f"?period1=315532800&period2={int(datetime.now().timestamp())}&interval=1d")
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=60) as r, open(f"{folder}/{name}.json", "wb") as f:
            f.write(r.read())
        print("saved", name)


def load(folder, names):
    prices = {}
    for n in names:
        with open(f"{folder}/{n}.json") as f:
            r = json.load(f)["chart"]["result"][0]
        off = r["meta"]["gmtoffset"]
        prices[n] = {datetime.fromtimestamp(t + off, timezone.utc).date().isoformat(): c
                     for t, c in zip(r["timestamp"], r["indicators"]["quote"][0]["close"]) if c}
    rates = {}
    with open(f"{folder}/rates.csv", newline="") as f:
        for x in csv.DictReader(f):
            if x["rate"]:
                rates.setdefault(x["country_code"], []).append((x["date"], float(x["rate"]) / 100))
    return prices, {k: sorted(v) for k, v in rates.items()}


def rate_at(series, month):
    """The rate in force at the end of the previous month."""
    i = bisect.bisect_left(series, (month,))
    return series[max(i - 1, 0)][1]


def run(prices, rates, size=1.0, always=False, start="2001-10-01"):
    """always=True: hold everything all the time, for comparison."""
    share = shares(list(prices))
    days = sorted(set().union(*prices.values()))
    value = {n.split("_")[1]: 1.0 for n in prices}
    hist = {n: [] for n in prices}
    cash, pos, blocked, pending, last = 1.0, {}, [], None, None      # pos: name -> [units, entry]
    curve, trades = [], []
    for day in days:
        today = [n for n in prices if day in prices[n]]
        for n in today:
            hist[n].append(prices[n][day])
        if day < start:
            continue

        def sell(n):
            nonlocal cash
            units, entry = pos.pop(n)
            cash += units * (hist[n][-1] - entry) - units * hist[n][-1] * SPREAD
            trades.append(hist[n][-1] / entry - 1)

        gap = (date.fromisoformat(day) - date.fromisoformat(last)).days if last else 0
        last = day
        for n in list(pos):
            _, code, dividend = MARKETS[n]
            yearly = MARKUP - dividend + (rate_at(rates[code], day[:7]) if code else 0)
            cash -= pos[n][0] * hist[n][-1] * yearly * gap / 365
        if pending:                                 # yesterday's decision, at today's price
            for n in pending.close + pending.resize:
                sell(n)
            for o in pending.open:
                n = o.instrument
                pos[n] = [o.units, hist[n][-1]]
                cash -= o.units * hist[n][-1] * SPREAD
        for n in list(pos):
            if hist[n][-1] <= pos[n][1] * (1 - STOP):
                sell(n)
                blocked = blocked + [n]
        equity = cash + sum(u * (hist[n][-1] - e) for n, (u, e) in pos.items())
        curve.append((day, equity))
        window = {n: hist[n][-MIN_CLOSES:] for n in today}
        if always:                                  # same sizes, but the trend always counts as up
            window = {n: [c * (0.01 if i < MIN_CLOSES - 253 else 1) for i, c in enumerate(w)]
                      if len(w) == MIN_CLOSES else w for n, w in window.items()}
            blocked = []
        pending = make_plan(window, {n: v[0] for n, v in pos.items()}, blocked, equity, value, share, size)
        blocked = pending.blocked
    return curve, trades


def stats(curve):
    v = [e for _, e in curve]
    years = (date.fromisoformat(curve[-1][0]) - date.fromisoformat(curve[0][0])).days / 365.25
    rets = [b / a - 1 for a, b in zip(v, v[1:])]
    mean = sum(rets) / len(rets)
    sd = math.sqrt(sum((r - mean) ** 2 for r in rets) / len(rets))
    peak = drop = 0.0
    for e in v:
        peak = max(peak, e)
        drop = max(drop, 1 - e / peak)
    return (v[-1] / v[0]) ** (1 / years) - 1, drop, mean / sd * math.sqrt(len(rets) / years) if sd else 0


def main():
    if sys.argv[1] == "download":
        return download(sys.argv[2])
    prices, rates = load(sys.argv[1], DEFAULT_INSTRUMENTS)
    periods = (("2001", "2099"), ("2001", "2008"), ("2008", "2013"), ("2013", "2020"), ("2020", "2099"))
    print(f"{'':<26}" + "".join(f"{a + '-' + ('now' if b == '2099' else str(int(b) - 1)):>22}" for a, b in periods))
    print(f"{'':<26}" + f"{'/year  drop Sharpe':>22}" * len(periods))
    metals = [n for n in prices if n.startswith("XA")]
    for label, names, kw in (
            ("AGENT", list(prices), {}), ("agent, FX_SIZE=2", list(prices), {"size": 2}),
            ("always holding", list(prices), {"always": True}),
            ("only gold", metals, {}), ("only stock indices", [n for n in prices if n not in metals], {}),
            *((f"only {n}", [n], {}) for n in prices if n not in metals)):
        curve, trades = run({n: prices[n] for n in names}, rates, **kw)
        cells = ""
        for a, b in periods:
            y, d, s = stats([c for c in curve if a <= c[0] < b])
            cells += f"{y:>10.1%}{d:>6.0%}{s:>6.2f}"
        print(f"{label:<26}{cells}")
        if label == "AGENT":
            by_year = {}
            for d, e in curve:
                by_year[d[:4]] = e
            ends = [(y, by_year[y]) for y in sorted(by_year)]
            yearly = {y: e / p - 1 for (_, p), (y, e) in zip(ends, ends[1:])}
            summary = (f"\nAgent: {len(trades)} sales, $10,000 -> ${10_000 * curve[-1][1]:,.0f}\n"
                       + "  ".join(f"{y}: {x:+.1%}" for y, x in yearly.items()))
    print(summary)


if __name__ == "__main__":
    main()
