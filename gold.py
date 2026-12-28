"""
Live gold martingale test with PRETEND money: three robots with $10,000 each on the live gold price, and gold simply
bought and held for comparison. It has no broker and cannot place real orders.

The rules are the ones in martingale_backtest.py, which uses the Robot below. Prices are Binance PAXG/USDT (a token that
follows gold). Each 5-minute candle is played when it has closed, also those missed while the bot was off.
Web page: /gold   Telegram (admins): /gold and /goldreset YES
"""
import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone

log = logging.getLogger("goldtrend")

URL = "https://data-api.binance.vision/api/v3/"
SYMBOL = "PAXGUSDT"
CANDLE = 300
MONEY = 10_000

SPREAD = 0.0002               # full spread, paid once per position
INTEREST = 0.06 / 288 / 365   # per candle, on long positions
LEVERAGE = 100
STOP_OUT = 0.5                # broker closes everything when equity is below half of the margin


@dataclass
class Rules:
    start: float = 0.4        # first position / account value ($10,000: 1 ounce at $4,000 = 0.01 lot)
    multiplier: float = 2.0
    step: float = 0.003
    target: float = 0.002
    levels: int = 8
    basket_stop: float = 0.0  # share of the account; 0 = none


CLASSIC = Rules()
CAPPED = Rules(multiplier=1.5, levels=5, basket_stop=0.03)
SINGLE = Rules(levels=1, basket_stop=0.03)
ROBOTS = {"classic": ("Classic", CLASSIC), "capped": ("Capped", CAPPED), "single": ("No adding", SINGLE)}


class Robot:
    """One account that starts at 1.0. Everything in it can be saved as JSON (vars) and loaded again."""

    def __init__(self, saved=None):
        self.balance, self.peak, self.drop = 1.0, 1.0, 0.0
        self.side = 0
        self.units = self.cost = self.size = self.next_add = self.paid = 0.0    # cost = sum of units * entry price
        self.entries = []           # [time, price, units] of the open positions
        self.trades = self.wins = 0
        self.blown = None
        if saved:
            vars(self).update(saved)

    def value(self, price):
        """The account with everything closed at this price."""
        return max(0.0, self.balance + self.side * (self.units * price - self.cost))

    def _pay(self, fee):
        self.paid -= fee
        self.balance -= fee

    def _close(self, price, t, out):
        profit = self.side * (self.units * price - self.cost)
        self.balance += profit
        self.trades += 1
        self.wins += profit + self.paid > 0
        out.append((profit + self.paid, len(self.entries), t))
        self.units, self.cost, self.entries = 0.0, 0.0, []

    def candle(self, bar, side, rules):
        """Play one closed candle. side is the direction of a new basket if nothing is open. Returns closed baskets."""
        out = []
        if self.blown:
            return out
        t, o, h, lo, c = bar
        if not self.units:
            self.side = side
            self.size = self.units = self.balance * rules.start / o
            self.cost, self.next_add = self.size * o, o * (1 - side * rules.step)
            self.entries, self.paid = [[t, o, self.size]], 0.0
            self._pay(self.size * o * SPREAD)
        side = self.side
        worst, best = (lo, h) if side > 0 else (h, lo)
        added = refused = False
        while True:                                 # walk to the worst price, one event at a time
            can_add = not refused and len(self.entries) < rules.levels and side * (self.next_add - worst) >= 0
            point = self.next_add if can_add else worst
            if rules.basket_stop:                   # price where the basket has lost its limit
                limit = rules.basket_stop * (self.balance - self.paid)
                stop = self.cost / self.units - side * (limit + self.paid) / self.units
                if side * (stop - point) >= 0:      # a candle that opens beyond the stop is filled at its open
                    self._close(o if side * (stop - o) > 0 else stop, t, out)
                    break
            equity = self.balance + side * (self.units * point - self.cost)
            if equity < STOP_OUT * self.units * point / LEVERAGE:
                self._close(point, t, out)
                self.blown = t
                break
            if not can_add:
                break
            price = o if side * (self.next_add - o) > 0 else self.next_add
            size = self.size * rules.multiplier
            if (self.units + size) * price / LEVERAGE > equity:     # not enough margin: the order is refused
                refused = True
                continue
            self.size = size
            self.units += size
            self.cost += size * price
            self._pay(size * price * SPREAD)
            self.entries.append([t, price, size])
            self.next_add = price * (1 - side * rules.step)
            added = True
        if self.units:
            self.drop = max(self.drop, 1 - self.value(worst) / self.peak)
            goal = self.cost / self.units * (1 + side * rules.target)
            if not added and side * (best - goal) >= 0:
                self._close(goal, t, out)
            elif side > 0:
                self._pay(self.units * c * INTEREST)
        self.balance = max(self.balance, 0.0)
        self.drop = max(self.drop, 1 - self.balance / self.peak)
        self.peak = max(self.peak, self.balance)
        return out


def direction(closes):
    """Bet against the last hour's move. closes: at least 13, newest last."""
    return 1 if closes[-1] < closes[-13] else -1


def money(v, sign=False):
    v *= MONEY
    return ("−" if v < 0 else "+" if sign else "") + f"${abs(v):,.{2 if sign and abs(v) < 100 else 0}f}"


def when(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%d %b %H:%M")


class GoldTest:
    def __init__(self, http, db, notify):
        self.http, self.db, self.notify = http, db, notify
        self.price, self.price_at = None, 0
        self.load(db.get_json("goldtest"))

    def load(self, s=None):
        self.s = s or {"started": None, "last": 0, "first": None, "closes": [], "curve": [], "log": [], "reported": ""}
        saved = self.s.get("robots", {})
        self.robots = {k: Robot(saved.get(k)) for k in ROBOTS}

    def save(self):
        self.s["robots"] = {k: vars(r) for k, r in self.robots.items()}
        self.db.set_json("goldtest", self.s)

    async def get(self, path, **params):
        async with self.http.get(URL + path, params={"symbol": SYMBOL, **params}) as r:
            r.raise_for_status()
            return await r.json()

    async def step(self, now=None):
        now, s = now or time.time(), self.s
        messages = []
        while True:
            args = {"startTime": (s["last"] + CANDLE) * 1000} if s["last"] else {}
            rows = await self.get("klines", interval="5m", limit=1000 if s["last"] else 14, **args)
            if s is not self.s:             # /goldreset came while waiting
                return
            bars = [(k[0] // 1000, *map(float, k[1:5])) for k in rows if k[0] // 1000 + CANDLE <= now]
            if not bars:
                break
            if not s["last"]:               # first start: only remember the last hour, trade from the next candle
                s.update(started=bars[-1][0] + CANDLE, first=bars[-1][4], last=bars[-1][0], closes=[b[4] for b in bars][-13:])
                messages.append("🥇 Gold live test started: three robots with $10,000 of PRETEND money each. "
                                "Send /gold any time, or open the page /gold on your Railway address.")
            else:
                for bar in bars:
                    messages += self.play(bar)
            if len(rows) < 1000:
                break
        price = await self.get("ticker/price")
        if s is not self.s:
            return
        self.price, self.price_at = float(price["price"]), now
        today = datetime.fromtimestamp(now, timezone.utc)
        if today.hour >= 19 and s["reported"] != today.strftime("%Y-%m-%d"):
            s["reported"] = today.strftime("%Y-%m-%d")
            messages.append(self.report())
        self.save()                         # before telling, so that nothing is told or traded twice
        for m in messages:
            await self.notify(m)

    def play(self, bar):
        s, messages = self.s, []
        side = direction(s["closes"])
        for k, (name, rules) in ROBOTS.items():
            r = self.robots[k]
            alive = not r.blown
            for profit, positions, t in r.candle(bar, side, rules):
                s["log"].append([k, t, profit, positions])
            if alive and r.blown:
                messages.append(f"💥 {name} blew up. It won {r.wins} of {r.trades} trades and has {money(r.balance)} left "
                                "of its pretend $10,000.")
        s["log"] = s["log"][-60:]
        s["closes"] = (s["closes"] + [bar[4]])[-13:]
        s["last"] = bar[0]
        if bar[0] % 3600 == 3600 - CANDLE:              # one point an hour, thinned out when there are many
            s["curve"].append([bar[0] + CANDLE, *(round(self.robots[k].value(bar[4]), 5) for k in ROBOTS),
                               round(self.held(bar[4]), 5)])
            if len(s["curve"]) > 1500:
                s["curve"] = s["curve"][::2]
        return messages

    def held(self, price):
        return price / self.s["first"] - SPREAD

    def data(self):
        """For the web page."""
        s = self.s
        if not s["last"] or not self.price:
            return {"ready": False}
        robots = []
        for k, (name, _) in ROBOTS.items():
            r = self.robots[k]
            robots.append({"key": k, "name": name, "value": r.value(self.price) * MONEY, "trades": r.trades, "wins": r.wins,
                           "drop": r.drop, "blown": r.blown, "side": r.side, "entries": [[t, p] for t, p, _ in r.entries],
                           "open": r.side * (r.units * self.price - r.cost) * MONEY})
        return {"ready": True, "price": self.price, "at": self.price_at, "started": s["started"], "robots": robots,
                "hold": self.held(self.price) * MONEY, "curve": s["curve"],
                "log": [[ROBOTS[k][0], t, p * MONEY, n] for k, t, p, n in s["log"][-12:][::-1]]}

    def report(self):
        s = self.s
        if not s["last"] or not self.price:
            return "🥇 The gold live test is starting. Try again in a minute."
        days = (self.price_at - s["started"]) / 86400
        out = ["🥇 Gold live test (pretend money, live prices)",
               f"Day {int(days) + 1}, gold {self.price:,.2f}. Each started with $10,000.", ""]
        for k, (name, _) in ROBOTS.items():
            r = self.robots[k]
            out.append(f"{name}: {money(r.value(self.price))}, won {r.wins} of {r.trades}"
                       + (f", BLOWN UP {when(r.blown)} UTC" if r.blown else f", {len(r.entries)} open"))
        out.append(f"Just holding gold: {money(self.held(self.price))}")
        if days < 90:
            out += ["", "Too early to judge: a martingale looks good until the one trade that takes it all."]
        return "\n".join(out)

    def command(self, cmd, args=()):
        if cmd == "/goldreset":
            if list(args) != ["YES"]:
                return "This deletes the results so far and starts again with $10,000 each. To do it, send: /goldreset YES"
            self.load()
            self.save()
            return "Starting again within a minute."
        return self.report()

    async def loop(self):
        while True:
            try:
                await self.step()
            except Exception:
                log.exception("gold test step failed")
            await asyncio.sleep(20)


PAGE = """<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Gold live test</title><style>
:root{color-scheme:light dark;--bg:light-dark(#ffe3dc,#1c1512);--ink:light-dark(#1a1817,#fbeae5);--soft:light-dark(#5e4b46,#c7aea7);
--line:light-dark(#e3bdb3,#46362f);--classic:light-dark(#990f3d,#ee4f7d);--capped:light-dark(#00799c,#00a3bf);--single:light-dark(#8a5a00,#c98a1b);--hold:var(--ink)}
*{box-sizing:border-box}body{margin:auto;max-width:760px;padding:20px 16px 40px;background:var(--bg);color:var(--ink);font:16px/1.5 system-ui,sans-serif}
h1{font-size:32px;line-height:1.1;margin:0 0 4px}h2{font-size:20px;margin:28px 0 4px}p{margin:0 0 8px}.soft{color:var(--soft);font-size:14px}
article{border-top:2px solid var(--ink);padding:10px 0;display:grid;grid-template-columns:1fr auto;gap:0 12px}article b{font-size:28px;line-height:1.2;font-variant-numeric:tabular-nums}
article h3{margin:0;font-size:18px;display:flex;align-items:center;gap:8px}article h3 i{width:18px;border-top:4px solid}article p{grid-column:1/-1;margin:0;font-size:15px}
.bad{font-weight:700;color:var(--classic)}svg{width:100%;height:240px;display:block}svg text{fill:var(--soft);font-size:13px}
li{display:flex;justify-content:space-between;gap:12px;border-top:1px solid var(--line);padding:6px 0;font-size:15px;font-variant-numeric:tabular-nums}ul{list-style:none;margin:0;padding:0}</style>
<h1>Gold live test</h1><p id="top">Waiting for the first prices…</p><div id="cards"></div>
<h2>Account value</h2><svg id="chart" role="img" aria-label="Account values over time, also listed above"></svg>
<h2>Latest closed trades</h2><ul id="log"></ul>
<p class="soft" style="margin-top:20px">Pretend money on live prices of PAXG/USDT, a token that follows gold, from Binance. No broker is connected. Trades are worked out when each 5-minute candle closes. Costs, interest and 1:100 leverage are estimates, and a real broker can be worse.</p>
<script>{
const $=i=>document.getElementById(i),usd=v=>'$'+Math.round(v).toLocaleString('en-US'),
sg=v=>(v<0?'−$':'+$')+Math.abs(v).toLocaleString('en-US',{maximumFractionDigits:2,minimumFractionDigits:2}),
at=t=>new Date(t*1000).toLocaleString('en-GB',{day:'numeric',month:'short',hour:'2-digit',minute:'2-digit'}),
card=(k,n,v,t)=>`<article><h3><i style="border-color:var(--${k})"></i>${n}</h3><b>${usd(v)}</b><p>${t}</p></article>`;let d;
function draw(){const s=$('chart'),w=s.clientWidth,h=240,R=w-62,B=h-24,keys=['classic','capped','single','hold'],
 pts=[[d.started,1,1,1,1],...d.curve,[d.at,...d.robots.map(r=>r.value/1e4),d.hold/1e4]],all=pts.flatMap(p=>p.slice(1));
 let lo=Math.min(...all),hi=Math.max(...all);const pad=Math.max((hi-lo)*.1,.005);lo=Math.max(0,lo-pad);hi+=pad;
 const x0=pts[0][0],x1=Math.max(d.at,x0+3600),X=t=>(t-x0)/(x1-x0)*R,Y=v=>10+(hi-v)/(hi-lo)*(B-10);let g='';
 for(let i=0;i<4;i++){const v=lo+(hi-lo)*i/3;g+=`<path d="M0 ${Y(v)}H${R}" stroke="var(--line)"/><text x="${R+6}" y="${Y(v)+4}">${usd(v*1e4)}</text>`}
 keys.forEach((k,j)=>g+=`<path d="M${pts.map(p=>X(p[0]).toFixed(1)+' '+Y(p[j+1]).toFixed(1)).join('L')}" fill="none" stroke="var(--${k})" stroke-width="2"${k=='hold'?' stroke-dasharray="5 4"':''}/>`);
 s.innerHTML=g+`<text x="0" y="${h-4}">${at(x0)}</text><text x="${R}" y="${h-4}" text-anchor="end">${at(d.at)}</text>`}
function show(){if(!d.ready)return;const old=Date.now()/1000-d.at>180;
 $('top').textContent=`Day ${Math.floor((d.at-d.started)/86400)+1}. Gold is ${d.price.toLocaleString('en-US',{minimumFractionDigits:2})}, ${old?'NOT live, last price from ':'updated '}${at(d.at)}. Each robot started with $10,000 of pretend money.`;
 $('cards').innerHTML=d.robots.map(r=>card(r.key,r.name,r.value,(r.trades?`Won ${r.wins} of ${r.trades} trades. `:'No closed trades yet. ')+(r.blown?`<span class="bad">Blown up ${at(r.blown)}.</span>`:
  r.entries.length?`Betting gold goes ${r.side>0?'up':'down'} with ${r.entries.length} position${r.entries.length>1?'s':''}, now ${sg(r.open)}. `:'Nothing open. ')+`Worst drop ${(r.drop*100).toFixed(1)}%.`)).join('')+card('hold','Just holding gold',d.hold,'Bought once at the start, no robot.');
 $('log').innerHTML=d.log.map(x=>`<li><span>${x[0]}, ${at(x[1])}, ${x[3]} position${x[3]>1?'s':''}</span><span class="${x[2]<0?'bad':''}">${sg(x[2])}</span></li>`).join('')||'<li>None yet</li>';draw()}
async function load(){try{const r=await fetch('/gold.json');if(r.ok)d=await r.json();else if(!d)$('top').textContent='The gold test is off.'}catch{}if(d)show()}
addEventListener('resize',()=>d&&d.ready&&draw());load();setInterval(load,15000)}</script></html>"""
