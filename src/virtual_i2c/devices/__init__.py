"""Built-in device emulators and plugin loading."""

from __future__ import annotations

import importlib
import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

from ..device import I2CDevice
from .displays import SSD1306
from .generic import EEPROM, PCF8574, Registers
from .hd44780 import HD44780
from .sensors import BH1750, BME280, LM75, MPU6050, SHT3x

BUILTIN: dict[str, type[I2CDevice]] = {
    "lm75": LM75,
    "bme280": BME280,
    "bmp280": BME280,
    "sht3x": SHT3x,
    "sht31": SHT3x,
    "bh1750": BH1750,
    "mpu6050": MPU6050,
    "ssd1306": SSD1306,
    "sh1106": SSD1306,
    "hd44780": HD44780,
    "lcd1602": HD44780,
    "lcd2004": HD44780,
    "eeprom": EEPROM,
    "24cxx": EEPROM,
    "registers": Registers,
    "pcf8574": PCF8574,
}

#: Options implied by an alias.
ALIAS_DEFAULTS: dict[str, dict] = {
    "bmp280": {"chip_id": 0x58},
    "sh1106": {"controller": "sh1106"},
    "lcd2004": {"cols": 20, "rows": 4},
}


def load_module(target: str, base_dir: Path | None = None) -> ModuleType:
    """Import ``package.module`` or a ``path/to/file.py`` (relative to ``base_dir``)."""
    if not target.endswith(".py"):
        return importlib.import_module(target)
    path = Path(target)
    if not path.is_absolute() and base_dir is not None:
        path = base_dir / path
    path = path.resolve()
    mod_name = f"virtual_i2c_plugin_{path.stem}_{abs(hash(str(path)))}"
    module = sys.modules.get(mod_name)
    if module is None:
        spec = importlib.util.spec_from_file_location(mod_name, path)
        if spec is None or spec.loader is None:
            raise ValueError(f"cannot load plugin file {path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            del sys.modules[mod_name]
            raise
    return module


def load_object(ref: str, base_dir: Path | None = None) -> Any:
    """Resolve ``module:name`` or ``file.py:name``."""
    if ":" not in ref:
        raise ValueError(f"expected 'module:name' or 'file.py:name', got {ref!r}")
    target, name = ref.rsplit(":", 1)
    module = load_module(target, base_dir)
    try:
        return getattr(module, name)
    except AttributeError:
        raise ValueError(f"{target} has no attribute {name!r}") from None


def resolve(type_name: str, base_dir: Path | None = None) -> type[I2CDevice]:
    """Find a device class.

    ``type_name`` is a built-in name (``lm75``), ``package.module:Class`` or
    ``path/to/file.py:Class`` (relative to ``base_dir``).
    """
    key = type_name.lower()
    if key in BUILTIN:
        return BUILTIN[key]
    if ":" not in type_name:
        raise ValueError(f"unknown device type {type_name!r}; built-ins: {', '.join(sorted(BUILTIN))}")
    cls = load_object(type_name, base_dir)
    if not (isinstance(cls, type) and issubclass(cls, I2CDevice)):
        raise TypeError(f"{type_name} is not an I2CDevice subclass")
    return cls


__all__ = ["BUILTIN", "ALIAS_DEFAULTS", "resolve", "load_module", "load_object", "LM75", "BME280", "SHT3x", "BH1750", "MPU6050",
           "SSD1306", "HD44780", "EEPROM", "Registers", "PCF8574"]
