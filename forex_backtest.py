"""
Backtest of the forex.py rules on Federal Reserve daily rates (28 pairs, from 1999).

  curl -o fx.csv https://raw.githubusercontent.com/datasets/exchange-rates/main/data/daily.csv
  python forex_backtest.py fx.csv

Included: spread on every entry and exit, and a yearly broker markup on open trades.
Not included: interest differences between currencies (can help or hurt), stops hit
inside the day (only daily prices exist here), and gold/silver (not in this data).
"""
import csv
import math
import sys
from collections import defaultdict

from forex import FX_PAIRS, MIN_CLOSES, Limits, Position, make_plan

COUNTRY = {"Euro": "EUR", "United Kingdom": "GBP", "Australia": "AUD", "New Zealand": "NZD",
           "Canada": "CAD", "Switzerland": "CHF", "Japan": "JPY"}
SPREAD_SIDE = 0.0001      # half spread + slippage, share of trade size, each way
CARRY_YEAR = 0.01         # broker financing markup, share of trade size


def load(path):
    days = defaultdict(lambda: {"USD": 1.0})
    with open(path, newline="") as f:
        for r in csv.DictReader(f):
            if r["Country"] in COUNTRY and r["Exchange rate"]:
                days[r["Date"]][COUNTRY[r["Country"]]] = float(r["Exchange rate"])
    return [(d, v) for d, v in sorted(days.items()) if len(v) == 8]


def run(days, limits=None, cost=1.0):
    limits = limits or Limits()
    hist = {p: [] for p in FX_PAIRS}
    cash, pos, blocked = 10_000.0, {}, {}       # pos: name -> [Position, units, entry]
    curve, trades = [], []
    for date, usd in days:
        for p in FX_PAIRS:
            b, q = p.split("_")
            hist[p].append(usd[q] / usd[b])
        value = {c: 1 / v for c, v in usd.items()}

        def size(n):
            return pos[n][1] * hist[n][-1] * value[n.split("_")[1]]

        def close(n):
            nonlocal cash
            p, units, entry = pos[n]
            pl = p.side * units * (hist[n][-1] - entry) * value[n.split("_")[1]]
            cash += pl - size(n) * SPREAD_SIDE * cost
            trades.append(pl)
            del pos[n]

        for n in list(pos):
            cash -= size(n) * CARRY_YEAR / 252 * cost
            p = pos[n][0]
            if (hist[n][-1] - p.stop) * p.side <= 0:
                blocked[n] = p.side
                close(n)
        equity = cash + sum(p.side * u * (hist[n][-1] - e) * value[n.split("_")[1]]
                            for n, (p, u, e) in pos.items())
        curve.append((date, equity))
        if len(hist["EUR_USD"]) < MIN_CLOSES:
            continue
        recent = {n: h[-MIN_CLOSES:] for n, h in hist.items()}
        plan = make_plan(recent, {n: v[0] for n, v in pos.items()}, blocked, equity, value, limits)
        blocked = plan.blocked
        for n in plan.close:
            close(n)
        for n, stop in plan.stops.items():
            pos[n][0].stop = stop
        for o in plan.open:
            pos[o.instrument] = [Position(o.side, o.stop), o.units, hist[o.instrument][-1]]
            cash -= size(o.instrument) * SPREAD_SIDE * cost
    return curve, trades


def stats(curve):
    v = [e for _, e in curve]
    rets = [b / a - 1 for a, b in zip(v, v[1:])]
    mean = sum(rets) / len(rets)
    sd = math.sqrt(sum((r - mean) ** 2 for r in rets) / len(rets))
    peak, dd = v[0], 0.0
    for e in v:
        peak = max(peak, e)
        dd = max(dd, 1 - e / peak)
    return ((v[-1] / v[0]) ** (252 / len(rets)) - 1, dd, mean / sd * math.sqrt(252) if sd else 0)


def main():
    days = load(sys.argv[1])
    for label, cost in (("with costs", 1.0), ("WITHOUT costs", 0.0)):
        curve, trades = run(days, cost=cost)
        print(f"\n{label}: {len(trades)} trades, {sum(t > 0 for t in trades) / len(trades):.0%} winners, "
              f"$10,000 -> ${curve[-1][1]:,.0f}")
        print(f"{'period':<12}{'per year':>10}{'worst drop':>12}{'Sharpe':>8}")
        for a, b in (("1999", "2099"), ("1999", "2009"), ("2009", "2019"), ("2019", "2099")):
            part = [c for c in curve if a <= c[0] < b]
            y, dd, sh = stats(part)
            print(f"{part[0][0][:4]}-{part[-1][0][:4]:<7}{y:>10.1%}{dd:>12.1%}{sh:>8.2f}")


if __name__ == "__main__":
    main()
