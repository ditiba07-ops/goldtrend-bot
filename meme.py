"""
Meme coin bot with PRETEND MONEY. Finds coins of any age on DexScreener and GeckoTerminal
(Solana, Base, BSC) and trades their real live prices. No real orders: this file contains
no wallet and no way to place one. Runs inside bot.py when MEME_BOT=1. See README.md.

Every half minute each coin it knows is checked. It buys $100 of a coin (up to 100 coins) if
the pool is big enough, people are both buying and selling, and the coin passes a scam check
(RugCheck for Solana, GoPlus for Base and BSC). Four accounts of $10,000 are compared: three buy
rising coins and sell differently, DIP buys sudden crashes for the bounce (see RULES).
"""
import asyncio
import logging
import time
from datetime import datetime, timezone

log = logging.getLogger("meme")

DEX, GECKO = "https://api.dexscreener.com", "https://api.geckoterminal.com/api/v2"
CHAINS = {"solana": "solana", "base": "base", "bsc": "bsc"}         # DexScreener name: GeckoTerminal name
SEARCHES = ("pump", "dog", "cat", "pepe", "inu", "trump", "ai", "elon", "frog", "moon", "baby", "bonk")
NOT_MEMES = {"SOL", "WSOL", "USDC", "USDT", "WETH", "ETH", "WBTC", "CBBTC", "BTCB", "WBNB", "BNB", "USD1", "DAI",
             "JITOSOL", "MSOL", "JUPSOL", "CBETH", "WSTETH", "USDS", "PYUSD", "EURC", "FDUSD", "USDE", "JLP"}
START, SLOTS, STAKE = 10_000.0, 100, 100.0
FEE = 0.01                  # pool fee + network fee, each way (an estimate; price impact comes on top)
MAX_WATCH = 1500
REST = 3600                 # seconds before the same coin may be bought again
GONE = 1800                 # a coin without any price for this long counts as worthless
RUGCHECK, GOPLUS = "https://api.rugcheck.xyz/v1/tokens", "https://api.gopluslabs.io/api/v1/token_security"
GOPLUS_CHAIN = {"bsc": 56, "base": 8453}
CHECKS = 10                 # scam checks per round, so the free services do not block the bot


# ---------------------------------------------------------------------------
# Rules (no network)
# ---------------------------------------------------------------------------
def coin_id(chain, address):
    """Base and BSC addresses mean the same in capitals or not; Solana's do not."""
    return f"{chain}:{address if chain == 'solana' else address.lower()}"


def coin(pair):
    """The parts of a DexScreener pair that are used, or None if it cannot be traded."""
    try:
        t = pair.get("txns", {}).get("m5", {})
        c = {"id": coin_id(pair["chainId"], pair["baseToken"]["address"]), "pair": pair["pairAddress"],
             "name": pair["baseToken"]["symbol"][:15], "price": float(pair["priceUsd"]),
             "pool": float(pair["liquidity"]["usd"]), "born": pair.get("pairCreatedAt", 0) / 1000,
             "m5": pair.get("priceChange", {}).get("m5", 0), "h1": pair.get("priceChange", {}).get("h1", 0),
             "volume": pair.get("volume", {}).get("h1", 0),
             "day": pair.get("volume", {}).get("h24", 0), "buys": t.get("buys", 0), "sells": t.get("sells", 0)}
    except (KeyError, TypeError, ValueError):
        return None
    return c if c["price"] > 0 and c["pool"] > 0 else None


def good(c, now):
    return (c["name"].upper() not in NOT_MEMES
            and c["pool"] >= 20_000 and c["volume"] >= 5_000        # enough money to get out again
            and now - c["born"] >= 900                              # the first minutes are mostly scams
            and c["sells"] >= 3 and c["buys"] + c["sells"] >= 10    # nobody selling = maybe nobody can
            and c["buys"] >= 1.2 * c["sells"]
            and 1 <= c["m5"] <= 30 and c["h1"] > 0)


def dip(c, now):
    """A bigger, busy coin that fell 20% in five minutes."""
    return (c["name"].upper() not in NOT_MEMES and c["pool"] >= 70_000 and c.get("day", 0) >= 500_000
            and now - c["born"] >= 900 and c["sells"] >= 3 and c["buys"] >= 3 and -60 <= c["m5"] <= -20)


# account: (when to buy, take profit $, stop loss $, sell when this share below its best price)
RULES = {"quick": (good, 5, 5, None), "patient": (good, 5, 10, None), "runner": (good, None, 10, 0.15),
         "dip": (dip, 10, 40, None)}


def safe_solana(d):
    """RugCheck summary: nothing marked as danger, and most of the pool's money locked."""
    return not any(x.get("level") == "danger" for x in d.get("risks") or []) and (d.get("lpLockedPct") or 0) >= 50


def safe_evm(d):
    """GoPlus answer for one coin. Anything unknown counts as unsafe."""
    try:
        people = [float(h["percent"]) for h in d["holders"] if not h["is_contract"]
                  and h["address"].lower() not in ("0x000000000000000000000000000000000000dead", "0x" + "0" * 40)]
        return (d["is_honeypot"] == "0" and d["is_open_source"] == "1" and d["is_mintable"] == "0"
                and d["hidden_owner"] == "0" and d["transfer_pausable"] == "0"
                and float(d["buy_tax"]) <= 0.05 and float(d["sell_tax"]) <= 0.05
                and int(d["holder_count"]) >= 200 and max(people, default=0) <= 0.2)
    except (KeyError, TypeError, ValueError):
        return False


def units_for(usd, c):
    """Coins received for usd. Buying moves the price: half the pool is on the other side."""
    usd *= 1 - FEE
    return usd / c["price"] * (c["pool"] / 2) / (c["pool"] / 2 + usd)


def cash_for(units, price, pool):
    v = units * price
    return v * (pool / 2) / (pool / 2 + v) * (1 - FEE) if v else 0.0


class Account:
    """Pretend money. `d` is plain data so it can be stored as JSON."""

    def __init__(self, d=None):
        self.d = d or {"cash": START, "pos": {}, "sold": {}, "wins": 0, "losses": 0, "won": 0.0, "lost": 0.0,
                       "log": [], "since": None}

    @staticmethod
    def worth(p):
        return cash_for(p["units"], p["price"], p["pool"])

    def buy(self, c, now):
        d = self.d
        if (c["id"] in d["pos"] or len(d["pos"]) >= SLOTS or d["cash"] < STAKE
                or now - d["sold"].get(c["id"], 0) < REST):
            return
        d["cash"] -= STAKE
        d["pos"][c["id"]] = {"name": c["name"], "pair": c["pair"], "units": units_for(STAKE, c), "price": c["price"],
                             "pool": c["pool"], "best": c["price"], "at": now, "seen": now}

    def sell(self, key, now):
        d = self.d
        p = d["pos"].pop(key)
        got = self.worth(p)
        pl = got - STAKE
        d["cash"] += got
        d["wins" if pl > 0 else "losses"] += 1
        d["won" if pl > 0 else "lost"] += pl
        d["sold"][key] = now
        d["log"] = (d["log"] + [[now, p["name"], round(pl, 2)]])[-10:]

    def step(self, coins, rule, now):
        """coins: {id: coin} seen just now. First sell, then buy the strongest safe ones."""
        wants, take, stop, trail = rule
        for key, p in list(self.d["pos"].items()):
            c = coins.get(key)
            # Only the pool it was bought in counts: another pool of the same coin can show any price.
            now_at = c and (c.get("pools", {}).get(p["pair"]) or (c["pair"] == p["pair"] and (c["price"], c["pool"])))
            if now_at:
                p.update(price=now_at[0], pool=now_at[1], seen=now, best=max(p["best"], now_at[0]))
            elif now - p["seen"] > GONE:
                p.update(price=0.0)
                self.sell(key, now)
                continue
            else:
                continue
            pl = self.worth(p) - STAKE
            if ((take and pl >= take) or pl <= -stop
                    or (trail and p["price"] <= p["best"] * (1 - trail))):
                self.sell(key, now)
        for c in sorted((c for c in coins.values() if c.get("safe") and wants(c, now)), key=lambda c: -c["buys"] / c["sells"]):
            self.buy(c, now)
        self.d["sold"] = {k: t for k, t in self.d["sold"].items() if now - t < REST}

    def open_profit(self):
        return sum(self.worth(p) - STAKE for p in self.d["pos"].values())

    def value(self):
        return self.d["cash"] + sum(self.worth(p) for p in self.d["pos"].values())


# ---------------------------------------------------------------------------
# Bot
# ---------------------------------------------------------------------------
class MemeBot:
    """db needs get_json/set_json; notify is an async function(text)."""
    KEY = "meme_dex"

    def __init__(self, http, db, notify):
        self.http, self.db, self.notify = http, db, notify
        self.watch = {}                     # coin id -> last time it was found or looked alive
        self.turn = 0
        self.checked = 0
        self.verdicts = {}                  # coin id -> (time, safe)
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

    async def discover(self, now):
        """Look for coins: advertised, trending, brand new, and by name (which finds old ones)."""
        self.turn += 1
        chain = list(CHAINS)[self.turn % len(CHAINS)]
        net = f"{GECKO}/networks/{CHAINS[chain]}"
        page = self.turn // len(CHAINS) % 5 + 1
        dex = await asyncio.gather(
            *(self.get(f"{DEX}/{p}") for p in ("token-profiles/latest/v1", "token-boosts/latest/v1",
                                              "token-boosts/top/v1", "community-takeovers/latest/v1")),
            self.get(f"{DEX}/latest/dex/search", q=SEARCHES[self.turn % len(SEARCHES)]))
        gecko = await asyncio.gather(self.get(f"{net}/trending_pools", page=page, duration="1h"),
                                     self.get(f"{net}/new_pools", page=page),
                                     self.get(f"{net}/pools", page=page, sort="h24_volume_usd_desc"))
        found = [(x["chainId"], x["tokenAddress"]) for rows in dex[:4] for x in rows or []]
        found += [(x["chainId"], x["baseToken"]["address"]) for x in (dex[4] or {}).get("pairs") or []]
        for rows in gecko:
            for x in (rows or {}).get("data") or []:
                found.append((chain, x["relationships"]["base_token"]["data"]["id"].split("_", 1)[1]))
        for c, address in found:
            if c in CHAINS:
                self.watch[coin_id(c, address)] = now

    async def prices(self, now):
        """{id: coin} for every coin on the watch list and every coin owned."""
        held = {k: 1 for a in self.accounts.values() for k in a.d["pos"]}
        if len(self.watch) > MAX_WATCH:
            self.watch = dict(sorted(self.watch.items(), key=lambda x: -x[1])[:MAX_WATCH])
        jobs = []
        for chain in CHAINS:
            ids = [k.split(":", 1)[1] for k in {**held, **self.watch} if k.startswith(chain + ":")]
            jobs += [(chain, ids[i:i + 30]) for i in range(0, len(ids), 30)]
        gate = asyncio.Semaphore(8)

        async def one(chain, ids):
            async with gate:
                return await self.get(f"{DEX}/tokens/v1/{chain}/{','.join(ids)}") or []
        known = {**held, **self.watch}
        out, pools = {}, {}
        for rows in await asyncio.gather(*(one(*j) for j in jobs)):
            for c in filter(None, map(coin, rows)):
                key = c["id"]
                if key not in known:
                    continue
                if key in held:
                    pools.setdefault(key, {})[c["pair"]] = (c["price"], c["pool"])
                if key not in out or c["pool"] > out[key]["pool"]:
                    out[key] = c                # new buys use the biggest pool
        for key, seen in pools.items():
            out[key]["pools"] = seen
        for key, c in out.items():
            if c["pool"] >= 10_000 and c["volume"] >= 1_000:
                self.watch[key] = now           # still alive: keep watching
        return out

    async def scam_check(self, coins, now):
        """Sets coin["safe"] for coins an account wants to buy. No answer = not safe, ask again later."""
        self.verdicts = {k: v for k, v in self.verdicts.items() if now - v[0] < (3600 if v[1] else 900)}
        want = [c for c in coins.values() if good(c, now) or dip(c, now)]

        async def one(c):
            chain, address = c["id"].split(":", 1)
            if chain == "solana":
                d = await self.get(f"{RUGCHECK}/{address}/report/summary")
                ok = safe_solana(d) if d else None
            else:
                d = await self.get(f"{GOPLUS}/{GOPLUS_CHAIN[chain]}", contract_addresses=address)
                d = {k.lower(): v for k, v in ((d or {}).get("result") or {}).items()}.get(address)
                ok = safe_evm(d) if d else None
            if ok is not None:
                self.verdicts[c["id"]] = (now, ok)
        await asyncio.gather(*(one(c) for c in [c for c in want if c["id"] not in self.verdicts][:CHECKS]))
        for c in want:
            c["safe"] = self.verdicts.get(c["id"], (0, None))[1]

    async def step(self, now=None, discover=True):
        now = now or time.time()
        if discover:
            await self.discover(now)
        coins = await self.prices(now)
        self.checked = len(coins)
        await self.scam_check(coins, now)
        # No waiting from here to save(), so a command can never see half a step.
        for name, a in self.accounts.items():
            a.d["since"] = a.d["since"] or now
            if coins:
                a.step(coins, RULES[name], now)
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
        out = ["🎮 Meme coin bot (PRETEND MONEY)", f"Coins checked just now: {self.checked}",
               f"Scam check: {sum(v[1] for v in self.verdicts.values())} passed, "
               f"{sum(not v[1] for v in self.verdicts.values())} refused"]
        text = {"quick": "sells at +$5 or -$5", "patient": "sells at +$5 or -$10",
                "runner": "lets winners run, sells at -$10 or 15% below the best price",
                "dip": "buys a 20% crash, sells at +$10 or -$40"}
        for name, a in self.accounts.items():
            d, total = a.d, a.value() - START
            hours = max((now - (d["since"] or now)) / 3600, 0)
            n = d["wins"] + d["losses"]
            out += ["", f"{'✅' if total > 0 else '❌' if total < 0 else '⚪'} {name.upper()} ({text[name]})",
                    f"Total: {total:+,.2f} $ in {hours / 24:.1f} days"
                    + (f", {total / hours * 24:+,.2f} $ per day" if hours >= 24 else ""),
                    f"Closed: {d['wins']} won ({d['won']:+,.2f} $), {d['losses']} lost ({d['lost']:+,.2f} $)"
                    + (f", {d['wins'] / n:.0%} won" if n else ""),
                    f"Still open: {len(d['pos'])} coins ({a.open_profit():+,.2f} $)"]
            if d["log"]:
                out.append("Last sales: " + ", ".join(f"{c} {pl:+.2f}" for _, c, pl in d["log"][-5:]))
        return "\n".join(out)

    def command(self, cmd):
        """/meme and /memereset (admins only, checked by the bot)."""
        if cmd == "/memereset":
            self.accounts = {n: Account() for n in RULES}
            self.save()
            return "All pretend accounts start again at $10,000."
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
