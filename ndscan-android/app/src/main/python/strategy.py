"""
Перемикач режимів: strategy.json {"mode": "AUTO" | "NDSCAN" | "PAUSE" | "FUNDING", "market": true} (пише застосунок, діє одразу).
  NDSCAN  — ndscan торгує за кожним сигналом, як раніше;
  AUTO    — ndscan входить, лише коли монета вже йде в бік сигналу, у консолідації пропускає;
  PAUSE   — нових входів ndscan немає, відкриті угоди супроводжуються далі (NFP Gold це не зачіпає);
  FUNDING — режим окремого застосунку Funding (fundbot.py).
Напрям ринку (лише AUTO, "market"): BTC за 7 днів виріс більше ніж на 5% — ndscan бере тільки LONG; стоїть або падає —
тільки SHORT. Сигнал в інший бік пропускається, не перевертається. На 2 роках правило прибирає збиткові входи, але
саме по собі дає близько нуля.
Рух: «ефективність» E за 8 годин = (ціна тепер - ціна 8 г тому) / сума модулів 15-хвилинних змін, зі знаком напряму.
+1 — рух без відкатів у бік сигналу, 0 — консолідація, -1 — рух проти сигналу. Поріг 0.15 — з тесту на 120 монетах.
"""
import json, os, time

MODES = ("AUTO", "NDSCAN", "PAUSE", "FUNDING")
BARS, TF_MS, MIN_EFF = 32, 900_000, 0.15
MKT_H, MKT_UP = 168, 5.0
_mkt = {"ts": 0.0, "chg": 0.0}


def mode(data_dir):
    try:
        with open(os.path.join(data_dir, "strategy.json"), encoding="utf-8-sig") as f:
            m = str(json.load(f).get("mode", "")).upper()
        return m if m in MODES else "NDSCAN"
    except Exception:
        return "NDSCAN"


def market_on(data_dir):
    try:
        with open(os.path.join(data_dir, "strategy.json"), encoding="utf-8-sig") as f:
            return bool(json.load(f).get("market", True))
    except Exception:
        return True


def market(api):
    """(дозволений напрям, пояснення) за зміною BTC за 7 днів; кеш 10 хв. Помилку мережі віддає викликачу."""
    now = time.time()
    if now - _mkt["ts"] > 600:
        d = api.req("GET", "/openApi/swap/v3/quote/klines", {"symbol": "BTC-USDT", "interval": "1h", "limit": MKT_H + 3}, auth=False) or []
        cl = [c for t, c in sorted((int(k["time"]), float(k["close"])) for k in d) if t + 3600_000 <= now * 1000][-(MKT_H + 1):]
        if len(cl) < MKT_H + 1: raise RuntimeError("замало свічок BTC")
        _mkt.update(ts=now, chg=(cl[-1] / cl[0] - 1) * 100)
    chg = _mkt["chg"]
    kind = "росте" if chg > MKT_UP else "падає" if chg < -MKT_UP else "стоїть"
    dirn = "LONG" if chg > MKT_UP else "SHORT"
    return dirn, f"ринок {kind} (BTC 7д {chg:+.1f}%) — тільки {dirn}"


def efficiency(closes):
    path = sum(abs(b - a) for a, b in zip(closes, closes[1:]))
    return (closes[-1] - closes[0]) / path if path > 0 else 0.0


def trend(api, sym, dirn):
    """(чи йде монета в бік сигналу, пояснення). Помилку мережі віддає викликачу."""
    d = api.req("GET", "/openApi/swap/v3/quote/klines", {"symbol": sym, "interval": "15m", "limit": BARS + 3}, auth=False) or []
    now = time.time() * 1000
    ks = sorted((int(k["time"]), float(k["close"])) for k in d)
    cl = [c for t, c in ks if t + TF_MS <= now][-(BARS + 1):]
    if len(cl) < BARS + 1: return False, "замало свічок"
    e = efficiency(cl) * (1 if dirn == "LONG" else -1)
    kind = "за рухом" if e >= MIN_EFF else "проти руху" if e <= -MIN_EFF else "консолідація"
    return e >= MIN_EFF, f"{kind}: 8г {(cl[-1] / cl[0] - 1) * 100:+.1f}%, E {e:+.2f}"
