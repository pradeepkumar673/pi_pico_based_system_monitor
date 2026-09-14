"""
main.py - Runs on the Raspberry Pi Pico 2W.

Draws a "SYSTEM MONITOR" dashboard on an ST7789 TFT and updates the values
live from lines received over USB serial in the format:

    gpu_usage,gpu_temp,cpu_usage,ram_usage,fps\n

e.g.  "42,61,17,53,60\n"

MicroPython automatically runs this file on boot, so once it's saved to the
Pico as main.py, the display comes up as soon as the Pico is powered - no PC
required to *see* the UI, only to feed it live numbers.
"""

import sys
import select
import framebuf
from machine import Pin, SPI
from st7789 import ST7789

# ============================================================
# 1. WIRING / PIN CONFIG
# ============================================================
SCK_PIN  = 18   # Display SCL/SCK
MOSI_PIN = 19   # Display SDA/MOSI
CS_PIN   = 17   # Display CS
DC_PIN   = 20   # Display DC / A0
RST_PIN  = 21   # Display RES / RST
BL_PIN   = 22   # Display BL / LED (backlight) - optional, can wire to 3V3 instead

spi = SPI(0, baudrate=10_000_000, polarity=0, phase=0,
          sck=Pin(SCK_PIN), mosi=Pin(MOSI_PIN))

cs  = Pin(CS_PIN)
dc  = Pin(DC_PIN)
rst = Pin(RST_PIN)

backlight = Pin(BL_PIN, Pin.OUT)
backlight.value(1)  # backlight on

# Panel is a 240x320 ST7789. rotation=1 -> landscape, 320 wide x 240 tall.
display = ST7789(spi, cs, dc, rst, width=240, height=320, rotation=1)

W, H = 320, 240  # logical screen size after rotation

# ============================================================
# 2. COLORS
# ============================================================
def rgb565(r, g, b):
    return ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)

BLACK = rgb565(0, 0, 0)
WHITE = rgb565(255, 255, 255)
GRAY  = rgb565(140, 140, 140)
CYAN  = rgb565(0, 220, 220)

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


def text_width(text, scale=1):
    return 8 * len(text) * scale


def draw_text_centered(text, cx, y, color, scale=1):
    x = cx - text_width(text, scale) // 2
    draw_text_scaled(text, x, y, color, scale)


# ============================================================
# 4. LAYOUT
# ============================================================
MARGIN = 8
GAP = 8
BOX_W = (W - 2 * MARGIN - GAP) // 2
ROW1_Y = 30
ROW_H = 62
ROW2_Y = ROW1_Y + ROW_H + GAP
FPS_Y = ROW2_Y + ROW_H + GAP
FPS_H = H - FPS_Y - MARGIN

COL1_X = MARGIN
COL2_X = MARGIN + BOX_W + GAP

BOXES = {
    "gpu_usage": (COL1_X, ROW1_Y, BOX_W, ROW_H, "GPU USAGE", "%"),
    "gpu_temp":  (COL2_X, ROW1_Y, BOX_W, ROW_H, "GPU TEMP", "C"),
    "cpu_usage": (COL1_X, ROW2_Y, BOX_W, ROW_H, "CPU USAGE", "%"),
    "ram_usage": (COL2_X, ROW2_Y, BOX_W, ROW_H, "RAM USAGE", "%"),
    "fps":       (MARGIN, FPS_Y, W - 2 * MARGIN, FPS_H, "FPS", ""),
}

VALUE_KEYS = ["gpu_usage", "gpu_temp", "cpu_usage", "ram_usage", "fps"]


def draw_static_ui():
    fb = display.fb
    fb.fill(BLACK)
    draw_text_centered("SYSTEM MONITOR", W // 2, 6, CYAN, scale=2)
    fb.hline(0, 24, W, CYAN)

    for key, (x, y, w, h, label, unit) in BOXES.items():
        fb.rect(x, y, w, h, CYAN)
        fb.text(label, x + 6, y + 6, GRAY)


def draw_value(key, value_str):
    x, y, w, h, label, unit = BOXES[key]
    fb = display.fb

    inner_x = x + 4
    inner_y = y + 20
    inner_w = w - 8
    inner_h = h - 26
    fb.fill_rect(inner_x, inner_y, inner_w, inner_h, BLACK)

    text = value_str + unit
    scale = 4
    while text_width(text, scale) > inner_w and scale > 1:
        scale -= 1
    draw_text_scaled(text, inner_x + 4, inner_y + 4, WHITE, scale=scale)


def update_all_values(values):
    for key, val in zip(VALUE_KEYS, values):
        draw_value(key, val)


# ============================================================
# 5. MAIN LOOP - read "a,b,c,d,e\n" lines from USB serial
# ============================================================
def main():
    draw_static_ui()
    update_all_values(["--", "--", "--", "--", "--"])
    display.show()

    poll = select.poll()
    poll.register(sys.stdin, select.POLLIN)

    line_buf = ""

    while True:
        events = poll.poll(200)
        if not events:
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
                update_all_values(parts)
                display.show()
        else:
            line_buf += chunk
            if len(line_buf) > 64:
                line_buf = ""


if __name__ == "__main__":
    main()
