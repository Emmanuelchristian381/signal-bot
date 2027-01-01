import hashlib, json, os, sys, time, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

# ---------- Settings you can change ----------
SEND_SEVEN = False      # True also sends strategies B to H
PAIRS = ["XAU/USD", "EUR/USD", "GBP/USD", "USD/JPY", "AUD/USD", "USD/CAD", "USD/CHF", "NZD/USD",
         "BTC/USDT", "ETH/USDT"]      # ICC and Mentor retest run on every one of these
# usual spread, used by Mentor retest to ignore tiny setups (crypto uses 0.05% of price)
SPREAD = {"EUR/USD": .0001, "GBP/USD": .00015, "USD/JPY": .012, "AUD/USD": .00012,
          "USD/CAD": .00018, "USD/CHF": .00015, "NZD/USD": .00018}
STRATEGIES = {"A": True, "B": True, "C": True, "D": True, "E": True, "F": True, "G": True}
RANGE_LEN, SHIFT_LEN = 8, 2
TP_COUNT, TP_STEP = 5, 1.0
SL_ATR, MAX_BARS = 0.10, 30
# Filters for each strategy: only trade with the trend (EMA 200), smallest stop (in ATR), London/New York hours only
FILTERS = {
    "A": {"trend": True, "minstop": 2.0, "session": False},
    "B": {"trend": True, "minstop": 0.5, "session": False},
    "C": {"trend": True, "minstop": 0.5, "session": True},
    "D": {"trend": False, "minstop": 0.5, "session": True},
    "E": {"trend": False, "minstop": 0.5, "session": False},
    "F": {"trend": False, "minstop": 0.5, "session": True},
    "G": {"trend": False, "minstop": 0.5, "session": True},
}
SEND_WINDOW_HOURS = 1
MINUTES = 60            # candle size (1 hour)
MAX_SIGNAL_AGE_MIN = 20  # older new signals are not sent
STATE_FILE = "sent.json"
NAMES = {"A": "Sweep + CISD", "B": "SMC trend", "C": "CRT turtle soup", "D": "SMC reversal", "E": "APA", "F": "Break and retest", "G": "ICT", "H": "ICC", "M": "Mentor Retest"}
# The letter shown to you, in order of backtest results (the code keys above stay the same)
LETTER = {"H": "A", "A": "B", "D": "C", "F": "D", "C": "E", "G": "F", "B": "G", "E": "H", "M": "M"}
CLOSE_AT = {"A": 2, "B": 5, "C": 5, "D": 5, "E": 5, "F": 5, "G": 5, "H": 3}   # the TP where the trade is closed
HOUR = 3600
BAR = MINUTES * 60
INTERVAL = {15: ("15m", "15min"), 60: ("1h", "1h")}[MINUTES]   # Binance, Twelve Data

# ---------- Prices ----------
def get_json(url, data=None):
    req = urllib.request.Request(url, data=data, headers={"User-Agent": "signal-bot"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)

def binance(symbol):
    rows = get_json("https://data-api.binance.vision/api/v3/klines?symbol=%s&interval=%s&limit=1000" % (symbol, INTERVAL[0]))
    return [(int(r[0]) // 1000, float(r[1]), float(r[2]), float(r[3]), float(r[4])) for r in rows]

def binance_long(symbol, count=5000):
    rows, end = [], ""
    while len(rows) < count:
        page = get_json("https://data-api.binance.vision/api/v3/klines?symbol=%s&interval=15m&limit=1000%s" % (symbol, end))
        if not page:
            break
        rows = page + rows
        end = "&endTime=%d" % (page[0][0] - 1)
    return [(int(r[0]) // 1000, float(r[1]), float(r[2]), float(r[3]), float(r[4])) for r in rows]

def market_closed():
    """Gold and forex are shut from Friday 22:00 to Sunday 22:00 UTC."""
    n = datetime.fromtimestamp(time.time(), timezone.utc)
    return n.weekday() == 5 or (n.weekday() == 4 and n.hour >= 23) or (n.weekday() == 6 and n.hour < 22)

def twelve(symbol, interval=None, size=3000):
    q = urllib.parse.urlencode({"symbol": symbol, "interval": interval or INTERVAL[1], "outputsize": size,
                                "timezone": "UTC", "apikey": os.environ["TWELVEDATA_KEY"]})
    d = get_json("https://api.twelvedata.com/time_series?" + q)
    if "values" not in d:
        raise RuntimeError(d.get("message", "no data"))
    out = []
    for v in d["values"]:
        t = datetime.strptime(v["datetime"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        out.append((int(t.timestamp()), float(v["open"]), float(v["high"]), float(v["low"]), float(v["close"])))
    return sorted(out)

def closed(bars, sec=BAR):
    now = time.time()
    return [x for x in bars if x[0] + sec <= now]

def resample(bars, sec):
    out = []
    for t, o, h, l, c in bars:
        k = t // sec * sec
        if out and out[-1][0] == k:
            x = out[-1]
            out[-1] = (k, x[1], max(x[2], h), min(x[3], l), c)
        else:
            out.append((k, o, h, l, c))
    return out

def load_gold():
    """Returns (1-hour bars, 15-minute bars for ICC, note). One price request feeds both."""
    try:
        m15 = closed(twelve("XAU/USD", "15min", 5000), 900)
        return closed(resample(m15, HOUR), HOUR), m15, ""
    except Exception as e:
        print("XAU/USD feed failed (%s), using gold token PAXG. ICC is paused." % e)
        gold = [x for x in closed(binance("PAXGUSDT")) if datetime.fromtimestamp(x[0], timezone.utc).weekday() < 5]
        return gold, [], "Price from PAXG gold token. Check your broker's price before entering."

def load(pair):
    if pair.endswith("USDT"):
        return closed(binance(pair.replace("/", "")))
    return closed(twelve(pair))

# ---------- ICC: indication, correction, continuation (gold only) ----------
def icc_setups(ltf):
    """4-hour swings give trend and indication; 15-minute swings give correction and continuation."""
    H = resample(ltf, 4 * HOUR)
    high = [x[2] for x in H]
    low = [x[3] for x in H]
    mh = [x[2] for x in ltf]
    ml = [x[3] for x in ltf]
    hs = {1: [], -1: []}              # 4H swing highs (1) and lows (-1)
    broken = {1: None, -1: None}
    ls = {1: None, -1: None}          # 15M swings
    ind, hi, out = None, 0, []
    for i, (t, o, h, l, c) in enumerate(ltf):
        while hi < len(H) and H[hi][0] + 4 * HOUR <= t + 900:
            hc = H[hi][4]
            if ind and (hc - ind["major"]) * ind["d"] < 0:
                ind = None            # structure broken
            for d in (1, -1):
                if not hs[d] or not hs[-d]:
                    continue
                lvl = hs[d][-1]
                if (hc - lvl) * d > 0 and broken[d] != lvl:          # 1. indication
                    broken[d] = lvl
                    trend = (len(hs[1]) > 1 and len(hs[-1]) > 1 and (hs[1][-1] - hs[1][-2]) * d > 0
                             and (hs[-1][-1] - hs[-1][-2]) * d > 0)
                    if not trend:     # no higher highs and higher lows (or the reverse): no trade
                        if ind and ind["d"] != d:
                            ind = None
                        continue
                    ind = {"d": d, "major": hs[-d][-1], "stage": 1, "cx": None, "t": H[hi][0] + 4 * HOUR}
            sh, sl = pivot(high, hi, 3, 1), pivot(low, hi, 3, -1)
            if sh is not None:
                hs[1].append(sh)
            if sl is not None:
                hs[-1].append(sl)
            hi += 1
        prev_ls = dict(ls)
        sh, sl = pivot(mh, i, 2, 1), pivot(ml, i, 2, -1)
        if sh is not None:
            ls[1] = sh
        if sl is not None:
            ls[-1] = sl
        if not ind or t < ind["t"]:
            continue
        d = ind["d"]
        near = l if d == 1 else h
        if ind["stage"] == 1:
            lv = prev_ls[-d]
            if lv is not None and (c - lv) * d < 0:                   # 2. correction
                ind["stage"], ind["cx"] = 2, near
        else:
            if (near - ind["cx"]) * d < 0:
                ind["cx"] = near
            lv = prev_ls[d]
            if lv is not None and (c - lv) * d > 0 and (c - o) * d > 0:   # 3. continuation
                stop = ind["cx"] - d * 0.1 * (h - l)
                ny = datetime.fromtimestamp(t + 900, ZoneInfo("America/New_York"))
                if (c - stop) * d > 0 and 3 <= ny.hour < 17:          # London and New York only
                    out.append((i, d, c, stop))
                ind = None
    return out

def run_icc(ltf):
    """One ICC trade at a time: stop loss, or TP3 (3 times the risk)."""
    events = []
    setups = {x[0]: x for x in icc_setups(ltf)}
    trade = None
    for i, (t, o, h, l, c) in enumerate(ltf):
        def emit(kind, **info):
            events.append(dict(time=t, strategy="H", kind=kind, bar=900, **info))
        if trade:
            d = trade["d"]
            if ((l if d == 1 else h) - trade["stop"]) * d <= 0:
                emit("stopped", stop=trade["stop"])
                trade = None
            else:
                while trade["hit"] < 3 and ((h if d == 1 else l) - trade["tps"][trade["hit"]]) * d >= 0:
                    trade["hit"] += 1
                    emit("tp", n=trade["hit"], level=trade["tps"][trade["hit"] - 1])
                if trade["hit"] == 3:
                    trade = None
        elif i in setups:
            _, d, entry, stop = setups[i]
            tps = [entry + d * n * abs(entry - stop) for n in (1, 2, 3)]
            trade = {"d": d, "stop": stop, "tps": tps, "hit": 0}
            emit("signal", dir=d, market=True, entry=entry, stop=stop, tps=tps)
    return events

# ---------- Mentor Retest (gold 15M): sweep, strong break, limit order at 50% of the move ----------
def run_mentor(ltf, min_risk=1.35, move=0.3):
    """Stop at 78.6%. Half closes at TP1 (end of the move), half at the final target (-27%)."""
    events = []
    H4, hi, hs, trend = resample(ltf, 4 * HOUR), 0, {1: [], -1: []}, 0
    high4 = [x[2] for x in H4]
    low4 = [x[3] for x in H4]
    high = [x[2] for x in ltf]
    low = [x[3] for x in ltf]
    last = {1: None, -1: None}                # last 15M swing high (1) and low (-1)
    sweep = {1: None, -1: None}               # keyed by trade direction
    leg = {1: None, -1: None}
    order = {1: None, -1: None}               # limit order you are asked to have waiting
    trade, atr, prev = None, None, None

    def swing(values, i, n, sign):
        p = i - n
        if p < n:
            return None
        v = values[p]
        if all((v - values[j]) * sign > 0 for j in range(p - n, p)) and all((v - values[j]) * sign >= 0 for j in range(p + 1, i + 1)):
            return v
        return None

    for i, (t, o, h, l, c) in enumerate(ltf):
        def emit(kind, **info):
            events.append(dict(time=t, strategy="M", kind=kind, bar=900, **info))
        tr = h - l if prev is None else max(h - l, abs(h - prev), abs(l - prev))
        atr = tr if atr is None else (atr * 13 + tr) / 14
        prev = c

        # 1. was a waiting order reached by this candle?
        for d in (1, -1):
            q = order[d]
            if q and trade is None and ((l if d == 1 else h) - q["entry"]) * d <= 0:
                trade = dict(q, dir=d, hit=0)
                order[d] = None
                emit("filled", dir=d, entry=q["entry"])
                if order[-d]:
                    gone, order[-d] = order[-d]["entry"], None
                    emit("delete", dir=-d, entry=gone)
        # 2. look after the open trade
        if trade:
            d = trade["dir"]
            if ((l if d == 1 else h) - trade["stop"]) * d <= 0:
                emit("stopped", stop=trade["stop"], half=trade["hit"] == 1)
                trade = None
            else:
                while trade["hit"] < 2 and ((h if d == 1 else l) - trade["tps"][trade["hit"]]) * d >= 0:
                    trade["hit"] += 1
                    emit("tp", n=trade["hit"], level=trade["tps"][trade["hit"] - 1])
                if trade["hit"] == 2:
                    trade = None

        # 3. 4-hour trend
        while hi < len(H4) and H4[hi][0] + 4 * HOUR <= t + 900:
            sh, sl = swing(high4, hi, 2, 1), swing(low4, hi, 2, -1)
            if sh is not None:
                hs[1].append(sh)
            if sl is not None:
                hs[-1].append(sl)
            hi += 1
            if len(hs[1]) > 1 and len(hs[-1]) > 1:
                up = hs[1][-1] > hs[1][-2] and hs[-1][-1] > hs[-1][-2]
                down = hs[1][-1] < hs[1][-2] and hs[-1][-1] < hs[-1][-2]
                trend = 1 if up else -1 if down else 0

        # 4. sweep, strong break, and the move to retrace
        for d in (1, -1):
            far = l if d == 1 else h
            near = h if d == 1 else l
            q = leg[d]
            if q:
                level = q["end"] - d * 0.5 * (q["end"] - q["org"]) * d
                touched = (level - far) * d >= 0
                if i - q["i"] > 48 or (far - q["org"]) * d < 0 or (touched and i > q["i"]):
                    leg[d] = None
                elif (near - q["end"]) * d > 0:
                    q["end"] = near
            ls = last[-d]
            if ls is not None and (ls - far) * d > 0:
                if sweep[d] is None or i - sweep[d]["i"] > 30:
                    sweep[d] = {"i": i, "ext": far, "brk": last[d]}
            s = sweep[d]
            if s:
                s["ext"] = min(s["ext"], far) if d == 1 else max(s["ext"], far)
                if i - s["i"] > 30:
                    sweep[d] = s = None
            if s and s["brk"] is not None and (c - s["brk"]) * d > 0 and (c - o) * d > 0 and abs(c - o) > 0.8 * atr:
                if (near - s["ext"]) * d > 2 * atr:
                    leg[d] = {"org": s["ext"], "end": near, "i": i}
                sweep[d] = None
        sh, sl = swing(high, i, 3, 1), swing(low, i, 3, -1)
        if sh is not None:
            last[1] = sh
        if sl is not None:
            last[-1] = sl

        # 5. which order should be waiting during the next candle?
        lagos = datetime.fromtimestamp(t + 1800, ZoneInfo("Africa/Lagos")).hour
        session = 7 <= lagos < 11 or 13 <= lagos < 16
        for d in (1, -1):
            new, q = None, leg[d]
            if q and trade is None and session and trend == d:
                size = (q["end"] - q["org"]) * d
                entry = q["end"] - d * 0.5 * size
                stop = q["end"] - d * 0.786 * size
                if (entry - stop) * d > min_risk and (c - entry) * d > 0:
                    new = {"entry": entry, "stop": stop, "tps": [q["end"], q["end"] + d * 0.27 * size]}
            old = order[d]
            if new and not old:
                emit("order", dir=d, **new)
            elif new and abs(new["entry"] - old["entry"]) > move:
                emit("change", dir=d, **new)
            elif old and not new:
                emit("delete", dir=d, entry=old["entry"])
            elif old:
                new = old                  # tiny move: leave the order where it is
            order[d] = new
    return events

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
    trades = {k: {"state": 0} for k in "ABCDEFG"}
    setups = {1: {"state": 0}, -1: {"state": 0}}
    rng_hi = rng_lo = min_hi = min_lo = None
    hi_used = lo_used = True
    down_open = up_open = down_hi = down_lo = up_hi = up_lo = None
    atr = ema = None
    hour_key, h1h, h1l = None, [], []                 # F: 1-hour candles
    box = {1: None, -1: None}                         # F: level to break (1 up, -1 down)
    f_set = {1: None, -1: None}
    g_set = {1: None, -1: None}
    st_hc = st_lc = None                              # G: candle that made each minor swing
    block, h4h, h4l = None, [], []                    # 4-hour candles built from the 15M ones
    sw_h, sw_l, trend = [], [], 0                     # 4-hour swings and trend
    crt = None                                        # C: previous 4-hour range
    c_set = None                                      # C: setup after a sweep
    b_set = {1: None, -1: None}                       # B: order block waiting for liquidity
    ob_i = {1: -1, -1: -1}                            # candle number of the order block
    fvg = {1: (-1, None), -1: (-1, None)}             # latest price gap: (candle, near edge)
    liq_hi = liq_lo = st_hi = st_lo = None            # D: SMC
    d_dir, d_ext, d_tgt, d_bar, d_fvg = 0, None, None, 0, False
    swing = {1: None, -1: None}                       # E: APA, last swing high (1) and low (-1)
    apa = {1: None, -1: None}                         # E: level waiting, keyed by trade direction

    sm = {b[0]: b for b in silver} if silver else {}
    s_hist_h, s_hist_l = [], []
    s_rng_hi = s_rng_lo = None

    def emit(i, k, kind, **info):
        events.append(dict(time=bars[i][0], strategy=k, kind=kind, **info))

    def price(t, n):
        return t["entry"] + t["dir"] * n * t["step"] * t["risk"]

    def arm(i, k, d, entry, stop, market, step=TP_STEP, at_target=False):
        if not STRATEGIES[k] or entry is None or stop is None:
            return
        c = bars[i][4]
        risk = (entry - stop) * d
        if risk <= 0 or not (market or (c - entry) * d > 0):
            return
        f = FILTERS[k]
        if f["trend"] and (c - ema) * d <= 0:
            return
        if risk < f["minstop"] * atr:
            return
        if f["session"] and datetime.fromtimestamp(bars[i][0] + BAR + HOUR, timezone.utc).hour not in (8, 9, 10, 13, 14, 15, 16):
            return
        old = trades[k]
        if old["state"] == 2 and not old.get("quiet"):
            return            # never replace an open trade, so there is no "close the old trade" message
        t = dict(state=2 if market else 1, dir=d, bar=i, hit=0, entry=entry, stop=stop, risk=risk, step=step, drop=TP_COUNT if at_target else 1)
        trades[k] = t
        if market:          # a waiting (limit) setup stays silent until price really gets there
            emit(i, k, "signal", dir=d, market=True, entry=entry, stop=stop,
                 tps=[price(t, n) for n in range(1, (2 if k == "A" else TP_COUNT) + 1)])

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
            elif (best - price(t, t["drop"])) * d >= 0 or i - t["bar"] > (96 if t["drop"] > 1 else MAX_BARS):
                t["state"] = 0
        if t["state"] == 2:
            if (t["stop"] - worst) * d >= 0:
                t["state"] = 0
                if not filled_now and not t.get("quiet"):
                    emit(i, k, "stopped", stop=t["stop"])
            elif filled_now:
                # Alert now, only if the candle still closed between the stop and TP1
                now = bars[i][4]
                if (now - t["stop"]) * d > 0 and (price(t, 1) - now) * d > 0:
                    emit(i, k, "signal", dir=d, market=True, entry=now, stop=t["stop"],
                         tps=[price(t, n) for n in range(1, (2 if k == "A" else TP_COUNT) + 1)])
                else:
                    t["quiet"] = True
            else:
                last = 2 if k == "A" else TP_COUNT
                while t["hit"] < last and (best - price(t, t["hit"] + 1)) * d >= 0:
                    t["hit"] += 1
                    if not t.get("quiet"):
                        emit(i, k, "tp", n=t["hit"], level=price(t, t["hit"]))
                if t["hit"] == last:
                    t["state"] = 0

    prev = None
    for i, (ts, o, h, l, c) in enumerate(bars):
        tr = h - l if prev is None else max(h - l, abs(h - prev[4]), abs(l - prev[4]))
        atr = tr if atr is None else (atr * 13 + tr) / 14
        ema = c if ema is None else ema + (c - ema) * 2 / 201

        # 4-hour candles, swings and trend
        ny = datetime.fromtimestamp(ts + 10800, ZoneInfo("America/New_York"))
        key = (ny.toordinal(), ny.hour // 4)
        new_block = key != block
        if new_block:
            if block is not None:
                crt = {"hi": h4h[-1], "lo": h4l[-1], "used": False}
                for vals, store, sign in ((h4h, sw_h, 1), (h4l, sw_l, -1)):
                    v = pivot(vals, len(vals) - 1, 2, sign)
                    if v is not None:
                        store.append(v)
                if len(sw_h) > 1 and len(sw_l) > 1:
                    up = sw_h[-1] > sw_h[-2] and sw_l[-1] > sw_l[-2]
                    down = sw_h[-1] < sw_h[-2] and sw_l[-1] < sw_l[-2]
                    trend = 1 if up else -1 if down else 0
            block = key
            h4h.append(h)
            h4l.append(l)
        else:
            h4h[-1] = max(h4h[-1], h)
            h4l[-1] = min(h4l[-1], l)

        # Price gaps (FVG)
        if i >= 2:
            if l > H[i - 2]:
                fvg[1] = (i, l)
            if h < L[i - 2]:
                fvg[-1] = (i, h)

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
            down_hi, down_lo, ob_i[1] = h, l, i
        if c > o:
            up_hi, up_lo, ob_i[-1] = h, l, i

        bos_up = not hi_used and c > rng_hi
        bos_down = not lo_used and c < rng_lo

        for k in "ABCDEFG":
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

        # B: SMC with the 4H trend - break of structure, order block + gap, wait for liquidity
        if STRATEGIES["B"]:
            for d, broke in ((1, bos_up), (-1, bos_down)):
                s = b_set[d]
                if s:
                    touched = (s["near"] - (l if d == 1 else h)) * d >= 0
                    if touched or i - s["bar"] > 96 or trend != d:
                        b_set[d] = None
                    else:
                        s["tgt"] = max(s["tgt"], h) if d == 1 else min(s["tgt"], l)
                        m = pivot(L, i, 2, -1) if d == 1 else pivot(H, i, 2, 1)
                        if m is not None and i - 2 > s["bar"] and (m - s["near"]) * d > 0:
                            stop = s["far"] - d * SL_ATR * atr
                            risk = (s["near"] - stop) * d
                            rr = (s["tgt"] - s["near"]) * d / risk if risk > 0 else 0
                            if rr >= 2 and trades["B"]["state"] == 0:
                                arm(i, "B", d, s["near"], stop, False, rr / TP_COUNT, True)
                            b_set[d] = None
                ob = (down_hi, down_lo) if d == 1 else (up_lo, up_hi)
                if broke and trend == d and ob[0] is not None and fvg[d][0] > ob_i[d]:
                    b_set[d] = {"near": ob[0], "far": ob[1], "bar": i, "tgt": h if d == 1 else l}

        # C: CRT turtle soup - sweep the last 4H range, structure shift, enter on the gap
        if STRATEGIES["C"]:
            if c_set is None and crt and not crt["used"]:
                if h > crt["hi"] and l >= crt["lo"]:
                    c_set = {"d": -1, "ext": h, "tgt": crt["lo"], "bar": i, "mss": False}
                elif l < crt["lo"] and h <= crt["hi"]:
                    c_set = {"d": 1, "ext": l, "tgt": crt["hi"], "bar": i, "mss": False}
                if c_set:
                    c_set["back"] = crt["lo"] if c_set["d"] == 1 else crt["hi"]
                    crt["used"] = True
            if c_set:
                d = c_set["d"]
                c_set["ext"] = max(c_set["ext"], h) if d == -1 else min(c_set["ext"], l)
                level = st_lo if d == -1 else st_hi
                if level is not None and (c - level) * d > 0:
                    c_set["mss"] = True
                reached = (h if d == 1 else -l) >= c_set["tgt"] * d
                if reached or i - c_set["bar"] > 16:
                    c_set = None
                elif c_set["mss"] and fvg[d][0] > c_set["bar"]:
                    entry = fvg[d][1]
                    stop = c_set["ext"] - d * SL_ATR * atr
                    risk = (entry - stop) * d
                    rr = (c_set["tgt"] - entry) * d / risk if risk > 0 else 0
                    if rr >= 2 and trades["C"]["state"] == 0 and trend == d and (c - c_set["back"]) * d > 0:
                        arm(i, "C", d, entry, stop, False, rr / TP_COUNT, True)
                    c_set = None

        utc = datetime.fromtimestamp(ts, timezone.utc)

        # D: SMC - liquidity sweep, change of character, limit order at the last opposite candle
        if STRATEGIES["D"]:
            flat = trades["D"]["state"] == 0
            if flat and d_dir == 0 and 7 <= utc.hour < 17:
                if liq_hi is not None and liq_lo is not None and h > liq_hi:
                    d_dir, d_ext, d_tgt, d_bar, liq_hi = -1, h, liq_lo, i, None
                    d_fvg = False
                elif liq_lo is not None and liq_hi is not None and l < liq_lo:
                    d_dir, d_ext, d_tgt, d_bar, liq_lo = 1, l, liq_hi, i, None
                    d_fvg = False
            if d_dir:
                d_ext = max(d_ext, h) if d_dir == -1 else min(d_ext, l)
                if i - d_bar >= 2 and (h < L[i - 2] if d_dir == -1 else l > H[i - 2]):
                    d_fvg = True
                level = st_lo if d_dir == -1 else st_hi
                choch = level is not None and (c - level) * d_dir > 0
                if choch and flat and d_fvg:
                    entry = up_lo if d_dir == -1 else down_hi
                    if entry is not None:
                        stop = d_ext - d_dir * SL_ATR * atr
                        risk = (entry - stop) * d_dir
                        rr = (d_tgt - entry) * d_dir / risk if risk > 0 else 0
                        if rr >= 3:
                            arm(i, "D", d_dir, entry, stop, False, rr / TP_COUNT, True)
                    d_dir = 0
                elif i - d_bar > MAX_BARS:
                    d_dir = 0

        # E: APA - a lower high (higher low) whose move breaks structure, then a retest of it
        if STRATEGIES["E"]:
            sh, sl = pivot(H, i, 5, 1), pivot(L, i, 5, -1)
            for d in (-1, 1):                     # -1 sell, 1 buy
                a = apa[d]
                if a:
                    leg = sl if d == -1 else sh   # swing that ends the breaking move
                    if (c - a["far"]) * d < 0:
                        apa[d] = None             # closed beyond the zone: invalid
                        continue
                    if (c - a["base"]) * d > 0:
                        a["broke"] = True
                    if a["broke"] and leg is not None and (leg - a["base"]) * d > 0:
                        a["target"] = leg
                    if a["target"] is None:
                        continue
                    wick = h if d == -1 else l
                    if (a["near"] - wick) * d < 0:
                        continue                  # price is not back in the zone yet
                    body = abs(c - o)
                    tail = h - max(o, c) if d == -1 else min(o, c) - l
                    pin = tail >= 2 * body
                    engulf = prev is not None and (c - o) * d > 0 and (prev[4] - prev[1]) * d < 0 and (c - prev[1]) * d >= 0
                    if pin or engulf:
                        end = min(a["far"], l) if d == 1 else max(a["far"], h)
                        stop = end - d * SL_ATR * atr
                        risk = (c - stop) * d
                        rr = (a["target"] - c) * d / risk if risk > 0 else 0
                        if rr >= 2 and trades["E"]["state"] == 0:
                            arm(i, "E", d, c, stop, True, rr / TP_COUNT, True)
                            apa[d] = None
            for side, new in ((1, sh), (-1, sl)):
                if new is None:
                    continue
                d = -side                         # swing high gives a sell level
                base = swing[-side]
                lower = swing[side] is not None and (swing[side] - new) * side > 0
                if lower and base is not None and not (apa[d] and apa[d]["broke"]):
                    # The zone is the whole candle that made the swing
                    near, far = (L[i - 5], H[i - 5]) if side == 1 else (H[i - 5], L[i - 5])
                    apa[d] = {"near": near, "far": far, "base": base, "broke": False, "target": None}
                swing[side] = new

        # F: break and retest of a 1-hour level
        if ts // 3600 != hour_key:
            if hour_key is not None:
                for d, vals in ((1, h1h), (-1, h1l)):
                    v = pivot(vals, len(vals) - 1, 2, d)
                    if v is not None:
                        box[d] = v
            hour_key = ts // 3600
            h1h.append(h)
            h1l.append(l)
        else:
            h1h[-1] = max(h1h[-1], h)
            h1l[-1] = min(h1l[-1], l)
        if STRATEGIES["F"]:
            for d in (1, -1):
                half = 0.15 * atr
                s = f_set[d]
                if s is None:
                    lv = box[d]
                    if ts % 3600 == 3600 - BAR and i >= 3600 // BAR and lv is not None and (c - (lv + d * half)) * d > 0 and (bars[i - 3600 // BAR][4] - (lv + d * half)) * d <= 0:
                        f_set[d] = {"lv": lv, "half": half, "peak": h if d == 1 else l, "back": False,
                                    "low": None, "hl": False, "bar": i}
                        box[d] = None
                    continue
                if i - s["bar"] > 96:
                    f_set[d] = None
                    continue
                if not s["back"]:
                    s["peak"] = max(s["peak"], h) if d == 1 else min(s["peak"], l)
                    if (c - (s["lv"] - d * s["half"])) * d < 0:
                        s["back"], s["low"] = True, l if d == 1 else h
                    continue
                wick = l if d == 1 else h
                if (s["low"] - wick) * d > 0:
                    s["low"], s["hl"] = wick, False
                m = pivot(L, i, 2, -1) if d == 1 else pivot(H, i, 2, 1)
                if m is not None and (m - s["low"]) * d > 0:
                    s["hl"] = True
                if s["hl"] and (c - (s["lv"] + d * s["half"])) * d > 0:
                    stop = s["low"] - d * SL_ATR * atr
                    risk = (c - stop) * d
                    rr = (s["peak"] - c) * d / risk if risk > 0 else 0
                    if rr >= 1 and trades["F"]["state"] == 0:
                        arm(i, "F", d, c, stop, True, rr / TP_COUNT, True)
                    f_set[d] = None

        # G: ICT - break, inducement taken, order block, market shift, retest
        if STRATEGIES["G"]:
            for d, broke in ((1, bos_up), (-1, bos_down)):
                s = g_set[d]
                if s:
                    wick = l if d == 1 else h
                    if i - s["bar"] > 96 or (c - s["far"]) * d < 0:
                        g_set[d] = None
                    else:
                        s["tgt"] = max(s["tgt"], h) if d == 1 else min(s["tgt"], l)
                        m = pivot(L, i, 3, -1) if d == 1 else pivot(H, i, 3, 1)
                        if s["idm"] is None:
                            if m is not None and i - 3 > s["bar"] and (m - s["near"]) * d > 0:
                                s["idm"] = m
                        elif (s["idm"] - wick) * d > 0:
                            s["swept"] = True
                        if s["swept"] and (s["near"] - wick) * d >= 0:
                            s["at_ob"] = True
                        level = st_hi if d == 1 else st_lo
                        zone = st_hc if d == 1 else st_lc
                        if s["at_ob"] and level is not None and (c - level) * d > 0:
                            entry = zone[0] if d == 1 else zone[1]
                            stop = (zone[1] if d == 1 else zone[0]) - d * SL_ATR * atr
                            risk = (entry - stop) * d
                            rr = (s["tgt"] - entry) * d / risk if risk > 0 else 0
                            if rr >= 2 and trades["G"]["state"] == 0:
                                arm(i, "G", d, entry, stop, False, rr / TP_COUNT, True)
                            g_set[d] = None
                ob = (down_hi, down_lo) if d == 1 else (up_lo, up_hi)
                if broke and ob[0] is not None and g_set[d] is None:
                    g_set[d] = {"near": ob[0], "far": ob[1], "bar": i, "tgt": h if d == 1 else l,
                                "idm": None, "swept": False, "at_ob": False}

        lh, ll = pivot(H, i, 20, 1), pivot(L, i, 20, -1)
        mh, ml = pivot(H, i, 3, 1), pivot(L, i, 3, -1)
        if lh is not None:
            liq_hi = lh
        if ll is not None:
            liq_lo = ll
        if mh is not None:
            st_hi, st_hc = mh, (H[i - 3], L[i - 3])
        if ml is not None:
            st_lo, st_lc = ml, (H[i - 3], L[i - 3])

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

def test_note(strategy, pair):
    """What the past-price tests showed for this strategy on this pair."""
    if pair in ("NZD/USD", "ETH/USDT"):
        return "Test note: this pair has not been tested."
    if strategy == "H":
        if pair in ("USD/JPY", "AUD/USD"):
            return "Test note: ICC lost on this pair."
        if pair in ("GBP/USD", "USD/CAD", "USD/CHF"):
            return "Test note: ICC lost on this pair in older years."
    if strategy == "M" and pair != "XAU/USD":
        return "Test note: Mentor retest lost on this pair." if pair != "BTC/USDT" else "Test note: Mentor retest was weak on BTC."
    return ""

def dollars(distance, price, pair):
    """About how many dollars 0.01 lot moves over this distance."""
    if pair.startswith("XAU"):
        return distance
    if pair.endswith("USDT"):
        return distance * 0.01
    return distance * 1000 / (price if pair.startswith("USD/") else 1)

def message(e, pair, note):
    sec = e.get("bar", BAR)
    closed_at = datetime.fromtimestamp(e["time"] + sec, ZoneInfo("Africa/Lagos"))
    head = "%s %dM | %s: %s" % (pair, sec // 60, LETTER[e["strategy"]], NAMES[e["strategy"]])
    k = e["kind"]
    if e["strategy"] == "M" and k in ("order", "change", "delete", "filled", "tp"):
        side = "BUY" if e.get("dir") == 1 else "SELL"
        if k in ("order", "change"):
            title = "NEW ORDER: place %s LIMIT" % side if k == "order" else "MOVE your %s LIMIT order to these prices" % side
            d = dollars(abs(e["entry"] - e["stop"]), e["entry"], pair)     # $ lost per 0.01 lot
            lines = ["\U0001F7E1 " + title, head, "Entry: " + fmt(e["entry"], pair), "SL: " + fmt(e["stop"], pair),
                     "TP1: " + fmt(e["tps"][0], pair), "TP2: " + fmt(e["tps"][1], pair)]
            if 2 * d <= 30:
                lines.append("Use 2 orders of 0.01 lot: one with TP1, one with TP2. Loss if SL is hit: about $%.0f." % (2 * d))
            elif d <= 30:
                lines.append("Use only 1 order of 0.01 lot, with TP1. Loss if SL is hit: about $%.0f." % d)
            else:
                lines.append("SKIP this one: even 0.01 lot would risk about $%.0f." % d)
            lines += ["It is NOT a trade until price reaches the entry.", "Results not proven. You can lose money."]
        elif k == "delete":
            lines = ["\u26AA DELETE your unfilled %s LIMIT orders at %s" % (side, fmt(e["entry"], pair)), head]
        elif k == "filled":
            lines = ["\U0001F535 %s order reached at %s. You are in the trade." % (side, fmt(e["entry"], pair)), head]
        else:
            lines = [head, "%s hit at %s" % ("TP1" if e["n"] == 1 else "TP2", fmt(e["level"], pair))]
    elif k == "signal":
        side = "BUY" if e["dir"] == 1 else "SELL"
        lines = ["%s NEW %s" % ("\U0001F7E2" if e["dir"] == 1 else "\U0001F534", side), head,
                 "Enter now at market, price about " + fmt(e["entry"], pair),
                 "SL: " + fmt(e["stop"], pair)]
        lines += ["TP%d: %s" % (n + 1, fmt(v, pair)) for n, v in enumerate(e["tps"])]
        lines.append("Skip it if price has already reached TP1 or SL.")
        lines.append("Close at TP%d. Use 0.01 lot." % CLOSE_AT[e["strategy"]])
        loss = dollars(abs(e["entry"] - e["stop"]), e["entry"], pair)
        lines.append("If SL is hit you lose about $%.0f at 0.01 lot. Skip it if that is more than $30." % loss)
        lines.append("Results not proven. You can lose money.")
    else:
        text = {"stopped": lambda: "Stop loss hit at " + fmt(e["stop"], pair),
                "tp": lambda: "TP%d hit at %s" % (e["n"], fmt(e["level"], pair))}[k]()
        if e["strategy"] == "M" and e.get("half"):
            text += " on the second order (TP1 was already taken)"
        lines = [head, text]
    if k in ("signal", "order") and test_note(e["strategy"], pair):
        lines.append(test_note(e["strategy"], pair))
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
    hello = "hello|v5|" + hashlib.sha256(os.environ.get("TELEGRAM_CHAT_ID", "").encode()).hexdigest()[:10]
    status, ok = [], 0
    # A to G are checked once an hour, ICC on gold every 15 minutes
    ran = "ran|%d" % (time.time() // HOUR)
    quarter = "icc|%d" % (time.time() // 900)
    hourly = ran not in sent or hello not in sent
    if hello in sent and quarter in sent:
        print("Already checked this candle. Nothing to do.")
        return
    try:
        for pair in PAIRS:
            crypto = pair.endswith("USDT")
            if not crypto and market_closed() and hello in sent:
                status.append("%s: market closed" % pair)
                continue
            try:
                note = ""
                if pair == "XAU/USD":
                    bars, m15, note = load_gold()
                else:
                    m15 = closed(binance_long(pair.replace("/", "")) if crypto else twelve(pair, "15min", 5000), 900)
                    bars = closed(resample(m15, HOUR), HOUR)
                events = run(bars, None, crypto) if hourly and SEND_SEVEN else []
                if m15:
                    events += run_icc(m15)
                    if pair == "XAU/USD":
                        events += run_mentor(m15)
                    else:
                        spread = 0.0005 * m15[-1][4] if crypto else SPREAD[pair]
                        events += run_mentor(m15, 4.5 * spread, spread)
                ok += 1
                status.append("%s: OK, last price %s. %s" % (pair, fmt(bars[-1][4], pair), note))
            except Exception as err:
                status.append("%s: FAILED (%s)" % (pair, err))
                continue
            for e in events:
                end = e["time"] + e.get("bar", BAR)
                if time.time() - end > SEND_WINDOW_HOURS * HOUR:
                    continue
                key = "%s|%s|%s|%s|%s" % (pair, e["strategy"], e["kind"], e.get("n", e.get("dir", "")), e["time"])
                if key in sent:
                    continue
                late = e["kind"] in ("signal", "order", "change") and time.time() - end > MAX_SIGNAL_AGE_MIN * 60
                if not first and not late:
                    send(message(e, pair, note))
                sent.append(key)
        print("\n".join(status))
        # Say hello once, and again whenever the list of chats changes
        if hello not in sent:
            send("Signal bot updated. Now sending ICC and Mentor retest on all pairs.\n" + "\n".join(status))
            sent.append(hello)
    finally:
        # The first run only records what already happened, once Telegram works
        if not first or ok and sys.exc_info()[0] is None:
            if ok and sys.exc_info()[0] is None:
                sent = [k for k in sent if not k.startswith(("ran|", "icc|"))] + [quarter]
                sent.append(ran)
            json.dump(sent[-800:], open(STATE_FILE, "w"))
    if not ok and not market_closed():
        sys.exit("Every price feed failed")

if __name__ == "__main__":
    main()
