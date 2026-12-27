"""python -m pytest test_meme.py"""
import asyncio

import pytest

from meme import FEE, REST, RULES, GONE, SLOTS, STAKE, START, Account, MemeBot, coin, dip, good, safe_evm, safe_solana

T = 1_800_000_000


def c(name="A", price=1.0, **kw):
    return {"id": "solana:" + name, "pair": "p" + name, "name": name, "price": price, "pool": 1e6, "born": T - 1e6,
            "m5": 5, "h1": 5, "volume": 1e5, "buys": 30, "sells": 10, "safe": True, **kw}


def see(*coins):
    return {x["id"]: x for x in coins}


def test_costs_and_price_impact():
    a = Account()
    a.buy(c(), T)
    assert a.value() == pytest.approx(START - STAKE + STAKE * (1 - FEE) ** 2, abs=0.1)
    b = Account()
    b.buy(c(pool=2000), T)                      # tiny pool: getting in and out costs far more
    assert b.value() < a.value() - 10


@pytest.mark.parametrize("bad", [{"pool": 5000}, {"sells": 0}, {"born": T - 60}, {"buys": 5}, {"m5": -2}, {"m5": 300},
                                 {"h1": -1}, {"volume": 10}, {"name": "USDC"}])
def test_filters(bad):
    assert good(c(), T) and not good({**c(), **bad}, T)


def test_take_profit_stop_and_rest():
    a, rule = Account(), RULES["quick"]
    a.step(see(c()), rule, T)
    a.step(see(c(price=1.05)), rule, T + 30)
    assert a.d["pos"]                           # +5% is only about +$3 after costs
    a.step(see(c(price=1.08)), rule, T + 60)
    assert a.d["wins"] == 1 and a.d["won"] >= 5 and not a.d["pos"]
    a.step(see(c()), rule, T + REST + 90)
    assert a.d["pos"]                           # allowed again after the rest
    a.step(see(c(price=0.96)), rule, T + REST + 120)
    assert a.d["losses"] == 1 and -7 < a.d["lost"] <= -5


def test_runner_follows_the_price_up():
    a, rule = Account(), RULES["runner"]
    for i, p in enumerate((1, 1.5, 3, 2.7)):
        a.step(see(c(price=p)), rule, T + i)
    assert a.d["pos"]
    a.step(see(c(price=2.5)), rule, T + 9)
    assert a.d["won"] > 100


def test_rug_pull_and_vanished_coin_are_full_losses():
    a, rule = Account(), RULES["patient"]
    a.step(see(c(), c("B")), rule, T)
    a.step(see(c(price=0.9, pool=5), c("B")), rule, T + 30)      # money taken out of the pool
    assert a.d["lost"] < -95
    a.step({}, rule, T + 60)
    assert "solana:B" in a.d["pos"]
    a.step({}, rule, T + 31 + GONE)
    assert a.d["lost"] < -195 and not a.d["pos"]


def test_owned_coin_is_priced_in_its_own_pool():
    a, rule = Account(), RULES["patient"]
    a.step(see(c()), rule, T)
    a.step(see(c(price=7, pair="other")), rule, T + 30)                 # own pool missing: no news, no sale
    assert a.d["pos"] and a.value() < START
    a.step(see(c(price=7, pair="other", pools={"other": (7, 1e6), "pA": (0.8, 1e6)})), rule, T + 60)
    assert a.d["losses"] == 1 and a.d["lost"] < -20


def test_only_checked_coins_are_bought():
    a = Account()
    a.step(see(c(safe=False), c("B", safe=None), {k: v for k, v in c("C").items() if k != "safe"}), RULES["quick"], T)
    assert not a.d["pos"]


def test_scam_check():
    assert safe_solana({"risks": [{"level": "warn"}], "lpLockedPct": 95})
    assert not safe_solana({"risks": [{"level": "danger"}], "lpLockedPct": 95})
    assert not safe_solana({"risks": [], "lpLockedPct": 0})
    ok = {"is_honeypot": "0", "is_open_source": "1", "is_mintable": "0", "hidden_owner": "0", "transfer_pausable": "0",
          "buy_tax": "0", "sell_tax": "0.01", "holder_count": "900",
          "holders": [{"percent": "0.9", "is_contract": 1, "address": "0xp"}, {"percent": "0.1", "is_contract": 0, "address": "0xb"}]}
    assert safe_evm(ok)
    for bad in ({"is_honeypot": None}, {"sell_tax": "0.5"}, {"sell_tax": ""}, {"holder_count": "2"}, {"is_mintable": "1"},
                {"holders": [{"percent": "0.8", "is_contract": 0, "address": "0xb"}]}):
        assert not safe_evm({**ok, **bad})
    assert not safe_evm({})


def test_dip_account():
    crash = c(m5=-25, h1=-20, day=1e6, price=0.75)
    assert dip(crash, T) and not dip({**crash, "pool": 5e4}, T) and not good(crash, T)
    a = Account()
    a.step(see(crash), RULES["dip"], T)
    a.step(see({**crash, "price": 0.86}), RULES["dip"], T + 60)
    assert a.d["wins"] == 1


def test_slots():
    a = Account()
    a.step(see(*(c(f"C{i}") for i in range(150))), RULES["quick"], T)
    assert len(a.d["pos"]) == SLOTS and a.d["cash"] >= 0


def test_reads_dexscreener_and_ignores_broken_rows():
    row = {"chainId": "solana", "pairAddress": "P", "baseToken": {"address": "X", "symbol": "DOG"}, "priceUsd": "0.5",
           "liquidity": {"usd": 9}, "txns": {"m5": {"buys": 2, "sells": 1}}, "priceChange": {}, "volume": {}}
    assert coin(row)["id"] == "solana:X" and coin(row)["m5"] == 0
    evm = {**row, "chainId": "bsc", "baseToken": {"address": "0xAbC", "symbol": "DOG"}}
    assert coin(evm)["id"] == "bsc:0xabc"               # one coin, however the address is written
    assert coin({**row, "liquidity": None}) is None and coin({**row, "priceUsd": None}) is None


class DB(dict):
    def get_json(self, k, default=None):
        return self.get(k, default)

    set_json = dict.__setitem__


def test_bot_restart_report_and_outage():
    async def go():
        notes, db = [], DB()

        async def notify(t):
            notes.append(t)

        def make(coins):
            b = MemeBot(None, db, notify)

            async def prices(now):
                return coins
            async def scam_check(coins, now):
                pass
            b.prices, b.scam_check = prices, scam_check
            return b
        noon = T // 86400 * 86400 + 43200
        await make(see(c())).step(noon, discover=False)
        await make({}).step(noon + 2 * GONE, discover=False)     # whole site down: sell nothing
        bot = make(see(c(price=0.97)))
        assert bot.accounts["patient"].d["pos"]
        await bot.step(noon + 8 * 3600, discover=False)
        await bot.step(noon + 8 * 3600 + 30, discover=False)
        assert len(notes) == 1 and "PRETEND" in notes[0] and "❌ PATIENT" in notes[0]
        bot.command("/memereset")
        assert make({}).accounts["quick"].value() == START
    asyncio.run(go())
