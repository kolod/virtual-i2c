"""Thermostat: example "software under test" for the scenario in scenario.py.

It is ordinary I2C code with no emulator-specific parts. It reads an SHT3x and
switches a heater on PCF8574 pin P0 (active low), with hysteresis. Run it
against the emulated room:

    sudo .venv/bin/virtual-i2c run examples/thermostat.toml     # terminal 1
    uv run python examples/thermostat.py                         # terminal 2

Options: --sensor-bus/--io-bus (default 1), --setpoint, --hysteresis,
--duration, --interval. Use ``virtual-i2c monitor 1`` to watch the traffic.
The test mode can override the room at any time, for example
``virtual-i2c set 1 0x44 temperature 25``.
"""

from __future__ import annotations

import argparse
import time

from smbus2 import SMBus, i2c_msg

SHT3X_SINGLE_SHOT = (0x24, 0x00)  # high repeatability, no clock stretching
HEATER_PIN = 0x01  # PCF8574 P0, active low


def crc8(data: bytes) -> int:
    crc = 0xFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = ((crc << 1) ^ 0x31) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc


class Thermostat:
    def __init__(self, sensors: SMBus, io: SMBus, setpoint: float = 20.0, hysteresis: float = 0.5,
                 sht_addr: int = 0x44, io_addr: int = 0x21):
        self.sensors, self.io = sensors, io
        self.setpoint, self.hysteresis = setpoint, hysteresis
        self.sht_addr, self.io_addr = sht_addr, io_addr
        self.heater: bool | None = None

    def read(self) -> tuple[float, float]:
        """One SHT3x single-shot measurement: (degrees C, %RH)."""
        self.sensors.write_i2c_block_data(self.sht_addr, SHT3X_SINGLE_SHOT[0], [SHT3X_SINGLE_SHOT[1]])
        time.sleep(0.016)  # max measurement time, high repeatability
        msg = i2c_msg.read(self.sht_addr, 6)
        self.sensors.i2c_rdwr(msg)
        d = bytes(msg)
        if crc8(d[0:2]) != d[2] or crc8(d[3:5]) != d[5]:
            raise OSError("SHT3x CRC mismatch")
        t = -45 + 175 * ((d[0] << 8) | d[1]) / 65535
        h = 100 * ((d[3] << 8) | d[4]) / 65535
        return t, h

    def set_heater(self, on: bool) -> None:
        self.io.write_byte(self.io_addr, 0xFF & ~HEATER_PIN if on else 0xFF)
        self.heater = on

    def step(self) -> tuple[float, float, bool]:
        """Read the sensor and apply the control law: on below setpoint,
        off above setpoint + hysteresis."""
        t, h = self.read()
        if self.heater is None:
            want = t < self.setpoint
        elif self.heater:
            want = t < self.setpoint + self.hysteresis
        else:
            want = t < self.setpoint
        if want != self.heater:
            self.set_heater(want)
        return t, h, bool(self.heater)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--sensor-bus", type=int, default=1, help="bus with the SHT3x (default 1)")
    p.add_argument("--io-bus", type=int, default=1, help="bus with the PCF8574 (default 1)")
    p.add_argument("--setpoint", type=float, default=20.0)
    p.add_argument("--hysteresis", type=float, default=0.5)
    p.add_argument("--duration", type=float, default=45.0, help="seconds to run (0 = forever)")
    p.add_argument("--interval", type=float, default=0.5, help="control period in seconds")
    p.add_argument("--print-every", type=float, default=3.0, help="status line period in seconds")
    a = p.parse_args()

    with SMBus(a.sensor_bus) as sensors, SMBus(a.io_bus) as io:
        ctl = Thermostat(sensors, io, a.setpoint, a.hysteresis)
        t0 = last_print = time.monotonic()
        switches = 0
        prev = None
        try:
            while a.duration <= 0 or time.monotonic() - t0 < a.duration:
                t, h, heater = ctl.step()
                now = time.monotonic()
                prev_was_none = prev is None
                changed = prev is not None and heater != prev
                switches += changed
                prev = heater
                if changed or prev_was_none or now - last_print >= a.print_every:
                    mark = "  <- switched" if changed else ""
                    print(f"{now - t0:6.1f}s  {t:6.2f} °C  {h:5.1f} %RH  heater {'ON ' if heater else 'off'}{mark}",
                          flush=True)
                    last_print = now
                time.sleep(a.interval)
        except KeyboardInterrupt:
            pass
        finally:
            ctl.set_heater(False)
        print(f"done: {switches} heater switches, heater left off")


if __name__ == "__main__":
    main()
