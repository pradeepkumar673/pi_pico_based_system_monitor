"""
main.py - Runs on the Raspberry Pi Pico 2W.

Task-Manager-style dashboard on an ST7789 TFT: a 2x2 grid of boxes
(CPU, MEM, GPU, GPU TEMP), each with a big value and a scrolling history
graph. Values arrive over USB serial in the SAME format as before:

    gpu_usage,gpu_temp,cpu_usage,ram_usage,fps\n

(fps is still accepted but no longer shown, so monitor.py needs no changes.)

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


# ============================================================
# 4. LAYOUT  (2 columns x 2 rows)
# ============================================================
MARGIN = 6
GAP = 6
BOX_W = (W - 2 * MARGIN - GAP) // 2     # 151
BOX_H = (H - 2 * MARGIN - GAP) // 2     # 111

COL1_X = MARGIN
COL2_X = MARGIN + BOX_W + GAP
ROW1_Y = MARGIN
ROW2_Y = MARGIN + BOX_H + GAP

# Graph geometry inside each box (relative offsets)
GRAPH_PAD_X = 7
GRAPH_TOP = 60                          # distance from box top
GRAPH_PAD_BOTTOM = 7
GRAPH_W = BOX_W - 2 * GRAPH_PAD_X       # 137
GRAPH_H = BOX_H - GRAPH_TOP - GRAPH_PAD_BOTTOM
PX_PER_SAMPLE = 2
N_SAMPLES = GRAPH_W // PX_PER_SAMPLE    # ~68 samples (~68 s at 1 update/s)

# key: (x, y, label, unit, (bright, dim), max_value_for_graph)
BOXES = {
    "cpu":  (COL1_X, ROW1_Y, "CPU",  "%", C_CPU,  100),
    "mem":  (COL2_X, ROW1_Y, "MEM",  "%", C_MEM,  100),
    "gpu":  (COL1_X, ROW2_Y, "GPU",  "%", C_GPU,  100),
    "temp": (COL2_X, ROW2_Y, "TEMP", "C", C_TEMP, 100),
}
KEYS = ["cpu", "mem", "gpu", "temp"]

history = {k: [] for k in KEYS}
current = {k: None for k in KEYS}       # None -> shows "--"


def draw_box(key):
    x, y, label, unit, (bright, dim), vmax = BOXES[key]
    fb = display.fb

    # clear + border
    fb.fill_rect(x, y, BOX_W, BOX_H, BLACK)
    fb.rect(x, y, BOX_W, BOX_H, bright)

    # label + big value
    draw_text_scaled(label, x + 8, y + 7, WHITE, scale=2)
    val = current[key]
    text = "--" if val is None else str(val) + unit
    draw_text_scaled(text, x + 8, y + 28, bright, scale=3)

    # graph frame
    gx = x + GRAPH_PAD_X
    gy = y + GRAPH_TOP
    fb.rect(gx - 1, gy - 1, GRAPH_W + 2, GRAPH_H + 2, dim)
    # faint horizontal gridlines at 50%
    fb.hline(gx, gy + GRAPH_H // 2, GRAPH_W, dim)

    # history: newest on the right, filled bars + bright top line
    hist = history[key]
    offset = N_SAMPLES - len(hist)
    base = gy + GRAPH_H - 1
    prev_px = prev_py = None
    for i in range(len(hist)):
        v = hist[i]
        if v < 0:
            v = 0
        elif v > vmax:
            v = vmax
        py = base - (v * (GRAPH_H - 1)) // vmax
        px = gx + (offset + i) * PX_PER_SAMPLE
        fb.fill_rect(px, py, PX_PER_SAMPLE, base - py + 1, dim)
        if prev_px is not None:
            fb.line(prev_px, prev_py, px, py, bright)
        prev_px, prev_py = px, py


def draw_all():
    for k in KEYS:
        draw_box(k)


def push_sample(key, v):
    current[key] = v
    h = history[key]
    h.append(v)
    if len(h) > N_SAMPLES:
        h.pop(0)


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
        events = poll.poll(200)
        if not events:
            if not stale and time.ticks_diff(time.ticks_ms(), last_rx) > STALE_MS:
                stale = True
                for k in KEYS:
                    current[k] = None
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
            if len(parts) == 5:
                try:
                    gpu = int(parts[0])
                    temp = int(parts[1])
                    cpu = int(parts[2])
                    ram = int(parts[3])
                    # parts[4] = fps, ignored
                except ValueError:
                    continue
                push_sample("gpu", gpu)
                push_sample("temp", temp)
                push_sample("cpu", cpu)
                push_sample("mem", ram)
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
