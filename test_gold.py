"""python -m pytest test_gold.py   (needs: pip install pytest)"""
import asyncio
import json
import random

from gold import CANDLE, ROBOTS, GoldTest, Robot
from martingale_backtest import run

T0 = 1_800_000_000 // CANDLE * CANDLE


def candles(n, seed=1, drift=0.0):
    g, p, out = random.Random(seed), 4000.0, []
    for i in range(n):
        walk = [p]
        for _ in range(6):
            walk.append(walk[-1] * (1 + g.gauss(drift, 0.0004)))
        p = walk[-1]
        out.append((T0 + i * CANDLE, walk[0], max(walk), min(walk), p))
    return out


class DB:
    def __init__(self):
        self.d = {}

    def get_json(self, k, default=None):
        return json.loads(self.d[k]) if k in self.d else default

    def set_json(self, k, v):
        self.d[k] = json.dumps(v)


class Live(GoldTest):
    """Serves the candles as Binance does, including the one that is still open."""

    def __init__(self, bars, db):
        self.bars, self.sent = bars, []

        async def notify(text):
            self.sent.append(text)
        super().__init__(None, db, notify)

    async def get(self, path, **a):
        seen = [b for b in self.bars if b[0] <= self.now]
        if path == "ticker/price":
            return {"price": str(seen[-1][4])}
        rows = [b for b in seen if b[0] * 1000 >= a["startTime"]][:a["limit"]] if "startTime" in a else seen[-a["limit"]:]
        return [[b[0] * 1000, *map(str, b[1:])] for b in rows]

    def at(self, now):
        self.now = now
        asyncio.run(self.step(now))


def test_live_gives_the_same_result_as_the_backtest_even_with_restarts_and_gaps():
    bars, db = candles(3000), DB()
    start = 20
    live = Live(bars, db)
    live.at(bars[start][0] + 10)
    i = start
    for jump in [1, 1, 5, 40, 1200, 3, 700, 1, 900]:            # polls, some after a long time off; 1200 needs two requests
        i += jump
        live = Live(bars, db)                                   # a restart: everything comes from the database
        live.at(bars[i][0] + 10)
        live.at(bars[i][0] + 30)                                # nothing new: must change nothing
    for k, (_, rules) in ROBOTS.items():
        r, x = live.robots[k], run(bars, rules, start, i)
        if r.units:
            r._close(bars[i - 1][4], 0, [])
        assert (r.trades, r.wins, r.blown) == (x["baskets"], round(x["win"] * x["baskets"]), x["blown"])
        assert abs(r.balance - x["end"]) < 1e-9
    json.dumps(live.data())


def test_blow_up_is_told_once_and_the_robot_stays_dead():
    bars, db = candles(600, drift=0.0002), DB()
    live = Live(bars, db)
    live.at(bars[20][0] + 10)
    for i in (300, 500, 599):
        live.at(bars[i][0] + 10)
    assert live.robots["classic"].blown
    assert sum("Classic blew up" in m for m in live.sent) == 1
    assert "BLOWN UP" in live.report()


def test_value_is_the_balance_when_nothing_is_open():
    bars, r, seen = candles(500), Robot(), 0
    for i in range(20, 500):
        r.candle(bars[i], 1, ROBOTS["capped"][1])
        if not r.units:
            seen += 1
            assert r.value(bars[i][4]) == r.balance > 0.5
    assert seen


def test_reset_needs_yes():
    bars, db = candles(100), DB()
    live = Live(bars, db)
    live.at(bars[20][0] + 10)
    live.at(bars[90][0] + 10)
    assert "send: /goldreset YES" in live.command("/goldreset") and live.s["last"]
    live.command("/goldreset", ["YES"])
    assert not live.s["last"] and live.robots["classic"].balance == 1 and live.data() == {"ready": False}
