"""
Backtest of the gold martingale in GoldMartingale.mq5. Research only: bot.py does not use it.

  python martingale_backtest.py download gold5m.csv    # once: PAXG/USDT 5-minute candles from Binance, 2025 to now
  python martingale_backtest.py gold5m.csv

Rules: with nothing open, bet against the last hour's move. Each time the price goes STEP further against the
basket, add a position MULTIPLIER times bigger. Close everything at TARGET beyond the average price.
CLASSIC has no stop. CAPPED adds fewer positions and closes the basket after losing BASKET_STOP of the account.

The test is deliberately not generous: inside a candle the bad side comes first, and a candle that adds a position
cannot also take the profit. PAXG is a gold token that also trades at weekends; a broker's gold (XAUUSD) differs a bit.
A stop is filled at its price or the candle's open; real slippage can be worse.

Do NOT test on PAXG before 2025. It was thinly traded and its price jumped back and forth (each 5-minute move undid
about 20% of the one before), which real gold does not do. A martingale "earns" from every such jump: CAPPED turned
$10,000 into $187 million. On random prices and on gold futures (GC=F) the same rules lose.
"""
import bisect
import csv
import json
import random
import sys
import time
import urllib.request
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone

SPREAD = 0.0002           # full spread, paid once per position
INTEREST = 0.06 / 288 / 365   # per candle, on long positions
LEVERAGE = 100
STOP_OUT = 0.5            # broker closes everything when equity is below half of the margin


@dataclass
class Rules:
    start: float = 0.4        # first position / account value ($10,000: 1 ounce at $4,000 = 0.01 lot)
    multiplier: float = 2.0
    step: float = 0.003
    target: float = 0.002
    levels: int = 8
    basket_stop: float = 0.0  # share of the account; 0 = none


CLASSIC = Rules()
CAPPED = Rules(multiplier=1.5, levels=5, basket_stop=0.03)
SINGLE = Rules(levels=1, basket_stop=0.03)


def fetch(start):
    """Up to 1,000 closed candles from this time (seconds)."""
    url = ("https://data-api.binance.vision/api/v3/klines?symbol=PAXGUSDT&interval=5m&limit=1000"
           f"&startTime={start * 1000}&endTime={(start + 300_000) * 1000 - 1}")
    for attempt in range(5):
        try:
            with urllib.request.urlopen(url, timeout=30) as r:
                return [[k[0] // 1000, *k[1:5]] for k in json.load(r) if k[6] < time.time() * 1000]
        except OSError:
            if attempt == 4:
                raise
            time.sleep(2 ** attempt)


def download(path):
    with ThreadPoolExecutor(6) as pool:
        parts = list(pool.map(fetch, range(1735689600, int(time.time()), 300_000)))    # 1 January 2025
    rows = [r for part in parts for r in part]
    with open(path, "w", newline="") as f:
        csv.writer(f).writerows(rows)
    print("saved", len(rows), "candles")


def load(path):
    with open(path, newline="") as f:
        return [(int(t), float(o), float(h), float(lo), float(c)) for t, o, h, lo, c in csv.reader(f)]


def run(bars, rules, first=0, last=None, luck=None):
    """Account starts at 1.0. luck: a random.Random that picks the direction instead of the rule."""
    last = len(bars) if last is None else last
    balance, peak, drop = 1.0, 1.0, 0.0
    side = units = cost = size = adds = 0      # cost = sum of units * entry price
    next_add = 0.0
    results, blown = [], None

    def close(price):
        nonlocal balance, units
        profit = side * (units * price - cost)
        balance += profit
        results.append((profit + paid, adds))
        units = 0

    paid = 0.0
    for i in range(max(first, 13), last):
        t, o, h, lo, c = bars[i]
        if not units:
            side = luck.choice((1, -1)) if luck else 1 if bars[i - 1][4] < bars[i - 13][4] else -1
            size = balance * rules.start / o
            units, cost, adds, next_add = size, size * o, 1, o * (1 - side * rules.step)
            paid = -size * o * SPREAD
            balance += paid
        worst, best = (lo, h) if side > 0 else (h, lo)
        added = refused = False
        while True:                            # walk to the worst price, one event at a time
            average = cost / units
            can_add = not refused and adds < rules.levels and side * (next_add - worst) >= 0
            point = next_add if can_add else worst
            if rules.basket_stop:              # price where the basket has lost its limit
                begin = balance - paid
                stop = average - side * (rules.basket_stop * begin + paid) / units
                if side * (stop - point) >= 0:
                    # a candle that opens beyond the stop is filled at its open
                    close(o if side * (stop - o) > 0 else stop)
                    break
            equity = balance + side * (units * point - cost)
            if equity < STOP_OUT * units * point / LEVERAGE:
                close(point)
                blown = t
                break
            if not can_add:
                break
            price = o if side * (next_add - o) > 0 else next_add
            size *= rules.multiplier
            if (units + size) * price / LEVERAGE > equity:      # not enough margin: the order is refused
                size /= rules.multiplier
                refused = True
                continue
            units += size
            cost += size * price
            fee = -size * price * SPREAD
            paid += fee
            balance += fee
            adds += 1
            next_add = price * (1 - side * rules.step)
            added = True
        if blown:
            drop = max(drop, 1 - max(balance, 0) / peak)
            break
        if units:
            drop = max(drop, 1 - (balance + side * (units * worst - cost)) / peak)
            goal = cost / units * (1 + side * rules.target)
            if not added and side * (best - goal) >= 0:
                close(goal)
            elif side > 0:
                fee = -units * c * INTEREST
                paid += fee
                balance += fee
        else:
            drop = max(drop, 1 - balance / peak)
        peak = max(peak, balance)
    if units:
        close(bars[last - 1][4])
    wins = sum(p > 0 for p, _ in results)
    return {"end": max(balance, 0), "drop": min(drop, 1), "baskets": len(results), "win": wins / max(len(results), 1),
            "blown": blown, "results": results}


def day(t):
    return datetime.fromtimestamp(t, timezone.utc).date().isoformat()


def job(args):
    rules, first, last, lucky = args
    x = run(BARS, rules, first, last, random.Random(first) if lucky else None)
    return x["end"], x["drop"], x["baskets"], x["win"], x["blown"]


def setup(path):
    global BARS
    BARS = load(path)


def main():
    if sys.argv[1] == "download":
        return download(sys.argv[2])
    bars = load(sys.argv[1])
    print(f"{day(bars[0][0])} to {day(bars[-1][0])}, {len(bars):,} candles, "
          f"gold {bars[0][1]:,.0f} -> {bars[-1][4]:,.0f}")
    rules = (("CLASSIC", CLASSIC), ("classic, 1/4 size", Rules(start=0.1)), ("CAPPED", CAPPED), ("no adding", SINGLE))
    length = 90 * 86400
    times = [b[0] for b in bars]
    windows = [(bisect.bisect_left(times, t), bisect.bisect_left(times, t + length))
               for t in range(times[0], times[-1] - length, 7 * 86400)]
    names = [(name + (" LUCK" if lucky else ""), r, lucky) for name, r in rules for lucky in (False, True)]
    with ProcessPoolExecutor(initializer=setup, initargs=(sys.argv[1],)) as pool:
        whole = pool.map(job, [(r, 0, None, False) for _, r in rules])
        short = list(pool.map(job, [(r, a, b, lucky) for _, r, lucky in names for a, b in windows], chunksize=4))
        whole = list(whole)
    print("\nOne account of $10,000 from the first day")
    print(f"{'':<26}{'baskets':>8}{'won':>8}{'ends at':>10}{'worst drop':>12}  blown up")
    for (name, _), (end, drop, n, win, blown) in zip(rules, whole):
        print(f"{name:<26}{n:>8,}{win:>8.1%}{10_000 * end:>10,.0f}{drop:>12.0%}  {day(blown) if blown else 'no'}")
    print(f"\nA new $10,000 account every week, each run for 90 days ({len(windows)} accounts, overlapping)")
    print(f"{'':<26}{'blown up':>10}{'in profit':>11}{'middle':>10}{'average':>10}{'won':>8}")
    for k, (name, _, _) in enumerate(names):
        xs = short[k * len(windows):(k + 1) * len(windows)]
        ends = sorted(10_000 * x[0] for x in xs)
        print(f"{name:<26}{sum(bool(x[4]) for x in xs) / len(xs):>10.0%}{sum(e > 10_000 for e in ends) / len(xs):>11.0%}"
              f"{ends[len(ends) // 2]:>10,.0f}{sum(ends) / len(ends):>10,.0f}"
              f"{sum(x[2] * x[3] for x in xs) / sum(x[2] for x in xs):>8.1%}")


if __name__ == "__main__":
    main()
