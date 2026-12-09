"""
market_ctx — додаткові дані до сигналів ndscan. ТІЛЬКИ запис у журнал, на рішення про угоду не впливає.

- inst_wallets.json   — адреси фондів / маркет-мейкерів (редагується в застосунку).
- macro_events.json   — календар NFP / CPI / FOMC, час Київ: [{"name": "CPI", "time": "2026-12-10 15:30"}, ...].
- market(fut)         — OI, funding BingX, long/short (у BingX API немає — поле пусте), BTC vs EMA20 4h.
- news(ts)            — news_near = подія за ±60 хв від сигналу.
"""
import csv, json, os, threading, time
from datetime import datetime
from zoneinfo import ZoneInfo
import requests

KYIV = ZoneInfo("Europe/Kyiv")
BX = "https://open-api.bingx.com/openApi/swap"
NEWS_WINDOW_MIN = 60
EXTRA_FIELDS = ["source", "oi_bingx", "long_short", "funding_rate", "btc_vs_ema20_4h", "news_near", "news_event"]
_S = requests.Session()
_cache, _lock = {}, threading.Lock()
LONG_SHORT_NOTE = "long/short: у публічному API BingX swap такого ендпоінта немає — поле long_short пусте"


def _bx(path, **params):
    r = _S.get(BX + path, params=params, timeout=6).json()
    if str(r.get("code")) not in ("0", "None"): raise RuntimeError(f"{path}: {r.get('code')} {r.get('msg')}")
    return r.get("data")


def _cached(key, ttl, fn):
    now = time.time()
    with _lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < ttl: return hit[1]
    val = fn()
    with _lock: _cache[key] = (now, val)
    return val


def bx_symbol(fut):
    """Binance-ф'ючерс 'ASTERUSDT' -> BingX 'ASTER-USDT'."""
    return (fut[:-4] + "-USDT") if fut and fut.endswith("USDT") else fut


def _btc_ema():
    k = _bx("/v3/quote/klines", symbol="BTC-USDT", interval="4h", limit=60) or []
    c = [float(x["close"]) for x in sorted(k, key=lambda x: x["time"])]   # BingX віддає від нових до старих
    if len(c) < 21: return ""
    e = sum(c[:20]) / 20
    for x in c[20:]: e = x * (2 / 21) + e * (1 - 2 / 21)
    return "above" if c[-1] > e else "below"


def market(fut):
    """OI, funding, long/short, BTC vs EMA20 4h. Помилка будь-якого поля -> поле пусте."""
    sym, out = bx_symbol(fut), {"oi_bingx": "", "long_short": "", "funding_rate": "", "btc_vs_ema20_4h": ""}
    try: out["oi_bingx"] = _cached("oi|" + sym, 60, lambda: (_bx("/v2/quote/openInterest", symbol=sym) or {}).get("openInterest", ""))
    except Exception: pass
    try: out["funding_rate"] = _cached("fr|" + sym, 60, lambda: (_bx("/v2/quote/premiumIndex", symbol=sym) or {}).get("lastFundingRate", ""))
    except Exception: pass
    try: out["btc_vs_ema20_4h"] = _cached("btc_ema", 300, _btc_ema)
    except Exception: pass
    return out


def load_events(data_dir):
    try:
        with open(os.path.join(data_dir, "macro_events.json"), encoding="utf-8-sig") as f: raw = json.load(f)
    except Exception:
        return []
    ev = []
    for e in raw if isinstance(raw, list) else raw.get("events", []):
        try: ev.append((e["name"], datetime.strptime(e["time"].strip(), "%Y-%m-%d %H:%M").replace(tzinfo=KYIV).timestamp()))
        except Exception: pass
    return ev


def news(data_dir, ts):
    near = [n for n, t in load_events(data_dir) if abs(ts - t) <= NEWS_WINDOW_MIN * 60]
    return {"news_near": "true" if near else "false", "news_event": "; ".join(near)}


def load_inst(data_dir):
    """{адреса_lowercase: власник}"""
    try:
        with open(os.path.join(data_dir, "inst_wallets.json"), encoding="utf-8-sig") as f: raw = json.load(f)
    except Exception:
        return {}
    items = raw.get("inst_wallets", []) if isinstance(raw, dict) else raw
    out = {}
    for w in items:
        a = (w.get("address") if isinstance(w, dict) else str(w)).strip().lower()
        if a.startswith("0x") and len(a) == 42: out[a] = (w.get("owner") if isinstance(w, dict) else "") or "inst"
    return out


def migrate_csv(path, head, encoding="utf-8"):
    """Старий CSV без нових колонок -> переписати з новою шапкою (старі рядки зберігаються, нові поля пусті)."""
    if not os.path.exists(path): return False
    with open(path, encoding=encoding, errors="replace", newline="") as f:
        rows = list(csv.DictReader(f))
        f.seek(0); old = next(csv.reader(f), [])
    if [h.lstrip("﻿") for h in old] == head: return False
    tmp = path + ".tmp"
    with open(tmp, "w", encoding=encoding, newline="") as f:
        w = csv.DictWriter(f, head); w.writeheader()
        for r in rows: w.writerow({k: (r.get(k) or "") for k in head})
    os.replace(tmp, path)
    return True
