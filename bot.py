"""
GoldTrend Telegram subscription bot.

What it does
------------
* /start shows the plans. Tapping a plan creates a NOWPayments crypto invoice.
* When NOWPayments confirms the payment (IPN webhook), the user gets a one-time
  invite link to the private signal channel and their subscription is extended.
* Every day after the daily candle closes, the bot computes the gold momentum
  signal (PAXG/USDT, 60-day change) and posts it to the channel. When the signal
  flips, the post is marked as a SIGNAL CHANGE.
* Subscribers are reminded 3 days before expiry and removed from the channel
  when their subscription ends (they can renew any time with /start).

Configuration is via environment variables (see README.md).
Only dependency: aiohttp.
"""

import asyncio
import hashlib
import hmac
import json
import logging
import os
import secrets
import sqlite3
import time
from datetime import datetime, timezone

from aiohttp import ClientSession, ClientTimeout, web

log = logging.getLogger("goldtrend")

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
def env(name, default=None, required=False):
    v = os.environ.get(name, default)
    if required and not v:
        raise SystemExit(f"Missing environment variable {name}")
    return v


class Config:
    def __init__(self):
        self.token = env("TELEGRAM_TOKEN", required=True)
        self.channel_id = int(env("CHANNEL_ID") or 0)  # optional: auto-detected when the bot is made channel admin
        self.admin_ids = {int(x) for x in env("ADMIN_IDS", "").replace(" ", "").split(",") if x}
        self.np_key = env("NOWPAYMENTS_API_KEY", required=True)
        self.np_secret = env("NOWPAYMENTS_IPN_SECRET", required=True)
        self.np_base = env("NOWPAYMENTS_BASE", "https://api.nowpayments.io/v1")
        self.public_url = env("PUBLIC_URL", required=True).rstrip("/")
        self.port = int(env("PORT", "8080"))
        self.db_path = env("DB_PATH", "goldtrend.db")
        self.signal_hour_utc = int(env("SIGNAL_HOUR_UTC", "1"))
        self.lookback = int(env("MOMENTUM_DAYS", "60"))
        self.symbol = env("SYMBOL", "PAXGUSDT")
        self.site_url = env("SITE_URL", "")
        # PLANS format: key:label:price_usd:days,...
        raw = env("PLANS", "monthly:1 month:29:30,quarterly:3 months:79:90")
        self.plans = {}
        for item in raw.split(","):
            key, label, price, days = item.split(":")
            self.plans[key] = {"label": label, "price": float(price), "days": int(days)}


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY, username TEXT, expires REAL DEFAULT 0,
  in_channel INTEGER DEFAULT 0, reminded INTEGER DEFAULT 0, created REAL);
CREATE TABLE IF NOT EXISTS payments(
  order_id TEXT PRIMARY KEY, user_id INTEGER, plan TEXT, price REAL,
  status TEXT, payment_id TEXT, created REAL, credited INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS state(key TEXT PRIMARY KEY, value TEXT);
"""


class DB:
    def __init__(self, path):
        self.c = sqlite3.connect(path)
        self.c.row_factory = sqlite3.Row
        self.c.executescript(SCHEMA)

    def q(self, sql, *a):
        return self.c.execute(sql, a).fetchall()

    def x(self, sql, *a):
        self.c.execute(sql, a)
        self.c.commit()

    def get_state(self, k, default=None):
        r = self.q("SELECT value FROM state WHERE key=?", k)
        return r[0]["value"] if r else default

    def set_state(self, k, v):
        self.x("INSERT INTO state VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", k, str(v))

    def touch_user(self, uid, username):
        self.x("INSERT INTO users(id,username,created) VALUES(?,?,?) "
               "ON CONFLICT(id) DO UPDATE SET username=excluded.username", uid, username, time.time())

    def user(self, uid):
        r = self.q("SELECT * FROM users WHERE id=?", uid)
        return r[0] if r else None

    def extend(self, uid, days):
        u = self.user(uid)
        base = max(time.time(), u["expires"] if u else 0)
        new = base + days * 86400
        self.x("UPDATE users SET expires=?, reminded=0 WHERE id=?", new, uid)
        return new


# ---------------------------------------------------------------------------
# Signal
# ---------------------------------------------------------------------------
async def compute_signal(http: ClientSession, symbol="PAXGUSDT", lookback=60):
    """Return dict with signal from the last CLOSED daily candle."""
    url = f"https://data-api.binance.vision/api/v3/klines?symbol={symbol}&interval=1d&limit={lookback + 5}"
    async with http.get(url) as r:
        r.raise_for_status()
        rows = await r.json()
    now_ms = time.time() * 1000
    closed = [k for k in rows if k[6] < now_ms]  # k[6] = close time
    closes = [float(k[4]) for k in closed]
    if len(closes) <= lookback:
        raise RuntimeError("not enough candles")
    price, past = closes[-1], closes[-1 - lookback]
    mom = price / past - 1
    day = datetime.fromtimestamp(closed[-1][0] / 1000, timezone.utc).strftime("%Y-%m-%d")
    return {"date": day, "price": price, "mom": mom, "signal": "HOLD" if mom > 0 else "CASH"}


def signal_text(s, changed):
    head = "🚨 *SIGNAL CHANGE*\n\n" if changed else ""
    if s["signal"] == "HOLD":
        action = "*HOLD GOLD* — gold is above its price 60 days ago."
    else:
        action = "*CASH* — gold is below its price 60 days ago. Stay out of gold."
    return (f"{head}GoldTrend signal for {s['date']}\n\n{action}\n\n"
            f"Gold (PAXG): ${s['price']:,.0f}\n60-day change: {s['mom'] * 100:+.1f}%\n\n"
            "_Not financial advice. Past results do not guarantee future results._")


# ---------------------------------------------------------------------------
# NOWPayments
# ---------------------------------------------------------------------------
def _sorted(o):
    if isinstance(o, dict):
        return {k: _sorted(o[k]) for k in sorted(o)}
    if isinstance(o, list):
        return [_sorted(i) for i in o]
    return o


def verify_ipn(body: bytes, signature: str, secret: str) -> bool:
    try:
        data = json.loads(body)
    except ValueError:
        return False
    msg = json.dumps(_sorted(data), separators=(",", ":"))
    expected = hmac.new(secret.encode(), msg.encode(), hashlib.sha512).hexdigest()
    return hmac.compare_digest(expected, (signature or "").lower())


# ---------------------------------------------------------------------------
# Bot
# ---------------------------------------------------------------------------
class Bot:
    def __init__(self, cfg: Config, db: DB):
        self.cfg, self.db = cfg, db
        self.api = f"https://api.telegram.org/bot{cfg.token}"
        self.http: ClientSession | None = None

    @property
    def channel(self):
        return self.cfg.channel_id or int(self.db.get_state("channel_id", 0))

    async def on_my_chat_member(self, upd):
        chat, new = upd["chat"], upd["new_chat_member"]
        if chat["type"] == "channel" and new.get("status") == "administrator":
            self.db.set_state("channel_id", chat["id"])
            log.info("Connected to channel %s (%s)", chat.get("title"), chat["id"])
            for a in self.cfg.admin_ids:
                await self.send(a, f"✅ Connected to channel *{chat.get('title')}*. Signals will be posted there.")

    # --- Telegram helpers ---
    async def tg(self, method, **params):
        async with self.http.post(f"{self.api}/{method}", json=params) as r:
            data = await r.json()
        if not data.get("ok"):
            log.warning("Telegram %s failed: %s", method, data.get("description"))
        return data.get("result")

    async def send(self, chat_id, text, buttons=None):
        p = {"chat_id": chat_id, "text": text, "parse_mode": "Markdown", "disable_web_page_preview": True}
        if buttons:
            p["reply_markup"] = {"inline_keyboard": buttons}
        return await self.tg("sendMessage", **p)

    def is_active(self, uid):
        u = self.db.user(uid)
        return bool(u and u["expires"] > time.time())

    def fmt_date(self, ts):
        return datetime.fromtimestamp(ts, timezone.utc).strftime("%d %b %Y")

    def plan_buttons(self):
        return [[{"text": f"{p['label']} — ${p['price']:g}", "callback_data": f"buy:{k}"}]
                for k, p in self.cfg.plans.items()]

    # --- commands ---
    async def on_message(self, m):
        uid = m["from"]["id"]
        if m["chat"]["type"] != "private":
            return
        self.db.touch_user(uid, m["from"].get("username"))
        text = (m.get("text") or "").strip()
        cmd, *args = text.split() or [""]
        cmd = cmd.split("@")[0].lower()

        if cmd in ("/start", "/plans", "/renew"):
            u = self.db.user(uid)
            status = (f"✅ Your subscription is active until *{self.fmt_date(u['expires'])}*.\n"
                      "Renewing adds time on top.\n\n" if self.is_active(uid) else "")
            site = f"\nResults: {self.cfg.site_url}\n" if self.cfg.site_url else ""
            await self.send(uid,
                "*GoldTrend* — a daily gold momentum signal.\n\n"
                "Members get the signal every day in a private channel, with an alert when it changes.\n"
                f"{site}\n{status}Choose a plan (paid in crypto):\n\n"
                "_Backtested results, not a guarantee. You can lose money._",
                self.plan_buttons())
        elif cmd == "/status":
            if self.is_active(uid):
                await self.send(uid, f"✅ Active until *{self.fmt_date(self.db.user(uid)['expires'])}*.\n"
                                "Left the channel by mistake? Send /join for a new invite.")
            else:
                await self.send(uid, "You don't have an active subscription. Send /start to subscribe.")
        elif cmd == "/signal":
            if self.is_active(uid) or uid in self.cfg.admin_ids:
                s = await compute_signal(self.http, self.cfg.symbol, self.cfg.lookback)
                await self.send(uid, signal_text(s, False))
            else:
                await self.send(uid, "The signal is for members. Send /start to subscribe.")
        elif cmd == "/join":
            if self.is_active(uid):
                await self.invite(uid, self.db.user(uid)["expires"], force=True)
            else:
                await self.send(uid, "You don't have an active subscription. Send /start to subscribe.")
        elif cmd == "/myid":
            await self.send(uid, f"Your Telegram ID is `{uid}`")
        elif cmd == "/help":
            await self.send(uid, "/start – plans and payment\n/status – your subscription\n/signal – today's signal (members)\n/join – new channel invite (members)")
        elif uid in self.cfg.admin_ids:
            await self.admin(uid, cmd, args)

    async def admin(self, uid, cmd, args):
        if cmd == "/stats":
            now = time.time()
            active = self.db.q("SELECT COUNT(*) n FROM users WHERE expires>?", now)[0]["n"]
            total = self.db.q("SELECT COUNT(*) n FROM users")[0]["n"]
            rev = self.db.q("SELECT COALESCE(SUM(price),0) s FROM payments WHERE credited=1")[0]["s"]
            await self.send(uid, f"Users: {total}\nActive: {active}\nRevenue: ${rev:,.2f}")
        elif cmd == "/grant" and len(args) == 2:
            target, days = int(args[0]), int(args[1])
            self.db.touch_user(target, None)
            exp = self.db.extend(target, days)
            await self.invite(target, exp)
            await self.send(uid, f"Granted {days} days to {target}.")
        elif cmd == "/postsignal":
            await self.daily_signal(force=True)
            await self.send(uid, "Signal posted.")

    async def on_callback(self, cb):
        uid = cb["from"]["id"]
        await self.tg("answerCallbackQuery", callback_query_id=cb["id"])
        data = cb.get("data", "")
        if not data.startswith("buy:"):
            return
        key = data[4:]
        plan = self.cfg.plans.get(key)
        if not plan:
            return
        order_id = f"{uid}-{key}-{secrets.token_hex(4)}"
        try:
            url = await self.create_invoice(order_id, plan)
        except Exception as e:
            log.exception("invoice failed")
            await self.send(uid, "Sorry, payment is unavailable right now. Please try again later.")
            return
        self.db.x("INSERT INTO payments(order_id,user_id,plan,price,status,created) VALUES(?,?,?,?,?,?)",
                  order_id, uid, key, plan["price"], "created", time.time())
        await self.send(uid,
            f"*{plan['label']}* — ${plan['price']:g}\n\n"
            "Tap below to pay with USDT, BTC, ETH or another coin. "
            "You'll get your channel invite here automatically once the payment is confirmed "
            "(usually a few minutes).",
            [[{"text": "💳 Pay with crypto", "url": url}]])

    async def create_invoice(self, order_id, plan):
        body = {
            "price_amount": plan["price"], "price_currency": "usd",
            "order_id": order_id, "order_description": f"GoldTrend {plan['label']}",
            "ipn_callback_url": f"{self.cfg.public_url}/nowpayments",
        }
        async with self.http.post(f"{self.cfg.np_base}/invoice", json=body,
                                  headers={"x-api-key": self.cfg.np_key}) as r:
            data = await r.json()
        if "invoice_url" not in data:
            raise RuntimeError(f"NOWPayments error: {data}")
        return data["invoice_url"]

    # --- payments webhook ---
    async def handle_ipn(self, request: web.Request):
        body = await request.read()
        if not verify_ipn(body, request.headers.get("x-nowpayments-sig"), self.cfg.np_secret):
            log.warning("IPN with bad signature")
            return web.Response(status=401, text="bad signature")
        d = json.loads(body)
        order_id, status = str(d.get("order_id", "")), d.get("payment_status")
        rows = self.db.q("SELECT * FROM payments WHERE order_id=?", order_id)
        if not rows:
            return web.Response(text="unknown order")
        p = rows[0]
        self.db.x("UPDATE payments SET status=?, payment_id=? WHERE order_id=?",
                  status, str(d.get("payment_id", "")), order_id)
        if status == "finished" and not p["credited"]:
            paid = float(d.get("price_amount") or 0)
            if paid + 1e-9 < p["price"]:
                log.warning("Paid amount %s below plan price %s for %s", paid, p["price"], order_id)
                return web.Response(text="amount mismatch")
            self.db.x("UPDATE payments SET credited=1 WHERE order_id=?", order_id)
            exp = self.db.extend(p["user_id"], self.cfg.plans[p["plan"]]["days"])
            await self.invite(p["user_id"], exp)
            for a in self.cfg.admin_ids:
                await self.send(a, f"💰 New payment: ${p['price']:g} ({p['plan']}) from {p['user_id']}")
        elif status == "partially_paid":
            await self.send(p["user_id"], "⚠️ Your payment was only partly received. "
                            "Please contact support so we can sort it out.")
        elif status in ("failed", "expired"):
            await self.send(p["user_id"], "Your payment didn't go through. Send /start to try again.")
        return web.Response(text="ok")

    async def invite(self, uid, expires, force=False):
        u = self.db.user(uid)
        await self.tg("unbanChatMember", chat_id=self.channel, user_id=uid, only_if_banned=True)
        if u and u["in_channel"] and not force:
            await self.send(uid, f"✅ Payment received. You're subscribed until *{self.fmt_date(expires)}*.")
            return
        link = await self.tg("createChatInviteLink", chat_id=self.channel,
                             member_limit=1, expire_date=int(time.time()) + 86400)
        self.db.x("UPDATE users SET in_channel=1 WHERE id=?", uid)
        url = link["invite_link"] if link else None
        await self.send(uid,
            f"✅ You're in! Subscription active until *{self.fmt_date(expires)}*.\n\n"
            "Join the private signal channel (link works once, for 24 hours):",
            [[{"text": "Join GoldTrend signals", "url": url}]] if url else None)

    # --- scheduled jobs ---
    async def daily_signal(self, force=False):
        now = datetime.now(timezone.utc)
        today = now.strftime("%Y-%m-%d")
        if not self.channel:
            return
        if not force and (now.hour < self.cfg.signal_hour_utc or self.db.get_state("last_post") == today):
            return
        s = await compute_signal(self.http, self.cfg.symbol, self.cfg.lookback)
        prev = self.db.get_state("last_signal")
        changed = prev is not None and prev != s["signal"]
        await self.send(self.channel, signal_text(s, changed))
        self.db.set_state("last_signal", s["signal"])
        self.db.set_state("last_post", today)
        log.info("Posted signal %s (changed=%s)", s["signal"], changed)

    async def expiries(self):
        now = time.time()
        for u in self.db.q("SELECT * FROM users WHERE expires>? AND expires<? AND reminded=0",
                           now, now + 3 * 86400):
            await self.send(u["id"], f"⏰ Your GoldTrend subscription ends on *{self.fmt_date(u['expires'])}*. "
                            "Send /renew to keep getting signals.")
            self.db.x("UPDATE users SET reminded=1 WHERE id=?", u["id"])
        for u in self.db.q("SELECT * FROM users WHERE expires<=? AND in_channel=1", now):
            if u["id"] in self.cfg.admin_ids:
                continue
            await self.tg("banChatMember", chat_id=self.channel, user_id=u["id"])
            await self.tg("unbanChatMember", chat_id=self.channel, user_id=u["id"], only_if_banned=True)
            self.db.x("UPDATE users SET in_channel=0 WHERE id=?", u["id"])
            await self.send(u["id"], "Your GoldTrend subscription has ended and you've been removed from "
                            "the channel. Send /renew to come back any time.")

    async def scheduler(self):
        while True:
            for job in (self.daily_signal, self.expiries):
                try:
                    await job()
                except Exception:
                    log.exception("job %s failed", job.__name__)
            await asyncio.sleep(600)

    async def poll(self):
        offset = int(self.db.get_state("tg_offset", 0))
        await self.tg("deleteWebhook")
        while True:
            try:
                async with self.http.post(f"{self.api}/getUpdates",
                                          json={"offset": offset, "timeout": 50},
                                          timeout=ClientTimeout(total=70)) as r:
                    data = await r.json()
                for upd in data.get("result", []):
                    offset = upd["update_id"] + 1
                    self.db.set_state("tg_offset", offset)
                    try:
                        if "message" in upd:
                            await self.on_message(upd["message"])
                        elif "my_chat_member" in upd:
                            await self.on_my_chat_member(upd["my_chat_member"])
                        elif "callback_query" in upd:
                            await self.on_callback(upd["callback_query"])
                    except Exception:
                        log.exception("update failed")
            except Exception:
                log.exception("polling error")
                await asyncio.sleep(5)


async def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg = Config()
    bot = Bot(cfg, DB(cfg.db_path))
    bot.http = ClientSession(timeout=ClientTimeout(total=30))

    app = web.Application()
    app.router.add_get("/", lambda r: web.Response(text="GoldTrend bot is running"))
    app.router.add_post("/nowpayments", bot.handle_ipn)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", cfg.port).start()
    log.info("Webhook server on port %s", cfg.port)

    await bot.tg("setMyCommands", commands=[
        {"command": "start", "description": "Plans and payment"},
        {"command": "status", "description": "Your subscription"},
        {"command": "signal", "description": "Today's signal (members)"},
    ])
    await asyncio.gather(bot.poll(), bot.scheduler())


if __name__ == "__main__":
    asyncio.run(main())
