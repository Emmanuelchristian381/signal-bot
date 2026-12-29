import hashlib, json, os, sys, time, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

# ---------- Settings you can change ----------
PAIRS = ["XAU/USD", "EUR/USD", "GBP/USD", "USD/JPY", "AUD/USD", "USD/CAD", "USD/CHF", "NZD/USD",
         "BTC/USDT", "ETH/USDT"]
STRATEGIES = {"A": True, "B": True, "C": True, "D": True, "E": True, "F": True, "G": True}
RANGE_LEN, SHIFT_LEN = 8, 2
TP_COUNT, TP_STEP = 5, 1.0
SL_ATR, MAX_BARS = 0.10, 30
SEND_WINDOW_HOURS = 1
MINUTES = 15            # candle size
MAX_SIGNAL_AGE_MIN = 20  # older new signals are not sent
STATE_FILE = "sent.json"
NAMES = {"A": "Sweep + CISD", "B": "SMC trend", "C": "CRT turtle soup", "D": "SMC reversal", "E": "APA", "F": "Break and retest", "G": "ICT"}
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
    trades = {k: {"state": 0} for k in "ABCDEFG"}
    setups = {1: {"state": 0}, -1: {"state": 0}}
    rng_hi = rng_lo = min_hi = min_lo = None
    hi_used = lo_used = True
    down_open = up_open = down_hi = down_lo = up_hi = up_lo = None
    atr = None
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
        old = trades[k]
        if old["state"] == 1:
            emit(i, k, "replaced_pending")
        if old["state"] == 2:
            emit(i, k, "replaced_open")
        t = dict(state=2 if market else 1, dir=d, bar=i, hit=0, entry=entry, stop=stop, risk=risk, step=step, drop=TP_COUNT if at_target else 1)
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
            elif (best - price(t, t["drop"])) * d >= 0 or i - t["bar"] > (96 if t["drop"] > 1 else MAX_BARS):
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

        # 4-hour candles, swings and trend
        key = ts // 14400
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
                    if rr >= 2 and trades["C"]["state"] == 0:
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
                    if lv is not None and (c - (lv + d * half)) * d > 0 and prev and (prev[4] - (lv + d * half)) * d <= 0:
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
        if e["strategy"] != "A":
            lines.append("New strategy, not tested yet: demo only.")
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
