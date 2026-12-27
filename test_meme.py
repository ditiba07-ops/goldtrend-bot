"""python -m pytest test_meme.py"""
import asyncio

import pytest

from meme import FEE, HIGH, SLIP, SLOTS, STAKE, START, Account, MemeBot, fast, slow

T = 1_800_000_000


def q(**prices):
    return {c: (p, p) for c, p in prices.items()}


def test_round_trip_pays_costs():
    a = Account()
    a.buy("A", 1.0, T)
    assert a.value() < START                          # costs count at once, also while open
    a.sell("A", 1.0, T)
    assert a.value() == pytest.approx(START - STAKE + STAKE * (1 - FEE) ** 2 * (1 - SLIP) / (1 + SLIP))
    assert a.d["losses"] == 1


def test_fast_takes_5_dollars_and_picks_another_coin():
    a = Account()
    fast(a, q(A=1.0, B=1.0), {"A": 1.1, "B": 0.9}, T)
    assert list(a.d["pos"]) == ["A"]                  # B was rising
    fast(a, q(A=1.012, B=1.0), {}, T)
    assert list(a.d["pos"]) == ["A"]                  # 1.2% up is not yet $5 after costs
    fast(a, q(A=1.02, B=1.0), {"A": 1.1, "B": 1.1}, T)
    assert a.d["wins"] == 1 and a.d["won"] >= 5 and list(a.d["pos"]) == ["B"]


def test_fast_stop():
    a = Account()
    fast(a, q(A=1.0), {"A": 1.1}, T)
    fast(a, q(A=0.95), {}, T)
    assert a.d["pos"]
    fast(a, q(A=0.89), {}, T)
    assert a.d["losses"] == 1 and a.d["lost"] <= -50


def test_slots_and_cash_are_limits():
    a = Account()
    c = {f"C{i}": 1.0 for i in range(40)}
    fast(a, q(**c), {k: 1.1 for k in c}, T)
    assert len(a.d["pos"]) == SLOTS and a.d["cash"] >= 0


def test_slow_buys_high_and_sells_low():
    a = Account()
    flat = [1.0] * HIGH
    slow(a, q(A=1.0), {"A": flat + [1.0]}, T)
    assert not a.d["pos"]
    slow(a, q(A=1.1), {"A": flat + [1.1]}, T)
    assert a.d["pos"]
    slow(a, q(A=0.9), {"A": flat + [0.9]}, T)
    assert a.d["losses"] == 1


class DB(dict):
    def get_json(self, k, default=None):
        return self.get(k, default)

    set_json = dict.__setitem__


def test_bot_reports_open_losses_and_survives_restart():
    async def go():
        notes, db = [], DB()

        async def notify(t):
            notes.append(t)
        price = {"A": 1.0}

        def make():
            b = MemeBot(None, db, notify)

            async def quotes(now):
                return q(**price)

            async def hourly(now):
                return {}
            b.quotes, b.hourly = quotes, hourly
            return b
        bot = make()
        start = T // 86400 * 86400                    # midnight UTC
        for i in range(16):
            price["A"] = 1.1 if i < 15 else 1.0
            await bot.step(start + i * 60)
        assert "A" in bot.accounts["fast"].d["pos"]
        price["A"] = 0.95
        bot = make()                                  # restart
        await bot.step(start + 19 * 3600)
        await bot.step(start + 19 * 3600 + 60)
        assert len(notes) == 1 and "❌ FAST: -26" in notes[0] and "PRETEND" in notes[0]
        bot.command("/memereset")
        assert make().accounts["fast"].value() == START
    asyncio.run(go())
