"""
main.py - Runs on the Raspberry Pi Pico 2W.

Task-Manager-style dashboard on an ST7789 TFT, 3 columns:

    CPU   | MEM   | DOWN
    GPU   | TEMP  | UP

DOWN is stacked above UP in the right-hand column. Each box has a value and a
scrolling history graph (newest on the right).

Values arrive over USB serial as:

    gpu_usage,gpu_temp,cpu_usage,ram_usage,fps,down_bytes_s,up_bytes_s\n

The old 5-field format (no network values) is still accepted; the DOWN/UP
boxes then just show "--". fps is received but not displayed.

TEMP ALERT: when GPU temp is above TEMP_ALERT, the TEMP box background blinks
red. Only that box is redrawn/pushed while blinking, so it stays smooth.

Uses the existing st7789.py driver unchanged.
"""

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
# 2. COLORS
# ============================================================
def rgb565(r, g, b):
    return ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)


def make_color(r, g, b):
    """Returns (bright, dim) RGB565 pair. Dim is used for graph fill/grid."""
    return rgb565(r, g, b), rgb565(r // 5, g // 5, b // 5)


BLACK = rgb565(0, 0, 0)
WHITE = rgb565(255, 255, 255)
GRAY  = rgb565(150, 150, 150)

C_CPU  = make_color(30, 160, 230)   # blue
C_MEM  = make_color(60, 200, 90)    # green
C_GPU  = make_color(190, 90, 230)   # purple
C_TEMP = make_color(245, 150, 40)   # orange
C_DOWN = make_color(0, 205, 175)    # teal
C_UP   = make_color(240, 90, 140)   # pink
RED      = rgb565(210, 0, 0)        # alert background
DARK_RED = rgb565(110, 0, 0)        # graph bars on the alert background

# ============================================================
# 3. TEXT HELPERS
# ============================================================
def draw_text_scaled(text, x, y, color, scale=2):
    tw, th = 8 * len(text), 8
    tmp = framebuf.FrameBuffer(bytearray(tw * th // 8 + tw), tw, th, framebuf.MONO_HLSB)
    tmp.text(text, 0, 0, 1)
    fb = display.fb
    for ty in range(th):
        for tx in range(tw):
            if tmp.pixel(tx, ty):
                fb.fill_rect(x + tx * scale, y + ty * scale, scale, scale, color)


def draw_value(text, x, y, color, max_w):
    """Big value text: scale 3, shrunk automatically if it would not fit."""
    scale = 3
    while 8 * len(text) * scale > max_w and scale > 1:
        scale -= 1
    draw_text_scaled(text, x, y, color, scale)


def rate_parts(bps):
    """Bytes/second -> (number_string, unit_string), e.g. ('1.25', 'MB/s').

    Number is at most 4 characters so it fits the big value font.
    """
    if bps is None:
        return "--", ""
    kb = bps / 1024
    if kb < 1024:
        return str(int(kb)), "KB/s"
    mb = kb / 1024
    if mb < 10:
        return "%.2f" % mb, "MB/s"
    if mb < 100:
        return "%.1f" % mb, "MB/s"
    return str(int(mb)), "MB/s"


# ============================================================
# 4. LAYOUT  (3 columns: two narrow + one wide network column)
# ============================================================
MARGIN = 6
GAP = 6
SMALL_W = 88                                        # CPU / MEM / GPU / TEMP
NET_W = W - 2 * MARGIN - 2 * GAP - 2 * SMALL_W      # 120 (DOWN / UP)
BOX_H = (H - 2 * MARGIN - GAP) // 2                 # 111

COL1_X = MARGIN
COL2_X = COL1_X + SMALL_W + GAP
COL3_X = COL2_X + SMALL_W + GAP
ROW1_Y = MARGIN
ROW2_Y = ROW1_Y + BOX_H + GAP

# Inside each box (offsets from box top-left)
TEXT_X = 7
LABEL_Y = 7          # scale-2 label
VALUE_Y = 28         # scale-3 value (24 px tall -> ends at 52)
CAPTION_Y = 55       # net boxes only: small "max ..." line
GRAPH_PAD_X = 7
GRAPH_TOP = 58       # normal boxes
GRAPH_TOP_NET = 67   # net boxes (room for the caption line)
GRAPH_PAD_BOTTOM = 7
PX_PER_SAMPLE = 1
HIST_MAX = (NET_W - 2 * GRAPH_PAD_X) // PX_PER_SAMPLE   # widest graph = 106 samples
                                                        # (~106 s at 1 update/s)

NET_MIN_SCALE = 128 * 1024                   # net graph never scales below 128 KB/s

# key: (x, y, w, h, label, unit, (bright, dim), fixed_max)
#   unit: "%" or "C" for plain numbers, None for network rates
#   fixed_max: graph full-scale value, or None = auto-scale to recent peak
BOXES = {
    "cpu":  (COL1_X, ROW1_Y, SMALL_W, BOX_H, "CPU",  "%",  C_CPU,  100),
    "mem":  (COL2_X, ROW1_Y, SMALL_W, BOX_H, "MEMORY",  "%",  C_MEM,  100),
    "gpu":  (COL1_X, ROW2_Y, SMALL_W, BOX_H, "GPU",  "%",  C_GPU,  100),
    "temp": (COL2_X, ROW2_Y, SMALL_W, BOX_H, "TEMP", "C",  C_TEMP, 100),
    "down": (COL3_X, ROW1_Y, NET_W,   BOX_H, "DOWN", None, C_DOWN, None),
    "up":   (COL3_X, ROW2_Y, NET_W,   BOX_H, "UP",   None, C_UP,   None),
}
KEYS = ["cpu", "mem", "gpu", "temp", "down", "up"]

history = {k: [] for k in KEYS}
current = {k: None for k in KEYS}            # None -> shows "--"

# ---- temperature alert ----
TEMP_ALERT = 87      # blink when GPU temp is ABOVE this (deg C)
BLINK_MS = 500       # time between red / normal flips
alert = {"on": False, "blink": False, "t": 0}   # blink=True -> box currently red


def draw_box(key):
    x, y, w, h, label, unit, (bright, dim), vmax = BOXES[key]
    fb = display.fb
    is_net = unit is None

    # Normal colors: black background, border/value/graph-line in the box color.
    # Red phase of the temp alert: red background, white text/border/line,
    # dark-red graph bars (so the content stays readable on red).
    if key == "temp" and alert["blink"]:
        bg, border_c, text_c, line_c, fill_c = RED, WHITE, WHITE, WHITE, DARK_RED
    else:
        bg, border_c, text_c, line_c, fill_c = BLACK, bright, bright, bright, dim

    # graph geometry for this box
    gx = x + GRAPH_PAD_X
    gw = w - 2 * GRAPH_PAD_X
    gy = y + (GRAPH_TOP_NET if is_net else GRAPH_TOP)
    gh = h - (gy - y) - GRAPH_PAD_BOTTOM
    n = gw // PX_PER_SAMPLE
    hist = history[key][-n:]                 # only the part that fits

    # clear + border
    fb.fill_rect(x, y, w, h, bg)
    fb.rect(x, y, w, h, border_c)

    # graph scale
    if vmax is None:
        peak = max(hist) if hist else 0
        vmax = peak if peak > NET_MIN_SCALE else NET_MIN_SCALE

    # label + big value
    draw_text_scaled(label, x + TEXT_X, y + LABEL_Y, WHITE, scale=2)
    val = current[key]
    inner_w = w - 2 * TEXT_X
    if is_net:
        num, unit_txt = rate_parts(val)
        draw_value(num, x + TEXT_X, y + VALUE_Y, text_c, inner_w)
        # unit at the right end of the label row
        if unit_txt:
            fb.text(unit_txt, x + w - TEXT_X - 8 * len(unit_txt), y + LABEL_Y + 4, GRAY)
        # current graph scale under the value
        mnum, munit = rate_parts(vmax)
        fb.text("max " + mnum + munit, x + TEXT_X, y + CAPTION_Y, GRAY)
    else:
        text = "--" if val is None else str(val) + unit
        draw_value(text, x + TEXT_X, y + VALUE_Y, text_c, inner_w)

    # graph frame + faint 50% gridline
    fb.rect(gx - 1, gy - 1, gw + 2, gh + 2, fill_c)
    fb.hline(gx, gy + gh // 2, gw, fill_c)

    # history: newest on the right, filled bars + bright top line
    offset = n - len(hist)
    base = gy + gh - 1
    prev_px = prev_py = None
    for i in range(len(hist)):
        v = hist[i]
        if v < 0:
            v = 0
        elif v > vmax:
            v = vmax
        py = base - (v * (gh - 1)) // vmax
        px = gx + (offset + i) * PX_PER_SAMPLE
        fb.fill_rect(px, py, PX_PER_SAMPLE, base - py + 1, fill_c)
        if prev_px is not None:
            fb.line(prev_px, prev_py, px, py, line_c)
        prev_px, prev_py = px, py


def draw_all():
    for k in KEYS:
        draw_box(k)


def push_sample(key, v):
    current[key] = v
    h = history[key]
    h.append(v)
    if len(h) > HIST_MAX:
        h.pop(0)


# ============================================================
# 4b. PARTIAL SCREEN UPDATE + TEMP ALERT
# ============================================================
def show_box(key):
    """Push ONLY one box's rectangle to the display (much faster than show()).

    Same byte-swap as ST7789.show(), but limited to the box region, one row
    at a time, so it needs only a small reusable buffer.
    """
    x, y, w, h = BOXES[key][0], BOXES[key][1], BOXES[key][2], BOXES[key][3]
    d = display
    d._set_window(x, y, x + w - 1, y + h - 1)
    buf = d.buffer
    stride = d.width * 2
    n = w * 2
    row = bytearray(n)
    d.cs.value(0)
    d.dc.value(1)
    for r in range(y, y + h):
        s = r * stride + x * 2
        for i in range(0, n, 2):
            row[i] = buf[s + i + 1]
            row[i + 1] = buf[s + i]
        d.spi.write(row)
    d.cs.value(1)


def refresh_alert_state():
    """Call after current['temp'] changes. Starts/stops the alert."""
    t = current["temp"]
    active = t is not None and t > TEMP_ALERT
    if active and not alert["on"]:
        alert["blink"] = True            # begin on the red phase immediately
        alert["t"] = time.ticks_ms()
    elif not active:
        alert["blink"] = False
    alert["on"] = active


def update_blink():
    """Call every loop pass: flips the TEMP box red <-> normal on a timer."""
    if not alert["on"]:
        return
    now = time.ticks_ms()
    if time.ticks_diff(now, alert["t"]) >= BLINK_MS:
        alert["t"] = now
        alert["blink"] = not alert["blink"]
        draw_box("temp")
        show_box("temp")


# ============================================================
# 5. MAIN LOOP
# ============================================================
STALE_MS = 3000     # no data for this long -> show "--"


def main():
    draw_all()
    display.show()

    poll = select.poll()
    poll.register(sys.stdin, select.POLLIN)

    line_buf = ""
    last_rx = time.ticks_ms()
    stale = True

    while True:
        update_blink()
        events = poll.poll(200)
        if not events:
            if not stale and time.ticks_diff(time.ticks_ms(), last_rx) > STALE_MS:
                stale = True
                for k in KEYS:
                    current[k] = None
                refresh_alert_state()
                draw_all()
                display.show()
            continue

        chunk = sys.stdin.read(1)
        if not chunk:
            continue

        if chunk == "\n":
            line = line_buf.strip()
            line_buf = ""
            if not line:
                continue

            parts = line.split(",")
            if len(parts) != 5 and len(parts) != 7:
                continue
            try:
                vals = [int(p) for p in parts]
            except ValueError:
                continue

            # vals: gpu, temp, cpu, ram, fps, [down, up]
            push_sample("gpu", vals[0])
            push_sample("temp", vals[1])
            push_sample("cpu", vals[2])
            push_sample("mem", vals[3])
            if len(vals) == 7:
                push_sample("down", vals[5])
                push_sample("up", vals[6])

            refresh_alert_state()
            last_rx = time.ticks_ms()
            stale = False
            draw_all()
            display.show()
        else:
            line_buf += chunk
            if len(line_buf) > 64:
                line_buf = ""


if __name__ == "__main__":
    main()
