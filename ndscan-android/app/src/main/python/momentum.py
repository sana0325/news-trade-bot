"""
Моментум-сканер для ф'ючерсів BingX (окремо від ndscan, не чіпає його логіку).

Раз на SCAN_MIN хвилин:
  1. Тікери всіх USDT-свопів: зростання за 24г у діапазоні [CHG_MIN, CHG_MAX], обсяг >= MIN_QVOL.
  2. Фільтр ринку: BTC за 24г не нижче BTC_MIN_24H і за 1г не нижче BTC_MIN_1H.
  3. Для кандидатів — годинні свічки: обов'язково обсяг останньої години >= VOL_X x середнього за 7 днів,
     RSI(14) у [RSI_LO, RSI_HI], ціна > EMA20 > EMA50.
     Бали: ціна > EMA200, MACD-гістограма > 0 і росте, пробій максимуму 48г, ADX > 25, фандинг < 0.
  4. Фандинг > FUND_MAX — пропуск (перегріті лонги).
  5. Сигнал при >= MIN_SCORE балів: ЛОНГ, TP +TP_PCT, SL -SL_PCT, вихід через EVAL_H годин.
     Якщо BingX увімкнено і momentum.enabled — відкриває угоду фіксованою малою сумою (окремі файли угод).
Кожен сигнал відстежується (TP/SL/тайм-аут) у momentum/signals.csv — для звіту.
"""
import csv, json, os, time
from datetime import datetime, timezone

import requests

BASE = "https://open-api.bingx.com"
SKIP = {"BTC", "ETH", "USDC", "FDUSD", "DAI", "TUSD", "USDE", "PAXG", "XAUT"}

P = dict(SCAN_MIN=5, CHG_MIN=15.0, CHG_MAX=40.0, MIN_QVOL=2_000_000, VOL_X=3.0, RSI_LO=55, RSI_HI=75,
         FUND_MAX=0.001, BTC_MIN_24H=-3.0, BTC_MIN_1H=-1.5, MIN_SCORE=2, COOLDOWN_H=24)

S = requests.Session()


def _get(path, params=None):
    for i in range(4):   # 100410 = ліміт запитів BingX («спробуйте пізніше») -> пауза і повтор
        r = S.get(BASE + path, params=params or {}, timeout=15).json()
        if str(r.get("code")) != "100410": break
        time.sleep(2 * (i + 1))
    if r.get("code") not in (0, "0", None):
        raise RuntimeError(f"{path}: {r.get('code')} {r.get('msg')}")
    return r.get("data")


def _f(x, d=0.0):
    try: return float(x)
    except (TypeError, ValueError): return d


# ---------------- індикатори ----------------
def ema(xs, n):
    if len(xs) < n: return []
    k, out = 2 / (n + 1), [sum(xs[:n]) / n]
    for x in xs[n:]: out.append(x * k + out[-1] * (1 - k))
    return out


def rsi(xs, n=14):
    if len(xs) <= n: return None
    g = l = 0.0
    for a, b in zip(xs[:n], xs[1:n + 1]):
        d = b - a; g += max(d, 0); l += max(-d, 0)
    g, l = g / n, l / n
    for a, b in zip(xs[n:], xs[n + 1:]):
        d = b - a
        g = (g * (n - 1) + max(d, 0)) / n
        l = (l * (n - 1) + max(-d, 0)) / n
    return 100.0 if l == 0 else 100 - 100 / (1 + g / l)


def adx(h, l, c, n=14):
    if len(c) < 2 * n + 1: return None
    tr, pdm, mdm = [], [], []
    for i in range(1, len(c)):
        up, dn = h[i] - h[i - 1], l[i - 1] - l[i]
        pdm.append(up if up > dn and up > 0 else 0)
        mdm.append(dn if dn > up and dn > 0 else 0)
        tr.append(max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])))
    def wilder(xs):
        s, out = sum(xs[:n]), []
        out.append(s)
        for x in xs[n:]:
            s = s - s / n + x; out.append(s)
        return out
    atr, p, m = wilder(tr), wilder(pdm), wilder(mdm)
    dx = []
    for a, pp, mm in zip(atr, p, m):
        if a == 0: dx.append(0); continue
        pdi, mdi = 100 * pp / a, 100 * mm / a
        dx.append(0 if pdi + mdi == 0 else 100 * abs(pdi - mdi) / (pdi + mdi))
    if len(dx) < n: return None
    v = sum(dx[:n]) / n
    for x in dx[n:]: v = (v * (n - 1) + x) / n
    return v


def klines(sym, interval="1h", limit=250):
    rows = _get("/openApi/swap/v3/quote/klines", {"symbol": sym, "interval": interval, "limit": limit}) or []
    rows = sorted(rows, key=lambda r: int(r.get("time", 0)))
    return ([_f(r["open"]) for r in rows], [_f(r["high"]) for r in rows], [_f(r["low"]) for r in rows],
            [_f(r["close"]) for r in rows], [_f(r["volume"]) for r in rows])


def tickers():
    out = {}
    for t in _get("/openApi/swap/v2/quote/ticker") or []:
        sym = t.get("symbol", "")
        if not sym.endswith("-USDT"): continue
        out[sym] = {"chg": _f(str(t.get("priceChangePercent", "0")).rstrip("%")), "px": _f(t.get("lastPrice")),
                    "qvol": _f(t.get("quoteVolume")), "high": _f(t.get("highPrice")), "low": _f(t.get("lowPrice"))}
    return out


def evaluate(sym, chg):
    """None або (бали, список ознак, ціна)."""
    o, h, l, c, v = klines(sym)
    if len(c) < 60: return None
    px = c[-1]
    hist = v[-169:-1] if len(v) > 169 else v[:-1]
    avg = sum(hist) / len(hist) if hist else 0
    # остання свічка неповна — беремо максимум з неї та попередньої
    vol_x = max(v[-1], v[-2]) / avg if avg else 0
    r = rsi(c)
    e20, e50, e200 = ema(c, 20), ema(c, 50), ema(c, 200)
    if vol_x < P["VOL_X"] or r is None or not (P["RSI_LO"] <= r <= P["RSI_HI"]) or not (px > e20[-1] > e50[-1]):
        return None
    score, why = 0, [f"24г +{chg:.1f}%", f"обсяг x{vol_x:.1f}", f"RSI {r:.0f}"]
    if e200 and px > e200[-1]: score += 1; why.append("над EMA200")
    e12, e26 = ema(c, 12), ema(c, 26)
    macd = [a - b for a, b in zip(e12[-len(e26):], e26)]
    sig = ema(macd, 9)
    if len(sig) >= 2:
        h1, h0 = macd[-1] - sig[-1], macd[-2] - sig[-2]
        if h1 > 0 and h1 > h0: score += 1; why.append("MACD↑")
    if px > max(h[-49:-1]): score += 1; why.append("пробій макс. 48г")
    a = adx(h, l, c)
    if a and a > 25: score += 1; why.append(f"ADX {a:.0f}")
    try:
        fr = _f((_get("/openApi/swap/v2/quote/premiumIndex", {"symbol": sym}) or {}).get("lastFundingRate"))
    except Exception:
        fr = 0.0
    if fr > P["FUND_MAX"]: return None
    if fr < 0: score += 1; why.append(f"фандинг {fr * 100:.3f}%")
    return score, why, px


class Momentum:
    def __init__(self, data_dir, log, tg, keys_path):
        self.dir = os.path.join(data_dir, "momentum")
        os.makedirs(self.dir, exist_ok=True)
        self.log, self.tg = (lambda *a: log("[моментум] " + " ".join(str(x) for x in a))), tg
        self.f_open = os.path.join(self.dir, "open_signals.json")
        self.f_csv = os.path.join(self.dir, "signals.csv")
        self.open = self._load(self.f_open, {})
        self.f_last = os.path.join(self.dir, "last.json")
        self.last = self._load(self.f_last, {})   # symbol -> ts останнього сигналу (кулдаун)
        cfg = self._load(keys_path, {})
        m = self._load(os.path.join(data_dir, "momentum.json"), {})
        self.on = bool(m.get("enabled", True))
        self.tp, self.sl, self.eval_h = float(m.get("tp_pct", 8)), float(m.get("sl_pct", 4)), float(m.get("eval_h", 12))
        self.trader = None
        if self.on and m.get("trade", True) and cfg.get("key") and cfg.get("enabled"):
            from bingx_trader import Trader
            tcfg = dict(cfg, enabled=True, auto_ladder=False, trade_usd=float(m.get("usd", 15)),
                        lever=int(m.get("lever", 3)), max_pos=int(m.get("max_pos", 2)), types=["MOMENTUM"])
            p = os.path.join(self.dir, "keys.json")
            with open(p, "w", encoding="utf-8") as f: json.dump(tcfg, f)
            try:
                self.trader = Trader(p, self.dir, self.log, window_h=P["COOLDOWN_H"], eval_h=self.eval_h,
                                     target=self.tp, stop=self.sl)
            except Exception as e:
                self.log(f"BingX не підключено: {e} — тільки сигнали")
            finally:
                os.remove(p)   # ключі не лишаємо в другому файлі
        self.log(f"старт: {'угоди ' + str(m.get('usd', 15)) + '$ x' + str(m.get('lever', 3)) if self.trader else 'тільки сигнали'}, "
                 f"TP +{self.tp:g}% SL -{self.sl:g}%, вихід через {self.eval_h:g}г")

    @staticmethod
    def _load(f, d):
        try:
            with open(f, encoding="utf-8") as fp: return json.load(fp)
        except Exception: return d

    def _save(self):
        tmp = self.f_open + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fp: json.dump(self.open, fp)
        os.replace(tmp, self.f_open)
        with open(tmp, "w", encoding="utf-8") as fp: json.dump(self.last, fp)
        os.replace(tmp, self.f_last)

    def _csv(self, **row):
        head = ["time_utc", "symbol", "entry", "tp", "sl", "score", "why", "outcome", "pct", "minutes"]
        new = not os.path.exists(self.f_csv)
        with open(self.f_csv, "a", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, head)
            if new: w.writeheader()
            w.writerow({k: row.get(k, "") for k in head})

    def _track(self, tk):
        now = time.time()
        for sym, s in list(self.open.items()):
            t = tk.get(sym)
            if not t: continue
            hi, lo, px = t["px"], t["px"], t["px"]
            out = None
            if px >= s["tp"]: out = ("TP", self.tp)
            elif px <= s["sl"]: out = ("STOP", -self.sl)
            elif now - s["ts"] > self.eval_h * 3600: out = ("TIMEOUT", (px / s["entry"] - 1) * 100)
            if out:
                self._csv(time_utc=s["time"], symbol=s["base"], entry=s["entry"], tp=s["tp"], sl=s["sl"], score=s["score"],
                          why=s["why"], outcome=out[0], pct=round(out[1], 2), minutes=round((now - s["ts"]) / 60))
                self.log(f"РЕЗУЛЬТАТ {s['base']}: {out[0]} {out[1]:+.2f}%")
                self.open.pop(sym); self._save()

    def cycle(self):
        tk = tickers()
        self._track(tk)
        if self.trader:
            try: self.trader.housekeep()
            except Exception as e: self.log(f"BingX housekeep: {e}")
        btc = tk.get("BTC-USDT")
        if btc:
            _, _, _, bc, _ = klines("BTC-USDT", "1h", 3)
            b1h = (bc[-1] / bc[-2] - 1) * 100 if len(bc) >= 2 and bc[-2] else 0
            if btc["chg"] < P["BTC_MIN_24H"] or b1h < P["BTC_MIN_1H"]:
                self.log(f"BTC падає (24г {btc['chg']:+.1f}%, 1г {b1h:+.1f}%) — нові входи пауза"); return
        cands = [(s, t) for s, t in tk.items()
                 if s.split("-")[0].lstrip("0123456789") not in SKIP and s not in self.open
                 and time.time() - self.last.get(s, 0) > P["COOLDOWN_H"] * 3600
                 and P["CHG_MIN"] <= t["chg"] <= P["CHG_MAX"] and t["qvol"] >= P["MIN_QVOL"]]
        cands.sort(key=lambda x: -x[1]["qvol"])
        for sym, t in cands[:25]:
            try: res = evaluate(sym, t["chg"])
            except Exception as e: self.log(f"{sym}: {e}"); continue
            time.sleep(0.6)
            if not res: continue
            score, why, px = res
            if score < P["MIN_SCORE"]: continue
            base = sym.split("-")[0]
            tp, sl = px * (1 + self.tp / 100), px * (1 - self.sl / 100)
            self.open[sym] = {"base": base, "entry": px, "tp": tp, "sl": sl, "ts": time.time(), "score": score,
                              "why": ", ".join(why), "time": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")}
            self.last[sym] = time.time()
            self._save()
            msg = (f"🚀 МОМЕНТУМ {base} | 🟢 ЛОНГ {base}USDT | Вхід ~{px:g} | Тейк {tp:.6g} (+{self.tp:g}%) | "
                   f"Стоп {sl:.6g} (-{self.sl:g}%) | вихід через {self.eval_h:g}г | бали {score} | {', '.join(why)}")
            self.log(msg); self.tg(msg)
            if self.trader:
                try: self.trader.on_signal("MOMENTUM", base, "LONG", f"mom_{int(time.time())}_{base}")
                except Exception as e: self.log(f"BingX {base}: {e}")


def report(data_dir):
    f = os.path.join(data_dir, "momentum", "signals.csv")
    try:
        rows = list(csv.DictReader(open(f, encoding="utf-8-sig")))
    except Exception:
        return "\n=== МОМЕНТУМ ===\nЩе немає закритих сигналів.\n"
    n = len(rows)
    tp = sum(r["outcome"] == "TP" for r in rows)
    st = sum(r["outcome"] == "STOP" for r in rows)
    avg = sum(_f(r["pct"]) for r in rows) / n if n else 0
    return (f"\n=== МОМЕНТУМ ===\nЗакрито: {n}  тейк {tp}  стоп {st}  тайм-аут {n - tp - st}\n"
            f"Ціль першою: {tp * 100 / n:.0f}%   сер. {avg:+.2f}% на сигнал\n")


def run_loop(data_dir, log, tg, keys_path, stopped):
    """Крутиться до stopped(). Помилки не валять ndscan."""
    m = None
    while not stopped():
        try:
            if m is None:
                m = Momentum(data_dir, log, tg, keys_path)
                if not m.on: log("[моментум] вимкнено в налаштуваннях"); return
            m.cycle()
        except Exception as e:
            log(f"[моментум] помилка циклу: {str(e)[:200]}")
        end = time.time() + P["SCAN_MIN"] * 60
        while not stopped() and time.time() < end: time.sleep(2)
