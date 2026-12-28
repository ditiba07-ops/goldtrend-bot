"""python -m pytest test_trend.py   (needs: pip install pytest)"""
from datetime import date, timedelta

import pytest

from trend_backtest import run

FREE = [("1900", -0.025)]           # cancels MARKUP, so that only the price and the spread count


def bars(prices):
    return [(date(2020, 1, 1) + timedelta(days=i), p, p, p) for i, p in enumerate(prices)]


def test_buys_the_day_after_the_trend_turns_up_and_sells_when_it_turns_down():
    prices = [100] * 10 + [101, 102, 110, 120, 120, 90, 90, 90, 90]
    curve, trades = run(bars(prices), FREE, days=5, stop=0)
    assert trades == [pytest.approx(90 / 102 - 1, abs=0.001)]       # up at 101, bought at 102; down at 90, sold at 90


def test_after_a_stop_it_waits_for_a_new_trend():
    prices = [100 + i for i in range(20)] + [109] + [130 + i for i in range(10)]
    _, trades = run(bars(prices), FREE, days=5, stop=0.02)
    assert len(trades) == 0 or trades[0] > -0.03
    falling = [100, 100, 100, 100, 100, 100, 104, 120, 115, 116, 117, 118, 119]
    _, trades = run(bars(falling), FREE, days=5, stop=0.02)
    assert len(trades) == 1 and trades[0] < 0
