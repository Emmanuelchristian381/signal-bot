import hashlib, json, os, sys, time, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

# ---------- Settings you can change ----------
PAIRS = ["XAU/USD", "EUR/USD", "GBP/USD", "USD/JPY", "AUD/USD", "USD/CAD", "USD/CHF", "NZD/USD",
         "BTC/USDT", "ETH/USDT"]
STRATEGIES = {"A": True, "B": True, "C": True}
RANGE_LEN, SHIFT_LEN = 8, 2
TP_COUNT, TP_STEP = 5, 1.0
SL_ATR, MAX_BARS = 0.10, 30
SEND_WINDOW_HOURS = 1
MINUTES = 15            # candle size
MAX_SIGNAL_AGE_MIN = 20  # older new signals are not sent
STATE_FILE = "sent.json"
NAMES = {"A": "Sweep + CISD", "B": "BOS retest", "C": "CRT"}
HOUR = 3600
BAR = MINUTES * 60

# ---------- Prices ----------
def get_json(url, data=None):
    req = urllib.request.Request(url, data=data, headers={"User-Agent": "signal-bot"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)

def binance(symbol):
    rows = get_json("https://data-api.binance.vision/api/v3/klines?symbol=%s&interval=%dm&limit=1000" % (symbol, MINUTES))
    return [(int(r[0]) // 1000, float(r[1]), float(r[2]), float(r[3]), float(r[4])) for r in rows]

def twelve(symbol):
    q = urllib.parse.urlencode({"symbol": symbol, "interval": "%dmin" % MINUTES, "outputsize": 3000,
                                "timezone": "UTC", "apikey": os.environ["TWELVEDATA_KEY"]})
    d = get_json("https://api.twelvedata.com/time_series?" + q)
    if "values" not in d:
        raise RuntimeError(d.get("message", "no data"))
    out = []
    for v in d["values"]:
        t = datetime.strptime(v["datetime"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        out.append((int(t.timestamp()), float(v["open"]), float(v["high"]), float(v["low"]), float(v["close"])))
    return sorted(out)

def closed(bars):
    now = time.time()
    return [b for b in bars if b[0] + BAR <= now]

def load(pair):
    """Returns (bars, silver_bars or None, note)."""
    if pair.endswith("USDT"):
        return closed(binance(pair.replace("/", ""))), None, ""
    if pair != "XAU/USD":
        return closed(twelve(pair)), None, ""
    try:
        gold, note = closed(twelve(pair)), ""
    except Exception as e:
        print("XAU/USD feed failed (%s), using gold token PAXG" % e)
        gold = [b for b in closed(binance("PAXGUSDT")) if datetime.fromtimestamp(b[0], timezone.utc).weekday() < 5]
        note = "Price from PAXG gold token. Check your broker's price before entering."
    silver = None  # silver is not available on the free price plan
    if silver is None:
        note = (note + " SMT check is off.").strip()
    return gold, silver, note

# ---------- Strategy engine ----------
def pivot(values, i, n, sign):
    """Value of a swing confirmed at bar i (sign 1 = high, -1 = low), else None."""
    if i < 2 * n:
        return None
    p = i - n
    v = values[p]
    for j in range(p - n, i + 1):
        if j != p and (values[j] - v) * sign >= (0 if j > p else 1e-12):
            return None
    return v

def day_key(t, crypto):
    d = datetime.fromtimestamp(t, timezone.utc)
    if crypto:
        return d.date()
    # Forex and gold days start at 17:00 New York, as on most charts
    return (d.astimezone(ZoneInfo("America/New_York")) + timedelta(hours=7)).date()

def run(bars, silver, crypto):
    """Replays the strategies over the candles and returns a list of events."""
    events = []
    H = [b[2] for b in bars]
    L = [b[3] for b in bars]
    trades = {k: {"state": 0} for k in "ABC"}
    setups = {1: {"state": 0}, -1: {"state": 0}}
    rng_hi = rng_lo = min_hi = min_lo = None
    hi_used = lo_used = True
    down_open = up_open = down_hi = down_lo = up_hi = up_lo = None
    atr, days, cur_key = None, [], None

    sm = {b[0]: b for b in silver} if silver else {}
    s_hist_h, s_hist_l = [], []
    s_rng_hi = s_rng_lo = None

    def emit(i, k, kind, **info):
        events.append(dict(time=bars[i][0], strategy=k, kind=kind, **info))

    def price(t, n):
        return t["entry"] + t["dir"] * n * TP_STEP * t["risk"]

    def arm(i, k, d, entry, stop, market):
        if not STRATEGIES[k] or entry is None or stop is None:
            return
        c = bars[i][4]
        risk = (entry - stop) * d
        if risk <= 0 or not (market or (c - entry) * d > 0):
            return
        old = trades[k]
        if old["state"] == 1:
            emit(i, k, "replaced_pending")
        if old["state"] == 2:
            emit(i, k, "replaced_open")
        t = dict(state=2 if market else 1, dir=d, bar=i, hit=0, entry=entry, stop=stop, risk=risk)
        trades[k] = t
        emit(i, k, "signal", dir=d, market=market, entry=entry, stop=stop,
             tps=[price(t, n) for n in range(1, TP_COUNT + 1)])

    def manage(i, k):
        t = trades[k]
        if t["state"] == 0:
            return
        d = t["dir"]
        worst, best = (L[i], H[i]) if d == 1 else (H[i], L[i])
        filled_now = False
        if t["state"] == 1:
            if (t["entry"] - worst) * d >= 0:
                t["state"] = 2
                filled_now = True
                emit(i, k, "filled", entry=t["entry"])
            elif (best - price(t, 1)) * d >= 0 or i - t["bar"] > MAX_BARS:
                t["state"] = 0
                emit(i, k, "cancelled")
        if t["state"] == 2:
            if (t["stop"] - worst) * d >= 0:
                t["state"] = 0
                emit(i, k, "stopped", stop=t["stop"])
            elif not filled_now:
                while t["hit"] < TP_COUNT and (best - price(t, t["hit"] + 1)) * d >= 0:
                    t["hit"] += 1
                    emit(i, k, "tp", n=t["hit"], level=price(t, t["hit"]))
                if t["hit"] == TP_COUNT:
                    t["state"] = 0

    prev = None
    for i, (ts, o, h, l, c) in enumerate(bars):
        tr = h - l if prev is None else max(h - l, abs(h - prev[4]), abs(l - prev[4]))
        atr = tr if atr is None else (atr * 13 + tr) / 14

        # Daily candles for CRT
        key = day_key(ts, crypto)
        new_day = key != cur_key
        if new_day:
            cur_key = key
            days.append([o, h, l, c])
        else:
            days[-1][1] = max(days[-1][1], h)
            days[-1][2] = min(days[-1][2], l)
            days[-1][3] = c

        # Silver data for SMT
        s_piv_h = s_piv_l = None
        if ts in sm:
            s_hist_h.append(sm[ts][2])
            s_hist_l.append(sm[ts][3])
            s_piv_h = pivot(s_hist_h, len(s_hist_h) - 1, RANGE_LEN, 1)
            s_piv_l = pivot(s_hist_l, len(s_hist_l) - 1, RANGE_LEN, -1)
        bull_smt = not silver or (s_rng_lo is not None and min(s_hist_l[-5:]) > s_rng_lo)
        bear_smt = not silver or (s_rng_hi is not None and max(s_hist_h[-5:]) < s_rng_hi)

        # Candle runs
        if c < o and not (prev and prev[4] < prev[1]):
            down_open = o
        if c > o and not (prev and prev[4] > prev[1]):
            up_open = o
        if c < o:
            down_hi, down_lo = h, l
        if c > o:
            up_hi, up_lo = h, l

        bos_up = not hi_used and c > rng_hi
        bos_down = not lo_used and c < rng_lo

        for k in "ABC":
            manage(i, k)

        # A: sweep, shift, CISD retest
        if STRATEGIES["A"]:
            for d in (1, -1):
                s = setups[d]
                level = rng_lo if d == 1 else rng_hi
                wick = l if d == 1 else h
                smt = bull_smt if d == 1 else bear_smt
                swept = level is not None and (level - wick) * d > 0
                if (s["state"] == 0 and swept) or (s["state"] == 1 and (s["extreme"] - wick) * d > 0):
                    if s["state"] == 0:
                        s["smt"] = False
                    s.update(state=1, bar=i, extreme=wick,
                             cisd=down_open if d == 1 else up_open,
                             shift=min_hi if d == 1 else min_lo)
                    s["smt"] = s["smt"] or smt
                if s["state"] == 1:
                    if i - s["bar"] > MAX_BARS:
                        s["state"] = 0
                    elif (s["smt"] and s["cisd"] is not None and s["shift"] is not None
                          and (c - s["cisd"]) * d > 0 and (c - s["shift"]) * d > 0):
                        arm(i, "A", d, s["cisd"], s["extreme"] - d * SL_ATR * atr, False)
                        s["state"] = 0

        # B: retest after a break of structure
        if bos_up and down_hi is not None:
            arm(i, "B", 1, down_hi, down_lo - SL_ATR * atr, False)
        if bos_down and up_lo is not None:
            arm(i, "B", -1, up_lo, up_hi + SL_ATR * atr, False)

        # C: CRT
        if new_day and len(days) >= 4:
            _, h1, l1, c1 = days[-2]
            _, h2, l2, _ = days[-3]
            if l1 < l2 and h1 <= h2 and c1 > l2 and c > l1:
                arm(i, "C", 1, c, l1 - SL_ATR * atr, True)
            if h1 > h2 and l1 >= l2 and c1 < h2 and c < h1:
                arm(i, "C", -1, c, h1 + SL_ATR * atr, True)

        if bos_up:
            hi_used = True
        if bos_down:
            lo_used = True

        ph, pl = pivot(H, i, RANGE_LEN, 1), pivot(L, i, RANGE_LEN, -1)
        sph, spl = pivot(H, i, SHIFT_LEN, 1), pivot(L, i, SHIFT_LEN, -1)
        if ph is not None:
            rng_hi, hi_used = ph, False
        if pl is not None:
            rng_lo, lo_used = pl, False
        if sph is not None:
            min_hi = sph
        if spl is not None:
            min_lo = spl
        if s_piv_l is not None:
            s_rng_lo = s_piv_l
        if s_piv_h is not None:
            s_rng_hi = s_piv_h
        prev = bars[i]
    return events

# ---------- Telegram ----------
def fmt(v, pair):
    if pair.startswith(("XAU", "BTC", "ETH")):
        return "%.2f" % v
    return ("%.3f" if "JPY" in pair else "%.5f") % v

def message(e, pair, note):
    closed_at = datetime.fromtimestamp(e["time"] + BAR, ZoneInfo("Africa/Lagos"))
    head = "%s %dM | %s: %s" % (pair, MINUTES, e["strategy"], NAMES[e["strategy"]])
    k = e["kind"]
    if k == "signal":
        side = "BUY" if e["dir"] == 1 else "SELL"
        lines = ["%s NEW %s" % ("\U0001F7E2" if e["dir"] == 1 else "\U0001F534", side), head,
                 "%s: %s" % ("Entry (market)" if e["market"] else "Entry (%s limit)" % side.lower(), fmt(e["entry"], pair)),
                 "SL: " + fmt(e["stop"], pair)]
        lines += ["TP%d: %s" % (n + 1, fmt(v, pair)) for n, v in enumerate(e["tps"])]
    else:
        text = {"filled": lambda: "Entry reached at " + fmt(e["entry"], pair),
                "cancelled": lambda: "Setup cancelled. Delete the pending order.",
                "replaced_pending": lambda: "New signal. Delete the old pending order.",
                "replaced_open": lambda: "New signal. Close the old trade.",
                "stopped": lambda: "Stop loss hit at " + fmt(e["stop"], pair),
                "tp": lambda: "TP%d hit at %s" % (e["n"], fmt(e["level"], pair))}[k]()
        lines = [head, text]
    lines.append("Candle closed " + closed_at.strftime("%d %b %H:%M") + " (Lagos)")
    if note:
        lines.append(note)
    return "\n".join(lines)

def clean_chat(chat):
    """Accepts an ID with stray quotes or spaces, a t.me/c/ link, or a @username."""
    chat = chat.strip().strip("\"'`").replace(" ", "")
    if "t.me/c/" in chat:
        return "-100" + chat.split("t.me/c/")[1].split("/")[0]
    # A plain number is a personal chat. Only a full channel ID missing its minus needs help
    if chat.isdigit() and len(chat) >= 13 and chat.startswith("100"):
        return "-" + chat
    return chat.replace("\u2212", "-").replace("\u2013", "-")

def telegram(method, params=None):
    token = os.environ["TELEGRAM_TOKEN"].strip()
    data = urllib.parse.urlencode(params).encode() if params else None
    try:
        return get_json("https://api.telegram.org/bot%s/%s" % (token, method), data)
    except urllib.error.HTTPError as err:
        try:
            reason = json.load(err).get("description", err.reason)
        except Exception:
            reason = err.reason
        raise RuntimeError("TELEGRAM SAYS: %s (error %s)" % (reason, err.code)) from None

def explain():
    """Prints which bot the token belongs to and which chats it can see."""
    try:
        print("Token belongs to: @%s" % telegram("getMe")["result"].get("username"))
        seen = {}
        for u in telegram("getUpdates")["result"]:
            for part in u.values():
                if isinstance(part, dict) and "chat" in part:
                    seen[part["chat"]["id"]] = part["chat"].get("title", "private chat")
        for cid, title in seen.items():
            if cid < 0:
                print("Bot can see channel/group: %s  ID: %s" % (title, cid))
        if not any(cid < 0 for cid in seen):
            print("Bot sees no channel yet. Post a new message in the channel and run again.")
    except Exception as err:
        print(err)

def send(text):
    """Sends to every chat. One broken chat must not block the others."""
    chats = [c for c in os.environ["TELEGRAM_CHAT_ID"].split(",") if c.strip()]
    errors = []
    for n, chat in enumerate(chats, 1):
        try:
            telegram("sendMessage", {"chat_id": clean_chat(chat), "text": text})
        except RuntimeError as err:
            print("Chat number %d failed. %s" % (n, err))
            errors.append(str(err))
        time.sleep(1)
    if len(errors) == len(chats):
        explain()
        sys.exit(errors[0] if errors else "TELEGRAM_CHAT_ID is empty")

def main():
    first = not os.path.exists(STATE_FILE)
    sent = [] if first else json.load(open(STATE_FILE))
    hello = "hello|" + hashlib.sha256(os.environ.get("TELEGRAM_CHAT_ID", "").encode()).hexdigest()[:10]
    status, ok = [], 0
    # Only check once per candle, so two timers never use the price allowance twice
    ran = "ran|%d" % (time.time() // BAR)
    if ran in sent and hello in sent:
        print("Already checked this candle. Nothing to do.")
        return
    try:
        for pair in PAIRS:
            try:
                bars, silver, note = load(pair)
                events = run(bars, silver, pair.endswith("USDT"))
                ok += 1
                status.append("%s: OK, last price %s. %s" % (pair, fmt(bars[-1][4], pair), note))
            except Exception as err:
                status.append("%s: FAILED (%s)" % (pair, err))
                continue
            for e in events:
                if time.time() - (e["time"] + BAR) > SEND_WINDOW_HOURS * HOUR:
                    continue
                key = "%s|%s|%s|%s|%s" % (pair, e["strategy"], e["kind"], e.get("n", ""), e["time"])
                if key in sent:
                    continue
                late = e["kind"] == "signal" and time.time() - (e["time"] + BAR) > MAX_SIGNAL_AGE_MIN * 60
                if not first and not late:
                    send(message(e, pair, note))
                sent.append(key)
        print("\n".join(status))
        # Say hello once, and again whenever the list of chats changes
        if hello not in sent:
            send("Signal bot connected (%d-minute signals).\n" % MINUTES + "\n".join(status))
            sent.append(hello)
    finally:
        # The first run only records what already happened, once Telegram works
        if not first or ok and sys.exc_info()[0] is None:
            if ok and sys.exc_info()[0] is None:
                sent = [k for k in sent if not k.startswith("ran|")] + [ran]
            json.dump(sent[-800:], open(STATE_FILE, "w"))
    if not ok:
        sys.exit("Every price feed failed")

if __name__ == "__main__":
    main()
