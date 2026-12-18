"""Crypto paper-trading bot (longs + shorts + news filter + daily review). Fake money only.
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
PING_ON_REPORT = False    # @everyone on the morning / weekly report
TIMEZONE = "America/New_York"  # your time zone
REPORT_HOUR = 7           # morning report at 7:00 AM in that time zone
QUIET_START, QUIET_END = 23, 7  # quiet hours: messages still post but without a ping or sound
COOLDOWN_HOURS = 3        # rest a coin this long after a losing trade on it
PENALTY_HOURS = 24        # rest a coin this long if it keeps losing (2 of its last 3 trades)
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


def now_local():
    try:
        return datetime.now(ZoneInfo(TIMEZONE))
    except Exception:
        return datetime.now(timezone.utc)


def is_quiet():
    h = now_local().hour
    return h >= QUIET_START or h < QUIET_END


def discord(msg, ping=False, silent=False):
    quiet = silent or is_quiet()
    if ping and not quiet:
        msg = "@everyone " + msg
    print(msg)
    SENT.append(msg)
    if not WEBHOOK:
        return
    payload = {"content": msg, "flags": 4 | (4096 if quiet else 0)}  # 4 = no link previews, 4096 = no notification
    if ping and not quiet:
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


def fear_greed():
    try:
        d = get("https://api.alternative.me/fng/")["data"][0]
        return int(d["value"]), d["value_classification"]
    except Exception:
        return None, ""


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


# ---------- learning from mistakes: coins that keep losing get rested ----------
def penalty_hours(st, pid):
    recent = [c for c in st["closed"] if c["pid"] == pid][-3:]
    if not recent:
        return 0, None
    last = recent[-1]
    losses = sum(1 for c in recent if c["pnl"] <= 0)
    if last["pnl"] <= 0 and len(recent) >= 2 and losses >= 2:
        return PENALTY_HOURS, last["ts"]
    if last["pnl"] <= 0:
        return COOLDOWN_HOURS, last["ts"]
    return 0, None


def on_cooldown(st, pid, now):
    h, ts = penalty_hours(st, pid)
    return ts is not None and now - ts < h * 3600


def resting_coins(st, now):
    out = []
    for pid in sorted({c["pid"] for c in st["closed"]}):
        h, ts = penalty_hours(st, pid)
        if h == PENALTY_HOURS and now - ts < h * 3600:
            out.append(pid)
    return out


def hold_txt(sec):
    m = int(sec // 60)
    return f"{m // 60}h {m % 60}m" if m >= 60 else f"{m}m"


def tv_link(pid):
    return f"https://www.tradingview.com/chart/?symbol=COINBASE:{pid.replace('-', '')}"


def day_review(st, equity, now):
    day = [c for c in st["closed"] if c["ts"] >= now - 86400]
    n = len(day)
    if n == 0:
        return "Yesterday: no closed trades, nothing to review."
    wins = [c for c in day if c["pnl"] > 0]
    pnl = sum(c["pnl"] for c in day)
    pct = pnl / max(equity - pnl, 1) * 100
    verdict = "GOOD day ✅" if pnl > 0 else ("BAD day ❌" if pnl < 0 else "FLAT day")
    best = max(day, key=lambda c: c["pct"])
    worst = min(day, key=lambda c: c["pct"])
    lines = [f"Yesterday: {verdict} | {n} trades: {len(wins)} wins, {n - len(wins)} losses | net {pct:+.2f}%",
             f"Best: {best['pid']} {best['pct']:+.2f}% | Worst: {worst['pid']} {worst['pct']:+.2f}%"]
    notes = []
    sl = sum(1 for c in day if c["why"] == "Stop-loss")
    if sl / n > 0.7:
        notes.append(f"{sl} of {n} trades hit their stop-loss, so breakouts kept failing (choppy market).")
    wr = len(wins) / n
    if wr < 1 / 3:
        notes.append(f"Win rate {wr * 100:.0f}% was below the ~33% break-even for this setup.")
    by_side = {}
    for c in day:
        by_side[c.get("side", "long")] = by_side.get(c.get("side", "long"), 0) + c["pnl"]
    if len(by_side) == 2 and min(by_side.values()) < 0 < max(by_side.values()):
        losing = min(by_side, key=by_side.get)
        notes.append(f"{losing.capitalize()}s lost money while the other side made it.")
    rest = resting_coins(st, now)
    if rest:
        notes.append("Resting for 24h after repeated losses: " + ", ".join(rest[:6]) + ".")
    lines.append("What it noticed: " + (" ".join(notes) if notes else "nothing stood out."))
    return "\n".join(lines)


def clamp01(x):
    return max(0.0, min(1.0, x))


def max_drawdown(history):
    peak, dd = None, 0.0
    for _, eq in history:
        peak = eq if peak is None else max(peak, eq)
        dd = max(dd, (peak - eq) / peak * 100)
    return dd


def daily_changes(st):
    """Portfolio change per calendar day (in your time zone), from the saved history."""
    try:
        tz = ZoneInfo(TIMEZONE)
    except Exception:
        tz = timezone.utc
    close = {}
    for ts, eq in st["history"]:
        close[datetime.fromtimestamp(ts, tz).date()] = eq  # last value of each day wins
    prev = st["start"] if len(st["history"]) < 3000 else None
    out = []
    for d in sorted(close):
        if prev is not None:
            out.append(close[d] / prev - 1)
        prev = close[d]
    return out


def compute_stats(st, equity, now=None):
    """Real numbers from closed trades and the saved history. The score mixes four areas:
    Profitability 30%, Trade risk 25%, Consistency 25%, Track record 20%."""
    now = now or time.time()
    closed = st["closed"]
    n = len(closed)
    wins = [c for c in closed if c["pnl"] > 0]
    losses = [c for c in closed if c["pnl"] <= 0]
    gp, gl = sum(c["pnl"] for c in wins), -sum(c["pnl"] for c in losses)
    pf = min((gp / gl) if gl > 0 else (3.0 if gp > 0 else 0.0), 3.0)
    wr = len(wins) / n if n else 0.0
    ret = (equity / st["start"] - 1) * 100
    dd = max_drawdown(st["history"])
    avg_win = sum(c["pct"] for c in wins) / len(wins) if wins else 0.0
    avg_loss = sum(c["pct"] for c in losses) / len(losses) if losses else 0.0
    if wins and losses and abs(avg_loss) > 1e-9:
        rr = min(avg_win / abs(avg_loss), 3.0)
    else:
        rr = 3.0 if wins and not losses else 0.0
    worst = min((c["pct"] for c in closed), default=0.0)
    run = longest = 0
    for c in closed:
        run = run + 1 if c["pnl"] <= 0 else 0
        longest = max(longest, run)
    ch = daily_changes(st)
    green = sum(1 for x in ch if x > 0) / len(ch) * 100 if len(ch) >= 3 else None
    first = st.get("first_ts") or (st["history"][0][0] if st["history"] else now)
    days = max(0.0, (now - first) / 86400)
    holds = [c["ts"] - c["opened"] for c in closed if c.get("opened")]
    out = {"n": n, "wr": wr * 100, "pf": pf, "ret": ret, "dd": dd, "rr": rr, "worst": worst,
           "streak": longest, "green": green, "days": days, "avg_win": avg_win, "avg_loss": avg_loss,
           "hold": sum(holds) / len(holds) if holds else None, "score": None}
    if n:
        streak_s = clamp01(1 - longest / 8)
        parts = {
            "Profitability": (0.6 * clamp01((pf - 0.5) / 1.5) + 0.4 * clamp01((ret + 10) / 20)) * 100,
            "Trade risk": (0.4 * clamp01(1 - dd / 15) + 0.3 * clamp01(1 - abs(min(worst, 0)) / 5)
                           + 0.3 * clamp01((rr - 0.5) / 1.5)) * 100,
            "Consistency": ((0.5 * green / 100 + 0.5 * streak_s) if green is not None else streak_s) * 100,
            "Track record": (0.5 * clamp01(n / 200) + 0.5 * clamp01(days / 30)) * 100,
        }
        weights = {"Profitability": 0.30, "Trade risk": 0.25, "Consistency": 0.25, "Track record": 0.20}
        out["parts"] = parts
        out["weights"] = weights
        out["score"] = round(sum(parts[k] * weights[k] for k in parts))
    return out


def bar_txt(score, width=10):
    filled = round(score / 100 * width)
    return "█" * filled + "░" * (width - filled)


def score_line(stats):
    if stats["score"] is None:
        return "Agent score: n/a (no closed trades yet)"
    note = f" (provisional, {stats['n']}/50 trades)" if stats["n"] < 50 else ""
    return f"Agent score: {bar_txt(stats['score'])} {stats['score']}/100{note}"


def morning_report(st, equity, now):
    closed = st["closed"]
    n = len(closed)
    wins = sum(1 for c in closed if c["pnl"] > 0)
    if n:
        w_pct = round(wins / n * 100)
        record = f"Total: Win {w_pct}% | Loss {100 - w_pct}% ({n} closed trades)"
    else:
        record = "Total: Win n/a | Loss n/a (no closed trades yet)"
    older = [eq for ts, eq in st["history"] if now - 86400 <= ts <= now - 1800]
    day = f"{(equity / older[0] - 1) * 100:+.2f}%" if older else "n/a"
    fg, label = fear_greed()
    open_n = len(st["positions"])
    if open_n >= MAX_OPEN:
        goal = f"let the {open_n} open trades play out to their take-profit or stop-loss, no new entries until a slot frees up."
    elif n >= 10 and wins / n < 1 / 3:
        goal = "bring the win rate back above the ~33% break-even line."
    elif fg is not None and fg <= 25:
        goal = f"the market is in {label.lower()}, so expect more shorts than longs."
    elif fg is not None and fg >= 75:
        goal = f"the market is in {label.lower()}, so expect longs, with a higher risk of sharp reversals."
    else:
        goal = "catch clean breakout setups and finish the day up."
    return "\n".join(["☀️ **Morning report**", record, score_line(compute_stats(st, equity)),
                      f"Last 24h: {day} | Since start: {(equity / st['start'] - 1) * 100:+.2f}%",
                      day_review(st, equity, now), f"Goal for today: {goal}"])


def weekly_report(st, equity, now):
    wk = [c for c in st["closed"] if c["ts"] >= now - 7 * 86400]
    if not wk:
        return "📅 **Weekly report**\nNo closed trades this week."
    wins = sum(1 for c in wk if c["pnl"] > 0)
    by = {}
    for c in wk:
        by[c["pid"]] = by.get(c["pid"], 0) + c["pnl"]
    best = max(by.items(), key=lambda kv: kv[1])
    worst = min(by.items(), key=lambda kv: kv[1])
    older = [eq for ts, eq in st["history"] if now - 7 * 86400 <= ts <= now - 1800]
    change = f"{(equity / older[0] - 1) * 100:+.2f}%" if older else "n/a"
    return "\n".join(["📅 **Weekly report**",
                      f"{len(wk)} trades | Win {round(wins / len(wk) * 100)}% | Loss {100 - round(wins / len(wk) * 100)}%",
                      f"Portfolio this week: {change}",
                      f"Best coin: {best[0]} ({best[1] / equity * 100:+.2f}% of portfolio) | "
                      f"Worst coin: {worst[0]} ({worst[1] / equity * 100:+.2f}%)"])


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
    st.setdefault("next_no", len(st["closed"]) + len(st["positions"]) + 1)
    st.setdefault("first_ts", st["history"][0][0] if st["history"] else now)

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
            st["closed"].append({"no": p.get("no"), "pid": p["pid"], "side": side, "entry": p["entry"], "exit": px,
                                 "pnl": pnl, "pct": pnl / p["cost"] * 100, "ts": now, "opened": p["ts"], "why": why})
            icon = "✅" if pnl >= 0 else "❌"
            discord(f"{icon} **CLOSED #{p.get('no', '?')} {side.upper()} {p['pid']}** ({why}) exit {fmt(px)} | "
                    f"{pnl / p['cost'] * 100:+.2f}% ({money(pnl)}) | held {hold_txt(now - p['ts'])}\n"
                    f"{success_rate(st)}", ping=PING_ON_CLOSE)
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
            if on_cooldown(st, prod["id"], now):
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
            no = st["next_no"]
            st["next_no"] += 1
            st["cash"] -= size
            st["positions"].append({"no": no, "pid": s["pid"], "side": side, "entry": price, "qty": qty,
                                    "cost": size, "sl": sl, "tp": tp, "ts": now, "last": price})
            label = "🟢 **BUY" if side == "long" else "🔴 **SHORT"
            discord(f"{label} #{no} {s['pid']}** @ {fmt(price)} | size {size / equity * 100:.0f}% of portfolio | "
                    f"SL {fmt(sl)} ({(sl / price - 1) * 100:+.1f}%) | TP {fmt(tp)} ({(tp / price - 1) * 100:+.1f}%) | "
                    f"RSI {s['rsi']:.0f} | News: {note}\nChart: {tv_link(s['pid'])}\n{success_rate(st)}",
                    ping=PING_ON_OPEN)

    # 3) record equity, reports, plain "no trade" line, dashboard
    equity = st["cash"] + sum(pos_value(p, p.get("last", p["entry"])) for p in st["positions"])
    st["history"].append([now, equity])
    st["history"] = st["history"][-3000:]
    local = now_local()
    if local.hour == REPORT_HOUR and local.minute < 15:
        discord(morning_report(st, equity, now), ping=PING_ON_REPORT, silent=False)
        if local.weekday() == 6:  # Sunday
            discord(weekly_report(st, equity, now), ping=PING_ON_REPORT)
    if not SENT:
        print("skipped because of news:", skipped)
        discord("⏸ No trade, no setup right now.", silent=True)
    json.dump(st, open(STATE, "w"), indent=1)
    write_dashboard(st, equity)
    write_stats_json(st, equity, now)


def write_stats_json(st, equity, now):
    """Everything the Discord slash commands need, calculated here so the numbers always match."""
    s = compute_stats(st, equity, now)
    hist = st["history"][-400:]
    step = max(1, len(hist) // 24)
    pts = [round(v) for _, v in hist[::step]]
    if hist and (len(hist) - 1) % step:
        pts.append(round(hist[-1][1]))
    invested = sum(p["cost"] for p in st["positions"])
    positions = []
    for p in st["positions"]:
        last = p.get("last", p["entry"])
        positions.append({"no": p.get("no"), "pid": p["pid"], "side": p.get("side", "long"),
                          "entry": p["entry"], "last": last, "sl": p["sl"], "tp": p["tp"],
                          "pct": pos_pct(p, last), "size_pct": p["cost"] / equity * 100, "held": now - p["ts"]})
    parts = s.get("parts")
    out = {"updated": now, "equity": equity, "cash": st["cash"], "start": st["start"], "max_open": MAX_OPEN,
           "invested_pct": invested / equity * 100, "cash_pct": st["cash"] / equity * 100,
           "points": pts, "positions": positions, "score": s["score"],
           "parts": parts, "weights": s.get("weights"), "provisional": s["n"] < 50,
           "stats": {k: v for k, v in s.items() if k not in ("parts", "weights", "score")}}
    json.dump(out, open("docs/stats.json", "w"))


def equity_svg(history):
    pts = history[-1000:]
    if len(pts) < 2:
        return '<p class="mut">The chart appears after a few runs.</p>'
    step = max(1, len(pts) // 250)
    vals = [v for _, v in pts[::step]] + [pts[-1][1]]
    lo, hi = min(vals), max(vals)
    span = (hi - lo) or 1
    W, H = 700, 160
    coords = " ".join(f"{i / (len(vals) - 1) * W:.1f},{H - 6 - (v - lo) / span * (H - 12):.1f}"
                      for i, v in enumerate(vals))
    return (f'<svg viewBox="0 0 {W} {H}" width="100%" role="img" aria-label="Portfolio value over time">'
            f'<polyline fill="none" stroke="currentColor" stroke-width="2" points="{coords}"/></svg>'
            f'<p class="mut">Low {money(lo)} · High {money(hi)}</p>')


def stats_html(st, equity):
    s = compute_stats(st, equity)
    if s["score"] is None:
        return '<h3>Agent score</h3><p class="mut">Appears after the first closed trade.</p>'
    note = f' <small class="mut">provisional, {s["n"]}/50 trades</small>' if s["n"] < 50 else ""
    bars = "".join(f'<div class="row"><span>{k}</span><div class="track"><div class="fill" style="width:{v:.0f}%"></div>'
                   f'</div><span>{v:.0f}</span></div>' for k, v in s["parts"].items())
    hold = f" · Avg hold {hold_txt(s['hold'])}" if s["hold"] else ""
    return (f'<h3>Agent score</h3><div class="score">{s["score"]}<small>/100</small>{note}</div>{bars}'
            f'<p class="mut">Trades {s["n"]} · Win rate {s["wr"]:.0f}% · Profit factor {s["pf"]:.2f} · '
            f'Avg win {s["avg_win"]:+.2f}% · Avg loss {s["avg_loss"]:+.2f}% · Biggest drop {s["dd"]:.1f}%{hold}</p>')


def write_dashboard(st, equity):
    os.makedirs("docs", exist_ok=True)
    wins = sum(1 for c in st["closed"] if c["pnl"] > 0)
    rate = f"{wins / len(st['closed']) * 100:.0f}%" if st["closed"] else "n/a"
    pos = "".join(f"<tr><td>#{p.get('no', '?')}</td><td>{p['pid']}</td><td>{p.get('side', 'long')}</td>"
                  f"<td>{fmt(p['entry'])}</td><td>{fmt(p.get('last', p['entry']))}</td>"
                  f"<td>{fmt(p['sl'])}</td><td>{fmt(p['tp'])}</td>"
                  f"<td>{pos_pct(p, p.get('last', p['entry'])):+.2f}%</td></tr>" for p in st["positions"])
    cl = "".join(f"<tr><td>#{c.get('no') or '?'}</td><td>{c['pid']}</td><td>{c.get('side', 'long')}</td>"
                 f"<td>{fmt(c['entry'])}</td><td>{fmt(c['exit'])}</td><td>{c['pct']:+.2f}%</td><td>{c['why']}</td></tr>"
                 for c in reversed(st["closed"][-25:]))
    updated = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    html = f"""<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Paper Bot</title>
<style>:root{{--bg:#fff;--fg:#111;--mut:#666}}@media(prefers-color-scheme:dark){{:root{{--bg:#111;--fg:#eee;--mut:#999}}}}
body{{background:var(--bg);color:var(--fg);font-family:system-ui,sans-serif;margin:0;padding:16px;max-width:800px;margin:auto}}
.box{{overflow-x:auto}}table{{border-collapse:collapse;width:100%}}td,th{{padding:6px 10px;border-bottom:1px solid #8884;text-align:left}}
.mut{{color:var(--mut)}}.score{{font-size:2.6em;font-weight:700}}.score small{{font-size:.4em;font-weight:400}}
.row{{display:flex;gap:10px;align-items:center;margin:6px 0}}.row span:first-child{{width:110px}}.row span:last-child{{width:32px;text-align:right}}
.track{{flex:1;height:10px;background:#8884;border-radius:5px;overflow:hidden}}.fill{{height:100%;background:currentColor;opacity:.75}}</style>
<h1>Paper trading bot</h1><p class="mut">Fake money. Updated {updated}</p>
<h2>{money(equity)} <small class="mut">({(equity / st['start'] - 1) * 100:+.2f}% since start)</small></h2>
<p>Cash {money(st['cash'])} · Open {len(st['positions'])} · Closed {len(st['closed'])} · Win rate {rate}</p>
{stats_html(st, equity)}
<h3>Portfolio over time</h3>{equity_svg(st['history'])}
<h3>Open trades</h3><div class="box"><table><tr><th>#</th><th>Coin</th><th>Side</th><th>Entry</th><th>Now</th><th>SL</th><th>TP</th><th>P/L</th></tr>{pos}</table></div>
<h3>Recent closed</h3><div class="box"><table><tr><th>#</th><th>Coin</th><th>Side</th><th>Entry</th><th>Exit</th><th>Result</th><th>Why</th></tr>{cl}</table></div>"""
    open("docs/index.html", "w").write(html)


if __name__ == "__main__":
    main()
  // Discord slash commands for the paper-trading bot. Runs free on Cloudflare Workers.
// Commands: /stats  /score  /portfolio  /open
// It only READS the bot's data file from GitHub. It cannot trade or change anything.

const STATS_URL = "https://raw.githubusercontent.com/pradrianpr9-prog/trading-bot/main/docs/stats.json";

const BLUE = 0x3b82f6, GREEN = 0x22c55e, RED = 0xef4444, GRAY = 0x6b7280;

export default {
  async fetch(request, env) {
    if (request.method !== "POST") return new Response("Trading bot commands are running.");

    const sig = request.headers.get("X-Signature-Ed25519");
    const ts = request.headers.get("X-Signature-Timestamp");
    const body = await request.text();
    if (!sig || !ts || !(await verify(env.DISCORD_PUBLIC_KEY, sig, ts, body))) {
      return new Response("Bad signature", { status: 401 });
    }

    const i = JSON.parse(body);
    if (i.type === 1) return json({ type: 1 }); // Discord's check that the endpoint works
    if (i.type !== 2) return new Response("Unsupported", { status: 400 });

    let s;
    try {
      const r = await fetch(STATS_URL + "?t=" + Date.now());
      if (!r.ok) throw new Error("HTTP " + r.status);
      s = await r.json();
    } catch (e) {
      return reply({ content: "I couldn't load the bot's data just now. Try again in a minute." });
    }

    switch (i.data.name) {
      case "stats": return reply({ embeds: [statsEmbed(s)] });
      case "score": return reply({ embeds: [scoreEmbed(s)] });
      case "portfolio": return reply({ embeds: [portfolioEmbed(s)] });
      case "open": return reply({ embeds: [openEmbed(s)] });
      default: return reply({ content: "Unknown command." });
    }
  },
};

// ---------- helpers ----------
const json = (o) => new Response(JSON.stringify(o), { headers: { "Content-Type": "application/json" } });
const reply = (data) => json({ type: 4, data });
const money = (x) => "$" + Number(x).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const pct = (x, d = 2) => (x >= 0 ? "+" : "") + Number(x).toFixed(d) + "%";
const bar = (v, n = 10) => "█".repeat(Math.round((v / 100) * n)) + "░".repeat(n - Math.round((v / 100) * n));
const px = (p) => (p < 1 ? Number(p).toPrecision(4) : Number(p).toLocaleString("en-US", { maximumFractionDigits: 2 }));
const hold = (sec) => { const m = Math.floor(sec / 60); return m >= 60 ? `${Math.floor(m / 60)}h ${m % 60}m` : `${m}m`; };
const stamp = (s) => new Date(s.updated * 1000).toISOString();
const footer = { text: "Fake money · paper trading" };

function hex(h) { return new Uint8Array(h.match(/.{1,2}/g).map((b) => parseInt(b, 16))); }

async function verify(publicKey, sig, ts, body) {
  if (!publicKey) return false;
  const data = new TextEncoder().encode(ts + body);
  const tries = [
    [{ name: "Ed25519" }, "Ed25519"],
    [{ name: "NODE-ED25519", namedCurve: "NODE-ED25519" }, "NODE-ED25519"],
  ];
  for (const [alg, verifyName] of tries) {
    try {
      const key = await crypto.subtle.importKey("raw", hex(publicKey), alg, false, ["verify"]);
      return await crypto.subtle.verify(verifyName, key, hex(sig), data);
    } catch (e) { /* try the next name */ }
  }
  return false;
}

// ---------- /stats ----------
function statsEmbed(s) {
  const t = s.stats, ret = (s.equity / s.start - 1) * 100;
  const wr = Math.round(t.wr);
  return {
    title: "📊 Bot stats",
    color: ret >= 0 ? GREEN : RED,
    fields: [
      { name: "Portfolio", value: `${money(s.equity)}\n${pct(ret)} since start`, inline: true },
      { name: "Win / Loss", value: t.n ? `${wr}% / ${100 - wr}%\n${t.n} closed trades` : "n/a\nno closed trades yet", inline: true },
      { name: "Profit factor", value: t.n ? t.pf.toFixed(2) : "n/a", inline: true },
      { name: "Avg win / Avg loss", value: t.n ? `${pct(t.avg_win)} / ${pct(t.avg_loss)}` : "n/a", inline: true },
      { name: "Biggest drop", value: `${t.dd.toFixed(1)}%`, inline: true },
      { name: "Avg hold", value: t.hold ? hold(t.hold) : "n/a", inline: true },
      { name: "Open now", value: `${s.positions.length} of ${s.max_open}`, inline: true },
      { name: "Worst trade", value: t.n ? pct(t.worst) : "n/a", inline: true },
      { name: "Longest losing streak", value: t.n ? String(t.streak) : "n/a", inline: true },
    ],
    footer, timestamp: stamp(s),
  };
}

// ---------- /score ----------
function label(v) { return v >= 80 ? "Excellent" : v >= 60 ? "Good" : v >= 40 ? "Fair" : "Weak"; }

function scoreEmbed(s) {
  if (s.score === null || s.score === undefined) {
    return { title: "⭐ Involio-style score", description: "No score yet. It appears after the first closed trade.", color: GRAY, footer, timestamp: stamp(s) };
  }
  const lines = Object.keys(s.parts).map((k) => {
    const v = s.parts[k], w = Math.round(s.weights[k] * 100);
    return `**${k}** (${w}%)\n${bar(v)} ${Math.round(v)}/100`;
  });
  const note = s.provisional
    ? `Provisional: based on ${s.stats.n} of 50 trades, so treat it as an early read.`
    : `Based on ${s.stats.n} closed trades.`;
  return {
    title: `⭐ Involio-style score: ${s.score}/100 (${label(s.score)})`,
    description: lines.join("\n\n") + `\n\n${note}\nThis is the bot's own score, not Involio's official rating.`,
    color: s.score >= 60 ? GREEN : s.score >= 40 ? BLUE : RED,
    footer, timestamp: stamp(s),
  };
}

// ---------- /portfolio ----------
function portfolioEmbed(s) {
  const ret = (s.equity / s.start - 1) * 100;
  const e = {
    title: "💼 Portfolio",
    color: ret >= 0 ? GREEN : RED,
    description:
      `**${money(s.equity)}** (${pct(ret)} since start)\n\n` +
      `Invested ${bar(s.invested_pct)} ${Math.round(s.invested_pct)}%\n` +
      `Cash ${bar(s.cash_pct)} ${Math.round(s.cash_pct)}%\n\n` +
      (s.positions.length
        ? s.positions.map((p) => `${p.side === "short" ? "🔴" : "🟢"} ${p.pid}  ${Math.round(p.size_pct)}%  ${pct(p.pct)}`).join("\n")
        : "No open trades right now."),
    footer, timestamp: stamp(s),
  };
  const pts = s.points || [];
  if (pts.length >= 2) {
    const cfg = {
      type: "line",
      data: { labels: pts.map(() => ""), datasets: [{ data: pts, borderColor: "#3b82f6", backgroundColor: "rgba(59,130,246,0.18)", fill: true, pointRadius: 0, borderWidth: 3 }] },
      options: { legend: { display: false }, scales: { xAxes: [{ display: false }], yAxes: [{ ticks: { fontColor: "#d1d5db" }, gridLines: { color: "rgba(255,255,255,0.08)" } }] } },
    };
    e.image = { url: `https://quickchart.io/chart?bkg=%23111827&w=700&h=320&c=${encodeURIComponent(JSON.stringify(cfg))}` };
  }
  return e;
}

// ---------- /open ----------
function openEmbed(s) {
  if (!s.positions.length) {
    return { title: "📂 Open trades", description: "No open trades right now.", color: GRAY, footer, timestamp: stamp(s) };
  }
  const lines = s.positions.map((p) =>
    `${p.side === "short" ? "🔴 SHORT" : "🟢 LONG"} **#${p.no ?? "?"} ${p.pid}**\n` +
    `Entry ${px(p.entry)} → Now ${px(p.last)} (**${pct(p.pct)}**)\n` +
    `SL ${px(p.sl)} · TP ${px(p.tp)} · size ${Math.round(p.size_pct)}% · held ${hold(p.held)}`
  );
  return { title: `📂 Open trades (${s.positions.length} of ${s.max_open})`, description: lines.join("\n\n"), color: BLUE, footer, timestamp: stamp(s) };
}
name: register-commands
on:
  workflow_dispatch:   # run this once by hand from the Actions tab
jobs:
  register:
    runs-on: ubuntu-latest
    steps:
      - name: Register the slash commands with Discord
        env:
          APP_ID: ${{ secrets.DISCORD_APP_ID }}
          TOKEN: ${{ secrets.DISCORD_BOT_TOKEN }}
        run: |
          cat > cmds.json <<'JSON'
          [
            {"name": "stats", "description": "Show the bot's stats", "type": 1},
            {"name": "score", "description": "Show the bot's Involio-style score", "type": 1},
            {"name": "portfolio", "description": "Show a visual of the bot's portfolio", "type": 1},
            {"name": "open", "description": "Show all trades the bot has open right now", "type": 1}
          ]
          JSON
          curl --fail-with-body -sS -X PUT "https://discord.com/api/v10/applications/$APP_ID/commands" \
            -H "Authorization: Bot $TOKEN" \
            -H "Content-Type: application/json" \
            -d @cmds.json
          echo
          echo "Commands registered."
