"""python -m pytest test_meme.py"""
import asyncio

import pytest

import meme
from meme import GONE, NETWORK, REST, RULES, SLOTS, SOL, STAKE, START, USDC, Account, MemeBot, big, climb, coin, dip, rising, safe

T = 1_800_000_000


def c(name="A", price=1.0, **kw):
    return {"id": name, "pair": "p" + name, "name": name, "price": price, "pool": 1e6, "born": T - 1e6, "m5": 5, "h1": 10,
            "h6": 5, "h24": 20, "volume": 1e5, "day": 6e5, "buys": 30, "sells": 10, **kw}


def see(*coins):
    return {x["id"]: x for x in coins}


def owner(*names):
    a = Account()
    for n in names or ("A",):
        a.buy(c(n), 1000, 9.9, T)
    return a


@pytest.mark.parametrize("bad", [{"pool": 5000}, {"sells": 0}, {"born": T - 60}, {"buys": 5}, {"m5": -2}, {"h1": 300},
                                 {"h1": -1}, {"volume": 10}, {"name": "USDC"}])
def test_filters(bad):
    assert rising(c(), T) and not rising({**c(), **bad}, T)


def test_other_strategies():
    assert big(c(), T) and not big(c(pool=1e5), T)
    assert climb(c(), T) and not climb(c(h24=500), T)
    assert dip(c(h24=50, m15=-12), T) and not dip(c(h24=5, m15=-12), T) and not dip(c(h24=50), T)


def test_fifteen_minute_change():
    b = make(DB(), [], {})
    for minute, price, pair, expected in ((0, 1.0, "p", None), (10, 0.9, "p", None), (15, 0.8, "p", -20), (16, 9, "q", None)):
        x = c(price=price, pair=pair)
        b.remember(see(x), T + minute * 60)
        assert x.get("m15") == (expected and pytest.approx(expected))


def test_take_profit_and_stop():
    a = owner()
    for price, sells in ((1.05, []), (1.12, ["A"]), (0.95, []), (0.9, ["A"])):
        a.update(see(c(price=price)), T + 30)
        assert a.to_sell(RULES["big"], T + 30) == sells, price


def test_trailing_stop_follows_the_price_up():
    a = owner()
    for price, sells in ((3, []), (2.5, []), (2.3, ["A"])):
        a.update(see(c(price=price)), T + 30)
        assert a.to_sell(RULES["rising"], T + 30) == sells, price


def test_only_the_pool_it_was_bought_in_counts():
    a = owner()
    a.update(see(c(price=7, pair="other")), T + 30)
    assert a.value() < START
    a.update(see(c(price=7, pair="other", pools={"other": 7, "pA": 0.5})), T + 60)
    assert a.to_sell(RULES["big"], T + 60) == ["A"] and a.value() < START - 4


def test_coin_nobody_buys_is_a_full_loss_after_a_while():
    a = owner()
    a.sell("A", None, T)
    assert a.d["pos"] and a.to_sell(RULES["big"], T + 30) == ["A"]      # tries again
    a.sell("A", None, T + GONE)
    assert a.d["lost"] == -STAKE and not a.d["pos"]


def test_limits():
    a = owner(*(f"C{i}" for i in range(SLOTS)))
    assert not a.can_buy("X", T)
    b = owner()
    b.can_buy("X", T)
    b.sell("A", 11, T)
    assert not b.can_buy("A", T + 60) and b.can_buy("A", T + REST)
    b.d["cash"] = b.d["morning"] * 0.89                                 # bad day: stop buying, start again tomorrow
    assert not b.can_buy("X", T + 60) and b.can_buy("X", T + 2 * 86400)


def test_scam_check():
    assert safe({"risks": [{"level": "warn"}], "lpLockedPct": 95})
    assert not safe({"risks": [{"level": "danger"}], "lpLockedPct": 95})
    assert not safe({"risks": [], "lpLockedPct": 0})


def test_reads_dexscreener_and_ignores_broken_rows():
    row = {"chainId": "solana", "pairAddress": "P", "baseToken": {"address": "X", "symbol": "DOG"}, "priceUsd": "0.5",
           "liquidity": {"usd": 9}, "txns": {"m5": {"buys": 2, "sells": 1}}, "priceChange": {}, "volume": {}}
    assert coin(row)["id"] == "X" and coin(row)["m5"] == 0
    assert coin({**row, "chainId": "bsc"}) is None
    assert coin({**row, "liquidity": None}) is None and coin({**row, "priceUsd": None}) is None


class DB(dict):
    def get_json(self, k, default=None):
        return self.get(k, default)

    set_json = dict.__setitem__


def make(db, notes, coins, back=0.99, dead=False, down=False):
    """A bot on a fake market: 100 units per dollar, selling returns `back` of the coin's price."""
    async def notify(t):
        notes.append(t)
    b = MemeBot(None, db, notify)

    async def prices(now):
        return coins

    async def get(url, **p):
        if "rugcheck" in url:
            return {"risks": [], "lpLockedPct": 100}
        if down:
            return None
        if p["inputMint"] == SOL:
            return {"outAmount": "60000000"}
        if p["inputMint"] == USDC:
            return {"outAmount": str(int(p["amount"]) * 100)}
        return None if dead else {"outAmount": str(int(int(p["amount"]) / 100 * coins[p["inputMint"]]["price"] * back))}
    b.prices, b.get = prices, get
    return b


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(meme, "QUOTE_GAP", 0)


def test_buys_and_sells_at_quotes():
    async def go():
        db, now = DB(), T // 86400 * 86400
        await make(db, [], see(c())).step(now, discover=False)
        b = make(db, [], see(c(price=1.2)))
        d = b.accounts["big"].d
        assert d["pos"] and b.accounts["big"].value() == pytest.approx(START - STAKE + (STAKE - NETWORK) * 0.99 - NETWORK)
        await b.step(now + 30, discover=False)
        assert d["wins"] == 1 and d["won"] == pytest.approx((STAKE - NETWORK) * 1.2 * 0.99 - NETWORK - STAKE)
    asyncio.run(go())


def test_coin_that_cannot_be_sold_back_is_not_bought():
    async def go():
        for kw in ({"back": 0.02}, {"back": 0.95}, {"dead": True}):
            b = make(DB(), [], see(c()), **kw)
            await b.step(T, discover=False)
            assert b.refused and not any(a.d["pos"] for a in b.accounts.values())
    asyncio.run(go())


def test_jupiter_outage_is_not_a_loss_but_a_dead_coin_is():
    async def go():
        for kw, lost in (({"down": True}, 0), ({"dead": True}, 1)):
            db = DB()
            await make(db, [], see(c())).step(T, discover=False)
            b = make(db, [], see(c(price=0.5)), **kw)
            await b.step(T + 30, discover=False)
            await b.step(T + 60 + GONE, discover=False)
            assert b.accounts["big"].d["losses"] == lost
    asyncio.run(go())


def test_restart_report_outage_and_reset():
    async def go():
        notes, db, noon = [], DB(), T // 86400 * 86400 + 43200
        await make(db, notes, see(c())).step(noon, discover=False)
        await make(db, notes, {}).step(noon + 2 * GONE, discover=False)     # whole site down: sell nothing
        b = make(db, notes, see(c(price=0.97)))
        assert b.accounts["big"].d["pos"]
        await b.step(noon + 8 * 3600, discover=False)
        await b.step(noon + 8 * 3600 + 30, discover=False)
        assert len(notes) == 1 and "PRETEND" in notes[0] and "❌ BIG" in notes[0] and "Not proven" in notes[0]
        b.command("/memereset")
        assert make(db, notes, {}).accounts["big"].value() == START
    asyncio.run(go())
