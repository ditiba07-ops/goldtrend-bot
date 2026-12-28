"""python -m pytest test_martingale.py   (needs: pip install pytest)"""
import pytest

from gold import SPREAD, Rules
from martingale_backtest import run


def bars(*prices, before=100.0):
    """13 candles that fell in the last hour (so the first basket buys), then one candle per price."""
    closes = [before + 1] * 1 + [before] * 12
    out, last = [], closes[0]
    for c in [*closes, *prices]:
        out.append((len(out) * 300, last, max(last, c), min(last, c), c))
        last = c
    return out


def test_single_position_takes_its_target():
    x = run(bars(100.3), Rules())
    assert x["baskets"] == 1 and x["win"] == 1
    assert x["end"] == pytest.approx(1 + 0.4 * (0.002 - SPREAD))


def test_adding_wins_with_only_a_part_of_the_move_back():
    x = run(bars(99.6, 100.2), Rules())             # adds 2 units at 99.7: average 99.8, target 99.9996
    assert x["results"][0][1] == 2 and x["results"][0][0] > 0


def test_adding_stops_at_the_last_level():
    x = run(bars(95.0), Rules(levels=3))
    assert x["results"][0][1] == 3 and x["blown"] is None


def test_classic_blows_up_in_a_one_way_move():
    x = run(bars(*[100 - i * 0.5 for i in range(1, 20)]), Rules())
    assert x["blown"] and x["end"] < 0.6 and x["drop"] > 0.4


def test_basket_stop_limits_the_loss():
    x = run(bars(*[100 - i * 0.1 for i in range(1, 100)]), Rules(levels=5, basket_stop=0.03))
    assert x["blown"] is None
    assert x["results"][0][0] == pytest.approx(-0.03, abs=0.0005)


def test_margin_call_is_checked_even_when_an_order_is_refused():
    x = run(bars(60.0), Rules(start=30, levels=8))
    assert x["blown"]
