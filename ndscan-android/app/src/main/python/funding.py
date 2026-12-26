"""
FUNDING — шорт перед негативним фандингом на BingX (окремий модуль, свій потік).

Торгує в режимах AUTO і FUNDING (strategy.py). Перед кожною цілою годиною бере premiumIndex. Кандидат: *-USDT (не NC*),
фандинг <= -THRESHOLD, нарахування раз на MIN_INTERVAL_H годин або рідше, медіанний оборот за 30 хв >= MIN_TURNOVER
USDT/хв; максимум N найсильніших. Монету з позицією чи ордерами пропускаємо.
За ENTER_SEC до нарахування — SELL MARKET на NOTIONAL USDT зі стопом на біржі, через EXIT_SEC після — закриття по ринку.
Перед входом фандинг перевіряється ще раз. Помилка — аварійне закриття.
Значення за замовчуванням — з тесту на 31 тис. нарахувань (12.2025–12.2026): зі стопом +0,35% на угоду без прослизання.
Журнал: funding_journal.csv (+ копія в Download/ndscan). Конфіг: funding.json (пише застосунок), ключі — bingx_keys.json.
Час — за сервером BingX (зсув годинника, синхронізація кожні 30 хв).
"""
import csv, json, os, statistics, threading, time, traceback
from datetime import datetime, timezone

import strategy
from bingx_trader import BingX, BingXError, _f, _round, _step

DEFAULTS = dict(record=True, snap=False, dry_run=True, notional_usdt=100.0, leverage=5, threshold_pct=0.3, min_interval_h=4.0,
                min_turnover=5000.0, stop_pct=5.0, enter_sec=300.0, exit_sec=180.0, max_per_funding=2)
LATE_SEC = 30       # телефон проспав вхід більше ніж на стільки — угоду пропускаємо
NOTE = "v2"         # позначка угод цієї стратегії в журналі (старі рядки — вхід за 5 с до нарахування)
FEE_PCT = 0.10
JOURNAL_HEAD = ["time_utc", "mode", "symbol", "interval_h", "funding_pct", "entry", "qty", "limits", "limit_src",
                "exit_how", "exit_px", "gross_pct", "net_pct", "note"]

BUSY = set()     # монети, де FUNDING зараз торгує реально; ndscan їх пропускає


def is_busy(sym): return sym in BUSY


class Funding:
    def __init__(self, data_dir, log, tg=None):
        self.tg = lambda t: tg("[FUNDING] " + t) if tg else None
        self.f_open = os.path.join(data_dir, "funding_open.json")   # незакриті реальні угоди — для добору після збою
        self.open_lock = threading.Lock()
        self.last_recover = 0.0
        self.dir = data_dir
        self.log = lambda *a: log("[FUNDING] " + " ".join(str(x) for x in a))
        self.cfg_path = os.path.join(data_dir, "funding.json")
        self.keys_path = os.path.join(data_dir, "bingx_keys.json")
        self.journal = os.path.join(data_dir, "funding_journal.csv")
        self.public = BingX("", "", False)
        self.api = None
        self.offset = 0
        self.synced = 0.0
        self.contracts, self.contracts_ts = {}, 0.0
        self.hedge = None
        self.planned = {}      # nextFundingTime -> set(symbol)
        self.active = set()
        self.cfg = dict(DEFAULTS)
        self._was_on = None
        self.reported = 0      # нарахування, про яке вже є підсумок відбору в лозі

    # ---- утиліти ----
    @staticmethod
    def _load(path, d):
        try:
            with open(path, encoding="utf-8-sig") as f: return json.load(f)
        except Exception: return d

    def load_cfg(self):
        c = dict(DEFAULTS)
        c.update({k: v for k, v in self._load(self.cfg_path, {}).items() if k in DEFAULTS})
        c["enter_sec"] = min(max(c["enter_sec"], 15), 3000)      # вікно відбору має вміщатись у годину
        c["exit_sec"] = min(max(c["exit_sec"], 1), 3000)
        c["stop_pct"] = min(max(c["stop_pct"], 1), 15)
        return c

    def now_ms(self): return int(time.time() * 1000) + self.offset

    def sync(self):
        best = None
        for _ in range(4):       # перший запит ще відкриває з'єднання й дає похибку — беремо найшвидший
            t0 = time.time()
            st = int(self.public.req("GET", "/openApi/swap/v2/server/time", auth=False)["serverTime"])
            t1 = time.time()
            if best is None or t1 - t0 < best[0]: best = (t1 - t0, st - (t0 + t1) / 2 * 1000)
        self.offset, self.synced = int(best[1]), time.time()
        if self.api: self.api.offset_ms = self.offset
        self.log(f"час сервера синхронізовано, зсув {self.offset} мс")

    def _api(self):
        keys = self._load(self.keys_path, {})
        if not (keys.get("key") and keys.get("secret")): return None
        if self.api is None or self.api.k != keys["key"] or self.api.demo != keys.get("demo", True):
            self.api = BingX(keys["key"], keys["secret"], keys.get("demo", True))
            self.api.offset_ms = self.offset
            self.hedge = None
        return self.api

    def _contracts(self):
        if time.time() - self.contracts_ts > 3600 or not self.contracts:
            d = self.public.req("GET", "/openApi/swap/v2/quote/contracts", auth=False) or []
            self.contracts = {c["symbol"]: c for c in d if c.get("symbol")}
            self.contracts_ts = time.time()
        return self.contracts

    def _write_journal(self, row):
        self.log("журнал: " + ", ".join(f"{k}={row.get(k, '')}" for k in JOURNAL_HEAD[2:]))
        new = not os.path.exists(self.journal)
        with open(self.journal, "a", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, JOURNAL_HEAD)
            if new: w.writeheader()
            w.writerow({k: row.get(k, "") for k in JOURNAL_HEAD})
        try:
            import pubsink; pubsink.csv_row("funding_journal.csv", JOURNAL_HEAD, row)
        except Exception: pass

    # ---- пошук кандидатів ----
    def scan(self):
        cfg = self.cfg
        lo, hi = cfg["enter_sec"] + 10, cfg["enter_sec"] + 60
        if not lo <= 3600 - self.now_ms() / 1000 % 3600 <= hi: return      # нарахування — лише на цілих годинах
        prem = self.public.req("GET", "/openApi/swap/v2/quote/premiumIndex", auth=False) or []
        now = self.now_ms()
        thr = cfg["threshold_pct"] / 100
        cands = []
        for p in prem if isinstance(prem, list) else [prem]:
            s = p.get("symbol", "")
            if not s.endswith("-USDT") or s.startswith("NC"): continue
            rate, nft = _f(p.get("lastFundingRate")), int(_f(p.get("nextFundingTime")))
            if rate <= -thr and lo <= (nft - now) / 1000 <= hi:
                cands.append((rate, s, nft, _f(p.get("fundingIntervalHours"))))
        for nft in [k for k in self.planned if k < now - 3600_000]: del self.planned[nft]
        slow = sorted(c for c in cands if c[3] >= cfg["min_interval_h"])
        hour = int(now // 3600_000)
        if hour != self.reported:
            self.reported = hour
            self.log(f"відбір: фандинг ≤ -{cfg['threshold_pct']:g}% у {len(cands)} монет, з них нарахування раз на "
                     f"{cfg['min_interval_h']:g}+ год — {len(slow)}")
        for rate, s, nft, ih in slow[:10]:
            got = self.planned.setdefault(nft, set())
            if len(got) >= int(cfg["max_per_funding"]): break
            if s in got or s in self.active: continue
            turn = self._turnover(s)
            if turn < cfg["min_turnover"]:
                self.log(f"{s}: фандинг {rate * 100:.3f}%, але оборот {turn:,.0f}$/хв — замало, пропуск"); continue
            if not cfg["dry_run"]: BUSY.add(s)      # спершу бронюємо, потім перевіряємо — щоб не зіткнутись з ndscan
            if not self._free(s):
                BUSY.discard(s); continue
            got.add(s)
            self.active.add(s)
            self.log(f"кандидат {s}: фандинг {rate * 100:.3f}% раз на {ih:g} год, оборот {turn:,.0f}$/хв, до нарахування {(nft - now) / 1000:.0f} с")
            threading.Thread(target=self._trade_safe, args=(s, rate, nft, ih, dict(cfg)), daemon=True, name=f"fund-{s}").start()

    def _turnover(self, s):
        """Медіанний оборот за хвилину (USDT) за останні 30 закритих хвилин."""
        try:
            d = self.public.req("GET", "/openApi/swap/v3/quote/klines", {"symbol": s, "interval": "1m", "limit": 31}, auth=False) or []
            ks = sorted(d, key=lambda k: int(k["time"]))[:-1]
            return statistics.median(_f(k["volume"]) * _f(k["close"]) for k in ks) if ks else 0.0
        except BingXError as e:
            self.log(f"{s}: оборот: {e}"); return 0.0

    def _free(self, s):
        """Немає позиції/ордерів на монеті (зокрема від ndscan)."""
        try:
            if self._ndscan_has(s): self.log(f"{s}: ndscan має позицію — пропуск"); return False
            api = self._api()
            if not api: return True
            pos = api.req("GET", "/openApi/swap/v2/user/positions", {"symbol": s}) or []
            if any(_f(x.get("positionAmt")) != 0 for x in pos):
                self.log(f"{s}: вже є позиція — пропуск"); return False
            o = api.req("GET", "/openApi/swap/v2/trade/openOrders", {"symbol": s}) or {}
            if (o.get("orders") if isinstance(o, dict) else o):
                self.log(f"{s}: є відкриті ордери — пропуск"); return False
            return True
        except BingXError as e:
            self.log(f"{s}: перевірка позицій: {e} — пропуск"); return False

    # ---- угода ----
    def _trade_safe(self, s, rate, nft, ih, cfg):
        try: self._trade(s, rate, nft, ih, cfg)
        except Exception:
            self.log(f"{s}: збій потоку угоди: " + traceback.format_exc().strip().splitlines()[-1])
        finally:
            self.active.discard(s)
            BUSY.discard(s)

    def _mark_open(self, s, qty):
        """qty=None — угоду закрито."""
        with self.open_lock:
            d = self._load(self.f_open, {})
            if qty is None: d.pop(s, None)
            else: d[s] = qty
            tmp = self.f_open + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fp: json.dump(d, fp)
            os.replace(tmp, self.f_open)

    def recover(self):
        """Закрити шорти FUNDING, що лишились після падіння застосунку або невдалого закриття."""
        for s, qty in list(self._load(self.f_open, {}).items()):
            if s in self.active: continue
            api = self._api()
            if not api: return
            if self._ndscan_has(s):
                self.log(f"{s}: незакрита угода FUNDING, але на монеті вже є позиція ndscan — перевір вручну")
                self.tg(f"‼️ {s}: перевір позицію вручну"); self._mark_open(s, None); continue
            try:
                ps = self._side(api)
                c = self._contracts().get(s) or {}
                if self._close_own(api, s, ps, qty, max(0, int(c.get("quantityPrecision", 0)))) is not None:
                    self.log(f"{s}: незакритий шорт до {qty:g} закрито по ринку"); self._cancel(api, s); self.tg(f"{s}: незакритий шорт закрито по ринку")
                self._mark_open(s, None)
            except Exception as e:
                self.log(f"‼️ {s}: не вдалося дозакрити ({e}) — повторю через 30 с")

    def _side(self, api):
        if self.hedge is None:
            dual = api.req("GET", "/openApi/swap/v1/positionSide/dual") or {}
            self.hedge = str(dual.get("dualSidePosition")).lower() == "true"
        return "SHORT" if self.hedge else "BOTH"

    def _ndscan_has(self, s): return s in self._load(os.path.join(self.dir, "trades.json"), {})

    def _wait_until(self, ms):
        while True:
            d = (ms - self.now_ms()) / 1000
            if d <= 0: return
            time.sleep(min(d, 0.5) if d > 0.05 else d)

    def _book(self, s):
        b = self.public.req("GET", "/openApi/swap/v2/quote/bookTicker", {"symbol": s}, auth=False) or {}
        b = b.get("book_ticker", b)
        return _f(b.get("bidPrice", b.get("bid_price"))), _f(b.get("askPrice", b.get("ask_price")))

    def _trade(self, s, rate, nft, ih, cfg):
        dry = bool(cfg["dry_run"])
        api = self._api()
        if not dry and not api:
            self.log(f"{s}: немає ключів BingX — пропуск"); return
        c = self._contracts().get(s)
        if not c: self.log(f"{s}: немає контракту — пропуск"); return
        lot, tick = _step(c.get("quantityPrecision", 0)), _step(c.get("pricePrecision", 4))
        qp = max(0, int(c.get("quantityPrecision", 0)))
        fmt = lambda q: f"{q:.{qp}f}"
        ps = "SHORT"
        if not dry:
            ps = self._side(api)
            try: api.req("POST", "/openApi/swap/v2/trade/marginType", {"symbol": s, "marginType": "ISOLATED"})
            except BingXError as e: self.log(f"{s}: ізольовану маржу не встановлено ({e}) — продовжую")
            try: api.req("POST", "/openApi/swap/v2/trade/leverage", {"symbol": s, "side": ps, "leverage": int(cfg["leverage"])})
            except BingXError as e: self.log(f"{s}: плече не встановлено ({e}) — продовжую")

        t_in, end = nft - cfg["enter_sec"] * 1000, nft + cfg["exit_sec"] * 1000
        self._wait_until(t_in - 3000)
        if not dry and not self._free(s): return      # ndscan або користувач могли встигнути зайти
        p = self.public.req("GET", "/openApi/swap/v2/quote/premiumIndex", {"symbol": s}, auth=False) or {}
        if isinstance(p, list): p = p[0] if p else {}
        rate = _f(p.get("lastFundingRate"))
        if rate > -cfg["threshold_pct"] / 100 or int(_f(p.get("nextFundingTime"))) != nft:
            self.log(f"{s}: фандинг уже {rate * 100:.3f}% — пропуск"); return
        self._wait_until(t_in)
        if self.now_ms() - t_in > LATE_SEC * 1000: self.log(f"{s}: запізнився зі входом — пропуск"); return
        if strategy.mode(self.dir) == "NDSCAN": self.log(f"{s}: режим змінено на NDSCAN — пропуск"); return
        if not dry and self.load_cfg()["dry_run"]: self.log(f"{s}: реальні угоди вимкнено — пропуск"); return
        bid, _ = self._book(s)
        if bid <= 0: self.log(f"{s}: немає ціни — пропуск"); return
        qty = _round(cfg["notional_usdt"] / bid, lot)
        if qty <= 0 or qty < _f(c.get("tradeMinQuantity")) or qty * bid < _f(c.get("tradeMinUSDT")):
            self.log(f"{s}: {cfg['notional_usdt']:g}$ менше мін. лоту — пропуск"); return
        stop = _round(bid * (1 + cfg["stop_pct"] / 100), tick)
        row = dict(time_utc=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"), mode="DRY" if dry else "DEMO" if api.demo else "LIVE", symbol=s,
                   interval_h=ih, funding_pct=round(rate * 100, 4), qty=qty, limits=stop, limit_src="стоп", note=NOTE)
        plan = f"{s} {fmt(qty)} @~{bid} (~{qty * bid:.0f}$, фандинг {rate * 100:.3f}%), стоп {stop}, вихід через {cfg['exit_sec']:g} с після нарахування"

        if dry:
            self.log("[DRY] ШОРТ " + plan)
            how, px, t_out = "market", 0.0, end
            while self.now_ms() < end:
                time.sleep(min(2, max(0.05, (end - self.now_ms()) / 1000)))
                try: _, ask = self._book(s)
                except BingXError: continue
                if ask >= stop: how, px, t_out = "stop", ask, self.now_ms(); break
            if how == "market": _, px = self._book(s)
            self._finish(row, bid, how, px, abs(rate) if t_out >= nft else 0.0)
            return

        # ---- LIVE ----
        self._mark_open(s, qty)          # до ордера: якщо застосунок впаде, після старту шорт буде закрито
        try:
            t0 = self.now_ms()
            r = api.req("POST", "/openApi/swap/v2/trade/order", {
                "symbol": s, "side": "SELL", "positionSide": ps, "type": "MARKET", "quantity": fmt(qty),
                "stopLoss": json.dumps({"type": "STOP_MARKET", "stopPrice": stop, "price": stop, "workingType": "MARK_PRICE"},
                                       separators=(",", ":"))}) or {}
            r = r.get("order", r)
            entry = _f(r.get("avgPrice"))
            if not entry:
                time.sleep(0.5)
                got = self._order_fills(api, s, [str(r.get("orderId") or r.get("orderID") or "")])
                entry = got[0][1] if got else bid
            self.log("✅ ШОРТ " + plan + f", ціна входу {entry}"); self.tg(f"шорт {plan}")
            how, px, t_out, seen = "market", 0.0, end, False
            while self.now_ms() < end:
                time.sleep(min(2, max(0.05, (end - self.now_ms()) / 1000)))
                try: amt = self._pos_amt(api, s, ps)
                except BingXError: continue
                if amt > 0: seen = True
                elif seen or self.now_ms() - t0 > 20_000:      # спрацював стоп або закрито вручну
                    how, t_out = "stop", self.now_ms(); break
            if how == "stop":
                px = self._realized_exit(api, s, entry, qty, t0)
            else:
                px = self._close_own(api, s, ps, qty, qp)
                if px is None: how, px = "stop", self._realized_exit(api, s, entry, qty, t0)
            self._mark_open(s, None)
            self._cancel(api, s, stop)         # стоп уже не потрібен; скасовуємо після закриття, щоб не лишитись без захисту
            self._finish(row, entry, how, px, abs(rate) if t_out >= nft else 0.0)
            self.tg(f"{s}: закрито ({'стоп або вручну' if how == 'stop' else 'за часом'}), нетто {row['net_pct']}%")
        except Exception as e:
            self.log(f"⚠️ {s}: помилка в угоді: {e} — закриваю по ринку")
            try:
                self._close_own(api, s, ps, qty, qp)
                self._mark_open(s, None)
                self._cancel(api, s, stop)
                self.log(f"{s}: аварійно закрито"); self.tg(f"⚠️ {s}: помилка ({e}), позиції немає")
                row.update(exit_how="emergency", note=f"{NOTE} {e}"[:200]); self._write_journal(row)
            except Exception as e2:
                self.log(f"‼️‼️ FUNDING {s}: НЕ ЗАКРИТО, перевір вручну! ({e2})")
                self.tg(f"‼️ {s}: НЕ ЗАКРИТО, перевір вручну! Бот повторюватиме закриття кожні 30 с. ({e2})")
                row.update(exit_how="NOT_CLOSED", note=f"{NOTE} {e} / {e2}"[:200]); self._write_journal(row)

    def _realized_exit(self, api, s, entry, qty, t0):
        """Середня ціна виходу з реалізованого PnL, коли позицію закрив стоп. 0 — невідомо."""
        time.sleep(1)
        try:
            inc = api.req("GET", "/openApi/swap/v2/user/income", {
                "symbol": s, "incomeType": "REALIZED_PNL", "startTime": int(t0) - 1000, "limit": 100}) or []
            return entry - sum(_f(x.get("income")) for x in inc) / qty if inc else 0.0
        except BingXError as e:
            self.log(f"{s}: історія PnL: {e}"); return 0.0

    def _pos_amt(self, api, s, ps):
        tot = 0.0
        for p in api.req("GET", "/openApi/swap/v2/user/positions", {"symbol": s}) or []:
            if p.get("symbol") != s: continue
            if ps == "SHORT" and p.get("positionSide") not in ("SHORT", None): continue
            tot += abs(_f(p.get("positionAmt")))
        return tot

    def _close_own(self, api, s, ps, qty, qp):
        """Закрити свій обсяг; чуже на цій монеті (інший бот, ручна угода) лишається. None — закривати вже нічого."""
        amt = self._pos_amt(api, s, ps)
        rest = min(amt, qty)
        if rest <= 0: return None
        px = self._market_close(api, s, ps, rest, qp)
        other = amt - rest + 1e-9
        if self._pos_amt(api, s, ps) > other:
            time.sleep(1)
            if self._pos_amt(api, s, ps) > other: raise BingXError("позиція лишилась після закриття")
        return px

    def _cancel(self, api, s, stop=None):
        """Прибрати свій стоп. Якщо на монеті є чужа позиція — лише його, щоб не зняти чужий захист."""
        try:
            pos = api.req("GET", "/openApi/swap/v2/user/positions", {"symbol": s}) or []
            if not any(x.get("symbol") == s and _f(x.get("positionAmt")) != 0 for x in pos):
                api.req("DELETE", "/openApi/swap/v2/trade/allOpenOrders", {"symbol": s}); return
            o = api.req("GET", "/openApi/swap/v2/trade/openOrders", {"symbol": s}) or {}
            mine = [x for x in ((o.get("orders") or []) if isinstance(o, dict) else o)
                    if stop and x.get("side") == "BUY" and "STOP" in str(x.get("type")) and abs(_f(x.get("stopPrice")) / stop - 1) < 1e-6]
            for x in mine: api.req("DELETE", "/openApi/swap/v2/trade/order", {"symbol": s, "orderId": x.get("orderId")})
            if not mine: self.log(f"{s}: на монеті є інша позиція, ордери не чіпаю — перевір стоп вручну")
        except BingXError as e: self.log(f"{s}: скасування ордерів: {e}")

    def _market_close(self, api, s, ps, q, qp):
        o = {"symbol": s, "side": "BUY", "positionSide": ps, "type": "MARKET", "quantity": f"{q:.{qp}f}"}
        if ps == "BOTH": o["reduceOnly"] = "true"
        r = api.req("POST", "/openApi/swap/v2/trade/order", o) or {}
        r = r.get("order", r)
        px = _f(r.get("avgPrice"))
        if not px:
            oid = r.get("orderId") or r.get("orderID")
            time.sleep(0.5)
            got = self._order_fills(api, s, [str(oid)]) if oid else []
            px = got[0][1] if got else 0.0
        return px

    def _order_fills(self, api, s, ids):
        out = []
        for oid in ids:
            if not oid: continue
            try:
                d = api.req("GET", "/openApi/swap/v2/trade/order", {"symbol": s, "orderId": oid}) or {}
                d = d.get("order", d)
                q, px = _f(d.get("executedQty")), _f(d.get("avgPrice"))
                if q > 0 and px > 0: out.append((q, px))
            except BingXError: pass
        return out

    def _finish(self, row, entry, how, px, f):
        gross = round((entry - px) / entry * 100, 4) if px > 0 else ""
        net = round(gross - f * 100 - FEE_PCT, 4) if gross != "" else ""
        row.update(entry=entry, exit_how=how, exit_px=round(px, 10) if px > 0 else "", gross_pct=gross, net_pct=net)
        self.log(f"💰 {row['symbol']} закрито ({how}) @ {row['exit_px']}: рух {gross}%, нетто {net}%")
        self._write_journal(row)

    # ---- цикл ----
    def run(self, stopped):
        last_scan = 0.0
        while not stopped():
            self.cfg = self.load_cfg()
            c, m = self.cfg, strategy.mode(self.dir)
            on = m != "NDSCAN"
            state = (m, tuple(sorted(c.items())))
            if state != self._was_on:
                self._was_on = state
                self.log(f"режим {m}: " + (
                    f"{'СУХИЙ (без реальних ордерів)' if c['dry_run'] else 'РЕАЛЬНА торгівля'}, {c['notional_usdt']:g}$ x{c['leverage']}, "
                    f"фандинг ≤ -{c['threshold_pct']:g}% раз на {c['min_interval_h']:g}+ год, оборот ≥{c['min_turnover']:,.0f}$/хв, "
                    f"вхід за {c['enter_sec']:g} с, вихід +{c['exit_sec']:g} с, стоп {c['stop_pct']:g}%, "
                    f"макс {c['max_per_funding']} на нарахування" if on else "FUNDING не торгує"))
            if time.time() - self.last_recover >= 30:   # навіть коли FUNDING вимкнено
                self.last_recover = time.time()
                try: self.recover()
                except Exception as e: self.log(f"добір незакритих: {e}")
            if not on:
                time.sleep(2); continue
            try:
                if time.time() - self.synced > 1800: self.sync()
                if time.time() - last_scan >= 10:
                    last_scan = time.time()
                    self.scan()
            except Exception as e:
                self.log(f"помилка сканування: {e}")
            time.sleep(1)


def run_loop(data_dir, log, stopped, tg=None):
    f = Funding(data_dir, log, tg)
    import funding_rec      # запис цін працює окремо від торгівлі, навіть коли FUNDING вимкнено
    threading.Thread(target=funding_rec.run_loop, args=(data_dir, log, stopped, lambda: bool(f.load_cfg()["record"])),
                     daemon=True, name="funding-rec").start()
    import funding_snap     # тест входу в мить нарахування: вмикається окремо, мінімальний лот
    threading.Thread(target=funding_snap.run_loop, args=(f, stopped), daemon=True, name="funding-snap").start()
    f.run(stopped)


def stats(data_dir):
    path = os.path.join(data_dir, "funding_journal.csv")
    try:
        with open(path, encoding="utf-8-sig") as f: rows = list(csv.DictReader(f))
    except FileNotFoundError:
        return "FUNDING: угод ще немає."
    out = []
    for mode in ("LIVE", "DEMO", "DRY"):
        nets = []
        for r in rows:
            if r.get("mode") != mode or not str(r.get("note", "")).startswith(NOTE): continue
            try: nets.append(float(r["net_pct"]))
            except (TypeError, ValueError): pass
        if not nets: continue
        win = sum(n > 0 for n in nets)
        out.append(f"{dict(LIVE='РЕАЛ', DEMO='ДЕМО', DRY='СУХИЙ')[mode]}: угод {len(nets)}, у плюсі {win / len(nets) * 100:.0f}%, "
                   f"середнє нетто {statistics.mean(nets):+.3f}%, медіана {statistics.median(nets):+.3f}%")
    bad = sum(r.get("exit_how") in ("NOT_CLOSED", "emergency") for r in rows)
    if bad: out.append(f"аварійних / незакритих: {bad}")
    return "\n".join(out) or "FUNDING: угод з результатом ще немає."
