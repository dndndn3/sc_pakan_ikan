import time, sys, select, json
import network
from machine import Pin, I2C, ADC, PWM, time_pulse_us
import onewire, ds18x20

TZ = 7 * 3600
DS_PIN = 4
PH_PIN = 36
TRIG = 5
ECHO = 18
SERVO_PIN = 13
BUZ_PIN = 14
LED_R = 25
LED_Y = 26
LED_G = 27
I2C_SDA = 21
I2C_SCL = 22
LCD_ADDR = 0x27
RTC_ADDR = 0x68
V7 = 1.705
SLOPE = 0.1497
FULL_CM = 4.1
LOW_CM = 1.5
PH_LO = 6.5
PH_HI = 8.5
T_LO = 25.0
T_HI = 35.0
SERVO_REST = 90
SERVO_FEED = 180


class LCD:
    def __init__(self, i2c, addr, cols=16, rows=2):
        self.i2c = i2c
        self.addr = addr
        self.cols = cols
        self.rows = rows
        self.bl = 0x08
        time.sleep_ms(60)
        for n in (0x03, 0x03, 0x03, 0x02):
            self._nibble(n)
            time.sleep_ms(5)
        self._cmd(0x28)
        self._cmd(0x0C)
        self._cmd(0x06)
        self._cmd(0x01)
        time.sleep_ms(3)

    def _nibble(self, n, rs=0):
        data = (n << 4) | self.bl | rs
        self.i2c.writeto(self.addr, bytes([data | 0x04]))
        time.sleep_us(50)
        self.i2c.writeto(self.addr, bytes([data & ~0x04]))
        time.sleep_us(60)

    def _cmd(self, c):
        self._nibble(c >> 4)
        self._nibble(c & 0x0F)
        if c < 4:
            time.sleep_ms(2)

    def _data(self, c):
        self._nibble(c >> 4, 1)
        self._nibble(c & 0x0F, 1)

    def move_to(self, col, row=0):
        self._cmd(0x80 | (0x40 * row + col))

    def putstr(self, s):
        for ch in s:
            self._data(ord(ch))

    def show(self, l1, l2=""):
        self.move_to(0, 0)
        self.putstr((l1 + " " * self.cols)[:self.cols])
        self.move_to(0, 1)
        self.putstr((l2 + " " * self.cols)[:self.cols])


i2c = I2C(0, scl=Pin(I2C_SCL), sda=Pin(I2C_SDA), freq=100000)
lcd = LCD(i2c, LCD_ADDR)
ledr = Pin(LED_R, Pin.OUT, value=0)
ledy = Pin(LED_Y, Pin.OUT, value=0)
ledg = Pin(LED_G, Pin.OUT, value=1)
servo = PWM(Pin(SERVO_PIN), freq=50)
buz = PWM(Pin(BUZ_PIN), freq=2000)
buz.duty(0)
ow = onewire.OneWire(Pin(DS_PIN))
ds = ds18x20.DS18X20(ow)
roms = ow.scan()
rom = roms[0] if roms else None
ph_adc = ADC(Pin(PH_PIN))
ph_adc.atten(ADC.ATTN_11DB)
trig = Pin(TRIG, Pin.OUT, value=0)
echo = Pin(ECHO, Pin.IN)

times = []
angle = SERVO_REST
fired = ""
rx = ""
spin_end = 0
feed_dur_ms = 3000


wlan = network.WLAN(network.STA_IF)
NETS = []
wifi_next_try = 0
wifi_was = False


def load_nets():
    try:
        for ln in open("wifi.txt").read().split("\n"):
            ln = ln.strip()
            if ln and ln[0] != "#" and "|" in ln:
                a, b = ln.split("|", 1)
                NETS.append((a.strip(), b.strip()))
    except Exception:
        pass


def wifi_up(wait_ms=8000):
    for ssid, pw in NETS:
        if wlan.isconnected():
            return True
        try:
            wlan.disconnect()
        except Exception:
            pass
        time.sleep_ms(300)
        try:
            wlan.connect(ssid, pw)
        except Exception as e:
            print("wifi err", repr(e))
            continue
        for _ in range(wait_ms // 200):
            if wlan.isconnected():
                return True
            time.sleep_ms(200)
    return wlan.isconnected()


def load_cfg():
    global V7, SLOPE, PH_LO, PH_HI, T_LO, T_HI, FULL_CM, feed_dur_ms
    try:
        c = json.loads(open(CFG).read())
        V7 = float(c.get("v7", V7))
        SLOPE = float(c.get("slope", SLOPE))
        PH_LO = float(c.get("ph_lo", PH_LO))
        PH_HI = float(c.get("ph_hi", PH_HI))
        T_LO = float(c.get("t_lo", T_LO))
        T_HI = float(c.get("t_hi", T_HI))
        FULL_CM = float(c.get("full_cm", FULL_CM))
        feed_dur_ms = int(float(c.get("feed_dur_s", feed_dur_ms / 1000.0)) * 1000)
    except Exception:
        pass


def servo_deg(d):
    servo.duty_u16(int(1638 + d * (8192 - 1638) / 180))


def beep(ms=100, n=1):
    for _ in range(n):
        buz.duty(512)
        time.sleep_ms(ms)
        buz.duty(0)
        time.sleep_ms(80)


def feed_once(tag="manual"):
    servo_deg(SERVO_FEED)
    time.sleep_ms(feed_dur_ms)
    servo_deg(SERVO_REST)
    time.sleep_ms(200)
    beep(80, 2)
    print("EVT,FEED," + tag)


def load_dur():
    global feed_dur_ms
    try:
        v = int(open("feed_dur.txt").read().strip())
        if 1 <= v <= 15:
            feed_dur_ms = v * 1000
    except Exception:
        pass


def save_dur():
    try:
        open("feed_dur.txt", "w").write(str(feed_dur_ms // 1000))
    except Exception:
        pass


def bcd2(v):
    return (v >> 4) * 10 + (v & 15)


def to_bcd(v):
    return ((v // 10) << 4) | (v % 10)


def rtc_read():
    b = i2c.readfrom_mem(RTC_ADDR, 0, 7)
    return (2000 + bcd2(b[6]), bcd2(b[5] & 31), bcd2(b[4]), bcd2(b[2] & 63), bcd2(b[1]), bcd2(b[0]))


def rtc_write(y, mo, d, h, mi, s):
    i2c.writeto_mem(RTC_ADDR, 0, bytes([to_bcd(s), to_bcd(mi), to_bcd(h), 1, to_bcd(d), to_bcd(mo), to_bcd(y % 100)]))


def load_times():
    try:
        for t in open("feed_times.txt").read().split():
            if valid_hm(t) and t not in times:
                times.append(t)
    except Exception:
        pass
    times.sort()


def save_times():
    try:
        open("feed_times.txt", "w").write(" ".join(times))
    except Exception:
        pass


def valid_hm(s):
    try:
        a, b = s.split(":")
        return 0 <= int(a) < 24 and 0 <= int(b) < 60
    except Exception:
        return False


def check_spin():
    global spin_end, angle
    if spin_end and time.ticks_diff(time.ticks_ms(), spin_end) >= 0:
        spin_end = 0
        angle = SERVO_REST
        servo_deg(SERVO_REST)


def read_cmds():
    global rx
    check_spin()
    while poller.poll(0):
        ch = sys.stdin.read(1)
        if not ch:
            break
        if ch == "\n" or ch == "\r":
            if rx:
                handle(rx)
                rx = ""
        else:
            rx += ch
            if len(rx) > 120:
                rx = ""


def pump(ms):
    t0 = time.ticks_ms()
    while True:
        read_cmds()
        if time.ticks_diff(time.ticks_ms(), t0) >= ms:
            break
        time.sleep_ms(20)


def read_ph():
    vals = []
    for _ in range(9):
        vals.append(ph_adc.read())
    vals.sort()
    v = vals[4] / 4095 * 3.3
    return v, 7 - (v - V7) / SLOPE


def ping():
    trig.value(0)
    time.sleep_us(2)
    trig.value(1)
    time.sleep_us(10)
    trig.value(0)
    us = time_pulse_us(echo, 1, 30000)
    if us < 0:
        return None
    return us / 58.0


def read_dist():
    out = []
    for _ in range(3):
        d = ping()
        if d is not None and 2.0 <= d <= 400.0:
            out.append(d)
    if not out:
        return None
    out.sort()
    return out[len(out) // 2]


def level_of(d):
    if d is None:
        return "?"
    return "FULL" if d < FULL_CM else "LOW"


def handle(line):
    global angle, times, spin_end, feed_dur_ms
    p = line.strip().split(",")
    cmd = p[0].upper() if p else ""
    if cmd == "FEED":
        feed_once("manual")
    elif cmd == "DUR" and len(p) > 1:
        try:
            v = int(float(p[1]))
            if 1 <= v <= 15:
                feed_dur_ms = v * 1000
                save_dur()
        except Exception:
            pass
    elif cmd == "ANGLE" and len(p) > 1:
        try:
            angle = max(0, min(180, int(p[1])))
            spin_end = 0
            servo_deg(angle)
        except Exception:
            pass
    elif cmd == "SPIN" and len(p) > 2:
        try:
            angle = max(0, min(180, int(p[1])))
            servo_deg(angle)
            spin_end = time.ticks_add(time.ticks_ms(), int(p[2]))
        except Exception:
            pass
    elif cmd == "BEEP":
        ms = int(p[1]) if len(p) > 1 and p[1] else 120
        n = int(p[2]) if len(p) > 2 and p[2] else 1
        beep(ms, n)
    elif cmd == "TIMES":
        new = []
        for t in p[1:]:
            t = t.strip()
            if valid_hm(t) and t not in new:
                new.append(t)
        new.sort()
        times = new
        save_times()
    elif cmd == "SETTIME" and len(p) > 1:
        try:
            t = time.localtime(int(p[1]) + TZ)
            rtc_write(t[0], t[1], t[2], t[3], t[4], t[5])
        except Exception:
            pass


poller = select.poll()
poller.register(sys.stdin, select.POLLIN)

load_cfg()
load_times()
load_dur()
load_nets()
wlan.active(True)
print("wifi", wifi_up(8000))
wifi_was = wlan.isconnected()
servo_deg(SERVO_REST)
last_alarm = ""
last_beep = time.ticks_ms()

while True:
    now = time.ticks_ms()
    if not wlan.isconnected() and time.ticks_diff(now, wifi_next_try) >= 0:
        wifi_next_try = time.ticks_add(now, 20000)
        wifi_up(3000)
    if wlan.isconnected() != wifi_was:
        wifi_was = wlan.isconnected()
        print("wifi", wifi_was)
    temp = None
    if rom:
        try:
            ds.convert_temp()
            pump(800)
            temp = ds.read_temp(rom)
        except Exception:
            temp = None
    else:
        pump(800)

    v, ph = read_ph()
    dist = read_dist()
    try:
        rt = rtc_read()
    except Exception:
        rt = None

    lvl = level_of(dist)
    ts = ("%.1f" % temp) if temp is not None else "--"
    ps = ("%.2f" % ph) if ph is not None else "--"
    dtxt = ("%.1f" % dist) if dist is not None else "--"
    l1 = "T:" + ts + "C pH:" + ps
    if rt:
        l2 = "%-4s %scm %02d%02d" % (lvl[:4], dtxt, rt[3], rt[4])
    else:
        l2 = "%-4s %scm" % (lvl[:4], dtxt)
    lcd.show(l1, l2)

    good_t = temp is not None and T_LO <= temp <= T_HI
    good_ph = ph is not None and PH_LO <= ph <= PH_HI
    good_food = dist is not None and dist < FULL_CM

    if dist is None:
        alarm = "sonar"
        ledr.value(1); ledy.value(0); ledg.value(0)
    elif good_t and good_ph and good_food:
        alarm = ""
        ledr.value(0); ledy.value(0); ledg.value(1)
    else:
        alarm = "ph" if not good_ph else ("temp" if not good_t else "food")
        ledr.value(0); ledy.value(1); ledg.value(0)

    if alarm == "sonar" and time.ticks_diff(now, last_beep) > 15000:
        last_beep = now
        beep(120, 2)

    if rt:
        hm = "%02d:%02d" % (rt[3], rt[4])
        if hm in times:
            key = "%04d%02d%02d%s" % (rt[0], rt[1], rt[2], hm)
            if key != fired:
                fired = key
                feed_once("auto")

    read_cmds()

    if rt:
        hs = "%02d:%02d:%02d" % (rt[3], rt[4], rt[5])
        ddate = "%04d-%02d-%02d" % (rt[0], rt[1], rt[2])
    else:
        hs = "--:--:--"
        ddate = ""
    print("STATE,%s,%s,%s,%s,%s,%d,%s,%s,%d,%s" % (ts, ps, dtxt, lvl, hs, angle, alarm or "-", ";".join(times) or "-", feed_dur_ms // 1000, ddate))
    time.sleep_ms(100)
