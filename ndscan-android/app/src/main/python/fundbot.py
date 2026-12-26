"""
Окремий застосунок «Funding» (збірка -Pbot=funding): лише стратегія FUNDING, без ndscan, NFP і сканера блокчейну.
Шорт за enter_sec (300 с) до нарахування, вихід через exit_sec (120 с) після. Торгова логіка — у funding.py.
Ті самі функції run / stop / status, що й у runner.py, тому BotService спільний для обох застосунків.
"""
import csv, json, os, threading, time, traceback
from datetime import datetime

HEARTBEAT_SEC = 6 * 3600
RESTART_DELAY = 30

_f = None              # один екземпляр на процес: після Стоп → Старт він пам'ятає угоди, що ще тривають
_gen = 0
_stop = True
_state = "stopped"
_started = 0.0
_alive = 0.0
_sink = None
_dir = ""


def log(line):
    try: _sink.onLog(datetime.now().strftime("%H:%M:%S ") + str(line))
    except Exception: pass


def tg(text):
    try:
        with open(os.path.join(_dir, "tg.json"), encoding="utf-8-sig") as fp: c = json.load(fp)
    except Exception: return
    def send():
        import requests
        for i in range(3):
            try:
                requests.post(f"https://api.telegram.org/bot{c['token']}/sendMessage",
                              json={"chat_id": c["chat"], "text": text, "disable_web_page_preview": True}, timeout=10).raise_for_status()
                return
            except Exception as e:
                if i == 2: log(f"Telegram: не надіслано ({type(e).__name__})")      # без тексту помилки: у ньому токен
                else: time.sleep(1.5 * (i + 1))
    threading.Thread(target=send, daemon=True, name="tg").start()       # угода не чекає на Telegram


def _sleep(sec):
    global _alive
    end = time.time() + sec
    while not _stop and time.time() < end:
        _alive = time.time()
        time.sleep(1)


def run(data_dir, env_json, sink):
    """Блокує потік до stop()."""
    global _f, _gen, _stop, _state, _started, _alive, _sink, _dir
    _gen += 1
    gen = _gen
    _dir, _sink, _stop = data_dir, sink, False
    _started = _alive = time.time()
    os.environ["NDSCAN_DIR"] = data_dir
    try:
        import pubsink; pubsink.SINK = sink
    except Exception: pass
    me, beat = threading.current_thread(), [time.time()]

    def stopped():
        global _alive
        if threading.current_thread() is me:       # «живий» — лише якщо крутиться саме головний цикл
            _alive = time.time()
            if _alive - beat[0] >= HEARTBEAT_SEC:
                beat[0] = _alive
                tg(f"💚 Funding живий, відкритих угод: {len(_open())}")
        return _stop or gen != _gen

    rec = None
    while not stopped():
        try:
            import funding, funding_rec
            _state = "running"
            if _f is None: _f = funding.Funding(data_dir, log, tg)
            _f.api, _f._was_on = None, None         # ключі могли змінитися
            if rec is None or not rec.is_alive():
                rec = threading.Thread(target=funding_rec.run_loop, args=(data_dir, log, stopped, lambda: bool(_f.load_cfg()["record"])),
                                       daemon=True, name="funding-rec")
                rec.start()
            _f.run(stopped)
        except BaseException:
            _state = "restarting"
            err = traceback.format_exc().strip().splitlines()[-1]
            log(f"Бот впав ({err}) — перезапуск через {RESTART_DELAY} с")
            tg(f"⚠️ Funding впав, перезапускаю через {RESTART_DELAY} с\n{err[:300]}")
            _sleep(RESTART_DELAY)
    left = list(_open())
    if left:
        t = f"бот зупинено, але є відкриті шорти: {', '.join(left)}. Стоп стоїть на біржі. Запусти бота, щоб він їх закрив, або закрий вручну"
        log("‼️ " + t); tg("‼️ " + t)
    _state = "stopped"


def stop():
    global _stop
    _stop = True


def _open():
    try:
        with open(os.path.join(_dir, "funding_open.json"), encoding="utf-8-sig") as fp: return json.load(fp)
    except Exception: return {}


def status():
    return json.dumps({"state": _state, "started": _started, "alive_ts": _alive, "loop_ts": _alive, "block": None, "lag": None,
                       "watch": 0, "deposits": 0, "signals_6h": 0, "trades": len(_open())})


def stats(data_dir):
    """Підсумок і останні угоди для вкладки «Угоди»."""
    try:
        import funding, funding_rec
        out = [funding.stats(data_dir)]
        try:
            with open(os.path.join(data_dir, "funding_journal.csv"), encoding="utf-8-sig") as fp: rows = list(csv.DictReader(fp))
        except FileNotFoundError: rows = []
        if rows: out.append("Останні угоди (час UTC, фандинг → нетто):")
        name = {"LIVE": "реал", "DEMO": "демо", "DRY": "сухий"}
        for r in rows[-20:][::-1]:
            res = {"emergency": "помилка: " + r["note"][3:80], "NOT_CLOSED": "НЕ ЗАКРИТО"}.get(r["exit_how"]) or \
                (f"{r['net_pct']}%" + (" стоп" if r["exit_how"] == "stop" else ""))
            out.append(f"{r['time_utc'][5:16]} {name.get(r['mode'], r['mode'])} {r['symbol'][:-5]} {r['funding_pct']}% → {res}")
        return "\n".join(out) + "\n\n" + funding_rec.stats(data_dir)
    except Exception:
        return traceback.format_exc()
