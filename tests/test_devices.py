"""Bus/device logic tests (no kernel needed)."""

import struct

import pytest

from virtual_i2c import AddressNack, Bus, Msg
from virtual_i2c.bus import I2C_SMBUS_BYTE_DATA, I2C_SMBUS_I2C_BLOCK_DATA, I2C_SMBUS_READ, I2C_SMBUS_WORD_DATA
from virtual_i2c.config import build
from virtual_i2c.devices import BME280, EEPROM, HD44780, LM75, MPU6050, SHT3x, SSD1306, Registers
from virtual_i2c.devices.sensors import crc8_sensirion
from virtual_i2c.i2cdev import L64, I2C_RDWR, I2C_SMBUS, I2CDevNode
from virtual_i2c.cuse import IoctlRequest, IoctlRetry, FUSE_IOCTL_UNRESTRICTED


def rd(bus, addr, reg, n):
    return bus.transfer([Msg.write(addr, [reg]), Msg.read(addr, n)])[0]


def test_nack_on_empty_address():
    bus = Bus(0)
    with pytest.raises(AddressNack):
        bus.transfer([Msg.read(0x10, 1)])


def test_lm75():
    bus = Bus(0)
    bus.add(0x48, LM75(temperature=25.5))
    assert struct.unpack(">h", rd(bus, 0x48, 0, 2))[0] / 256 == 25.5
    bus.add(0x49, LM75(temperature=-10.125, resolution=11))
    assert struct.unpack(">h", rd(bus, 0x49, 0, 2))[0] / 256 == -10.125


def test_bme280_roundtrip():
    dev = BME280(temperature=23.4, pressure=1001.5, humidity=47.0)
    bus = Bus(0)
    bus.add(0x76, dev)
    assert rd(bus, 0x76, 0xD0, 1) == b"\x60"
    bus.transfer([Msg.write(0x76, [0xF2, 0x01])])
    bus.transfer([Msg.write(0x76, [0xF4, 0x25])])
    d = rd(bus, 0x76, 0xF7, 8)
    adc_p = (d[0] << 12) | (d[1] << 4) | (d[2] >> 4)
    adc_t = (d[3] << 12) | (d[4] << 4) | (d[5] >> 4)
    adc_h = (d[6] << 8) | d[7]
    tf = dev._t_fine(adc_t)
    assert abs(tf / 5120 - 23.4) < 0.01
    assert abs(dev._comp_p(adc_p, tf) / 100 - 1001.5) < 0.05
    assert abs(dev._comp_h(adc_h, tf) - 47.0) < 0.1
    assert rd(bus, 0x76, 0xF4, 1)[0] & 3 == 0  # back to sleep after forced


def test_sht3x_crc_and_values():
    bus = Bus(0)
    bus.add(0x44, SHT3x(temperature=25.0, humidity=50.0))
    with pytest.raises(AddressNack):
        bus.transfer([Msg.read(0x44, 6)])
    bus.transfer([Msg.write(0x44, [0x24, 0x00])])
    d = bus.transfer([Msg.read(0x44, 6)])[0]
    assert crc8_sensirion(d[0:2]) == d[2] and crc8_sensirion(d[3:5]) == d[5]
    assert abs(-45 + 175 * ((d[0] << 8) | d[1]) / 65535 - 25.0) < 0.01
    assert crc8_sensirion(b"\xbe\xef") == 0x92  # datasheet example


def test_mpu6050_smbus():
    bus = Bus(0)
    bus.add(0x68, MPU6050(accel_z=1.0, gyro_x=10))
    assert bus.smbus(0x68, I2C_SMBUS_READ, 0x75, I2C_SMBUS_BYTE_DATA, b"")[0] == 0x68
    bus.transfer([Msg.write(0x68, [0x6B, 0x00])])
    blk = bus.smbus(0x68, I2C_SMBUS_READ, 0x3B, I2C_SMBUS_I2C_BLOCK_DATA, bytes([14]))
    ax, ay, az, t, gx, gy, gz = struct.unpack(">7h", blk[1:15])
    assert az == 16384 and gx == 1310


def test_eeprom_page_wrap_and_2byte_address():
    bus = Bus(0)
    bus.add(0x50, EEPROM(size=4096, page_size=8))
    bus.transfer([Msg.write(0x50, [0x00, 0x06] + list(b"ABCD"))])
    d = bus.transfer([Msg.write(0x50, [0x00, 0x00]), Msg.read(0x50, 8)])[0]
    assert d == b"CD\xff\xff\xff\xffAB"


def test_registers_from_config():
    app = build({"bus": [{"number": 5, "device": [
        {"type": "registers", "address": 0x20, "registers": {"0x00": 0xA5, "0x10": [1, 2]}, "read_only": [0]},
    ]}]})
    bus = app.buses[5]
    bus.transfer([Msg.write(0x20, [0x00, 0x11, 0x22])])
    assert rd(bus, 0x20, 0x00, 3) == b"\xa5\x22\x00"
    assert rd(bus, 0x20, 0x10, 2) == b"\x01\x02"


def test_signal_param():
    dev = LM75(temperature={"type": "ramp", "min": 10, "max": 10.0001, "period": 1})
    assert 10 <= dev.temperature <= 10.0001
    dev.temperature = "33"
    assert dev.temperature == 33.0


def test_ssd1306_draw():
    bus = Bus(0)
    oled = bus.add(0x3C, SSD1306())
    bus.transfer([Msg.write(0x3C, [0x00, 0xA1, 0xC8, 0x20, 0x00, 0x21, 0, 127, 0x22, 0, 7, 0xAF])])
    bus.transfer([Msg.write(0x3C, [0x40, 0xFF, 0x01])])
    assert oled.pixel(0, 0) and oled.pixel(0, 7) and oled.pixel(1, 0) and not oled.pixel(1, 1)
    # Adafruit style: one command per transaction, args separate
    for b in (0x81, 0x10):
        bus.transfer([Msg.write(0x3C, [0x00, b])])
    assert oled.contrast == 0x10
    assert "▀" in oled.render()


def test_lcd_init_and_text():
    bus = Bus(0)
    lcd = bus.add(0x27, HD44780())

    def pulse(v):
        bus.transfer([Msg.write(0x27, [v | 0x0C])])
        bus.transfer([Msg.write(0x27, [(v | 0x08) & ~0x04])])

    def send(v, rs=0):
        pulse((v & 0xF0) | rs)
        pulse(((v << 4) & 0xF0) | rs)

    for n in (0x30, 0x30, 0x30, 0x20):
        pulse(n)
    for c in (0x28, 0x0C, 0x06, 0x01):
        send(c)
    for ch in "Hi":
        send(ord(ch), 1)
    send(0xC0)
    send(0xDF, 1)
    assert lcd.lines() == ["Hi" + " " * 14, "°" + " " * 15]


def test_rdwr_ioctl_retry_flow():
    bus = Bus(0)
    bus.add(0x48, LM75(temperature=20.0))
    node = I2CDevNode(bus)
    fh = node.on_open(0)
    ARG, MSGS, WBUF, RBUF = 0x1000, 0x2000, 0x3000, 0x4000
    req = lambda data, out: IoctlRequest(fh, I2C_RDWR, ARG, FUSE_IOCTL_UNRESTRICTED, data, out)  # noqa: E731
    r1 = node.on_ioctl(req(b"", 0))
    assert isinstance(r1, IoctlRetry) and r1.in_iovs == [(ARG, 16)]
    hdr = L64.rdwr.pack(MSGS, 2)
    r2 = node.on_ioctl(req(hdr, 0))
    assert r2.in_iovs == [(ARG, 16), (MSGS, 32)]
    table = L64.msg.pack(0x48, 0, 1, WBUF) + L64.msg.pack(0x48, 1, 2, RBUF)
    r3 = node.on_ioctl(req(hdr + table, 0))
    assert r3.in_iovs[-1] == (WBUF, 1) and r3.out_iovs == [(RBUF, 2)]
    result, out = node.on_ioctl(req(hdr + table + b"\x00", 2))
    assert result == 2 and out == b"\x14\x00"


def test_smbus_ioctl_word():
    bus = Bus(0)
    bus.add(0x48, LM75(temperature=20.0))
    node = I2CDevNode(bus)
    fh = node.on_open(0)
    node.clients[fh].addr = 0x48
    hdr = L64.smbus.pack(I2C_SMBUS_READ, 0, I2C_SMBUS_WORD_DATA, 0x5000)
    r = node.on_ioctl(IoctlRequest(fh, I2C_SMBUS, 0x1000, FUSE_IOCTL_UNRESTRICTED, hdr, 0))
    assert r.out_iovs == [(0x5000, 34)]
    result, out = node.on_ioctl(IoctlRequest(fh, I2C_SMBUS, 0x1000, FUSE_IOCTL_UNRESTRICTED, hdr + bytes(34), 34))
    assert result == 0 and out[:2] == b"\x14\x00"


def test_plugin_loading(tmp_path):
    from pathlib import Path

    examples = Path(__file__).parent.parent / "examples"
    app = build({"bus": [{"number": 1, "device": [{"type": "custom_device.py:Counter", "step": 3}]}]}, examples)
    bus = app.buses[1]
    bus.transfer([Msg.write(0x30, [0x01, 0x01])])
    assert rd(bus, 0x30, 0x02, 1) == b"\x03"
    assert rd(bus, 0x30, 0x00, 1) == b"\xc0"
