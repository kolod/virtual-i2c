"""Virtual I2C bus: routes transfers to emulated devices, emulates SMBus."""

from __future__ import annotations

import errno
import logging
import threading
from dataclasses import dataclass, field
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .device import I2CDevice

log = logging.getLogger("virtual_i2c.bus")

# i2c_msg flags
I2C_M_RD = 0x0001
I2C_M_TEN = 0x0010
I2C_M_RECV_LEN = 0x0400
I2C_M_IGNORE_NAK = 0x1000
I2C_M_NOSTART = 0x4000
I2C_M_STOP = 0x8000

# SMBus transaction types (linux/i2c.h)
I2C_SMBUS_WRITE = 0
I2C_SMBUS_READ = 1
I2C_SMBUS_QUICK = 0
I2C_SMBUS_BYTE = 1
I2C_SMBUS_BYTE_DATA = 2
I2C_SMBUS_WORD_DATA = 3
I2C_SMBUS_PROC_CALL = 4
I2C_SMBUS_BLOCK_DATA = 5
I2C_SMBUS_I2C_BLOCK_BROKEN = 6
I2C_SMBUS_BLOCK_PROC_CALL = 7
I2C_SMBUS_I2C_BLOCK_DATA = 8
I2C_SMBUS_BLOCK_MAX = 32
SMBUS_DATA_SIZE = I2C_SMBUS_BLOCK_MAX + 2  # union i2c_smbus_data


class I2CError(Exception):
    errno = errno.EIO


class AddressNack(I2CError):
    """Nobody acknowledged the address byte."""

    errno = errno.ENXIO


class DataNack(I2CError):
    """The device refused a data byte."""

    errno = errno.EIO


@dataclass
class Msg:
    addr: int
    flags: int = 0
    data: bytes = b""  # payload for writes
    length: int = 0  # requested length for reads

    @property
    def is_read(self) -> bool:
        return bool(self.flags & I2C_M_RD)

    @classmethod
    def write(cls, addr: int, data: bytes | list[int]) -> Msg:
        return cls(addr, 0, bytes(data))

    @classmethod
    def read(cls, addr: int, length: int, flags: int = 0) -> Msg:
        return cls(addr, I2C_M_RD | flags, b"", length)


@dataclass
class Transaction:
    """What happened on the bus with one device during one START..STOP.

    ``ops`` lists ("W", data) / ("R", data) phases in order. ``error`` is set
    when the transaction failed (for example an address NACK).
    """

    bus: int
    address: int
    device: I2CDevice | None
    ops: list[tuple[str, bytes]] = field(default_factory=list)
    error: str | None = None

    @property
    def writes(self) -> list[bytes]:
        return [d for k, d in self.ops if k == "W"]

    @property
    def reads(self) -> list[bytes]:
        return [d for k, d in self.ops if k == "R"]

    @property
    def written(self) -> bytes:
        """All bytes written by the master, concatenated."""
        return b"".join(self.writes)

    @property
    def read(self) -> bytes:
        """All bytes returned to the master, concatenated."""
        return b"".join(self.reads)

    def __str__(self) -> str:
        body = " | ".join(f"{k} [{_hex(d)}]" for k, d in self.ops)
        err = f" ERROR {self.error}" if self.error else ""
        return f"i2c-{self.bus} 0x{self.address:02x} {body}{err}"


def _hex(data: bytes) -> str:
    return " ".join(f"{b:02x}" for b in data) or "-"


@dataclass
class Bus:
    number: int
    devices: dict[int, I2CDevice] = field(default_factory=dict)
    lock: threading.RLock = field(default_factory=threading.RLock)
    #: Called with every :class:`Transaction` on this bus (all addresses, NACKs too).
    listeners: list[Callable[[Transaction], Any]] = field(default_factory=list)

    def on_transaction(self, fn: Callable[[Transaction], Any]) -> Callable[[Transaction], Any]:
        """Register ``fn(transaction)`` for every transaction; usable as a decorator."""
        self.listeners.append(fn)
        return fn

    def add(self, address: int, device: I2CDevice) -> I2CDevice:
        with self.lock:
            if address in self.devices:
                raise ValueError(f"bus {self.number}: address 0x{address:02x} already in use")
            device.attach(self, address)
            self.devices[address] = device
        return device

    def remove(self, address: int) -> None:
        with self.lock:
            dev = self.devices.pop(address)
            dev.detach()

    def get(self, address: int) -> I2CDevice:
        try:
            return self.devices[address]
        except KeyError:
            raise KeyError(f"bus {self.number}: no device at 0x{address:02x}") from None

    # -- raw I2C ---------------------------------------------------------
    def transfer(self, msgs: list[Msg]) -> list[bytes]:
        """Run a combined transaction (START ... repeated START ... STOP).

        Returns the data of each read message, in order.
        """
        results: list[bytes] = []
        touched: list[I2CDevice] = []
        trace: list[str] = []
        txns: dict[int, Transaction] = {}
        error: str | None = None
        with self.lock:
            try:
                for m in msgs:
                    dev = self.devices.get(m.addr)
                    txn = txns.setdefault(m.addr, Transaction(self.number, m.addr, dev))
                    if dev is None or not dev.enabled:
                        trace.append(f"0x{m.addr:02x} NACK")
                        raise AddressNack()
                    if dev not in touched:
                        touched.append(dev)
                    dev.i2c_start(m.is_read)
                    if m.is_read:
                        if m.flags & I2C_M_RECV_LEN:
                            first = _exact(dev.i2c_read(1), 1)
                            count = min(first[0], I2C_SMBUS_BLOCK_MAX)
                            data = first + _exact(dev.i2c_read(count), count) if count else first
                        else:
                            data = _exact(dev.i2c_read(m.length), m.length) if m.length else b""
                        results.append(data)
                        txn.ops.append(("R", data))
                        trace.append(f"0x{m.addr:02x} R [{_hex(data)}]")
                    else:
                        txn.ops.append(("W", m.data))
                        dev.i2c_write(m.data)
                        trace.append(f"0x{m.addr:02x} W [{_hex(m.data)}]")
            except I2CError as e:
                error = type(e).__name__
                raise
            except Exception as e:
                error = f"{type(e).__name__}: {e}"
                log.exception("bus %d: device error", self.number)
                raise I2CError() from e
            finally:
                for dev in touched:
                    try:
                        dev.i2c_stop()
                    except Exception:
                        log.exception("bus %d: device error in stop", self.number)
                if log.isEnabledFor(logging.DEBUG):
                    log.debug("i2c-%d: %s", self.number, " | ".join(trace))
                self._notify(txns.values(), error)
        return results

    def _notify(self, txns: Any, error: str | None) -> None:
        for txn in txns:
            txn.error = error
            targets = list(self.listeners) + (list(txn.device.listeners) if txn.device else [])
            for fn in targets:
                try:
                    fn(txn)
                except Exception:
                    log.exception("bus %d: transaction listener failed", self.number)

    # -- SMBus emulated on top of I2C (like i2c_smbus_xfer_emulated) -------
    def smbus(self, addr: int, read_write: int, command: int, size: int, data: bytes) -> bytes:
        """Execute an SMBus transaction; ``data`` / result are a 34-byte i2c_smbus_data."""
        buf = bytearray(data.ljust(SMBUS_DATA_SIZE, b"\0")[:SMBUS_DATA_SIZE])
        rd = read_write == I2C_SMBUS_READ
        W, R = Msg.write, Msg.read
        if size == I2C_SMBUS_QUICK:
            self.transfer([R(addr, 0) if rd else W(addr, b"")])
        elif size == I2C_SMBUS_BYTE:
            if rd:
                buf[0] = self.transfer([R(addr, 1)])[0][0]
            else:
                self.transfer([W(addr, [command])])
        elif size == I2C_SMBUS_BYTE_DATA:
            if rd:
                buf[0] = self.transfer([W(addr, [command]), R(addr, 1)])[0][0]
            else:
                self.transfer([W(addr, [command, buf[0]])])
        elif size in (I2C_SMBUS_WORD_DATA, I2C_SMBUS_PROC_CALL):
            if size == I2C_SMBUS_PROC_CALL:
                rd = True
                r = self.transfer([W(addr, [command, buf[0], buf[1]]), R(addr, 2)])[0]
                buf[0:2] = r
            elif rd:
                buf[0:2] = self.transfer([W(addr, [command]), R(addr, 2)])[0]
            else:
                self.transfer([W(addr, [command, buf[0], buf[1]])])
        elif size in (I2C_SMBUS_BLOCK_DATA, I2C_SMBUS_BLOCK_PROC_CALL):
            if size == I2C_SMBUS_BLOCK_PROC_CALL or not rd:
                n = buf[0]
                if not 1 <= n <= I2C_SMBUS_BLOCK_MAX:
                    raise I2CError()
                out = W(addr, bytes([command]) + bytes(buf[0:n + 1]))
                if size == I2C_SMBUS_BLOCK_DATA:
                    self.transfer([out])
                    return bytes(buf)
                r = self.transfer([out, R(addr, 1, I2C_M_RECV_LEN)])[0]
            else:
                r = self.transfer([W(addr, [command]), R(addr, 1, I2C_M_RECV_LEN)])[0]
            buf[0:len(r)] = r
        elif size in (I2C_SMBUS_I2C_BLOCK_DATA, I2C_SMBUS_I2C_BLOCK_BROKEN):
            n = min(buf[0], I2C_SMBUS_BLOCK_MAX)
            if rd:
                if size == I2C_SMBUS_I2C_BLOCK_BROKEN:
                    n = I2C_SMBUS_BLOCK_MAX
                r = self.transfer([W(addr, [command]), R(addr, n)])[0]
                buf[0] = n
                buf[1:1 + n] = r
            else:
                self.transfer([W(addr, bytes([command]) + bytes(buf[1:1 + n]))])
        else:
            raise I2CError()
        return bytes(buf)


def _exact(data: bytes | bytearray | list[int], n: int) -> bytes:
    """Devices may return short reads: pad with 0xFF like a released bus."""
    data = bytes(data)
    return data[:n] if len(data) >= n else data + b"\xff" * (n - len(data))
