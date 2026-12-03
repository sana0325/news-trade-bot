"""
NFP Gold — торгівля XAUT-USDT (BingX USDT-M perpetual) на виході US Non-Farm Payrolls.

Логіка (перевірена бектестом, НЕ змінювати):
  T = 08:30 America/New_York у дату з nfp_dates.
  REF = остання ціна угоди на T-2s; P = остання ціна на T+3s.
  |P-REF| < threshold_usd -> skip.  P>REF -> MARKET BUY, P<REF -> MARKET SELL.
  Обсяг (T-10хв і T-2s): min(qty_main, вільна_маржа*плече/ціна/1.10, max_qty), вниз до кроку лота.
    sizing=ladder: qty_main = база_драбинки*margin_pct*плече/ціна (як у ndscan, стан у nfp_ladder.json);
    sizing=risk:   qty_main = баланс*risk_pct/100/risk_per_oz_usd.
  Одразу після входу — аварійний STOP_MARKET на emergency_sl_usd проти позиції від фактичної ціни входу.
  T+60s — закрити MARKET (reduceOnly / positionSide) і зняти стоп.
  Будь-яка помилка після входу -> закрити позицію по ринку і зняти всі ордери по символу.

Ціни — WebSocket потоку угод (wss://open-api-swap.bingx.com/swap-market, <symbol>@trade, gzip, Ping->Pong).
Час — за сервером BingX (GET /openApi/swap/v2/server/time), зсув синхронізується на старті і кожні 5 хв.
Клієнт біржі, підпис, лог і Telegram — існуючі (bingx_trader.BingX, ndscan.log/tg через runner).

Конфіг: nfp_gold.json у теці даних (пише застосунок з Налаштувань), ключі — bingx_keys.json.
Журнал: nfp_journal.csv. Тест: файл nfp_test_request у теці даних (кнопка в застосунку) або
`python nfp_gold.py --test --dir <тека>` — «реліз через 60 с», завжди dry_run.
"""
import csv, gzip, json, math, os, threading, time, uuid
from collections import deque
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import requests

from bingx_trader import BingX, BingXError, _f, ladder_eval

WS_URL = "wss://open-api-swap.bingx.com/swap-market"
NY = ZoneInfo("America/New_York")
KYIV = ZoneInfo("Europe/Kyiv")

DEFAULTS = {
    "enabled": True, "symbol": "XAUT-USDT", "leverage": 20, "margin": "ISOLATED",
    "sizing": "ladder",            # ladder — драбинка як у ndscan; risk — від ризику risk_pct
    "margin_pct": 0.45, "ladder_steps": [100, 140, 200, 280, 400, 560, 800, 1100], "step_down_dd_pct": 20.0,
    "risk_pct": 3.0, "risk_per_oz_usd": 27, "max_qty": 2,
    "ref_before_s": 2, "decide_after_s": 3, "threshold_usd": 3.0, "emergency_sl_usd": 25, "exit_after_s": 60,
    "nfp_dates": ["2026-12-04", "2027-01-08", "2027-02-05", "2027-03-05"],
    "dry_run": True,
}
PREP_BEFORE_S = 600
RESYNC_S = 300
JOURNAL_HEAD = ["date", "ref", "price_t3", "move", "side", "entry_fill", "sl_price", "exit_fill",
                "entry_slippage", "pnl_usd", "fees", "status"]


def release_ms(date_str):
    """08:30 Нью-Йорка в дату date_str -> epoch ms (DST враховується zoneinfo)."""
    y, m, d = map(int, date_str.split("-"))
    return int(datetime(y, m, d, 8, 30, tzinfo=NY).timestamp() * 1000)


def fmt_ms(ms, tz=KYIV):
    return datetime.fromtimestamp(ms / 1000, tz).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


# ---------------- годинник сервера ----------------
class ServerClock:
    def __init__(self, get_server_ms, log):
        self._get, self.log, self.offset, self.synced = get_server_ms, log, 0, 0.0

    def sync(self):
        best = None
        for _ in range(3):
            t0 = time.time() * 1000
            srv = self._get()
            t1 = time.time() * 1000
            rtt = t1 - t0
            if best is None or rtt < best[1]:
                best = (srv - (t0 + t1) / 2, rtt)
        self.offset, self.synced = int(best[0]), time.time()
        self.log(f"годинник: зсув сервера {self.offset:+d} мс (RTT {best[1]:.0f} мс)")

    def maybe_resync(self):
        if time.time() - self.synced >= RESYNC_S:
            try: self.sync()
            except Exception as e: self.log(f"годинник: синхронізація не вдалася ({e}), лишаю зсув {self.offset:+d} мс")

    def now_ms(self):
        return int(time.time() * 1000) + self.offset

    def sleep_until(self, target_ms, stopped=lambda: False):
        while not stopped():
            left = target_ms - self.now_ms()
            if left <= 0: return True
            time.sleep(min(left / 1000, 0.5) if left > 30 else left / 1000)
        return False


# ---------------- потік угод ----------------
class TradeFeed:
    """WebSocket <symbol>@trade з автоперепідключенням. Зберігає (T ms, ціна) останніх угод."""

    def __init__(self, symbol, log, maxlen=20000):
        self.symbol, self.log = symbol, log
        self.trades = deque(maxlen=maxlen)
        self.lock = threading.Lock()
        self.connected = False
        self.last_msg = 0.0
        self._stop = False
        self._th = None

    def start(self):
        if self._th and self._th.is_alive(): return
        self._stop = False
        self._th = threading.Thread(target=self._run, name="nfp-ws", daemon=True)
        self._th.start()

    def stop(self):
        self._stop = True

    def _run(self):
        import websocket
        delay = 1
        while not self._stop:
            ws = None
            try:
                ws = websocket.create_connection(WS_URL, timeout=10)
                ws.send(json.dumps({"id": str(uuid.uuid4()), "reqType": "sub", "dataType": f"{self.symbol}@trade"}))
                self.connected, delay = True, 1
                self.log(f"WebSocket підключено ({self.symbol}@trade)")
                while not self._stop:
                    try:
                        m = ws.recv()
                    except websocket.WebSocketTimeoutException:
                        if time.time() - self.last_msg > 30: raise RuntimeError("немає даних 30 с")
                        continue
                    if isinstance(m, bytes): m = gzip.decompress(m).decode("utf-8")
                    self.last_msg = time.time()
                    if m == "Ping": ws.send("Pong"); continue
                    j = json.loads(m)
                    if j.get("dataType") != f"{self.symbol}@trade": continue
                    with self.lock:
                        for t in j.get("data") or []:
                            self.trades.append((int(t["T"]), float(t["p"])))
            except Exception as e:
                if not self._stop: self.log(f"WebSocket розірвано: {str(e)[:120]} — перепідключення через {delay} с")
            finally:
                self.connected = False
                try: ws and ws.close()
                except Exception: pass
            t_end = time.time() + delay
            while not self._stop and time.time() < t_end: time.sleep(0.2)
            delay = min(delay * 2, 30)

    def price_at(self, ts_ms, max_age_ms=120_000):
        """Ціна останньої угоди з T <= ts_ms (не старшої за max_age_ms)."""
        with self.lock:
            for t, p in reversed(self.trades):
                if t <= ts_ms:
                    return (p, t) if ts_ms - t <= max_age_ms else (None, t)
        return None, None

    def last(self):
        with self.lock:
            if not self.trades: return None, None
            t, p = self.trades[-1]
            return p, t


# ---------------- стратегія ----------------
class NfpGold:
    def __init__(self, data_dir, log, tg, keys_path=None, cfg_path=None, api=None, feed=None, clock=None):
        self.dir = data_dir
        self.log = lambda *a: log("[NFP Gold] " + " ".join(str(x) for x in a))
        self.tg = tg
        self.cfg_path = cfg_path or os.path.join(data_dir, "nfp_gold.json")
        self.keys_path = keys_path or os.path.join(data_dir, "bingx_keys.json")
        self.journal = os.path.join(data_dir, "nfp_journal.csv")
        self.ladder_path = os.path.join(data_dir, "nfp_ladder.json")   # окремо від драбинки ndscan
        self.test_flag = os.path.join(data_dir, "nfp_test_request")
        self.cfg = self.load_cfg()
        self.api = api
        if self.api is None:
            keys = self._load(self.keys_path, {})
            if keys.get("key") and keys.get("secret"):
                self.api = BingX(keys["key"], keys["secret"], keys.get("demo", True))
        self.public = BingX("", "", False)          # публічні запити (час сервера) — завжди live
        self.clock = clock or ServerClock(self._server_time, self.log)
        self.feed = feed or TradeFeed(self.cfg["symbol"], self.log)
        self.done = set()      # дати, які вже відпрацьовано в цьому запуску
        self.hedge = False
        self.contract = {}

    # ---- конфіг / утиліти ----
    @staticmethod
    def _load(path, d):
        try:
            with open(path, encoding="utf-8-sig") as f: return json.load(f)
        except Exception: return d

    def load_cfg(self):
        c = dict(DEFAULTS)
        c.update({k: v for k, v in self._load(self.cfg_path, {}).items() if k in DEFAULTS})
        return c

    def _server_time(self):
        return int(self.public.req("GET", "/openApi/swap/v2/server/time", auth=False)["serverTime"])

    def notify(self, text):
        self.log(text)
        try: self.tg("🥇 NFP Gold: " + text)
        except Exception: pass

    def _journal(self, **row):
        self.log("журнал nfp_journal.csv: " + ",".join(str(row.get(k, "")) for k in JOURNAL_HEAD))
        new = not os.path.exists(self.journal)
        with open(self.journal, "a", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, JOURNAL_HEAD)
            if new: w.writeheader()
            w.writerow({k: row.get(k, "") for k in JOURNAL_HEAD})

    def _signed(self, method, path, params):
        """Підписаний запит з часом сервера (зсув годинника), через існуючий клієнт BingX."""
        self.api.offset_ms = self.clock.offset
        return self.api.req(method, path, params)

    # ---- головний цикл ----
    def next_release(self):
        now = self.clock.now_ms()
        for d in sorted(self.cfg["nfp_dates"]):
            r = release_ms(d)
            if d not in self.done and r + (self.cfg["exit_after_s"] + 30) * 1000 > now:
                return d, r
        return None, None

    def run_loop(self, stopped):
        self.clock.sync()
        self.feed.start()
        d, r = self.next_release()
        self.log(f"старт: {'DRY-RUN' if self.cfg['dry_run'] else 'РЕАЛЬНА ТОРГІВЛЯ'}, {self.cfg['symbol']} {'драбинка ' + str(int(self.cfg['margin_pct'] * 100)) + '%' if self.cfg.get('sizing') == 'ladder' else 'ризик ' + str(self.cfg['risk_pct']) + '%'}, max {self.cfg['max_qty']:g}, x{self.cfg['leverage']}, наступний NFP: " + (f"{d} о {fmt_ms(r)[11:16]} Київ" if d else "немає дат"))
        while not stopped():
            self.clock.maybe_resync()
            if os.path.exists(self.test_flag):
                req = self._load(self.test_flag, {})
                try: os.remove(self.test_flag)
                except OSError: pass
                self.run_test(stopped, req.get("threshold") if isinstance(req, dict) else None); continue
            self.cfg = self.load_cfg()
            if not self.cfg["enabled"]:
                time.sleep(1); continue
            d, r = self.next_release()
            if d and self.clock.now_ms() >= r - PREP_BEFORE_S * 1000:
                self.done.add(d)
                if self.clock.now_ms() > r - self.cfg["ref_before_s"] * 1000:
                    self.notify(f"{d}: застосунок стартував запізно (після T-{self.cfg['ref_before_s']}s) — пропуск")
                else:
                    self.run_event(d, r, self.cfg, stopped)
            time.sleep(1)
        self.feed.stop()

    def run_test(self, stopped, threshold=None):
        """Тест: реліз через 60 с, завжди dry-run. threshold — поріг лише для тесту (0 = гарантований «вхід»)."""
        cfg = dict(self.load_cfg(), dry_run=True)
        if threshold is not None:
            cfg["threshold_usd"] = float(threshold)
            self.log(f"ТЕСТ: поріг для тесту {cfg['threshold_usd']:g}$ (реальний режим не змінюється)")
        r = self.clock.now_ms() + 60_000
        d = "TEST-" + fmt_ms(r)[:10]
        self.notify(f"ТЕСТ: реліз через 60 с ({fmt_ms(r)[11:23]} Київ за часом сервера), dry-run")
        self.run_event(d, r, cfg, stopped)

    # ---- рахунок і розмір позиції ----
    def _load_contract(self, sym):
        if self.contract.get("symbol") == sym: return
        for c in self.public.req("GET", "/openApi/swap/v2/quote/contracts", auth=False) or []:
            if c.get("symbol") == sym: self.contract = c; return
        raise RuntimeError(f"{sym} не знайдено серед контрактів BingX")

    def _account(self, sym):
        """(баланс, вільна маржа, є позиція по символу?) або виняток."""
        bal = self._signed("GET", "/openApi/swap/v3/user/balance", {})
        rows = bal if isinstance(bal, list) else [bal or {}]
        row = next((x for x in rows if x.get("asset") in ("USDT", "VST")), rows[0] if rows else {})
        balance = _f(row.get("balance")) or _f(row.get("equity"))
        free = _f(row.get("availableMargin"))
        pos = self._signed("GET", "/openApi/swap/v2/user/positions", {"symbol": sym}) or []
        has_pos = any(_f(x.get("positionAmt")) != 0 for x in pos)
        return balance, free, has_pos

    def size(self, cfg, price, tag, save_ladder=False):
        """qty = min(qty_risk, qty_margin, max_qty), вниз до кроку лота. Повертає (qty, problems)."""
        sym, problems = cfg["symbol"], []
        prec = int(self.contract.get("quantityPrecision", 6))
        step = 10 ** -prec
        min_lot = max(_f(self.contract.get("tradeMinQuantity")), _f(self.contract.get("tradeMinUSDT")) / price if price else 0)
        min_lot = round(math.ceil(min_lot / step - 1e-9) * step, prec)
        if self.api is None:
            self.log(f"{tag}: ключі BingX не задано — баланс невідомий")
            return None, ["ключі BingX не задано"], min_lot
        balance, free, has_pos = self._account(sym)
        q_margin = free * cfg["leverage"] / price / 1.10
        if cfg.get("sizing") == "ladder":
            steps = sorted(float(x) for x in cfg["ladder_steps"])
            base, st, note = ladder_eval(balance, steps, self._load(self.ladder_path, {}), float(cfg["step_down_dd_pct"]))
            if save_ladder:
                tmp = self.ladder_path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f: json.dump(st, f)
                os.replace(tmp, self.ladder_path)
            margin = base * cfg["margin_pct"]
            q_main = margin * cfg["leverage"] / price
            how = (f"драбинка: база {base:g}{' (' + note + ')' if note else ''}, маржа {margin:.2f}$ "
                   f"({cfg['margin_pct'] * 100:g}%) x{cfg['leverage']} = {margin * cfg['leverage']:.2f}$ -> qty_ladder {q_main:.6f}")
        else:
            q_main = balance * cfg["risk_pct"] / 100 / cfg["risk_per_oz_usd"]
            how = f"qty_risk {q_main:.6f} ({cfg['risk_pct']:g}% / {cfg['risk_per_oz_usd']:g}$/oz)"
        raw = min(q_main, q_margin, cfg["max_qty"])
        qty = round(math.floor(raw / step + 1e-9) * step, prec)
        loss = qty * (cfg["emergency_sl_usd"] + 2) + qty * price * 2 * _f(self.contract.get("takerFeeRate"), 0.0005)
        self.log(f"{tag}: баланс {balance:,.2f}, вільно {free:,.2f}, ціна {price} | {how}, qty_margin {q_margin:.6f} "
                 f"(x{cfg['leverage']} /1.10), max {cfg['max_qty']:g} -> qty {qty:.{prec}f} (крок {step:.{prec}f}, "
                 f"мін. лот {min_lot:.{prec}f}) | при стопі ~-{loss:.2f}$ ({loss / balance * 100 if balance else 0:.1f}% балансу)")
        if has_pos:
            problems.append(f"по {sym} вже є позиція іншої стратегії — не змішую")
        if qty < min_lot:
            msg = f"пропуск: обсяг {qty:.{prec}f} < мін. лот {min_lot:.{prec}f} (баланс {balance:,.2f}, вільно {free:,.2f})"
            self.log(msg); problems.append(msg)
        return qty, problems, min_lot

    # ---- перевірки за 10 хв ----
    def prepare(self, cfg):
        sym, problems = cfg["symbol"], []
        t_end = time.time() + 20
        while not self.feed.connected and time.time() < t_end: time.sleep(0.5)
        if not self.feed.connected: problems.append("немає WebSocket з'єднання з потоком угод")
        try: self.clock.sync()
        except Exception as e: problems.append(f"час сервера недоступний ({e})")
        qty = None
        try:
            self._load_contract(sym)
            if self.api is not None:
                dual = self._signed("GET", "/openApi/swap/v1/positionSide/dual", {}) or {}
                self.hedge = str(dual.get("dualSidePosition")).lower() == "true"
                self.log(f"рахунок: {'ДЕМО' if self.api.demo else 'РЕАЛ'}, режим {'hedge' if self.hedge else 'one-way'}")
            px, _ = self.feed.last()
            if px:
                qty, pr, _ = self.size(cfg, px, "T-10хв")
                problems += pr
            else:
                problems.append("немає ціни з потоку угод")
            if self.api is not None:
                if cfg["dry_run"]:
                    self.log(f"dry-run: плече x{cfg['leverage']} і {cfg['margin']} не виставляю")
                elif problems:
                    self.log("є проблеми — плече і тип маржі не змінюю")
                else:
                    self._signed("POST", "/openApi/swap/v2/trade/marginType", {"symbol": sym, "marginType": cfg["margin"]})
                    for side in (("LONG", "SHORT") if self.hedge else ("BOTH",)):
                        self._signed("POST", "/openApi/swap/v2/trade/leverage", {"symbol": sym, "side": side, "leverage": cfg["leverage"]})
        except BingXError as e:
            problems.append(f"BingX: {e}")
        except Exception as e:
            problems.append(f"перевірка: {e}")
        return qty, problems

    def _dry_qty(self, cfg, qty, min_lot):
        """У dry-run тест має пройти до кінця: якщо розмір не порахувався або замалий — уявний обсяг."""
        if qty is not None and qty >= min_lot: return qty
        q = cfg["max_qty"] if qty is None else min_lot
        self.log(f"⚠️ DRY: для симуляції беру обсяг {q:g}")
        return q

    # ---- подія ----
    def run_event(self, d, r, cfg, stopped):
        cfg = dict(cfg)
        dry = cfg["dry_run"] or self.api is None
        prep_at = r - PREP_BEFORE_S * 1000
        if self.clock.now_ms() < prep_at and not self.clock.sleep_until(prep_at, stopped): return
        qty, problems = self.prepare(cfg)
        if problems and not dry:
            self.notify(f"{d}: НЕ торгую — " + "; ".join(problems))
            self._journal(date=d, status="no-trade: " + "; ".join(problems)); return
        if problems:
            self.notify(f"{d}: ⚠️ DRY, попередження (у реальному режимі угоди не було б): " + "; ".join(problems))
        self.notify(f"{d}: готовий. Реліз {fmt_ms(r)[11:19]} Київ, {cfg['symbol']} qty {f'{qty:.6f}'.rstrip('0').rstrip('.') if qty is not None else '?'} x{cfg['leverage']}, "
                    f"поріг {cfg['threshold_usd']}$, SL {cfg['emergency_sl_usd']}$, {'DRY-RUN' if dry else 'РЕАЛ'}")

        t_ref, t_dec = r - cfg["ref_before_s"] * 1000, r + cfg["decide_after_s"] * 1000
        if not self.clock.sleep_until(t_ref + 200, stopped): return     # +200 мс: угода з T<=t_ref встигає прийти по WS
        ref, ref_t = self.feed.price_at(t_ref)
        self.log(f"REF @T-{cfg['ref_before_s']}s = {ref} (угода {fmt_ms(ref_t)[11:23] if ref_t else '—'})")
        # повторний розрахунок обсягу на T-2s
        problems, min_lot = [], 0
        try:
            qty, problems, min_lot = self.size(cfg, ref or self.feed.last()[0], f"T-{cfg['ref_before_s']}s", save_ladder=not dry)
        except Exception as e:
            problems = [f"розрахунок обсягу: {e}"]
        if problems and not dry:
            self.notify(f"{d}: НЕ торгую — " + "; ".join(problems))
            self._journal(date=d, ref=ref or "", status="no-trade: " + "; ".join(problems)); return
        if dry:
            if problems: self.log("⚠️ DRY: " + "; ".join(problems))
            qty = self._dry_qty(cfg, qty, min_lot)
        cfg["qty"] = qty
        if not self.clock.sleep_until(t_dec, stopped): return
        p, p_t = self.feed.price_at(t_dec)
        tag = "DRY " if dry else ""
        if ref is None or p is None:
            self.notify(f"{d}: T+{cfg['decide_after_s']}s REF {ref}, ціна {p} — skip, немає ціни")
            self._journal(date=d, ref=ref or "", price_t3=p or "", status=tag + "skip: no price"); return
        move = round(p - ref, 4)
        if abs(move) < cfg["threshold_usd"]:
            self.notify(f"{d}: T+{cfg['decide_after_s']}s REF {ref}, ціна {p}, рух {move:+.2f}$ — рішення: skip (< {cfg['threshold_usd']}$)")
            self._journal(date=d, ref=ref, price_t3=p, move=move, status=tag + "skip"); return
        side = "BUY" if move > 0 else "SELL"
        if move == 0: self.log("рух 0$ (лише з тестовим порогом 0) — напрямок умовно SELL")
        self.notify(f"{d}: T+{cfg['decide_after_s']}s REF {ref}, ціна {p}, рух {move:+.2f}$ — рішення: вхід {side} {qty}"
                    f"{' [DRY]' if dry else ''}")
        (self._simulate if dry else self._trade)(d, r, cfg, ref, p, move, side, stopped)

    def _simulate(self, d, r, cfg, ref, p, move, side, stopped):
        sgn, q = (1 if side == "BUY" else -1), cfg["qty"]
        entry, _ = self.feed.last()
        entry = entry or p
        sl = round(entry - sgn * cfg["emergency_sl_usd"], int(self.contract.get("pricePrecision", 2)))
        self.log(f"[DRY] MARKET {side} {q} @~{entry}; STOP_MARKET {'SELL' if side == 'BUY' else 'BUY'} @ {sl}")
        t_exit = r + cfg["exit_after_s"] * 1000
        hit = None
        while self.clock.now_ms() < t_exit and not stopped():
            lp, _ = self.feed.last()
            if lp is not None and (lp - sl) * sgn <= 0: hit = lp; break
            time.sleep(0.2)
        exit_px = sl if hit is not None else (self.feed.last()[0] or entry)
        fee_rate = _f(self.contract.get("takerFeeRate"), 0.0005)
        fees = round((entry + exit_px) * q * fee_rate, 4)
        pnl = round((exit_px - entry) * sgn * q, 4)
        status = "DRY SL" if hit is not None else "DRY closed T+60"
        exit_side = "SELL" if side == "BUY" else "BUY"
        if hit is not None:
            self.log(f"[DRY] аварійний STOP_MARKET {exit_side} спрацював @ {sl} (ціна {hit})")
        else:
            self.log(f"[DRY] вихід T+{cfg['exit_after_s']}s: MARKET {exit_side} {q} reduceOnly @~{exit_px}; стоп {sl} знято")
        self._journal(date=d, ref=ref, price_t3=p, move=move, side=side, entry_fill=entry, sl_price=sl,
                      exit_fill=exit_px, entry_slippage=round((entry - p) * sgn, 4), pnl_usd=pnl, fees=fees, status=status)
        self.notify(f"{d}: результат [DRY] {side} {q} {entry} → {exit_px}{' (аварійний SL)' if hit is not None else ''}: "
                    f"PnL {pnl:+.2f}$, комісії ~{fees:.2f}$, нетто {pnl - fees:+.2f}$")

    def _order(self, cfg, side, typ, close=False, stop_price=None, qty=None):
        """Ордер з урахуванням режиму позицій: one-way -> BOTH + reduceOnly; hedge -> LONG/SHORT (reduceOnly не приймається)."""
        long_pos = (side == "BUY") != close
        q = qty or cfg["qty"]
        o = {"symbol": cfg["symbol"], "side": side, "type": typ,
             "quantity": f"{q:.{int(self.contract.get('quantityPrecision', 6))}f}".rstrip("0").rstrip(".")}
        if self.hedge:
            o["positionSide"] = "LONG" if long_pos else "SHORT"
        else:
            o["positionSide"] = "BOTH"
            if close: o["reduceOnly"] = "true"
        if stop_price is not None:
            o["stopPrice"] = stop_price
            o["workingType"] = "MARK_PRICE"
        r = self._signed("POST", "/openApi/swap/v2/trade/order", o) or {}
        return r.get("order", r)

    def _fill(self, cfg, order_id):
        """avgPrice / executedQty / commission ордера (кілька спроб — ринковий ордер виконується не миттєво)."""
        for _ in range(10):
            o = self._signed("GET", "/openApi/swap/v2/trade/order", {"symbol": cfg["symbol"], "orderId": order_id}) or {}
            o = o.get("order", o)
            if _f(o.get("avgPrice")) > 0 and o.get("status") in ("FILLED", "PARTIALLY_FILLED"):
                return _f(o["avgPrice"]), _f(o.get("executedQty")), abs(_f(o.get("commission")))
            time.sleep(0.3)
        raise BingXError(f"ордер {order_id} не виконано")

    def _emergency(self, cfg, why):
        self.notify(f"АВАРІЯ: {why} — закриваю позицію по ринку і знімаю всі ордери")
        for path, method in (("/openApi/swap/v2/trade/closeAllPositions", "POST"), ("/openApi/swap/v2/trade/allOpenOrders", "DELETE")):
            for _ in range(3):
                try: self._signed(method, path, {"symbol": cfg["symbol"]}); break
                except Exception as e: self.log(f"{path}: {e}"); time.sleep(0.5)

    def _trade(self, d, r, cfg, ref, p, move, side, stopped):
        sgn, close_side = (1, "SELL") if side == "BUY" else (-1, "BUY")
        try:
            o = self._order(cfg, side, "MARKET")
        except Exception as e:
            self.notify(f"{d}: вхід не вдався: {e}")
            self._journal(date=d, ref=ref, price_t3=p, move=move, side=side, status=f"entry error: {e}")
            # раптом ордер таки пройшов — перестраховка
            self._emergency(cfg, "помилка під час входу"); return
        row = dict(date=d, ref=ref, price_t3=p, move=move, side=side)
        fees = 0.0
        try:
            oid = o.get("orderId") or o.get("orderID")
            entry, filled, fee_in = self._fill(cfg, oid)
            fees += fee_in
            prec = int(self.contract.get("pricePrecision", 2))
            sl = round(entry - sgn * cfg["emergency_sl_usd"], prec)
            so = self._order(cfg, close_side, "STOP_MARKET", close=True, stop_price=sl, qty=filled)
            sl_id = so.get("orderId") or so.get("orderID")
            row.update(entry_fill=entry, sl_price=sl, entry_slippage=round((entry - p) * sgn, 4))
            self.log(f"вхід {side} {filled} @ {entry} (прослизання {row['entry_slippage']:+}), стоп {sl} [#{sl_id}]")
            if not self.clock.sleep_until(r + cfg["exit_after_s"] * 1000, stopped):
                raise RuntimeError("зупинка застосунку під час угоди")
            pos = self._signed("GET", "/openApi/swap/v2/user/positions", {"symbol": cfg["symbol"]}) or []
            open_amt = sum(abs(_f(x.get("positionAmt"))) for x in pos)
            if open_amt == 0:
                # спрацював аварійний стоп
                so2 = self._signed("GET", "/openApi/swap/v2/trade/order", {"symbol": cfg["symbol"], "orderId": sl_id}) or {}
                so2 = so2.get("order", so2)
                exit_px, fee_out, status = _f(so2.get("avgPrice")) or sl, abs(_f(so2.get("commission"))), "SL"
            else:
                xo = self._order(cfg, close_side, "MARKET", close=True, qty=filled)
                exit_px, _, fee_out = self._fill(cfg, xo.get("orderId") or xo.get("orderID"))
                status = "closed T+60"
                try: self._signed("DELETE", "/openApi/swap/v2/trade/order", {"symbol": cfg["symbol"], "orderId": sl_id})
                except BingXError as e: self.log(f"зняття стопа: {e}")
            fees += fee_out
            pnl = round((exit_px - entry) * sgn * filled, 4)
            row.update(exit_fill=exit_px, pnl_usd=pnl, fees=round(fees, 4), status=status)
            self._journal(**row)
            self.notify(f"{d}: результат {side} {entry} → {exit_px} ({status}): PnL {pnl:+.2f}$, комісії {fees:.2f}$, "
                        f"нетто {pnl - fees:+.2f}$")
        except Exception as e:
            self._emergency(cfg, str(e)[:200])
            row.update(fees=round(fees, 4), status=f"error: {str(e)[:150]} — закрито аварійно")
            self._journal(**row)
        finally:
            # гарантія: після виходу по символу не лишається ордерів
            try: self._signed("DELETE", "/openApi/swap/v2/trade/allOpenOrders", {"symbol": cfg["symbol"]})
            except Exception: pass


def run_loop(data_dir, log, tg, stopped):
    """Для runner: окремий потік, помилки не валять інші модулі."""
    while not stopped():
        try:
            NfpGold(data_dir, log, tg).run_loop(stopped)
        except Exception as e:
            log(f"[NFP Gold] помилка: {str(e)[:200]} — перезапуск через 30 с")
            t = time.time() + 30
            while not stopped() and time.time() < t: time.sleep(1)


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="NFP Gold")
    ap.add_argument("--dir", default=os.path.dirname(os.path.abspath(__file__)))
    ap.add_argument("--test", action="store_true", help="реліз через 60 с, dry-run")
    ap.add_argument("--test-threshold", type=float, default=None, help="поріг руху лише для тесту, напр. 0")
    a = ap.parse_args()
    lg = lambda s: print(datetime.now().strftime("%H:%M:%S.%f")[:-3], s, flush=True)
    g = NfpGold(a.dir, lg, lambda t: None)
    g.clock.sync(); g.feed.start()
    if a.test:
        g.run_test(lambda: False, a.test_threshold)
        g.feed.stop()
    else:
        g.run_loop(lambda: False)
