"""
MAFIO AI Agent — Signal Quality Classifier
Trained on signal_history.json, predicts success probability for new signals.
"""

import json
import math
import os
import warnings
warnings.filterwarnings("ignore")

import numpy as np
import pandas as pd
from sklearn.ensemble import RandomForestClassifier, GradientBoostingClassifier
from sklearn.preprocessing import LabelEncoder
from sklearn.model_selection import cross_val_score
from sklearn.neighbors import NearestNeighbors

DATA_FILE = os.path.join(os.path.dirname(__file__), "signal_history.json")

# ── Encoding maps ────────────────────────────────────────────────────────────
EXCHANGE_MAP  = {"Binance": 0, "MEXC": 1, "Bybit": 2, "OKX": 3}
SCANNER_MAP   = {
    "scalp": 0, "momentum": 1, "moonshot": 2, "quiet_accum": 3,
    "supertrend": 4, "volume_explosion": 5, "low_conviction": 6, "main": 7,
}
FUNDING_MAP   = {"neutral": 0, "long": 1, "short": 2, "covering": 0}
TIER_MAP      = {"Small": 0, "Mid": 1, "Large": 2}

WIN_OUTCOMES  = {"success", "partial"}
LOSS_OUTCOMES = {"stoploss", "reversal", "timeout"}
SKIP_OUTCOMES = {"active", "unknown", "historical", None}


def _encode(val, mapping, default=0):
    if val is None:
        return default
    return mapping.get(str(val).strip().lower()
                       if val not in mapping else val, default)


def _safe(val, default=0.0):
    try:
        return float(val) if val is not None else default
    except (TypeError, ValueError):
        return default


# ── Feature extraction ───────────────────────────────────────────────────────
FEATURE_COLS = [
    "ob_spot", "ratio", "score", "pos24", "spike",
    "net_usd_log", "move_pct", "exchange_enc",
    "scanner_enc", "funding_enc", "tier_enc",
]


def extract_features(rec: dict) -> list:
    net_usd = _safe(rec.get("net_usd"), 0.0)
    net_log = math.log1p(abs(net_usd)) * (1 if net_usd >= 0 else -1)
    return [
        _safe(rec.get("ob_spot"),    0.75),
        _safe(rec.get("ratio"),      3.0),
        _safe(rec.get("score"),      7.0),
        _safe(rec.get("pos24"),      30.0),
        _safe(rec.get("spike"),      2.0),
        net_log,
        _safe(rec.get("move_pct"),   1.0),
        _encode(rec.get("exchange"), EXCHANGE_MAP),
        _encode(rec.get("scanner"),  SCANNER_MAP),
        _encode(rec.get("funding"),  FUNDING_MAP),
        _encode(rec.get("tier"),     TIER_MAP),
    ]


# ── Load & train ─────────────────────────────────────────────────────────────
class MafioAgent:

    def __init__(self):
        self.model   = None
        self.nb      = None      # nearest-neighbours for similar signals
        self.X_train = None
        self.records = []        # confirmed records kept for lookup
        self.trained = False
        self._load_and_train()

    def _load_and_train(self):
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            all_signals = json.load(f)

        X, y, recs = [], [], []
        for s in all_signals:
            outcome = s.get("outcome")
            if outcome in SKIP_OUTCOMES:
                continue
            if outcome in WIN_OUTCOMES:
                label = 1
            elif outcome in LOSS_OUTCOMES:
                label = 0
            else:
                continue
            X.append(extract_features(s))
            y.append(label)
            recs.append(s)

        if len(X) < 10:
            print("⚠️  بيانات غير كافية للتدريب (أقل من 10 إشارات مؤكدة)")
            return

        self.X_train = np.array(X)
        y_arr        = np.array(y)
        self.records = recs

        self.model = GradientBoostingClassifier(
            n_estimators=200, max_depth=4,
            learning_rate=0.05, random_state=42,
        )
        self.model.fit(self.X_train, y_arr)

        # cross-val accuracy
        cv = cross_val_score(self.model, self.X_train, y_arr, cv=5, scoring="accuracy")
        self._cv_acc = cv.mean()

        # nearest-neighbours index for similar-signal lookup
        self.nb = NearestNeighbors(n_neighbors=min(5, len(X)), metric="euclidean")
        self.nb.fit(self.X_train)

        wins  = int(y_arr.sum())
        total = len(y_arr)
        self.trained = True
        print(f"✅ Model ready | Signals: {total} | Wins: {wins} | Losses: {total-wins} | CV Acc: {self._cv_acc:.0%}")

    # ── Predict ──────────────────────────────────────────────────────────────
    def predict(self, signal: dict) -> dict:
        if not self.trained:
            return {"error": "النموذج غير مدرب بعد"}

        feats = extract_features(signal)
        X     = np.array([feats])
        prob  = float(self.model.predict_proba(X)[0][1])

        # similar past signals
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

        # rule-based warnings
        warnings_list = _rule_warnings(signal)

        # confidence tier
        if prob >= 0.72:
            verdict = "✅ Promising Entry"
            emoji   = "🟢"
        elif prob >= 0.55:
            verdict = "🟡 Cautious Entry"
            emoji   = "🟡"
        else:
            verdict = "❌ Avoid"
            emoji   = "🔴"

        return {
            "prob":      round(prob * 100, 1),
            "verdict":   verdict,
            "emoji":     emoji,
            "similar":   similar,
            "warnings":  warnings_list,
            "cv_acc":    round(self._cv_acc * 100, 1),
        }

    # ── Pretty print ─────────────────────────────────────────────────────────
    def evaluate(self, signal: dict) -> str:
        r = self.predict(signal)
        if "error" in r:
            return r["error"]

        sym   = signal.get("sym", "???")
        lines = [
            "━━━━━━━━━━━━━━━━━━━━",
            f"🤖 MAFIO AI Assessment — {sym}",
            "━━━━━━━━━━━━━━━━━━━━",
            f"{r['emoji']} Success Probability : {r['prob']}%",
            f"🎯 Recommendation     : {r['verdict']}",
            f"📐 Model Accuracy     : {r['cv_acc']}% (cross-validation)",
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
            icon = "✅" if s["outcome"] in WIN_OUTCOMES else "❌"
            lines.append(f"   {icon} {s['sym']} | {s['outcome']} | {gain_str} | score {s['score']}")

        lines.append("━━━━━━━━━━━━━━━━━━━━")
        return "\n".join(lines)


# ── Rule-based warning flags ─────────────────────────────────────────────────
def _rule_warnings(s: dict) -> list:
    warns = []
    exchange = s.get("exchange", "")
    ob       = _safe(s.get("ob_spot"), 0)
    ratio    = _safe(s.get("ratio"), 0)
    chg      = _safe(s.get("move_pct"), 0)   # 1h move used as proxy
    pos24    = _safe(s.get("pos24"), 0)
    score    = _safe(s.get("score"), 0)

    if exchange == "MEXC" and ob >= 0.88 and ratio >= 10:
        warns.append("MEXC + high ob + large ratio → fake wall risk")
    if pos24 >= 60:
        warns.append(f"Position {pos24:.0f}% from bottom → late entry")
    if exchange == "MEXC" and ratio >= 20 and chg < -5.0:
        warns.append("Falling-knife: ratio ≥20x + price falling >5% on MEXC")
    if score < 7.5:
        warns.append(f"Low score ({score}) → weak signal")
    if ob >= 0.93:
        warns.append(f"ob_spot={ob:.2f} → near fake wall limit (0.95)")

    return warns


# ── CLI helper ───────────────────────────────────────────────────────────────
def evaluate_from_dict(data: dict) -> str:
    agent = MafioAgent()
    return agent.evaluate(data)


if __name__ == "__main__":
    # Quick test with ZEUS-like signal (known P&D)
    test_zeus = {
        "sym": "ZEUSUSDT", "exchange": "MEXC", "scanner": "moonshot",
        "tier": "Small", "score": 8.8, "ob_spot": 0.95, "ratio": 3.2,
        "pos24": 66.0, "spike": 6.4, "net_usd": 11100, "move_pct": 5.37,
        "funding": "neutral",
    }
    # Quick test with CHIP-like signal (known success)
    test_chip = {
        "sym": "CHIPUSDT", "exchange": "Binance", "scanner": "moonshot",
        "tier": "Small", "score": 9.5, "ob_spot": 0.87, "ratio": 4.0,
        "pos24": 14.0, "spike": 6.0, "net_usd": 29100, "move_pct": 1.53,
        "funding": "neutral",
    }

    agent = MafioAgent()
    print()
    print(agent.evaluate(test_chip))
    print()
    print(agent.evaluate(test_zeus))
