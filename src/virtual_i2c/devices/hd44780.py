"""HD44780 character LCD behind a PCF8574 I2C backpack."""

from __future__ import annotations

from typing import Any

from ..device import I2CDevice, Param
from . import charmaps

PIN_NAMES = ("rs", "rw", "e", "bl", "d4", "d5", "d6", "d7")
DEFAULT_PINS = {"rs": 0, "rw": 1, "e": 2, "bl": 3, "d4": 4, "d5": 5, "d6": 6, "d7": 7}


def _code(key: Any) -> int:
    return int(key, 0) if isinstance(key, str) else int(key)


class HD44780(I2CDevice):
    """HD44780-compatible character LCD (LCD1602, LCD2004, ...) on a PCF8574.

    The controller is emulated at nibble level: E falling edges latch the
    data lines, including the 8-bit -> 4-bit initialisation sequence, DDRAM
    and CGRAM writes, display/cursor shift, entry modes and busy-flag reads.

    Options:

    * ``cols`` / ``rows`` — visible geometry (up to 80 characters, 4 rows).
    * ``row_offsets`` — DDRAM start address of every row. The default is
      ``[0x00, 0x40, cols, 0x40 + cols]`` (standard 16x2, 20x4, 16x4, ...).
    * ``charmap`` — character ROM: ``A00`` (Japanese, the most common),
      ``A02`` (European/Cyrillic) or ``ASCII``.
    * ``charmap_overrides`` — ``{code = "char"}`` replacements in the ROM.
    * ``custom_chars`` — how CGRAM characters 0-7 appear in text output,
      for example ``{0 = "♥", 1 = "☺"}``. Undefined ones show as ``▒``.
    * ``pins`` — PCF8574 bit of every LCD line. The default is the common
      backpack: ``{rs=0, rw=1, e=2, bl=3, d4=4, d5=5, d6=6, d7=7}``.
    * ``backlight_active_low`` — the backlight is on when its pin is low.
    """

    description = "HD44780 character LCD via PCF8574 backpack (any cols/rows, A00/A02 charmap)"
    default_address = 0x27

    cols = Param(16, "characters per row (1-40)", signal=False, type=int)
    rows = Param(2, "rows (1-4)", signal=False, type=int)
    row_offsets = Param([], "DDRAM start address per row (default: standard layout)", signal=False, type=list)
    charmap = Param("A00", "character ROM: A00, A02 or ASCII", signal=False, type=str)
    charmap_overrides = Param({}, "{code = 'char'} replacements", signal=False, type=dict)
    custom_chars = Param({}, "text shown for CGRAM chars: {0 = '♥', ...}", signal=False, type=dict)
    pins = Param(DEFAULT_PINS, "PCF8574 bit per LCD line: {rs, rw, e, bl, d4..d7}", signal=False, type=dict)
    backlight_active_low = Param(False, "backlight pin is active low", signal=False, type=bool)

    def __init__(self, **options: Any):
        super().__init__(**options)
        self._configure()
        self.port = 0xFF
        self.ddram = bytearray(b" " * 0x80)
        self.cgram = bytearray(64)
        self.ac = 0
        self.to_cgram = False
        self.eight_bit = True
        self.high_nibble: int | None = None
        self.read_phase = 0
        self.two_line = self.rows > 1
        self.big_font = False
        self.display_on = False
        self.cursor = False
        self.blink = False
        self.increment = True
        self.shift_on_write = False
        self.shift = 0

    # -- configuration ------------------------------------------------------
    def _configure(self) -> None:
        cols, rows = self.cols, self.rows
        if not 1 <= rows <= 4:
            raise ValueError(f"rows must be 1-4, got {rows}")
        if not 1 <= cols <= 40:
            raise ValueError(f"cols must be 1-40, got {cols}")
        if cols * rows > 80:
            raise ValueError(f"{cols}x{rows} exceeds the 80 characters of one HD44780 controller")

        if self.row_offsets:
            offsets = [_code(o) for o in self.row_offsets]
            if len(offsets) != rows:
                raise ValueError(f"row_offsets needs {rows} entries, got {len(offsets)}")
        else:
            offsets = [0x00, 0x40, cols, 0x40 + cols][:rows] if rows > 1 else [0x00]
        for o in offsets:
            if not (0x00 <= o < 0x28 or 0x40 <= o < 0x68) and rows > 1:
                raise ValueError(f"row offset 0x{o:02x} is outside DDRAM (0x00-0x27, 0x40-0x67)")
        self.offsets = offsets

        self.rom = charmaps.get(self.charmap)
        for key, ch in self.charmap_overrides.items():
            self.rom[_code(key)] = self._one_char(ch, key)
        self.custom = {(_code(k) & 7): self._one_char(v, k) for k, v in self.custom_chars.items()}

        pins = {**DEFAULT_PINS, **{k.lower(): int(v) for k, v in self.pins.items()}}
        unknown = set(pins) - set(PIN_NAMES)
        if unknown:
            raise ValueError(f"unknown pin name(s) {sorted(unknown)}; expected {PIN_NAMES}")
        if sorted(pins.values()) != list(range(8)):
            raise ValueError(f"pins must map {PIN_NAMES} onto bits 0-7 exactly once, got {pins}")
        self.pin = {k: 1 << v for k, v in pins.items()}
        self.data_pins = [self.pin[f"d{i}"] for i in (4, 5, 6, 7)]

    @staticmethod
    def _one_char(value: Any, key: Any) -> str:
        s = str(value)
        if len(s) != 1:
            raise ValueError(f"character for code {key} must be a single character, got {s!r}")
        return s

    # -- PCF8574 port --------------------------------------------------------
    @property
    def backlight(self) -> bool:
        return bool(self.port & self.pin["bl"]) != self.backlight_active_low

    def _nibble(self, port: int) -> int:
        return sum(1 << i for i, mask in enumerate(self.data_pins) if port & mask)

    def i2c_write(self, data: bytes) -> None:
        e = self.pin["e"]
        for new in data:
            old, self.port = self.port, new
            if old & e and not new & e:  # falling edge latches
                self._latch(bool(old & self.pin["rs"]), bool(old & self.pin["rw"]), self._nibble(old))

    def i2c_read(self, n: int) -> bytes:
        value = self.port
        if self.port & self.pin["rw"] and self.port & self.pin["e"]:
            # LCD drives D4-D7 while E is high during a read cycle
            byte = self._read_byte(bool(self.port & self.pin["rs"]))
            nib = byte >> 4 if self.eight_bit or self.read_phase == 0 else byte & 0x0F
            for i, mask in enumerate(self.data_pins):
                value = (value | mask) if nib >> i & 1 else (value & ~mask)
        return bytes([value & 0xFF]) * n

    def _read_byte(self, rs: bool) -> int:
        if not rs:
            return self.ac & 0x7F  # busy flag always clear
        return self.cgram[self.ac & 0x3F] if self.to_cgram else self.ddram[self.ac & 0x7F]

    # -- HD44780 controller ---------------------------------------------------
    def _latch(self, rs: bool, rw: bool, nibble: int) -> None:
        if rw:
            if self.eight_bit or self.read_phase == 1:
                self.read_phase = 0
                if rs:
                    self._move()  # data reads advance the address counter
            else:
                self.read_phase = 1
            return
        if self.eight_bit:
            self._execute(rs, nibble << 4)
        elif self.high_nibble is None:
            self.high_nibble = nibble
        else:
            value, self.high_nibble = (self.high_nibble << 4) | nibble, None
            self._execute(rs, value)

    def _wrap(self, ac: int) -> int:
        if not self.two_line:
            return ac % 0x50
        if ac == 0x28:
            return 0x40
        if ac >= 0x68:
            return 0x00
        if ac == 0x3F:
            return 0x27
        if ac < 0:
            return 0x67
        return ac

    def _move(self, step: int | None = None) -> None:
        step = (1 if self.increment else -1) if step is None else step
        if self.to_cgram:
            self.ac = (self.ac + step) & 0x3F
        else:
            self.ac = self._wrap(self.ac + step)

    def _execute(self, rs: bool, v: int) -> None:
        if rs:
            if self.to_cgram:
                self.cgram[self.ac & 0x3F] = v & 0x1F
            else:
                self.ddram[self.ac & 0x7F] = v
                if self.shift_on_write:
                    self.shift += 1 if self.increment else -1
            self._move()
        elif v & 0x80:
            self.ac, self.to_cgram = v & 0x7F, False
        elif v & 0x40:
            self.ac, self.to_cgram = v & 0x3F, True
        elif v & 0x20:
            self.eight_bit = bool(v & 0x10)
            self.two_line = bool(v & 0x08)
            self.big_font = bool(v & 0x04)
            self.high_nibble = None
            self.read_phase = 0
        elif v & 0x10:
            right = bool(v & 0x04)
            if v & 0x08:
                self.shift += -1 if right else 1
            else:
                self._move(1 if right else -1)
        elif v & 0x08:
            self.display_on, self.cursor, self.blink = bool(v & 4), bool(v & 2), bool(v & 1)
        elif v & 0x04:
            self.increment, self.shift_on_write = bool(v & 2), bool(v & 1)
        elif v & 0x02:
            self.ac, self.shift, self.to_cgram = 0, 0, False
        elif v == 0x01:
            self.ddram[:] = b" " * 0x80
            self.ac, self.shift, self.increment, self.to_cgram = 0, 0, True, False

    # -- output ---------------------------------------------------------------
    def glyph(self, code: int) -> str:
        """Unicode character for a DDRAM code under the configured charmap."""
        if code < 0x10:
            return self.custom.get(code & 7, "▒")
        return self.rom.get(code, "?")

    def row_addresses(self, row: int) -> list[int]:
        """DDRAM addresses visible in ``row``, honouring display shift."""
        start = self.offsets[row]
        if self.two_line:
            base, length = (0x40, 40) if start >= 0x40 else (0x00, 40)
        else:
            base, length = 0x00, 80
        pos = (start - base) % length
        return [base + (pos + c + self.shift) % length for c in range(self.cols)]

    def lines(self) -> list[str]:
        if not self.display_on:
            return [" " * self.cols for _ in range(self.rows)]
        return ["".join(self.glyph(self.ddram[a]) for a in self.row_addresses(r)) for r in range(self.rows)]

    def text(self) -> str:
        return "\n".join(self.lines())

    def cursor_position(self) -> tuple[int, int] | None:
        if self.to_cgram:
            return None
        for r in range(self.rows):
            addrs = self.row_addresses(r)
            if self.ac in addrs:
                return r, addrs.index(self.ac)
        return None

    def cgram_art(self) -> str:
        """The 8 custom characters as 5x8 pixel art."""
        out = []
        for row in range(8):
            cells = []
            for ch in range(8):
                bits = self.cgram[ch * 8 + row]
                cells.append("".join("█" if bits >> (4 - b) & 1 else "·" for b in range(5)))
            out.append("  ".join(cells))
        header = "  ".join(f"{i}:{self.custom.get(i, ' ')}  " for i in range(8))
        return header + "\n" + "\n".join(out)

    def render(self, style: str = "") -> str:
        if style == "cgram":
            return f"{self.name} CGRAM\n" + self.cgram_art()
        lines = self.lines()
        pos = self.cursor_position() if self.display_on and (self.cursor or self.blink) else None
        marker = ""
        if pos:
            marker = "\n" + " " * (pos[1] + 1) + "^" + f" cursor row {pos[0]} col {pos[1]}"
        bl = "on" if self.backlight else "off"
        head = f"{self.name} {self.cols}x{self.rows} {self.charmap.upper()} backlight {bl}"
        if not self.display_on:
            head += " display off"
        top, bottom = f"┌{'─' * self.cols}┐", f"└{'─' * self.cols}┘"
        return "\n".join([head, top, *(f"│{ln}│" for ln in lines), bottom]) + marker

    def status(self) -> dict[str, Any]:
        return {
            "lines": self.lines(),
            "backlight": self.backlight,
            "display_on": self.display_on,
            "cursor": self.cursor,
            "blink": self.blink,
            "address_counter": f"0x{self.ac:02x}",
            "mode": "8-bit" if self.eight_bit else "4-bit",
            "row_offsets": [f"0x{o:02x}" for o in self.offsets],
            "cgram_defined": [i for i in range(8) if any(self.cgram[i * 8:i * 8 + 8])],
        }
