"""
HUNTER: buys at most one Solana meme coin at a time, five a day, and only when real people talk about it on X.
It starts with pretend money. An admin turns on REAL MONEY with "/huntreal YES"; that needs SOLANA_KEY.
Runs inside bot.py unless HUNT=0. See README.md. It has not been shown to make money.

A coin must pass: price rules (early), RugCheck, real people on X (crowd), and a fair price for selling it
straight back. All amounts are in SOL, because that is what the wallet holds.
"""
import asyncio
import base64
import json
import logging
import re
import time
from datetime import datetime, timezone

from aiohttp import ClientTimeout
from solders.keypair import Keypair
from solders.message import to_bytes_versioned
from solders.transaction import VersionedTransaction

from meme import GONE, JUPITER, MAX_ROUND_TRIP, SOL, USDC, MemeBot, basic

log = logging.getLogger("hunter")

EXECUTE = "https://api.jup.ag/swap/v2/execute"
TWITTER = "https://api.getanyapi.com/v1/run/twitter.search?max_cost_usd=0.002"
RPC = "https://api.mainnet-beta.solana.com"
# From a test of 792 versions, see README. TAKE can be changed with /hunttake.
TAKE, STOP, HOLD = 0.15, 0.25, 48 * 3600
SHARE = 0.5                 # part of the wallet used for one coin
MAX_TRADE = 25.0            # dollars, however much is in the wallet
MIN_TRADE = 3.0             # dollars; below this the fixed costs are too big
PRETEND = 10.0              # dollars in the pretend wallet
BUYS_A_DAY = 5
TOTAL_STOP = 0.30           # real money: no more buying after losing this part of the start amount
SEARCHES_A_DAY = 100        # paid X searches
FREE_SEARCHES = 12          # without a key: AnyAPI allows about 13 free ones a day
SPOT = 3600                 # seconds between searches for coins people post on X (only with a key)
SPOT_QUERY = "(solana OR memecoin) pump min_faves:5 -filter:replies"
ASK_AGAIN = 2 * 3600        # seconds before the same coin is looked up on X again
REST = 7 * 86400            # seconds before the same coin may be bought again
PEOPLE = 5                  # different real people in the last six hours
EXTRA = 0.01                # SOL a buy may cost on top of the coin itself (network, account rent)
LANDED = 150                # seconds after which an unconfirmed buy can no longer happen
LAMPORTS = 1_000_000_000

ADDRESS = re.compile(r"\b[1-9A-HJ-NP-Za-km-z]{32,44}\b")
ADVERT = re.compile(r"\bdm\b|\bjoin\b|\bvip\b|\balpha\b|\btg\b|telegram|\bmy\b.{0,20}\bcalls?\b|early call|\b\d+(\.\d+)?x\b"
                    r"|live ?stream|\blive\b|\bclaim\b|rewards?\b|allocation|\bvote\b|giveaway|airdrop|new listing"
                    r"|premium|\bpump ?fun\b", re.I)


# ---------------------------------------------------------------------------
# Rules (no network)
# ---------------------------------------------------------------------------
def early(c, now):
    """Up on the day but in a small dip, not already gone. A value far above the pool's money is typical of fake coins."""
    return (basic(c, now) and now - c["born"] >= 6 * 3600 and 0 < c["cap"] <= 50 * c["pool"] and 5 <= c["h24"] <= 150
            and c["h6"] > 0 and -15 <= c["h1"] <= -3 and c["m5"] > -5)


def crowd(tweets, now):
    """(people in the last 3 hours, people in the 3 hours before): different older accounts, no adverts or copies."""
    seen, texts, new, old = set(), set(), set(), set()
    for t in tweets:
        try:
            who, text, age = t["authorUsername"], t["text"], now - t["createdUtc"]
            real = (t["authorFollowers"] or 0) >= 100 and now - (t["authorCreatedUtc"] or now) > 180 * 86400
        except (KeyError, TypeError):
            continue
        plain = " ".join(re.sub(r"https?://\S+|\b\w{32,}\b", "", text).lower().split())
        if not real or ADVERT.search(text) or (plain and plain in texts):
            continue
        texts.add(plain)
        if age < 6 * 3600 and who not in seen:
            seen.add(who)
            (new if age < 3 * 3600 else old).add(who)
    return len(new), len(old)


def interested(new, old):
    return new + old >= PEOPLE and new >= old


def read_key(text):
    """The wallet from its private key (as Phantom exports it). The error never contains the key."""
    try:
        text = text.strip()
        return Keypair.from_bytes(bytes(json.loads(text))) if text.startswith("[") else Keypair.from_base58_string(text)
    except Exception:
        raise ValueError("SOLANA_KEY is not a valid private key") from None


def sign(transaction, key):
    """Adds our signature to Jupiter's transaction (a market maker may still have to add theirs)."""
    tx = VersionedTransaction.from_bytes(base64.b64decode(transaction))
    signers = tx.message.account_keys[:tx.message.header.num_required_signatures]
    signatures = list(tx.signatures)
    signatures[signers.index(key.pubkey())] = key.sign_message(to_bytes_versioned(tx.message))
    return base64.b64encode(bytes(VersionedTransaction.populate(tx.message, signatures))).decode()


def ledger():
    return {"wins": 0, "losses": 0, "pl": 0.0, "log": []}


# ---------------------------------------------------------------------------
# Bot
# ---------------------------------------------------------------------------
class Hunter(MemeBot):
    """Uses MemeBot's coin search, prices, scam check and quotes; the accounts are replaced by one wallet."""
    KEY = "hunter"

    def __init__(self, http, db, notify, key="", twitter="", rpc=""):
        super().__init__(http, db, notify)
        self.accounts = {}
        self.key = read_key(key) if key else None
        self.twitter, self.rpc_url = (twitter or "").strip(), rpc or RPC
        self.looked = "not yet"
        self.s = {"mode": "pretend", "want": None, "paused": False, "pos": None, "pending": None, "cash": None,
                  "start": None, "since_pl": 0.0, "pretend": ledger(), "real": ledger(), "day": None, "buys": 0,
                  "searches": 0, "spotted": 0, "take": TAKE, "told": [], "asked": {}, "sold": {}, "reported": None, "usd": None,
                  **(db.get_json(self.KEY) or {})}
        if self.real and not self.key:
            raise ValueError("it was trading real money, but SOLANA_KEY is missing")

    def save(self):
        self.db.set_json(self.KEY, self.s)

    @property
    def real(self):
        return self.s["mode"] == "real"

    @property
    def searches(self):
        return SEARCHES_A_DAY if self.twitter else FREE_SEARCHES

    async def tell_once(self, what, text):
        """At most once a day for the same subject."""
        if what not in self.s["told"]:
            self.s["told"].append(what)
            self.save()
            await self.notify(text)

    # -- network ------------------------------------------------------------
    async def post(self, what, url, body, headers=None):
        """(status, answer); (0, None) when there was no usable answer. `url` can hold a key, so it is not logged."""
        try:
            async with self.http.post(url, json=body, headers=headers or {}, timeout=ClientTimeout(total=60)) as r:
                return r.status, await r.json(content_type=None)
        except Exception as e:
            log.info("%s: %s", what, type(e).__name__)
            return 0, None

    async def rpc(self, method, *params):
        _, d = await self.post(method, self.rpc_url, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        return d.get("result") if isinstance(d, dict) else None

    async def wallet(self):
        """SOL that can be used, or None if unknown."""
        if not self.real:
            return self.s["cash"]
        d = await self.rpc("getBalance", str(self.key.pubkey()), {"commitment": "confirmed"})
        return d["value"] / LAMPORTS if d else None

    async def owned(self, coin):
        """Raw units of a coin in the real wallet, or None if unknown."""
        d = await self.rpc("getTokenAccountsByOwner", str(self.key.pubkey()), {"mint": coin},
                           {"encoding": "jsonParsed", "commitment": "confirmed"})
        try:
            return sum(int(a["account"]["data"]["parsed"]["info"]["tokenAmount"]["amount"]) for a in d["value"])
        except (KeyError, TypeError, ValueError):
            return None

    async def spot(self, now):
        """Adds coins that people post on X to the watch list. They must still pass every check."""
        if not self.twitter or now - self.s["spotted"] < SPOT or self.s["searches"] >= self.searches:
            return
        self.s["spotted"] = now
        for t in await self.tweets(SPOT_QUERY) or []:
            text = t.get("text") or ""
            if not ADVERT.search(text):
                self.watch.update(dict.fromkeys(ADDRESS.findall(text), now))

    async def tweets(self, query):
        """The newest tweets for a search, or None. For one coin, search its exact address: fake coins copy names."""
        self.s["searches"] += 1
        self.save()
        status, d = await self.post("twitter", TWITTER, {"query": query, "queryType": "Latest"},
                                    {"Authorization": f"Bearer {self.twitter}"} if self.twitter
                                    else {"X-Anyapi-Keyless": "1"})
        if not self.twitter and status in (401, 402, 403, 429):
            await self.tell_once("twitter", "🐦 HUNTER used up today's free X searches. It buys nothing more until tomorrow. "
                                            "Add ANYAPI_KEY for more searches.")
            self.s["searches"] = FREE_SEARCHES
        elif status in (401, 402, 403):
            await self.tell_once("twitter", "🐦 HUNTER cannot search X: " + (
                "the money on your AnyAPI account is used up." if status == 402 else "ANYAPI_KEY was refused.")
                + " It buys nothing until this is fixed.")
        try:
            return d["output"]["data"]["items"] or [] if status == 200 else None
        except (KeyError, TypeError):
            return None

    # -- trading ------------------------------------------------------------
    async def order(self, sell, buy, amount):
        """A ready transaction from Jupiter for the real wallet, checked against what was asked."""
        await self.quote_turn()
        d = await self.get(JUPITER, inputMint=sell, outputMint=buy, amount=str(int(amount)), taker=str(self.key.pubkey()))
        try:
            good = (d["transaction"] and d["requestId"] and d["inputMint"] == sell and d["outputMint"] == buy
                    and int(d["inAmount"]) == int(amount) and int(d["outAmount"]) > 0)
        except (KeyError, TypeError, ValueError):
            good = False
        if not good:
            log.info("no order: %s", (d or {}).get("errorMessage"))
        return d if good else None

    async def harmless(self, transaction, lamports):
        """Solana's own trial run: the buy works, and the wallet loses only the amount asked plus small costs."""
        me = str(self.key.pubkey())
        before = await self.rpc("getBalance", me, {"commitment": "confirmed"})
        d = await self.rpc("simulateTransaction", transaction,
                           {"encoding": "base64", "sigVerify": False, "replaceRecentBlockhash": True,
                            "commitment": "confirmed", "accounts": {"encoding": "base64", "addresses": [me]}})
        try:
            v = d["value"]
            return v["err"] is None and before["value"] - v["accounts"][0]["lamports"] <= lamports + EXTRA * LAMPORTS
        except (KeyError, TypeError, IndexError):
            return False

    async def send(self, order, pending):
        """Signs and sends. What we are doing is saved first, so a restart in between cannot lose or repeat it."""
        fees = sum(order.get(k) or 0 for k in ("signatureFeeLamports", "prioritizationFeeLamports", "rentFeeLamports"))
        self.s["pending"] = {**pending, "in": int(order["inAmount"]), "out": int(order["outAmount"]), "fees": fees,
                             "at": time.time()}
        signed = sign(order["transaction"], self.key)
        self.save()
        _, d = await self.post("execute", EXECUTE, {"signedTransaction": signed, "requestId": order["requestId"]})
        if isinstance(d, dict) and d.get("status") == "Success":
            self.s["pending"].update({"in": int(d.get("totalInputAmount") or order["inAmount"]),
                                      "out": int(d.get("totalOutputAmount") or order["outAmount"])})
            await self.finish()
        else:
            log.warning("order not confirmed: %s", isinstance(d, dict) and (d.get("code"), d.get("error")))
            self.save()

    async def finish(self):
        """The pending order went through."""
        d = self.s["pending"]
        self.s["pending"] = None
        if d["kind"] == "buy":
            await self.bought(d["coin"], d["out"], d["in"] / LAMPORTS, d["fees"] / LAMPORTS)
        else:
            await self.closed((d["out"] - d["fees"]) / LAMPORTS)

    async def settle(self, now):
        """An order without a clear answer: the wallet shows what happened. True when it is decided."""
        d = self.s["pending"]
        have = await self.owned(d["id"])
        if have is None:
            return False
        if d["kind"] == "buy":
            if have > d["before"]:
                d["out"] = have - d["before"]
                await self.finish()
            elif now - d["at"] > LANDED:
                self.s["pending"] = None        # it can no longer happen
            else:
                return False
        elif have < d["before"]:
            await self.finish()
        else:
            self.s["pending"] = None            # not sold: manage() tries again (it cannot sell twice)
            p = self.s["pos"]
            p["tries"] = p.get("tries", 0) + 1
            if p["tries"] == 5:
                await self.notify(f"⚠️ HUNTER tried 5 times to sell {p['name']} and it did not work. It keeps trying. "
                                  "You can also sell it yourself in your wallet app.")
        self.save()
        return True

    async def bought(self, c, units, paid, costs):
        s = self.s
        s["buys"] += 1
        s["sold"][c["id"]] = time.time()
        s["pos"] = {"id": c["id"], "name": c["name"], "units": units, "paid": paid, "costs": costs, "value": paid,
                    "at": time.time(), "real": self.real, "why": c["why"]}
        if not self.real:
            s["cash"] -= paid + costs
        self.save()
        await self.notify(f"{self.label()}\n🟢 Bought {c['name']} for {self.money(paid)}\n\nWhy: {c['why']}\n\n"
                          f"It sells at +{s['take']:.0%}, at -{STOP:.0%}, or after {HOLD // 3600} hours. A sudden crash can lose "
                          f"more.\nhttps://dexscreener.com/solana/{c['id']}")

    async def closed(self, got):
        """got: SOL received after costs."""
        s, p = self.s, self.s["pos"]
        book, pl = s["real" if p["real"] else "pretend"], got - p["paid"] - p["costs"]
        book["wins" if pl > 0 else "losses"] += 1
        book["pl"] += pl
        book["log"] = (book["log"] + [[time.time(), p["name"], round(pl, 6)]])[-10:]
        s["pos"] = None
        s["sold"][p["id"]] = time.time()
        if not p["real"]:
            s["cash"] += got
        self.save()
        await self.notify(f"{self.label(p['real'])}\n{'✅ Won' if pl > 0 else '❌ Lost'} {self.money(abs(pl))} on {p['name']}\n"
                          f"All closed trades together: {self.money(book['pl'], True)}")
        if p["real"] and book["pl"] - s["since_pl"] <= -TOTAL_STOP * (s["start"] or 0) and not s["paused"]:
            s["paused"] = True
            self.save()
            await self.notify(f"🛑 HUNTER stopped buying: it has lost {TOTAL_STOP:.0%} of the money it started with. "
                              "It will not buy again unless you send /huntreal YES.")

    async def manage(self, now):
        """Sell the open coin when it is time. The value is what Jupiter pays for it right now."""
        p, units = self.s["pos"], self.s["pos"]["units"]
        have = None
        if p["real"]:
            have = await self.owned(p["id"])
            if have == 0 and now - p["at"] > LANDED:
                p["empty"] = p.get("empty", 0) + 1
                if p["empty"] >= 3:             # sold by hand, or a sale that arrived late
                    await self.notify(f"{p['name']} is no longer in the wallet. I count it at its last known value.")
                    await self.closed(p["value"])
                return
            p["empty"] = 0
            units = min(units, have) if have else units
        got = await self.quote(p["id"], SOL, units)
        if got is None:
            if not await self.quote(SOL, USDC, LAMPORTS):
                return                          # Jupiter itself is down, the coin may be fine
            p.setdefault("stuck", now)
            if now - p["stuck"] > (86400 if p["real"] else GONE):
                await self.closed(0.0)
            elif now - p["stuck"] > 600:
                await self.tell_once("stuck" + p["id"], f"⚠️ Nobody buys {p['name']} right now. HUNTER keeps trying to sell it.")
            return
        p.pop("stuck", None)
        p["value"], p["checked"] = got / LAMPORTS, now
        gain = p["value"] / p["paid"] - 1
        if not (gain >= self.s["take"] or gain <= -STOP or now - p["at"] > HOLD or p.get("sell")):
            return
        if not p["real"]:
            await self.closed(p["value"])
            return
        order = await self.order(p["id"], SOL, units)
        if order:
            await self.send(order, {"kind": "sell", "id": p["id"], "before": units if have is None else have})

    async def choose(self, coins, now):
        """The coin most real people talk about, among those that pass every check; or None."""
        s = self.s
        fit = [k for k, c in coins.items() if early(c, now) and k not in s["sold"]]
        good = await self.scam_check(sorted(fit, key=lambda k: -coins[k]["volume"]), now)
        best = []
        for key in good:
            if key in s["asked"] or s["searches"] >= self.searches:
                continue
            tweets = await self.tweets(key)
            if tweets is None:
                s["asked"][key] = now - ASK_AGAIN + 600     # the search failed: this coin again in ten minutes
                break
            s["asked"][key] = now
            new, old = crowd(tweets, now)
            if interested(new, old):
                best.append((new + old, key))
        self.looked = (f"{len(coins)} coins seen, {len(fit)} with a good price pattern, {len(good)} of them passed the "
                       f"scam check, {len(best)} with real people talking on X")
        if not best:
            return None
        people, key = max(best)
        c = coins[key]
        return {**c, "why": f"{people} different real people wrote about it on X in 6 hours, it is up {c['h24']:.0f}% in a "
                            f"day but dipped {-c['h1']:.0f}% in the last hour, ${c['pool']:,.0f} in the pool, scam check passed"}

    async def buy(self, c, now):
        have = await self.wallet()
        if have is None:
            return
        sol = min(have * SHARE, MAX_TRADE / self.s["usd"])
        if sol * self.s["usd"] < MIN_TRADE:
            await self.tell_once("small", f"HUNTER found {c['name']}, but the wallet has only {self.money(have)}. "
                                          f"It needs at least ${MIN_TRADE / SHARE:.0f}.")
            return
        lamports = int(sol * LAMPORTS)
        units = await self.quote(SOL, c["id"], lamports)
        back = units and await self.quote(c["id"], SOL, units)
        if not back or back < lamports * (1 - MAX_ROUND_TRIP):
            self.looked += f"; {c['name']} refused, it cannot be sold back for a fair price"
            return
        if not self.real:
            await self.bought(c, units, sol, 0.001)     # about the account rent and network cost of a real buy
            return
        before = await self.owned(c["id"])
        order = before is not None and await self.order(SOL, c["id"], lamports)
        if not order or int(order["outAmount"]) < units * (1 - MAX_ROUND_TRIP):
            return
        if not await self.harmless(order["transaction"], lamports):
            self.looked += f"; {c['name']} refused, the trial run of the buy failed"
            return
        if not self.s["paused"]:                        # /huntstop may have come in the meantime
            await self.send(order, {"kind": "buy", "id": c["id"], "coin": c, "before": before})

    async def step(self, now=None, discover=True):
        now, s = now or time.time(), self.s
        today = datetime.fromtimestamp(now, timezone.utc)
        if s["day"] != today.strftime("%Y-%m-%d"):
            s.update(day=today.strftime("%Y-%m-%d"), buys=0, searches=0, told=[])
        s["asked"] = {k: t for k, t in s["asked"].items() if now - t < ASK_AGAIN}
        s["sold"] = {k: t for k, t in s["sold"].items() if now - t < REST}
        if s["pending"] and not await self.settle(now):
            return
        if s["want"]:
            if s["pos"] and not s["pos"]["real"]:
                s["pos"] = None                 # a pretend coin; real ones are never dropped
            s.update(mode="real", paused=False, start=s["want"], since_pl=s["real"]["pl"], want=None)
        if s["pos"]:
            await self.manage(now)
        elif not s["paused"] and s["buys"] < BUYS_A_DAY:
            usd = await self.quote(SOL, USDC, LAMPORTS)
            s["usd"] = usd / 1e6 if usd else s["usd"]
            if usd and (self.twitter or not self.real):     # real money never depends on the free searches
                if s["cash"] is None:
                    s["cash"] = PRETEND / s["usd"]
                if discover:
                    await self.discover(now)
                    await self.spot(now)
                c = await self.choose(await self.prices(now), now)
                if c and not s["paused"] and not s["want"]:
                    await self.buy(c, now)
        due = today.hour >= 19 and s["reported"] != s["day"]
        if due:
            s["reported"] = s["day"]
        self.save()
        if due:
            await self.notify(await self.report())

    # -- Telegram -----------------------------------------------------------
    def label(self, real=None):
        return "🎯 HUNTER " + ("💰 REAL MONEY" if (self.real if real is None else real) else "(pretend money)")

    def money(self, sol, sign=False):
        usd = self.s["usd"]
        return f"{sol:{'+' if sign else ''}.4f} SOL" + (f" (about ${sol * usd:{'+' if sign else ''},.2f})" if usd else "")

    async def report(self):
        s, book = self.s, self.s[self.s["mode"]]
        have, p = await self.wallet(), s["pos"]
        out = [self.label(), "Buying is stopped" if s["paused"] else "Not buying: add ANYAPI_KEY so it can search X"
               if self.real and not self.twitter else f"Holding {p['name']}, looks for the next coin after selling it" if p
               else "Looking for coins", ""]
        out.append("Wallet: " + ("unknown right now" if have is None else self.money(have)))
        if self.real:
            out.append(f"Address: {self.key.pubkey()}")
        if p:
            out.append(f"Open: {p['name']}, bought for {self.money(p['paid'])}, now {p['value'] / p['paid'] - 1:+.1%}"
                       + (" (nobody buys it right now)" if p.get("stuck") else ""))
            if p.get("checked"):
                out.append(f"Price checked at {datetime.fromtimestamp(p['checked'], timezone.utc):%H:%M:%S} UTC")
        out.append(f"Sells at: +{s['take']:.0%} or -{STOP:.0%}")
        if s["pending"]:
            out.append("An order is being checked.")
        out += [f"Closed: {book['wins']} won, {book['losses']} lost, together {self.money(book['pl'], True)}",
                f"Today: {s['buys']} of {BUYS_A_DAY} buys, {s['searches']} of {self.searches} X searches",
                f"Last look: {self.looked}"]
        if book["log"]:
            out.append("Last sales: " + ", ".join(f"{n} {self.money(pl, True)}" for _, n, pl in book["log"][-5:]))
        return "\n".join(out)

    async def public(self):
        """The report for the web page. Real money and the wallet are never shown there."""
        return "HUNTER uses real money now. Send /hunt to the bot in Telegram." if self.real else await self.report()

    def buttons(self):
        p = self.s["pos"]
        sell = [[{"text": f"💵 Sell {p['name']} now", "callback_data": f"hunt:/huntsell:{p['id']}"}]] if p else []
        return sell + [
            [{"text": f"{'✓ ' if round(self.s['take'] * 100) == n else ''}Sell at +{n}%", "callback_data": f"hunt:/hunttake:{n}"}
             for n in (10, 20, 30)]]

    async def command(self, cmd, args=()):
        """/hunt, /hunttake 10, /huntsell, /huntstop, /huntreal YES (admins only, checked by the bot)."""
        s = self.s
        if cmd == "/huntstop":
            s.update(paused=True, want=None)
            self.save()
            return "Stopped: no new buys. An open coin is still watched and sold. /huntsell sells it now."
        if cmd == "/huntsell":
            if not s["pos"] or args and args[0] != s["pos"]["id"]:      # a button belongs to one coin
                return "That coin is already sold." if args else "There is no open coin."
            s["pos"]["sell"] = True
            self.save()
            return f"Selling {s['pos']['name']} within about a minute."
        if cmd == "/hunttake":
            try:
                percent = float(args[0].strip("+%"))
            except (IndexError, ValueError):
                percent = 0
            if not 3 <= percent <= 500:
                return f"It sells at +{s['take']:.0%} now. To change it, send for example: /hunttake 10 (from 3 to 500)"
            s["take"] = percent / 100
            self.save()
            return f"OK. From now on it sells when a coin is up {percent:g}%, also the open one. The stop stays at -{STOP:.0%}."
        if cmd == "/huntreal":
            if not self.key or not self.twitter:
                return "First add SOLANA_KEY and ANYAPI_KEY in Railway. See README."
            d = await self.rpc("getBalance", str(self.key.pubkey()), {"commitment": "confirmed"})
            if not d:
                return "I cannot read the wallet right now. Try again in a minute."
            have = d["value"] / LAMPORTS
            if not have:
                return f"The wallet is empty. Send SOL to {self.key.pubkey()} first."
            if list(args) != ["YES"]:
                return (f"⚠️ This trades with REAL MONEY from the wallet {self.key.pubkey()}, which has {self.money(have)}.\n"
                        "This bot has not been shown to make money, and you can lose all of it. One coin gets half of the "
                        f"wallet, at most ${MAX_TRADE:.0f}. It stops buying after losing {TOTAL_STOP:.0%}.\n\n"
                        "To start, send: /huntreal YES")
            s["want"] = have
            self.save()
            return "💰 Real money is ON. You get a message for every buy and sale. /huntstop stops it."
        return await self.report()

    async def loop(self):
        try:
            await self.notify(f"{self.label()} is running. Send /hunt any time to see if it wins or loses.")
        except Exception:                       # a failed message must never stop the bot
            log.exception("start message failed")
        await asyncio.sleep(60)                 # after an update the old copy of the bot may still be finishing
        await super().loop()
