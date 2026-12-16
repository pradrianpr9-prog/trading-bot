"""Crypto paper-trading bot. Fake money only. Runs once per call (GitHub Actions calls it hourly)."""
import json, os, time, urllib.request
from datetime import datetime, timezone

# ---- settings you can change ----
START_BALANCE = 10000.0   # fake starting cash
POSITION_PCT = 0.10       # each trade uses 10% of total equity
MAX_OPEN = 5              # max trades open at once
SL_ATR, TP_ATR = 1.5, 3.0 # stop-loss / take-profit distance in ATRs
MIN_DOLLAR_VOL = 250_000  # skip thin coins (24h dollar volume)
FEE = 0.002               # 0.2% fee per side, to keep results realistic
STABLES = {"USDT", "USDC", "DAI", "PYUSD", "EURC", "GUSD", "PAX", "UST"}
# ----------------------------------

API = "https://api.exchange.coinbase.com"
WEBHOOK = os.environ.get("DISCORD_WEBHOOK", "")
STATE = "state.json"


def get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "paper-bot"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def discord(msg):
    print(msg)
    if not WEBHOOK:
        return
    data = json.dumps({"content": msg}).encode()
    req = urllib.request.Request(WEBHOOK, data=data,
                                 headers={"Content-Type": "application/json", "User-Agent": "paper-bot"})
    try:
        urllib.request.urlopen(req, timeout=20)
    except Exception as e:
        print("discord error:", e)


def candles(pid):
    rows = get(f"{API}/products/{pid}/candles?granularity=900")  # 15-minute candles
    rows.sort(key=lambda r: r[0])  # [time, low, high, open, close, volume]
    return rows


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
    """Trend breakout: EMA20 > EMA50, price breaks the prior 20-candle high, RSI 50-72."""
    closed = rows[:-1]  # drop the still-forming candle
    if len(closed) < 60:
        return None
    closes = [r[4] for r in closed]
    price = closes[-1]
    dollar_vol = sum(r[5] * r[4] for r in closed[-96:])
    if dollar_vol < MIN_DOLLAR_VOL:
        return None
    if ema(closes, 20)[-1] > ema(closes, 50)[-1]:
        prior_high = max(r[2] for r in closed[-21:-1])
        r_ = rsi(closes)
        if price > prior_high and 50 < r_ < 72:
            return {"price": price, "atr": atr(closed), "rsi": r_, "vol": dollar_vol}
    return None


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
            if r[1] <= p["sl"]:
                hit = ("Stop-loss", p["sl"]); break
            if r[2] >= p["tp"]:
                hit = ("Take-profit", p["tp"]); break
        p["last"] = rows[-1][4]
        if hit:
            why, px = hit
            proceeds = p["qty"] * px * (1 - FEE)
            pnl = proceeds - p["cost"]
            st["cash"] += proceeds
            st["closed"].append({"pid": p["pid"], "entry": p["entry"], "exit": px, "pnl": pnl,
                                 "pct": pnl / p["cost"] * 100, "ts": now, "why": why})
            icon = "✅" if pnl >= 0 else "❌"
            discord(f"{icon} **CLOSED {p['pid']}** ({why}) exit {fmt(px)} | "
                    f"{pnl / p['cost'] * 100:+.2f}% ({money(pnl)})")
        else:
            still.append(p)
        time.sleep(0.15)
    st["positions"] = still

    # 2) scan every online USD pair for new entries
    equity = st["cash"] + sum(p["qty"] * p.get("last", p["entry"]) for p in st["positions"])
    if len(st["positions"]) < MAX_OPEN:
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
            price = s["price"]
            qty = size * (1 - FEE) / price
            sl, tp = price - SL_ATR * s["atr"], price + TP_ATR * s["atr"]
            st["cash"] -= size
            st["positions"].append({"pid": s["pid"], "entry": price, "qty": qty, "cost": size,
                                    "sl": sl, "tp": tp, "ts": now, "last": price})
           discord(f"🟢 **BUY {s['pid']}** @ {fmt(price)} | size {size / equity * 100:.0f}% of portfolio | "
                    f"SL {fmt(sl)} ({(sl / price - 1) * 100:.1f}%) | TP {fmt(tp)} ({(tp / price - 1) * 100:+.1f}%) | "
                    f"RSI {s['rsi']:.0f}")

    # 3) record equity, daily summary, dashboard
    equity = st["cash"] + sum(p["qty"] * p.get("last", p["entry"]) for p in st["positions"])
    st["history"].append([now, equity])
    st["history"] = st["history"][-2000:]
    if datetime.now(timezone.utc).hour == 0:
        wins = sum(1 for c in st["closed"] if c["pnl"] > 0)
        discord(f"📊 **Daily summary** | equity {money(equity)} ({(equity / st['start'] - 1) * 100:+.2f}%) | "
                f"open {len(st['positions'])} | closed {len(st['closed'])} (wins {wins})")
    json.dump(st, open(STATE, "w"), indent=1)
    write_dashboard(st, equity)


def write_dashboard(st, equity):
    os.makedirs("docs", exist_ok=True)
    wins = sum(1 for c in st["closed"] if c["pnl"] > 0)
    rate = f"{wins / len(st['closed']) * 100:.0f}%" if st["closed"] else "n/a"
    pos = "".join(f"<tr><td>{p['pid']}</td><td>{fmt(p['entry'])}</td><td>{fmt(p.get('last', p['entry']))}</td>"
                  f"<td>{fmt(p['sl'])}</td><td>{fmt(p['tp'])}</td>"
                  f"<td>{(p.get('last', p['entry']) / p['entry'] - 1) * 100:+.2f}%</td></tr>" for p in st["positions"])
    cl = "".join(f"<tr><td>{c['pid']}</td><td>{fmt(c['entry'])}</td><td>{fmt(c['exit'])}</td>"
                 f"<td>{c['pct']:+.2f}%</td><td>{c['why']}</td></tr>" for c in reversed(st["closed"][-25:]))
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
<h3>Open trades</h3><div class="box"><table><tr><th>Coin</th><th>Entry</th><th>Now</th><th>SL</th><th>TP</th><th>P/L</th></tr>{pos}</table></div>
<h3>Recent closed</h3><div class="box"><table><tr><th>Coin</th><th>Entry</th><th>Exit</th><th>Result</th><th>Why</th></tr>{cl}</table></div>"""
    open("docs/index.html", "w").write(html)


if __name__ == "__main__":
    main()
