"""
ТЕСТ на реальних грошах: шорт рівно в мить нарахування фандингу, мінімальний лот (~5 USDT, плече 5).
Питання: чи встигає телефон зайти до падіння ціни і чи списує BingX фандинг із позиції, відкритої одразу після T.

Вмикається окремо ("snap" у funding.json, за замовчуванням вимкнено), не залежить від режиму стратегії, на демо не працює.
Одна монета на нарахування: фандинг <= -0.5%, спред <= 0.5%, без позицій та ордерів. Ордер відправляється так, щоб
дійти до біржі через ARRIVE_MS після T; разом із ним ставиться стоп 5%. Закриття по ринку в T+HOLD_S.
Через CHECK_S перевіряється історія рахунку: чи є FUNDING_FEE. Після MAX_FILLS угод або MAX_ERRORS помилок тест зупиняється.
Незакритий залишок дозакриває Funding.recover(). Журнал: funding_snap.csv (+ копія в Download/ndscan).
"""
import csv, json, os, threading, time
from datetime import datetime, timezone
from decimal import ROUND_UP

import funding
from bingx_trader import BingX, BingXError, _f, _round, _step

MIN_PCT, MAX_SPREAD, TARGET_USD, MAX_USD, LEVER, STOP_PCT = 0.5, 0.5, 5.0, 10.0, 5, 5.0
ARRIVE_MS, HOLD_S, CHECK_S, MAX_FILLS, MAX_ERRORS = 60, 5, 90, 10, 5
HEAD = ["time_utc", "symbol", "funding_pct", "interval_h", "rtt_ms", "sent_ms", "reply_ms", "fill_ms", "bid_before", "qty",
        "entry", "exit", "close_ms", "move_pct", "pnl_usdt", "fee_usdt", "funding_usdt", "net_usdt", "net_pct", "result", "note"]


class Snap:
    def __init__(self, f):
        self.f = f
        self.path = os.path.join(f.dir, "funding_snap.csv")
        self.log = lambda t: f.log("ТЕСТ у мить: " + t)
        self.offset, self.rtt = 0.0, 0.0
        self.done, self.told = set(), None

    def now(self): return time.time() * 1000 + self.offset

    def wait(self, ms):
        while True:
            d = (ms - self.now()) / 1000
            if d <= 0: return
            time.sleep(min(d, 0.5) if d > 0.05 else d)

    def rows(self):
        try:
            with open(self.path, encoding="utf-8-sig") as fp: return list(csv.DictReader(fp))
        except FileNotFoundError: return []

    def finished(self):
        r = self.rows()
        fills = sum(x["result"] == "ok" for x in r)
        return fills >= MAX_FILLS or len(r) - fills >= MAX_ERRORS

    def write(self, row):
        new = not os.path.exists(self.path)
        with open(self.path, "a", newline="", encoding="utf-8-sig") as fp:
            w = csv.DictWriter(fp, HEAD)
            if new: w.writeheader()
            w.writerow({k: row.get(k, "") for k in HEAD})
        try:
            import pubsink; pubsink.csv_row("funding_snap.csv", HEAD, row)
        except Exception: pass

    def sync(self, api):
        """Зсув годинника за найшвидшим із 7 запитів на тому самому з'єднанні, яким піде ордер."""
        best = None
        for _ in range(7):
            t0 = time.time()
            st = int(api.req("GET", "/openApi/swap/v2/server/time", auth=False)["serverTime"])
            t1 = time.time()
            if best is None or t1 - t0 < best[0]: best = (t1 - t0, st - (t0 + t1) / 2 * 1000)
        self.rtt, self.offset = best[0] * 1000, best[1]
        api.offset_ms = int(self.offset)

    def on(self): return bool(self.f.load_cfg()["snap"])

    def tick(self):
        """Раз на ~10 с за 25–75 с до нарахування. Повертає потік угоди або None."""
        keys = self.f._load(self.f.keys_path, {})
        why = ("немає ключів BingX" if not (keys.get("key") and keys.get("secret")) else
               "увімкнено демо-рахунок, тест працює лише на реальному" if keys.get("demo", True) else
               "завершено, результат — кнопка «Статистика FUNDING»" if self.finished() else None)
        if why:
            if why != self.told: self.told = why; self.log(why)
            return None
        self.told = None
        prem = self.f.public.req("GET", "/openApi/swap/v2/quote/premiumIndex", auth=False) or []
        now = self.now()
        c = sorted((_f(p.get("lastFundingRate")), p.get("symbol", ""), int(_f(p.get("nextFundingTime"))), _f(p.get("fundingIntervalHours")))
                   for p in prem)
        c = [x for x in c if x[1].endswith("-USDT") and not x[1].startswith("NC") and x[0] <= -MIN_PCT / 100
             and 25_000 <= x[2] - now <= 75_000 and x[2] not in self.done]
        for rate, s, T, ih in c[:5]:
            if s in self.f.active: continue
            bid, ask = self.f._book(s)
            if not (bid > 0 and ask > 0) or (ask - bid) / bid * 100 > MAX_SPREAD: continue
            k = self.f._contracts().get(s)
            if not k: continue
            lot = _step(k.get("quantityPrecision", 0))
            need = max(TARGET_USD, _f(k.get("tradeMinUSDT")) * 1.2) / bid
            qty = _round(max(need, _f(k.get("tradeMinQuantity"))), lot, ROUND_UP)
            if qty * bid > MAX_USD: continue
            funding.BUSY.add(s)
            if not self.f._free(s): funding.BUSY.discard(s); continue
            self.done.add(T); self.f.active.add(s)
            self.log(f"{s}: фандинг {rate * 100:.3f}%, відкрию шорт на ~{qty * bid:.1f}$ у мить нарахування")
            th = threading.Thread(target=self._safe, args=(s, rate, T, ih, qty, k, keys), daemon=True, name=f"snap-{s}")
            th.start()
            return th
        return None

    def _safe(self, s, *a):
        try: self._trade(s, *a)
        except Exception as e: self.log(f"{s}: до входу не дійшло: {e}")
        finally: self.f.active.discard(s); funding.BUSY.discard(s)

    def _trade(self, s, rate, T, ih, qty, k, keys):
        f, tick, qp = self.f, _step(k.get("pricePrecision", 4)), max(0, int(k.get("quantityPrecision", 0)))
        api = BingX(keys["key"], keys["secret"], False)       # окреме, вже «прогріте» з'єднання
        api.offset_ms = int(self.offset)
        ps = f._side(api)
        api.req("POST", "/openApi/swap/v2/trade/marginType", {"symbol": s, "marginType": "ISOLATED"})
        api.req("POST", "/openApi/swap/v2/trade/leverage", {"symbol": s, "side": ps, "leverage": LEVER})
        self.wait(T - 10_000)
        self.sync(api)
        if not f._free(s): return
        if not self.on(): self.log(f"{s}: тест вимкнено — пропуск"); return
        bid, _ = f._book(s)
        if bid <= 0: self.log(f"{s}: немає ціни — пропуск"); return
        stop = _round(bid * (1 + STOP_PCT / 100), tick)
        order = {"symbol": s, "side": "SELL", "positionSide": ps, "type": "MARKET", "quantity": f"{qty:.{qp}f}",
                 "stopLoss": json.dumps({"type": "STOP_MARKET", "stopPrice": stop, "price": stop, "workingType": "MARK_PRICE"},
                                        separators=(",", ":"))}
        self.wait(T - 1500)
        api.req("GET", "/openApi/swap/v2/server/time", auth=False)       # з'єднання не має заснути перед ордером
        go = T + ARRIVE_MS - self.rtt / 2
        row = dict(time_utc=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"), symbol=s, funding_pct=round(rate * 100, 4),
                   interval_h=ih, rtt_ms=round(self.rtt), bid_before=bid, qty=qty)
        self.wait(go)
        sent = self.now()
        if sent - go > 1000: self.log(f"{s}: телефон запізнився на {sent - go:.0f} мс — пропуск"); return
        f._mark_open(s, qty)                 # до ордера: після збою шорт дозакриє recover()
        err, oid, sent = "", "", self.now()
        try:
            r = api.req("POST", "/openApi/swap/v2/trade/order", order) or {}
            r = r.get("order", r)
            oid = str(r.get("orderId") or r.get("orderID") or "")
        except BingXError as e: err = str(e)      # міг і виконатись (обрив зв'язку) — далі перевіряємо позицію
        row.update(sent_ms=round(sent - T), reply_ms=round(self.now() - T))
        if not err: self.wait(T + HOLD_S * 1000)
        try:
            rest = 0.0
            for _ in range(3):
                rest = min(f._pos_amt(api, s, ps), qty)
                if rest > 0: break
                time.sleep(0.7)
            cid = ""
            if rest > 0:
                o = {"symbol": s, "side": "BUY", "positionSide": ps, "type": "MARKET", "quantity": f"{rest:.{qp}f}"}
                if ps == "BOTH": o["reduceOnly"] = "true"
                r = api.req("POST", "/openApi/swap/v2/trade/order", o) or {}
                r = r.get("order", r)
                cid = str(r.get("orderId") or r.get("orderID") or "")
                row["close_ms"] = round(self.now() - T)
                time.sleep(1)
                if f._pos_amt(api, s, ps) > 0: raise BingXError("позиція лишилась")
            if cid or not err.startswith("HTTP"): f._mark_open(s, None)     # після обриву зв'язку ще раз перевірить recover()
            f._cancel(api, s)
        except Exception as e:
            f.log(f"‼️ ТЕСТ {s}: не закрито ({e}) — повторюю кожні 30 с"); f.tg(f"‼️ тест {s}: не закрито, перевір вручну ({e})")
            row.update(result="error", note=f"НЕ ЗАКРИТО: {err} {e}"[:200]); self.write(row); return
        if err and not cid:
            self.log(f"{s}: ордер не пройшов: {err}")
            row.update(result="error", note=err[:200]); self.write(row); return
        row["note"] = err[:200]
        try: self._result(api, s, T, oid, cid, qty, row)
        except Exception as e:
            self.log(f"{s}: угоду закрито, але історію не отримано: {e}")
            row.update(result="ok", note=f"без історії: {e}"[:200]); self.write(row)

    def _result(self, api, s, T, oid, cid, qty, row):
        def order(i):
            try:
                d = api.req("GET", "/openApi/swap/v2/trade/order", {"symbol": s, "orderId": i}) or {} if i else {}
                return d.get("order", d)
            except BingXError: return {}
        time.sleep(CHECK_S)                  # списання фандингу може з'явитися із затримкою
        a, b = order(oid), order(cid)
        entry, px, t_fill = _f(a.get("avgPrice")), _f(b.get("avgPrice")), _f(a.get("updateTime") or a.get("time"))
        inc = api.req("GET", "/openApi/swap/v2/user/income", {"symbol": s, "startTime": T - 5000, "limit": 100}) or []
        tot = lambda *k: sum(_f(x.get("income")) for x in inc if str(x.get("incomeType")).upper() in k)
        pnl, fee, fund = tot("REALIZED_PNL"), tot("TRADING_FEE", "FEE", "COMMISSION"), tot("FUNDING_FEE")
        if not fee: fee = -(abs(_f(a.get("commission"))) + abs(_f(b.get("commission"))))
        if not pnl and entry and px: pnl = (entry - px) * qty
        net, base = pnl + fee + fund, (entry or row["bid_before"]) * qty
        row.update(fill_ms=round(t_fill - T) if t_fill else "", entry=entry or "", exit=px or "", result="ok",
                   move_pct=round((entry - px) / entry * 100, 4) if entry and px else "", pnl_usdt=round(pnl, 5),
                   fee_usdt=round(fee, 5), funding_usdt=round(fund, 5), net_usdt=round(net, 5), net_pct=round(net / base * 100, 3))
        self.write(row)
        t = (f"{s}: виконано через {row['fill_ms']} мс, ціна {row['bid_before']} → вхід {entry:g} → вихід {px:g}, "
             f"фандинг {'СПИСАНО ' + format(fund, '.4f') + '$' if fund else 'не списано'}, нетто {row['net_pct']}%")
        self.log(t); self.f.tg("тест у мить: " + t)


def run_loop(f, stopped):
    s = Snap(f)
    while not stopped():
        try:
            if s.on() and 25 <= 3600 - s.now() / 1000 % 3600 <= 75:
                if not s.offset: s.sync(BingX("", "", False))
                s.tick(); time.sleep(9)
        except Exception as e: s.log(f"помилка відбору: {e}")
        time.sleep(1)


def stats(data_dir):
    try:
        with open(os.path.join(data_dir, "funding_snap.csv"), encoding="utf-8-sig") as fp: r = list(csv.DictReader(fp))
    except FileNotFoundError: return "Тест у мить нарахування: угод ще немає."
    ok = [x for x in r if x["result"] == "ok"]
    out = [f"Тест у мить нарахування: угод {len(ok)} з {MAX_FILLS}, помилок {len(r) - len(ok)}"]
    ok = [x for x in ok if x["net_pct"]]
    if ok:
        n = [_f(x["net_pct"]) for x in ok]
        out.append(f"фандинг списано: {sum(_f(x['funding_usdt']) != 0 for x in ok)} з {len(ok)}")
        out.append(f"середнє нетто {sum(n) / len(n):+.2f}%, у плюсі {sum(x > 0 for x in n) / len(n) * 100:.0f}%, разом {sum(_f(x['net_usdt']) for x in ok):+.3f}$")
    out += [f"остання помилка: {x['symbol']} {x['note']}" for x in r if x["result"] != "ok"][-1:]
    return "\n".join(out)
