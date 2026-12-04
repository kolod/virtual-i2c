"""Virtual I2C buses served as /dev/i2c-N with Python device emulators."""

from .bus import AddressNack, Bus, DataNack, I2CError, Msg, Transaction
from .device import I2CDevice, Param, RegisterDevice
from .server import VirtualI2C
from .signals import Callback, Sequence

__all__ = [
    "AddressNack", "Bus", "Callback", "DataNack", "I2CError", "Msg", "Sequence", "Transaction",
    "I2CDevice", "Param", "RegisterDevice", "VirtualI2C", "main",
]


def main() -> None:
    from .cli import main as _main

    _main()
