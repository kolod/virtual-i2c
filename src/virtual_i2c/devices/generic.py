"""Generic/custom slaves: 24Cxx EEPROM, register map, PCF8574 GPIO expander."""

from __future__ import annotations

import logging
import os
from typing import Any

from ..device import I2CDevice, Param, RegisterDevice

log = logging.getLogger(__name__)


class EEPROM(I2CDevice):
    """24Cxx serial EEPROM (AT24C02 ... AT24C512).

    1-byte word address for sizes <= 256 bytes, 2-byte above. Page writes wrap
    inside a page like the real chip; reads roll over the whole array.
    """

    description = "24Cxx I2C EEPROM, optionally persisted to a file"
    default_address = 0x50

    size = Param(256, "bytes", signal=False, type=int)
    page_size = Param(8, "bytes per write page", signal=False, type=int)
    file = Param("", "backing file (loaded at start, saved after writes)", signal=False, type=str)
    write_protect = Param(False, "WP pin high: ignore writes", signal=False, type=bool)
    fill = Param(0xFF, "initial content byte", signal=False, type=int)

    def __init__(self, **options: Any):
        super().__init__(**options)
        self.addr_bytes = 1 if self.size <= 256 else 2
        self.mem = bytearray([self.fill & 0xFF]) * self.size
        if self.file and os.path.exists(self.file):
            with open(self.file, "rb") as f:
                data = f.read(self.size)
            self.mem[: len(data)] = data
        self.ptr = 0
        self._need = 0
        self._acc = 0
        self._dirty = False

    def i2c_start(self, read: bool) -> None:
        if not read:
            self._need, self._acc = self.addr_bytes, 0

    def i2c_write(self, data: bytes) -> None:
        for b in data:
            if self._need:
                self._acc = (self._acc << 8) | b
                self._need -= 1
                if not self._need:
                    self.ptr = self._acc % self.size
                continue
            if not self.write_protect:
                self.mem[self.ptr] = b
                self._dirty = True
            page = self.ptr - self.ptr % self.page_size
            self.ptr = page + (self.ptr + 1 - page) % self.page_size

    def i2c_read(self, n: int) -> bytes:
        out = bytearray()
        for _ in range(n):
            out.append(self.mem[self.ptr])
            self.ptr = (self.ptr + 1) % self.size
        return bytes(out)

    def i2c_stop(self) -> None:
        if self._dirty and self.file:
            self.save()

    def save(self) -> None:
        tmp = self.file + ".tmp"
        with open(tmp, "wb") as f:
            f.write(self.mem)
        os.replace(tmp, self.file)
        self._dirty = False

    def close(self) -> None:
        if self._dirty and self.file:
            self.save()

    def status(self) -> dict[str, Any]:
        head = " ".join(f"{b:02x}" for b in self.mem[:32])
        return {"pointer": self.ptr, "first_32_bytes": head}


class Registers(RegisterDevice):
    """Register-map slave described entirely in config — no code needed.

    Example::

        type = "registers"
        address = 0x20
        size = 256
        address_bytes = 1
        registers = { 0x00 = 0x42, 0x10 = [1, 2, 3, 4] }
        read_only = [0x00]
    """

    description = "Generic register-map slave defined in config"

    size = Param(256, "number of registers", signal=False, type=int)
    address_bytes = Param(1, "register address width in bytes", signal=False, type=int)
    auto_increment = Param(True, "advance pointer after each byte", signal=False, type=bool)
    registers = Param({}, "initial values: {reg = value | [values...]}", signal=False, type=dict)
    read_only = Param([], "registers that ignore writes", signal=False, type=list)

    def __init__(self, **options: Any):
        super().__init__(**options)
        self.register_count = self.size
        self.regs = bytearray(self.size)
        self._ro = {int(r, 0) if isinstance(r, str) else int(r) for r in self.read_only}
        for key, value in self.registers.items():
            reg = int(key, 0) if isinstance(key, str) else int(key)
            values = value if isinstance(value, list) else [value]
            for i, v in enumerate(values):
                self.regs[(reg + i) % self.size] = int(v) & 0xFF

    def write_register(self, reg: int, value: int) -> None:
        if reg not in self._ro:
            self.regs[reg] = value

    def status(self) -> dict[str, Any]:
        nonzero = {f"0x{i:02x}": f"0x{v:02x}" for i, v in enumerate(self.regs) if v}
        return {"pointer": self.pointer, "nonzero_registers": nonzero}


class PCF8574(I2CDevice):
    """PCF8574 8-bit quasi-bidirectional I/O expander.

    Writing sets the output latch; reading returns ``latch & inputs`` (a pin
    reads low if either the latch drives it low or the outside pulls it low).
    """

    description = "PCF8574 8-bit GPIO expander"
    default_address = 0x20

    inputs = Param(0xFF, "external pin levels (bitmask)", signal=False, type=int)

    def __init__(self, **options: Any):
        super().__init__(**options)
        self.latch = 0xFF

    def i2c_write(self, data: bytes) -> None:
        if data:
            self.latch = data[-1]

    def i2c_read(self, n: int) -> bytes:
        return bytes([self.latch & self.inputs & 0xFF]) * n

    def status(self) -> dict[str, Any]:
        return {"latch": f"0b{self.latch:08b}", "pins": f"0b{self.latch & self.inputs & 0xFF:08b}"}
