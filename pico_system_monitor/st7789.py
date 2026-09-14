"""
st7789.py - Minimal, self-contained MicroPython driver for ST7789 SPI TFT
displays.

Draws using the built-in `framebuf` module, then pushes the whole frame
buffer to the display in one SPI transfer.

Upload this file to the Pico alongside main.py.
"""
import time
import framebuf


class ST7789:
    def __init__(self, spi, cs, dc, rst, width=240, height=320,
                 rotation=1, x_offset=0, y_offset=0):
        """
        rotation: 0=portrait, 1=landscape, 2=portrait flipped, 3=landscape flipped
        For rotation 1/3 (landscape), pass width=240, height=320 anyway -
        the driver swaps them internally to match the physical orientation.
        """
        self.spi = spi
        self.cs = cs
        self.dc = dc
        self.rst = rst
        self.x_offset = x_offset
        self.y_offset = y_offset

        if rotation in (1, 3):
            self.width, self.height = height, width
        else:
            self.width, self.height = width, height

        self.cs.init(cs.OUT, value=1)
        self.dc.init(dc.OUT, value=0)
        self.rst.init(rst.OUT, value=1)

        self.buffer = bytearray(self.width * self.height * 2)
        self.fb = framebuf.FrameBuffer(self.buffer, self.width, self.height, framebuf.RGB565)

        self._init_display(rotation)

    # ---------------- low level ----------------
    def _cmd(self, cmd, data=None):
        self.cs.value(0)
        self.dc.value(0)
        self.spi.write(bytearray([cmd]))
        self.cs.value(1)
        if data is not None:
            self.cs.value(0)
            self.dc.value(1)
            self.spi.write(data)
            self.cs.value(1)

    def _init_display(self, rotation):
        self.rst.value(0)
        time.sleep_ms(50)
        self.rst.value(1)
        time.sleep_ms(50)

        self._cmd(0x01)  # SWRESET
        time.sleep_ms(150)
        self._cmd(0x11)  # SLPOUT
        time.sleep_ms(255)

        self._cmd(0x3A, b'\x55')  # COLMOD - 16 bit/pixel

        time.sleep_ms(10)

        # MADCTL - rotation only (plain RGB order bit, no BGR).
        # Confirmed on this panel: BGR bit had no visible effect either way,
        # so leave it off to keep things simple.
        madctl = {0: 0x00, 1: 0x60, 2: 0xC0, 3: 0xA0}.get(rotation, 0x60)
        self._cmd(0x36, bytearray([madctl]))

        # INVOFF - confirmed via testing that THIS panel needs inversion OFF
        # for correct (true red/true blue/true green) colors. Some ST77xx
        # clones need INVON instead - if colors ever look inverted again on
        # a different panel, try self._cmd(0x21) here instead.
        self._cmd(0x20)  # INVOFF

        self._cmd(0x13)  # NORON
        time.sleep_ms(10)
        self._cmd(0x29)  # DISPON
        time.sleep_ms(255)

    def _set_window(self, x0, y0, x1, y1):
        x0 += self.x_offset
        x1 += self.x_offset
        y0 += self.y_offset
        y1 += self.y_offset
        self._cmd(0x2A, bytearray([x0 >> 8, x0 & 0xFF, x1 >> 8, x1 & 0xFF]))  # CASET
        self._cmd(0x2B, bytearray([y0 >> 8, y0 & 0xFF, y1 >> 8, y1 & 0xFF]))  # RASET
        self._cmd(0x2C)  # RAMWR

    def show(self):
        """Push the whole frame buffer to the display.

        framebuf.RGB565 stores each pixel little-endian in memory, but the
        display expects big-endian (MSB first) over SPI - so byte pairs are
        swapped before sending. (Plain loop, not stepped-slice assignment -
        not all MicroPython builds support `bytearray[0::2] = ...`.)

        No R/B channel swap needed on this panel - confirmed by testing
        that plain RGB order + INVOFF gives true red/blue/green.
        """
        self._set_window(0, 0, self.width - 1, self.height - 1)

        src = self.buffer
        swapped = bytearray(len(src))
        for i in range(0, len(src), 2):
            swapped[i] = src[i + 1]
            swapped[i + 1] = src[i]

        self.cs.value(0)
        self.dc.value(1)
        self.spi.write(swapped)
        self.cs.value(1)
