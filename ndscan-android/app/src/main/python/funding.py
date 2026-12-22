"""
FUNDING — шорт перед сильно негативним фандингом на BingX (окремий модуль, свій потік).

Кожні 10 с: premiumIndex (усі пари) + ticker (24h quoteVolume). Кандидат: *-USDT (не NC*),
lastFundingRate <= -поріг, quoteVolume >= мін. обсяг, до nextFundingTime 15..60 с. На одне нарахування —
максимум N кандидатів із найсильнішим фандингом. Монету, де вже є позиція чи ордери, пропускаємо.
За ENTER_SEC до нарахування — SELL MARKET на NOTIONAL USDT, одразу 3 BUY LIMIT reduce-only по 1/3
(щільність у бідах або 1.2/1.3/1.4× фандингу). До нарахування + EXIT_SEC щосекунди перевіряємо позицію;
не закрилась — скасувати ордери і закрити залишок по ринку. Помилка — аварійне закриття.
Журнал: funding_journal.csv (+ копія в Download/ndscan). Конфіг: funding.json (пише застосунок), ключі — bingx_keys.json.
Час — за сервером BingX (зсув годинника, синхронізація кожні 30 хв).
"""
import csv, json, os, statistics, threading, time, traceback
from datetime import datetime, timezone
from decimal import ROUND_DOWN

from bingx_trader import BingX, BingXError, _f, _round, _step

DEFAULTS = dict(record=True, enabled=False, dry_run=True, notional_usdt=100.0, leverage=5, threshold_pct=0.9,
                min_volume_usdt=1_000_000.0, enter_sec=5.0, exit_sec=60.0, max_per_funding=2)
FEE_PCT = 0.07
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

    # ---- утиліти ----
    @staticmethod
    def _load(path, d):
        try:
            with open(path, encoding="utf-8-sig") as f: return json.load(f)
        except Exception: return d

    def load_cfg(self):
        c = dict(DEFAULTS)
        c.update({k: v for k, v in self._load(self.cfg_path, {}).items() if k in DEFAULTS})
        return c

    def now_ms(self): return int(time.time() * 1000) + self.offset

    def sync(self):
        t0 = time.time()
        st = int(self.public.req("GET", "/openApi/swap/v2/server/time", auth=False)["serverTime"])
        t1 = time.time()
        self.offset = int(st - (t0 + t1) / 2 * 1000)
        self.synced = t1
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
        prem = self.public.req("GET", "/openApi/swap/v2/quote/premiumIndex", auth=False) or []
        tick = self.public.req("GET", "/openApi/swap/v2/quote/ticker", auth=False) or []
        vol = {t.get("symbol"): _f(t.get("quoteVolume")) for t in (tick if isinstance(tick, list) else [tick])}
        now = self.now_ms()
        thr = cfg["threshold_pct"] / 100
        cands = []
        for p in prem if isinstance(prem, list) else [prem]:
            s = p.get("symbol", "")
            if not s.endswith("-USDT") or s.startswith("NC"): continue
            rate, nft = _f(p.get("lastFundingRate")), int(_f(p.get("nextFundingTime")))
            if rate > -thr or vol.get(s, 0) < cfg["min_volume_usdt"]: continue
            left = (nft - now) / 1000
            if 15 <= left <= 60:
                cands.append((rate, s, nft, vol.get(s, 0)))
        for nft in [k for k in self.planned if k < now - 3600_000]: del self.planned[nft]
        cands.sort()
        for rate, s, nft, v in cands:
            got = self.planned.setdefault(nft, set())
            if s in got or s in self.active: continue
            if len(got) >= int(cfg["max_per_funding"]): break
            if not cfg["dry_run"]: BUSY.add(s)      # спершу бронюємо, потім перевіряємо — щоб не зіткнутись з ndscan
            if not self._free(s):
                BUSY.discard(s); continue
            got.add(s)
            self.active.add(s)
            self.log(f"кандидат {s}: фандинг {rate * 100:.3f}%, обсяг 24h {v / 1e6:.1f}M, до нарахування {(nft - now) / 1000:.0f} с")
            threading.Thread(target=self._trade_safe, args=(s, rate, nft, dict(cfg)), daemon=True, name=f"fund-{s}").start()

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
    def _trade_safe(self, s, rate, nft, cfg):
        try: self._trade(s, rate, nft, cfg)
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
                rest = min(self._pos_amt(api, s, ps), qty)
                if rest > 0:
                    self._cancel(api, s)
                    c = self._contracts().get(s) or {}
                    self._market_close(api, s, ps, rest, max(0, int(c.get("quantityPrecision", 0))))
                    if self._pos_amt(api, s, ps) > 0: raise BingXError("позиція лишилась")
                    self.log(f"{s}: незакритий шорт {rest:g} закрито по ринку"); self.tg(f"{s}: незакритий шорт закрито по ринку")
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

    def _interval_h(self, s, nft):
        try:
            h = self.public.req("GET", "/openApi/swap/v2/quote/fundingRate", {"symbol": s, "limit": 3}, auth=False) or []
            ts = sorted(int(_f(x.get("fundingTime"))) for x in h)
            if len(ts) >= 2: return round((ts[-1] - ts[-2]) / 3600_000, 2)
        except Exception: pass
        return ""

    def _limits(self, s, entry, f, tick):
        """Ціни трьох BUY LIMIT: щільність у бідах у зоні або 1.2/1.3/1.4× фандингу."""
        near, far = entry * (1 - f - 0.0025), entry * (1 - 2.2 * f)
        try:
            d = self.public.req("GET", "/openApi/swap/v2/quote/depth", {"symbol": s, "limit": 100}, auth=False) or {}
            bids = sorted(((_f(p), _f(q)) for p, q in (d.get("bids") or [])), reverse=True)
            usd = [p * q for p, q in bids]
            med = statistics.median(usd) if usd else 0
            for (p, q), u in zip(bids, usd):
                if far <= p <= near and med > 0 and u >= 3 * med:
                    return [_round(p * k, tick) for k in (1.0015, 1.0010, 1.0005)], f"щільність {p} ({u:,.0f}$ ≥3×мед {med:,.0f}$)"
        except Exception as e:
            self.log(f"{s}: стакан: {e}")
        return [_round(entry * (1 - k * f), tick) for k in (1.2, 1.3, 1.4)], "fallback 1.2/1.3/1.4×фандингу"

    def _trade(self, s, rate, nft, cfg):
        dry = bool(cfg["dry_run"])
        mode = "DRY" if dry else "LIVE"
        api = self._api()
        if not dry and not api:
            self.log(f"{s}: немає ключів BingX — пропуск"); return
        c = self._contracts().get(s)
        if not c: self.log(f"{s}: немає контракту — пропуск"); return
        lot, tick = _step(c.get("quantityPrecision", 0)), _step(c.get("pricePrecision", 4))
        qp = max(0, int(c.get("quantityPrecision", 0)))
        f = abs(rate)
        interval = self._interval_h(s, nft)
        if not dry:
            ps = self._side(api)
            try: api.req("POST", "/openApi/swap/v2/trade/marginType", {"symbol": s, "marginType": "ISOLATED"})
            except BingXError as e: self.log(f"{s}: ізольовану маржу не встановлено ({e}) — продовжую")
            try: api.req("POST", "/openApi/swap/v2/trade/leverage", {"symbol": s, "side": ps, "leverage": int(cfg["leverage"])})
            except BingXError as e: self.log(f"{s}: плече не встановлено ({e}) — продовжую")
        else:
            ps = "SHORT"

        if not dry:      # ndscan міг встигнути зайти між скануванням і бронюванням
            self._wait_until(nft - (cfg["enter_sec"] + 3) * 1000)
            if not self._free(s): return
        self._wait_until(nft - cfg["enter_sec"] * 1000)
        row = dict(time_utc=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"), mode=mode, symbol=s,
                   interval_h=interval, funding_pct=round(rate * 100, 4))
        bt = self.public.req("GET", "/openApi/swap/v2/quote/bookTicker", {"symbol": s}, auth=False) or {}
        bt = bt.get("book_ticker", bt)
        bid = _f(bt.get("bidPrice", bt.get("bid_price")))
        if bid <= 0: self.log(f"{s}: немає ціни — пропуск"); return
        qty = _round(cfg["notional_usdt"] / bid, lot)
        if qty <= 0 or qty < _f(c.get("tradeMinQuantity")):
            self.log(f"{s}: {cfg['notional_usdt']}$ менше мін. лоту — пропуск"); return
        fmt = lambda q: f"{q:.{qp}f}"
        parts = [_round(qty / 3, lot), _round(qty / 3, lot)]
        parts.append(_round(qty - parts[0] - parts[1], lot))
        if parts[0] < _f(c.get("tradeMinQuantity")) or parts[0] * bid * 0.95 < _f(c.get("tradeMinUSDT")):
            parts = [0.0, 0.0, qty]      # третина менша за мін. лот — один ліміт на весь обсяг

        if dry:
            entry = bid
            prices, src = self._limits(s, entry, f, tick)
            self.log(f"[DRY] SELL MARKET {s} {fmt(qty)} @~{entry} (фандинг {rate * 100:.3f}%), "
                     f"BUY LIMIT {prices} по {[fmt(x) for x in parts]} — {src}")
            filled = [False] * 3
            end = nft + cfg["exit_sec"] * 1000
            while self.now_ms() < end and not all(filled):
                time.sleep(1)
                try:
                    b2 = self.public.req("GET", "/openApi/swap/v2/quote/bookTicker", {"symbol": s}, auth=False) or {}
                    b2 = b2.get("book_ticker", b2)
                    ask = _f(b2.get("askPrice", b2.get("ask_price")))
                    for i, pr in enumerate(prices):
                        if ask and ask <= pr: filled[i] = True
                except Exception: pass
            fills = [(parts[i], prices[i]) for i in range(3) if filled[i]]
            how = "limits"
            if not all(filled):
                b2 = self.public.req("GET", "/openApi/swap/v2/quote/bookTicker", {"symbol": s}, auth=False) or {}
                b2 = b2.get("book_ticker", b2)
                rest = sum(parts[i] for i in range(3) if not filled[i])
                fills.append((rest, _f(b2.get("askPrice", b2.get("ask_price")))))
                how = "market" if not any(filled) else "limits+market"
            self._finish(row, entry, qty, prices, src, how, fills, f)
            return

        # ---- LIVE ----
        lim_ids = []
        self._mark_open(s, qty)          # до ордера: якщо застосунок впаде, після старту шорт буде закрито
        try:
            o = {"symbol": s, "side": "SELL", "positionSide": ps, "type": "MARKET", "quantity": fmt(qty)}
            r = api.req("POST", "/openApi/swap/v2/trade/order", o) or {}
            r = r.get("order", r)
            entry = _f(r.get("avgPrice")) or bid
            if not _f(r.get("avgPrice")):
                for p in api.req("GET", "/openApi/swap/v2/user/positions", {"symbol": s}) or []:
                    if _f(p.get("positionAmt")) != 0 and _f(p.get("avgPrice")): entry = _f(p.get("avgPrice"))
            prices, src = self._limits(s, entry, f, tick)
            self.log(f"✅ SELL MARKET {s} {fmt(qty)} @~{entry} (фандинг {rate * 100:.3f}%) | ліміти {prices} — {src}")
            for q, pr in zip(parts, prices):
                if q <= 0: continue
                lo = {"symbol": s, "side": "BUY", "positionSide": ps, "type": "LIMIT", "quantity": fmt(q), "price": pr}
                if ps == "BOTH": lo["reduceOnly"] = "true"
                lr = api.req("POST", "/openApi/swap/v2/trade/order", lo) or {}
                lr = lr.get("order", lr)
                lim_ids.append(str(lr.get("orderId") or lr.get("orderID") or ""))

            end = nft + cfg["exit_sec"] * 1000
            closed = False
            while self.now_ms() < end:
                time.sleep(1)
                try:
                    if self._pos_amt(api, s, ps) == 0: closed = True; break
                except BingXError: pass
            fills = self._order_fills(api, s, lim_ids)
            how = "limits"
            if not closed:
                self._cancel(api, s)
                rest = self._pos_amt(api, s, ps)
                if rest > 0:
                    px = self._market_close(api, s, ps, rest, qp)
                    fills.append((rest, px))
                    how = "market" if not any(q for q, _ in fills[:-1]) else "limits+market"
                if self._pos_amt(api, s, ps) > 0: raise BingXError("позиція лишилась після закриття")
            self._mark_open(s, None)
            self._finish(row, entry, qty, prices, src, how, fills, f)
            self.tg(f"{s}: угоду закрито ({how}), нетто {row['net_pct']}%")
        except Exception as e:
            self.log(f"⚠️ {s}: помилка в угоді: {e} — скасовую ордери і закриваю по ринку")
            try:
                self._cancel(api, s)
                rest = self._pos_amt(api, s, ps)
                if rest > 0: self._market_close(api, s, ps, rest, qp)
                if self._pos_amt(api, s, ps) > 0: raise BingXError("позиція лишилась")
                self._mark_open(s, None)
                self.log(f"{s}: аварійно закрито"); self.tg(f"⚠️ {s}: помилка ({e}), аварійно закрито")
                row.update(exit_how="emergency", note=str(e)[:200]); self._write_journal(row)
            except Exception as e2:
                self.log(f"‼️‼️ FUNDING {s}: НЕ ЗАКРИТО, перевір вручну! ({e2})")
                self.tg(f"‼️ {s}: НЕ ЗАКРИТО, перевір вручну! Бот повторюватиме закриття кожні 30 с. ({e2})")
                row.update(exit_how="NOT_CLOSED", note=f"{e} / {e2}"[:200]); self._write_journal(row)

    def _pos_amt(self, api, s, ps):
        tot = 0.0
        for p in api.req("GET", "/openApi/swap/v2/user/positions", {"symbol": s}) or []:
            if p.get("symbol") != s: continue
            if ps == "SHORT" and p.get("positionSide") not in ("SHORT", None): continue
            tot += abs(_f(p.get("positionAmt")))
        return tot

    def _cancel(self, api, s):
        try: api.req("DELETE", "/openApi/swap/v2/trade/allOpenOrders", {"symbol": s})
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

    def _finish(self, row, entry, qty, prices, src, how, fills, f):
        fq = sum(q for q, _ in fills)
        exit_px = sum(q * p for q, p in fills) / fq if fq and all(p > 0 for _, p in fills) else 0
        gross = (entry - exit_px) / entry * 100 if exit_px else ""
        net = round(gross - f * 100 - FEE_PCT, 4) if gross != "" else ""
        row.update(entry=entry, qty=qty, limits=" ".join(str(x) for x in prices), limit_src=src, exit_how=how,
                   exit_px=round(exit_px, 10) if exit_px else "", gross_pct=round(gross, 4) if gross != "" else "", net_pct=net)
        self.log(f"💰 {row['symbol']} закрито ({how}) @ {row['exit_px']}: gross {row['gross_pct']}%, нетто {net}%")
        self._write_journal(row)

    # ---- цикл ----
    def run(self, stopped):
        last_scan = 0.0
        while not stopped():
            self.cfg = self.load_cfg()
            on = bool(self.cfg["enabled"])
            if on != self._was_on:
                self._was_on = on
                c = self.cfg
                self.log(("УВІМКНЕНО" if on else "вимкнено") + (
                    f": {'СУХИЙ режим' if c['dry_run'] else 'РЕАЛЬНА торгівля'}, {c['notional_usdt']:g}$ x{c['leverage']}, "
                    f"поріг -{c['threshold_pct']}%, обсяг ≥{c['min_volume_usdt']:,.0f}$, вхід за {c['enter_sec']:g} с, "
                    f"вихід +{c['exit_sec']:g} с, макс {c['max_per_funding']} на нарахування" if on else ""))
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
    f.run(stopped)


def stats(data_dir):
    path = os.path.join(data_dir, "funding_journal.csv")
    try:
        with open(path, encoding="utf-8-sig") as f: rows = list(csv.DictReader(f))
    except FileNotFoundError:
        return "FUNDING: угод ще немає."
    out = []
    for mode in ("LIVE", "DRY"):
        nets = []
        for r in rows:
            if r.get("mode") != mode: continue
            try: nets.append(float(r["net_pct"]))
            except (TypeError, ValueError): pass
        if not nets: continue
        win = sum(n > 0 for n in nets)
        out.append(f"{'РЕАЛ' if mode == 'LIVE' else 'СУХИЙ'}: угод {len(nets)}, у плюсі {win / len(nets) * 100:.0f}%, "
                   f"середнє нетто {statistics.mean(nets):+.3f}%, медіана {statistics.median(nets):+.3f}%")
    bad = sum(r.get("exit_how") in ("NOT_CLOSED", "emergency") for r in rows)
    if bad: out.append(f"аварійних / незакритих: {bad}")
    return "\n".join(out) or "FUNDING: угод з результатом ще немає."
