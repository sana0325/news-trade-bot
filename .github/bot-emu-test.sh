#!/bin/bash
# Запускає застосунок (funding або ndscan) на емуляторі: екрани, СТАРТ, бот працює, СТОП.
B=${1:-funding}
if [ $B = ndscan ]; then P=com.ndscan.bot; L=/sdcard/Download/ndscan/ndscan_log.txt; else P=com.ndscan.funding; L=/sdcard/Download/fundbot/fundbot_log.txt; fi
mkdir -p /tmp/shots
shot() { adb exec-out screencap -p > /tmp/shots/$1.png; }
tap() {   # натиснути елемент за текстом
  adb shell uiautomator dump /sdcard/u.xml >/dev/null; adb pull /sdcard/u.xml /tmp/u.xml >/dev/null
  xy=$(python3 -c "
import re,sys
m=re.search(r'text=\"'+re.escape(sys.argv[1])+r'\"[^>]*bounds=\"\[(\d+),(\d+)\]\[(\d+),(\d+)\]',open('/tmp/u.xml',encoding='utf-8').read())
if m: a=list(map(int,m.groups())); print((a[0]+a[2])//2,(a[1]+a[3])//2)" "$1")
  [ -n "$xy" ] || { echo "немає на екрані: $1"; return 1; }
  adb shell input tap $xy; sleep 3; }
fail() { shot fail; adb logcat -d | grep -E "AndroidRuntime|python" | tail -60; adb shell cat $L; echo "ПОМИЛКА: $1"; exit 1; }
adb shell dumpsys deviceidle whitelist +$P >/dev/null; adb shell am force-stop $P
adb shell am start -n $P/com.ndscan.bot.MainActivity; sleep 15; shot home
tap "СТАРТ" || fail "СТАРТ"; sleep 30; shot running
if [ $B = ndscan ]; then TABS="Сигнали Звіт Налаштування"; else TABS="Угоди Лог Налаштування"; fi
for t in $TABS; do tap "$t" || fail "$t"; shot "tab_$(date +%s)"; done
adb shell cat $L | tail -60
# Binance не пускає сервери GitHub у США (HTTP 451), тож сканер ndscan тут не стартує. Дозволено лише цю причину падіння.
ALL=$(adb shell cat $L | grep -cE "Traceback|Бот впав")
GEO=$(adb shell cat $L | grep -c "HTTPError: 451 Client Error.*fapi.binance.com")
echo "падінь у лозі: $((ALL / 2)), з них через Binance 451: $GEO"
[ "$ALL" -le $((GEO * 2)) ] || fail "помилка в лозі"
if [ $B = ndscan ]; then
  adb shell cat $L | grep -q "\[NFP Gold\] старт: DRY-RUN" || fail "NFP Gold не стартував"
  adb shell cat $L | grep -q "\[FUNDING\]" && fail "у ndscan не має бути FUNDING"
else
  adb shell cat $L | grep -q "START Funding" || fail "немає START"
  adb shell cat $L | grep -q "режим FUNDING: СУХИЙ" || fail "бот не працює або не сухий режим"
  adb shell cat $L | grep -q "вихід +120 с" || fail "вихід не 120 с"
  adb shell cat $L | grep -qi "ndscan" && fail "зайве в лозі"
fi
adb shell pidof $P || fail "застосунок упав"
read -r _ Y <<< "$xy"; adb shell input swipe 60 $Y 700 $Y 300; sleep 2     # рядок вкладок прокрутився — повернути
tap "Головна" && tap "СТОП" || fail "СТОП"; sleep 5; shot stopped
adb shell cat $L | tail -5
pip -q install pillow; python3 - <<'E'
import base64,glob,io
from PIL import Image
for f in sorted(glob.glob("/tmp/shots/*.png")):
    im=Image.open(f).convert("RGB"); im.thumbnail((420,900)); b=io.BytesIO(); im.save(b,"JPEG",quality=60)
    print("SHOT",f.split("/")[-1],base64.b64encode(b.getvalue()).decode())
E
echo OK
