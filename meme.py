"""
AURIX: Solana meme coin bot with PRETEND MONEY. Finds coins of any age on DexScreener and
GeckoTerminal and fills its pretend trades at live Jupiter quotes, so pool fees and price impact
are the real ones. No real orders: this file contains no wallet and no way to place one.
Runs inside bot.py when MEME_BOT=1. See README.md.

Five accounts of $100 are compared (see RULES), $10 per trade. LUCK buys safe coins at random: a
strategy that does not beat LUCK has found nothing. Before every buy a coin must pass RugCheck, and
Jupiter must offer nearly the full price for selling it straight back.
"""
import asyncio
import logging
import random
import time
from datetime import datetime, timezone

log = logging.getLogger("meme")

DEX, GECKO = "https://api.dexscreener.com", "https://api.geckoterminal.com/api/v2"
RUGCHECK, JUPITER = "https://api.rugcheck.xyz/v1/tokens", "https://api.jup.ag/swap/v2/order"
USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
SOL = "So11111111111111111111111111111111111111112"
SEARCHES = ("pump", "dog", "cat", "pepe", "inu", "trump", "ai", "elon", "frog", "moon", "baby", "bonk")
NOT_MEMES = {"SOL", "WSOL", "USDC", "USDT", "WETH", "ETH", "WBTC", "CBBTC", "USD1", "DAI", "JITOSOL", "MSOL", "JUPSOL",
             "USDS", "PYUSD", "EURC", "FDUSD", "USDE", "JLP"}
START, SLOTS, STAKE = 100.0, 10, 10.0
NETWORK = 0.03              # $ per swap for the Solana network (an estimate; Jupiter's quote has the other fees)
MAX_ROUND_TRIP = 0.03       # skip a coin that loses more than this when bought and sold straight away
DAY_STOP = 0.10             # an account down this much since midnight UTC buys nothing more that day
PROOF = 200                 # closed trades before a result is worth looking at
MAX_WATCH = 1500
REST = 3600                 # seconds before the same coin may be bought again
GONE = 1800                 # a coin that cannot be priced or sold for this long counts as worthless
CHECKS = 10                 # RugCheck questions per round, so the free service does not block the bot
QUOTE_GAP = 2.1             # seconds between Jupiter questions (free limit: one every two seconds)
BUYS = 4                    # new coins quoted per round


# ---------------------------------------------------------------------------
# Rules (no network)
# ---------------------------------------------------------------------------
def coin(pair):
    """The parts of a DexScreener pair that are used, or None if it cannot be traded."""
    try:
        t, change, volume = pair.get("txns", {}).get("m5", {}), pair.get("priceChange", {}), pair.get("volume", {})
        c = {"id": pair["baseToken"]["address"], "pair": pair["pairAddress"], "name": pair["baseToken"]["symbol"][:15],
             "price": float(pair["priceUsd"]), "pool": float(pair["liquidity"]["usd"]),
             "born": pair.get("pairCreatedAt", 0) / 1000, "m5": change.get("m5", 0), "h1": change.get("h1", 0),
             "h6": change.get("h6", 0), "h24": change.get("h24", 0), "volume": volume.get("h1", 0),
             "day": volume.get("h24", 0), "cap": pair.get("marketCap") or pair.get("fdv") or 0, "buys": t.get("buys", 0), "sells": t.get("sells", 0)}
    except (KeyError, TypeError, ValueError):
        return None
    return c if pair.get("chainId") == "solana" and c["price"] > 0 and c["pool"] > 0 else None


def basic(c, now):
    """Every strategy needs this: enough money to get out again, and people really selling."""
    return (c["name"].upper() not in NOT_MEMES and c["pool"] >= 50_000 and c["volume"] >= 5_000
            and now - c["born"] >= 3600 and c["sells"] >= 3 and c["buys"] >= 3)


def rising(c, now):
    return (basic(c, now) and 5 <= c["h1"] <= 30 and c["m5"] > 0 and c["buys"] >= 1.2 * c["sells"]
            and c["volume"] > 1.5 * c["day"] / 24)


def big(c, now):
    return basic(c, now) and c["pool"] >= 300_000 and 2 <= c["h1"] <= 30 and c["m5"] > 0 and c["buys"] > c["sells"]


def climb(c, now):
    return basic(c, now) and 10 <= c["h24"] <= 100 and c["h6"] > 0 and c["h1"] > 0


def dip(c, now):
    """Up on the day, but fell at least 10% in the last 15 minutes."""
    return basic(c, now) and c["h24"] > 20 and -60 <= c.get("m15", 0) < -10


def luck(c, now):
    return basic(c, now) and random.random() < 0.02


# account: (when to buy, take profit, stop loss, sell this far below the best price); shares of the stake
RULES = {"rising": (rising, None, 0.15, 0.20), "big": (big, 0.10, 0.10, None), "climb": (climb, None, 0.15, 0.20),
         "dip": (dip, 0.30, 0.15, None), "luck": (luck, None, 0.15, 0.20)}
TEXT = {"rising": "coins going up fast", "big": "rising coins with big pools", "climb": "slow steady climbers",
        "dip": "sudden dips in coins that are up on the day", "luck": "random safe coins, for comparison"}


def safe(d):
    """RugCheck summary: nothing marked as danger, and most of the pool's money locked."""
    return not any(x.get("level") == "danger" for x in d.get("risks") or []) and (d.get("lpLockedPct") or 0) >= 50


class Account:
    """Pretend money. `d` is plain data so it can be stored as JSON."""

    def __init__(self, d=None):
        self.d = d or {"cash": START, "pos": {}, "sold": {}, "wins": 0, "losses": 0, "won": 0.0, "lost": 0.0,
                       "best": 0.0, "log": [], "since": None, "day": None, "morning": START}

    @staticmethod
    def worth(p):
        """What selling should bring now: the first selling quote, moved by the price since then."""
        return p["back"] * p["price"] / p["paid_price"]

    def value(self):
        return self.d["cash"] + sum(map(self.worth, self.d["pos"].values()))

    def open_profit(self):
        return sum(self.worth(p) - STAKE for p in self.d["pos"].values())

    def can_buy(self, key, now):
        d, today = self.d, now // 86400
        if d["day"] != today:
            d.update(day=today, morning=self.value())
        d["sold"] = {k: t for k, t in d["sold"].items() if now - t < REST}
        return (key not in d["pos"] and key not in d["sold"] and len(d["pos"]) < SLOTS and d["cash"] >= STAKE
                and self.value() > d["morning"] * (1 - DAY_STOP))

    def buy(self, c, units, back, now):
        """units: raw coins received for STAKE. back: dollars Jupiter offers for them right away."""
        self.d["cash"] -= STAKE
        self.d["pos"][c["id"]] = {"name": c["name"], "pair": c["pair"], "units": units, "back": back,
                                  "paid_price": c["price"], "price": c["price"], "best": c["price"], "at": now, "seen": now}

    def update(self, coins, now):
        for key, p in self.d["pos"].items():
            c = coins.get(key)
            # Only the pool it was bought in counts: another pool of the same coin can show any price.
            price = c and (c.get("pools", {}).get(p["pair"]) or (c["pair"] == p["pair"] and c["price"]))
            if price:
                p.update(price=price, seen=now, best=max(p["best"], price))

    def to_sell(self, rule, now):
        _, take, stop, trail = rule
        out = []
        for key, p in self.d["pos"].items():
            gain = self.worth(p) / STAKE - 1
            if (p.get("stuck") or now - p["seen"] > GONE or gain <= -stop or (take and gain >= take)
                    or (trail and p["price"] <= p["best"] * (1 - trail))):
                out.append(key)
        return out

    def sell(self, key, got, now):
        """got: dollars received, or None when nobody would buy. Then it is tried again until GONE."""
        d, p = self.d, self.d["pos"][key]
        if got is None:
            p.setdefault("stuck", now)
            if now - p["stuck"] < GONE:
                return
            got = 0.0
        del d["pos"][key]
        pl = got - STAKE
        d["cash"] += got
        d["wins" if pl > 0 else "losses"] += 1
        d["won" if pl > 0 else "lost"] += pl
        d["best"] = max(d["best"], pl)
        d["sold"][key] = now
        d["log"] = (d["log"] + [[now, p["name"], round(pl, 2)]])[-10:]


# ---------------------------------------------------------------------------
# Bot
# ---------------------------------------------------------------------------
class MemeBot:
    """db needs get_json/set_json; notify is an async function(text)."""
    KEY = "aurix"

    def __init__(self, http, db, notify):
        self.http, self.db, self.notify = http, db, notify
        self.watch = {}                     # coin address -> last time it was found or looked alive
        self.turn = self.checked = self.refused = 0
        self.verdicts = {}                  # coin address -> (time, safe)
        self.next_quote = 0.0
        self.past = {}                      # coin address -> [(time, pool address, price)] of the last 20 minutes
        st = self.db.get_json(self.KEY) or {}
        self.accounts = {n: Account(st.get(n)) for n in RULES}
        self.reported = st.get("reported")

    def save(self):
        self.db.set_json(self.KEY, {**{n: a.d for n, a in self.accounts.items()}, "reported": self.reported})

    async def get(self, url, **params):
        """None when the site fails or says to slow down: the next round tries again."""
        try:
            async with self.http.get(url, params=params) as r:
                if r.status != 200:
                    log.info("%s: %s", url, r.status)
                    return None
                return await r.json()
        except Exception as e:
            log.info("%s: %s", url, type(e).__name__)
            return None

    async def quote_turn(self):
        """Waits until Jupiter may be asked again."""
        await asyncio.sleep(max(self.next_quote - time.monotonic(), 0))
        self.next_quote = time.monotonic() + QUOTE_GAP

    async def quote(self, sell, buy, amount):
        """Raw units Jupiter would pay right now, or None."""
        await self.quote_turn()
        d = await self.get(JUPITER, inputMint=sell, outputMint=buy, amount=str(int(amount)))
        try:
            return int(d["outAmount"]) or None
        except (KeyError, TypeError, ValueError):
            return None

    async def discover(self, now):
        """Look for coins: advertised, trending, brand new, and by name (which finds old ones)."""
        self.turn += 1
        net, page = f"{GECKO}/networks/solana", self.turn % 5 + 1
        dex = await asyncio.gather(
            *(self.get(f"{DEX}/{p}") for p in ("token-profiles/latest/v1", "token-boosts/latest/v1",
                                              "token-boosts/top/v1", "community-takeovers/latest/v1")),
            self.get(f"{DEX}/latest/dex/search", q=SEARCHES[self.turn % len(SEARCHES)]))
        gecko = await asyncio.gather(self.get(f"{net}/trending_pools", page=page, duration="1h"),
                                     self.get(f"{net}/new_pools", page=page),
                                     self.get(f"{net}/pools", page=page, sort="h24_volume_usd_desc"))
        found = [x["tokenAddress"] for rows in dex[:4] for x in rows or [] if x["chainId"] == "solana"]
        found += [x["baseToken"]["address"] for x in (dex[4] or {}).get("pairs") or [] if x["chainId"] == "solana"]
        for rows in gecko:
            found += [x["relationships"]["base_token"]["data"]["id"].split("_", 1)[1] for x in (rows or {}).get("data") or []]
        self.watch.update(dict.fromkeys(found, now))

    async def prices(self, now):
        """{address: coin} for every coin on the watch list and every coin owned."""
        held = {k for a in self.accounts.values() for k in a.d["pos"]}
        if len(self.watch) > MAX_WATCH:
            self.watch = dict(sorted(self.watch.items(), key=lambda x: -x[1])[:MAX_WATCH])
        ids = list(held | set(self.watch))
        known = set(ids)
        gate = asyncio.Semaphore(8)

        async def one(some):
            async with gate:
                return await self.get(f"{DEX}/tokens/v1/solana/{','.join(some)}") or []
        out, pools = {}, {}
        for rows in await asyncio.gather(*(one(ids[i:i + 30]) for i in range(0, len(ids), 30))):
            for c in filter(None, map(coin, rows)):
                key = c["id"]
                if key not in known:
                    continue
                if key in held:
                    pools.setdefault(key, {})[c["pair"]] = c["price"]
                if key not in out or c["pool"] > out[key]["pool"]:
                    out[key] = c                # new buys use the biggest pool
        for key, seen in pools.items():
            out[key]["pools"] = seen
        for key, c in out.items():
            if c["pool"] >= 10_000 and c["volume"] >= 1_000:
                self.watch[key] = now           # still alive: keep watching
        return out

    def remember(self, coins, now):
        """Sets coin["m15"]: percent change over 15 minutes, which DexScreener does not give."""
        self.past = {k: v for k, v in self.past.items() if now - v[-1][0] < 1200}
        for key, c in coins.items():
            rows = [x for x in self.past.get(key, []) if now - x[0] <= 1200 and x[1] == c["pair"]]
            before = [x for x in rows if now - x[0] >= 840]
            if before:
                c["m15"] = (c["price"] / before[-1][2] - 1) * 100
            self.past[key] = rows + [(now, c["pair"], c["price"])]

    async def scam_check(self, keys, now):
        """The coins of `keys` that RugCheck calls safe. No answer = not safe, asked again later."""
        self.verdicts = {k: v for k, v in self.verdicts.items() if now - v[0] < (3600 if v[1] else 900)}

        async def one(key):
            d = await self.get(f"{RUGCHECK}/{key}/report/summary")
            if d:
                self.verdicts[key] = (now, safe(d))
        await asyncio.gather(*(one(k) for k in [k for k in keys if k not in self.verdicts][:CHECKS]))
        return [k for k in keys if self.verdicts.get(k, (0, False))[1]]

    async def sell_round(self, accounts, now):
        for name, a in accounts.items():
            for key in a.to_sell(RULES[name], now):
                got = await self.quote(key, USDC, a.d["pos"][key]["units"])
                if got is None and not await self.quote(SOL, USDC, 1e9):
                    return                      # Jupiter itself is down, the coin may be fine
                a.sell(key, got and max(got / 1e6 - NETWORK, 0), now)

    async def buy_round(self, accounts, coins, now):
        want = {}                               # coin address -> accounts that want it
        for name, a in accounts.items():
            for key, c in coins.items():
                if RULES[name][0](c, now) and a.can_buy(key, now):
                    want.setdefault(key, []).append(a)
        keys = await self.scam_check(sorted(want, key=lambda k: -coins[k]["volume"]), now)
        for key in random.sample(keys, min(BUYS, len(keys))):
            units = await self.quote(USDC, key, (STAKE - NETWORK) * 1e6)
            back = units and await self.quote(key, USDC, units)
            back = (back or 0) / 1e6 - NETWORK
            if back < STAKE * (1 - MAX_ROUND_TRIP):
                if units:
                    self.refused += 1
                    self.verdicts[key] = (now, False)       # cannot be sold again for a fair price
                continue
            for a in want[key]:
                if a.can_buy(key, now):
                    a.buy(coins[key], units, back, now)

    async def step(self, now=None, discover=True):
        now = now or time.time()
        accounts = self.accounts                # /memereset may replace them while we wait for quotes
        if discover:
            await self.discover(now)
        coins = await self.prices(now)
        self.checked = len(coins)
        self.remember(coins, now)
        for a in accounts.values():
            a.d["since"] = a.d["since"] or now
        if coins:                               # nothing at all = the site is down, not the coins
            for a in accounts.values():
                a.update(coins, now)
            await self.sell_round(accounts, now)
            await self.buy_round(accounts, coins, now)
        today = datetime.fromtimestamp(now, timezone.utc)
        due = today.hour >= 19 and self.reported != today.strftime("%Y-%m-%d")
        if due:
            self.reported = today.strftime("%Y-%m-%d")
        self.save()
        if due:
            await self.notify(self.report(now))
        return coins

    def report(self, now=None):
        now = now or time.time()
        out = ["🤖 AURIX (PRETEND MONEY, $100 per account)", f"Solana coins checked just now: {self.checked}",
               f"Scam check: {sum(v[1] for v in self.verdicts.values())} passed, "
               f"{sum(not v[1] for v in self.verdicts.values())} refused"]
        luck_total = self.accounts["luck"].value() - START
        for name, a in self.accounts.items():
            d, total = a.d, a.value() - START
            hours = max((now - (d["since"] or now)) / 3600, 0)
            n = d["wins"] + d["losses"]
            out += ["", f"{'✅' if total > 0 else '❌' if total < 0 else '⚪'} {name.upper()} ({TEXT[name]})",
                    f"Total: {total:+,.2f} $ in {hours / 24:.1f} days"
                    + (f", {total / hours * 24:+,.2f} $ per day" if hours >= 24 else ""),
                    f"Closed: {d['wins']} won ({d['won']:+,.2f} $), {d['losses']} lost ({d['lost']:+,.2f} $)",
                    f"Still open: {len(d['pos'])} coins ({a.open_profit():+,.2f} $)"]
            if name != "luck":
                proven = n >= PROOF and total > max(luck_total, 0) and total - d["best"] > 0
                out.append("Looks real so far" if proven else f"Not proven ({n} of {PROOF} trades)" if n < PROOF
                           else "Not proven: loses, no better than luck, or one lucky coin")
            if d["log"]:
                out.append("Last sales: " + ", ".join(f"{c} {pl:+.2f}" for _, c, pl in d["log"][-5:]))
        return "\n".join(out)

    def command(self, cmd):
        """/meme and /memereset (admins only, checked by the bot)."""
        if cmd == "/memereset":
            self.accounts = {n: Account() for n in RULES}
            self.save()
            return "All pretend accounts start again at $100."
        return self.report()

    async def loop(self):
        odd = False
        while True:
            began = time.time()
            odd = not odd
            try:
                await self.step(discover=odd)       # new coins every minute, prices twice a minute
            except Exception:
                log.exception("meme step failed")
            await asyncio.sleep(max(30 - (time.time() - began), 1))
