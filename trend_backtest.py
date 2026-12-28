"""
Backtest of the gold trend rule of the signal bot, as GoldTrend.mq5 would trade it on a broker account.

  python trend_backtest.py download prices     # once: gold futures (Yahoo) and US interest rates (BIS)
  python trend_backtest.py prices

Rule: own gold while the last daily close is above the close 60 trading days earlier, otherwise own nothing.
The decision uses one day's close and is carried out at the next day's OPEN. Emergency stop STOP below the entry;
after a stop it waits until the trend has turned down and up again. Never sells short, never adds to a position.
Costs: SPREAD on each round trip, and the US interest rate + MARKUP a year for every night a position is open.
"""
import bisect
import csv
import json
import os
import sys
import urllib.request
from datetime import date, datetime, timezone

SPREAD, MARKUP, STOP, DAYS = 0.0003, 0.025, 0.10, 60
RATES = "https://raw.githubusercontent.com/datasets/central-bank-policy-rates/main/data/monthly.csv"


def download(folder):
    os.makedirs(folder, exist_ok=True)
    yahoo = ("https://query1.finance.yahoo.com/v8/finance/chart/GC=F?period1=946684800"
             f"&period2={int(datetime.now().timestamp())}&interval=1d")
    for url, name in ((yahoo, "gold.json"), (RATES, "rates.csv")):
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=60) as r, open(f"{folder}/{name}", "wb") as f:
            f.write(r.read())


def load(folder):
    with open(f"{folder}/gold.json") as f:
        r = json.load(f)["chart"]["result"][0]
    q, off = r["indicators"]["quote"][0], r["meta"]["gmtoffset"]
    bars = [(datetime.fromtimestamp(t + off, timezone.utc).date(), o, lo, c)
            for t, o, lo, c in zip(r["timestamp"], q["open"], q["low"], q["close"]) if o and lo and c]
    with open(f"{folder}/rates.csv", newline="") as f:
        rates = sorted((x["date"], float(x["rate"]) / 100) for x in csv.DictReader(f)
                       if x["country_code"] == "US" and x["rate"])
    return bars, rates


def run(bars, rates, size=1.0, days=DAYS, stop=STOP, always=False, start="2001-01-01"):
    """size: position / account value when it buys. Returns [(date, account)] and the result of every trade."""
    cash, units, entry, wait, want = 1.0, 0.0, 0.0, False, False
    curve, trades, before = [], [], 0.0
    for i in range(days + 1, len(bars)):
        day, o, lo, c = bars[i]
        if day.isoformat() < start:
            continue

        def close(price):
            nonlocal cash, units
            cash += units * (price - entry)
            trades.append(cash / before - 1)
            units = 0.0

        if units:
            rate = rates[max(bisect.bisect_left(rates, (day.isoformat()[:7],)) - 1, 0)][1]
            cash -= units * bars[i - 1][3] * (rate + MARKUP) * (day - bars[i - 1][0]).days / 365
        up = always or bars[i - 1][3] > bars[i - 1 - days][3]
        if not up:
            wait = False
        if units and not up:
            close(o)
        elif not units and up and not wait and cash > 0:
            before, entry, units = cash, o, size * cash / o
            cash -= size * cash * SPREAD
        if units and stop and lo <= entry * (1 - stop):
            close(min(o, entry * (1 - stop)))
            wait = True
        curve.append((day, max(0.0, cash + units * (c - entry))))
    return curve, trades


def stats(curve):
    years = (curve[-1][0] - curve[0][0]).days / 365.25
    peak = drop = 0.0
    for _, v in curve:
        peak = max(peak, v)
        drop = max(drop, 1 - v / peak)
    return (curve[-1][1] / curve[0][1]) ** (1 / years) - 1 if curve[-1][1] > 0 else -1, drop


def main():
    if sys.argv[1] == "download":
        return download(sys.argv[2])
    bars, rates = load(sys.argv[1])
    periods = [(2001, 2099), (2001, 2006), (2006, 2011), (2011, 2016), (2016, 2021), (2021, 2099)]
    print(f"{bars[0][0]} to {bars[-1][0]}; each cell: result per year, worst drop")
    print(f"{'':<24}{'trades':>7}{'won':>6}" + "".join(f"{str(a) + '-' + ('now' if b == 2099 else str(b - 1)[2:]):>14}" for a, b in periods))
    tests = [("TREND RULE, size 1", {}), ("size 0.5", {"size": .5}), ("size 2", {"size": 2}), ("size 3", {"size": 3}), ("no stop", {"stop": 0})]
    tests += [(f"{d} days instead of 60", {"days": d}) for d in (20, 40, 90, 120, 250)]
    tests += [("always holding, CFD", {"always": True, "stop": 0})]
    for name, kw in tests:
        curve, trades = run(bars, rates, **kw)
        cells = ""
        for a, b in periods:
            y, d = stats([x for x in curve if a <= x[0].year < b])
            cells += f"{y:>8.1%}{d:>6.0%}"
        print(f"{name:<24}{len(trades):>7}{sum(t > 0 for t in trades) / max(len(trades), 1):>6.0%}{cells}")
        if name.startswith("TREND"):
            ends = {}
            for d, v in curve:
                ends[d.year] = v
            y = sorted(ends)
            extra = "By year: " + "  ".join(f"{b}: {ends[b] / (ends[a] if a else 1) - 1:+.0%}" for a, b in zip([None, *y], y))
            extra += f"\n$10,000 became ${10_000 * curve[-1][1]:,.0f}; average trade {sum(trades) / len(trades):+.2%}; worst {min(trades):+.1%}, best {max(trades):+.1%}"
    spot = [(d, c) for d, _, _, c in bars if d.year >= 2001]
    print(f"{'owning a gold bar':<37}" + "".join("{:>8.1%}{:>6.0%}".format(*stats([x for x in spot if a <= x[0].year < b])) for a, b in periods))
    print(extra)


if __name__ == "__main__":
    main()
