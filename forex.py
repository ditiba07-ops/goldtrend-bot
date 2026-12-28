"""
Auto-trader for gold and world stock indices on an OANDA account.

Runs inside bot.py when OANDA_TOKEN and OANDA_ACCOUNT are set. DEMO ONLY: it talks to
OANDA's practice server. See README.md for test results, including the currency
strategies that were tried and dropped because they did not make money.

Rules, checked once per closed daily candle (forex_backtest.py runs this same code):
  * Buy    when the average price of the last month is above that of a year earlier.
  * Close  when it no longer is. It never sells short.
  * Size   calmer markets get bigger positions. Half the risk budget is for metals,
           half for stock indices. Resized when more than 25% off target.
  * Stop   an emergency stop loss 25% below entry; after it is hit, that market waits
           until its trend has reset.
"""
import asyncio
import logging
import math
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

log = logging.getLogger("forex")

MONTH, YEAR = 21, 252
MIN_CLOSES = YEAR + MONTH
TARGET_VOL = 0.10              # yearly volatility if a whole budget sat in one market
MAX_WEIGHT = 1.0               # one position is never larger than the account
DRIFT = 0.25                   # resize when this far off target
STOP = 0.25
METALS = ("XAU", "XAG")
DEFAULT_INSTRUMENTS = ["XAU_USD", "SPX500_USD", "NAS100_USD", "DE30_EUR", "UK100_GBP", "FR40_EUR",
                       "EU50_EUR", "JP225_USD", "HK33_HKD", "AU200_AUD"]


# ---------------------------------------------------------------------------
# Strategy (no network, no clock: shared by the agent and the backtest)
# ---------------------------------------------------------------------------
@dataclass
class Open:
    instrument: str
    units: float
    stop: float


@dataclass
class Plan:
    close: list = field(default_factory=list)      # sell everything
    resize: list = field(default_factory=list)     # sell, then buy the new size from `open`
    open: list = field(default_factory=list)
    blocked: list = field(default_factory=list)


def shares(names):
    """Risk budget per market: half to metals, half to the rest, equal within each."""
    metals = [n for n in names if n[:3] in METALS]
    rest = [n for n in names if n not in metals]
    groups = [g for g in (metals, rest) if g]
    return {n: 1 / len(groups) / len(g) for g in groups for n in g}


def analyse(closes):
    """-> (trend is up, yearly volatility)"""
    now = sum(closes[-MONTH:]) / MONTH
    before = sum(closes[-MONTH - YEAR:-YEAR]) / MONTH
    rets = [closes[i] / closes[i - 1] - 1 for i in range(-YEAR, 0)]
    mean = sum(rets) / YEAR
    return now > before, math.sqrt(sum((r - mean) ** 2 for r in rets) / (YEAR - 1) * YEAR)


def make_plan(closes, held, blocked, equity, quote_value, share, size=1.0, steps=None):
    """closes: {market: closed daily prices}; held: {market: units now owned};
    blocked: markets stopped out whose trend has not reset yet;
    quote_value: {currency: value of 1 unit in account currency};
    share: from shares(); size: overall multiplier; steps: {market: smallest unit}."""
    plan = Plan()
    for name in blocked:
        if name not in closes:
            plan.blocked.append(name)
    for name, c in closes.items():
        units = held.get(name, 0)
        value = quote_value.get(name.split("_")[1])
        if len(c) < MIN_CLOSES or not value:
            if name in blocked:
                plan.blocked.append(name)
            continue
        up, vol = analyse(c)
        if not up or units < 0:
            if units:
                plan.close.append(name)
            continue
        if name in blocked:
            plan.blocked.append(name)
            continue
        if not vol:
            continue
        weight = min(share[name] * TARGET_VOL * size / vol, MAX_WEIGHT)
        target = equity * weight / (c[-1] * value)
        if units:
            off = abs(units - target)
            if off <= DRIFT * target or off < (steps or {}).get(name, 0):
                continue
            plan.resize.append(name)
        plan.open.append(Open(name, target, c[-1] * (1 - STOP)))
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

    @staticmethod
    def filled(d):
        if "orderFillTransaction" not in d:
            raise BrokerError("not filled: " + d.get("orderCancelTransaction", {}).get("reason", "unknown"))
        return d["orderFillTransaction"]


def fmt(x, digits):
    return f"{x:.{max(digits, 0)}f}"


def fmt_units(units, precision):
    """Round down, so a trade is never bigger than planned."""
    k = 10 ** precision
    return fmt(math.floor(units * k + 1e-9) / k, precision)


# ---------------------------------------------------------------------------
# Agent
# ---------------------------------------------------------------------------
NY = ZoneInfo("America/New_York")


class Agent:
    """db needs get_json/set_json; notify is an async function(text)."""

    def __init__(self, broker, db, notify, instruments=None, size=1.0, max_drawdown=0.15):
        self.broker, self.db, self.notify = broker, db, notify
        self.wanted = instruments or DEFAULT_INSTRUMENTS
        self.size = size
        self.max_drawdown = max_drawdown
        self.key = f"forex:{broker.acc}"
        self.lock = asyncio.Lock()     # a /fxcloseall must not overlap the daily trading

    @classmethod
    def from_env(cls, http, db, notify):
        token, account = os.environ.get("OANDA_TOKEN"), os.environ.get("OANDA_ACCOUNT")
        if not token or not account:
            return None
        size = float(os.environ.get("FX_SIZE", "1"))
        drawdown = float(os.environ.get("FX_MAX_DRAWDOWN_PERCENT", "15")) / 100
        if not 0 < size <= 2:
            raise ValueError("FX_SIZE must be above 0 and at most 2")
        if not 0 < drawdown <= 0.5:
            raise ValueError("FX_MAX_DRAWDOWN_PERCENT must be above 0 and at most 50")
        names = [x.strip().upper() for x in os.environ.get("FX_INSTRUMENTS", "").split(",") if x.strip()]
        return cls(Oanda(http, token, account), db, notify, names, size, drawdown)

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
                await self.notify(f"🛑 Trading safety stop: the account is {1 - nav / peak:.1%} below its high. "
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
        by_name = {}
        for t in mine:
            by_name.setdefault(t["instrument"], []).append(t)
        units = {n: sum(float(t["currentUnits"]) for t in ts) for n, ts in by_name.items()}
        # Gone without the agent closing it: the stop loss was hit (or a person closed it).
        blocked = set(st.get("blocked", [])) | (set(st.get("held", [])) - set(units))
        for t in others:                            # leave markets with a manual trade alone
            closes.pop(t["instrument"], None)
        steps = {n: 10.0 ** -specs[n]["tradeUnitsPrecision"] for n in names}
        plan = make_plan(closes, units, blocked, equity, value, shares(self.wanted), self.size, steps)

        # Whatever cannot be done now (market closed, wide spread, error) is retried at the
        # next step; the day is finished once everything went through.
        lines, waiting, held = [], False, set(units)
        told = st.get("told", {})
        told = set(told.get("names", [])) if told.get("day") == day else set()

        def problem(name, text):
            nonlocal waiting
            waiting = True
            log.warning("%s: %s", name, text)
            if name not in told:
                told.add(name)
                lines.append(f"Could not trade {name}, will retry: {text}")

        def remember():
            self.save(held=sorted(held), blocked=sorted(plan.blocked))

        remember()
        for n in plan.close + plan.resize:
            if not prices[n].get("tradeable"):
                waiting = True
                continue
            try:
                pl = 0.0
                for t in by_name[n]:
                    pl += float((await self.broker.close(t["id"]))["pl"])
                held.discard(n)
                remember()
                lines.append(f"⚪ {'Closed' if n in plan.close else 'Resizing'} {n}: {pl:+.2f}")
            except BrokerError as e:
                problem(n, e)
        for o in plan.open:
            n, p = o.instrument, prices[o.instrument]
            if n in held or not p.get("tradeable"):
                waiting = True
                continue
            bid, ask = float(p["bids"][0]["price"]), float(p["asks"][0]["price"])
            if ask - bid > ask * 0.003 or abs(ask / closes[n][-1] - 1) > 0.05:
                waiting = True
                log.info("%s: spread too wide or price moved too far, waiting", n)
                continue
            amount = fmt_units(o.units, specs[n]["tradeUnitsPrecision"])
            if float(amount) < float(specs[n]["minimumTradeSize"]):
                log.info("%s: account too small for this market", n)
                continue
            stop = fmt(ask * (1 - STOP), specs[n]["displayPrecision"])
            try:
                fill = await self.broker.open(n, amount, stop)
                held.add(n)
                remember()
                lines.append(f"🟢 Bought {n}: {amount} at {fill['price']}, emergency stop {stop}")
            except BrokerError as e:
                problem(n, e)
        self.save(told={"day": day, "names": sorted(told)}, **({} if waiting else {"day": day}))
        if lines:
            await self.notify("Trading agent (DEMO)\n\n" + "\n".join(lines)
                              + f"\n\nAccount value: {equity:,.2f}")

    async def close_all(self):
        mine, _ = await self.broker.trades()
        failed = []
        for t in mine:
            try:
                await self.broker.close(t["id"])
                # Closed on purpose, so it must not look like a stop-out later.
                self.save(held=[n for n in self.state().get("held", []) if n != t["instrument"]])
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
            return "Trading agent paused. Open trades keep their stop losses. /fxresume to continue."
        if cmd == "/fxcloseall":
            self.save(paused=True)
            _, text = await self.close_all()
            return text + "\nTrading agent paused. /fxresume to continue."
        if cmd == "/fxresume":
            nav = float((await self.broker.summary())["NAV"])
            self.save(paused=False, tripped=False, peak=nav, day=None)
            return f"Trading agent running (DEMO). The safety stop now counts from {nav:,.2f}."
        acc = await self.broker.summary()
        mine, _ = await self.broker.trades()
        offered = set(self.wanted) & set(await self.broker.instruments())
        st = self.state()
        lines = [f"Trading agent: DEMO, {'PAUSED' if st.get('paused') else 'running'}",
                 f"Account value: {float(acc['NAV']):,.2f} {acc['currency']}",
                 f"Open trades: {len(mine)}",
                 f"Markets offered by your account: {len(offered)} of {len(self.wanted)}"]
        for t in mine:
            side = "Buy" if float(t["currentUnits"]) > 0 else "Sell"
            lines.append(f"{side} {t['instrument']}: {float(t['unrealizedPL']):+.2f}, "
                         f"stop {t.get('stopLossOrder', {}).get('price', 'MISSING')}")
        return "\n".join(lines)
