"""python -m pytest test_forex.py   (needs: pip install pytest aiohttp Pillow)"""
import asyncio
from collections import Counter
from datetime import datetime, timedelta, timezone

import pytest
from aiohttp import ClientSession, web

from forex import MAX_WEIGHT, STOP, Agent, Oanda, analyse, fmt_units, make_plan, shares

NOW = datetime(2026, 12, 23, 1, 0, tzinfo=timezone.utc)      # Tuesday 20:00 New York
VALUE = {"USD": 1.0, "JPY": 0.0064, "EUR": 1.07, "GBP": 1.3, "HKD": 0.128, "AUD": 0.65}


def trend(up=True, start=1.0, n=283):
    out = [start]
    for i in range(n - 1):
        out.append(out[-1] * (1 + (0.001 if up else -0.001) + (0.01 if i % 2 else -0.01)))
    return out


def plan(closes, held=None, blocked=(), equity=10_000, **kw):
    return make_plan(closes, held or {}, blocked, equity, VALUE, shares(list(closes)), **kw)


def test_buys_only_uptrends_with_the_right_size():
    c = {"XAU_USD": trend(), "SPX500_USD": trend(), "UK100_GBP": trend(False)}
    p = plan(c)
    assert [o.instrument for o in p.open] == ["XAU_USD", "SPX500_USD"]
    gold, spx = p.open
    assert gold.units == pytest.approx(10_000 * 0.5 * 0.10 / analyse(c["XAU_USD"])[1] / c["XAU_USD"][-1])
    assert spx.units == pytest.approx(gold.units / 2)
    assert gold.stop == pytest.approx(c["XAU_USD"][-1] * (1 - STOP))


def test_very_calm_market_is_capped():
    calm = [1 + i * 1e-5 + (i % 2) * 1e-5 for i in range(283)]
    o, = plan({"XAU_USD": calm}).open
    assert o.units * calm[-1] == pytest.approx(10_000 * MAX_WEIGHT)


def test_hold_resize_and_close():
    c = {"XAU_USD": trend()}
    want = plan(c).open[0].units
    p = plan(c, {"XAU_USD": want * 0.9})
    assert not p.open and not p.close and not p.resize
    p = plan(c, {"XAU_USD": want * 0.5})
    assert p.resize == ["XAU_USD"] and p.open[0].units == want
    assert not plan(c, {"XAU_USD": want * 0.5}, steps={"XAU_USD": want}).resize     # cannot get closer
    p = plan({"XAU_USD": trend(False)}, {"XAU_USD": want})
    assert p.close == ["XAU_USD"] and not p.open


def test_stopped_out_market_waits_for_reset():
    p = plan({"XAU_USD": trend()}, blocked=["XAU_USD", "UK100_GBP"])
    assert not p.open and sorted(p.blocked) == ["UK100_GBP", "XAU_USD"]
    assert not plan({"XAU_USD": trend(False)}, blocked=["XAU_USD"]).blocked


def test_units_round_down():
    assert fmt_units(1234.99, 0) == "1234" and fmt_units(0.29, 2) == "0.29"


def test_settings(monkeypatch):
    monkeypatch.delenv("OANDA_TOKEN", raising=False)
    assert Agent.from_env(None, None, None) is None
    monkeypatch.setenv("OANDA_TOKEN", "t")
    monkeypatch.setenv("OANDA_ACCOUNT", "a")
    assert Agent.from_env(None, None, None).size == 1
    monkeypatch.setenv("FX_SIZE", "50")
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
        self.closes = {"EUR_USD": trend(), "XAU_USD": trend(True, 300), "SPX500_USD": trend(True, 70),
                       "JP225_USD": trend(True, 60), "UK100_GBP": trend(False, 90), "DE30_EUR": trend(False, 90)}
        self.day, self.shut, self.fail_close, self.lose_reply = NOW - timedelta(hours=27), set(), False, False

    def app(self):
        app = web.Application()
        a = "/accounts/A1"
        app.add_routes([web.get(a + "/summary", self.summary), web.get(a + "/instruments", self.specs),
                        web.get("/instruments/{n}/candles", self.candles), web.get(a + "/pricing", self.pricing),
                        web.get(a + "/openTrades", self.open_trades), web.post(a + "/orders", self.order),
                        web.put(a + "/trades/{id}/close", self.close)])
        return app

    async def summary(self, r):
        assert r.headers["Authorization"] == "Bearer tok"
        return web.json_response({"account": {"NAV": str(self.nav), "currency": "USD"}})

    async def specs(self, r):
        return web.json_response({"instruments": [
            {"name": n, "displayPrecision": 3, "tradeUnitsPrecision": 0,
             "minimumTradeSize": "1"} for n in self.closes]})

    async def candles(self, r):
        c = self.closes[r.match_info["n"]]
        rows = [{"complete": True, "mid": {"c": str(x)}, "time":
                 (self.day - timedelta(days=len(c) - 1 - i)).strftime("%Y-%m-%dT%H:%M:%S.000000000Z")}
                for i, x in enumerate(c)]
        return web.json_response({"candles": rows + [{"complete": False, "time": "x", "mid": {"c": "9"}}]})

    async def pricing(self, r):
        return web.json_response({
            "prices": [{"instrument": n, "tradeable": n not in self.shut,
                        "bids": [{"price": str(self.closes[n][-1] * .9999)}],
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
    assert sorted(o["instrument"] for o in fake.orders) == ["JP225_USD", "SPX500_USD", "XAU_USD"]
    assert all(float(o["units"]) > 0 and float(o["stopLossOnFill"]["price"]) > 0 for o in fake.orders)
    assert len(notes) == 1
    status = await agent.command("/fx")
    assert "Open trades: 3" in status and "5 of 10" in status


@scenario
async def test_no_trading_when_paused_rollover_or_closed(fake, agent, notes):
    await agent.command("/fxpause")
    await agent.step(NOW)
    await agent.command("/fxresume")
    await agent.step(NOW.replace(day=22, hour=22, minute=30))
    fake.shut = {"EUR_USD"}
    await agent.step(NOW)
    assert not fake.orders
    fake.shut = set()
    await agent.step(NOW)
    assert fake.orders


@scenario
async def test_market_that_opens_later_is_bought_later(fake, agent, notes):
    fake.shut = {"JP225_USD"}
    await agent.step(NOW)
    await agent.step(NOW)
    assert len(fake.orders) == 2 and len(notes) == 1
    fake.shut = set()
    await agent.step(NOW + timedelta(hours=5))
    assert sorted(o["instrument"] for o in fake.orders) == ["JP225_USD", "SPX500_USD", "XAU_USD"]


@scenario
async def test_skips_market_too_big_for_account(fake, agent, notes):
    fake.closes["XAU_USD"] = trend(True, 30_000)
    await agent.step(NOW)
    assert "XAU_USD" not in [o["instrument"] for o in fake.orders]
    assert "day" in agent.state()                    # and does not keep retrying


@scenario
async def test_leaves_manual_trades_alone(fake, agent, notes):
    fake.trades = [{"id": "m", "instrument": "XAU_USD", "currentUnits": "-5", "unrealizedPL": "0"}]
    await agent.step(NOW)
    assert "XAU_USD" not in [o["instrument"] for o in fake.orders]
    await agent.command("/fxcloseall")
    assert [t["id"] for t in fake.trades] == ["m"]


@scenario
async def test_trend_flip_retries_failed_close(fake, agent, notes):
    await agent.step(NOW)
    fake.closes["XAU_USD"] = trend(False, 300)
    fake.day, later = fake.day + timedelta(days=1), NOW + timedelta(days=1)
    fake.fail_close = True
    await agent.step(later)
    await agent.step(later)
    assert len(fake.trades) == 3 and sum("will retry" in n for n in notes) == 1
    fake.fail_close = False
    await agent.step(later)
    assert "XAU_USD" not in [t["instrument"] for t in fake.trades]
    assert not agent.state()["blocked"]


@scenario
async def test_resize_replaces_the_trade(fake, agent, notes):
    await agent.step(NOW)
    fake.nav = 20_000.0
    fake.day += timedelta(days=1)
    await agent.step(NOW + timedelta(days=1))
    assert len(fake.orders) == 6 and len(fake.trades) == 3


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
    fake.trades = [t for t in fake.trades if t["instrument"] != "XAU_USD"]
    fake.day += timedelta(days=1)
    await agent.step(NOW + timedelta(days=1))
    assert len(fake.orders) == 3


@scenario
async def test_closeall_then_resume_buys_again(fake, agent, notes):
    await agent.step(NOW)
    await agent.command("/fxcloseall")
    assert not fake.trades
    await agent.command("/fxresume")
    fake.day += timedelta(days=1)
    await agent.step(NOW + timedelta(days=1))
    assert len(fake.trades) == 3
