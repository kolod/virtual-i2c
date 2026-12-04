"""Run virtual buses as /dev/i2c-N nodes and serve the control socket."""

from __future__ import annotations

import base64
import grp
import json
import logging
import os
import socketserver
import threading
import time
from pathlib import Path
from typing import Any

from .bus import Bus
from .cuse import CuseServer
from .device import I2CDevice
from .i2cdev import I2CDevNode

log = logging.getLogger("virtual_i2c")


def default_socket_path() -> str:
    env = os.environ.get("VIRTUAL_I2C_SOCKET")
    if env:
        return env
    if os.geteuid() == 0:
        return "/run/virtual-i2c.sock"
    return os.path.join(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"), "virtual-i2c.sock")


def _access_ids(group: str | None) -> tuple[int, int]:
    """Owner/group for created nodes: the sudo caller and the given group."""
    uid = int(os.environ.get("SUDO_UID", "-1"))
    gid = -1
    if group:
        try:
            gid = grp.getgrnam(group).gr_gid
        except KeyError:
            log.warning("group %r does not exist", group)
    if gid == -1:
        gid = int(os.environ.get("SUDO_GID", "-1"))
    return uid, gid


class VirtualI2C:
    def __init__(self, mode: int = 0o660, group: str | None = "i2c"):
        self.buses: dict[int, Bus] = {}
        self.mode = mode
        self.group = group
        self._servers: list[CuseServer] = []
        self._threads: list[threading.Thread] = []
        self._control: socketserver.BaseServer | None = None
        self._control_path: str | None = None

    # -- setup -------------------------------------------------------------
    def bus(self, number: int) -> Bus:
        if number not in self.buses:
            self.buses[number] = Bus(number)
        return self.buses[number]

    def add(self, bus: int, address: int, device: I2CDevice) -> I2CDevice:
        return self.bus(bus).add(address, device)

    def device(self, bus: int, address: int) -> I2CDevice:
        if bus not in self.buses:
            raise KeyError(f"no bus {bus}")
        return self.buses[bus].get(address)

    # -- running -----------------------------------------------------------
    def start(self, control_socket: str | None = None) -> None:
        for number, bus in sorted(self.buses.items()):
            devname = f"i2c-{number}"
            if os.path.exists(f"/dev/{devname}"):
                raise RuntimeError(f"/dev/{devname} already exists — pick another bus number")
            server = CuseServer(devname, I2CDevNode(bus))
            try:
                server.open()
            except PermissionError:
                raise PermissionError(
                    "cannot open /dev/cuse: run as root (sudo .venv/bin/virtual-i2c ...) "
                    "or grant access with a udev rule (see README)"
                ) from None
            except FileNotFoundError:
                raise RuntimeError("/dev/cuse missing: load the module with 'sudo modprobe cuse'") from None
            t = threading.Thread(target=server.serve_forever, name=devname, daemon=True)
            t.start()
            self._servers.append(server)
            self._threads.append(t)
            self._wait_node(server)
        if control_socket:
            self._start_control(control_socket)

    def _wait_node(self, server: CuseServer) -> None:
        path = f"/dev/{server.devname}"
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if server.ready and os.path.exists(path):
                break
            time.sleep(0.02)
        else:
            raise RuntimeError(f"{path} did not appear (CUSE init failed?)")
        uid, gid = _access_ids(self.group)
        try:
            os.chown(path, uid, gid)
            os.chmod(path, self.mode)
        except PermissionError:
            log.warning("cannot change permissions of %s", path)
        log.info("serving %s (%d devices)", path, len(self.buses[int(server.devname[4:])].devices))

    def _start_control(self, path: str) -> None:
        if os.path.exists(path):
            os.unlink(path)
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        app = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                for line in self.rfile:
                    try:
                        reply = {"ok": True, "result": app.control(json.loads(line))}
                    except Exception as e:  # report every failure to the client
                        reply = {"ok": False, "error": f"{type(e).__name__}: {e}"}
                    self.wfile.write(json.dumps(reply, default=str).encode() + b"\n")

        class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
            daemon_threads = True

        self._control = Server(path, Handler)
        uid, gid = _access_ids(self.group)
        try:
            os.chown(path, uid, gid)
            os.chmod(path, self.mode)
        except PermissionError:
            pass
        self._control_path = path
        threading.Thread(target=self._control.serve_forever, name="control", daemon=True).start()
        log.info("control socket %s", path)

    def stop(self) -> None:
        if self._control:
            self._control.shutdown()
            self._control.server_close()
            if self._control_path and os.path.exists(self._control_path):
                os.unlink(self._control_path)
        for s in self._servers:
            s.stop()
        for t in self._threads:
            t.join(timeout=2)
        for bus in self.buses.values():
            for dev in bus.devices.values():
                try:
                    dev.close()
                except Exception:
                    log.exception("closing %s", dev.name)

    def serve_forever(self, control_socket: str | None = None) -> None:
        """Start, block until SIGINT/SIGTERM, then clean up."""
        import signal

        # A plain flag: calling Event.set() from a signal handler can deadlock
        # against Event.wait() running in the same (main) thread.
        stopping: list[int] = []
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, lambda signum, _frame: stopping.append(signum))
        try:
            self.start(control_socket)
            while not stopping and all(t.is_alive() for t in self._threads):
                time.sleep(0.2)
        finally:
            log.info("shutting down")
            self.stop()

    # -- control protocol --------------------------------------------------
    def describe(self, bus: int, address: int, dev: I2CDevice) -> dict[str, Any]:
        return {
            "bus": bus,
            "address": address,
            "name": dev.name,
            "type": type(dev).__name__,
            "enabled": dev.enabled,
            "params": dev.get_params(),
            "status": dev.status(),
        }

    def control(self, req: dict[str, Any]) -> Any:
        cmd = req.get("cmd")
        if cmd == "list":
            return [
                self.describe(n, a, d)
                for n, b in sorted(self.buses.items())
                for a, d in sorted(b.devices.items())
            ]
        bus, addr = int(req["bus"]), int(req["address"])
        dev = self.device(bus, addr)
        lock = self.buses[bus].lock
        with lock:
            if cmd == "get":
                return self.describe(bus, addr, dev)
            if cmd == "set":
                name, value = req["param"], req["value"]
                if name == "enabled":
                    dev.enabled = bool(value)
                elif name not in dev.params():
                    raise KeyError(f"{dev.name} has no parameter {name!r} (have: {', '.join(dev.params())})")
                else:
                    setattr(dev, name, value)
                return self.describe(bus, addr, dev)
            if cmd == "show":
                text = dev.render(req.get("style", ""))
                if text is None:
                    raise ValueError(f"{dev.name} is not a display")
                return text
            if cmd == "snapshot":
                png = dev.snapshot(int(req.get("scale", 4)))
                if png is None:
                    raise ValueError(f"{dev.name} has no image output")
                return base64.b64encode(png).decode()
        raise ValueError(f"unknown command {cmd!r}")
