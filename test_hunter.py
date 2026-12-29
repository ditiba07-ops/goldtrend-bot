"""python -m pytest test_hunter.py"""
import asyncio
import base64
import json

import pytest
from solders.hash import Hash
from solders.keypair import Keypair
from solders.message import MessageV0, to_bytes_versioned
from solders.signature import Signature
from solders.system_program import TransferParams, transfer
from solders.transaction import VersionedTransaction

import hunter
from hunter import EXTRA, LAMPORTS, LANDED, Hunter, crowd, early, interested, read_key, sign
from meme import JUPITER, SOL, USDC

T = 1_800_000_000
KEY = Keypair()


def c(name="A", **kw):
    return {"id": name, "pair": "p" + name, "name": name, "price": 1.0, "pool": 1e5, "cap": 1e6, "born": T - 1e6, "m5": 1,
            "h1": -5, "h6": 5, "h24": 40, "volume": 1e5, "day": 6e5, "buys": 30, "sells": 10, **kw}


def tweet(who, text=None, hours=1, followers=500, days=900):
    return {"authorUsername": who, "text": text or f"{who} likes this one", "createdUtc": T - hours * 3600,
            "authorFollowers": followers, "authorCreatedUtc": T - days * 86400}


def transaction():
    msg = MessageV0.try_compile(KEY.pubkey(), [transfer(TransferParams(from_pubkey=KEY.pubkey(), to_pubkey=KEY.pubkey(),
                                                                       lamports=1))], [], Hash.default())
    return base64.b64encode(bytes(VersionedTransaction.populate(msg, [Signature.default()]))).decode()


class DB(dict):
    def get_json(self, k):
        return json.loads(self[k]) if k in self else None

    def set_json(self, k, v):
        self[k] = json.dumps(v)


class World(Hunter):
    """One SOL is $100; the coin is worth `rate` raw units per lamport."""

    def __init__(self, db=None, real=True, sol=0.1):
        self.sent, self.said = [], []
        self.sol, self.coins, self.rate, self.down, self.landing = int(sol * LAMPORTS), {}, 2.0, False, "Success"
        self.crowd = [tweet(f"p{i}") for i in range(6)]
        self.drain, self.sellable, self.blind = 0, True, False

        async def notify(text):
            self.said.append(text)
        super().__init__(None, db if db is not None else DB(), notify, str(KEY), "tw")
        if real and not self.real:
            self.s["want"] = sol

    async def quote_turn(self):
        pass

    async def discover(self, now):
        pass

    async def prices(self, now):
        return {"A": c()}

    async def scam_check(self, keys, now):
        return keys

    async def get(self, url, **q):
        assert url == JUPITER
        if self.down:
            return None
        n, sell, buy = int(q["amount"]), q["inputMint"], q["outputMint"]
        if (sell, buy) == (SOL, USDC):
            out = n // 10
        elif sell == SOL:
            out = int(n * self.rate)
        else:
            out = int(n / self.rate * 0.99) if self.sellable else 0
        return {"inputMint": sell, "outputMint": buy, "inAmount": str(n), "outAmount": str(out), "requestId": "r",
                "transaction": transaction() if "taker" in q else None, "signatureFeeLamports": 5000}

    def land(self, q):
        buying = q["kind"] == "buy"
        self.sol += -q["in"] if buying else q["out"]
        self.coins["A"] = self.coins.get("A", 0) + (q["out"] if buying else -q["in"])

    async def post(self, what, url, body, headers=None):
        if what == "twitter":
            self.asked = getattr(self, "asked", []) + [body["query"]]
            return 200, {"output": {"data": {"items": self.crowd}}}
        if what == "execute":
            q = self.db.get_json("hunter")["pending"]       # must be stored before the order is sent
            tx = VersionedTransaction.from_bytes(base64.b64decode(body["signedTransaction"]))
            assert tx.signatures[0].verify(KEY.pubkey(), to_bytes_versioned(tx.message))
            self.sent.append(q["kind"])
            if self.landing in ("Success", "silent"):
                self.land(q)
            return (200, {"status": "Success"}) if self.landing == "Success" else (0, None)
        if self.blind:
            return 0, None
        if what == "getBalance":
            r = {"value": self.sol}
        elif what == "getTokenAccountsByOwner":
            n = self.coins.get(body["params"][1]["mint"], 0)
            r = {"value": [{"account": {"data": {"parsed": {"info": {"tokenAmount": {"amount": str(n)}}}}}}]}
        else:
            r = {"value": {"err": None, "accounts": [{"lamports": self.sol - 50_000_000 - self.drain}]}}
        return 200, {"result": r}


def run(b, *times):
    async def go():
        for t in times:
            await b.step(t)
    asyncio.run(go())


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    monkeypatch.setattr(hunter.time, "time", lambda: T)


@pytest.mark.parametrize("bad", [{"cap": 1e7}, {"cap": 0}, {"h24": 900}, {"h24": -78}, {"h1": -33}, {"h1": 5}, {"h6": -1},
                                 {"m5": -20}, {"born": T - 7200}, {"pool": 9000}])
def test_only_early_and_honest_looking_coins(bad):
    assert early(c(), T) and not early(c(**bad), T)


def test_crowd_counts_people_not_adverts():
    good = [tweet("a"), tweet("a", "again"), tweet("b", hours=4), tweet("c", hours=9)]
    bad = [tweet("x", "15.3X on my $HUSS call!"), tweet("y", "DM me to join"), tweet("z", followers=5), tweet("w", days=20),
           tweet("copy", "a likes this one https://t.co/zz"), {"text": None}, {}]
    assert crowd(good + bad, T) == (1, 1)
    assert interested(3, 2) and not interested(2, 3) and not interested(2, 2)


def test_key_never_shows_up_in_errors():
    assert read_key(f" {KEY} ") == KEY and read_key(json.dumps(list(bytes(KEY)))) == KEY
    with pytest.raises(ValueError) as e:
        read_key(str(KEY)[:-4])
    assert str(KEY)[:10] not in str(e.value) and e.value.__cause__ is None


def test_does_not_sign_for_another_wallet():
    with pytest.raises(ValueError):
        sign(transaction(), Keypair())


def test_real_win():
    b = World()
    run(b, T)
    assert b.sent == ["buy"] and b.s["pos"]["paid"] == pytest.approx(0.05) and "REAL MONEY" in b.said[0]
    run(b, T + 30)
    assert b.sent == ["buy"]                    # one coin at a time, and no reason to sell yet
    b.rate = 1.4
    run(b, T + 60)
    assert b.sent == ["buy", "sell"] and b.s["real"]["wins"] == 1 and b.coins["A"] == 0 and "Won" in b.said[-1]
    run(b, T + 90)
    assert b.sent == ["buy", "sell"]            # not the same coin again


@pytest.mark.parametrize("change", [{"rate": 3.0}, {"sell": True}, {"late": True}])
def test_other_reasons_to_sell(change):
    b = World()
    run(b, T)
    b.rate = change.get("rate", 2.0)
    if change.get("sell"):
        asyncio.run(b.command("/huntsell"))
    run(b, T + (49 * 3600 if change.get("late") else 60))
    assert b.sent == ["buy", "sell"] and b.s["real"]["losses"] == 1


def test_unclear_buy_is_never_repeated():
    b = World()
    b.landing = "silent"                        # it went through, but the answer got lost and the bot restarts
    run(b, T)
    assert b.s["pending"] and not b.s["pos"]
    again = World(b.db)
    again.sol, again.coins = b.sol, b.coins
    again.blind = True
    run(again, T + 30)
    assert again.s["pending"] and not again.sent
    again.blind = False
    run(again, T + 60)
    assert again.s["pos"]["units"] == 100_000_000 and not again.s["pending"] and not again.sent


def test_failed_buy_waits_until_it_cannot_happen():
    b = World()
    b.landing = "lost"
    run(b, T, T + 30, T + LANDED - 1)
    assert b.sent == ["buy"] and b.s["pending"]
    run(b, T + LANDED + 1)
    assert b.sent == ["buy"] and not b.s["pending"] and not b.s["pos"]


def test_failed_sale_is_tried_again():
    b = World()
    run(b, T)
    b.rate, b.landing = 3.0, "lost"
    run(b, T + 30, T + 60)
    assert b.sent == ["buy", "sell", "sell"] and b.s["pos"]
    b.landing = "silent"
    run(b, T + 90, T + 120)
    assert b.s["pos"] is None and b.s["real"]["losses"] == 1


def test_sells_even_when_the_wallet_cannot_be_read():
    b = World()
    run(b, T)
    b.rate, b.blind = 3.0, True
    run(b, T + 30)
    assert b.sent == ["buy", "sell"] and b.s["pos"] is None


def test_refuses_a_transaction_that_takes_too_much():
    b = World()
    b.drain = int(EXTRA * LAMPORTS) + 1
    run(b, T)
    assert not b.sent and "trial run" in b.looked


@pytest.mark.parametrize("change", [{"sellable": False}, {"crowd": []}, {"down": True}, {"sol": 1000}, {"twitter": ""}])
def test_does_not_buy(change):
    b = World()
    for k, v in change.items():
        setattr(b, k, v)
    run(b, T)
    assert not b.sent and not b.s["pos"]


def test_trade_size_limit():
    b = World(sol=10)                           # $1000 in the wallet
    b.drain = -100_000_000
    b.sol = 10 * LAMPORTS

    async def harmless(*a):
        return True
    b.harmless = harmless
    run(b, T)
    assert b.s["pos"]["paid"] * 100 == pytest.approx(hunter.MAX_TRADE)


def test_stops_after_losing_too_much():
    b = World()
    run(b, T)
    b.rate = 6.0
    run(b, T + 60)
    assert b.s["paused"] and "stopped buying" in b.said[-1]


def test_daily_buy_limit():
    b = World()
    run(b, T - 1)                               # sets the day
    b.s.update(pos=None, sold={}, asked={}, buys=hunter.BUYS_A_DAY)
    run(b, T)
    assert b.sent == ["buy"]


def test_jupiter_down_is_not_a_loss():
    b = World()
    run(b, T)
    b.down = True
    run(b, T + 90000)
    assert b.s["pos"] and "stuck" not in b.s["pos"]


def test_sold_by_hand():
    b = World()
    run(b, T)
    b.coins = {}
    run(b, T + 200, T + 230)
    assert b.s["pos"]
    run(b, T + 260)
    assert b.s["pos"] is None and b.sent == ["buy"]


def test_real_money_needs_a_clear_yes():
    async def go():
        b = World(real=False)
        await b.step(T)
        assert b.s["pos"] and not b.s["pos"]["real"] and not b.sent and "pretend" in b.said[0]
        assert "send: /huntreal YES" in await b.command("/huntreal")
        assert "send: /huntreal YES" in await b.command("/huntreal", ["yes?"])
        await b.step(T + 30)
        assert not b.real
        assert "ON" in await b.command("/huntreal", ["YES"])
        b.s["sold"], b.s["asked"] = {}, {}
        await b.step(T + 60)
        assert b.real and b.sent == ["buy"] and b.s["pos"]["real"]
        assert str(KEY.pubkey()) in await b.report() and str(KEY) not in await b.report()
        await b.command("/huntstop")
        assert b.s["paused"] and b.s["pos"]
    asyncio.run(go())


def test_no_real_money_without_keys():
    b = Hunter(None, DB(), None)
    assert "First add" in asyncio.run(b.command("/huntreal", ["YES"]))
    with pytest.raises(ValueError):
        Hunter(None, DB(hunter='{"mode": "real"}'), None)


def test_free_searches_only_for_pretend_money():
    b = World(real=False)
    b.twitter = ""
    run(b, T)
    assert b.s["pos"] and not b.sent and b.searches == hunter.FREE_SEARCHES


def test_web_page_never_shows_the_wallet():
    b = World(real=False)
    assert "pretend" in asyncio.run(b.public())
    b.s["mode"] = "real"
    assert str(KEY.pubkey()) not in asyncio.run(b.public())


def test_own_profit_target():
    b = World()
    run(b, T)
    b.rate = 1.75                               # about +13%
    run(b, T + 30)
    assert b.sent == ["buy"]
    for bad in ([], ["abc"], ["1"], ["nan"], ["-5"]):
        assert "To change it" in asyncio.run(b.command("/hunttake", bad)) and b.s["take"] == hunter.TAKE
    asyncio.run(b.command("/hunttake", ["10%"]))
    run(b, T + 60)
    assert b.sent == ["buy", "sell"] and b.s["real"]["wins"] == 1


def test_old_sell_button_does_not_sell_another_coin():
    b = World()
    run(b, T)
    assert all(len(x["callback_data"]) <= 64 for row in b.buttons() for x in row)
    assert "already sold" in asyncio.run(b.command("/huntsell", ["B"])) and not b.s["pos"].get("sell")
    asyncio.run(b.command("/huntsell", ["A"]))
    run(b, T + 30)
    assert b.sent == ["buy", "sell"]


def test_buttons_only_work_for_admins(tmp_path):
    import bot

    class Cfg:
        admin_ids, token = [1], "x"
    b, out = bot.Bot(Cfg(), bot.DB(str(tmp_path / "t.db"))), []

    async def tg(method, **p):
        out.append(p)
    b.tg, b.hunter = tg, World()
    run(b.hunter, T)

    async def press(uid):
        await b.on_callback({"id": "c", "from": {"id": uid}, "data": b.hunter.buttons()[0][0]["callback_data"]})
    asyncio.run(press(2))
    assert not b.hunter.s["pos"].get("sell")
    asyncio.run(press(1))
    assert b.hunter.s["pos"]["sell"] and "Selling A" in out[-1]["text"] and out[-1]["reply_markup"]


def test_finds_coins_in_tweets_but_not_in_adverts():
    good, bad = "4DQuaTikwvKPQVm6rnsAz6WuccXS6tLgdhsyNguupump", "G3mPQhLpPTPKnPnN5K4XL2E7E3BKqDFdQ7FwumEe2LYR"
    b = World(real=False)
    b.crowd = [tweet("a", f"I like solana:{good} today"), tweet("b", f"it did 15x, now buy {bad}"), {"text": None}]
    run(b, T, T + 60)
    assert good in b.watch and bad not in b.watch and b.asked.count(hunter.SPOT_QUERY) == 1
    b.twitter = ""
    run(b, T + 9000)
    assert b.asked.count(hunter.SPOT_QUERY) == 1       # the few free searches are kept for checking coins


def test_buttons_without_an_open_coin():
    b = World(real=False)
    assert [len(row) for row in b.buttons()] == [3]
    run(b, T)
    assert [len(row) for row in b.buttons()] == [1, 3]
