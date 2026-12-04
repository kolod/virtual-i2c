"""Emulated sensors: LM75, BME280/BMP280, SHT3x, BH1750, MPU-6050."""

from __future__ import annotations

import struct
from typing import Any

from ..bus import AddressNack
from ..device import I2CDevice, Param, RegisterDevice


def _clamp(v: float, lo: int, hi: int) -> int:
    return max(lo, min(hi, int(round(v))))


def crc8_sensirion(data: bytes) -> int:
    crc = 0xFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = ((crc << 1) ^ 0x31) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc


# ---------------------------------------------------------------------------
class LM75(I2CDevice):
    """LM75/LM75B temperature sensor (pointer + 8/16-bit registers)."""

    description = "LM75 temperature sensor"
    default_address = 0x48

    temperature = Param(25.0, "degrees C")
    resolution = Param(9, "bits: 9 (LM75) or 11 (LM75B)", signal=False, type=int)

    def __init__(self, **options: Any):
        super().__init__(**options)
        self.pointer = 0
        self.config = 0
        self.thyst = 75.0
        self.tos = 80.0
        self._wbuf = bytearray()
        self._rdata = b""
        self._rpos = 0

    def _encode(self, t: float) -> bytes:
        bits = 11 if self.resolution >= 11 else 9
        steps = 1 << (bits - 8)  # LSBs per degree
        raw = _clamp(t * steps, -55 * steps, 125 * steps) & ((1 << bits) - 1)
        return struct.pack(">H", raw << (16 - bits))

    @staticmethod
    def _decode(b: bytes) -> float:
        return struct.unpack(">h", b)[0] / 256.0

    def _register(self, ptr: int) -> bytes:
        if ptr == 0:
            return self._encode(self.temperature)
        if ptr == 1:
            return bytes([self.config])
        return self._encode(self.thyst if ptr == 2 else self.tos)

    def i2c_start(self, read: bool) -> None:
        if read:
            self._rdata, self._rpos = self._register(self.pointer), 0
        else:
            self._wbuf = bytearray()

    def i2c_write(self, data: bytes) -> None:
        self._wbuf += data
        buf = self._wbuf
        self.pointer = buf[0] & 0x03
        if self.pointer == 1 and len(buf) >= 2:
            self.config = buf[1]
        elif self.pointer == 2 and len(buf) >= 3:
            self.thyst = self._decode(bytes(buf[1:3]))
        elif self.pointer == 3 and len(buf) >= 3:
            self.tos = self._decode(bytes(buf[1:3]))

    def i2c_read(self, n: int) -> bytes:
        out = bytes(self._rdata[(self._rpos + i) % len(self._rdata)] for i in range(n))
        self._rpos += n
        return out

    def status(self) -> dict[str, Any]:
        return {"pointer": self.pointer, "config": self.config, "thyst": self.thyst, "tos": self.tos}


# ---------------------------------------------------------------------------
class BME280(RegisterDevice):
    """Bosch BME280 (or BMP280 with ``chip_id = 0x58``).

    Raw ADC values are computed by inverting the datasheet compensation
    formulas, so any driver using the calibration data reads back the
    configured temperature/pressure/humidity.
    """

    description = "Bosch BME280/BMP280 temperature, pressure, humidity"
    default_address = 0x76

    temperature = Param(22.0, "degrees C")
    pressure = Param(1013.25, "hPa")
    humidity = Param(45.0, "%RH (BME280 only)")
    chip_id = Param(0x60, "0x60 = BME280, 0x58 = BMP280", signal=False, type=int)

    read_only = frozenset(range(0x88, 0xA2)) | frozenset(range(0xE1, 0xF0)) | {0xD0, 0xF3} | frozenset(range(0xF7, 0x100))

    # Datasheet example calibration + typical humidity coefficients.
    T = (27504, 26435, -1000)
    P = (36477, -10685, 3024, 2855, 140, -7, 15500, -14600, 6000)
    H = (75, 362, 0, 313, 50, 30)

    def __init__(self, **options: Any):
        super().__init__(**options)
        self._reset()

    def _reset(self) -> None:
        r = self.regs
        r[:] = bytes(len(r))
        r[0xD0] = self.chip_id
        struct.pack_into("<Hhh", r, 0x88, *self.T)
        struct.pack_into("<Hhhhhhhhh", r, 0x8E, *self.P)
        h1, h2, h3, h4, h5, h6 = self.H
        r[0xA1] = h1
        struct.pack_into("<hB", r, 0xE1, h2, h3)
        r[0xE4] = (h4 >> 4) & 0xFF
        r[0xE5] = (h4 & 0x0F) | ((h5 & 0x0F) << 4)
        r[0xE6] = (h5 >> 4) & 0xFF
        struct.pack_into("<b", r, 0xE7, h6)
        r[0xF7:0xFF] = bytes([0x80, 0, 0, 0x80, 0, 0, 0x80, 0])

    # compensation (datasheet, double precision) ---------------------------
    def _t_fine(self, adc_t: int) -> float:
        t1, t2, t3 = self.T
        v1 = (adc_t / 16384.0 - t1 / 1024.0) * t2
        v2 = ((adc_t / 131072.0 - t1 / 8192.0) ** 2) * t3
        return v1 + v2

    def _comp_p(self, adc_p: int, t_fine: float) -> float:
        p1, p2, p3, p4, p5, p6, p7, p8, p9 = self.P
        v1 = t_fine / 2.0 - 64000.0
        v2 = v1 * v1 * p6 / 32768.0 + v1 * p5 * 2.0
        v2 = v2 / 4.0 + p4 * 65536.0
        v1 = (p3 * v1 * v1 / 524288.0 + p2 * v1) / 524288.0
        v1 = (1.0 + v1 / 32768.0) * p1
        if v1 == 0:
            return 0.0
        p = 1048576.0 - adc_p
        p = (p - v2 / 4096.0) * 6250.0 / v1
        return p + (p9 * p * p / 2147483648.0 + p * p8 / 32768.0 + p7) / 16.0

    def _comp_h(self, adc_h: int, t_fine: float) -> float:
        h1, h2, h3, h4, h5, h6 = self.H
        x = t_fine - 76800.0
        x = (adc_h - (h4 * 64.0 + h5 / 16384.0 * x)) * (
            h2 / 65536.0 * (1.0 + h6 / 67108864.0 * x * (1.0 + h3 / 67108864.0 * x))
        )
        return x * (1.0 - h1 * x / 524288.0)

    @staticmethod
    def _invert(f, target: float, hi: int) -> int:
        lo = 0
        rising = f(hi) > f(lo)
        while lo < hi:
            mid = (lo + hi) // 2
            if (f(mid) < target) == rising:
                lo = mid + 1
            else:
                hi = mid
        return lo

    def _measure(self) -> None:
        r = self.regs
        ctrl = r[0xF4]
        adc_t = self._invert(lambda a: self._t_fine(a) / 5120.0, self.temperature, (1 << 20) - 1)
        t_fine = self._t_fine(adc_t)
        adc_p = self._invert(lambda a: self._comp_p(a, t_fine), self.pressure * 100.0, (1 << 20) - 1)
        adc_h = self._invert(lambda a: self._comp_h(a, t_fine), self.humidity, 0xFFFF)
        if not (ctrl >> 5) & 7:
            adc_t = 0x80000
        if not (ctrl >> 2) & 7:
            adc_p = 0x80000
        if not r[0xF2] & 7 or self.chip_id != 0x60:
            adc_h = 0x8000
        for off, adc in ((0xF7, adc_p), (0xFA, adc_t)):
            r[off], r[off + 1], r[off + 2] = adc >> 12, (adc >> 4) & 0xFF, (adc & 0xF) << 4
        r[0xFD], r[0xFE] = adc_h >> 8, adc_h & 0xFF

    def write_register(self, reg: int, value: int) -> None:
        if reg == 0xE0:
            if value == 0xB6:
                self._reset()
            return
        self.regs[reg] = value
        if reg == 0xF4 and value & 3 in (1, 2):  # forced mode: one conversion
            self._measure()
            self.regs[0xF4] = value & ~3

    def i2c_start(self, read: bool) -> None:
        super().i2c_start(read)
        if read and self.regs[0xF4] & 3 == 3:  # normal mode: always fresh
            self._measure()

    def status(self) -> dict[str, Any]:
        mode = ("sleep", "forced", "forced", "normal")[self.regs[0xF4] & 3]
        return {"pointer": self.pointer, "mode": mode}


# ---------------------------------------------------------------------------
class SHT3x(I2CDevice):
    """Sensirion SHT30/31/35 humidity & temperature (16-bit commands, CRC)."""

    description = "Sensirion SHT3x temperature & humidity"
    default_address = 0x44

    temperature = Param(22.0, "degrees C")
    humidity = Param(45.0, "%RH")
    serial = Param(0x12345678, "serial number", signal=False, type=int)

    def __init__(self, **options: Any):
        super().__init__(**options)
        self._cmd = bytearray()
        self._out = b""
        self.periodic = False
        self.heater = False
        self.status_reg = 0x8010

    @staticmethod
    def _word(v: int) -> bytes:
        b = struct.pack(">H", v & 0xFFFF)
        return b + bytes([crc8_sensirion(b)])

    def _measurement(self) -> bytes:
        t = _clamp((self.temperature + 45.0) * 65535.0 / 175.0, 0, 0xFFFF)
        h = _clamp(self.humidity * 65535.0 / 100.0, 0, 0xFFFF)
        return self._word(t) + self._word(h)

    def i2c_start(self, read: bool) -> None:
        if read:
            if not self._out:
                raise AddressNack()  # no data ready: sensor NACKs the read header
        else:
            self._cmd = bytearray()

    def i2c_write(self, data: bytes) -> None:
        self._cmd += data
        if len(self._cmd) >= 2:
            self._command((self._cmd[0] << 8) | self._cmd[1])

    def _command(self, cmd: int) -> None:
        hi = cmd >> 8
        if hi in (0x24, 0x2C):  # single shot
            self._out = self._measurement()
        elif 0x20 <= hi <= 0x27 or cmd == 0x2B32:  # periodic / ART
            self.periodic = True
        elif cmd == 0xE000:  # fetch data
            self._out = self._measurement() if self.periodic else b""
        elif cmd == 0x3093:  # break
            self.periodic = False
        elif cmd == 0x30A2:  # soft reset
            self.periodic, self.heater, self.status_reg, self._out = False, False, 0x8010, b""
        elif cmd in (0x306D, 0x3066):
            self.heater = cmd == 0x306D
            self.status_reg = (self.status_reg & ~0x2000) | (0x2000 if self.heater else 0)
        elif cmd == 0xF32D:
            self._out = self._word(self.status_reg)
        elif cmd == 0x3041:
            self.status_reg &= ~0x8C13
        elif cmd in (0x3780, 0x3682):
            self._out = self._word(self.serial >> 16) + self._word(self.serial)

    def i2c_read(self, n: int) -> bytes:
        out, self._out = self._out[:n], b""
        return out

    def status(self) -> dict[str, Any]:
        return {"periodic": self.periodic, "heater": self.heater, "status": f"0x{self.status_reg:04x}"}


# ---------------------------------------------------------------------------
class BH1750(I2CDevice):
    """ROHM BH1750 ambient light sensor (one-byte opcodes, 16-bit result)."""

    description = "ROHM BH1750 ambient light sensor"
    default_address = 0x23

    lux = Param(300.0, "illuminance in lux")

    def __init__(self, **options: Any):
        super().__init__(**options)
        self.powered = False
        self.mode = 0x10
        self.mtreg = 69

    def i2c_write(self, data: bytes) -> None:
        for op in data:
            if op == 0x00:
                self.powered = False
            elif op == 0x01:
                self.powered = True
            elif op == 0x07:
                pass  # reset data register
            elif op in (0x10, 0x11, 0x13, 0x20, 0x21, 0x23):
                self.mode, self.powered = op, True
            elif op & 0xF8 == 0x40:
                self.mtreg = (self.mtreg & 0x1F) | ((op & 0x07) << 5)
            elif op & 0xE0 == 0x60:
                self.mtreg = (self.mtreg & 0xE0) | (op & 0x1F)

    def i2c_read(self, n: int) -> bytes:
        factor = 2.0 if self.mode in (0x11, 0x21) else 1.0
        raw = _clamp(self.lux * 1.2 * factor * self.mtreg / 69.0, 0, 0xFFFF)
        if self.mode in (0x20, 0x21, 0x23):
            self.powered = False
        return struct.pack(">H", raw)[:n].ljust(n, b"\xff")

    def status(self) -> dict[str, Any]:
        return {"powered": self.powered, "mode": f"0x{self.mode:02x}", "mtreg": self.mtreg}


# ---------------------------------------------------------------------------
class MPU6050(RegisterDevice):
    """InvenSense MPU-6050 accelerometer/gyroscope."""

    description = "InvenSense MPU-6050 6-axis IMU"
    default_address = 0x68

    accel_x = Param(0.0, "g")
    accel_y = Param(0.0, "g")
    accel_z = Param(1.0, "g")
    gyro_x = Param(0.0, "deg/s")
    gyro_y = Param(0.0, "deg/s")
    gyro_z = Param(0.0, "deg/s")
    temperature = Param(25.0, "degrees C")

    read_only = frozenset(range(0x3B, 0x61)) | {0x75}

    def __init__(self, **options: Any):
        super().__init__(**options)
        self._reset()

    def _reset(self) -> None:
        self.regs[:] = bytes(len(self.regs))
        self.regs[0x6B] = 0x40  # sleep
        self.regs[0x75] = 0x68

    def write_register(self, reg: int, value: int) -> None:
        if reg == 0x6B and value & 0x80:
            self._reset()
            return
        self.regs[reg] = value

    def i2c_start(self, read: bool) -> None:
        super().i2c_start(read)
        if read:
            self._sample()

    def _sample(self) -> None:
        a_lsb = 16384 >> ((self.regs[0x1C] >> 3) & 3)
        g_lsb = 131.0 / (1 << ((self.regs[0x1B] >> 3) & 3))
        s16 = lambda v: _clamp(v, -32768, 32767)  # noqa: E731
        if self.regs[0x6B] & 0x40:  # asleep: data registers frozen
            return
        struct.pack_into(
            ">hhhhhhh",
            self.regs,
            0x3B,
            s16(self.accel_x * a_lsb),
            s16(self.accel_y * a_lsb),
            s16(self.accel_z * a_lsb),
            s16((self.temperature - 36.53) * 340.0),
            s16(self.gyro_x * g_lsb),
            s16(self.gyro_y * g_lsb),
            s16(self.gyro_z * g_lsb),
        )

    def status(self) -> dict[str, Any]:
        return {"pointer": self.pointer, "sleep": bool(self.regs[0x6B] & 0x40)}
