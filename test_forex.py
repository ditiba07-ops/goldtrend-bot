"""python -m pytest test_forex.py   (needs: pip install pytest aiohttp Pillow)"""
import asyncio
from collections import Counter
from datetime import datetime, timedelta, timezone

import pytest
from aiohttp import ClientSession, web

import forex
from forex import Agent, Limits, Oanda, Position, bets, fmt_units, make_plan

NOW = datetime(2026, 12, 23, 1, 0, tzinfo=timezone.utc)      # Tuesday 20:00 New York
VALUE = {"USD": 1.0, "JPY": 0.0064, "CHF": 1.2, "CAD": 0.7, "NZD": 0.6, "AUD": 0.65, "GBP": 1.3}


def trend(up=True, start=1.0, n=270):
    out = [start]
    for i in range(n - 1):
        out.append(out[-1] * (1 + (0.001 if up else -0.001) + (0.003 if i % 2 else -0.003)))
    return out


def test_risk_side_and_stop():
    for up, side in ((True, 1), (False, -1)):
        c = {"EUR_USD": trend(up)}
        o, = make_plan(c, {}, {}, 10_000, VALUE, Limits()).open
        assert o.side == side and (c["EUR_USD"][-1] - o.stop) * side > 0
        assert o.units * abs(c["EUR_USD"][-1] - o.stop) == pytest.approx(50)


def test_limits_hold_with_every_pair_trending():
    closes = {n: trend(i % 2 == 0) for i, n in enumerate(forex.FX_PAIRS)}
    lim = Limits(max_trades=9, max_per_currency=2)
    plan = make_plan(closes, {}, {}, 10_000, {**VALUE, "EUR": 1.1}, lim)
    used = Counter(b for o in plan.open for b in bets(o.instrument, o.side))
    assert 2 < len(plan.open) <= 9 and max(used.values()) <= 2


def test_stop_only_tightens_and_flip_closes():
    c = {"EUR_USD": trend()}
    assert "EUR_USD" in make_plan(c, {"EUR_USD": Position(1, 0.5)}, {}, 1e4, VALUE, Limits()).stops
    tight = Position(1, c["EUR_USD"][-1] * 0.9999)
    assert not make_plan(c, {"EUR_USD": tight}, {}, 1e4, VALUE, Limits()).stops
    p = make_plan(c, {"EUR_USD": Position(-1, 9)}, {}, 1e4, VALUE, Limits())
    assert p.close == ["EUR_USD"] and not p.open


def test_stopped_out_pair_waits_for_reset():
    p = make_plan({"EUR_USD": trend()}, {}, {"EUR_USD": 1}, 1e4, VALUE, Limits())
    assert not p.open and p.blocked == {"EUR_USD": 1}
    p = make_plan({"EUR_USD": trend(False)}, {}, {"EUR_USD": 1}, 1e4, VALUE, Limits())
    assert p.open[0].side == -1 and not p.blocked


def test_units_round_down():
    assert fmt_units(1234.99, 0) == "1234" and fmt_units(0.29, 2) == "0.29"


def test_settings(monkeypatch):
    monkeypatch.delenv("OANDA_TOKEN", raising=False)
    assert Agent.from_env(None, None, None) is None
    monkeypatch.setenv("OANDA_TOKEN", "t")
    monkeypatch.setenv("OANDA_ACCOUNT", "a")
    assert Agent.from_env(None, None, None).limits.risk == 0.005
    monkeypatch.setenv("FX_RISK_PERCENT", "50")
    with pytest.raises(ValueError):
        Agent.from_env(None, None, None)
    assert "practice" in Oanda.BASE


class DB(dict):
    def get_json(self, k, default=None):
        return self.get(k, default)

    set_json = dict.__setitem__


class FakeOanda:
    def __init__(self):
        self.nav, self.trades, self.orders = 10_000.0, [], []
        self.closes = {"EUR_USD": trend(), "USD_JPY": trend(False, 150), "XAU_USD": trend(True, 300)}
        self.day, self.tradeable, self.fail_close, self.lose_reply = NOW - timedelta(hours=27), True, False, False

    def app(self):
        app = web.Application()
        a = "/accounts/A1"
        app.add_routes([web.get(a + "/summary", self.summary), web.get(a + "/instruments", self.specs),
                        web.get("/instruments/{n}/candles", self.candles), web.get(a + "/pricing", self.pricing),
                        web.get(a + "/openTrades", self.open_trades), web.post(a + "/orders", self.order),
                        web.put(a + "/trades/{id}/close", self.close), web.put(a + "/trades/{id}/orders", self.stop)])
        return app

    async def summary(self, r):
        assert r.headers["Authorization"] == "Bearer tok"
        return web.json_response({"account": {"NAV": str(self.nav), "currency": "USD"}})

    async def specs(self, r):
        return web.json_response({"instruments": [
            {"name": n, "displayPrecision": 3 if "JPY" in n or "XAU" in n else 5, "tradeUnitsPrecision": 0,
             "minimumTradeSize": "1"} for n in self.closes]})

    async def candles(self, r):
        c = self.closes[r.match_info["n"]]
        rows = [{"complete": True, "mid": {"c": str(x)}, "time":
                 (self.day - timedelta(days=len(c) - 1 - i)).strftime("%Y-%m-%dT%H:%M:%S.000000000Z")}
                for i, x in enumerate(c)]
        return web.json_response({"candles": rows + [{"complete": False, "time": "x", "mid": {"c": "9"}}]})

    async def pricing(self, r):
        return web.json_response({
            "prices": [{"instrument": n, "tradeable": self.tradeable, "bids": [{"price": str(self.closes[n][-1] * .9999)}],
                        "asks": [{"price": str(self.closes[n][-1] * 1.0001)}]} for n in r.query["instruments"].split(",")],
            "homeConversions": [{"currency": c, "positionValue": str(v)} for c, v in VALUE.items()]})

    async def open_trades(self, r):
        return web.json_response({"trades": self.trades})

    async def order(self, r):
        o = (await r.json())["order"]
        self.orders.append(o)
        self.trades.append({"id": str(len(self.orders)), "instrument": o["instrument"], "currentUnits": o["units"],
                            "unrealizedPL": "0", "stopLossOrder": {"price": o["stopLossOnFill"]["price"]},
                            "clientExtensions": o["tradeClientExtensions"]})
        if self.lose_reply:
            r.transport.close()
        return web.json_response({"orderFillTransaction": {"price": "1", "pl": "0"}}, status=201)

    async def close(self, r):
        if self.fail_close:
            return web.json_response({"orderCancelTransaction": {"reason": "MARKET_HALTED"}})
        self.trades = [t for t in self.trades if t["id"] != r.match_info["id"]]
        return web.json_response({"orderFillTransaction": {"price": "1", "pl": "5"}})

    async def stop(self, r):
        t, = [t for t in self.trades if t["id"] == r.match_info["id"]]
        t["stopLossOrder"] = {"price": (await r.json())["stopLoss"]["price"]}
        return web.json_response({})


def scenario(fn):
    def test(monkeypatch):
        async def go():
            fake, notes = FakeOanda(), []
            runner = web.AppRunner(fake.app())
            await runner.setup()
            site = web.TCPSite(runner, "127.0.0.1", 0)
            await site.start()
            monkeypatch.setattr(Oanda, "BASE", f"http://127.0.0.1:{runner.addresses[0][1]}")

            async def notify(text):
                notes.append(text)
            async with ClientSession() as http:
                await fn(fake, Agent(Oanda(http, "tok", "A1"), DB(), notify), notes)
            await runner.cleanup()
        asyncio.run(go())
    test.__name__ = fn.__name__      # pytest shows the scenario name
    return test


@scenario
async def test_opens_many_once_per_day(fake, agent, notes):
    await agent.step(NOW)
    await agent.step(NOW)
    assert sorted(o["instrument"] for o in fake.orders) == ["EUR_USD", "USD_JPY", "XAU_USD"]
    jpy, = [o for o in fake.orders if o["instrument"] == "USD_JPY"]
    assert jpy["units"].startswith("-") and float(jpy["stopLossOnFill"]["price"]) > fake.closes["USD_JPY"][-1]
    assert len(notes) == 1 and "Open trades: 3 of 10" in await agent.command("/fx")


@scenario
async def test_skips_pair_too_big_for_account(fake, agent, notes):
    fake.closes["XAU_USD"] = trend(True, 3000)       # 1 oz would risk more than planned
    await agent.step(NOW)
    assert sorted(o["instrument"] for o in fake.orders) == ["EUR_USD", "USD_JPY"]


@scenario
async def test_no_trading_when_paused_rollover_or_closed(fake, agent, notes):
    await agent.command("/fxpause")
    await agent.step(NOW)
    await agent.command("/fxresume")
    await agent.step(NOW.replace(day=22, hour=22, minute=30))
    fake.tradeable = False
    await agent.step(NOW)
    assert not fake.orders
    fake.tradeable = True
    await agent.step(NOW)
    assert fake.orders


@scenario
async def test_leaves_manual_trades_alone(fake, agent, notes):
    fake.trades = [{"id": "m", "instrument": "EUR_USD", "currentUnits": "-5", "unrealizedPL": "0"}]
    await agent.step(NOW)
    assert "EUR_USD" not in [o["instrument"] for o in fake.orders]
    await agent.command("/fxcloseall")
    assert [t["id"] for t in fake.trades] == ["m"]


@scenario
async def test_trend_flip_retries_failed_close(fake, agent, notes):
    await agent.step(NOW)
    fake.closes["EUR_USD"] = trend(False)
    fake.day, later = fake.day + timedelta(days=1), NOW + timedelta(days=1)
    fake.fail_close = True
    await agent.step(later)
    assert len(fake.orders) == 3
    fake.fail_close = False
    await agent.step(later)
    assert "EUR_USD" not in [t["instrument"] for t in fake.trades]


@scenario
async def test_drawdown_closes_all_and_pauses(fake, agent, notes):
    await agent.step(NOW)
    fake.nav, fake.fail_close = 8_400.0, True
    await agent.step(NOW)
    assert len(fake.trades) == 3
    fake.nav, fake.fail_close = 9_900.0, False       # still finishes the job after a bounce
    await agent.step(NOW)
    assert not fake.trades and sum("safety stop" in n for n in notes) == 1
    fake.day += timedelta(days=1)
    await agent.step(NOW + timedelta(days=1))
    assert not fake.trades


@scenario
async def test_lost_reply_never_doubles_a_trade(fake, agent, notes):
    fake.lose_reply = True
    with pytest.raises(Exception):
        await agent.step(NOW)
    fake.lose_reply = False
    await agent.step(NOW)
    assert max(Counter(o["instrument"] for o in fake.orders).values()) == 1
    assert len(fake.trades) == 3


@scenario
async def test_stopped_out_trade_is_not_reopened(fake, agent, notes):
    await agent.step(NOW)
    fake.trades = [t for t in fake.trades if t["instrument"] != "EUR_USD"]
    fake.day += timedelta(days=1)
    await agent.step(NOW + timedelta(days=1))
    assert len(fake.orders) == 3
