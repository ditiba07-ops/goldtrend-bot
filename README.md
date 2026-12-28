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
2. Tap **uploading an existing file**, and upload: `bot.py`, `forex.py`, `meme.py`, `hunter.py`, `gold.py`, `requirements.txt`, `Procfile`, `Dockerfile`, `README.md`.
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

## Trading agent (demo account only)

An automatic trader inside the same bot, on an **OANDA practice account** (play money). It cannot trade real money.
It buys gold and nine stock indices (S&P 500, Nasdaq 100, Germany, UK, France, Euro 50, Japan, Hong Kong, Australia),
each only while its price is above that of a year earlier. It holds for months, so most days nothing happens.

**Test results**, daily prices, after spread, interest and a 2.5% yearly broker fee (not real trading):

| | Oct 2001 - Dec 2026 | 2001-07 | 2008-12 | 2013-19 | 2020-26 |
|---|---|---|---|---|---|
| **Agent, per year** | **+2.9%** ($10,000 became $20,661) | +7.3% | +0.2% | +0.4% | +3.4% |
| Agent, worst drop | 13% | 11% | 9% | 11% | 13% |
| Holding all of it all the time, per year | +4.0% | +7.3% | +1.5% | +1.5% | +5.3% |
| Holding, worst drop | 15% | 11% | 14% | 11% | 15% |

- It lost money in 8 of the 25 full years. The worst was 2018 (-7.1%), the best 2025 (+20.6%).
- The profit comes from owning gold and shares while they rose, not from clever timing: just holding did better.
- Gold and US shares were picked knowing they did well. The future can be worse.
- **Currencies were dropped because they did not make money.** Trend following (and its opposite) in 28 pairs lost in
  all 16 versions tried on 1999-2012 data. Interest-rate, value and momentum strategies came out between -5% and +3%
  a year, and none was reliable (`forex_research.py`).

**Setup**

1. Open a free demo (practice) account at **oanda.com**. Check that OANDA offers accounts with API access **and index and
   gold CFDs** in your country (US accounts do not have them).
2. On the OANDA site, create an **API token** for the practice account and copy the v20 **account number** (like `101-004-1234567-001`).
3. On Railway → Variables, add `OANDA_TOKEN` and `OANDA_ACCOUNT`, then redeploy. Without them the agent is off.
4. Send `/fx` to your Telegram bot. It also shows how many of the markets your account offers.

| Admin command | What it does |
|---|---|
| `/fx` | Account value and open trades |
| `/fxpause` | No new decisions; open trades keep their emergency stops |
| `/fxcloseall` | Close all of the agent's trades and pause |
| `/fxresume` | Start again |

| Optional variable | Default | Meaning |
|---|---|---|
| `FX_SIZE` | `1` | Size of all positions, at most 2. In the test, 2 gave +5.7% a year with a 25% worst drop |
| `FX_MAX_DRAWDOWN_PERCENT` | `15` | Closes everything and pauses after this drop from the high (not part of the test) |
| `FX_INSTRUMENTS` | the ten above | Only trade these, e.g. `XAU_USD,SPX500_USD` |

It decides once a day, after 19:00 New York time. Taking money out of the account looks like a loss to the safety stop:
send `/fxresume` afterwards. Markets where you opened a trade yourself are left alone. If you close one of the agent's
trades by hand, it waits until that market's trend has turned down and up again. A small account cannot buy every market.
Price jumps can fill a stop at a worse price than planned.

Repeat the tests: see the top of `forex_backtest.py` and `forex_research.py`.

## AURIX, the Solana meme coin bot (pretend money only)

Finds Solana meme coins of any age on DexScreener and GeckoTerminal and trades them with **pretend money**. It has no
wallet and cannot place real orders. Each pretend trade is filled at a live Jupiter quote, so pool fees and price impact
are real; $0.03 per swap is added for the network (an estimate). Real trading can still be worse: prices move before an
order arrives, and orders can fail.

Five accounts of $100 are compared. Each trade is $10, with at most 10 coins open:

| Account | Buys | Takes profit | Cuts the loss |
|---|---|---|---|
| RISING | coins up 5-30% in an hour on growing volume | 20% below the best price | -15% |
| BIG | rising coins with at least $300,000 in the pool | +10% | -10% |
| CLIMB | coins climbing steadily for a day | 20% below the best price | -15% |
| DIP | coins up 20% on the day that just fell 10% in 15 minutes | +30% | -15% |
| LUCK | safe coins at random | 20% below the best price | -15% |

LUCK is the comparison: a strategy that does not beat it has found nothing. The report says "Not proven" until an account
has 200 closed trades, is in profit, beats LUCK, and stays in profit without its best trade.

Protection: a coin must pass RugCheck, and Jupiter must offer at least 97% of the money back for selling it straight away.
A coin that cannot be sold for 30 minutes counts as a full loss. An account that is down 10% on the day stops buying until
the next day (UTC). This lowers the risk of scams but cannot remove it.

**It has not been shown to make money.** Do not use these rules with real money or sell them as signals.

**Setup:** on Railway → Variables add `HUNT` = `0` and `MEME_BOT` = `1` and redeploy. You get a report every evening. Admin commands:
`/meme` (result now, open losses included) and `/memereset` (start again at $100).

## HUNTER, the meme coin bot that can use real money

It looks for one good Solana meme coin instead of making many trades. It holds one coin at a time and buys at most two a
day, often none. **It has not been shown to make money. Use only money you can lose completely.**

A coin must pass all of these:

1. **Early:** up 5-150% in a day, not jumping or crashing right now, at least 6 hours old, at least $50,000 in the pool, and
   a total value of at most 50 times the pool (far more is typical of fake coins).
2. **Scam check:** RugCheck finds no danger and most of the pool is locked.
3. **Real people on X:** at least 5 different accounts, each older than 180 days with 100 followers, wrote about its exact
   address in the last 6 hours, and not fewer in the newest 3 hours. Adverts ("DM me", "20X on my call") and copies do not count.
4. **It can be sold:** Jupiter offers at least 97% back for selling it straight away. With real money, Solana also does a
   trial run of the buy first.

One coin gets half of the wallet, at most $25. It sells at +30%, at -15%, or after 48 hours. A sudden crash can lose much
more than 15%. With real money it stops buying after losing 30% of the start amount.

**Setup** (Railway → Variables; never send these keys to anyone, not in a chat either):

| Variable | Value |
|---|---|
| `HUNT` | Not needed: HUNTER is on with pretend money. `0` turns it off (AURIX only runs when HUNTER is off) |
| `ANYAPI_KEY` | Key from getanyapi.com for searching X. Without it there are at most 10 free searches a day, and no real money. With it at most 40 searches a day, about $0.50 a month; the smallest top-up is $10 |
| `SOLANA_KEY` | Only for real money: the private key of a **new** Solana wallet used for nothing else |
| `SOLANA_RPC` | Optional: your own Solana server address, if the free public one is too slow |

The wallet needs **SOL**, at least $10. Without `SOLANA_KEY` everything is pretend money. With it, it is still pretend money
until you send `/huntreal YES`. The bot needs the volume from the main setup, because it stores the open coin there.

Admin commands: `/hunt` (result now), `/huntreal` (real money), `/huntstop` (no new buys, an open coin is still sold),
`/huntsell` (sell the open coin now). The page `/hunt` on your Railway address shows the pretend result to anyone who has
the link; it never shows real money or the wallet. To take money out, send `/huntstop`, then `/huntsell`, and move the SOL in your wallet app.

## GoldTrend, the MetaTrader 5 robot

`GoldTrend.mq5` trades the signal bot's rule on a broker account: once a day it owns gold if the last close is above the close 60
trading days earlier, otherwise nothing. One position, no selling short, no adding to losers. It works on demo and real accounts.

**Test results**, gold futures prices January 2001 - December 2026, after spread and interest of 2.5% above the US rate (not real trading):

| | Per year | Worst drop |
|---|---|---|
| Size 0.5 (default) | +2.1% | 21% |
| Size 1 | +3.8% | 37% |
| Size 2 | +6.2% | 60% |
| Owning a gold bar, no interest | +10.5% | 44% |

- It wins only 38% of its trades. It lost money in 10 of the 26 years, with three bad years in a row (2013-15: -11%, -9%, -14% at size 1).
- Simply owning gold did much better: broker interest eats most of the robot's profit. The future can be worse than the test.
- Its logic was checked by replaying these prices through the robot's code outside MetaTrader. **Run it on a demo account first.**

**Setup:** on a computer with MetaTrader 5, put the file in `MQL5/Experts`, press **Compile** in MetaEditor, drag it onto a gold chart
(XAUUSD) and switch on **Algo Trading**. On a real account also type `YES` in `RealMoney`. The smallest order is usually 0.01 lot (1 ounce), so with gold at
$3,570 it needs about $7,150 at size 0.5 or $3,570 at size 1; with less it does not trade.
After a 30% drop from the account's high (`MaxDrop`) it sells and stops for good. Taking money out of the account counts as a drop.

Repeat the test: see the top of `trend_backtest.py`.

## Gold martingale (experiment, demo only)

`GoldMartingale.mq5` is a MetaTrader 5 robot that adds bigger positions as gold moves against it, like the "99% win rate"
robots on TikTok. **It wins almost every time and still loses money.** The MetaTrader robot refuses real accounts.

**Test results**, a new $10,000 account every week from January 2025 to December 2026, each run for 90 days (91 overlapping accounts):

| | Trades won | Accounts blown up | Accounts in profit | Middle account ends at |
|---|---|---|---|---|
| Classic: doubles up to 8 positions, no stop | 98.9% | 100% | 2% | $2,505 |
| Classic at a quarter of the size | 99.5% | 96% | 4% | $1,435 |
| Capped (the robot's default): x1.5, 5 positions, 3% stop | 93.4% | 0% | 8% | $7,305 |
| One position, no adding | 94.8% | 0% | 11% | $9,512 |

Choosing buy or sell at random did about as well. Do not use it with real money or sell it as signals.

**Setup:** on a computer with MetaTrader 5, open a **demo** account of the "hedging" type with $10,000. In MetaEditor create an
Expert Advisor called `GoldMartingale`, paste the file in and press **Compile**. Drag it onto a gold chart (XAUUSD) and switch on
**Algo Trading**. For the classic version set `Multiplier` 2, `MaxLevels` 8, `BasketStop` 0. View > Strategy Tester replays the past.

Repeat the test: see the top of `martingale_backtest.py`.

### Live test

The bot runs Classic, Capped and No adding (one position) and "just holding gold" on the **live** gold price, with $10,000 of pretend money each. It is on by
default (`GOLD` = `0` turns it off), has no broker and cannot place real orders. Open the page `/gold` on your Railway address
(anyone with the link can see it). You also get a report every evening and a message when a robot blows up. Admin commands: `/gold` (result now) and
`/goldreset YES` (start again). It needs the volume from the main setup, or every update starts the test again.

## Before charging people

- Results shown are a backtest, not live trading. Keep the risk warning on your site and in the bot.
- Selling trading signals may need a license or registration where you live (e.g. North Macedonia / EU). Check with a local lawyer.
