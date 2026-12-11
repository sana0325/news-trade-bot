"""
pubsink — копія CSV-журналів у Download/ndscan/ на телефоні (через LogSink.onCsv у Kotlin, MediaStore).
Тільки дописування; перша колонка — дата й час (Київ). Без Android (ПК) — нічого не робить.
Помилка тут ніколи не зупиняє торгівлю.
"""
import csv, io
from datetime import datetime
from zoneinfo import ZoneInfo

SINK = None
_KYIV = ZoneInfo("Europe/Kyiv")


def _line(values):
    b = io.StringIO()
    csv.writer(b, lineterminator="").writerow(values)
    return b.getvalue()


def csv_row(name, header, row):
    if SINK is None: return
    try:
        now = datetime.now(_KYIV).strftime("%Y-%m-%d %H:%M:%S")
        SINK.onCsv(name, _line(["time_kyiv"] + list(header)), _line([now] + [row.get(k, "") for k in header]))
    except Exception:
        pass
