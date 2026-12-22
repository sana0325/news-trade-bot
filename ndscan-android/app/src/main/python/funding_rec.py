"""
Запис цін навколо нарахування фандингу — ТІЛЬКИ спостереження, жодних ордерів і ключів.
Питання: як швидко падає ціна після нарахування і чи встиг би телефон відкрити шорт уже ПІСЛЯ нього.

Для монет із фандингом <= -REC_MIN_PCT (до MAX_COINS найсильніших) пише рядок у funding_ticks.csv
(+ копія в Download/ndscan):
  px_*     — ціна останньої угоди на біржі станом на T+X с (час біржі, мс);
  bid_*    — bid із відповіді на запит, надісланий телефоном у T+X с: за ним приблизно виконався б SELL;
  half_ms  — через скільки мс після T ціна вперше впала на половину фандингу (пусто — не впала за 60 с);
  net0/net1_* — шорт, надісланий у T+0 / T+1 с, з виходом по ask у T+60 с / T+300 с, мінус комісія, %.
У funding_path.csv — повний рух ціни від T-10 с до T+60 с: за ним перевіряємо варіанти виходу (трейлінг тощо).
"""
import csv, os, statistics, threading, time

from bingx_trader import BingX, _f

REC_MIN_PCT, MAX_COINS, FEE_PCT = 0.5, 6, 0.10
AT = [0, 0.25, 0.5, 1, 2, 3, 5, 10, 30, 60]
BID_AT = [0, 0.5, 1, 2, 3, 5]
LATE_MS = 700      # запит пішов пізніше за план більш ніж на стільки — значення не пишемо
HEAD = (["time_utc", "symbol", "funding_pct", "vol24_musdt", "rtt_ms", "trades_60s", "px_before", "bid_before", "half_ms"]
        + [f"px_{a:g}" for a in AT] + [f"bid_{a:g}" for a in BID_AT]
        + ["ask_60", "ask_300", "net0_60", "net0_300", "net1_60", "net1_300"])
PATH_HEAD = ["time_utc", "symbol", "funding_pct", "path"]    # path: "мс_від_T:ціна мс:ціна …" — усі зміни ціни угод
SNAP_AT = [2, 5, 10, 15, 20, 30, 45, 60]     # знімок = останні 1000 угод; на гарячій монеті це лише секунди
_csv_lock = threading.Lock()


class Recorder:
    def __init__(self, data_dir, log):
        self.dir = data_dir
        self.log = log
        self.api = BingX("", "", False)
        self.offset, self.rtt = 0, 0
        self.done = {}          # nextFundingTime -> вже записуємо

    def now(self): return time.time() * 1000 + self.offset

    def sync(self):
        """Зсув годинника за найшвидшим із 5 запитів."""
        best = None
        for _ in range(5):
            t0 = time.time()
            st = int(self.api.req("GET", "/openApi/swap/v2/server/time", auth=False)["serverTime"])
            t1 = time.time()
            if best is None or t1 - t0 < best[0]: best = (t1 - t0, st - (t0 + t1) / 2 * 1000)
        self.rtt, self.offset = round(best[0] * 1000), best[1]

    def tick(self):
        """Викликати раз на ~20 с перед початком години. Якщо до нарахування 15–75 с — запускає запис."""
        prem = self.api.req("GET", "/openApi/swap/v2/quote/premiumIndex", auth=False) or []
        now = self.now()
        c = [(_f(p.get("lastFundingRate")), p.get("symbol", ""), int(_f(p.get("nextFundingTime")))) for p in prem]
        c = [x for x in c if x[1].endswith("-USDT") and not x[1].startswith("NC") and x[0] <= -REC_MIN_PCT / 100
             and 15_000 <= x[2] - now <= 75_000 and x[2] not in self.done]
        if not c: return []
        for nft in {x[2] for x in c}: self.done[nft] = True
        self.sync()
        vol = {t.get("symbol"): _f(t.get("quoteVolume")) for t in self.api.req("GET", "/openApi/swap/v2/quote/ticker", auth=False) or []}
        c = sorted(c)[:MAX_COINS]
        self.log("запис цін (без угод): " + ", ".join(f"{s} {r * 100:.2f}%" for r, s, _ in c))
        th = [threading.Thread(target=self._safe, args=(s, r, nft, vol.get(s, 0)), daemon=True, name=f"rec-{s}") for r, s, nft in c]
        for t in th: t.start()
        return th

    def _safe(self, *a):
        try: self._record(*a)
        except Exception as e: self.log(f"запис цін {a[0]}: {e}")

    def _wait(self, ms):
        while (d := (ms - self.now()) / 1000) > 0: time.sleep(min(d, 0.5))

    def _record(self, s, rate, T, vol):
        api = BingX("", "", False)      # своє з'єднання: монети не чекають одна на одну
        def book(at):
            """(bid, ask) із запиту, надісланого в T+at с; None — не встигли або помилка."""
            self._wait(T + at * 1000)
            late = self.now() - (T + at * 1000)
            if late > LATE_MS: return None, None
            try:
                b = api.req("GET", "/openApi/swap/v2/quote/bookTicker", {"symbol": s}, auth=False) or {}
                b = b.get("book_ticker", b)
                return _f(b.get("bidPrice", b.get("bid_price"))) or None, _f(b.get("askPrice", b.get("ask_price"))) or None
            except Exception: return None, None
        book(-5)                         # прогріваємо з'єднання
        before = book(-2)[0]
        got = {}
        # Кожен запит у своєму потоці, щоб повільна відповідь не зсувала наступні.
        th = [threading.Thread(target=self._bid_at, args=(s, T, a, got), daemon=True) for a in BID_AT]
        tr = {}
        th.append(threading.Thread(target=self._trades, args=(s, T, tr), daemon=True))
        for t in th: t.start()
        for t in th[:-1]: t.join(30)
        ask60 = book(60)[1]
        th[-1].join(30)
        tr = sorted(dict(tr).values())
        covered = bool(tr) and tr[0][0] < T          # чи дістає знімок до моменту нарахування
        def px(at): return next((p for t, _, p in reversed(tr) if t < T + at * 1000), "") if covered else ""
        pb, half = px(0), ""
        if pb:
            lvl = pb * (1 - abs(rate) / 2)
            half = next((t - T for t, _, p in tr if t >= T and p <= lvl and t <= T + 60_000), "")
        ask300 = book(300)[1]
        net = lambda b, a: round((b - a) / b * 100 - FEE_PCT, 3) if b and a else ""
        row = dict(time_utc=time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(T / 1000)), symbol=s, funding_pct=round(rate * 100, 4),
                   vol24_musdt=round(vol / 1e6, 2), rtt_ms=self.rtt, trades_60s=sum(T <= t <= T + 60_000 for t, _, _ in tr) if covered else "",
                   px_before=pb, bid_before=before or "", half_ms=half, ask_60=ask60 or "", ask_300=ask300 or "",
                   net0_60=net(got.get(0), ask60), net0_300=net(got.get(0), ask300),
                   net1_60=net(got.get(1), ask60), net1_300=net(got.get(1), ask300))
        # px_0 — перша угода ПІСЛЯ нарахування не раніше T; px_before — остання до нього
        for a in AT: row[f"px_{a:g}"] = px(a) if a else next((p for t, _, p in tr if t >= T), "") if covered else ""
        for a in BID_AT: row[f"bid_{a:g}"] = got.get(a) or ""
        self._write("funding_ticks.csv", HEAD, row)
        path, last = [], None
        for t, _, p in tr:
            if T - 10_000 <= t <= T + 60_000 and p != last: path.append(f"{t - T}:{p:g}"); last = p
        self._write("funding_path.csv", PATH_HEAD, dict(row, path=" ".join(path)))
        self.log(f"запис цін {s}: фандинг {row['funding_pct']}%, половина падіння за {half if half != '' else '—'} мс, "
                 f"шорт після нарахування дав би {row['net0_60']}% за 60 с")

    def _bid_at(self, s, T, at, got):
        api = BingX("", "", False)
        try:
            self._wait(T + at * 1000 - 1500)
            api.req("GET", "/openApi/swap/v2/server/time", auth=False)     # відкрити з'єднання заздалегідь
            self._wait(T + at * 1000)
            if self.now() - (T + at * 1000) > LATE_MS: return
            b = api.req("GET", "/openApi/swap/v2/quote/bookTicker", {"symbol": s}, auth=False) or {}
            b = b.get("book_ticker", b)
            got[at] = _f(b.get("bidPrice", b.get("bid_price"))) or None
        except Exception: pass

    def _trades(self, s, T, out):
        """Стрічка угод кількома знімками; ключ fillId прибирає повтори."""
        api = BingX("", "", False)
        for a in SNAP_AT:
            self._wait(T + a * 1000)
            try:
                for x in api.req("GET", "/openApi/swap/v2/quote/trades", {"symbol": s, "limit": 1000}, auth=False) or []:
                    k = x.get("fillId") or f"{x['time']}{x['price']}{x['qty']}"
                    out[k] = (int(x["time"]), str(k).zfill(24), _f(x["price"]))
            except Exception: pass

    def _write(self, name, head, row):
        with _csv_lock:
            path = os.path.join(self.dir, name)
            new = not os.path.exists(path)
            with open(path, "a", newline="", encoding="utf-8-sig") as f:
                w = csv.DictWriter(f, head)
                if new: w.writeheader()
                w.writerow({k: row.get(k, "") for k in head})
        try:
            import pubsink; pubsink.csv_row(name, head, row)
        except Exception: pass


def run_loop(data_dir, log, stopped, enabled):
    r = Recorder(data_dir, lambda t: log("[FUNDING] " + t))
    next_try = 0.0
    while not stopped():
        # Нарахування завжди рівно на початку години: опитуємо лише останні ~80 с, щоб не палити трафік.
        if 15 <= 3600 - (r.now() / 1000) % 3600 <= 80 and time.time() >= next_try and enabled():
            next_try = time.time() + 20
            try: r.tick()
            except Exception as e: log(f"[FUNDING] запис цін: {e}")
        time.sleep(1)


def stats(data_dir):
    try:
        with open(os.path.join(data_dir, "funding_ticks.csv"), encoding="utf-8-sig") as f: rows = list(csv.DictReader(f))
    except FileNotFoundError:
        return "Запис цін: даних ще немає."
    def col(k):
        out = []
        for r in rows:
            try: out.append(float(r[k]))
            except (TypeError, ValueError, KeyError): pass
        return out
    out = [f"Запис цін: нарахувань {len(rows)}"]
    h = col("half_ms")
    if h: out.append(f"половина падіння: медіана {statistics.median(h):.0f} мс (впало у {len(h)} з {len(rows)})")
    for k, t in (("net0_60", "шорт одразу, вихід 60 с"), ("net0_300", "шорт одразу, вихід 5 хв"),
                 ("net1_60", "шорт через 1 с, вихід 60 с"), ("net1_300", "шорт через 1 с, вихід 5 хв")):
        v = col(k)
        if v: out.append(f"{t}: середнє {statistics.mean(v):+.2f}%, у плюсі {sum(x > 0 for x in v) / len(v) * 100:.0f}% (n={len(v)})")
    return "\n".join(out)
