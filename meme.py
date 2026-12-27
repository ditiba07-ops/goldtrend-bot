"""
Meme coin bot with PRETEND MONEY. Real live Binance prices, no real orders: this file
contains no way to place one. Runs inside bot.py when MEME_BOT=1. See README.md.

Two accounts of $10,000 run side by side so they can be compared fairly:
  FAST  20 slots of $500. Every minute: sell anything that is $5 up (or $50 down) after
        costs, then buy different coins, the biggest fallers of the last 15 minutes.
  SLOW  20 slots of $500. Every hour: buy a coin at a new 14-day high, and sell it at a
        new 7-day low. Winners are left to run.
"""
import asyncio
import json
import logging
import time
from collections import deque
from datetime import datetime, timezone

log = logging.getLogger("meme")

API = "https://data-api.binance.vision/api/v3"
COINS = ("DOGE SHIB PEPE WIF BONK FLOKI BOME MEME NEIRO TURBO DOGS ACT PENGU TRUMP CATI PEOPLE 1000SATS 1000CAT "
         "1MBABYDOGE 1000CHEEMS MUBARAK BROCCOLI714 TST BANANAS31 HMSTR LUNC PUMP TUT GIGGLE NOT ORDI").split()
START, SLOTS, STAKE = 10_000.0, 20, 500.0
FEE = 0.001                 # Binance fee, each way
SLIP = 0.0005               # orders move the price a little: these coins have thin order books
TAKE, STOP = 5.0, 50.0      # dollars per trade, after costs
LOOK = 15                   # minutes
REST = 8                    # a coin sold by FAST waits until this many others were sold
HIGH, LOW = 336, 168        # hours


class Account:
    """Pretend money. `d` is plain data so it can be stored as JSON."""

    def __init__(self, d=None):
        self.d = d or {"cash": START, "pos": {}, "sold": [], "wins": 0, "losses": 0, "won": 0.0, "lost": 0.0,
                       "costs": 0.0, "log": [], "since": None}

    def buy(self, coin, ask, now):
        d = self.d
        if coin in d["pos"] or len(d["pos"]) >= SLOTS or d["cash"] < STAKE:
            return False
        price = ask * (1 + SLIP)
        d["cash"] -= STAKE
        d["costs"] += STAKE * FEE
        d["pos"][coin] = {"units": STAKE * (1 - FEE) / price, "at": now, "bid": ask}
        return True

    @staticmethod
    def worth(p, bid):
        return p["units"] * bid * (1 - SLIP) * (1 - FEE)

    def sell(self, coin, bid, now):
        d = self.d
        p = d["pos"].pop(coin)
        got = self.worth(p, bid)
        pl = got - STAKE
        d["cash"] += got
        d["costs"] += got * FEE
        d["wins" if pl > 0 else "losses"] += 1
        d["won" if pl > 0 else "lost"] += pl
        d["sold"] = (d["sold"] + [coin])[-REST:]
        d["log"] = (d["log"] + [[now, coin, round(pl, 2)]])[-10:]

    def mark(self, bids):
        """Remember the last seen price, so a coin that stops trading still has one."""
        for coin, p in self.d["pos"].items():
            if bids.get(coin):
                p["bid"] = bids[coin]

    def open_profit(self):
        return sum(self.worth(p, p["bid"]) - STAKE for p in self.d["pos"].values())

    def value(self):
        return self.d["cash"] + sum(self.worth(p, p["bid"]) for p in self.d["pos"].values())


def fast(acc, quotes, before, now):
    """quotes: {coin: (bid, ask)}; before: {coin: bid 15 minutes ago}"""
    for coin in list(acc.d["pos"]):
        if coin in quotes:
            pl = acc.worth(acc.d["pos"][coin], quotes[coin][0]) - STAKE
            if pl >= TAKE or pl <= -STOP:
                acc.sell(coin, quotes[coin][0], now)
    move = {c: q[0] / before[c] - 1 for c, q in quotes.items() if before.get(c)}
    for coin in sorted(move, key=move.get):
        if move[coin] >= 0:
            break
        if coin not in acc.d["sold"]:
            acc.buy(coin, quotes[coin][1], now)


def slow(acc, quotes, hours, now):
    """hours: {coin: closed hourly prices, oldest first}"""
    for coin, h in hours.items():
        if coin not in quotes or len(h) <= HIGH:
            continue
        if coin in acc.d["pos"]:
            if h[-1] < min(h[-1 - LOW:-1]):
                acc.sell(coin, quotes[coin][0], now)
        elif h[-1] > max(h[-1 - HIGH:-1]):
            acc.buy(coin, quotes[coin][1], now)


class MemeBot:
    """db needs get_json/set_json; notify is an async function(text)."""
    KEY = "meme"

    def __init__(self, http, db, notify):
        self.http, self.db, self.notify = http, db, notify
        self.past = deque(maxlen=LOOK + 1)          # (minute, bids)
        self.coins, self.listed = [], 0
        self.hour = None
        self.load()

    def load(self):
        st = self.db.get_json(self.KEY) or {}
        self.accounts = {n: Account(st.get(n)) for n in ("fast", "slow")}
        self.reported = st.get("reported")

    def save(self):
        self.db.set_json(self.KEY, {**{n: a.d for n, a in self.accounts.items()}, "reported": self.reported})

    async def get(self, path, **params):
        async with self.http.get(f"{API}/{path}", params=params) as r:
            r.raise_for_status()
            return await r.json()

    async def quotes(self, now):
        if now - self.listed > 86400 or not self.coins:     # which of the coins trade today
            rows = await self.get("ticker/bookTicker")
            live = {r["symbol"] for r in rows if float(r["bidPrice"]) > 0}
            self.coins, self.listed = [c for c in COINS if c + "USDT" in live], now
        try:
            rows = await self.get("ticker/bookTicker",
                                  symbols=json.dumps([c + "USDT" for c in self.coins], separators=(",", ":")))
        except Exception:
            self.coins = []                                 # maybe one was removed: look again
            raise
        q = {r["symbol"][:-4]: (float(r["bidPrice"]), float(r["askPrice"])) for r in rows}
        return {c: (b, a) for c, (b, a) in q.items() if b > 0 and a / b < 1.01}

    async def hourly(self, now):
        async def one(c):
            rows = await self.get("klines", symbol=c + "USDT", interval="1h", limit=HIGH + 2)
            return c, [float(k[4]) for k in rows if k[6] < now * 1000]
        out = {}
        for i in range(0, len(self.coins), 8):
            out.update(await asyncio.gather(*(one(c) for c in self.coins[i:i + 8])))
        return out

    async def step(self, now=None):
        now = now or time.time()
        quotes = await self.quotes(now)
        bids = {c: q[0] for c, q in quotes.items()}
        minute = int(now // 60)
        while self.past and minute - self.past[0][0] > LOOK + 2:
            self.past.popleft()
        before = self.past[0][1] if self.past and minute - self.past[0][0] >= LOOK - 1 else {}
        hour = int(now // 3600)
        hours = await self.hourly(now) if hour != self.hour else None
        for a in self.accounts.values():
            a.d["since"] = a.d["since"] or now
        # No waiting from here to save(), so a command can never see half a step.
        fast(self.accounts["fast"], quotes, before, now)
        if hours:
            slow(self.accounts["slow"], quotes, hours, now)
            self.hour = hour
        for a in self.accounts.values():
            a.mark(bids)
        self.past.append((minute, bids))
        today = datetime.fromtimestamp(now, timezone.utc)
        due = today.hour >= 19 and self.reported != today.strftime("%Y-%m-%d")
        if due:
            self.reported = today.strftime("%Y-%m-%d")
        self.save()
        if due:
            await self.notify(self.report(now))

    def report(self, now=None):
        now = now or time.time()
        out = ["🎮 Meme coin bot (PRETEND MONEY)"]
        for name, a in self.accounts.items():
            d, total = a.d, a.value() - START
            days = max((now - (d["since"] or now)) / 86400, 0)
            n = d["wins"] + d["losses"]
            out += ["", f"{'✅' if total > 0 else '❌' if total < 0 else '⚪'} {name.upper()}: {total:+,.2f} $ in total",
                    f"Account: ${a.value():,.2f} (started with ${START:,.0f}, {days:.1f} days ago)",
                    f"Average per day: {total / days:+,.2f} $" if days >= 1 else "Average per day: after the first day",
                    f"Closed: {d['wins']} won ({d['won']:+,.2f} $), {d['losses']} lost ({d['lost']:+,.2f} $)"
                    + (f", {d['wins'] / n:.0%} won" if n else ""),
                    f"Still open: {len(d['pos'])} coins ({a.open_profit():+,.2f} $)",
                    f"Fees paid: {d['costs']:,.2f} $"]
            if d["log"]:
                out.append("Last sales: " + ", ".join(f"{c} {pl:+.2f}" for _, c, pl in d["log"][-5:]))
        return "\n".join(out)

    def command(self, cmd):
        """/meme and /memereset (admins only, checked by the bot)."""
        if cmd == "/memereset":
            self.accounts = {n: Account() for n in self.accounts}
            self.hour = None
            self.save()
            return "Both pretend accounts start again at $10,000."
        return self.report()

    async def loop(self):
        while True:
            try:
                await self.step()
            except Exception:
                log.exception("meme step failed")
            await asyncio.sleep(60 - time.time() % 60)
