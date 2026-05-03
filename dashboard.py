"""
MAFIO Dashboard — Live signal tracker + midnight Telegram report
Run: python3 dashboard.py
Access: http://<vps-ip>:8080
"""

import json
import os
import time
import threading
import time
from datetime import datetime, date

import functools
import requests
from flask import Flask, jsonify, render_template_string, request, Response

DATA_FILE       = os.path.join(os.path.dirname(__file__), "signal_history.json")
TELEGRAM_TOKEN  = os.getenv("TELEGRAM_TOKEN", "")
CHAT_ID         = os.getenv("CHAT_ID", "")
GROUP_ID        = os.getenv("GROUP_ID", "")

BINANCE_API = "https://api.binance.com/api/v3/ticker/price"
MEXC_API    = "https://api.mexc.com/api/v3/ticker/price"

WIN_OUTCOMES  = {"success", "partial"}
LOSS_OUTCOMES = {"stoploss", "reversal", "timeout"}

# ── Dashboard password (change this!) ────────────────────────────────────────
DASHBOARD_PASS = os.getenv("DASHBOARD_PASS", "mafio2026")

def _auth_required(f):
    @functools.wraps(f)
    def decorated(*args, **kwargs):
        auth = request.authorization
        if not auth or auth.password != DASHBOARD_PASS:
            return Response(
                "Access denied — password required.",
                401,
                {"WWW-Authenticate": 'Basic realm="MAFIO Dashboard"'},
            )
        return f(*args, **kwargs)
    return decorated

app = Flask(__name__)

# ── Price cache — refreshed every 60s via bulk fetch ─────────────────────────
_price_cache: dict = {}
_cache_ts: float   = 0.0
_CACHE_TTL          = 60  # seconds


def _refresh_prices():
    global _price_cache, _cache_ts
    prices = {}
    try:
        r = requests.get("https://api.binance.com/api/v3/ticker/price", timeout=10)
        for t in r.json():
            prices[t["symbol"]] = float(t["price"])
    except Exception:
        pass
    try:
        r = requests.get("https://api.mexc.com/api/v3/ticker/price", timeout=10)
        for t in r.json():
            prices[t["symbol"]] = float(t["price"])
    except Exception:
        pass
    if prices:
        _price_cache = prices
        _cache_ts    = time.time()


def get_price(sym: str, exchange: str = "") -> float | None:
    if time.time() - _cache_ts > _CACHE_TTL:
        _refresh_prices()
    return _price_cache.get(sym)


# ── Data helpers ──────────────────────────────────────────────────────────────

def load_signals():
    with open(DATA_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


# ── API routes ────────────────────────────────────────────────────────────────

def _age_hours(s):
    ts = s.get("timestamp", 0)
    if ts:
        return (time.time() - ts) / 3600
    return 999


@app.route("/api/active")
@_auth_required
def api_active():
    signals = load_signals()
    # Active = outcome is active AND signal is less than 24h old
    active = [s for s in signals
              if s.get("outcome") == "active" and _age_hours(s) < 24]
    active.sort(key=lambda x: x.get("timestamp", 0), reverse=True)
    # Keep only the latest entry per symbol+exchange
    seen, deduped = set(), []
    for s in active:
        key = (s.get("sym"), s.get("exchange"))
        if key not in seen:
            seen.add(key)
            deduped.append(s)

    result = []
    for s in deduped:
        sym      = s.get("sym", "")
        exchange = s.get("exchange", "")
        entry    = s.get("price_entry")
        current  = get_price(sym, exchange)
        chg      = round((current - entry) / entry * 100, 2) if (entry and current) else None
        result.append({
            "sym": sym, "exchange": exchange, "entry": entry,
            "current": current, "change": chg,
            "score": s.get("score"), "scanner": s.get("scanner"),
            "date": s.get("date", ""),
        })
    return jsonify(result)


@app.route("/api/all")
@_auth_required
def api_all():
    signals = load_signals()
    result  = []

    for s in signals[:200]:
        sym      = s.get("sym", "")
        exchange = s.get("exchange", "")
        entry    = s.get("price_entry")
        outcome  = s.get("outcome", "active")

        current  = get_price(sym)
        max_gain = s.get("max_gain_pct")
        if entry and current and max_gain is None:
            max_gain = round((current - entry) / entry * 100, 2)

        peak_price = None
        if entry and max_gain is not None:
            peak_price = round(entry * (1 + max_gain / 100), 8)

        result.append({
            "sym": sym, "exchange": exchange, "entry": entry,
            "peak_price": peak_price, "max_gain": max_gain,
            "current": current,
            "score": s.get("score"), "scanner": s.get("scanner"),
            "outcome": outcome, "date": s.get("date", ""),
        })

    # Sort AFTER computing live max_gain — best performers first
    result.sort(key=lambda x: x.get("max_gain") if x.get("max_gain") is not None else -9999,
                reverse=True)
    return jsonify(result)


@app.route("/api/today")
@_auth_required
def api_today():
    signals   = load_signals()
    today_str = date.today().isoformat()
    today     = [s for s in signals if (s.get("date") or "").startswith(today_str)]
    today.sort(key=lambda x: x.get("timestamp", 0), reverse=True)

    result = []
    for s in today:
        outcome  = s.get("outcome", "active")
        sym      = s.get("sym", "")
        exchange = s.get("exchange", "")
        entry    = s.get("price_entry")

        current = get_price(sym, exchange) if outcome == "active" else s.get("price_exit")
        chg = None
        if entry and current:
            chg = round((current - entry) / entry * 100, 2)
        elif s.get("max_gain_pct") is not None:
            chg = s["max_gain_pct"]

        result.append({
            "sym":      sym,
            "exchange": exchange,
            "entry":    entry,
            "current":  current,
            "change":   chg,
            "score":    s.get("score"),
            "scanner":  s.get("scanner"),
            "outcome":  outcome,
            "date":     s.get("date", ""),
        })
    return jsonify(result)


@app.route("/api/stats")
@_auth_required
def api_stats():
    signals   = load_signals()
    confirmed = [s for s in signals if s.get("outcome") in WIN_OUTCOMES | LOSS_OUTCOMES]
    wins      = [s for s in confirmed if s.get("outcome") in WIN_OUTCOMES]
    losses    = [s for s in confirmed if s.get("outcome") in LOSS_OUTCOMES]
    active    = [s for s in signals if s.get("outcome") == "active"]

    today_str = date.today().isoformat()
    today     = [s for s in signals if (s.get("date") or "").startswith(today_str)]

    total    = len(confirmed)
    win_rate = round(len(wins) / total * 100, 1) if total else 0

    gains = [s["max_gain_pct"] for s in wins if s.get("max_gain_pct")]
    avg_gain = round(sum(gains) / len(gains), 1) if gains else 0

    return jsonify({
        "total":       len(signals),
        "confirmed":   total,
        "wins":        len(wins),
        "losses":      len(losses),
        "win_rate":    win_rate,
        "avg_gain":    avg_gain,
        "active":      len(active),
        "today":       len(today),
    })


@app.route("/")
@_auth_required
def index():
    return render_template_string(HTML)


# ── Midnight Telegram report ──────────────────────────────────────────────────

def _send_telegram(text: str):
    dest = GROUP_ID or CHAT_ID
    if not TELEGRAM_TOKEN or not dest:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
            json={"chat_id": dest, "text": text, "parse_mode": "Markdown"},
            timeout=10,
        )
    except Exception:
        pass


def _midnight_report():
    from datetime import timedelta
    signals      = load_signals()
    # Report on YESTERDAY's signals — midnight fires at start of new day
    yesterday    = (date.today() - timedelta(days=1)).isoformat()
    day_signals  = [s for s in signals if (s.get("date") or "").startswith(yesterday)]

    wins    = [s for s in day_signals if s.get("outcome") in WIN_OUTCOMES]
    losses  = [s for s in day_signals if s.get("outcome") in LOSS_OUTCOMES]
    active  = [s for s in day_signals if s.get("outcome") == "active"]
    total   = len(wins) + len(losses)
    wr      = round(len(wins) / total * 100, 1) if total else 0

    best = max(day_signals, key=lambda x: x.get("max_gain_pct") or 0, default=None)
    worst = min(
        [s for s in day_signals if s.get("max_gain_pct") is not None],
        key=lambda x: x["max_gain_pct"],
        default=None,
    )

    lines = [
        f"📊 *MAFIO Daily Report — {yesterday}*",
        "━━━━━━━━━━━━━━━━━━━━",
        f"📡 Signals : *{len(day_signals)}*",
        f"✅ Wins    : *{len(wins)}*",
        f"❌ Losses  : *{len(losses)}*",
        f"🟡 Active  : *{len(active)}*",
        f"📈 Win Rate: *{wr}%*",
        "━━━━━━━━━━━━━━━━━━━━",
    ]
    if best and best.get("max_gain_pct"):
        lines.append(f"🏆 Best  : *{best['sym'].replace('USDT','')}* +{best['max_gain_pct']}%")
    if worst and worst.get("max_gain_pct") is not None:
        lines.append(f"💀 Worst : *{worst['sym'].replace('USDT','')}* {worst['max_gain_pct']}%")
    lines.append("━━━━━━━━━━━━━━━━━━━━")

    _send_telegram("\n".join(lines))


def _scheduler():
    sent_today = None
    while True:
        now = datetime.now()
        if now.hour == 0 and now.minute == 0 and now.date() != sent_today:
            sent_today = now.date()
            _midnight_report()
        time.sleep(30)


# ── HTML ──────────────────────────────────────────────────────────────────────

HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>MAFIO Dashboard</title>
<style>
*{box-sizing:border-box;margin:0;padding:0}
body{background:#0d1117;color:#e6edf3;font-family:'Courier New',monospace;font-size:14px}
header{background:#161b22;padding:14px 24px;border-bottom:1px solid #30363d;display:flex;align-items:center;justify-content:space-between}
header h1{font-size:18px;color:#f0883e}
#last-update{font-size:11px;color:#8b949e}
.stats{display:flex;gap:12px;padding:16px 24px;flex-wrap:wrap}
.card{background:#161b22;border:1px solid #30363d;border-radius:8px;padding:12px 18px;min-width:110px}
.card .lbl{font-size:11px;color:#8b949e;margin-bottom:4px}
.card .val{font-size:24px;font-weight:bold}
.green{color:#3fb950}.red{color:#f85149}.yellow{color:#d29922}.gray{color:#8b949e}
.tabs{display:flex;gap:0;padding:0 24px;border-bottom:1px solid #30363d;margin-top:8px}
.tab{padding:10px 20px;cursor:pointer;border-bottom:2px solid transparent;color:#8b949e;font-size:13px}
.tab.active{color:#f0883e;border-bottom-color:#f0883e}
.section{padding:16px 24px;display:none}
.section.active{display:block}
table{width:100%;border-collapse:collapse}
th{background:#161b22;padding:9px 14px;text-align:left;font-size:11px;color:#8b949e;border-bottom:1px solid #30363d;white-space:nowrap}
td{padding:9px 14px;border-bottom:1px solid #21262d;vertical-align:middle}
tr:hover td{background:#161b22}
.badge{padding:2px 7px;border-radius:4px;font-size:11px;font-weight:bold}
.b-binance{background:#f0b90b22;color:#f0b90b}
.b-mexc{background:#00b4d822;color:#00b4d8}
.b-active{background:#d2992222;color:#d29922}
.b-success{background:#3fb95022;color:#3fb950}
.b-partial{background:#3fb95022;color:#3fb950}
.b-stoploss{background:#f8514922;color:#f85149}
.b-reversal{background:#f8514922;color:#f85149}
.b-timeout{background:#8b949e22;color:#8b949e}
.empty{text-align:center;color:#8b949e;padding:40px;font-size:13px}
</style>
</head>
<body>
<header>
  <h1>💀 MAFIO SNIPER — Dashboard</h1>
  <span id="last-update">Loading…</span>
</header>

<div class="stats" id="stats-bar"></div>

<div class="tabs">
  <div class="tab active" onclick="showTab('active')">🟢 Active</div>
  <div class="tab" onclick="showTab('today')">📅 Today</div>
  <div class="tab" onclick="showTab('all')">📁 All Signals</div>
</div>

<div id="sec-active" class="section active">
  <table><thead><tr>
    <th>Symbol</th><th>Exchange</th><th>Entry</th><th>Current</th>
    <th>Change</th><th>Score</th><th>Scanner</th><th>Date</th>
  </tr></thead><tbody id="tbl-active"></tbody></table>
</div>

<div id="sec-today" class="section">
  <table><thead><tr>
    <th>Symbol</th><th>Exchange</th><th>Entry</th><th>Price</th>
    <th>Change</th><th>Score</th><th>Scanner</th><th>Status</th>
  </tr></thead><tbody id="tbl-today"></tbody></table>
</div>

<div id="sec-all" class="section">
  <table><thead><tr>
    <th>Symbol</th><th>Exchange</th><th>Entry</th><th>Peak Price</th>
    <th>Max Gain %</th><th>Current</th><th>Score</th><th>Status</th><th>Date</th>
  </tr></thead><tbody id="tbl-all"></tbody></table>
</div>

<script>
const TABS = ['active','today','all'];
function showTab(name){
  document.querySelectorAll('.tab').forEach((t,i)=>t.classList.toggle('active',TABS[i]===name));
  document.querySelectorAll('.section').forEach(s=>s.classList.remove('active'));
  document.getElementById('sec-'+name).classList.add('active');
}

function fmtPrice(n){
  if(n===null||n===undefined)return'—';
  if(n<0.000001)return n.toExponential(4);
  if(n<0.0001)return n.toFixed(8);
  if(n<1)return n.toPrecision(4);
  return n.toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:4});
}

function fmtChg(c){
  if(c===null||c===undefined)return'<span class="gray">—</span>';
  const cls=c>=0?'green':'red';
  const sign=c>=0?'+':'';
  return`<span class="${cls}"><strong>${sign}${c}%</strong></span>`;
}

function fmtDate(d){
  if(!d)return'—';
  return d.substring(0,16).replace('T',' ');
}

async function loadStats(){
  const d=await(await fetch('/api/stats')).json();
  const wr_cls=d.win_rate>=65?'green':d.win_rate>=50?'yellow':'red';
  document.getElementById('stats-bar').innerHTML=`
    <div class="card"><div class="lbl">Total</div><div class="val">${d.total}</div></div>
    <div class="card"><div class="lbl">Win Rate</div><div class="val ${wr_cls}">${d.win_rate}%</div></div>
    <div class="card"><div class="lbl">Wins</div><div class="val green">${d.wins}</div></div>
    <div class="card"><div class="lbl">Losses</div><div class="val red">${d.losses}</div></div>
    <div class="card"><div class="lbl">Avg Gain</div><div class="val green">+${d.avg_gain}%</div></div>
    <div class="card"><div class="lbl">Active</div><div class="val yellow">${d.active}</div></div>
    <div class="card"><div class="lbl">Today</div><div class="val">${d.today}</div></div>
  `;
}

async function loadActive(){
  const rows=await(await fetch('/api/active')).json();
  const tb=document.getElementById('tbl-active');
  if(!rows.length){tb.innerHTML='<tr><td colspan="8" class="empty">No active signals</td></tr>';return;}
  tb.innerHTML=rows.map(s=>{
    const xbadge=s.exchange==='Binance'?'b-binance':'b-mexc';
    return`<tr>
      <td><strong>${s.sym.replace('USDT','')}</strong></td>
      <td><span class="badge ${xbadge}">${s.exchange}</span></td>
      <td>${fmtPrice(s.entry)}</td>
      <td>${fmtPrice(s.current)}</td>
      <td>${fmtChg(s.change)}</td>
      <td>${s.score||'—'}</td>
      <td>${s.scanner||'—'}</td>
      <td>${fmtDate(s.date)}</td>
    </tr>`;
  }).join('');
}

async function loadToday(){
  const rows=await(await fetch('/api/today')).json();
  const tb=document.getElementById('tbl-today');
  if(!rows.length){tb.innerHTML='<tr><td colspan="8" class="empty">No signals today</td></tr>';return;}
  tb.innerHTML=rows.map(s=>{
    const xbadge=s.exchange==='Binance'?'b-binance':'b-mexc';
    const out=s.outcome||'active';
    return`<tr>
      <td><strong>${s.sym.replace('USDT','')}</strong></td>
      <td><span class="badge ${xbadge}">${s.exchange}</span></td>
      <td>${fmtPrice(s.entry)}</td>
      <td>${fmtPrice(s.current)}</td>
      <td>${fmtChg(s.change)}</td>
      <td>${s.score||'—'}</td>
      <td>${s.scanner||'—'}</td>
      <td><span class="badge b-${out}">${out}</span></td>
    </tr>`;
  }).join('');
}

async function loadAll(){
  const rows=await(await fetch('/api/all')).json();
  const tb=document.getElementById('tbl-all');
  if(!rows.length){tb.innerHTML='<tr><td colspan="9" class="empty">No signals</td></tr>';return;}
  tb.innerHTML=rows.map(s=>{
    const xbadge=s.exchange==='Binance'?'b-binance':'b-mexc';
    const out=s.outcome||'active';
    const mg=s.max_gain;
    const mgStr=mg===null||mg===undefined?'—':(mg>=0?`<span class="green"><strong>+${mg}%</strong></span>`:`<span class="red"><strong>${mg}%</strong></span>`);
    return`<tr>
      <td><strong>${s.sym.replace('USDT','')}</strong></td>
      <td><span class="badge ${xbadge}">${s.exchange}</span></td>
      <td>${fmtPrice(s.entry)}</td>
      <td><span class="yellow">${fmtPrice(s.peak_price)}</span></td>
      <td>${mgStr}</td>
      <td>${fmtPrice(s.current)}</td>
      <td>${s.score||'—'}</td>
      <td><span class="badge b-${out}">${out}</span></td>
      <td>${fmtDate(s.date)}</td>
    </tr>`;
  }).join('');
}

async function refresh(){
  await Promise.all([loadStats(),loadActive(),loadToday(),loadAll()]);
  document.getElementById('last-update').textContent=
    'Updated: '+new Date().toLocaleTimeString()+' · auto 30s';
}

refresh();
setInterval(refresh,30000);
</script>
</body>
</html>"""


# ── Entry point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    t = threading.Thread(target=_scheduler, daemon=True)
    t.start()
    print("🚀 Dashboard running at http://0.0.0.0:8080")
    app.run(host="127.0.0.1", port=8080, debug=False)
