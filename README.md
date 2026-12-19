# GoldTrend Telegram bot — setup from your phone

You need four free accounts: **Telegram**, **NOWPayments**, **GitHub** and **Railway**.
Do everything in your phone's web browser, except the Telegram steps, which happen in the Telegram app.

---

## 1. Create the bot (Telegram app, 2 min)

1. Open Telegram, search **@BotFather**, send `/newbot`.
2. Choose a name (e.g. *GoldTrend Signals*) and a username ending in `bot` (e.g. `GoldTrendSignalBot`).
3. BotFather replies with a **token** like `123456:ABC...`. Copy it — this is `TELEGRAM_TOKEN`. Keep it secret.

## 2. Create the private channel (Telegram app, 2 min)

1. New Channel → name it *GoldTrend Signals* → choose **Private**.
2. Channel settings → Administrators → Add Admin → search your bot's username → add it.
   Make sure **Invite users via link** and **Ban users** are switched on.
3. Nothing else to copy: the bot detects the channel by itself once it's running.

## 3. NOWPayments (browser, 10 min)

1. Sign up at **nowpayments.io**.
2. Settings → Payment settings → add your **payout wallet** (e.g. your USDT wallet). This is where your money goes.
3. Settings → Payments → **API keys** → create one. Copy it → `NOWPAYMENTS_API_KEY`.
4. Settings → Payments → **IPN secret key** → generate. Copy it → `NOWPAYMENTS_IPN_SECRET`.
5. NOWPayments may ask you to verify your account before you can receive payments.

## 4. Put the code on GitHub (browser, 5 min)

1. Sign up at **github.com** → **+** → New repository → name `goldtrend-bot` → **Private** → Create.
2. Tap **uploading an existing file**, and upload: `bot.py`, `requirements.txt`, `Procfile`, `Dockerfile`, `README.md`.
   (Unzip `goldtrend-bot.zip` first in your phone's Files app.)
3. Commit changes.

## 5. Run it on Railway (browser, 10 min, about $5/month)

1. Sign up at **railway.com** with your GitHub account.
2. New Project → **Deploy from GitHub repo** → pick `goldtrend-bot`.
3. Open the service → **Variables** → add:

| Variable | Value |
|---|---|
| `TELEGRAM_TOKEN` | from step 1 |
| `NOWPAYMENTS_API_KEY` | from step 3 |
| `NOWPAYMENTS_IPN_SECRET` | from step 3 |
| `PUBLIC_URL` | your Railway address (next step) |
| `DB_PATH` | `/data/goldtrend.db` |
| `ADMIN_IDS` | your Telegram ID (step 6) |

4. **Settings → Networking → Generate Domain**. Copy the address (e.g. `https://goldtrend-bot-production.up.railway.app`) into `PUBLIC_URL`.
5. Right-click/long-press the service → **Attach volume** → mount path `/data`. This keeps your subscriber list safe across restarts.
6. Redeploy. Open your Railway address — it should say *GoldTrend bot is running*.

## 6. Finish

1. In Telegram, open your bot and send `/myid`. Put that number in `ADMIN_IDS` on Railway and redeploy.
2. In the channel, remove and re-add the bot as admin. The bot messages you: *Connected to channel*.
3. Send `/postsignal` to the bot — today's signal appears in the channel.
4. Send `/start` and buy the cheapest plan yourself once to test the whole payment flow.

---

## Commands

| Who | Command | What it does |
|---|---|---|
| Everyone | `/start` | Plans and crypto payment |
| Everyone | `/status` | Subscription end date |
| Members | `/signal` | Today's signal |
| Members | `/join` | New channel invite if they left |
| Admin | `/stats` | Users, active members, revenue |
| Admin | `/grant <id> <days>` | Give free days (e.g. to a tester) |
| Admin | `/postsignal` | Post today's signal now |

## How it works

- **Payment:** tapping a plan creates a NOWPayments invoice. When it's paid, NOWPayments calls `PUBLIC_URL/nowpayments`; the bot checks the signature, extends the subscription and sends a one-time channel invite.
- **Signal:** every day after 01:00 UTC the bot reads the last closed daily PAXG/USDT candle from Binance and posts HOLD (gold up over 60 days) or CASH. A flip is posted as **SIGNAL CHANGE**.
- **Renewals:** reminder 3 days before the end; on expiry the member is removed from the channel. `/renew` buys more time, added on top.
- **Prices:** change `PLANS` (format `key:label:price_usd:days`, comma-separated), e.g. `monthly:1 month:29:30,quarterly:3 months:79:90`.

## Before charging people

- Results shown are a backtest, not live trading. Keep the risk warning on your site and in the bot.
- Selling trading signals may need a license or registration where you live (e.g. North Macedonia / EU). Check with a local lawyer.
