"""Python client for a running virtual-i2c server (no root needed).

Use it from test code to change sensor values in real time while the
software under test talks to /dev/i2c-N::

    from virtual_i2c.client import Client

    emu = Client()
    emu.set(1, 0x44, "temperature", 35.0)
    emu.set(1, 0x44, "humidity", {"type": "sequence", "values": [40, 60], "interval": 1})
    emu.get(1, 0x44)["params"]["temperature"]
    for txn in emu.monitor(bus=1, address=0x44):   # live bus traffic
        print(txn)
"""

from __future__ import annotations

import base64
import json
import os
import socket
from collections.abc import Iterator
from typing import Any


class ClientError(Exception):
    pass


def candidate_paths(explicit: str | None = None) -> list[str]:
    if explicit:
        return [explicit]
    paths = []
    env = os.environ.get("VIRTUAL_I2C_SOCKET")
    if env:
        paths.append(env)
    paths.append("/run/virtual-i2c.sock")
    runtime = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    paths.append(os.path.join(runtime, "virtual-i2c.sock"))
    return list(dict.fromkeys(paths))


class Client:
    def __init__(self, socket_path: str | None = None, timeout: float = 5.0):
        self.socket_path = socket_path
        self.timeout = timeout

    def _connect(self) -> socket.socket:
        last: Exception | None = None
        for path in candidate_paths(self.socket_path):
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(self.timeout)
            try:
                s.connect(path)
                return s
            except (FileNotFoundError, ConnectionRefusedError) as e:
                s.close()
                last = e
            except PermissionError as e:
                s.close()
                raise ClientError(f"{path}: permission denied ({e})") from None
        raise ClientError(f"no running virtual-i2c server found ({last})")

    def request(self, req: dict[str, Any]) -> Any:
        with self._connect() as s:
            s.sendall(json.dumps(req).encode() + b"\n")
            data = b""
            while not data.endswith(b"\n"):
                chunk = s.recv(65536)
                if not chunk:
                    break
                data += chunk
        if not data:
            raise ClientError("server closed the connection")
        reply = json.loads(data)
        if not reply["ok"]:
            raise ClientError(reply["error"])
        return reply["result"]

    # -- convenience --------------------------------------------------------
    def list(self) -> list[dict[str, Any]]:
        return self.request({"cmd": "list"})

    def get(self, bus: int, address: int) -> dict[str, Any]:
        return self.request({"cmd": "get", "bus": bus, "address": address})

    def value(self, bus: int, address: int, param: str) -> Any:
        """Current (last sampled, for dynamic sources) value of a parameter."""
        v = self.get(bus, address)["params"][param]
        return v["value"] if isinstance(v, dict) and "spec" in v else v

    def set(self, bus: int, address: int, param: str, value: Any) -> dict[str, Any]:
        """Set a parameter: a number or a signal spec (sequence, sine, ...).
        ``param="enabled"`` with ``False`` makes the device NACK (unplugged)."""
        return self.request({"cmd": "set", "bus": bus, "address": address, "param": param, "value": value})

    def show(self, bus: int, address: int, style: str = "") -> str:
        return self.request({"cmd": "show", "bus": bus, "address": address, "style": style})

    def snapshot(self, bus: int, address: int, scale: int = 4) -> bytes:
        return base64.b64decode(self.request({"cmd": "snapshot", "bus": bus, "address": address, "scale": scale}))

    def monitor(self, bus: int | None = None, address: int | None = None) -> Iterator[dict[str, Any]]:
        """Yield transactions as they happen: ``{"bus", "address", "device",
        "ops": [["W", hex], ["R", hex]], "error", "time"}``."""
        s = self._connect()
        s.settimeout(None)
        try:
            s.sendall(json.dumps({"cmd": "monitor", "bus": bus, "address": address}).encode() + b"\n")
            f = s.makefile("rb")
            first = json.loads(f.readline())
            if not first.get("ok"):
                raise ClientError(first.get("error", "monitor refused"))
            for line in f:
                if line.strip():
                    yield json.loads(line)
        finally:
            s.close()
