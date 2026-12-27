"""
Runs the code of meme.py on past Binance prices.

  python meme_backtest.py download prices_meme [days]    # default 60 days of minutes, 2 years of hours
  python meme_backtest.py prices_meme

Costs: Binance fee, slippage as in meme.py, and half of each coin's spread on every trade.
Only coins still listed today are included, which makes the result look better than it was.
"""
import asyncio
import json
import os
import sys
import time

from meme import API, COINS, HIGH, LOOK, START, Account, fast, slow

SPREAD = 0.0018             # average gap between buy and sell price, seen on 27 Dec 2026


async def download(folder, days):
    from aiohttp import ClientSession, ClientTimeout
    os.makedirs(folder, exist_ok=True)
    gate = asyncio.Semaphore(8)
    now = int(time.time()) // 3600 * 3600 * 1000

    async with ClientSession(timeout=ClientTimeout(total=60), trust_env=True) as http:
        async def part(coin, interval, ms, start):
            async with gate:
                p = {"symbol": coin + "USDT", "interval": interval, "startTime": start, "endTime": start + ms * 1000 - 1,
                     "limit": 1000}
                async with http.get(API + "/klines", params=p) as r:
                    r.raise_for_status()
                    return [(k[0] // 1000, float(k[4])) for k in await r.json() if k[6] < now]

        async def coin(c):
            for interval, ms, span in (("1m", 60_000, days * 86_400_000), ("1h", 3_600_000, 730 * 86_400_000)):
                if os.path.exists(f"{folder}/{c}_{interval}.json"):      # finish an interrupted download
                    continue
                got = await asyncio.gather(*(part(c, interval, ms, s) for s in range(now - span, now, ms * 1000)))
                with open(f"{folder}/{c}_{interval}.json", "w") as f:
                    json.dump(sorted({t: p for g in got for t, p in g}.items()), f)
        for c in COINS:
            await coin(c)


def load(folder, interval):
    out = {}
    for c in COINS:
        with open(f"{folder}/{c}_{interval}.json") as f:
            out[c] = dict(json.load(f))
    return out


def quote(p):
    return p * (1 - SPREAD / 2), p * (1 + SPREAD / 2)


def day(t):
    return time.strftime("%Y-%m-%d", time.gmtime(t))


def show(name, acc, curve, days):
    d, total = acc.d, acc.value() - START
    peak = drop = 0
    for v in curve:
        peak = max(peak, v)
        drop = max(drop, peak - v)
    n = d["wins"] + d["losses"]
    print(f"{name:<32}{total:>+9,.0f} $ {total / days:>+8.2f} $/day  {n:>5} sales {d['wins'] / max(n, 1):>4.0%} won  "
          f"open {acc.open_profit():>+7,.0f}  worst drop {drop:>6,.0f}  fees {d['costs']:>6,.0f}")


def test_fast(px, start, end, label):
    acc, curve = Account(), []
    for t in range(start, end, 60):
        quotes = {c: quote(p[t]) for c, p in px.items() if t in p}
        fast(acc, quotes, {c: px[c][t - LOOK * 60] * (1 - SPREAD / 2) for c in quotes if t - LOOK * 60 in px[c]}, t)
        acc.mark({c: q[0] for c, q in quotes.items()})
        if t % 3600 == 0:
            curve.append(acc.value())
    show(f"FAST {label}", acc, curve, (end - start) / 86400)


def test_slow(px, start, end, label):
    acc, curve = Account(), []
    series = {c: sorted(p.items()) for c, p in px.items()}
    at = {c: {t: i for i, (t, _) in enumerate(s)} for c, s in series.items()}
    for t in range(start, end, 3600):
        hours = {c: [p for _, p in series[c][max(at[c][t] - HIGH, 0):at[c][t] + 1]] for c in px if t in at[c]}
        quotes = {c: quote(h[-1]) for c, h in hours.items()}
        slow(acc, quotes, hours, t)
        acc.mark({c: q[0] for c, q in quotes.items()})
        curve.append(acc.value())
    show(f"SLOW {label}", acc, curve, (end - start) / 86400)


def main():
    if sys.argv[1] == "download":
        return asyncio.run(download(sys.argv[2], int(sys.argv[3]) if len(sys.argv) > 3 else 60))
    m, h = load(sys.argv[1], "1m"), load(sys.argv[1], "1h")
    first, last = min(min(p) for p in m.values() if p), max(max(p) for p in m.values() if p)
    step = 30 * 86400
    for s in range(first + 3600, last - step // 2, step):
        test_fast(m, s, min(s + step, last), f"{day(s)} - {day(min(s + step, last))}")
    end = max(max(p) for p in h.values())
    for a, b in ((730 - 15, 365), (365, 0), (60, 0)):
        test_slow(h, end - a * 86400, end - b * 86400, f"{day(end - a * 86400)} - {day(end - b * 86400)}")


if __name__ == "__main__":
    main()
