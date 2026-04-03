# -*- coding: utf-8 -*-
"""
🐺 Wolf Flow Liquidity Scanner v3.0
Binance (Spot→Data→Futures fallback) + MEXC
Wolf Flow style signals — EMA + Volume Spike + Flow
"""

import os, time, json, logging
from datetime import datetime, timezone
from typing import Dict, List, Tuple, Optional

import requests

# ══════════════════════════════════════════════════════
#  CONFIG
# ══════════════════════════════════════════════════════

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "")
CHAT_ID        = os.getenv("CHAT_ID", "")
GROUP_ID       = os.getenv("GROUP_ID", "")

REDIS_URL   = os.getenv("REDIS_URL", os.getenv("UPSTASH_REDIS_REST_URL", ""))
REDIS_TOKEN = os.getenv("UPSTASH_REDIS_REST_TOKEN", "")
REDIS_KEY   = "wolf_v3"

# Scan intervals
FAST_SCAN_S = 30    # every 30s — fast loop
SLOW_SCAN_S = 300   # every 5min — 1h klines

COOLDOWN    = 7200  # 2h per coin

# Fast scanner — 5m candles
FAST_VOL_SPIKE   = 5.0
FAST_PRICE_MOVE  = 2.0
FAST_TICKER_MOVE = 1.5   # 30s delta to trigger klines fetch

# Slow scanner — 1h candles
SLOW_VOL_SPIKE  = 3.0
SLOW_PRICE_MOVE = 3.0

# Flow
FLOW_RATIO   = 1.3
FLOW_CANDLES = 3

# Filters
MIN_VOL_BINANCE = 500_000
MIN_VOL_MEXC    = 50_000
MAX_PUMP_24H    = 60.0
LATE_ENTRY_PCT  = 0.85

# Milestones  (first = WIN confirmed)
MILESTONES  = [2, 5, 10, 15, 20, 25, 30, 40, 50, 75, 100]
TRACK_HOURS = 24

# Daily report UTC hour
REPORT_HOUR = 23

STABLECOINS   = {"USDC","BUSD","DAI","TUSD","USDD","FDUSD","USDP","PYUSD","USDB","USDX","EURC","USDT"}
SKIP_KEYWORDS = {"UP","DOWN","BULL","BEAR","3L","3S","2L","2S","HEDGE"}

# Binance: 3 endpoints tried in order
BINANCE_SPOT    = "https://api.binance.com/api/v3"
BINANCE_DATA    = "https://data-api.binance.vision/api/v3"  # CDN, rarely blocked
BINANCE_FUTURES = "https://fapi.binance.com/fapi/v1"
MEXC_BASE       = "https://api.mexc.com/api/v3"

# ══════════════════════════════════════════════════════
#  STATE
# ══════════════════════════════════════════════════════

prev_prices : Dict[str, float] = {}
alerted     : Dict[str, float] = {}
tracking    : Dict[str, dict]  = {}   # sym → {entry, t0, hit, max, exchange, peak_time}

last_fast       = 0.0
last_slow       = 0.0
last_report_day = -1
signal_count    = 0

# ══════════════════════════════════════════════════════
#  LOGGING
# ══════════════════════════════════════════════════════

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s  %(levelname)-7s  %(message)s",
                    datefmt="%Y-%m-%d %H:%M:%S")
log = logging.getLogger("wolf")

# ══════════════════════════════════════════════════════
#  HTTP
# ══════════════════════════════════════════════════════

S = requests.Session()
S.headers.update({"User-Agent": "WolfFlowBot/3.0"})

def _get(url, params=None, timeout=10):
    try:
        r = S.get(url, params=params, timeout=timeout)
        r.raise_for_status()
        return r.json()
    except Exception as e:
        log.debug("GET %s → %s", url, e)
        return None

# ══════════════════════════════════════════════════════
#  REDIS
# ══════════════════════════════════════════════════════

def _redis(method, path, body=None):
    if not REDIS_URL or not REDIS_TOKEN:
        return None
    try:
        url = REDIS_URL.rstrip("/") + path
        h   = {"Authorization": f"Bearer {REDIS_TOKEN}"}
        r   = S.get(url, headers=h, timeout=5) if method == "GET" \
              else S.post(url, headers=h, json=body, timeout=5)
        return r.json()
    except Exception as e:
        log.debug("Redis: %s", e)
        return None

def save_state():
    if not REDIS_URL: return
    state = {
        "alerted":  dict(alerted),
        "tracking": {k: {**v, "hit": list(v["hit"])} for k, v in tracking.items()},
        "signal_count": signal_count,
    }
    _redis("POST", f"/set/{REDIS_KEY}", {"value": json.dumps(state)})

def load_state():
    global alerted, tracking, signal_count
    if not REDIS_URL: return
    resp = _redis("GET", f"/get/{REDIS_KEY}")
    if not resp or not resp.get("result"): return
    try:
        s = json.loads(resp["result"])
        alerted.update(s.get("alerted", {}))
        signal_count = int(s.get("signal_count", 0))
        for k, v in s.get("tracking", {}).items():
            v["hit"] = set(v.get("hit", []))
            tracking[k] = v
        log.info("State loaded: alerted=%d  tracking=%d  signals=%d",
                 len(alerted), len(tracking), signal_count)
    except Exception as e:
        log.warning("State load failed: %s", e)

# ══════════════════════════════════════════════════════
#  DATA FETCHING
# ══════════════════════════════════════════════════════

def _valid(sym):
    if not sym.endswith("USDT"): return False
    b = sym[:-4]
    if b in STABLECOINS: return False
    if any(k in b for k in SKIP_KEYWORDS): return False
    if "(" in sym: return False
    return True

def _parse(data, exchange, base_url):
    out = {}
    for t in data:
        sym = t.get("symbol","")
        if not _valid(sym): continue
        try:
            price = float(t.get("lastPrice") or 0)
            if price <= 0: continue
            qv  = float(t.get("quoteVolume") or 0)
            bv  = float(t.get("volume")      or 0)
            vol = qv if qv > 1 else bv * price
            out[sym] = {
                "price":    price,
                "vol":      vol,
                "change":   float(t.get("priceChangePercent") or 0),
                "high24":   float(t.get("highPrice") or price),
                "low24":    float(t.get("lowPrice")  or price),
                "exchange": exchange,
                "base_url": base_url,
            }
        except Exception:
            continue
    return out

def fetch_binance():
    for url, label in [
        (BINANCE_SPOT,    "Spot"),
        (BINANCE_DATA,    "Data CDN"),
        (BINANCE_FUTURES, "Futures"),
    ]:
        data = _get(f"{url}/ticker/24hr")
        if isinstance(data, list) and len(data) > 100:
            out = _parse(data, "Binance", url)
            log.info("Binance %s: %d tickers", label, len(out))
            return out
        log.warning("Binance %s blocked/failed", label)
    log.warning("All Binance endpoints failed — MEXC only")
    return {}

def fetch_mexc():
    data = _get(f"{MEXC_BASE}/ticker/24hr")
    if not isinstance(data, list):
        log.warning("MEXC: no data")
        return {}
    out = _parse(data, "MEXC", MEXC_BASE)
    log.info("MEXC: %d tickers", len(out))
    return out

def fetch_klines(sym, base_url, interval="5m", limit=25):
    data = _get(f"{base_url}/klines", {"symbol": sym, "interval": interval, "limit": limit})
    return data if isinstance(data, list) else []

# ══════════════════════════════════════════════════════
#  ANALYSIS
# ══════════════════════════════════════════════════════

def _qvol(c):
    try:
        v = float(c[7]); return v if v > 0 else float(c[5])*float(c[4])
    except Exception:
        try: return float(c[5])*float(c[4])
        except Exception: return 0.0

def vol_spike_and_move(candles):
    if len(candles) < 8: return 0.0, 0.0
    vols     = [_qvol(c) for c in candles]
    last_vol = vols[-1]
    avg_vol  = sum(vols[:-2]) / max(len(vols)-2, 1)
    if avg_vol <= 0: return 0.0, 0.0
    spike = last_vol / avg_vol
    try:
        o = float(candles[-1][1]); cl = float(candles[-1][4])
        move = (cl - o) / o * 100 if o > 0 else 0.0
    except Exception:
        move = 0.0
    return spike, move

def calc_flow(candles):
    buy = sell = 0.0
    for c in candles[-FLOW_CANDLES:]:
        try:
            h, lo, cl = float(c[2]), float(c[3]), float(c[4])
            vol = _qvol(c)
            rng = h - lo
            b   = (cl - lo) / rng if rng > 0 else 0.5
            buy += vol * b; sell += vol * (1-b)
        except Exception:
            continue
    return buy, sell

def calc_ema(closes, period):
    if len(closes) < period: return closes[-1] if closes else 0.0
    k, ema = 2/(period+1), closes[0]
    for p in closes[1:]:
        ema = p * k + ema * (1-k)
    return ema

def ema_alignment(candles):
    """Returns (ema5, ema10, ema20, bullish_bool)"""
    closes = [float(c[4]) for c in candles]
    e5  = calc_ema(closes, 5)
    e10 = calc_ema(closes, 10)
    e20 = calc_ema(closes, 20)
    return e5, e10, e20, (e5 > e10 > e20)

def is_late(price, h24, l24):
    rng = h24 - l24
    if rng <= 0: return False
    return (price - l24) / rng > LATE_ENTRY_PCT

# ══════════════════════════════════════════════════════
#  TELEGRAM
# ══════════════════════════════════════════════════════

_TG = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}"

def send(text):
    if not TELEGRAM_TOKEN:
        print(text); return
    for cid in filter(None, [CHAT_ID, GROUP_ID]):
        try:
            S.post(f"{_TG}/sendMessage",
                   json={"chat_id": cid, "text": text, "parse_mode": "Markdown"},
                   timeout=10)
        except Exception as e:
            log.error("Telegram: %s", e)

def _fv(v):
    if v >= 1e6:  return f"{v/1e6:.1f}M$"
    if v >= 1e3:  return f"{v/1e3:.1f}K$"
    return f"{v:.0f}$"

def _fp(p):
    if p >= 1000:  return f"{p:.2f}"
    if p >= 1:     return f"{p:.4f}"
    if p >= 0.001: return f"{p:.6f}"
    return f"{p:.8f}"

def _ts():
    now = datetime.now(timezone.utc)
    return now.strftime("%d %b %Y %H:%M")

# ══════════════════════════════════════════════════════
#  SIGNAL MESSAGE  (Wolf Flow style)
# ══════════════════════════════════════════════════════

def build_signal(sym, price, change, buy_v, sell_v,
                 spike, move_1h, exchange, ema_bull):
    global signal_count
    signal_count += 1

    base    = sym[:-4]
    net     = buy_v - sell_v
    ratio   = buy_v / sell_v if sell_v > 0 else 99.0
    ex_icon = "🔶" if exchange == "MEXC" else "🔷"

    # Volume label
    if spike >= 15: vol_lbl = "💥 Explosive"
    elif spike >= 8: vol_lbl = "🔥 Very High"
    elif spike >= 5: vol_lbl = "⚡ High"
    else:            vol_lbl = "📊 Medium"

    # Interest (proxy from price position in 24h range via change)
    if change >= 5:   interest = "Bullish 🟢"
    elif change <= 0: interest = "Bearish 🔴"
    else:             interest = "Neutral ⚪"

    # Funding proxy from EMA + flow
    if ema_bull and ratio >= 1.5:  funding = "Bullish 🟢"
    elif ratio < 1.0:              funding = "Bearish 🔴"
    else:                          funding = "Neutral ⚪"

    # Longs vs Shorts
    bias = "📈 Longs" if ratio >= 1.3 else "📉 Shorts"

    return (
        f"🐺 *Wolf Flow*  🔔 Signal #{signal_count}\n"
        f"{'━'*22}\n"
        f"*#{base}USDT*  {ex_icon} _{exchange}_\n"
        f"💰 Price: `${_fp(price)}`\n"
        f"📈 1h Move: `+{move_1h:.2f}%`\n"
        f"\n"
        f"Volume: {vol_lbl}\n"
        f"Interest: {interest}\n"
        f"1h Flow:\n"
        f"  ▶️ In:  `{_fv(buy_v)}`\n"
        f"  ◀️ Out: `{_fv(sell_v)}`\n"
        f"  ⚡ Net: `+{_fv(net)}`\n"
        f"Funding: {funding}\n"
        f"{bias}\n"
        f"\n"
        f"🕐 {_ts()}"
    )

# ══════════════════════════════════════════════════════
#  MILESTONE / WIN  (Wolf Flow style)
# ══════════════════════════════════════════════════════

def check_milestones(all_t):
    now, expired = time.time(), []
    for sym, info in tracking.items():
        if now - info["t0"] > TRACK_HOURS * 3600:
            expired.append(sym); continue
        t = all_t.get(sym)
        if not t: continue
        gain = (t["price"] - info["entry"]) / info["entry"] * 100.0
        if gain > info.get("max", 0.0):
            info["max"]  = gain
            info["peak_time"] = int(now - info["t0"])
        for ms in MILESTONES:
            if ms not in info["hit"] and gain >= ms:
                info["hit"].add(ms)
                _fire_ms(sym, ms, gain, t["price"], info["entry"],
                         int(now - info["t0"]), info["exchange"])
    for s in expired:
        del tracking[s]

def _tstr(elapsed):
    elapsed = max(elapsed, 0)
    if elapsed >= 3600: return f"{elapsed//3600}h {(elapsed%3600)//60}m"
    if elapsed >= 60:   return f"{elapsed//60}m {elapsed%60}s"
    return f"{elapsed}s"

def _fire_ms(sym, ms, gain, price_now, entry, elapsed, exchange):
    base    = sym[:-4]
    ex_icon = "🔶" if exchange == "MEXC" else "🔷"

    if ms == 2:   # first milestone = WIN confirmed
        icon = "✅"
        title = f"*{base}USDT*  WIN confirmed  +{ms}% reached"
    elif ms >= 50: icon, title = "🚀", f"*{base}USDT*  +{ms}% milestone reached"
    elif ms >= 25: icon, title = "🔥", f"*{base}USDT*  +{ms}% milestone reached"
    elif ms >= 10: icon, title = "📈", f"*{base}USDT*  +{ms}% milestone reached"
    else:          icon, title = "📈", f"*{base}USDT*  +{ms}% milestone reached"

    send(
        f"{icon} {title}\n"
        f"📊 Max gain:   +{gain:.2f}%\n"
        f"💰 Price now:  ${_fp(price_now)}\n"
        f"🏁 Entry:      ${_fp(entry)}\n"
        f"⏱ Achieved in: {_tstr(elapsed)}\n"
        f"{ex_icon} {exchange}"
    )
    log.info("MS  %-14s +%d%%  max=+%.2f%%  in %s  [%s]",
             sym, ms, gain, _tstr(elapsed), exchange)

# ══════════════════════════════════════════════════════
#  DAILY REPORT  (Wolf Flow style, 23:00 UTC)
# ══════════════════════════════════════════════════════

def maybe_send_report():
    global last_report_day
    now = datetime.now(timezone.utc)
    if now.hour != REPORT_HOUR: return
    if now.day == last_report_day: return
    last_report_day = now.day
    _send_report(now)

def _send_report(now):
    total   = len(tracking)
    if total == 0: return

    success  = [info for info in tracking.values() if info.get("max", 0) >= 2.0]
    miss     = [info for info in tracking.values() if info.get("max", 0) < 2.0]
    avg_peak = sum(i.get("max",0) for i in tracking.values()) / total if total else 0

    lines = [
        f"📊 *Daily Symbol Report*",
        f"{now.strftime('%d %b %Y')} UTC",
        "━" * 25,
        f"🔔 Active  ({total} symbols)",
        f"   ✅ {len(success)} success  ❌ {len(miss)} miss   avg peak +{avg_peak:.2f}%",
    ]

    # Top performers
    sorted_t = sorted(tracking.items(), key=lambda x: -x[1].get("max",0))
    for sym, info in sorted_t[:15]:
        mx  = info.get("max", 0)
        ep  = _fp(info["entry"])
        pt  = _tstr(info.get("peak_time", 0))
        lines.append(f"  🏆 {sym}  entry ${ep}  max +{mx:.2f}%  ⏱ {pt}")

    lines.append("━" * 25)
    lines.append("Report sent daily at 23:00 UTC")
    send("\n".join(lines))
    log.info("Daily report sent: total=%d success=%d miss=%d", total, len(success), len(miss))

# ══════════════════════════════════════════════════════
#  CORE CHECK
# ══════════════════════════════════════════════════════

def _check(sym, ticker, interval, spike_min, move_min):
    now      = time.time()
    price    = ticker["price"]
    vol      = ticker["vol"]
    change   = ticker["change"]
    exchange = ticker["exchange"]
    base_url = ticker["base_url"]

    min_vol = MIN_VOL_MEXC if exchange == "MEXC" else MIN_VOL_BINANCE
    if vol < min_vol: return
    if change > MAX_PUMP_24H: return
    if is_late(price, ticker["high24"], ticker["low24"]): return
    if now - alerted.get(sym, 0) < COOLDOWN: return

    candles = fetch_klines(sym, base_url, interval=interval, limit=25)
    if len(candles) < 10: return

    spike, move = vol_spike_and_move(candles)
    if spike < spike_min or move < move_min: return

    buy_v, sell_v = calc_flow(candles)
    if sell_v <= 0 or (buy_v/sell_v) < FLOW_RATIO: return

    _, _, _, ema_bull = ema_alignment(candles)

    # Record signal
    alerted[sym] = now
    tracking[sym] = {
        "entry":     price,
        "t0":        now,
        "hit":       set(),
        "max":       0.0,
        "peak_time": 0,
        "exchange":  exchange,
    }
    save_state()

    msg = build_signal(sym, price, change, buy_v, sell_v,
                       spike, move, exchange, ema_bull)
    send(msg)
    log.info("SIGNAL  %-14s spike=%.1fx  move=+%.1f%%  flow=%.1fx  [%s %s]",
             sym, spike, move, buy_v/max(sell_v,1), exchange, interval)

# ══════════════════════════════════════════════════════
#  FAST SCAN — 30s, 5m klines
# ══════════════════════════════════════════════════════

def fast_scan(all_t):
    global prev_prices
    movers = []
    for sym, t in all_t.items():
        prev = prev_prices.get(sym, 0)
        if prev > 0:
            delta = (t["price"] - prev) / prev * 100.0
            if delta >= FAST_TICKER_MOVE:
                movers.append((sym, delta, t))
    prev_prices = {sym: t["price"] for sym, t in all_t.items()}
    if not movers: return
    movers.sort(key=lambda x: -x[1])
    for sym, _, ticker in movers[:30]:
        _check(sym, ticker, "5m", FAST_VOL_SPIKE, FAST_PRICE_MOVE)
        time.sleep(0.05)

# ══════════════════════════════════════════════════════
#  SLOW SCAN — 5min, 1h klines
# ══════════════════════════════════════════════════════

def slow_scan(all_t):
    candidates = []
    for sym, t in all_t.items():
        min_vol = MIN_VOL_MEXC if t["exchange"] == "MEXC" else MIN_VOL_BINANCE
        if t["vol"] < min_vol: continue
        if t["change"] > MAX_PUMP_24H: continue
        candidates.append((sym, t))
    candidates.sort(key=lambda x: (-int(x[1]["exchange"]=="Binance"), -x[1]["vol"]))
    candidates = candidates[:300]
    log.info("slow_scan: %d/%d candidates", len(candidates), len(all_t))
    for sym, ticker in candidates:
        _check(sym, ticker, "1h", SLOW_VOL_SPIKE, SLOW_PRICE_MOVE)
        time.sleep(0.08)

# ══════════════════════════════════════════════════════
#  MAIN
# ══════════════════════════════════════════════════════

def main():
    global last_fast, last_slow
    log.info("🐺 Wolf Flow Liquidity Scanner v3.0 — starting")
    load_state()

    send(
        "🐺 *Wolf Flow Liquidity Scanner v3.0*\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━\n"
        "✅ Bot started\n"
        "📡 Exchanges: *Binance* 🔷 + *MEXC* 🔶\n"
        f"⚡ Fast scan (5m):  every {FAST_SCAN_S}s\n"
        f"📊 Slow scan (1h):  every {SLOW_SCAN_S//60}min\n"
        "📈 EMA5 > EMA10 > EMA20 confirmation\n"
        "🎯 Pattern: Volume spike + Flow + EMA\n"
        f"🔕 Cooldown: {COOLDOWN//3600}h per coin"
    )

    while True:
        try:
            now = time.time()
            if now - last_fast < FAST_SCAN_S:
                time.sleep(1); continue
            last_fast = now

            b = fetch_binance()
            m = fetch_mexc()
            all_t = {**m, **b}

            log.info("Tickers: Binance=%d  MEXC=%d  Total=%d  Tracking=%d",
                     len(b), len(m), len(all_t), len(tracking))

            check_milestones(all_t)
            fast_scan(all_t)
            maybe_send_report()

            if now - last_slow >= SLOW_SCAN_S:
                last_slow = now
                slow_scan(all_t)

        except KeyboardInterrupt:
            log.info("Stopped."); break
        except Exception as e:
            log.error("Loop error: %s", e, exc_info=True)
            time.sleep(5)

if __name__ == "__main__":
    main()
