"""Talk to the emulators from demo.toml exactly like real hardware (smbus2).

    uv run python examples/client_demo.py [SENSOR_BUS [AUX_BUS]]   (default 30 31)
"""

import struct
import sys
import time

from smbus2 import SMBus, i2c_msg

# ------------------------------------------------------------------ helpers
FONT = {  # 5x7, column-major, LSB = top
    " ": [0, 0, 0, 0, 0], "V": [0x1F, 0x20, 0x40, 0x20, 0x1F], "I": [0, 0x41, 0x7F, 0x41, 0],
    "R": [0x7F, 0x09, 0x19, 0x29, 0x46], "T": [0x01, 0x01, 0x7F, 0x01, 0x01],
    "U": [0x3F, 0x40, 0x40, 0x40, 0x3F], "A": [0x7E, 0x11, 0x11, 0x11, 0x7E],
    "L": [0x7F, 0x40, 0x40, 0x40, 0x40], "C": [0x3E, 0x41, 0x41, 0x41, 0x22],
    "2": [0x42, 0x61, 0x51, 0x49, 0x46], "O": [0x3E, 0x41, 0x41, 0x41, 0x3E],
    "K": [0x7F, 0x08, 0x14, 0x22, 0x41], "!": [0, 0, 0x5F, 0, 0],
}


def ssd1306_demo(bus: SMBus, addr: int = 0x3C) -> None:
    init = [0xAE, 0xD5, 0x80, 0xA8, 0x3F, 0xD3, 0x00, 0x40, 0x8D, 0x14, 0x20, 0x00,
            0xA1, 0xC8, 0xDA, 0x12, 0x81, 0xCF, 0xD9, 0xF1, 0xDB, 0x40, 0xA4, 0xA6, 0xAF]
    bus.write_i2c_block_data(addr, 0x00, init)
    fb = [bytearray(128) for _ in range(8)]
    for x in range(128):  # frame
        fb[0][x] |= 0x01
        fb[7][x] |= 0x80
    for p in range(8):
        fb[p][0] = fb[p][127] = 0xFF
    x = 34
    for ch in "VIRTUAL I2C":
        for col in FONT[ch]:
            fb[2][x] = col
            x += 1
        x += 1
    for i in range(10):  # bar graph
        h = (i + 1) * 3
        for xx in range(14 + i * 10, 22 + i * 10):
            for y in range(56 - h, 56):
                fb[y // 8][xx] |= 1 << (y % 8)
    bus.write_i2c_block_data(addr, 0x00, [0x21, 0, 127, 0x22, 0, 7])
    data = b"".join(fb)
    for i in range(0, len(data), 32):
        bus.write_i2c_block_data(addr, 0x40, list(data[i:i + 32]))


def lcd_demo(bus: SMBus, addr: int = 0x27) -> None:
    BL, EN, RS = 0x08, 0x04, 0x01

    def pulse(v: int) -> None:
        bus.write_byte(addr, v | EN | BL)
        bus.write_byte(addr, (v & ~EN) | BL)

    def send(value: int, rs: int = 0) -> None:
        pulse((value & 0xF0) | rs)
        pulse(((value << 4) & 0xF0) | rs)

    for nib in (0x30, 0x30, 0x30, 0x20):
        pulse(nib)
    for cmd in (0x28, 0x0C, 0x06, 0x01):
        send(cmd)
    for row, text in enumerate(["Hello, virtual", "I2C world! 25\xdfC"]):
        send(0x80 | (0x40 * row))
        for ch in text:
            send(ord(ch), RS)


def bme280_read(bus: SMBus, addr: int = 0x76) -> tuple[float, float, float]:
    """Plain datasheet driver: calibration + forced measurement."""
    cal = bytes(bus.read_i2c_block_data(addr, 0x88, 26))
    t1, t2, t3, p1, p2, p3, p4, p5, p6, p7, p8, p9 = struct.unpack_from("<HhhHhhhhhhhh", cal)
    h1 = cal[25]
    e = bytes(bus.read_i2c_block_data(addr, 0xE1, 7))
    h2, h3 = struct.unpack_from("<hB", e)
    h4 = (e[3] << 4) | (e[4] & 0x0F)
    h5 = (e[5] << 4) | (e[4] >> 4)
    h6 = struct.unpack_from("<b", e, 6)[0]
    bus.write_byte_data(addr, 0xF2, 0x01)
    bus.write_byte_data(addr, 0xF4, 0x25)  # osrs_t=1 osrs_p=1 forced
    d = bus.read_i2c_block_data(addr, 0xF7, 8)
    adc_p = (d[0] << 12) | (d[1] << 4) | (d[2] >> 4)
    adc_t = (d[3] << 12) | (d[4] << 4) | (d[5] >> 4)
    adc_h = (d[6] << 8) | d[7]
    v1 = (adc_t / 16384 - t1 / 1024) * t2
    v2 = (adc_t / 131072 - t1 / 8192) ** 2 * t3
    tf = v1 + v2
    v1 = tf / 2 - 64000
    v2 = v1 * v1 * p6 / 32768 + v1 * p5 * 2
    v2 = v2 / 4 + p4 * 65536
    v1 = (p3 * v1 * v1 / 524288 + p2 * v1) / 524288
    v1 = (1 + v1 / 32768) * p1
    p = (1048576 - adc_p - v2 / 4096) * 6250 / v1
    p += (p9 * p * p / 2147483648 + p * p8 / 32768 + p7) / 16
    x = tf - 76800
    x = (adc_h - (h4 * 64 + h5 / 16384 * x)) * (h2 / 65536 * (1 + h6 / 67108864 * x * (1 + h3 / 67108864 * x)))
    x *= 1 - h1 * x / 524288
    return tf / 5120, p / 100, x


def main() -> None:
    main_bus = int(sys.argv[1]) if len(sys.argv) > 1 else 30
    aux_bus = int(sys.argv[2]) if len(sys.argv) > 2 else 31
    with SMBus(main_bus) as bus:
        print(f"devices on i2c-{main_bus}:", " ".join(
            f"0x{a:02x}" for a in range(0x03, 0x78) if _probe(bus, a)))

        raw = bus.read_word_data(0x48, 0x00)
        raw = ((raw & 0xFF) << 8) | (raw >> 8)  # LM75 is big-endian
        print(f"LM75     temperature {struct.unpack('>h', raw.to_bytes(2, 'big'))[0] / 256:.1f} °C")

        t, p, h = bme280_read(bus)
        print(f"BME280   {t:.2f} °C  {p:.2f} hPa  {h:.1f} %RH")

        bus.write_i2c_block_data(0x44, 0x24, [0x00])
        time.sleep(0.02)
        r = i2c_msg.read(0x44, 6)
        bus.i2c_rdwr(r)
        d = list(r)
        print(f"SHT3x    {-45 + 175 * ((d[0] << 8) | d[1]) / 65535:.2f} °C  {100 * ((d[3] << 8) | d[4]) / 65535:.1f} %RH")

        bus.write_byte(0x23, 0x10)
        r = i2c_msg.read(0x23, 2)
        bus.i2c_rdwr(r)
        d = list(r)
        print(f"BH1750   {((d[0] << 8) | d[1]) / 1.2:.0f} lx")

        bus.write_byte_data(0x68, 0x6B, 0x00)  # wake
        d = bytes(bus.read_i2c_block_data(0x68, 0x3B, 14))
        ax, ay, az, tr, gx, gy, gz = struct.unpack(">7h", d)
        print(f"MPU6050  who_am_i=0x{bus.read_byte_data(0x68, 0x75):02x} accel=({ax/16384:.2f},{ay/16384:.2f},{az/16384:.2f}) g "
              f"gyro_z={gz/131:.1f} °/s temp={tr/340+36.53:.1f} °C")

        ssd1306_demo(bus)
        lcd_demo(bus)
        print(f"drew on SSD1306 @0x3c and LCD @0x27 — try: virtual-i2c show {main_bus} 0x3c")

    with SMBus(aux_bus) as bus:
        w = i2c_msg.write(0x50, [0x01, 0x00] + list(b"hello eeprom"))
        bus.i2c_rdwr(w)
        time.sleep(0.005)
        r = i2c_msg.read(0x50, 12)
        bus.i2c_rdwr(i2c_msg.write(0x50, [0x01, 0x00]), r)
        print(f"EEPROM   {bytes(r)!r}")
        print(f"REGS     0x00=0x{bus.read_byte_data(0x20, 0x00):02x} 0x10..13={bus.read_i2c_block_data(0x20, 0x10, 4)}")
        bus.write_byte(0x21, 0x0F)
        print(f"PCF8574  pins=0b{bus.read_byte(0x21):08b}")
        bus.write_byte_data(0x30, 0x01, 0x01)
        counts = [bus.read_byte_data(0x30, 0x02) for _ in range(3)]
        temp = int.from_bytes(bytes(bus.read_i2c_block_data(0x30, 0x10, 4)), "big", signed=True) / 1000
        print(f"Counter  who=0x{bus.read_byte_data(0x30, 0):02x} counts={counts} temp={temp}")
        bus.i2c_rdwr(i2c_msg.write(0x31, b"abc"))
        r = i2c_msg.read(0x31, 3)
        bus.i2c_rdwr(r)
        print(f"Echo     {bytes(r)!r}")


def _probe(bus: SMBus, addr: int) -> bool:
    try:
        bus.read_byte(addr)
        return True
    except OSError:
        try:
            bus.write_quick(addr)
            return True
        except OSError:
            return False


if __name__ == "__main__":
    main()
