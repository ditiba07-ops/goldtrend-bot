"""
GoldTrend Telegram subscription bot (Basic + VIP).

Plans
-----
* Basic: daily gold signal in the private Basic channel.
* VIP:   daily signal + midday and evening updates in the private VIP channel
         (live price, open-position result, distance to the next signal change,
         early warning when a change is likely tomorrow).

Signals
-------
Gold momentum: PAXG/USDT last closed daily candle vs. 60 days earlier.
  * Turns up    -> "BUY GOLD NOW" (position opened, entry price recorded)
  * Turns down  -> "CLOSE YOUR GOLD POSITION NOW" (with the trade's result)
  * No change   -> "KEEP HOLDING" / "STAY OUT" (no action)

Payments: NOWPayments invoices + IPN webhook. Channels are detected automatically
when the bot is made admin (a channel whose name contains "VIP" becomes the VIP channel).
Configuration via environment variables (see README.md). Dependencies: requirements.txt.
"""

import asyncio
import hashlib
import hmac
import html
import json
import logging
import os
import secrets
import sqlite3
import time
from datetime import datetime, timezone

from aiohttp import ClientSession, ClientTimeout, web

import forex
import gold
import hunter
import meme

log = logging.getLogger("goldtrend")
TIERS = ("basic", "vip")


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
        self.channel_id = int(env("CHANNEL_ID") or 0)          # optional, auto-detected
        self.vip_channel_id = int(env("VIP_CHANNEL_ID") or 0)  # optional, auto-detected
        self.admin_ids = {int(x) for x in env("ADMIN_IDS", "").replace(" ", "").split(",") if x}
        self.np_key = env("NOWPAYMENTS_API_KEY", required=True)
        self.np_secret = env("NOWPAYMENTS_IPN_SECRET", required=True)
        self.np_base = env("NOWPAYMENTS_BASE", "https://api.nowpayments.io/v1")
        self.pay_currency = env("PAY_CURRENCY", "usdttrc20")  # empty = let customer choose
        self.public_url = env("PUBLIC_URL", required=True).strip().rstrip("/")
        self.port = int(env("PORT", "8080"))
        self.db_path = env("DB_PATH", "goldtrend.db")
        # Hours in UTC. Skopje is UTC+1 in winter, UTC+2 in summer.
        self.signal_hour_utc = int(env("SIGNAL_HOUR_UTC", "15"))    # 16:00 Skopje (winter)
        self.midday_hour_utc = int(env("MIDDAY_HOUR_UTC", "16"))    # 17:00 Skopje (winter)
        self.evening_hour_utc = int(env("EVENING_HOUR_UTC", "17"))  # 18:00 Skopje (winter)
        self.lookback = int(env("MOMENTUM_DAYS", "60"))
        self.symbol = env("SYMBOL", "PAXGUSDT")
        self.site_url = env("SITE_URL", "")
        self.bot_link = env("BOT_LINK", "t.me/Arix01_bot")
        self.review_after_days = int(env("REVIEW_AFTER_DAYS", "30"))
        # PLANS: key:label:price_usd:days:tier,...  (tier = basic or vip)
        raw = env("PLANS", "monthly:Basic 1 month:29:30:basic,"
                           "quarterly:Basic 3 months:79:90:basic,"
                           "vip:VIP 1 month:100:30:vip")
        self.plans = {}
        for item in raw.split(","):
            parts = item.split(":")
            key, label, price, days = parts[:4]
            tier = parts[4] if len(parts) > 4 and parts[4] in TIERS else "basic"
            self.plans[key] = {"label": label, "price": float(price), "days": int(days), "tier": tier}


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
# columns per tier: (expires, in_channel, reminded)
COLS = {"basic": ("expires", "in_channel", "reminded"),
        "vip": ("vip_expires", "in_vip", "vip_reminded")}


class DB:
    def __init__(self, path):
        d = os.path.dirname(path)
        if d:
            os.makedirs(d, exist_ok=True)
        self.c = sqlite3.connect(path)
        self.c.row_factory = sqlite3.Row
        self.c.executescript(SCHEMA)
        have = {r["name"] for r in self.c.execute("PRAGMA table_info(users)")}
        for col, typ in (("vip_expires", "REAL DEFAULT 0"), ("in_vip", "INTEGER DEFAULT 0"),
                         ("vip_reminded", "INTEGER DEFAULT 0"), ("first_paid", "REAL DEFAULT 0"),
                         ("review_state", "INTEGER DEFAULT 0")):
            if col not in have:
                self.c.execute(f"ALTER TABLE users ADD COLUMN {col} {typ}")
        self.c.commit()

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

    def get_json(self, k, default=None):
        v = self.get_state(k)
        return json.loads(v) if v else default

    def set_json(self, k, v):
        self.set_state(k, json.dumps(v))

    def touch_user(self, uid, username):
        self.x("INSERT INTO users(id,username,created) VALUES(?,?,?) "
               "ON CONFLICT(id) DO UPDATE SET username=COALESCE(excluded.username, users.username)",
               uid, username, time.time())

    def user(self, uid):
        r = self.q("SELECT * FROM users WHERE id=?", uid)
        return r[0] if r else None

    def expires(self, uid, tier):
        u = self.user(uid)
        return u[COLS[tier][0]] if u else 0

    def extend(self, uid, tier, days):
        e, _, rem = COLS[tier]
        new = max(time.time(), self.expires(uid, tier) or 0) + days * 86400
        self.x(f"UPDATE users SET {e}=?, {rem}=0 WHERE id=?", new, uid)
        return new


# ---------------------------------------------------------------------------
# Market data and signal
# ---------------------------------------------------------------------------
async def market(http: ClientSession, symbol="PAXGUSDT", lookback=60):
    """Signal from the last CLOSED daily candle, plus live price and next flip level."""
    url = f"https://data-api.binance.vision/api/v3/klines?symbol={symbol}&interval=1d&limit={lookback + 5}"
    async with http.get(url) as r:
        r.raise_for_status()
        rows = await r.json()
    now_ms = time.time() * 1000
    closed = [k for k in rows if k[6] < now_ms]
    closes = [float(k[4]) for k in closed]
    if len(closes) <= lookback:
        raise RuntimeError("not enough candles")
    price, ref = closes[-1], closes[-1 - lookback]
    mom = price / ref - 1
    live = float(rows[-1][4])
    return {
        "date": datetime.fromtimestamp(closed[-1][0] / 1000, timezone.utc).strftime("%Y-%m-%d"),
        "price": price, "mom": mom, "signal": "HOLD" if mom > 0 else "CASH",
        "live": live, "today": live / price - 1,
        # tomorrow's signal compares tonight's close with this price:
        "flip_level": closes[-lookback],
    }


def money(v):
    return f"${v:,.0f}"


def pct(v):
    return f"{v * 100:+.1f}%"


def signal_text(s, prev, pos, closed_trade=None):
    """prev: previous signal or None; pos: open position dict or None;
    closed_trade: dict of the trade just closed (on a flip to CASH)."""
    hold = s["signal"] == "HOLD"
    changed = prev is not None and prev != s["signal"]
    if changed and hold:
        head = "🚨 *SIGNAL CHANGE*\n\n"
        action = (f"🟢 *BUY GOLD NOW*\nOpen a gold position at about {money(s['price'])}.\n"
                  "The trend turned up: gold is above its price 60 days ago.\n"
                  "Hold it until the bot says *CLOSE*.")
    elif changed:
        head = "🚨 *SIGNAL CHANGE*\n\n"
        action = ("🔴 *CLOSE YOUR GOLD POSITION NOW*\nSell your gold and move to cash.\n"
                  "The trend turned down: gold is below its price 60 days ago.")
        if closed_trade:
            action += (f"\n\nTrade result: bought {money(closed_trade['entry'])} on {closed_trade['date']}"
                       f" → closed {money(closed_trade['exit'])} = *{pct(closed_trade['result'])}*")
    elif hold:
        head = ""
        action = "🟢 *KEEP HOLDING GOLD* — no action today.\nThe trend is still up."
        if pos:
            action += (f"\nOpen since {pos['date']} at {money(pos['entry'])}"
                       f" ({pct(s['price'] / pos['entry'] - 1)} so far).")
    else:
        head = ""
        action = "⚪ *STAY OUT OF GOLD* — no action today.\nThe trend is still down. No open position."
    return (f"{head}GoldTrend signal for {s['date']}\n\n{action}\n\n"
            f"Gold (PAXG): {money(s['price'])}\n60-day change: {pct(s['mom'])}\n\n"
            "_Not financial advice. Past results do not guarantee future results._")


def vip_text(kind, s, pos):
    hold = s["signal"] == "HOLD"
    title = "☀️ *VIP 17:00 update*" if kind == "midday" else "🌙 *VIP 18:00 update*"
    lines = [title, "",
             f"Gold now: {money(s['live'])} ({pct(s['today'])} today)",
             f"Current signal: {'🟢 HOLDING GOLD' if hold else '⚪ OUT (cash)'}"]
    if hold and pos:
        lines.append(f"Open position: bought {money(pos['entry'])} on {pos['date']} → "
                     f"*{pct(s['live'] / pos['entry'] - 1)}* now")
    lvl = s["flip_level"]
    gap = lvl / s["live"] - 1
    lines.append("")
    if hold:
        lines.append(f"Close level: {money(lvl)}. A *CLOSE* signal comes if gold closes below it "
                     f"({pct(gap)} from here).")
        flip_likely = s["live"] < lvl
    else:
        lines.append(f"Buy level: {money(lvl)}. A *BUY* signal comes if gold closes above it "
                     f"({pct(gap)} from here).")
        flip_likely = s["live"] > lvl
    if kind == "evening":
        lines.append("")
        if flip_likely:
            lines.append(f"⚠️ *Early warning:* if gold closes near this price at midnight, tomorrow's 16:00 signal "
                         f"will be *{'CLOSE YOUR POSITION' if hold else 'BUY GOLD'}*.")
        else:
            lines.append("✅ No signal change expected tomorrow.")
    lines += ["", "_Information only. Act on the official 16:00 signal._"]
    return "\n".join(lines)



# ---------------------------------------------------------------------------
# Result card image (posted when a trade closes)
# ---------------------------------------------------------------------------
def _font(size, bold=True):
    from PIL import ImageFont
    for path in ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else
                 "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",):
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            pass
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def result_card(trade, total=None, n_trades=None, test=False):
    """PNG bytes of a 1080x1080 result card for a closed trade."""
    import io
    from PIL import Image, ImageDraw
    win = trade["result"] > 0
    accent = (10, 150, 70) if win else (228, 0, 43)
    W = 1080
    im = Image.new("RGB", (W, W), (14, 14, 14))
    d = ImageDraw.Draw(im)
    m = 80
    d.text((m, 70), "GOLD", font=_font(52), fill=(255, 255, 255))
    d.text((m + d.textlength("GOLD", font=_font(52)), 70), "TREND", font=_font(52), fill=(228, 0, 43))
    d.text((m, 170), "TRADE CLOSED" + ("  ·  TEST" if test else ""), font=_font(44), fill=(190, 190, 190))
    big, size = pct(trade["result"]), 230
    while size > 80 and d.textlength(big, font=_font(size)) > W - 2 * m:
        size -= 10
    d.text((m, 240 + (230 - size) // 2), big, font=_font(size), fill=accent)
    d.rectangle([m, 530, W - m, 538], fill=(255, 255, 255))
    rows = [("Bought", f"{money(trade['entry'])}  on {trade['date']}"),
            ("Sold", f"{money(trade['exit'])}  on {trade['exit_date']}"),
            ("$1,000 example", f"$1,000 → {money(1000 * (1 + trade['result']))}")]
    y = 575
    for k, v in rows:
        d.text((m, y), k, font=_font(36, False), fill=(170, 170, 170))
        d.text((m + 340, y), v, font=_font(40), fill=(255, 255, 255))
        y += 80
    if total is not None and n_trades:
        d.text((m, y + 10), f"All trades since launch: {pct(total)} ({n_trades} trade{'s' if n_trades != 1 else ''})",
               font=_font(36), fill=(255, 255, 255))
    d.rectangle([m, 935, W - m, 939], fill=(80, 80, 80))
    for i, line in enumerate(("Gold (PAXG) momentum signal, before fees. Every trade is posted, win or loss.",
                              "Not financial advice. Past results do not guarantee future results.")):
        d.text((m, 958 + i * 36), line, font=_font(22, False), fill=(150, 150, 150))
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()

def signal_image(s, prev, pos, closed_trade, bot_link):
    """PNG bytes of a 1080x1350 social post for today's signal."""
    import io
    from PIL import Image, ImageDraw
    W, Hh, m = 1080, 1350, 80
    hold = s["signal"] == "HOLD"
    changed = prev is not None and prev != s["signal"]
    if changed and hold:
        word, col, line = "BUY", (10, 150, 70), "The trend turned up. Signal to open a gold position."
    elif changed:
        word, col, line = "CLOSE", (228, 0, 43), "The trend turned down. Signal to sell and move to cash."
    elif hold:
        word, col, line = "HOLD", (255, 255, 255), "Trend still up. No action today."
    else:
        word, col, line = "STAY OUT", (170, 170, 170), "Trend still down. No action today."
    im = Image.new("RGB", (W, Hh), (14, 14, 14))
    d = ImageDraw.Draw(im)
    d.text((m, 70), "GOLD", font=_font(48), fill=(255, 255, 255))
    d.text((m + d.textlength("GOLD", font=_font(48)), 70), "TREND", font=_font(48), fill=(228, 0, 43))
    when = datetime.strptime(s["date"], "%Y-%m-%d").strftime("%d %b %Y")
    d.text((m, 180), f"Today's gold signal · {when}", font=_font(40, False), fill=(190, 190, 190))
    size = 250
    while size > 90 and d.textlength(word, font=_font(size)) > W - 2 * m:
        size -= 10
    d.text((m, 250), word, font=_font(size), fill=col)
    y = 250 + size + 40
    # wrap the explanation
    words, cur, lines = line.split(), "", []
    for w_ in words:
        t = (cur + " " + w_).strip()
        if d.textlength(t, font=_font(44)) <= W - 2 * m:
            cur = t
        else:
            lines.append(cur); cur = w_
    lines.append(cur)
    for ln in lines:
        d.text((m, y), ln, font=_font(44), fill=(255, 255, 255)); y += 60
    y += 30
    d.rectangle([m, y, W - m, y + 6], fill=(255, 255, 255)); y += 40
    rows = [("Gold (PAXG)", money(s["price"])), ("60-day change", pct(s["mom"]))]
    if closed_trade:
        rows.append(("Trade result", pct(closed_trade["result"])))
    elif hold and pos and not changed:
        rows.append(("Open trade", f"{pct(s['price'] / pos['entry'] - 1)} so far"))
    for k, v in rows:
        d.text((m, y), k, font=_font(38, False), fill=(170, 170, 170))
        d.text((m + 400, y), v, font=_font(44), fill=(255, 255, 255))
        y += 75
    d.rectangle([m, Hh - 230, W - m, Hh - 226], fill=(80, 80, 80))
    d.text((m, Hh - 200), "One signal a day on Telegram:", font=_font(36, False), fill=(190, 190, 190))
    d.text((m, Hh - 150), bot_link, font=_font(52), fill=(255, 255, 255))
    d.text((m, Hh - 75), "Not financial advice. Past results do not guarantee future results.",
           font=_font(24, False), fill=(150, 150, 150))
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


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
        self.fx = None      # forex agent, set in main() when configured
        self.meme = None    # pretend-money meme coin bot, same
        self.gold = None    # pretend-money gold martingale test, same
        self.hunter = None  # meme coin bot that can use real money, same
        self.cfg, self.db = cfg, db
        self.api = f"https://api.telegram.org/bot{cfg.token}"
        self.http: ClientSession | None = None

    def channel(self, tier="basic"):
        if tier == "vip":
            return self.cfg.vip_channel_id or int(self.db.get_state("vip_channel_id", 0))
        return self.cfg.channel_id or int(self.db.get_state("channel_id", 0))

    # --- Telegram helpers ---
    async def tg(self, method, **params):
        async with self.http.post(f"{self.api}/{method}", json=params) as r:
            data = await r.json()
        if not data.get("ok"):
            log.warning("Telegram %s failed: %s", method, data.get("description"))
        return data.get("result")

    async def send(self, chat_id, text, buttons=None):
        if not chat_id:
            return None
        p = {"chat_id": chat_id, "text": text, "parse_mode": "Markdown", "disable_web_page_preview": True}
        if buttons:
            p["reply_markup"] = {"inline_keyboard": buttons}
        return await self.tg("sendMessage", **p)

    async def send_photo(self, chat_id, png, caption=""):
        if not chat_id:
            return None
        from aiohttp import FormData
        form = FormData()
        form.add_field("chat_id", str(chat_id))
        form.add_field("caption", caption)
        form.add_field("parse_mode", "Markdown")
        form.add_field("photo", png, filename="result.png", content_type="image/png")
        async with self.http.post(f"{self.api}/sendPhoto", data=form) as r:
            data = await r.json()
        if not data.get("ok"):
            log.warning("Telegram sendPhoto failed: %s", data.get("description"))
        return data.get("result")

    async def send_social(self, s, prev, pos, closed_trade, test=False):
        """Send admins a ready-to-post social image of today's signal (and the result card)."""
        try:
            png = signal_image(s, prev, pos, closed_trade, self.cfg.bot_link)
        except Exception:
            log.exception("social image failed")
            return
        flip = prev is not None and prev != s["signal"]
        word = ("BUY" if s["signal"] == "HOLD" else "CLOSE") if flip else ("HOLD" if s["signal"] == "HOLD" else "STAY OUT")
        cap = ("📲 Ready to post on TikTok / Instagram" + (" (TEST)" if test else "") +
               f"\nSuggested caption: Today's gold signal: {word}. "
               f"One signal a day on Telegram, link in bio. #gold #trading #xauusd")
        for a in self.cfg.admin_ids:
            try:
                await self.send_photo(a, png, cap.replace("_", " "))
                if closed_trade and not test:
                    await self.post_result_card(closed_trade, [a])
            except Exception:
                log.exception("sending social image failed")

    async def post_result_card(self, trade, chats, test=False):
        trades = self.db.get_json("trades", [])
        total = 1.0
        for t in trades:
            total *= 1 + t["result"]
        try:
            png = result_card(trade, total - 1 if trades else None, len(trades), test=test)
        except Exception:
            log.exception("result card failed")
            return
        word = "✅ Winning trade" if trade["result"] > 0 else "❌ Losing trade"
        for c in chats:
            try:
                await self.send_photo(c, png, f"{word}: *{pct(trade['result'])}*")
            except Exception:
                log.exception("sending result card failed")

    def active(self, uid, tier):
        return (self.db.expires(uid, tier) or 0) > time.time()

    def fmt_date(self, ts):
        return datetime.fromtimestamp(ts, timezone.utc).strftime("%d %b %Y")

    def status_lines(self, uid):
        out = []
        for tier, name in (("vip", "VIP"), ("basic", "Basic")):
            if self.active(uid, tier):
                out.append(f"✅ {name} active until *{self.fmt_date(self.db.expires(uid, tier))}*")
        return out

    def plan_buttons(self):
        return [[{"text": f"{p['label']} — ${p['price']:g}", "callback_data": f"buy:{k}"}]
                for k, p in self.cfg.plans.items()]

    async def on_my_chat_member(self, upd):
        chat, new = upd["chat"], upd["new_chat_member"]
        if chat["type"] == "channel" and new.get("status") == "administrator":
            tier = "vip" if "VIP" in (chat.get("title") or "").upper() else "basic"
            self.db.set_state("vip_channel_id" if tier == "vip" else "channel_id", chat["id"])
            log.info("Connected %s channel %s (%s)", tier, chat.get("title"), chat["id"])
            for a in self.cfg.admin_ids:
                await self.send(a, f"✅ Connected *{chat.get('title')}* as the *{tier.upper()}* channel.")

    # --- commands ---
    async def on_message(self, m):
        if m["chat"]["type"] != "private":
            return
        uid = m["from"]["id"]
        self.db.touch_user(uid, m["from"].get("username"))
        text = (m.get("text") or m.get("caption") or "").strip()
        cmd, *args = text.split() or [""]
        cmd = cmd.split("@")[0].lower()
        u = self.db.user(uid)
        if not cmd.startswith("/") and u and u["review_state"] == 1 and uid not in self.cfg.admin_ids:
            await self.receive_review(m, uid)
            return

        if cmd in ("/start", "/plans", "/renew"):
            status = self.status_lines(uid)
            status = ("\n".join(status) + "\nRenewing adds time on top.\n\n") if status else ""
            site = f"\nResults: {self.cfg.site_url}\n" if self.cfg.site_url else ""
            await self.send(uid,
                "*GoldTrend* — gold momentum signals.\n\n"
                "*Basic:* the daily signal at 16:00 (buy / close / hold / stay out) in a private channel.\n"
                "*VIP:* the daily signal plus updates at 17:00 and 18:00: live price, your open "
                "trade's result, how close the next signal change is, and early warnings.\n"
                f"{site}\n{status}Choose a plan (paid in USDT on Tron):\n\n"
                "_Backtested results, not a guarantee. You can lose money._",
                self.plan_buttons())
        elif cmd == "/status":
            st = self.status_lines(uid)
            await self.send(uid, ("\n".join(st) + "\nLeft a channel by mistake? Send /join.") if st
                            else "You don't have an active subscription. Send /start to subscribe.")
        elif cmd == "/signal":
            if self.active(uid, "basic") or self.active(uid, "vip") or uid in self.cfg.admin_ids:
                s = await market(self.http, self.cfg.symbol, self.cfg.lookback)
                await self.send(uid, signal_text(s, None, self.db.get_json("position")))
            else:
                await self.send(uid, "The signal is for members. Send /start to subscribe.")
        elif cmd == "/join":
            done = False
            for tier in TIERS:
                if self.active(uid, tier):
                    await self.invite(uid, tier, self.db.expires(uid, tier), force=True)
                    done = True
            if not done:
                await self.send(uid, "You don't have an active subscription. Send /start to subscribe.")
        elif cmd == "/review":
            if self.active(uid, "basic") or self.active(uid, "vip"):
                self.db.x("UPDATE users SET review_state=1 WHERE id=?", uid)
                await self.send(uid, self.review_prompt())
            else:
                await self.send(uid, "Reviews are for members. Send /start to subscribe.")
        elif cmd == "/myid":
            await self.send(uid, f"Your Telegram ID is `{uid}`")
        elif cmd == "/help":
            await self.send(uid, "/start – plans and payment\n/status – your subscription\n"
                                 "/signal – today's signal (members)\n/join – new channel invite (members)\n"
                                 "/review – send us your review (members)")
        elif uid in self.cfg.admin_ids:
            await self.admin(uid, cmd, args)

    @staticmethod
    def review_prompt():
        return ("⭐ *How is GoldTrend going for you?*\n\n"
                "Reply to this message with a few words about your experience, and a screenshot if you like "
                "(your real results, good or bad).\n\n"
                "If we may share it on our pages, add *\"OK to share\"*. "
                "We always hide your name and username.")

    async def receive_review(self, m, uid):
        self.db.x("UPDATE users SET review_state=2 WHERE id=?", uid)
        u = self.db.user(uid)
        share = "ok to share" in ((m.get("text") or m.get("caption") or "").lower())
        for a in self.cfg.admin_ids:
            await self.send(a, f"⭐ New member review from `{uid}`"
                               f"{' (@' + u['username'] + ')' if u and u['username'] else ''}"
                               f"\nPermission to share: *{'YES' if share else 'not given'}*"
                               "\nBlur their name and username before posting. Don't edit the numbers.")
            await self.tg("forwardMessage", chat_id=a, from_chat_id=uid, message_id=m["message_id"])
        await self.send(uid, "🙏 Thank you! Your review was sent to the GoldTrend team.")

    async def review_requests(self):
        cutoff = time.time() - self.cfg.review_after_days * 86400
        now = time.time()
        for u in self.db.q("SELECT * FROM users WHERE first_paid>0 AND first_paid<? AND review_state=0 "
                           "AND (expires>? OR vip_expires>?)", cutoff, now, now):
            if u["id"] in self.cfg.admin_ids:
                continue
            self.db.x("UPDATE users SET review_state=1 WHERE id=?", u["id"])
            await self.send(u["id"], self.review_prompt())

    async def admin(self, uid, cmd, args):
        if cmd == "/stats":
            now = time.time()
            basic = self.db.q("SELECT COUNT(*) n FROM users WHERE expires>?", now)[0]["n"]
            vip = self.db.q("SELECT COUNT(*) n FROM users WHERE vip_expires>?", now)[0]["n"]
            total = self.db.q("SELECT COUNT(*) n FROM users")[0]["n"]
            rev = self.db.q("SELECT COALESCE(SUM(price),0) s FROM payments WHERE credited=1")[0]["s"]
            trades = self.db.get_json("trades", [])
            await self.send(uid, f"Users: {total}\nActive Basic: {basic}\nActive VIP: {vip}\n"
                                 f"Revenue: ${rev:,.2f}\nClosed trades since launch: {len(trades)}")
        elif cmd == "/grant" and len(args) >= 2:
            target, days = int(args[0]), int(args[1])
            tier = "vip" if len(args) > 2 and args[2].lower() == "vip" else "basic"
            self.db.touch_user(target, None)
            exp = self.db.extend(target, tier, days)
            await self.invite(target, tier, exp)
            await self.send(uid, f"Granted {days} {tier.upper()} days to {target}.")
        elif cmd == "/postsignal":
            await self.daily_signal(force=True)
            await self.send(uid, "Signal posted.")
        elif cmd == "/testsocial":
            s = await market(self.http, self.cfg.symbol, self.cfg.lookback)
            await self.send_social(s, self.db.get_state("last_signal"), self.db.get_json("position"), None, test=True)
        elif cmd == "/testcard":
            sample = {"entry": 3500.0, "date": "2026-10-01", "exit": 3850.0, "exit_date": "2026-12-01", "result": 0.10}
            await self.post_result_card(sample, [uid], test=True)
        elif cmd == "/postupdate":
            kind = args[0] if args and args[0] in ("midday", "evening") else "evening"
            await self.vip_update(kind, force=True)
            await self.send(uid, f"VIP {kind} update posted.")
        elif cmd in ("/fx", "/fxpause", "/fxresume", "/fxcloseall"):
            if not self.fx:
                await self.send(uid, "The trading agent is not set up. Add OANDA_TOKEN and OANDA_ACCOUNT.")
                return
            try:
                text = await self.fx.command(cmd)
            except Exception as e:
                log.exception("forex command failed")
                text = f"{cmd} did not finish ({type(e).__name__}: {e}). Check your trades in the OANDA app."
            await self.send_plain(uid, text)
        elif cmd in ("/meme", "/memereset"):
            await self.send_plain(uid, self.meme.command(cmd) if self.meme else
                                  "The meme coin bot is off. Add MEME_BOT with the value 1.")
        elif cmd in ("/gold", "/goldreset"):
            await self.send_plain(uid, self.gold.command(cmd, args) if self.gold else
                                  "The gold live test is off. Set GOLD to 1.")
        elif cmd in ("/hunt", "/huntreal", "/huntstop", "/huntsell"):
            await self.send_plain(uid, await self.hunter.command(cmd, args) if self.hunter else
                                  "HUNTER is off. Set HUNT to 1.")

    async def send_plain(self, chat_id, text):
        """No Markdown: names like EUR_USD would break it."""
        try:
            await self.tg("sendMessage", chat_id=chat_id, text=text)
        except Exception:
            log.exception("could not send to %s", chat_id)

    async def hunt_page(self, request):
        text = await self.hunter.public() if self.hunter else "HUNTER is off."
        return web.Response(content_type="text/html", text=(
            '<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
            '<meta http-equiv="refresh" content="30"><title>HUNTER</title>'
            '<body style="font:17px/1.6 system-ui;margin:24px;white-space:pre-wrap;background:#111;color:#eee">'
            + html.escape(text)))

    async def gold_page(self, request):
        return web.Response(content_type="text/html", text=gold.PAGE)

    async def gold_data(self, request):
        if not self.gold:
            return web.Response(status=404, text="The gold live test is off.")
        return web.json_response(self.gold.data(), headers={"Cache-Control": "no-store"})

    async def fx_notify(self, text):
        for uid in self.cfg.admin_ids:
            await self.send_plain(uid, text)

    async def fx_loop(self):
        while True:
            try:
                await self.fx.step()
            except Exception:
                log.exception("forex step failed")
            await asyncio.sleep(300)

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
        self.db.touch_user(uid, cb["from"].get("username"))
        order_id = f"{uid}-{key}-{secrets.token_hex(4)}"
        try:
            url = await self.create_invoice(order_id, plan)
        except Exception:
            log.exception("invoice failed")
            await self.send(uid, "Sorry, payment is unavailable right now. Please try again later.")
            return
        self.db.x("INSERT INTO payments(order_id,user_id,plan,price,status,created) VALUES(?,?,?,?,?,?)",
                  order_id, uid, key, plan["price"], "created", time.time())
        await self.send(uid,
            f"*{plan['label']}* — ${plan['price']:g}\n\n"
            "Tap below to pay with USDT (TRC20, Tron network). "
            "Your channel invite arrives here automatically once the payment is confirmed "
            "(usually a few minutes).",
            [[{"text": "💳 Pay with USDT", "url": url}]])

    async def create_invoice(self, order_id, plan):
        body = {
            "price_amount": plan["price"], "price_currency": "usd",
            "order_id": order_id, "order_description": f"GoldTrend {plan['label']}",
            "ipn_callback_url": f"{self.cfg.public_url}/nowpayments",
        }
        if self.cfg.pay_currency:
            body["pay_currency"] = self.cfg.pay_currency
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
        plan = self.cfg.plans.get(p["plan"])
        if status == "finished" and not p["credited"] and plan:
            paid = float(d.get("price_amount") or 0)
            if paid + 1e-9 < p["price"]:
                log.warning("Paid amount %s below plan price %s for %s", paid, p["price"], order_id)
                return web.Response(text="amount mismatch")
            self.db.x("UPDATE payments SET credited=1 WHERE order_id=?", order_id)
            exp = self.db.extend(p["user_id"], plan["tier"], plan["days"])
            self.db.x("UPDATE users SET first_paid=? WHERE id=? AND (first_paid IS NULL OR first_paid=0)",
                      time.time(), p["user_id"])
            await self.invite(p["user_id"], plan["tier"], exp)
            for a in self.cfg.admin_ids:
                await self.send(a, f"💰 New payment: ${p['price']:g} ({plan['label']}) from {p['user_id']}")
        elif status == "partially_paid":
            await self.send(p["user_id"], "⚠️ Your payment was only partly received. "
                            "Please contact support so we can sort it out.")
        elif status in ("failed", "expired"):
            await self.send(p["user_id"], "Your payment didn't go through. Send /start to try again.")
        return web.Response(text="ok")

    async def invite(self, uid, tier, expires, force=False):
        _, inc, _ = COLS[tier]
        name = "VIP" if tier == "vip" else "Basic"
        chan = self.channel(tier)
        u = self.db.user(uid)
        if chan:
            await self.tg("unbanChatMember", chat_id=chan, user_id=uid, only_if_banned=True)
        if u and u[inc] and not force:
            await self.send(uid, f"✅ Payment received. {name} active until *{self.fmt_date(expires)}*.")
            return
        link = await self.tg("createChatInviteLink", chat_id=chan, member_limit=1,
                             expire_date=int(time.time()) + 86400) if chan else None
        url = link["invite_link"] if link else None
        if url:
            self.db.x(f"UPDATE users SET {inc}=1 WHERE id=?", uid)
        await self.send(uid,
            f"✅ You're in! {name} active until *{self.fmt_date(expires)}*.\n\n"
            + (f"Join the private {name} channel (link works once, for 24 hours):" if url
               else "Your channel invite is being prepared — send /join in a few minutes."),
            [[{"text": f"Join GoldTrend {name}", "url": url}]] if url else None)

    # --- signal + position tracking ---
    async def daily_signal(self, force=False):
        now = datetime.now(timezone.utc)
        today = now.strftime("%Y-%m-%d")
        if not (self.channel("basic") or self.channel("vip")):
            return
        if not force and (now.hour < self.cfg.signal_hour_utc or self.db.get_state("last_post") == today):
            return
        s = await market(self.http, self.cfg.symbol, self.cfg.lookback)
        prev = self.db.get_state("last_signal")
        pos = self.db.get_json("position")
        closed_trade = None
        if s["signal"] == "HOLD" and not pos:
            # new position (on a flip, or when the bot starts while the trend is already up)
            pos = {"entry": s["price"], "date": s["date"]}
            self.db.set_json("position", pos)
        elif s["signal"] == "CASH" and pos:
            closed_trade = {**pos, "exit": s["price"], "exit_date": s["date"],
                            "result": s["price"] / pos["entry"] - 1}
            trades = self.db.get_json("trades", [])
            trades.append(closed_trade)
            self.db.set_json("trades", trades)
            self.db.set_state("position", "")
            pos = None
        text = signal_text(s, prev, pos, closed_trade)
        for tier in TIERS:
            await self.send(self.channel(tier), text)
        if closed_trade:
            await self.post_result_card(closed_trade, [self.channel(t) for t in TIERS])
        await self.send_social(s, prev, pos, closed_trade)
        self.db.set_state("last_signal", s["signal"])
        self.db.set_state("last_post", today)
        log.info("Posted signal %s (prev=%s)", s["signal"], prev)

    async def vip_update(self, kind, force=False):
        hour = self.cfg.midday_hour_utc if kind == "midday" else self.cfg.evening_hour_utc
        now = datetime.now(timezone.utc)
        today = now.strftime("%Y-%m-%d")
        key = f"vip_{kind}"
        if not self.channel("vip"):
            return
        if not force and (now.hour < hour or self.db.get_state(key) == today):
            return
        s = await market(self.http, self.cfg.symbol, self.cfg.lookback)
        await self.send(self.channel("vip"), vip_text(kind, s, self.db.get_json("position")))
        self.db.set_state(key, today)

    async def expiries(self):
        now = time.time()
        for tier in TIERS:
            e, inc, rem = COLS[tier]
            name = "VIP" if tier == "vip" else "Basic"
            for u in self.db.q(f"SELECT * FROM users WHERE {e}>? AND {e}<? AND {rem}=0", now, now + 3 * 86400):
                await self.send(u["id"], f"⏰ Your GoldTrend {name} plan ends on *{self.fmt_date(u[e])}*. "
                                "Send /renew to keep getting signals.")
                self.db.x(f"UPDATE users SET {rem}=1 WHERE id=?", u["id"])
            for u in self.db.q(f"SELECT * FROM users WHERE {e}<=? AND {inc}=1", now):
                if u["id"] in self.cfg.admin_ids:
                    continue
                chan = self.channel(tier)
                if chan:
                    await self.tg("banChatMember", chat_id=chan, user_id=u["id"])
                    await self.tg("unbanChatMember", chat_id=chan, user_id=u["id"], only_if_banned=True)
                self.db.x(f"UPDATE users SET {inc}=0 WHERE id=?", u["id"])
                await self.send(u["id"], f"Your GoldTrend {name} plan has ended and you've been removed "
                                "from the channel. Send /renew to come back any time.")

    async def scheduler(self):
        jobs = (self.daily_signal, lambda: self.vip_update("midday"),
                lambda: self.vip_update("evening"), self.expiries, self.review_requests)
        while True:
            for job in jobs:
                try:
                    await job()
                except Exception:
                    log.exception("scheduled job failed")
            await asyncio.sleep(300)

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
    app.router.add_get("/hunt", bot.hunt_page)
    app.router.add_get("/gold", bot.gold_page)
    app.router.add_get("/gold.json", bot.gold_data)
    app.router.add_post("/nowpayments", bot.handle_ipn)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", cfg.port).start()
    log.info("Webhook server on port %s", cfg.port)

    await bot.tg("setMyCommands", commands=[
        {"command": "start", "description": "Plans and payment"},
        {"command": "status", "description": "Your subscription"},
        {"command": "signal", "description": "Today's signal (members)"},
        {"command": "join", "description": "New channel invite (members)"},
    ])
    jobs = [bot.poll(), bot.scheduler()]
    try:
        bot.fx = forex.Agent.from_env(bot.http, bot.db, bot.fx_notify)
    except ValueError as e:         # a bad forex setting must not stop the signal bot
        log.error("Trading agent not started: %s", e)
        await bot.fx_notify(f"Trading agent not started: {e}")
    if bot.fx:
        jobs.append(bot.fx_loop())
    if env("GOLD", "1") == "1":     # on by default; it only has pretend money
        bot.gold = gold.GoldTest(bot.http, bot.db, bot.fx_notify)
        jobs.append(bot.gold.loop())
    if env("HUNT", "1") == "1":     # on by default, with pretend money
        try:
            bot.hunter = hunter.Hunter(bot.http, bot.db, bot.fx_notify, env("SOLANA_KEY"), env("ANYAPI_KEY"), env("SOLANA_RPC"))
            jobs.append(bot.hunter.loop())
        except ValueError as e:     # a bad key must not stop the signal bot
            log.error("HUNTER not started: %s", e)
            await bot.fx_notify(f"HUNTER not started: {e}")
    elif env("MEME_BOT") == "1":    # not both: they would share Jupiter's free limit
        bot.meme = meme.MemeBot(bot.http, bot.db, bot.fx_notify)
        jobs.append(bot.meme.loop())
    await asyncio.gather(*jobs)


if __name__ == "__main__":
    asyncio.run(main())
