"""
Перемикач стратегій: strategy.json {"mode": "AUTO" | "NDSCAN" | "FUNDING"} (пише застосунок, діє одразу).
  NDSCAN  — торгує лише ndscan, як раніше;
  FUNDING — торгує лише FUNDING, нові входи ndscan пропускаються (відкриті угоди супроводжуються далі);
  AUTO    — ndscan входить, лише коли монета вже йде в бік сигналу, у консолідації пропускає; FUNDING торгує
            у свої вікна біля нарахування.
Рух: «ефективність» E за 8 годин = (ціна тепер - ціна 8 г тому) / сума модулів 15-хвилинних змін, зі знаком напряму.
+1 — рух без відкатів у бік сигналу, 0 — консолідація, -1 — рух проти сигналу. Поріг 0.15 — з тесту на 120 монетах.
"""
import json, os, time

MODES = ("AUTO", "NDSCAN", "FUNDING")
BARS, TF_MS, MIN_EFF = 32, 900_000, 0.15


def mode(data_dir):
    try:
        with open(os.path.join(data_dir, "strategy.json"), encoding="utf-8-sig") as f:
            m = str(json.load(f).get("mode", "")).upper()
        return m if m in MODES else "NDSCAN"
    except Exception:
        return "NDSCAN"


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
