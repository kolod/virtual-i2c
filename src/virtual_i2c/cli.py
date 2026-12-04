"""Command line interface: ``virtual-i2c run|types|list|get|set|show|snapshot|monitor``."""

from __future__ import annotations

import argparse
import base64
import json
import logging
import os
import sys
import time
from typing import Any

from .client import Client, ClientError
from .server import default_socket_path


def _int(s: str) -> int:
    return int(s, 0)


# -- control client ----------------------------------------------------------
def request(req: dict[str, Any], sock_path: str | None = None) -> Any:
    try:
        return Client(sock_path).request(req)
    except ClientError as e:
        raise SystemExit(f"error: {e}") from None


def _fmt(v: Any) -> str:
    if isinstance(v, float):
        return f"{v:.3f}"
    if isinstance(v, dict) and "value" in v:
        return f"{_fmt(v['value'])}  ({json.dumps(v['spec'])})"
    return json.dumps(v) if isinstance(v, (dict, list)) else str(v)


def _print_device(d: dict[str, Any], verbose: bool = True) -> None:
    flag = "" if d["enabled"] else "  [disabled]"
    print(f"i2c-{d['bus']}  0x{d['address']:02x}  {d['type']:<10} {d['name']}{flag}")
    if verbose:
        for k, v in d["params"].items():
            print(f"    {k:<14} = {_fmt(v)}")
        for k, v in d["status"].items():
            print(f"    {k:<14} : {_fmt(v)}")


# -- commands ----------------------------------------------------------------
def cmd_run(a: argparse.Namespace) -> None:
    from .config import ConfigError, load

    try:
        app, cfg = load(a.config)
        for script in a.script or []:
            app.load_script(script)
    except (ConfigError, OSError, ValueError) as e:
        raise SystemExit(f"config error: {e}") from None
    sock = None if a.no_socket else (a.socket or cfg.get("socket") or default_socket_path())
    try:
        app.serve_forever(control_socket=sock)
    except (PermissionError, RuntimeError) as e:
        raise SystemExit(f"error: {e}") from None


def cmd_types(a: argparse.Namespace) -> None:
    from .devices import ALIAS_DEFAULTS, BUILTIN

    for name, cls in BUILTIN.items():
        addr = f"0x{cls.default_address:02x}" if cls.default_address is not None else "—"
        alias = f"  (= {cls.__name__} {ALIAS_DEFAULTS[name]})" if name in ALIAS_DEFAULTS else ""
        print(f"{name:<10} {addr:<6} {cls.description}{alias}")
        if a.verbose and name not in ALIAS_DEFAULTS:
            for pname, p in cls.params().items():
                default = json.dumps(p.default) if not isinstance(p.default, str) else repr(p.default)
                print(f"    {pname:<14} default {default:<12} {p.doc}")


def cmd_list(a: argparse.Namespace) -> None:
    devices = request({"cmd": "list"}, a.socket)
    for d in devices:
        _print_device(d, a.verbose)


def cmd_get(a: argparse.Namespace) -> None:
    d = request({"cmd": "get", "bus": a.bus, "address": a.address}, a.socket)
    if a.param:
        merged = {**d["params"], **d["status"], "enabled": d["enabled"]}
        if a.param not in merged:
            raise SystemExit(f"error: no parameter {a.param!r}")
        v = merged[a.param]
        print(_fmt(v["value"] if isinstance(v, dict) and "value" in v else v))
    else:
        _print_device(d)


def cmd_set(a: argparse.Namespace) -> None:
    value: Any = a.value
    try:
        value = json.loads(a.value)
    except json.JSONDecodeError:
        try:
            value = int(a.value, 0)
        except ValueError:
            pass
    d = request({"cmd": "set", "bus": a.bus, "address": a.address, "param": a.param, "value": value}, a.socket)
    _print_device(d)


def cmd_show(a: argparse.Namespace) -> None:
    req = {"cmd": "show", "bus": a.bus, "address": a.address, "style": a.style}
    if not a.watch:
        print(request(req, a.socket))
        return
    try:
        while True:
            text = request(req, a.socket)
            sys.stdout.write("\x1b[H\x1b[2J" + text + "\n")
            sys.stdout.flush()
            time.sleep(a.watch)
    except KeyboardInterrupt:
        pass


def cmd_snapshot(a: argparse.Namespace) -> None:
    data = request({"cmd": "snapshot", "bus": a.bus, "address": a.address, "scale": a.scale}, a.socket)
    with open(a.file, "wb") as f:
        f.write(base64.b64decode(data))
    print(f"wrote {os.path.abspath(a.file)}")


def cmd_monitor(a: argparse.Namespace) -> None:
    try:
        for ev in Client(a.socket).monitor(a.bus, a.address):
            ops = " | ".join(f"{k} [{' '.join(d[i:i + 2] for i in range(0, len(d), 2)) or '-'}]" for k, d in ev["ops"])
            stamp = time.strftime("%H:%M:%S", time.localtime(ev["time"])) + f".{int(ev['time'] * 1000) % 1000:03d}"
            err = f"  ERROR {ev['error']}" if ev["error"] else ""
            print(f"{stamp} i2c-{ev['bus']} 0x{ev['address']:02x} {ev['device'] or '-':<22} {ops}{err}", flush=True)
    except ClientError as e:
        raise SystemExit(f"error: {e}") from None
    except KeyboardInterrupt:
        pass


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="virtual-i2c", description="Virtual I2C buses with Python device emulators")
    p.add_argument("-v", "--verbose", action="store_true", help="debug output / more detail")
    p.add_argument("--socket", help="control socket path")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("-v", "--verbose", action="store_true", default=argparse.SUPPRESS)
    common.add_argument("--socket", default=argparse.SUPPRESS)
    sub = p.add_subparsers(dest="command", required=True)

    r = sub.add_parser("run", parents=[common], help="create the buses from a TOML config and serve them (needs root)")
    r.add_argument("config")
    r.add_argument("--no-socket", action="store_true", help="do not open the control socket")
    r.add_argument("--script", action="append", metavar="FILE.py",
                   help="scenario script with setup(app) [and teardown(app)]; repeatable")
    r.set_defaults(func=cmd_run)

    t = sub.add_parser("types", parents=[common], help="list built-in device types (-v: with parameters)")
    t.set_defaults(func=cmd_types)

    ls = sub.add_parser("list", parents=[common], help="list devices of the running server (-v: with values)")
    ls.set_defaults(func=cmd_list)

    def dev_args(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("bus", type=int)
        sp.add_argument("address", type=_int)

    g = sub.add_parser("get", parents=[common], help="show a device's parameters and state")
    dev_args(g)
    g.add_argument("param", nargs="?")
    g.set_defaults(func=cmd_get)

    s = sub.add_parser("set", parents=[common], help="change a parameter, e.g. 'set 30 0x48 temperature 31.5'")
    dev_args(s)
    s.add_argument("param")
    s.add_argument("value", help='number, or JSON spec like \'{"type":"sequence","values":[20,30],"interval":2}\'')
    s.set_defaults(func=cmd_set)

    sh = sub.add_parser("show", parents=[common], help="draw a display in the terminal")
    dev_args(sh)
    sh.add_argument("--style", choices=["blocks", "braille", "cgram"], default="blocks",
                    help="OLED: blocks/braille; LCD: cgram shows custom characters")
    sh.add_argument("--watch", type=float, metavar="SEC", help="refresh every SEC seconds")
    sh.set_defaults(func=cmd_show)

    sn = sub.add_parser("snapshot", parents=[common], help="save a display as PNG")
    dev_args(sn)
    sn.add_argument("file")
    sn.add_argument("--scale", type=int, default=4)
    sn.set_defaults(func=cmd_snapshot)

    mo = sub.add_parser("monitor", parents=[common], help="print bus traffic live")
    mo.add_argument("bus", type=int, nargs="?")
    mo.add_argument("address", type=_int, nargs="?")
    mo.set_defaults(func=cmd_monitor)

    a = p.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if a.verbose and a.command == "run" else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    a.func(a)
