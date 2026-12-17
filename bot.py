"""Crypto paper-trading bot (longs + shorts + news filter). Fake money only.
Runs once per call; GitHub Actions calls it every 15 minutes."""
import json, os, re, time, urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

# ---- settings you can change ----
START_BALANCE = 10000.0   # fake starting cash
POSITION_PCT = 0.10       # each trade uses 10% of total equity
MAX_OPEN = 5              # max trades open at once (longs + shorts combined)
ALLOW_SHORTS = True       # set to False for longs only
SL_ATR, TP_ATR = 1.5, 3.0 # stop-loss / take-profit distance in ATRs
MIN_DOLLAR_VOL = 250_000  # skip thin coins (24h dollar volume)
FEE = 0.002               # 0.2% fee per side, to keep results realistic
STABLES = {"USDT", "USDC", "DAI", "PYUSD", "EURC", "GUSD", "PAX", "UST"}
PING_ON_OPEN = True       # @everyone when a trade opens
PING_ON_CLOSE = True      # @everyone when a trade closes
PING_ON_REPORT = False    # @everyone on the morning report
TIMEZONE = "America/New_York"  # your time zone, for the morning report
REPORT_HOUR = 7           # morning report at 7:00 AM in that time zone
USE_NEWS_FILTER = True    # skip longs on bad news and shorts on good news
NEWS_HOURS = 6            # only headlines from the last 6 hours count
NEWS_FEEDS = ["https://www.coindesk.com/arc/outboundfeeds/rss/",
              "https://cointelegraph.com/rss",
              "https://decrypt.co/feed"]
NAMES = {"BTC": "bitcoin", "ETH": "ethereum", "XRP": "ripple", "SOL": "solana", "DOGE": "dogecoin",
         "ADA": "cardano", "AVAX": "avalanche", "LINK": "chainlink", "DOT": "polkadot", "LTC": "litecoin",
         "SHIB": "shiba inu", "ZEC": "zcash", "XLM": "stellar", "HBAR": "hedera", "TRX": "tron"}
BEAR_RE = re.compile(r"\b(hack\w*|exploit\w*|delist\w*|lawsuit|sued|sues|fraud\w*|bankrupt\w*|insolven\w*|"
                     r"rug pull|outage|investigat\w*|crash\w*|plunge\w*|banned?|stolen|drain\w*)\b", re.I)
BULL_RE = re.compile(r"\b(etf approv\w*|approv\w*|partnership|listing|upgrade|adoption|surge\w*|"
                     r"rall(?:y|ies|ied)|record high|launch\w*)\b", re.I)
# ----------------------------------

API = "https://api.exchange.coinbase.com"
WEBHOOK = os.environ.get("DISCORD_WEBHOOK", "")
STATE = "state.json"
SENT = []  # messages posted during this run


def get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "paper-bot"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def discord(msg, ping=False):
    if ping:
        msg = "@everyone " + msg
    print(msg)
    SENT.append(msg)
    if not WEBHOOK:
        return
    payload = {"content": msg}
    if ping:
        payload["allowed_mentions"] = {"parse": ["everyone"]}
    req = urllib.request.Request(WEBHOOK, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json", "User-Agent": "paper-bot"})
    try:
        urllib.request.urlopen(req, timeout=20)
    except Exception as e:
        print("discord error:", e)


def candles(pid):
    rows = get(f"{API}/products/{pid}/candles?granularity=900")  # 15-minute candles
    rows.sort(key=lambda r: r[0])  # [time, low, high, open, close, volume]
    return rows


def load_news():
    """Recent headlines from free crypto RSS feeds. Failures are skipped, never fatal."""
    items, cutoff = [], time.time() - NEWS_HOURS * 3600
    for url in NEWS_FEEDS:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 paper-bot"})
            root = ET.fromstring(urllib.request.urlopen(req, timeout=20).read())
            for it in root.iter("item"):
                title = (it.findtext("title") or "").strip()
                try:
                    ts = parsedate_to_datetime(it.findtext("pubDate")).timestamp()
                except Exception:
                    ts = time.time()
                if title and ts >= cutoff:
                    items.append(title)
        except Exception as e:
            print("news feed failed", url, e)
    return items


def news_flags(items, sym):
    """Headlines that mention this coin, split into bullish and bearish."""
    name = NAMES.get(sym)
    sym_re = re.compile(r"\b" + re.escape(sym) + r"\b")  # symbol must be uppercase
    bull, bear = [], []
    for t in items:
        if not (sym_re.search(t) or (name and name in t.lower())):
            continue
        if BEAR_RE.search(t):
            bear.append(t)
        if BULL_RE.search(t):
            bull.append(t)
    return bull, bear


def ema(vals, n):
    k, e, out = 2 / (n + 1), vals[0], [vals[0]]
    for v in vals[1:]:
        e = v * k + e * (1 - k)
        out.append(e)
    return out


def rsi(c, n=14):
    g = l = 0.0
    for i in range(1, n + 1):
        d = c[i] - c[i - 1]
        g += max(d, 0); l += max(-d, 0)
    g, l = g / n, l / n
    for i in range(n + 1, len(c)):
        d = c[i] - c[i - 1]
        g = (g * (n - 1) + max(d, 0)) / n
        l = (l * (n - 1) + max(-d, 0)) / n
    return 100.0 if l == 0 else 100 - 100 / (1 + g / l)


def atr(rows, n=14):
    trs = []
    for i in range(1, len(rows)):
        h, lo, pc = rows[i][2], rows[i][1], rows[i - 1][4]
        trs.append(max(h - lo, abs(h - pc), abs(lo - pc)))
    return sum(trs[-n:]) / n


def signal(rows):
    """Long: EMA20 > EMA50, price breaks prior 20-candle high, RSI 50-72.
    Short: EMA20 < EMA50, price breaks prior 20-candle low, RSI 28-50."""
    closed = rows[:-1]  # drop the still-forming candle
    if len(closed) < 60:
        return None
    closes = [r[4] for r in closed]
    price = closes[-1]
    dollar_vol = sum(r[5] * r[4] for r in closed[-96:])
    if dollar_vol < MIN_DOLLAR_VOL:
        return None
    e20, e50 = ema(closes, 20)[-1], ema(closes, 50)[-1]
    r_ = rsi(closes)
    hi = max(r[2] for r in closed[-21:-1])
    lo = min(r[1] for r in closed[-21:-1])
    base = {"price": price, "atr": atr(closed), "rsi": r_, "vol": dollar_vol}
    if e20 > e50 and price > hi and 50 < r_ < 72:
        return {**base, "side": "long"}
    if ALLOW_SHORTS and e20 < e50 and price < lo and 28 < r_ < 50:
        return {**base, "side": "short"}
    return None


def pos_value(p, price):
    if p.get("side", "long") == "short":
        return p["cost"] + p["qty"] * (p["entry"] - price)
    return p["qty"] * price


def pos_pct(p, price):
    if p.get("side", "long") == "short":
        return (1 - price / p["entry"]) * 100
    return (price / p["entry"] - 1) * 100


def success_rate(st):
    """Real win rate from closed trades only. Nothing is estimated."""
    n = len(st["closed"])
    if n == 0:
        return "Success rate: n/a (no closed trades yet)"
    w = sum(1 for c in st["closed"] if c["pnl"] > 0)
    return f"Success rate: {w / n * 100:.0f}% ({w} wins / {n} closed trades)"


def fear_greed():
    try:
        d = get("https://api.alternative.me/fng/")["data"][0]
        return int(d["value"]), d["value_classification"]
    except Exception:
        return None, ""


def morning_report(st, equity):
    closed = st["closed"]
    n = len(closed)
    wins = sum(1 for c in closed if c["pnl"] > 0)
    if n:
        record = f"Win {wins / n * 100:.0f}% | Loss {(n - wins) / n * 100:.0f}% ({n} closed trades)"
    else:
        record = "Win n/a | Loss n/a (no closed trades yet)"
    now = time.time()
    older = [eq for ts, eq in st["history"] if now - 86400 <= ts <= now - 1800]
    day = f"{(equity / older[0] - 1) * 100:+.2f}%" if older else "n/a"
    fg, label = fear_greed()
    open_n = len(st["positions"])
    if open_n >= MAX_OPEN:
        goal = f"let the {open_n} open trades play out to their take-profit or stop-loss, no new entries until a slot frees up."
    elif n >= 10 and wins / n < 0.5:
        goal = "bring the win rate back above 50%."
    elif fg is not None and fg <= 25:
        goal = f"the market is in {label.lower()}, so expect more shorts than longs."
    elif fg is not None and fg >= 75:
        goal = f"the market is in {label.lower()}, so expect longs, with a higher risk of sharp reversals."
    else:
        goal = "catch clean breakout setups and finish the day up."
    return (f"☀️ **Morning report**\n{record}\n"
            f"Last 24h: {day} | Since start: {(equity / st['start'] - 1) * 100:+.2f}%\n"
            f"Goal for today: {goal}")


def load():
    if os.path.exists(STATE):
        return json.load(open(STATE))
    return {"cash": START_BALANCE, "start": START_BALANCE, "positions": [], "closed": [], "history": []}


def money(x):
    return f"${x:,.2f}"


def fmt(p):
    return f"{p:,.6f}".rstrip("0").rstrip(".") if p < 1 else f"{p:,.2f}"


def main():
    st = load()
    now = int(time.time())

    # 1) check open trades for stop-loss / take-profit hits
    still = []
    for p in st["positions"]:
        side = p.get("side", "long")
        try:
            rows = candles(p["pid"])
        except Exception as e:
            print("fetch failed", p["pid"], e)
            still.append(p)
            continue
        hit = None
        for r in rows:
            if r[0] < p["ts"]:
                continue
            if side == "long":
                if r[1] <= p["sl"]:
                    hit = ("Stop-loss", p["sl"]); break
                if r[2] >= p["tp"]:
                    hit = ("Take-profit", p["tp"]); break
            else:
                if r[2] >= p["sl"]:
                    hit = ("Stop-loss", p["sl"]); break
                if r[1] <= p["tp"]:
                    hit = ("Take-profit", p["tp"]); break
        p["last"] = rows[-1][4]
        if hit:
            why, px = hit
            if side == "short":
                proceeds = p["cost"] + p["qty"] * (p["entry"] - px) - p["qty"] * px * FEE - p["cost"] * FEE
            else:
                proceeds = p["qty"] * px * (1 - FEE)
            pnl = proceeds - p["cost"]
            st["cash"] += proceeds
            st["closed"].append({"pid": p["pid"], "side": side, "entry": p["entry"], "exit": px,
                                 "pnl": pnl, "pct": pnl / p["cost"] * 100, "ts": now, "why": why})
            icon = "✅" if pnl >= 0 else "❌"
            discord(f"{icon} **CLOSED {side.upper()} {p['pid']}** ({why}) exit {fmt(px)} | "
                    f"{pnl / p['cost'] * 100:+.2f}% ({money(pnl)})\n{success_rate(st)}", ping=PING_ON_CLOSE)
        else:
            still.append(p)
        time.sleep(0.15)
    st["positions"] = still

    # 2) scan every online USD pair for new entries
    equity = st["cash"] + sum(pos_value(p, p.get("last", p["entry"])) for p in st["positions"])
    skipped = []
    if len(st["positions"]) < MAX_OPEN:
        news = load_news()
        held = {p["pid"] for p in st["positions"]}
        found = []
        for prod in get(f"{API}/products"):
            if prod.get("quote_currency") != "USD" or prod.get("status") != "online":
                continue
            if prod.get("trading_disabled") or prod.get("base_currency") in STABLES or prod["id"] in held:
                continue
            try:
                s = signal(candles(prod["id"]))
            except Exception:
                s = None
            if s:
                s["pid"] = prod["id"]
                found.append(s)
            time.sleep(0.15)
        found.sort(key=lambda s: s["vol"], reverse=True)
        for s in found:
            if len(st["positions"]) >= MAX_OPEN:
                break
            size = min(equity * POSITION_PCT, st["cash"])
            if size < 10:
                break
            price, side = s["price"], s["side"]
            base = s["pid"].split("-")[0]
            bull, bear = news_flags(news, base)
            if USE_NEWS_FILTER and ((side == "long" and bear) or (side == "short" and bull)):
                why = bear[0] if side == "long" else bull[0]
                skipped.append(f"{side.upper()} {s['pid']} ({why[:80]})")
                continue
            note = (bear + bull)[0][:90] if (bear or bull) else "none"
            if side == "long":
                qty = size * (1 - FEE) / price
                sl, tp = price - SL_ATR * s["atr"], price + TP_ATR * s["atr"]
            else:
                qty = size / price
                sl, tp = price + SL_ATR * s["atr"], price - TP_ATR * s["atr"]
            st["cash"] -= size
            st["positions"].append({"pid": s["pid"], "side": side, "entry": price, "qty": qty, "cost": size,
                                    "sl": sl, "tp": tp, "ts": now, "last": price})
            label = "🟢 **BUY" if side == "long" else "🔴 **SHORT"
            discord(f"{label} {s['pid']}** @ {fmt(price)} | size {size / equity * 100:.0f}% of portfolio | "
                    f"SL {fmt(sl)} ({(sl / price - 1) * 100:+.1f}%) | TP {fmt(tp)} ({(tp / price - 1) * 100:+.1f}%) | "
                    f"RSI {s['rsi']:.0f} | News: {note}\n{success_rate(st)}", ping=PING_ON_OPEN)

    # 3) record equity, daily summary, plain "no trade" line, dashboard
    equity = st["cash"] + sum(pos_value(p, p.get("last", p["entry"])) for p in st["positions"])
    st["history"].append([now, equity])
    st["history"] = st["history"][-2000:]
    try:
        local = datetime.now(ZoneInfo(TIMEZONE))
    except Exception:
        local = datetime.now(timezone.utc)
    if local.hour == REPORT_HOUR and local.minute < 15:
        discord(morning_report(st, equity), ping=PING_ON_REPORT)
    if not SENT:
        print("skipped because of news:", skipped)
        discord("⏸ No trade, no setup right now.")
    json.dump(st, open(STATE, "w"), indent=1)
    write_dashboard(st, equity)


def write_dashboard(st, equity):
    os.makedirs("docs", exist_ok=True)
    wins = sum(1 for c in st["closed"] if c["pnl"] > 0)
    rate = f"{wins / len(st['closed']) * 100:.0f}%" if st["closed"] else "n/a"
    pos = "".join(f"<tr><td>{p['pid']}</td><td>{p.get('side', 'long')}</td><td>{fmt(p['entry'])}</td>"
                  f"<td>{fmt(p.get('last', p['entry']))}</td><td>{fmt(p['sl'])}</td><td>{fmt(p['tp'])}</td>"
                  f"<td>{pos_pct(p, p.get('last', p['entry'])):+.2f}%</td></tr>" for p in st["positions"])
    cl = "".join(f"<tr><td>{c['pid']}</td><td>{c.get('side', 'long')}</td><td>{fmt(c['entry'])}</td>"
                 f"<td>{fmt(c['exit'])}</td><td>{c['pct']:+.2f}%</td><td>{c['why']}</td></tr>"
                 for c in reversed(st["closed"][-25:]))
    updated = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    html = f"""<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Paper Bot</title>
<style>:root{{--bg:#fff;--fg:#111;--mut:#666}}@media(prefers-color-scheme:dark){{:root{{--bg:#111;--fg:#eee;--mut:#999}}}}
body{{background:var(--bg);color:var(--fg);font-family:system-ui,sans-serif;margin:0;padding:16px;max-width:800px;margin:auto}}
.box{{overflow-x:auto}}table{{border-collapse:collapse;width:100%}}td,th{{padding:6px 10px;border-bottom:1px solid #8884;text-align:left}}
.mut{{color:var(--mut)}}</style>
<h1>Paper trading bot</h1><p class="mut">Fake money. Updated {updated}</p>
<h2>{money(equity)} <small class="mut">({(equity / st['start'] - 1) * 100:+.2f}% since start)</small></h2>
<p>Cash {money(st['cash'])} · Open {len(st['positions'])} · Closed {len(st['closed'])} · Win rate {rate}</p>
<h3>Open trades</h3><div class="box"><table><tr><th>Coin</th><th>Side</th><th>Entry</th><th>Now</th><th>SL</th><th>TP</th><th>P/L</th></tr>{pos}</table></div>
<h3>Recent closed</h3><div class="box"><table><tr><th>Coin</th><th>Side</th><th>Entry</th><th>Exit</th><th>Result</th><th>Why</th></tr>{cl}</table></div>"""
    open("docs/index.html", "w").write(html)


if __name__ == "__main__":
    main()
