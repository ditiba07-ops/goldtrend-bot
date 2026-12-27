"""
Forex auto-trader: trades many currency pairs plus gold and silver on an OANDA account.

Runs inside bot.py when OANDA_TOKEN and OANDA_ACCOUNT are set. DEMO ONLY: it talks to
OANDA's practice server, because these rules lost money in the backtest. See README.md.

Rules, checked once per closed daily candle (the backtest runs this same code):
  * Open   in the direction of the 250-day trend (strongest trends first).
  * Close  when that trend turns, or when the stop loss is hit.
  * Stop   8 daily standard deviations away; follows the price, never moves back.
  * Size   so that hitting the first stop costs RISK of the account.
  * After a stop-out, that pair waits until its trend signal has reset.
"""
import asyncio
import logging
import math
import os
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from itertools import combinations
from zoneinfo import ZoneInfo

log = logging.getLogger("forex")

LOOKBACKS = (250,)     # with several, all must agree to open and most must agree to stay
VOL_DAYS = 20
STOP_VOLS = 8.0
MIN_CLOSES = max(LOOKBACKS) + 1
# Market convention: the currency further left is the base (EUR_USD, AUD_JPY, ...).
CURRENCIES = ("EUR", "GBP", "AUD", "NZD", "USD", "CAD", "CHF", "JPY")
FX_PAIRS = ["_".join(p) for p in combinations(CURRENCIES, 2)]
DEFAULT_INSTRUMENTS = FX_PAIRS + ["XAU_USD", "XAG_USD"]


# ---------------------------------------------------------------------------
# Strategy (no network, no clock: shared by the live agent and the backtest)
# ---------------------------------------------------------------------------
@dataclass
class Limits:
    risk: float = 0.005            # share of equity lost if the first stop is hit
    max_trades: int = 10           # slots
    max_per_currency: int = 3      # trades betting the same way on one currency
    max_notional: float = 1.0      # size of one trade, as a multiple of equity


@dataclass
class Position:
    side: int                      # +1 buy, -1 sell
    stop: float


@dataclass
class Open:
    instrument: str
    side: int
    units: float
    stop: float


@dataclass
class Plan:
    close: list = field(default_factory=list)
    stops: dict = field(default_factory=dict)
    open: list = field(default_factory=list)
    blocked: dict = field(default_factory=dict)


def analyse(closes):
    """-> (score -1..1, strength, daily volatility as a fraction of price)."""
    last = closes[-1]
    rets = [closes[i] / closes[i - 1] - 1 for i in range(-VOL_DAYS, 0)]
    mean = sum(rets) / len(rets)
    vol = math.sqrt(sum((r - mean) ** 2 for r in rets) / (len(rets) - 1))
    moms = [last / closes[-1 - n] - 1 for n in LOOKBACKS]
    score = sum((m > 0) - (m < 0) for m in moms) / len(moms)
    strength = sum(abs(m) / math.sqrt(n) for m, n in zip(moms, LOOKBACKS)) / vol if vol else 0.0
    return score, strength, vol


def bets(instrument, side):
    base, quote = instrument.split("_")
    return (base, side), (quote, -side)


def make_plan(closes, positions, blocked, equity, quote_value, limits, skip=()):
    """closes: {instrument: closed daily prices}; positions: {instrument: Position};
    blocked: {instrument: side} stopped out and not yet reset;
    quote_value: {currency: value of 1 unit in account currency};
    skip: instruments where nothing new may be opened."""
    plan = Plan()
    info = {i: analyse(c) for i, c in closes.items() if len(c) >= MIN_CLOSES}
    kept = {}
    for name, pos in positions.items():
        if name not in info:       # no data today: leave it to its stop loss
            kept[name] = pos.side
            continue
        score, _, vol = info[name]
        if score * pos.side <= 0:
            plan.close.append(name)
            continue
        kept[name] = pos.side
        stop = closes[name][-1] * (1 - pos.side * STOP_VOLS * vol)
        if (stop - pos.stop) * pos.side > 0:
            plan.stops[name] = stop

    for name, side in blocked.items():
        if name not in info or info[name][0] * side == 1:
            plan.blocked[name] = side

    used = Counter(b for name, side in kept.items() for b in bets(name, side))
    slots = limits.max_trades - len(kept)
    wanted = sorted((n for n, (score, _, vol) in info.items() if abs(score) == 1 and vol > 0),
                    key=lambda n: -info[n][1])
    for name in wanted:
        if slots <= 0:
            break
        score, _, vol = info[name]
        side = int(score)
        value = quote_value.get(name.split("_")[1])
        if (name in positions or name in skip or plan.blocked.get(name) == side or not value
                or any(used[b] >= limits.max_per_currency for b in bets(name, side))):
            continue
        price = closes[name][-1]
        dist = price * STOP_VOLS * vol
        units = min(equity * limits.risk / (dist * value),
                    equity * limits.max_notional / (price * value))
        plan.open.append(Open(name, side, units, price - side * dist))
        used.update(bets(name, side))
        slots -= 1
    return plan


# ---------------------------------------------------------------------------
# Broker: OANDA v20 REST API
# ---------------------------------------------------------------------------
class BrokerError(Exception):
    pass


class Oanda:
    TAG = "goldtrend-fx"
    BASE = "https://api-fxpractice.oanda.com/v3"      # demo accounts only

    def __init__(self, http, token, account):
        self.http = http
        self.acc = f"/accounts/{account}"
        self.headers = {"Authorization": f"Bearer {token}"}

    async def call(self, method, path, params=None, body=None):
        async with self.http.request(method, self.BASE + path, params=params, json=body,
                                     headers=self.headers) as r:
            try:
                data = await r.json(content_type=None)
            except ValueError:
                data = None
            data = data if isinstance(data, dict) else {}
            if r.status >= 400:
                raise BrokerError(f"OANDA {r.status}: {data.get('errorMessage', 'request failed')}")
            return data

    async def summary(self):
        return (await self.call("GET", self.acc + "/summary"))["account"]

    async def instruments(self):
        rows = (await self.call("GET", self.acc + "/instruments"))["instruments"]
        return {r["name"]: r for r in rows}

    async def candles(self, name):
        """[(start time, close)] of closed daily candles, oldest first."""
        d = await self.call("GET", f"/instruments/{name}/candles",
                            {"granularity": "D", "count": MIN_CLOSES + 10, "price": "M"})
        return [(c["time"], float(c["mid"]["c"])) for c in d["candles"] if c["complete"]]

    async def pricing(self, names):
        d = await self.call("GET", self.acc + "/pricing",
                            {"instruments": ",".join(names), "includeHomeConversions": "true"})
        return ({p["instrument"]: p for p in d["prices"]},
                {c["currency"]: float(c["positionValue"]) for c in d.get("homeConversions", [])})

    async def trades(self):
        """-> (this agent's trades, trades opened by somebody else)"""
        rows = (await self.call("GET", self.acc + "/openTrades"))["trades"]
        mine = [t for t in rows if t.get("clientExtensions", {}).get("tag") == self.TAG]
        return mine, [t for t in rows if t not in mine]

    async def open(self, name, units, stop):
        """units and stop are already formatted strings. Returns the fill transaction."""
        d = await self.call("POST", self.acc + "/orders", body={"order": {
            "type": "MARKET", "instrument": name, "units": units, "timeInForce": "FOK",
            "positionFill": "DEFAULT", "stopLossOnFill": {"price": stop, "timeInForce": "GTC"},
            "tradeClientExtensions": {"tag": self.TAG}}})
        return self.filled(d)

    async def close(self, trade_id):
        return self.filled(await self.call("PUT", f"{self.acc}/trades/{trade_id}/close",
                                           body={"units": "ALL"}))

    async def move_stop(self, trade_id, stop):
        await self.call("PUT", f"{self.acc}/trades/{trade_id}/orders",
                        body={"stopLoss": {"price": stop, "timeInForce": "GTC"}})

    @staticmethod
    def filled(d):
        if "orderFillTransaction" not in d:
            raise BrokerError("not filled: " + d.get("orderCancelTransaction", {}).get("reason", "unknown"))
        return d["orderFillTransaction"]


def fmt(x, digits):
    return f"{x:.{max(digits, 0)}f}"


def fmt_units(units, precision):
    """Round down, so the trade never risks more than planned."""
    k = 10 ** precision
    return fmt(math.floor(units * k + 1e-9) / k, precision)


# ---------------------------------------------------------------------------
# Agent
# ---------------------------------------------------------------------------
NY = ZoneInfo("America/New_York")


class Agent:
    """db needs get_json/set_json; notify is an async function(text)."""

    def __init__(self, broker, db, notify, limits=None, instruments=None, max_drawdown=0.15):
        self.broker, self.db, self.notify = broker, db, notify
        self.limits = limits or Limits()
        self.wanted = instruments or DEFAULT_INSTRUMENTS
        self.max_drawdown = max_drawdown
        self.key = f"forex:{broker.acc}"
        self.lock = asyncio.Lock()     # a /fxcloseall must not overlap the daily trading

    @classmethod
    def from_env(cls, http, db, notify):
        token, account = os.environ.get("OANDA_TOKEN"), os.environ.get("OANDA_ACCOUNT")
        if not token or not account:
            return None
        risk = float(os.environ.get("FX_RISK_PERCENT", "0.5")) / 100
        slots = int(os.environ.get("FX_MAX_TRADES", "10"))
        drawdown = float(os.environ.get("FX_MAX_DRAWDOWN_PERCENT", "15")) / 100
        if not 0 < risk <= 0.02:
            raise ValueError("FX_RISK_PERCENT must be above 0 and at most 2")
        if not 1 <= slots <= 30:
            raise ValueError("FX_MAX_TRADES must be between 1 and 30")
        if not 0 < drawdown <= 0.5:
            raise ValueError("FX_MAX_DRAWDOWN_PERCENT must be above 0 and at most 50")
        names = [x.strip().upper() for x in os.environ.get("FX_INSTRUMENTS", "").split(",") if x.strip()]
        return cls(Oanda(http, token, account), db, notify,
                   Limits(risk=risk, max_trades=slots), names, drawdown)

    def state(self):
        return self.db.get_json(self.key) or {}

    def save(self, **changes):
        self.db.set_json(self.key, {**self.state(), **changes})

    async def step(self, now=None):
        """Called every few minutes: safety check, then the daily decision when due."""
        async with self.lock:
            await self._step(now or datetime.now(timezone.utc))

    async def _step(self, now):
        nav = float((await self.broker.summary())["NAV"])
        peak = max(self.state().get("peak", 0), nav)
        self.save(peak=peak)
        first = not self.state().get("tripped")
        if not first or nav <= peak * (1 - self.max_drawdown):
            # Keeps trying until everything is closed, also if it was paused already.
            mine, _ = await self.broker.trades()
            self.save(paused=True, tripped=True)
            if first:
                await self.notify(f"🛑 Forex safety stop: the account is {1 - nav / peak:.1%} below its high. "
                                  "Closing all of the agent's trades and pausing. /fxresume starts it again.")
            if mine:
                closed, text = await self.close_all()
                if first or closed:
                    await self.notify(text)
            return
        if self.state().get("paused"):
            return
        # Spreads are very wide around the 17:00 New York rollover.
        if 16 <= now.astimezone(NY).hour < 19:
            return
        await self.trade_day(nav, now)

    async def trade_day(self, equity, now):
        ref = await self.broker.candles("EUR_USD")
        day = ref[-1][0] if ref else None
        st = self.state()
        if not day or day == st.get("day"):
            return
        if now - datetime.fromisoformat(day[:19] + "+00:00") > timedelta(days=5):
            log.warning("latest candle is old (%s), not trading", day)
            return
        prices, _ = await self.broker.pricing(["EUR_USD"])
        if not prices["EUR_USD"].get("tradeable"):
            return                                  # weekend: try again when the market opens

        specs = await self.broker.instruments()
        names = [n for n in self.wanted if n in specs]
        closes = {}
        for n in names:
            candles = await self.broker.candles(n)
            # Only decide on prices from the same day as the reference candle.
            if candles and candles[-1][0][:10] == day[:10]:
                closes[n] = [c for _, c in candles]
        if not closes:
            return
        prices, value = await self.broker.pricing(names)
        mine, others = await self.broker.trades()
        by_name = {t["instrument"]: t for t in mine}
        positions = {}
        for n, t in by_name.items():
            side = 1 if float(t["currentUnits"]) > 0 else -1
            stop = t.get("stopLossOrder", {}).get("price")
            # A missing stop counts as infinitely far, so a new one gets set.
            positions[n] = Position(side, float(stop) if stop else -side * math.inf)

        blocked = {**st.get("blocked", {}),
                   **{n: s for n, s in st.get("held", {}).items() if n not in positions}}
        tradeable = {n for n, p in prices.items() if p.get("tradeable")}
        skip = {t["instrument"] for t in others} | (set(names) - tradeable)
        plan = make_plan(closes, positions, blocked, equity, value, self.limits, skip)

        lines, retry = [], False
        held = {n: p.side for n, p in positions.items()}
        for n in plan.close:
            try:
                fill = await self.broker.close(by_name[n]["id"])
                held.pop(n)
                lines.append(f"⚪ Closed {n}: {float(fill['pl']):+.2f}")
            except BrokerError as e:
                retry = True
                log.warning("close %s: %s", n, e)
        for n, stop in plan.stops.items():
            try:
                await self.broker.move_stop(by_name[n]["id"], fmt(stop, specs[n]["displayPrecision"]))
            except BrokerError as e:
                retry = True
                log.warning("stop %s: %s", n, e)
        # New trades only once every exit went through, so the limits always hold.
        for o in [] if retry else plan.open:
            spec, p = specs[o.instrument], prices[o.instrument]
            bid, ask = float(p["bids"][0]["price"]), float(p["asks"][0]["price"])
            dist = abs(closes[o.instrument][-1] - o.stop)
            entry = ask if o.side > 0 else bid
            if ask - bid > dist * 0.1 or abs(entry - closes[o.instrument][-1]) > dist * 0.5:
                lines.append(f"Skipped {o.instrument}: spread too wide or price moved too far")
                continue
            units = fmt_units(o.units, spec["tradeUnitsPrecision"])
            if float(units) < float(spec["minimumTradeSize"]):
                log.info("skipped %s: account too small for this pair", o.instrument)
                continue
            # Measured from the actual entry, so the money at risk is as planned.
            stop = fmt(entry - o.side * dist, spec["displayPrecision"])
            # Remembered before sending: if the reply is lost, the pair is not bought twice.
            held[o.instrument] = o.side
            self.save(held=held, blocked=plan.blocked)
            try:
                fill = await self.broker.open(o.instrument, units if o.side > 0 else "-" + units, stop)
                lines.append(f"{'🟢 Buy' if o.side > 0 else '🔴 Sell'} {o.instrument} {units} "
                             f"at {fill['price']}, stop {stop}")
            except BrokerError as e:
                held.pop(o.instrument)
                lines.append(f"Could not open {o.instrument}: {e}")
        self.save(held=held, blocked=plan.blocked, **({} if retry else {"day": day}))
        if lines:
            await self.notify(f"Forex agent (DEMO)\n\n" + "\n".join(lines)
                              + f"\n\nAccount value: {equity:,.2f}")

    async def close_all(self):
        mine, _ = await self.broker.trades()
        failed = []
        for t in mine:
            try:
                await self.broker.close(t["id"])
            except BrokerError as e:
                failed.append(f"{t['instrument']}: {e}")
        text = f"Closed {len(mine) - len(failed)} of {len(mine)} trades."
        if failed:
            text += "\nStill open:\n" + "\n".join(failed)
        return len(mine) - len(failed), text

    async def command(self, cmd):
        """/fx, /fxpause, /fxresume, /fxcloseall (admins only, checked by the bot)."""
        async with self.lock:
            return await self._command(cmd)

    async def _command(self, cmd):
        if cmd == "/fxpause":
            self.save(paused=True)
            return "Forex agent paused. Open trades keep their stop losses. /fxresume to continue."
        if cmd == "/fxcloseall":
            self.save(paused=True)
            _, text = await self.close_all()
            return text + "\nForex agent paused. /fxresume to continue."
        if cmd == "/fxresume":
            nav = float((await self.broker.summary())["NAV"])
            self.save(paused=False, tripped=False, peak=nav)
            return f"Forex agent running (DEMO). The safety stop now counts from {nav:,.2f}."
        acc = await self.broker.summary()
        mine, _ = await self.broker.trades()
        st = self.state()
        lines = [f"Forex agent: DEMO, {'PAUSED' if st.get('paused') else 'running'}",
                 f"Account value: {float(acc['NAV']):,.2f} {acc['currency']}",
                 f"Open trades: {len(mine)} of {self.limits.max_trades}"]
        for t in mine:
            side = "Buy" if float(t["currentUnits"]) > 0 else "Sell"
            lines.append(f"{side} {t['instrument']}: {float(t['unrealizedPL']):+.2f}, "
                         f"stop {t.get('stopLossOrder', {}).get('price', 'MISSING')}")
        return "\n".join(lines)
