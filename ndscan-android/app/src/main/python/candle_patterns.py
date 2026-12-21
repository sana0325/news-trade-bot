"""
Свічкові патерни для підтвердження сигналу ndscan.
find(candles, dirn) -> назва патерну або None. candles — ЗАКРИТІ свічки, від старої до нової,
кожна dict o/h/l/c. LONG шукає бичачі патерни, SHORT — ведмежі. Перевіряється остання свічка
(і 1–2 попередні для багатосвічкових патернів), тренд — за 3 свічками перед патерном.
"""


def _p(k):
    o, h, l, c = k["o"], k["h"], k["l"], k["c"]
    rng = max(h - l, 1e-12)
    body = abs(c - o)
    return dict(o=o, h=h, l=l, c=c, rng=rng, body=body, up=c > o, dn=c < o,
                upper=h - max(o, c), lower=min(o, c) - l, mid=(o + c) / 2)


def _trend(cs):
    """-1 спад, 1 ріст, 0 немає (за закриттям першої та останньої з 3 свічок)."""
    if len(cs) < 3: return 0
    a, b = cs[0]["c"], cs[-1]["c"]
    if b < a and sum(k["c"] < k["o"] for k in cs) >= 2: return -1
    if b > a and sum(k["c"] > k["o"] for k in cs) >= 2: return 1
    return 0


def _bull(k, avg):
    a, b, c = (_p(x) for x in k[-3:])
    tr = _trend(k[-6:-3]) if len(k) >= 6 else _trend(k[-5:-2])
    tr2 = _trend(k[-5:-2])                     # тренд перед 2-свічковим патерном
    tr1 = _trend(k[-4:-1])                     # тренд перед 1-свічковим патерном
    big = lambda x: x["body"] >= avg * 0.8
    if tr2 < 0 and b["dn"] and c["up"] and c["o"] <= b["c"] and c["c"] >= b["o"] and c["body"] > b["body"]:
        return "бичаче поглинання"
    if tr1 < 0 and c["lower"] >= 2 * c["body"] and c["upper"] <= c["body"] + c["rng"] * 0.1 and c["body"] > 0:
        return "молот"
    if tr1 < 0 and c["upper"] >= 2 * c["body"] and c["lower"] <= c["body"] + c["rng"] * 0.1 and c["body"] > 0:
        return "перевернутий молот"
    if tr < 0 and a["dn"] and big(a) and b["body"] <= a["body"] * 0.4 and c["up"] and c["c"] >= a["mid"]:
        return "ранкова зірка"
    if tr2 < 0 and b["dn"] and big(b) and c["up"] and c["o"] <= b["c"] and b["c"] < c["c"] < b["o"] and c["c"] >= b["mid"]:
        return "пірсинг"
    if tr2 < 0 and b["dn"] and big(b) and c["up"] and c["body"] <= b["body"] * 0.5 \
            and max(c["o"], c["c"]) <= b["o"] and min(c["o"], c["c"]) >= b["c"]:
        return "бичачий харамі"
    if tr2 < 0 and abs(b["l"] - c["l"]) <= avg * 0.1 and b["dn"] and c["up"]:
        return "пінцет на дні"
    if all(x["up"] and big(x) for x in (a, b, c)) and a["c"] < b["c"] < c["c"] and b["o"] >= a["o"] and c["o"] >= b["o"]:
        return "три білих солдати"
    if c["up"] and c["body"] >= c["rng"] * 0.9 and c["body"] >= avg * 1.5:
        return "бичачий марубозу"
    return None


def _bear(k, avg):
    a, b, c = (_p(x) for x in k[-3:])
    tr = _trend(k[-6:-3]) if len(k) >= 6 else _trend(k[-5:-2])
    tr2 = _trend(k[-5:-2])
    tr1 = _trend(k[-4:-1])
    big = lambda x: x["body"] >= avg * 0.8
    if tr2 > 0 and b["up"] and c["dn"] and c["o"] >= b["c"] and c["c"] <= b["o"] and c["body"] > b["body"]:
        return "ведмеже поглинання"
    if tr1 > 0 and c["lower"] >= 2 * c["body"] and c["upper"] <= c["body"] + c["rng"] * 0.1 and c["body"] > 0:
        return "повішений"
    if tr1 > 0 and c["upper"] >= 2 * c["body"] and c["lower"] <= c["body"] + c["rng"] * 0.1 and c["body"] > 0:
        return "падаюча зірка"
    if tr > 0 and a["up"] and big(a) and b["body"] <= a["body"] * 0.4 and c["dn"] and c["c"] <= a["mid"]:
        return "вечірня зірка"
    if tr2 > 0 and b["up"] and big(b) and c["dn"] and c["o"] >= b["c"] and b["o"] < c["c"] < b["c"] and c["c"] <= b["mid"]:
        return "темна хмара"
    if tr2 > 0 and abs(b["h"] - c["h"]) <= avg * 0.1 and b["up"] and c["dn"]:
        return "пінцет на вершині"
    if all(x["dn"] and big(x) for x in (a, b, c)) and a["c"] > b["c"] > c["c"] and b["o"] <= a["o"] and c["o"] <= b["o"]:
        return "три чорні ворони"
    if c["dn"] and c["body"] >= c["rng"] * 0.9 and c["body"] >= avg * 1.5:
        return "ведмежий марубозу"
    return None


def find(candles, dirn):
    if len(candles) < 5: return None
    avg = sum(abs(k["c"] - k["o"]) for k in candles[-20:]) / len(candles[-20:]) or 1e-12
    return _bull(candles, avg) if dirn == "LONG" else _bear(candles, avg)
