import pytest

from virtual_i2c import Bus, Msg
from virtual_i2c.config import build
from virtual_i2c.devices import HD44780
from virtual_i2c.devices.charmaps import CHARMAPS


class Driver:
    """Minimal 4-bit LCD driver like the usual Python/Arduino libraries."""

    def __init__(self, bus, addr=0x27, rs=0x01, rw=0x02, e=0x04, bl=0x08, data_shift=4):
        self.bus, self.addr = bus, addr
        self.rs, self.rw, self.e, self.bl, self.shift = rs, rw, e, bl, data_shift

    def port(self, nibble, rs=False):
        return (nibble << self.shift) | (self.rs if rs else 0) | self.bl

    def pulse(self, v):
        self.bus.transfer([Msg.write(self.addr, [v | self.e])])
        self.bus.transfer([Msg.write(self.addr, [v & ~self.e])])

    def send(self, value, rs=False):
        self.pulse(self.port(value >> 4, rs))
        self.pulse(self.port(value & 0x0F, rs))

    def init(self, lines=2):
        for n in (0x3, 0x3, 0x3, 0x2):
            self.pulse(self.port(n))
        for c in (0x28 if lines > 1 else 0x20, 0x0C, 0x06, 0x01):
            self.send(c)

    def goto(self, addr):
        self.send(0x80 | addr)

    def write(self, data: bytes):
        for b in data:
            self.send(b, rs=True)


def make(**opts):
    bus = Bus(0)
    lcd = bus.add(0x27, HD44780(**opts))
    return bus, lcd, Driver(bus)


def test_charmaps_cover_all_codes_with_single_chars():
    for name, table in CHARMAPS.items():
        assert set(range(0x10, 0x100)) <= set(table), name
        assert all(len(ch) == 1 for ch in table.values()), name


def test_16x2_a00_text():
    bus, lcd, d = make()
    d.init()
    d.write(b"Hi \\ ~")
    d.goto(0x40)
    d.write(bytes([0xDF, 0xB1, 0xE4, 0xF4]))
    assert lcd.lines() == ["Hi ¥ →".ljust(16), "°ｱμΩ".ljust(16)]


def test_a02_charmap_and_overrides():
    bus, lcd, d = make(charmap="A02", charmap_overrides={"0x7E": "≈"})
    d.init()
    d.write(bytes([0x80, 0x9D, 0xE9, 0x7E, 0x5C]))
    assert lcd.lines()[0].startswith("Б♥é≈\\")


@pytest.mark.parametrize("cols,rows,offsets", [
    (20, 4, [0x00, 0x40, 0x14, 0x54]),
    (16, 4, [0x00, 0x40, 0x10, 0x50]),
    (40, 2, [0x00, 0x40]),
    (8, 1, [0x00]),
])
def test_geometry_row_offsets(cols, rows, offsets):
    bus, lcd, d = make(cols=cols, rows=rows)
    assert lcd.offsets == offsets
    d.init(lines=2 if rows > 1 else 1)
    for r, off in enumerate(offsets):
        d.goto(off)
        d.write(f"R{r}".encode())
    assert [ln[:2] for ln in lcd.lines()] == [f"R{r}" for r in range(rows)]
    assert all(len(ln) == cols for ln in lcd.lines())


def test_custom_row_offsets():
    bus, lcd, d = make(cols=4, rows=2, row_offsets=["0x08", "0x48"])
    d.init()
    d.goto(0x48)
    d.write(b"abcd")
    assert lcd.lines()[1] == "abcd"


@pytest.mark.parametrize("opts", [
    {"cols": 41}, {"rows": 5}, {"cols": 40, "rows": 4},
    {"rows": 2, "row_offsets": [0]}, {"pins": {"rs": 9}}, {"charmap": "X99"},
    {"custom_chars": {0: "ab"}},
])
def test_invalid_config(opts):
    with pytest.raises(ValueError):
        HD44780(**opts)


def test_custom_chars_and_cgram():
    bus, lcd, d = make(custom_chars={0: "♥"})
    d.init()
    d.send(0x40)  # CGRAM address 0
    d.write(bytes([0x00, 0x0A, 0x1F, 0x1F, 0x0E, 0x04, 0x00, 0x00]))
    d.goto(0x00)
    d.write(bytes([0x00, 0x08, 0x01]))  # 0x08 mirrors CGRAM 0
    assert lcd.lines()[0].startswith("♥♥▒")
    assert lcd.status()["cgram_defined"] == [0]
    assert "█·█" in lcd.render("cgram")


def test_display_shift():
    bus, lcd, d = make()
    d.init()
    d.write(b"0123456789ABCDEFGHIJ")
    d.send(0x18)  # shift display left
    d.send(0x18)
    assert lcd.lines()[0] == "23456789ABCDEFGH"
    d.send(0x02)  # home resets shift
    assert lcd.lines()[0] == "0123456789ABCDEF"


def test_alternate_pin_map_and_active_low_backlight():
    # e.g. a backpack wired D4-D7 on P0-P3, RS=P4 RW=P5 E=P6 BL=P7 (active low)
    pins = {"d4": 0, "d5": 1, "d6": 2, "d7": 3, "rs": 4, "rw": 5, "e": 6, "bl": 7}
    bus = Bus(0)
    lcd = bus.add(0x27, HD44780(pins=pins, backlight_active_low=True))
    d = Driver(bus, rs=0x10, rw=0x20, e=0x40, bl=0x00, data_shift=0)
    d.init()
    d.write(b"remap")
    assert lcd.lines()[0].startswith("remap")
    assert lcd.backlight  # BL pin low -> on


def test_busy_flag_and_address_read():
    bus, lcd, d = make()
    d.init()
    d.write(b"abc")  # AC = 3
    rw_e = 0x02 | 0x04 | 0x08 | 0xF0  # RW, E, BL, data lines released high
    bus.transfer([Msg.write(0x27, [rw_e])])
    hi = bus.transfer([Msg.read(0x27, 1)])[0][0] >> 4
    bus.transfer([Msg.write(0x27, [rw_e & ~0x04])])
    bus.transfer([Msg.write(0x27, [rw_e])])
    lo = bus.transfer([Msg.read(0x27, 1)])[0][0] >> 4
    bus.transfer([Msg.write(0x27, [rw_e & ~0x04])])
    assert (hi << 4 | lo) == 0x03  # BF=0, AC=3
    d.write(b"d")  # still in sync after the read
    assert lcd.lines()[0].startswith("abcd")


def test_lcd2004_alias_from_config():
    app = build({"bus": [{"number": 1, "device": [{"type": "lcd2004", "charmap": "A02"}]}]})
    lcd = app.buses[1].get(0x27)
    assert (lcd.cols, lcd.rows, lcd.charmap) == (20, 4, "A02")
