"""Emulated displays: SSD1306/SH1106 OLED and HD44780 LCD on a PCF8574 backpack."""

from __future__ import annotations

from typing import Any

from .. import render
from ..device import I2CDevice, Param

# ---------------------------------------------------------------------------
# SSD1306 command -> number of argument bytes
_SSD1306_ARGS = {
    0x20: 1, 0x21: 2, 0x22: 2, 0x26: 6, 0x27: 6, 0x29: 5, 0x2A: 5, 0x81: 1, 0x8D: 1,
    0xA3: 2, 0xA8: 1, 0xAD: 1, 0xD3: 1, 0xD5: 1, 0xD6: 1, 0xD8: 1, 0xD9: 1, 0xDA: 1, 0xDB: 1,
}


class SSD1306(I2CDevice):
    """SSD1306 (or SH1106) monochrome OLED controller, I2C interface.

    Rendering models a typical module: drivers that use segment remap
    (0xA1) and COM scan remap (0xC8) produce an upright picture.
    """

    description = "SSD1306 / SH1106 OLED display (128x64, 128x32, ...)"
    default_address = 0x3C

    width = Param(128, "pixels", signal=False, type=int)
    height = Param(64, "pixels (multiple of 8)", signal=False, type=int)
    controller = Param("ssd1306", "'ssd1306' or 'sh1106'", signal=False, type=str)

    def __init__(self, **options: Any):
        super().__init__(**options)
        self.sh1106 = self.controller.lower() == "sh1106"
        self.ram_width = 132 if self.sh1106 else 128
        self.col_offset = 2 if self.sh1106 and self.width == 128 else 0
        self.pages = 8
        self.ram = [bytearray(self.ram_width) for _ in range(self.pages)]
        self.display_on = False
        self.inverted = False
        self.entire_on = False
        self.contrast = 0x7F
        self.seg_remap = False
        self.com_remap = False
        self.addr_mode = 2  # page addressing after reset
        self.col_start, self.col_end = 0, self.ram_width - 1
        self.page_start, self.page_end = 0, self.pages - 1
        self.col = 0
        self.page = 0
        self.frames = 0
        self._pending: list[int] = []  # current command + args (persists across transactions)
        self._ctrl_expected = True
        self._co = False
        self._dc = False

    # -- I2C ------------------------------------------------------------
    def i2c_start(self, read: bool) -> None:
        self._ctrl_expected = True

    def i2c_write(self, data: bytes) -> None:
        for b in data:
            if self._ctrl_expected:
                self._co, self._dc = bool(b & 0x80), bool(b & 0x40)
                self._ctrl_expected = False
                continue
            if self._dc:
                self._data(b)
            else:
                self._command_byte(b)
            if self._co:
                self._ctrl_expected = True

    def i2c_read(self, n: int) -> bytes:
        return bytes([0x00 if self.display_on else 0x40]) * n  # status byte

    def i2c_stop(self) -> None:
        self.frames += 1

    # -- controller -------------------------------------------------------
    def _command_byte(self, b: int) -> None:
        self._pending.append(b)
        need = _SSD1306_ARGS.get(self._pending[0], 0)
        if self.sh1106 and self._pending[0] in (0x20, 0x21, 0x22):
            need = 0
        if len(self._pending) > need:
            cmd, args = self._pending[0], self._pending[1:]
            self._pending = []
            self._command(cmd, args)

    def _command(self, c: int, a: list[int]) -> None:
        if c <= 0x0F:
            self.col = (self.col & 0xF0) | c
        elif c <= 0x1F:
            self.col = ((self.col & 0x0F) | ((c & 0x0F) << 4)) % self.ram_width
        elif c == 0x20 and not self.sh1106:
            self.addr_mode = a[0] & 3
        elif c == 0x21 and not self.sh1106:
            self.col_start, self.col_end = a[0] % self.ram_width, a[1] % self.ram_width
            self.col = self.col_start
        elif c == 0x22 and not self.sh1106:
            self.page_start, self.page_end = a[0] & 7, a[1] & 7
            self.page = self.page_start
        elif c == 0x81:
            self.contrast = a[0]
        elif c in (0xA0, 0xA1):
            self.seg_remap = c == 0xA1
        elif c in (0xA4, 0xA5):
            self.entire_on = c == 0xA5
        elif c in (0xA6, 0xA7):
            self.inverted = c == 0xA7
        elif c in (0xAE, 0xAF):
            self.display_on = c == 0xAF
        elif 0xB0 <= c <= 0xB7:
            self.page = c & 7
        elif c in (0xC0, 0xC8):
            self.com_remap = c == 0xC8
        # everything else (timing, charge pump, scrolling, ...) is accepted and ignored

    def _data(self, b: int) -> None:
        self.ram[self.page][self.col] = b
        if self.addr_mode == 0:  # horizontal
            if self.col >= self.col_end:
                self.col = self.col_start
                self.page = self.page_start if self.page >= self.page_end else self.page + 1
            else:
                self.col += 1
        elif self.addr_mode == 1:  # vertical
            if self.page >= self.page_end:
                self.page = self.page_start
                self.col = self.col_start if self.col >= self.col_end else self.col + 1
            else:
                self.page += 1
        else:  # page mode
            self.col = (self.col + 1) % self.ram_width

    # -- output -----------------------------------------------------------
    def pixel(self, x: int, y: int) -> bool:
        """Pixel as seen on the physical panel."""
        if not self.display_on:
            return False
        if self.entire_on:
            return True
        seg = x + self.col_offset
        col = seg if self.seg_remap else self.ram_width - 1 - seg
        row = y if self.com_remap else self.height - 1 - y
        on = bool(self.ram[row >> 3][col % self.ram_width] >> (row & 7) & 1)
        return on != self.inverted

    def render(self, style: str = "") -> str:
        fn = render.text_braille if style == "braille" else render.text_blocks
        state = "on" if self.display_on else "off"
        return f"{self.name} {self.width}x{self.height} display {state}\n" + fn(self.width, self.height, self.pixel)

    def snapshot(self, scale: int = 4) -> bytes:
        return render.png(self.width, self.height, self.pixel, scale)

    def status(self) -> dict[str, Any]:
        return {
            "display_on": self.display_on, "inverted": self.inverted, "contrast": self.contrast,
            "addressing": ("horizontal", "vertical", "page", "page")[self.addr_mode],
            "column": self.col, "page": self.page, "transactions": self.frames,
        }


# ---------------------------------------------------------------------------
_HD44780_ROM = {0x5C: "¥", 0x7E: "→", 0x7F: "←", 0xA5: "·", 0xDF: "°", 0xE4: "µ", 0xF4: "Ω", 0xFF: "█"}


class HD44780(I2CDevice):
    """HD44780 character LCD behind a PCF8574 "I2C backpack" (LCD1602/2004).

    Pin map (the common one): P0=RS P1=RW P2=E P3=backlight P4..P7=D4..D7.
    The controller is emulated at nibble level, including the 8-bit -> 4-bit
    initialisation dance.
    """

    description = "HD44780 character LCD via PCF8574 backpack (16x2, 20x4, ...)"
    default_address = 0x27

    cols = Param(16, "characters per line", signal=False, type=int)
    rows = Param(2, "lines", signal=False, type=int)

    RS, RW, E, BL = 0x01, 0x02, 0x04, 0x08

    def __init__(self, **options: Any):
        super().__init__(**options)
        self.port = 0xFF
        self.ddram = bytearray(b" " * 0x80)
        self.cgram = bytearray(64)
        self.ac = 0
        self.to_cgram = False
        self.eight_bit = True
        self.high_nibble: int | None = None
        self.two_line = self.rows > 1
        self.display_on = False
        self.cursor = False
        self.blink = False
        self.increment = True
        self.shift_on_write = False
        self.shift = 0

    @property
    def backlight(self) -> bool:
        return bool(self.port & self.BL)

    # -- PCF8574 ----------------------------------------------------------
    def i2c_write(self, data: bytes) -> None:
        for new in data:
            old, self.port = self.port, new
            if old & self.E and not new & self.E:  # falling edge latches
                self._latch(bool(old & self.RS), bool(old & self.RW), old >> 4)

    def i2c_read(self, n: int) -> bytes:
        return bytes([self.port]) * n

    # -- HD44780 ----------------------------------------------------------
    def _latch(self, rs: bool, rw: bool, nibble: int) -> None:
        if rw:
            return  # read cycle (busy flag): nothing to execute
        if self.eight_bit:
            self._execute(rs, nibble << 4)
        elif self.high_nibble is None:
            self.high_nibble = nibble
        else:
            value, self.high_nibble = (self.high_nibble << 4) | nibble, None
            self._execute(rs, value)

    def _line_wrap(self, ac: int) -> int:
        if not self.two_line:
            return ac % 0x50
        if ac == 0x28:
            return 0x40
        if ac == 0x68 or ac >= 0x80:
            return 0x00
        if ac == 0x3F:
            return 0x27
        if ac == 0xFF or ac < 0:
            return 0x67
        return ac

    def _move(self) -> None:
        if self.to_cgram:
            self.ac = (self.ac + (1 if self.increment else -1)) & 0x3F
        else:
            self.ac = self._line_wrap(self.ac + (1 if self.increment else -1))

    def _execute(self, rs: bool, v: int) -> None:
        if rs:
            if self.to_cgram:
                self.cgram[self.ac & 0x3F] = v
            else:
                self.ddram[self.ac & 0x7F] = v
                if self.shift_on_write:
                    self.shift += 1 if self.increment else -1
            self._move()
            return
        if v & 0x80:
            self.ac, self.to_cgram = v & 0x7F, False
        elif v & 0x40:
            self.ac, self.to_cgram = v & 0x3F, True
        elif v & 0x20:
            self.eight_bit = bool(v & 0x10)
            self.two_line = bool(v & 0x08)
            self.high_nibble = None
        elif v & 0x10:
            right = bool(v & 0x04)
            if v & 0x08:
                self.shift += -1 if right else 1
            else:
                self.ac = self._line_wrap(self.ac + (1 if right else -1))
        elif v & 0x08:
            self.display_on, self.cursor, self.blink = bool(v & 4), bool(v & 2), bool(v & 1)
        elif v & 0x04:
            self.increment, self.shift_on_write = bool(v & 2), bool(v & 1)
        elif v & 0x02:
            self.ac, self.shift, self.to_cgram = 0, 0, False
        elif v == 0x01:
            self.ddram[:] = b" " * 0x80
            self.ac, self.shift, self.increment, self.to_cgram = 0, 0, True, False

    # -- output -----------------------------------------------------------
    def lines(self) -> list[str]:
        out = []
        for r in range(self.rows):
            line_start = 0x40 if r % 2 else 0x00
            base = (r // 2) * self.cols
            chars = []
            for c in range(self.cols):
                pos = (base + c + self.shift) % 40 if self.two_line else (base + c + self.shift) % 80
                code = self.ddram[line_start + pos] if self.two_line else self.ddram[pos]
                chars.append(self._glyph(code))
            out.append("".join(chars) if self.display_on else " " * self.cols)
        return out

    @staticmethod
    def _glyph(code: int) -> str:
        if code in _HD44780_ROM:
            return _HD44780_ROM[code]
        if code < 0x10:
            return "▒"  # custom CGRAM character
        if 0x20 <= code < 0x80:
            return chr(code)
        return "?"

    def text(self) -> str:
        return "\n".join(self.lines())

    def render(self, style: str = "") -> str:
        bl = "on" if self.backlight else "off"
        top = f"┌{'─' * self.cols}┐"
        body = [f"│{line}│" for line in self.lines()]
        return "\n".join([f"{self.name} {self.cols}x{self.rows} backlight {bl}", top, *body, f"└{'─' * self.cols}┘"])

    def status(self) -> dict[str, Any]:
        return {
            "lines": self.lines(), "backlight": self.backlight, "display_on": self.display_on,
            "cursor": self.cursor, "blink": self.blink, "address_counter": self.ac,
            "mode": "8-bit" if self.eight_bit else "4-bit",
        }
