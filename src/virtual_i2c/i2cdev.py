"""Linux ``i2c-dev`` semantics (read/write/ioctl on /dev/i2c-N) over CUSE."""

from __future__ import annotations

import errno
import logging
import struct
from dataclasses import dataclass

from . import bus as B
from .bus import Bus, I2CError, Msg
from .cuse import CuseDevice, CuseError, IoctlRequest, IoctlRetry

log = logging.getLogger(__name__)

I2C_RETRIES = 0x0701
I2C_TIMEOUT = 0x0702
I2C_SLAVE = 0x0703
I2C_TENBIT = 0x0704
I2C_FUNCS = 0x0705
I2C_SLAVE_FORCE = 0x0706
I2C_RDWR = 0x0707
I2C_PEC = 0x0708
I2C_SMBUS = 0x0720

I2C_RDWR_IOCTL_MAX_MSGS = 42
MAX_MSG_LEN = 8192

I2C_FUNC_I2C = 0x00000001
I2C_FUNC_10BIT_ADDR = 0x00000002
I2C_FUNC_SMBUS_BLOCK_PROC_CALL = 0x00008000
I2C_FUNC_SMBUS_QUICK = 0x00010000
I2C_FUNC_SMBUS_BYTE = 0x00060000
I2C_FUNC_SMBUS_BYTE_DATA = 0x00180000
I2C_FUNC_SMBUS_WORD_DATA = 0x00600000
I2C_FUNC_SMBUS_PROC_CALL = 0x00800000
I2C_FUNC_SMBUS_BLOCK_DATA = 0x03000000
I2C_FUNC_SMBUS_I2C_BLOCK = 0x0C000000

FUNCS = (
    I2C_FUNC_I2C
    | I2C_FUNC_10BIT_ADDR
    | I2C_FUNC_SMBUS_QUICK
    | I2C_FUNC_SMBUS_BYTE
    | I2C_FUNC_SMBUS_BYTE_DATA
    | I2C_FUNC_SMBUS_WORD_DATA
    | I2C_FUNC_SMBUS_PROC_CALL
    | I2C_FUNC_SMBUS_BLOCK_DATA
    | I2C_FUNC_SMBUS_BLOCK_PROC_CALL
    | I2C_FUNC_SMBUS_I2C_BLOCK
)


@dataclass
class _Layout:
    """Userspace struct layouts (64-bit or 32-bit compat caller)."""

    ptr: str  # struct code for a pointer / unsigned long
    rdwr: struct.Struct  # struct i2c_rdwr_ioctl_data
    msg: struct.Struct  # struct i2c_msg
    smbus: struct.Struct  # struct i2c_smbus_ioctl_data


L64 = _Layout("Q", struct.Struct("<QI4x"), struct.Struct("<HHH2xQ"), struct.Struct("<BB2xIQ"))
L32 = _Layout("I", struct.Struct("<II"), struct.Struct("<HHH2xI"), struct.Struct("<BB2xII"))


@dataclass
class _Client:
    addr: int = 0
    tenbit: bool = False
    pec: bool = False


class I2CDevNode(CuseDevice):
    def __init__(self, bus: Bus):
        self.bus = bus
        self.clients: dict[int, _Client] = {}
        self._next_fh = 1

    # -- file ops --------------------------------------------------------
    def on_open(self, flags: int) -> int:
        fh = self._next_fh
        self._next_fh += 1
        self.clients[fh] = _Client()
        return fh

    def on_release(self, fh: int) -> None:
        self.clients.pop(fh, None)

    def _client(self, fh: int) -> _Client:
        return self.clients.setdefault(fh, _Client())

    def _flags(self, c: _Client) -> int:
        return B.I2C_M_TEN if c.tenbit else 0

    def on_read(self, fh: int, size: int, offset: int) -> bytes:
        c = self._client(fh)
        size = min(size, MAX_MSG_LEN)
        try:
            return self.bus.transfer([Msg(c.addr, B.I2C_M_RD | self._flags(c), b"", size)])[0]
        except I2CError as e:
            raise CuseError(e.errno) from None

    def on_write(self, fh: int, data: bytes, offset: int) -> int:
        c = self._client(fh)
        if len(data) > MAX_MSG_LEN:
            raise CuseError(errno.EINVAL)
        try:
            self.bus.transfer([Msg(c.addr, self._flags(c), bytes(data))])
        except I2CError as e:
            raise CuseError(e.errno) from None
        return len(data)

    # -- ioctl -----------------------------------------------------------
    def on_ioctl(self, req: IoctlRequest) -> tuple[int, bytes] | IoctlRetry:
        c = self._client(req.fh)
        lay = L32 if req.is_32bit else L64
        cmd = req.cmd
        if cmd in (I2C_SLAVE, I2C_SLAVE_FORCE):
            if req.arg > 0x3FF or (not c.tenbit and req.arg > 0x7F):
                raise CuseError(errno.EINVAL)
            c.addr = req.arg
            return 0, b""
        if cmd == I2C_TENBIT:
            c.tenbit = bool(req.arg)
            return 0, b""
        if cmd == I2C_PEC:
            c.pec = bool(req.arg)
            return 0, b""
        if cmd in (I2C_RETRIES, I2C_TIMEOUT):
            return 0, b""
        if cmd == I2C_FUNCS:
            size = struct.calcsize("<" + lay.ptr)
            if req.out_size < size:
                return IoctlRetry([], [(req.arg, size)])
            return 0, struct.pack("<" + lay.ptr, FUNCS)
        if cmd == I2C_RDWR:
            return self._rdwr(req, lay)
        if cmd == I2C_SMBUS:
            return self._smbus(req, c, lay)
        raise CuseError(errno.ENOTTY)

    def _rdwr(self, req: IoctlRequest, lay: _Layout) -> tuple[int, bytes] | IoctlRetry:
        hdr = (req.arg, lay.rdwr.size)
        if len(req.in_data) < lay.rdwr.size:
            return IoctlRetry([hdr], [])
        msgs_ptr, nmsgs = lay.rdwr.unpack_from(req.in_data)
        if nmsgs > I2C_RDWR_IOCTL_MAX_MSGS:
            raise CuseError(errno.EINVAL)
        if nmsgs == 0:
            return 0, b""
        table = (msgs_ptr, lay.msg.size * nmsgs)
        if len(req.in_data) < hdr[1] + table[1]:
            return IoctlRetry([hdr, table], [])

        raw = [lay.msg.unpack_from(req.in_data, hdr[1] + i * lay.msg.size) for i in range(nmsgs)]
        in_iovs, out_iovs = [hdr, table], []
        for addr, flags, length, buf in raw:
            if length > MAX_MSG_LEN:
                raise CuseError(errno.EINVAL)
            if length:
                (out_iovs if flags & B.I2C_M_RD else in_iovs).append((buf, length))
        want_in = sum(n for _, n in in_iovs)
        want_out = sum(n for _, n in out_iovs)
        if len(req.in_data) != want_in or req.out_size != want_out:
            return IoctlRetry(in_iovs, out_iovs)

        pos = hdr[1] + table[1]
        msgs: list[Msg] = []
        for addr, flags, length, _buf in raw:
            if flags & B.I2C_M_RD:
                if flags & B.I2C_M_RECV_LEN and length < 1:
                    raise CuseError(errno.EINVAL)
                msgs.append(Msg(addr, flags, b"", length))
            else:
                msgs.append(Msg(addr, flags, req.in_data[pos:pos + length]))
                pos += length
        try:
            results = iter(self.bus.transfer(msgs))
        except I2CError as e:
            raise CuseError(e.errno) from None
        out = bytearray()
        for m in msgs:
            if m.is_read:
                data = next(results)
                out += data[:m.length].ljust(m.length, b"\0")
        return nmsgs, bytes(out)

    def _smbus(self, req: IoctlRequest, c: _Client, lay: _Layout) -> tuple[int, bytes] | IoctlRetry:
        hdr = (req.arg, lay.smbus.size)
        if len(req.in_data) < lay.smbus.size:
            return IoctlRetry([hdr], [])
        rw, command, size, data_ptr = lay.smbus.unpack_from(req.in_data)
        if rw not in (B.I2C_SMBUS_READ, B.I2C_SMBUS_WRITE) or size > B.I2C_SMBUS_I2C_BLOCK_DATA:
            raise CuseError(errno.EINVAL)
        needs_data = not (
            size == B.I2C_SMBUS_QUICK or (size == B.I2C_SMBUS_BYTE and rw == B.I2C_SMBUS_WRITE)
        )
        data = bytes(B.SMBUS_DATA_SIZE)
        copy_back = False
        if needs_data:
            if not data_ptr:
                raise CuseError(errno.EINVAL)
            copy_back = rw == B.I2C_SMBUS_READ or size in (
                B.I2C_SMBUS_PROC_CALL,
                B.I2C_SMBUS_BLOCK_PROC_CALL,
            )
            dio = (data_ptr, B.SMBUS_DATA_SIZE)
            want_out = B.SMBUS_DATA_SIZE if copy_back else 0
            if len(req.in_data) != hdr[1] + dio[1] or req.out_size != want_out:
                return IoctlRetry([hdr, dio], [dio] if copy_back else [])
            data = req.in_data[hdr[1]:]
        try:
            result = self.bus.smbus(c.addr, rw, command, size, data)
        except I2CError as e:
            raise CuseError(e.errno) from None
        return 0, result if copy_back else b""
