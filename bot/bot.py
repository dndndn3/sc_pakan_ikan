#!/usr/bin/env python3
"""Smart Fish Feeder bridge: ESP32 serial <-> Telegram bot (Indonesian UI)."""
import http.client
import json
import os
import threading
import time
import urllib.parse

import serial

HERE = os.path.dirname(os.path.abspath(__file__))
CHAT_FILE = os.path.join(HERE, "prototype_chat.txt")
TIMES_FILE = os.path.join(HERE, "prototype_times.txt")
HIST_FILE = os.path.join(HERE, "prototype_history.txt")
NOTIF_FILE = os.path.join(HERE, "prototype_notif.txt")
def _cfg(key):
    v = os.environ.get(key, "").strip()
    if v:
        return v
    try:
        for line in open(os.path.join(HERE, ".env")).read().split("\n"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, val = line.split("=", 1)
                if k.strip() == key:
                    return val.strip().strip('"').strip("'")
    except Exception:
        pass
    return ""


TOKEN = _cfg("TG_TOKEN")
PORT = "/dev/serial/by-id/usb-1a86_USB_Serial-if00-port0"
STREAM_EVERY = 30
VERSION = "1.0"
START = time.time()

lock = threading.Lock()
ser_lock = threading.Lock()
state = []
ser = None
chat_id = None
try:
    chat_id = int(open(CHAT_FILE).read().strip())
except Exception:
    pass
times = []
try:
    times = [x.strip() for x in open(TIMES_FILE).read().split() if x.strip()]
except Exception:
    pass
history = []
try:
    for _ln in open(HIST_FILE).read().split("\n"):
        if _ln.strip():
            history.append(_ln.strip())
except Exception:
    pass
notif = True
try:
    notif = open(NOTIF_FILE).read().strip() != "0"
except Exception:
    pass
last_state_time = 0.0
offset = 0


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


class TgConn:
    def __init__(self, timeout):
        self.timeout = timeout
        self.lock = threading.Lock()
        self.conn = None

    def call(self, method, params=None):
        body = urllib.parse.urlencode(params).encode() if params else None
        for attempt in (0, 1):
            try:
                with self.lock:
                    if self.conn is None:
                        self.conn = http.client.HTTPSConnection("api.telegram.org", timeout=self.timeout)
                    headers = {"Content-Type": "application/x-www-form-urlencoded"} if body else {}
                    self.conn.request("POST", "/bot" + TOKEN + "/" + method, body=body, headers=headers)
                    resp = self.conn.getresponse()
                    data = resp.read()
                out = json.loads(data.decode("utf-8", "replace"))
                if not out.get("ok"):
                    desc = out.get("description", "")
                    if "message is not modified" in desc:
                        return {"ok": False, "ignored": True}
                    log("tg api", method, desc[:120])
                return out
            except Exception as e:
                with self.lock:
                    self.conn = None
                if attempt == 1:
                    log("tg err", method, repr(e))
                    return {"ok": False}
                time.sleep(0.2)
        return {"ok": False}


_send_conn = TgConn(timeout=15)
_poll_conn = TgConn(timeout=40)


def tg(method, params=None, timeout=8):
    if method == "getUpdates":
        return _poll_conn.call(method, params)
    return _send_conn.call(method, params)


def kb(rows):
    return json.dumps({"inline_keyboard": [
        [{"text": t, "callback_data": d} for t, d in row] for row in rows
    ]})


def send(chat, text, markup=None):
    p = {"chat_id": chat, "text": text}
    if markup:
        p["reply_markup"] = markup
    return tg("sendMessage", p)


def edit(chat, mid, text, markup=None):
    p = {"chat_id": chat, "message_id": mid, "text": text}
    if markup:
        p["reply_markup"] = markup
    return tg("editMessageText", p)


def answer(cbid, text=None):
    p = {"callback_query_id": cbid}
    if text:
        p["text"] = text
    return tg("answerCallbackQuery", p)


def send_ser(line):
    log("ser>", line)
    with ser_lock:
        if ser is not None:
            try:
                ser.write((line + "\n").encode())
                return True
            except Exception as e:
                log("ser wr err", repr(e))
    return False


def cur():
    with lock:
        s = list(state)
    if len(s) < 11:
        return None
    return {
        "t": s[1], "ph": s[2], "d": s[3], "lvl": s[4],
        "hms": s[5], "angle": s[6],
        "alarm": "" if s[7] == "-" else s[7],
        "times": "" if s[8] == "-" else s[8],
        "dur": s[9], "date": s[10],
    }


def temp_ok(c):
    try:
        return 25.0 <= float(c["t"]) <= 35.0
    except Exception:
        return False


def ph_ok(c):
    try:
        return 6.5 <= float(c["ph"]) <= 8.5
    except Exception:
        return False


def food_ok(c):
    return c["lvl"] == "FULL"


def all_good(c):
    return temp_ok(c) and ph_ok(c) and food_ok(c)


def pakan_label(c):
    return "Penuh" if c["lvl"] == "FULL" else "Hampir Habis"


def tgl(d):
    try:
        y, m, dd = d.split("-")
        return "%s/%s/%s" % (dd, m, y)
    except Exception:
        return "-"


def is_today(stamp):
    return stamp.startswith(time.strftime("%d/%m/%Y"))


def today_count():
    return sum(1 for h in history if is_today(h))


def given_at(hm):
    t = time.strftime("%d/%m/%Y") + " " + hm
    return any(h.startswith(t) for h in history)


def save_times():
    try:
        open(TIMES_FILE, "w").write(" ".join(times))
    except Exception:
        pass
    send_ser("TIMES," + ",".join(times))


def save_history():
    try:
        open(HIST_FILE, "w").write("\n".join(history[-100:]))
    except Exception:
        pass


def valid_hm(s):
    try:
        a, b = s.split(":")
        return 0 <= int(a) < 24 and 0 <= int(b) < 60
    except Exception:
        return False


def status_text():
    c = cur()
    if not c:
        return "⏳ Menunggu data dari ESP32..."
    out = ["📊 Status Sistem", ""]
    out.append("🕒 Waktu        : " + c["hms"][:5])
    out.append("📅 Tanggal      : " + tgl(c["date"]))
    out.append("🍚 Status Pakan : " + pakan_label(c))
    out.append("📏 Jarak        : %s cm" % c["d"])
    out.append("💧 pH Air       : %s (%s)" % (c["ph"], "Normal" if ph_ok(c) else "Tidak Normal"))
    out.append("🌡️ Suhu Air     : %s°C (DS18B20 - %s)" % (c["t"], "Normal" if temp_ok(c) else "Tidak Normal"))
    out.append("")
    out.append("🍽️ Status Pakan Hari Ini:")
    if times:
        for i, hm in enumerate(times):
            out.append("- Pakan %d (%s) : %s" % (i + 1, hm, "✅ Sudah diberikan" if given_at(hm) else "❌ Belum diberikan"))
    else:
        out.append("- (belum ada jadwal)")
    out.append("- Total hari ini : %d kali" % today_count())
    out.append("")
    out.append("⏱ Durasi Servo  : %s detik" % c["dur"])
    out.append("🔌 Koneksi      : Serial USB")
    out.append("🔔 Notifikasi   : " + ("ON" if notif else "OFF"))
    return "\n".join(out)


def sisa_text():
    c = cur()
    if not c:
        return "⏳ Menunggu data dari ESP32..."
    if c["lvl"] == "?":
        led = "Merah"
    elif all_good(c):
        led = "Hijau"
    else:
        led = "Kuning"
    return "🍚 Sisa Pakan\n\nStatus : %s\nJarak  : %s cm\nLED    : %s" % (pakan_label(c), c["d"], led)


def suhu_text():
    c = cur()
    if not c:
        return "⏳ Menunggu data dari ESP32..."
    return "🌡️ Suhu Air\n\nSuhu saat ini : %s°C\nSensor        : DS18B20 Waterproof\nStatus        : %s" % (
        c["t"], "Normal" if temp_ok(c) else "Tidak Normal")


def jadwal_text():
    if not times:
        return "⏰ Jadwal Pakan\n\nBelum ada jadwal.\nGunakan: /setjadwal 07:00 17:00"
    out = ["⏰ Jadwal Pakan", ""]
    for i, hm in enumerate(times):
        out.append("Pakan %d : %s" % (i + 1, hm))
    return "\n".join(out)


def history_text():
    if not history:
        return "📜 Riwayat Pemberian Pakan\n\nBelum ada riwayat."
    out = ["📜 Riwayat Pemberian Pakan", ""]
    for i, h in enumerate(list(reversed(history))[:10]):
        st, lab = (h.split("|", 1) + [""])[:2] if "|" in h else (h, "")
        out.append("%d. %s - %s" % (i + 1, st, lab))
    return "\n".join(out)


def info_text():
    up = int(time.time() - START)
    return "ℹ️ Info Perangkat\n\nKoneksi : USB Serial\nUptime  : %d jam %d menit\nVersi   : %s" % (
        up // 3600, (up % 3600) // 60, VERSION)


def notif_text():
    return "🔔 Status Notifikasi : %s\n\nGunakan:\n/notifikasi on   → Aktifkan\n/notifikasi off  → Matikan" % (
        "ON" if notif else "OFF")


START_TEXT = """🐟 Selamat datang di Sistem Pakan Ikan Otomatis

📋 Daftar Perintah:

/status     → Status lengkap sistem
/pakan      → Beri pakan manual
/sisa       → Cek sisa pakan
/suhu       → Cek suhu air
/jadwal     → Lihat jadwal pakan
/setjadwal  → Atur jadwal (contoh: /setjadwal 07:00 17:00)
/durasi     → Atur durasi servo (contoh: /durasi 3)
/history    → Riwayat pakan
/notifikasi → On/Off notifikasi
/info       → Info perangkat"""


def start_kb():
    return kb([
        [("📊 Status", "status"), ("🍚 Sisa", "sisa")],
        [("🍽 Pakan", "pakan"), ("🌡 Suhu", "suhu")],
        [("⏰ Jadwal", "jadwal"), ("ℹ️ Info", "info")],
    ])


def back_kb():
    return kb([[("« Menu", "menu")]])


def on_feed_event(mode):
    label = "Otomatis" if mode == "auto" else "Manual"
    history.append(time.strftime("%d/%m/%Y %H:%M") + "|" + label)
    save_history()
    if notif and chat_id:
        c = cur()
        extra = ""
        if c:
            extra = "\nDurasi       : %s detik\nStatus Pakan : %s\nSuhu Air     : %s°C (DS18B20)" % (
                c["dur"], pakan_label(c), c["t"])
        send(chat_id, "✅ Pakan berhasil diberikan!\nSumber       : " + label + extra)


def serial_thread():
    global ser, state, last_state_time
    while True:
        try:
            ser = serial.Serial(PORT, 115200, timeout=0.05)
            ser.dtr = False
            ser.rts = False
            buf = b""
            log("serial opened")
            while True:
                chunk = ser.read(ser.in_waiting or 1)
                if not chunk:
                    continue
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    line = line.decode("utf-8", "replace").strip()
                    if line.startswith("STATE,"):
                        with lock:
                            state = line.split(",")
                        last_state_time = time.time()
                    elif line.startswith("EVT,FEED"):
                        parts = line.split(",")
                        threading.Thread(target=on_feed_event, args=(parts[2] if len(parts) > 2 else "manual",), daemon=True).start()
        except Exception as e:
            log("serial err", repr(e))
            time.sleep(2)


def on_callback(cq):
    data = cq.get("data") or ""
    log("cb", data)
    msg = cq.get("message") or {}
    chat = (msg.get("chat") or {}).get("id")
    mid = msg.get("message_id")
    if chat is None:
        return
    answer(cq.get("id"))
    if data == "status":
        edit(chat, mid, status_text(), back_kb())
    elif data == "sisa":
        edit(chat, mid, sisa_text(), back_kb())
    elif data == "suhu":
        edit(chat, mid, suhu_text(), back_kb())
    elif data == "jadwal":
        edit(chat, mid, jadwal_text(), back_kb())
    elif data == "info":
        edit(chat, mid, info_text(), back_kb())
    elif data == "pakan":
        if send_ser("FEED"):
            send(chat, "⏳ Sedang memberi pakan...")
        else:
            send(chat, "❌ ESP32 tidak terhubung lewat serial. Coba lagi.")
    elif data == "menu":
        edit(chat, mid, START_TEXT, start_kb())


def on_message(msg):
    global chat_id, notif
    chat = msg["chat"]["id"]
    if chat != chat_id:
        chat_id = chat
        try:
            open(CHAT_FILE, "w").write(str(chat))
        except Exception:
            pass
        log("chat id", chat)
    text = (msg.get("text") or "").strip()
    parts = text.split()
    cmd = parts[0].lower().split("@")[0] if parts else ""
    if cmd in ("/start", "/menu", "/help"):
        send(chat, START_TEXT, start_kb())
    elif cmd == "/status":
        send(chat, status_text())
    elif cmd == "/pakan":
        if send_ser("FEED"):
            send(chat, "⏳ Sedang memberi pakan...")
        else:
            send(chat, "❌ ESP32 tidak terhubung lewat serial. Coba lagi.")
    elif cmd == "/sisa":
        send(chat, sisa_text())
    elif cmd == "/suhu":
        send(chat, suhu_text())
    elif cmd == "/jadwal":
        send(chat, jadwal_text())
    elif cmd == "/setjadwal":
        new = [x for x in parts[1:] if valid_hm(x)]
        if not new:
            send(chat, "❌ Format salah!\nContoh yang benar:\n/setjadwal 07:00 17:00")
        else:
            times[:] = sorted(set(new))[:4]
            save_times()
            send(chat, "✅ Jadwal berhasil diubah!\n\n" + "\n".join(
                "Pakan %d : %s" % (i + 1, hm) for i, hm in enumerate(times)))
    elif cmd == "/durasi":
        if len(parts) > 1:
            try:
                v = int(parts[1])
            except Exception:
                v = None
            if v is not None and 1 <= v <= 15:
                send_ser("DUR,%d" % v)
                send(chat, "✅ Durasi servo berhasil diubah menjadi %d detik" % v)
            else:
                send(chat, "❌ Durasi harus antara 1 - 15 detik")
        else:
            send(chat, "❌ Durasi harus antara 1 - 15 detik")
    elif cmd == "/history":
        send(chat, history_text())
    elif cmd == "/notifikasi":
        if len(parts) > 1 and parts[1].lower() in ("on", "off"):
            notif = parts[1].lower() == "on"
            try:
                open(NOTIF_FILE, "w").write("1" if notif else "0")
            except Exception:
                pass
            send(chat, "✅ Notifikasi diaktifkan" if notif else "🔕 Notifikasi dimatikan")
        else:
            send(chat, notif_text())
    elif cmd == "/info":
        send(chat, info_text())
    else:
        send(chat, "❓ Perintah tidak dikenal. Ketik /start")


def poll_thread():
    global offset
    while True:
        p = {"timeout": 25}
        if offset:
            p["offset"] = offset
        r = tg("getUpdates", p, timeout=35)
        res = r.get("result", [])
        if not r.get("ok"):
            time.sleep(1)
            continue
        for u in res:
            offset = u["update_id"] + 1
            if u.get("message") and u["message"].get("text"):
                on_message(u["message"])
            elif u.get("callback_query"):
                on_callback(u["callback_query"])


def stream_text(c):
    return "T:%s°C pH:%s Pakan:%s %scm %s" % (c["t"], c["ph"], pakan_label(c), c["d"], c["hms"][:5])


def alarm_text(a):
    return {"empty": "Wadah pakan kosong",
            "ph": "pH air di luar batas normal",
            "temp": "Suhu air di luar batas normal",
            "food": "Sisa pakan hampir habis",
            "sonar": "Sensor jarak tidak membaca"}.get(a, a)


def main():
    global last_alarm
    threading.Thread(target=serial_thread, daemon=True).start()
    threading.Thread(target=poll_thread, daemon=True).start()
    last_stream = 0.0
    last_sync = 0.0
    last_dbg = 0.0
    synced = False
    online = None
    last_alarm = ""
    while True:
        now = time.time()
        c = cur()
        if c and now - last_state_time > 5:
            c = None
        if c:
            if online is False and chat_id and notif:
                send(chat_id, "✅ ESP32 terhubung kembali")
            online = True
            if not synced:
                synced = True
                send_ser("TIMES," + ",".join(times))
            if now - last_sync >= 15:
                last_sync = now
                send_ser("SETTIME,%d" % (int(time.time()) - 946684800))
            if c["alarm"] and c["alarm"] != last_alarm and chat_id and notif:
                send(chat_id, "⚠️ " + alarm_text(c["alarm"]))
            last_alarm = c["alarm"]
            if now - last_stream >= STREAM_EVERY and chat_id and notif:
                last_stream = now
                send(chat_id, stream_text(c))
            if now - last_dbg >= 30:
                last_dbg = now
                log("state", " ".join([c["t"], c["ph"], c["d"], c["lvl"], c["hms"], c["angle"], c["alarm"] or "-", c["dur"]]))
        else:
            if online is True and chat_id and notif:
                send(chat_id, "⚠️ ESP32 terputus - kabel serial dicabut?")
            online = False
        time.sleep(0.25)


if __name__ == "__main__":
    main()
