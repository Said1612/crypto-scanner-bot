"""
MAFIO AI Agent — Per-Exchange Signal Quality Classifier
Two separate models: Binance and MEXC — eliminates exchange-penalty bias.
"""

import json
import math
import os
import warnings
warnings.filterwarnings("ignore")

import numpy as np
from sklearn.ensemble import GradientBoostingClassifier
from sklearn.model_selection import cross_val_score
from sklearn.neighbors import NearestNeighbors

DATA_FILE = os.path.join(os.path.dirname(__file__), "signal_history.json")

# ── Encoding maps ─────────────────────────────────────────────────────────────
SCANNER_MAP = {
    "scalp": 0, "momentum": 1, "moonshot": 2, "quiet_accum": 3,
    "supertrend": 4, "volume_explosion": 5, "low_conviction": 6, "main": 7,
}
FUNDING_MAP = {"neutral": 0, "long": 1, "short": 2, "covering": 0}
TIER_MAP    = {"Small": 0, "Mid": 1, "Large": 2}

WIN_OUTCOMES  = {"success", "partial"}
LOSS_OUTCOMES = {"stoploss", "reversal", "timeout"}
SKIP_OUTCOMES = {"active", "unknown", "historical", None}


def _encode(val, mapping, default=0):
    if val is None:
        return default
    return mapping.get(val, mapping.get(str(val).strip().lower(), default))


def _safe(val, default=0.0):
    try:
        return float(val) if val is not None else default
    except (TypeError, ValueError):
        return default


# ── Features (no exchange_enc — handled by separate models) ───────────────────
FEATURE_COLS = [
    "ob_spot", "ratio", "score", "pos24", "spike",
    "net_usd_log", "move_pct", "scanner_enc", "funding_enc", "tier_enc",
]


def extract_features(rec: dict) -> list:
    net_usd = _safe(rec.get("net_usd"), 0.0)
    net_log = math.log1p(abs(net_usd)) * (1 if net_usd >= 0 else -1)
    return [
        _safe(rec.get("ob_spot"),   0.75),
        _safe(rec.get("ratio"),     3.0),
        _safe(rec.get("score"),     7.0),
        _safe(rec.get("pos24"),     30.0),
        _safe(rec.get("spike"),     2.0),
        net_log,
        _safe(rec.get("move_pct"), 1.0),
        _encode(rec.get("scanner"), SCANNER_MAP),
        _encode(rec.get("funding"), FUNDING_MAP),
        _encode(rec.get("tier"),    TIER_MAP),
    ]


# ── Per-exchange sub-model ────────────────────────────────────────────────────
class _ExModel:
    def __init__(self, name: str, records: list):
        self.name    = name
        self.records = records
        self.model   = None
        self.nb      = None
        self.cv_acc  = 0.0
        self.trained = False

        X = [extract_features(r) for r in records]
        y = [1 if r["outcome"] in WIN_OUTCOMES else 0 for r in records]

        if len(X) < 6:
            return

        X_arr = np.array(X)
        y_arr = np.array(y)

        # Need at least 2 classes to train classifier
        if len(set(y)) < 2:
            return

        self.model = GradientBoostingClassifier(
            n_estimators=200, max_depth=4,
            learning_rate=0.05, random_state=42,
        )
        self.model.fit(X_arr, y_arr)

        n_splits = min(5, len(X))
        cv = cross_val_score(self.model, X_arr, y_arr,
                             cv=n_splits, scoring="accuracy")
        self.cv_acc = cv.mean()

        self.nb = NearestNeighbors(
            n_neighbors=min(5, len(X)), metric="euclidean"
        )
        self.nb.fit(X_arr)
        self._X = X_arr
        self.trained = True

        wins = int(y_arr.sum())
        print(f"  [{name}] Signals: {len(X)} | Wins: {wins} | "
              f"Losses: {len(X)-wins} | CV: {self.cv_acc:.0%}")

    def predict(self, feats: list) -> tuple:
        X = np.array([feats])
        prob = float(self.model.predict_proba(X)[0][1])
        dists, idxs = self.nb.kneighbors(X)
        similar = []
        for dist, idx in zip(dists[0], idxs[0]):
            r = self.records[idx]
            similar.append({
                "sym":      r["sym"],
                "outcome":  r["outcome"],
                "gain":     r.get("max_gain_pct"),
                "score":    r.get("score"),
                "scanner":  r.get("scanner"),
                "distance": round(float(dist), 2),
            })
        return prob, similar


# ── Main agent ────────────────────────────────────────────────────────────────
class MafioAgent:

    def __init__(self):
        self._models: dict[str, _ExModel] = {}
        self._fallback: _ExModel | None   = None
        self.trained = False
        self._load_and_train()

    def _load_and_train(self):
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            all_signals = json.load(f)

        confirmed = [
            s for s in all_signals
            if s.get("outcome") in WIN_OUTCOMES | LOSS_OUTCOMES
        ]

        if len(confirmed) < 10:
            print("⚠️  Not enough confirmed signals for training (< 10)")
            return

        # Group by exchange
        by_exchange: dict[str, list] = {}
        for s in confirmed:
            ex = s.get("exchange", "Unknown")
            by_exchange.setdefault(ex, []).append(s)

        print("✅ Model ready — per-exchange training:")
        for ex, recs in by_exchange.items():
            m = _ExModel(ex, recs)
            if m.trained:
                self._models[ex] = m

        # Fallback: all exchanges combined
        self._fallback = _ExModel("All", confirmed)
        self.trained   = True

    # ── Predict ───────────────────────────────────────────────────────────────
    def predict(self, signal: dict) -> dict:
        if not self.trained:
            return {"error": "Model not trained yet"}

        exchange = signal.get("exchange", "")
        model    = self._models.get(exchange) or self._fallback

        if not model or not model.trained:
            return {"error": f"No model for exchange: {exchange}"}

        feats         = extract_features(signal)
        prob, similar = model.predict(feats)
        warnings_list = _rule_warnings(signal)

        if prob >= 0.72:
            verdict, emoji = "✅ Promising Entry", "🟢"
        elif prob >= 0.55:
            verdict, emoji = "🟡 Cautious Entry", "🟡"
        else:
            verdict, emoji = "❌ Avoid",           "🔴"

        return {
            "prob":     round(prob * 100, 1),
            "verdict":  verdict,
            "emoji":    emoji,
            "similar":  similar,
            "warnings": warnings_list,
            "cv_acc":   round(model.cv_acc * 100, 1),
            "model":    model.name,
        }

    # ── Pretty print ──────────────────────────────────────────────────────────
    def evaluate(self, signal: dict) -> str:
        r = self.predict(signal)
        if "error" in r:
            return r["error"]

        sym   = signal.get("sym", "???")
        lines = [
            "━━━━━━━━━━━━━━━━━━━━",
            f"🤖 MAFIO AI [{r['model']}] — {sym}",
            "━━━━━━━━━━━━━━━━━━━━",
            f"{r['emoji']} Success Probability : {r['prob']}%",
            f"🎯 Recommendation     : {r['verdict']}",
            f"📐 Model Accuracy     : {r['cv_acc']}% ({r['model']} model)",
            "━━━━━━━━━━━━━━━━━━━━",
        ]

        if r["warnings"]:
            lines.append("⚠️  Warnings:")
            for w in r["warnings"]:
                lines.append(f"   • {w}")
            lines.append("━━━━━━━━━━━━━━━━━━━━")

        lines.append("🔍 Similar past signals:")
        for s in r["similar"][:3]:
            gain_str = f"+{s['gain']}%" if s["gain"] else "N/A"
            icon     = "✅" if s["outcome"] in WIN_OUTCOMES else "❌"
            lines.append(
                f"   {icon} {s['sym']} | {s['outcome']} | {gain_str} | score {s['score']}"
            )

        lines.append("━━━━━━━━━━━━━━━━━━━━")
        return "\n".join(lines)


# ── Rule-based warning flags ──────────────────────────────────────────────────
def _rule_warnings(s: dict) -> list:
    warns    = []
    exchange = s.get("exchange", "")
    ob       = _safe(s.get("ob_spot"), 0)
    ratio    = _safe(s.get("ratio"),   0)
    chg      = _safe(s.get("move_pct"), 0)
    pos24    = _safe(s.get("pos24"),   0)
    score    = _safe(s.get("score"),   0)

    if exchange == "MEXC" and ob >= 0.88 and ratio >= 10:
        warns.append("MEXC + high ob + large ratio → fake wall risk")
    if ob < 0.45 and ratio >= 5:
        warns.append(f"Sellers dominate OB ({ob:.0%}) despite high ratio → institutional dumping")
    if pos24 >= 60:
        warns.append(f"Position {pos24:.0f}% from bottom → late entry")
    if exchange == "MEXC" and ratio >= 20 and chg < -5.0:
        warns.append("Falling-knife: ratio ≥20x + price falling >5% on MEXC")
    if score < 7.5:
        warns.append(f"Low score ({score}) → weak signal")
    if ob >= 0.93:
        warns.append(f"ob_spot={ob:.2f} → near fake wall limit (0.95)")

    return warns


# ── CLI helper ────────────────────────────────────────────────────────────────
def evaluate_from_dict(data: dict) -> str:
    return MafioAgent().evaluate(data)


if __name__ == "__main__":
    agent = MafioAgent()
    print()

    # SWFTC — was rejected at 30.4% by combined model
    swftc = {
        "sym": "SWFTCUSDT", "exchange": "MEXC", "tier": "Small",
        "scanner": "quiet_accum", "score": 8.5, "ob_spot": 0.67,
        "ratio": 10.1, "pos24": 2.0, "spike": 6.5,
        "net_usd": 75300, "move_pct": -0.02, "funding": "neutral",
    }
    print(agent.evaluate(swftc))
    print()

    # ARIA — was rejected at 16.4% by combined model
    aria = {
        "sym": "ARIAUSDT", "exchange": "Binance", "tier": "Small",
        "scanner": "supertrend", "score": 6.1, "ob_spot": 0.63,
        "ratio": 1.9, "pos24": 45.0, "spike": 6.8,
        "net_usd": 64600, "move_pct": 10.84, "funding": "neutral",
    }
    print(agent.evaluate(aria))
