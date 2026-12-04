"""Load a TOML configuration into a :class:`VirtualI2C`.

Example::

    socket = "/run/virtual-i2c.sock"   # optional
    mode = "0660"                       # permissions of the /dev nodes
    group = "i2c"

    [[bus]]
    number = 30

    [[bus.device]]
    type = "lm75"
    address = 0x48
    temperature = { type = "sine", min = 20, max = 30, period = 60 }
"""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

from .devices import ALIAS_DEFAULTS, load_object, resolve
from .server import VirtualI2C


class ConfigError(Exception):
    pass


def _resolve_callbacks(value: Any, base_dir: Path | None) -> Any:
    """Turn ``{type="callback", function="file.py:fn"}`` into a real function,
    looking files up relative to the config file."""
    if isinstance(value, dict) and value.get("type") == "callback" and isinstance(value.get("function"), str):
        return {**value, "function": load_object(value["function"], base_dir)}
    return value


def build(cfg: dict[str, Any], base_dir: Path | None = None) -> VirtualI2C:
    mode = cfg.get("mode", "0660")
    app = VirtualI2C(mode=int(mode, 8) if isinstance(mode, str) else int(mode), group=cfg.get("group", "i2c"))
    buses = cfg.get("bus", [])
    if not buses:
        raise ConfigError("no [[bus]] defined")
    for b in buses:
        if "number" not in b:
            raise ConfigError("every [[bus]] needs a 'number'")
        number = int(b["number"])
        bus = app.bus(number)
        for d in b.get("device", []):
            opts = dict(d)
            type_name = opts.pop("type", None)
            if not type_name:
                raise ConfigError(f"bus {number}: device without 'type'")
            try:
                cls = resolve(type_name, base_dir)
            except Exception as e:
                raise ConfigError(f"bus {number}: {e}") from e
            address = opts.pop("address", cls.default_address)
            if address is None:
                raise ConfigError(f"bus {number}: {type_name} needs an 'address'")
            try:
                opts = {k: _resolve_callbacks(v, base_dir) for k, v in opts.items()}
            except Exception as e:
                raise ConfigError(f"bus {number} {type_name}: {e}") from e
            options = {**ALIAS_DEFAULTS.get(type_name.lower(), {}), **opts}
            options.setdefault("name", f"{type_name}@{number}:0x{int(address):02x}")
            try:
                bus.add(int(address), cls(**options))
            except (TypeError, ValueError) as e:
                raise ConfigError(f"bus {number} 0x{int(address):02x}: {e}") from e
    for script in cfg.get("scripts", []):
        try:
            app.load_script(script, base_dir)
        except Exception as e:
            raise ConfigError(f"script {script}: {e}") from e
    return app


def load(path: str | Path) -> tuple[VirtualI2C, dict[str, Any]]:
    path = Path(path)
    with open(path, "rb") as f:
        cfg = tomllib.load(f)
    return build(cfg, path.parent), cfg
