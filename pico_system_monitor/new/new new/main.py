"""
main.py - Runs on the Raspberry Pi Pico 2W.

Restrained dark dashboard on a 320x240 ST7789 TFT (landscape, rotation=1):

    CPU      | MEM      | DOWN
    GPU      | TEMP     | UP
    LOCAL TIME          | UPTIME

At boot/reset, displays a brief WELCOME / PRADEEPKUMAR splash screen once,
then transitions to the live monitor. Unavailable metrics display "N/A" or
"--:--:--" instead of fake zeros.

Values arrive over USB serial as:

    gpu_usage,gpu_temp,cpu_usage,ram_usage,fps,down_bytes_s,up_bytes_s,local_dt,uptime_s\n

Backward compatibility: 5-field and 7-field lines are still accepted, and
negative values / "N/A" tokens are treated as unavailable.

TEMP ALERT: when GPU temp is above TEMP_ALERT, the TEMP card blinks red using
a partial window push so updates remain smooth.

Uses the existing st7789.py driver unchanged.
"""

import gc
import sys
import select
import time
import framebuf
from machine import Pin, SPI
from st7789 import ST7789

# ============================================================
# 1. WIRING / PIN CONFIG  (unchanged)
# ============================================================
SCK_PIN  = 18
MOSI_PIN = 19
CS_PIN   = 17
DC_PIN   = 20
RST_PIN  = 21
BL_PIN   = 22

spi = SPI(0, baudrate=10_000_000, polarity=0, phase=0,
          sck=Pin(SCK_PIN), mosi=Pin(MOSI_PIN))

cs  = Pin(CS_PIN)
dc  = Pin(DC_PIN)
rst = Pin(RST_PIN)

backlight = Pin(BL_PIN, Pin.OUT)
backlight.value(1)

display = ST7789(spi, cs, dc, rst, width=240, height=320, rotation=1)

W, H = 320, 240

# ============================================================
# 2. PALETTE
# ============================================================
def rgb565(r, g, b):
    return ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)


def make_color(r, g, b):
    """Returns (accent, soft_fill) RGB565 pair."""
    return rgb565(r, g, b), rgb565(r // 3, g // 3, b // 3)


BG           = rgb565(0, 0, 0)
CARD_BG      = rgb565(0, 0, 0)
CARD_BORDER  = rgb565(42, 48, 60)
TRACK_LINE   = rgb565(48, 56, 70)
MID_LINE     = rgb565(26, 32, 42)

TEXT_PRIMARY = rgb565(242, 245, 250)
TEXT_LABEL   = rgb565(145, 155, 172)
TEXT_MUTED   = rgb565(90, 100, 118)
WHITE        = TEXT_PRIMARY

C_CPU    = make_color(75, 165, 245)    # steel blue
C_MEM    = make_color(70, 200, 145)    # soft emerald
C_GPU    = make_color(175, 120, 245)   # soft violet
C_TEMP   = make_color(245, 165, 65)    # warm amber
C_DOWN   = make_color(55, 200, 195)    # crisp teal
C_UP     = make_color(235, 115, 145)   # soft coral
C_TIME   = make_color(210, 220, 235)   # cool silver
C_UPTIME = make_color(130, 195, 235)   # ice cyan

ALERT_BG     = rgb565(175, 25, 35)
ALERT_FILL   = rgb565(105, 15, 20)
ALERT_BORDER = rgb565(245, 110, 110)

MONTHS = (
    "", "JAN", "FEB", "MAR", "APR", "MAY", "JUN",
    "JUL", "AUG", "SEP", "OCT", "NOV", "DEC",
)

# ============================================================
# 3. TEXT & FORMATTING HELPERS
# ============================================================
_CHAR_BUF = bytearray(8)
_CHAR_FB = framebuf.FrameBuffer(_CHAR_BUF, 8, 8, framebuf.MONO_HLSB)
_CHUNK_BYTES = W * 2 * 18                    # 11,520 bytes (fits full card content in 1 SPI write)
_CHUNK_BUF = bytearray(_CHUNK_BYTES)
_CHUNK_MV = memoryview(_CHUNK_BUF)

try:
    import micropython

    @micropython.viper
    def _swap_rect_viper(src: ptr8, dst: ptr8, stride: int, x_off: int, y0: int, rows: int, row_bytes: int):
        di = 0
        for r in range(rows):
            si = (y0 + r) * stride + x_off
            i = 0
            while i < row_bytes:
                dst[di] = src[si + 1]
                dst[di + 1] = src[si]
                di += 2
                si += 2
                i += 2
except Exception:
    _swap_rect_viper = None


def _swap_rect_py(src, dst, stride, x_off, y0, rows, row_bytes):
    di = 0
    for r in range(rows):
        si = (y0 + r) * stride + x_off
        for i in range(0, row_bytes, 2):
            dst[di] = src[si + i + 1]
            dst[di + 1] = src[si + i]
            di += 2


def draw_text_scaled(text, x, y, color, scale=2):
    if not text:
        return
    fb = display.fb
    step = 8 * scale
    for idx, ch in enumerate(text):
        _CHAR_FB.fill(0)
        _CHAR_FB.text(ch, 0, 0, 1)
        cx = x + idx * step
        for ty in range(8):
            for tx in range(8):
                if _CHAR_FB.pixel(tx, ty):
                    fb.fill_rect(cx + tx * scale, y + ty * scale, scale, scale, color)


def draw_text_centered(text, cx, y, color, scale=1):
    x = cx - (8 * len(text) * scale) // 2
    draw_text_scaled(text, x, y, color, scale)


def draw_text_fit(text, x, y, color, max_w, start_scale=3, band_h=0):
    scale = start_scale
    while 8 * len(text) * scale > max_w and scale > 1:
        scale -= 1
    if 8 * len(text) * scale > max_w:
        max_chars = max_w // (8 * scale)
        text = text[:max_chars]
    dy = (band_h - 8 * scale) // 2 if band_h > 8 * scale else 0
    draw_text_scaled(text, x, y + dy, color, scale)
    return scale


def draw_line_fit(text, x, y, color, max_w):
    max_chars = max_w // 8
    if len(text) > max_chars:
        text = text[:max_chars]
    display.fb.text(text, x, y, color)


def rate_parts(bps):
    """Bytes/second -> (number_string, unit_string), e.g. ('512', 'B/s'), ('1.25', 'MB/s')."""
    if bps is None:
        return "N/A", ""
    if bps == 0:
        return "0", "KB/s"
    if bps < 1024:
        return str(int(bps)), "B/s"
    kb = bps / 1024
    if kb < 1024:
        return str(int(round(kb))), "KB/s"
    mb = kb / 1024
    if mb < 9.995:
        return "%.2f" % mb, "MB/s"
    if mb < 99.95:
        return "%.1f" % mb, "MB/s"
    return str(int(round(mb))), "MB/s"


def format_datetime_parts(dt_str):
    """Parse 'YYYY-MM-DD HH:MM:SS [Day]' into (hms12_str, ampm, date_line)."""
    if not dt_str or dt_str.upper() in ("N/A", "--"):
        return "--:--:--", "", "WAITING FOR PC"
    try:
        tokens = dt_str.strip().split(" ")
        date_part = tokens[0]
        time_part = tokens[1] if len(tokens) > 1 else "--:--:--"
        day_abbr = tokens[2][:3].upper() if len(tokens) > 2 else ""

        hms = time_part[:8] if len(time_part) >= 8 else time_part
        ampm = ""
        t_parts = hms.split(":")
        if len(t_parts) == 3:
            h24 = int(t_parts[0])
            ampm = "AM" if h24 < 12 else "PM"
            h12 = h24 % 12 or 12
            hms = "%02d:%s:%s" % (h12, t_parts[1], t_parts[2])

        d_parts = date_part.split("-")
        if len(d_parts) == 3:
            m_idx = int(d_parts[1])
            mon = MONTHS[m_idx] if 1 <= m_idx <= 12 else d_parts[1]
            if day_abbr:
                date_line = "%s %s %s %s" % (day_abbr, d_parts[2], mon, d_parts[0])
            else:
                date_line = "%s %s %s" % (d_parts[2], mon, d_parts[0])
        else:
            date_line = date_part[:18]
        return hms, ampm, date_line
    except Exception:
        return "--:--:--", "", "N/A"


def format_uptime_parts(uptime_s):
    """Format uptime seconds into (hero_text, detail_text)."""
    if uptime_s is None or uptime_s < 0:
        return "N/A", "UNAVAILABLE"

    days = uptime_s // 86400
    hours = (uptime_s % 86400) // 3600
    mins = (uptime_s % 3600) // 60
    secs = uptime_s % 60

    if days >= 100:
        hero = "%dd%02dh" % (days, hours)
    elif days > 0:
        hero = "%dd %02dh" % (days, hours)
    elif hours > 0:
        hero = "%dh %02dm" % (hours, mins)
    else:
        hero = "%dm %02ds" % (mins, secs)

    if days < 100:
        detail = "%dd %02dh %02dm" % (days, hours, mins)
    else:
        detail = "%dd %02dh" % (days, hours)

    return hero, detail


# ============================================================
# 4. LAYOUT  (3 equal columns x 2 metric rows + bottom info row)
# ============================================================
MARGIN = 7
GAP = 6
COL_W = (W - 2 * MARGIN - 2 * GAP) // 3       # 98
ROW_H = 82
INFO_H = 50

COL1_X = MARGIN                               # 7
COL2_X = COL1_X + COL_W + GAP                 # 111
COL3_X = COL2_X + COL_W + GAP                 # 215
ROW1_Y = MARGIN                               # 7
ROW2_Y = ROW1_Y + ROW_H + GAP                 # 95
ROW3_Y = ROW2_Y + ROW_H + GAP                 # 183

TIME_W = 170
UPTIME_X = COL1_X + TIME_W + GAP              # 183
UPTIME_W = W - MARGIN - UPTIME_X              # 130

PAD_X = 8
LABEL_Y = 7
VALUE_Y = 19
GRAPH_TOP = 48
GRAPH_BOTTOM = 7
GRAPH_W = COL_W - 2 * PAD_X                   # 82
GRAPH_H = ROW_H - GRAPH_TOP - GRAPH_BOTTOM    # 27
HIST_MAX = GRAPH_W                            # 82 samples (~82 s at 1 Hz)

NET_MIN_SCALE = 64 * 1024                     # net sparkline floor: 64 KB/s

# key: (x, y, w, h, kind, label, unit, (accent, fill), fixed_max)
BOXES = {
    "cpu":    (COL1_X,   ROW1_Y, COL_W,    ROW_H,  "metric", "CPU",        "%",  C_CPU,    100),
    "mem":    (COL2_X,   ROW1_Y, COL_W,    ROW_H,  "metric", "MEM",        "%",  C_MEM,    100),
    "down":   (COL3_X,   ROW1_Y, COL_W,    ROW_H,  "net",    "DOWN",       None, C_DOWN,   None),
    "gpu":    (COL1_X,   ROW2_Y, COL_W,    ROW_H,  "metric", "GPU",        "%",  C_GPU,    100),
    "temp":   (COL2_X,   ROW2_Y, COL_W,    ROW_H,  "metric", "TEMP",       "C",  C_TEMP,   100),
    "up":     (COL3_X,   ROW2_Y, COL_W,    ROW_H,  "net",    "UP",         None, C_UP,     None),
    "time":   (COL1_X,   ROW3_Y, TIME_W,   INFO_H, "time",   "LOCAL TIME", None, C_TIME,   None),
    "uptime": (UPTIME_X, ROW3_Y, UPTIME_W, INFO_H, "uptime", "UPTIME",     None, C_UPTIME, None),
}
GRAPH_KEYS = ["cpu", "mem", "gpu", "temp", "down", "up"]
KEYS = ["cpu", "mem", "down", "gpu", "temp", "up", "time", "uptime"]

history = {k: [] for k in GRAPH_KEYS}
current = {k: None for k in KEYS}

# ---- temperature alert ----
TEMP_ALERT = 87      # blink when GPU temp is ABOVE this (deg C)
BLINK_MS = 500
alert = {"on": False, "blink": False, "t": 0}


def draw_card_frame(x, y, w, h, bg, border_c, accent_c):
    fb = display.fb
    fb.fill_rect(x, y, w, h, bg)
    fb.rect(x, y, w, h, border_c)
    fb.fill_rect(x + 1, y + 1, w - 2, 2, accent_c)


def draw_info_box(x, y, w, h, kind, label, bright):
    draw_card_frame(x, y, w, h, CARD_BG, CARD_BORDER, bright)
    tx = x + PAD_X
    inner_w = w - 2 * PAD_X
    draw_line_fit(label, tx, y + 6, TEXT_LABEL, inner_w)

    if kind == "time":
        has_time = bool(current["time"])
        hms, ampm, date_line = format_datetime_parts(current["time"])
        val_c = TEXT_PRIMARY if has_time else TEXT_MUTED
        sub_c = TEXT_LABEL if has_time else TEXT_MUTED
        draw_text_fit(hms, tx, y + 17, val_c, inner_w - 20, start_scale=2)
        if ampm:
            display.fb.text(ampm, tx + 8 * len(hms) * 2 + 4, y + 24, TEXT_LABEL)
        draw_line_fit(date_line, tx, y + 37, sub_c, inner_w)
    else:
        up_val = current["uptime"]
        has_up = up_val is not None and up_val >= 0
        hero, detail = format_uptime_parts(up_val)
        val_c = bright if has_up else TEXT_MUTED
        sub_c = TEXT_LABEL if has_up else TEXT_MUTED
        draw_text_fit(hero, tx, y + 17, val_c, inner_w, start_scale=2, band_h=16)
        if not has_up and not link_alive():
            detail = "WAITING FOR PC"
        draw_line_fit(detail, tx, y + 37, sub_c, inner_w)


def link_alive():
    return any(current[k] is not None for k in KEYS)


def draw_box(key):
    x, y, w, h, kind, label, unit, (bright, dim), vmax = BOXES[key]
    if kind in ("time", "uptime"):
        draw_info_box(x, y, w, h, kind, label, bright)
        return

    fb = display.fb
    is_net = kind == "net"
    is_alert = key == "temp" and alert["blink"]

    if is_alert:
        bg, border_c, accent_c = ALERT_BG, ALERT_BORDER, WHITE
        label_c, val_c, line_c, fill_c, base_c = WHITE, WHITE, WHITE, ALERT_FILL, ALERT_BORDER
    else:
        bg, border_c, accent_c = CARD_BG, CARD_BORDER, bright
        label_c, val_c, line_c, fill_c, base_c = TEXT_LABEL, TEXT_PRIMARY, bright, dim, TRACK_LINE

    draw_card_frame(x, y, w, h, bg, border_c, accent_c)

    tx = x + PAD_X
    inner_w = w - 2 * PAD_X
    draw_line_fit(label, tx, y + LABEL_Y, label_c, inner_w)

    val = current[key]
    if is_net:
        num, unit_txt = rate_parts(val)
        if unit_txt:
            draw_line_fit(unit_txt, x + w - PAD_X - 8 * len(unit_txt), y + LABEL_Y, label_c, inner_w)
        if val is None:
            draw_text_scaled("N/A", tx, y + VALUE_Y + 4, TEXT_MUTED, 2)
        else:
            draw_text_fit(num, tx, y + VALUE_Y, val_c, inner_w, start_scale=3, band_h=24)
    else:
        if val is None:
            draw_text_scaled("N/A", tx, y + VALUE_Y + 4, TEXT_MUTED, 2)
        else:
            num_txt = str(val)
            used = draw_text_fit(num_txt, tx, y + VALUE_Y, val_c, inner_w - 10, start_scale=3, band_h=24)
            dy = (24 - 8 * used) // 2 if 24 > 8 * used else 0
            ux = tx + 8 * len(num_txt) * used + 2
            uy = y + VALUE_Y + dy + (8 * used - 8) - 1
            if ux + 8 <= x + w - PAD_X:
                fb.text(unit, ux, uy, label_c)

    # Clear sparkline with subtle 50% dotted reference & baseline
    gx = x + PAD_X
    gy = y + GRAPH_TOP
    base_y = gy + GRAPH_H - 1
    mid_y = gy + GRAPH_H // 2
    if not is_alert:
        for mx in range(gx, gx + GRAPH_W, 4):
            fb.pixel(mx, mid_y, MID_LINE)
    fb.hline(gx, base_y, GRAPH_W, base_c)

    hist = history[key][-GRAPH_W:]
    valid_vals = [v for v in hist if v is not None]
    if not valid_vals:
        return

    if vmax is None:
        peak = max(valid_vals)
        vmax = peak if peak > NET_MIN_SCALE else NET_MIN_SCALE

    offset = GRAPH_W - len(hist)
    prev_px = prev_py = None
    for i, v in enumerate(hist):
        if v is None:
            prev_px = prev_py = None
            continue
        if v < 0:
            v = 0
        elif v > vmax:
            v = vmax
        py = base_y - (v * (GRAPH_H - 1)) // vmax
        px = gx + offset + i
        if py < base_y:
            fb.vline(px, py, base_y - py, fill_c)
        if prev_px is not None:
            fb.line(prev_px, prev_py, px, py, line_c)
            if prev_py + 1 <= base_y and py + 1 <= base_y:
                fb.line(prev_px, prev_py + 1, px, py + 1, line_c)
        else:
            fb.pixel(px, py, line_c)
            if py + 1 <= base_y:
                fb.pixel(px, py + 1, line_c)
        prev_px, prev_py = px, py


def draw_all():
    display.fb.fill(BG)
    for k in KEYS:
        draw_box(k)


def push_sample(key, v):
    current[key] = v
    h = history[key]
    h.append(v)
    if len(h) > HIST_MAX:
        h.pop(0)


# ============================================================
# 4b. STARTUP WELCOME SCREEN (once per boot/reset)
# ============================================================
def show_welcome():
    fb = display.fb
    fb.fill(BG)
    accent = C_UPTIME[0]
    fb.hline(100, 74, 120, accent)
    draw_text_centered("WELCOME", W // 2, 90, TEXT_PRIMARY, scale=3)
    draw_text_centered("PRADEEPKUMAR", W // 2, 126, accent, scale=2)
    fb.hline(100, 156, 120, accent)
    show_screen()
    time.sleep_ms(2000)
    gc.collect()


# ============================================================
# 4c. FAST STREAMING SCREEN FLUSH (11.5KB chunk buffer + Viper byte-swap)
# ============================================================
def push_rect(x, y, w, h):
    """Stream a rectangle to the ST7789 in large pre-swapped chunks (instant, no wipe)."""
    d = display
    d._set_window(x, y, x + w - 1, y + h - 1)
    src = d.buffer
    dst = _CHUNK_BUF
    mv = _CHUNK_MV
    stride = d.width * 2
    x_off = x * 2
    row_bytes = w * 2
    rows_per_chunk = _CHUNK_BYTES // row_bytes
    if rows_per_chunk < 1:
        rows_per_chunk = 1
    swap_fn = _swap_rect_viper if _swap_rect_viper is not None else _swap_rect_py

    d.cs.value(0)
    d.dc.value(1)
    cur_y = y
    rem = h
    while rem > 0:
        rows = rem if rem < rows_per_chunk else rows_per_chunk
        swap_fn(src, dst, stride, x_off, cur_y, rows, row_bytes)
        d.spi.write(mv[:rows * row_bytes])
        cur_y += rows
        rem -= rows
    d.cs.value(1)


def show_screen():
    push_rect(0, 0, W, H)


def show_box(key):
    """Push ONLY one card's rectangle to the display for smooth alert blinking."""
    b = BOXES[key]
    push_rect(b[0], b[1], b[2], b[3])


def show_card_content(key):
    """Push ONLY the dynamic inner region of a card in a single atomic SPI write."""
    b = BOXES[key]
    x, y, w, h, kind = b[0], b[1], b[2], b[3], b[4]
    if kind in ("time", "uptime"):
        push_rect(x + PAD_X, y + 16, w - 2 * PAD_X, h - 18)
    else:
        push_rect(x + PAD_X, y + LABEL_Y, w - 2 * PAD_X, h - LABEL_Y - GRAPH_BOTTOM + 1)


def refresh_alert_state():
    """Call after current['temp'] changes. Starts/stops the alert."""
    t = current["temp"]
    active = t is not None and t > TEMP_ALERT
    if active and not alert["on"]:
        alert["blink"] = True
        alert["t"] = time.ticks_ms()
    elif not active:
        alert["blink"] = False
    alert["on"] = active


def update_blink():
    """Call every loop pass: flips the TEMP card red <-> normal on a timer."""
    if not alert["on"]:
        return
    now = time.ticks_ms()
    if time.ticks_diff(now, alert["t"]) >= BLINK_MS:
        alert["t"] = now
        alert["blink"] = not alert["blink"]
        draw_box("temp")
        show_box("temp")


# ============================================================
# 5. SERIAL PARSING & MAIN LOOP
# ============================================================
STALE_MS = 3500


def parse_opt_int(token):
    t = token.strip()
    if not t or t.upper() in ("N/A", "--", "NONE"):
        return None
    v = int(t)
    return None if v < 0 else v


def apply_packet(parts):
    n_parts = len(parts)
    if n_parts not in (5, 7, 9):
        return False
    try:
        gpu = parse_opt_int(parts[0])
        temp = parse_opt_int(parts[1])
        cpu = parse_opt_int(parts[2])
        ram = parse_opt_int(parts[3])
        _fps = parse_opt_int(parts[4])

        if n_parts >= 7:
            down = parse_opt_int(parts[5])
            up = parse_opt_int(parts[6])
        else:
            down = None
            up = None

        if n_parts == 9:
            dt_raw = parts[7].strip()
            dt_val = None if (not dt_raw or dt_raw.upper() in ("N/A", "--")) else dt_raw
            uptime_val = parse_opt_int(parts[8])
        else:
            dt_val = None
            uptime_val = None
    except ValueError:
        return False

    push_sample("gpu", gpu)
    push_sample("temp", temp)
    push_sample("cpu", cpu)
    push_sample("mem", ram)
    push_sample("down", down)
    push_sample("up", up)
    current["time"] = dt_val
    current["uptime"] = uptime_val
    return True


def main():
    show_welcome()

    draw_all()
    show_screen()

    poll = select.poll()
    poll.register(sys.stdin, select.POLLIN)

    line_buf = ""
    last_rx = time.ticks_ms()
    stale = True
    prev_uptime_key = None

    while True:
        update_blink()
        events = poll.poll(200)
        if not events:
            if not stale and time.ticks_diff(time.ticks_ms(), last_rx) > STALE_MS:
                stale = True
                prev_uptime_key = None
                for k in KEYS:
                    current[k] = None
                refresh_alert_state()
                draw_all()
                show_screen()
            continue

        chunk = sys.stdin.read(1)
        if not chunk:
            continue

        if chunk == "\n":
            line = line_buf.strip()
            line_buf = ""
            if not line:
                continue

            if not apply_packet(line.split(",")):
                continue

            refresh_alert_state()
            was_stale = stale
            last_rx = time.ticks_ms()
            stale = False
            draw_all()
            if was_stale:
                show_screen()
                prev_uptime_key = format_uptime_parts(current["uptime"])
            else:
                for k in KEYS:
                    if k == "uptime":
                        up_key = format_uptime_parts(current["uptime"])
                        if up_key == prev_uptime_key:
                            continue
                        prev_uptime_key = up_key
                    if k == "temp" and alert["on"]:
                        show_box(k)
                    else:
                        show_card_content(k)
        else:
            line_buf += chunk
            if len(line_buf) > 160:
                line_buf = ""


if __name__ == "__main__":
    main()
