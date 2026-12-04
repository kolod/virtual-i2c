"""Example custom slaves, loaded from config with type = "custom_device.py:<Class>"."""

from virtual_i2c import I2CDevice, Param, RegisterDevice


class Counter(RegisterDevice):
    """Register map device with behaviour:

    0x00 WHO_AM_I (0xC0, read-only)
    0x01 CTRL     bit0 = run
    0x02 COUNT    increments on every read while running
    0x03 STEP     amount added per read
    0x10..0x13    TEMP as 32-bit big-endian milli-degrees (from a Param)
    """

    description = "demo counter with registers"
    default_address = 0x30

    step = Param(1, "initial STEP register", signal=False, type=int)
    temperature = Param(21.5, "degrees C exposed at 0x10")
    read_only = frozenset({0x00, 0x02}) | frozenset(range(0x10, 0x14))

    def __init__(self, **options):
        super().__init__(**options)
        self.regs[0x00] = 0xC0
        self.regs[0x03] = self.step & 0xFF

    def read_register(self, reg: int) -> int:
        if reg == 0x02 and self.regs[0x01] & 1:
            self.regs[0x02] = (self.regs[0x02] + self.regs[0x03]) & 0xFF
        if reg == 0x10:  # latch the whole 32-bit value on first byte
            self.regs[0x10:0x14] = int(self.temperature * 1000).to_bytes(4, "big", signed=True)
        return self.regs[reg]


class Echo(I2CDevice):
    """Raw-protocol device: reads return the last written bytes, reversed."""

    description = "echoes the last write back reversed"

    def __init__(self, **options):
        super().__init__(**options)
        self.last = b""
        self._buf = bytearray()

    def i2c_start(self, read: bool) -> None:
        if not read:
            self._buf = bytearray()

    def i2c_write(self, data: bytes) -> None:
        self._buf += data
        self.last = bytes(reversed(self._buf))

    def i2c_read(self, n: int) -> bytes:
        return self.last[:n]

    def status(self):
        return {"last": self.last.hex(" ")}
