"""Minimal pure-Python CUSE (character device in userspace) server.

Speaks the FUSE wire protocol over ``/dev/cuse`` directly, without libfuse.
Only the operations needed for an ``i2c-dev`` look-alike are implemented:
open, release, read, write, ioctl (unrestricted, with retry), flush.
"""

from __future__ import annotations

import errno
import logging
import os
import select
import struct
from dataclasses import dataclass

log = logging.getLogger(__name__)

FUSE_KERNEL_VERSION = 7
FUSE_KERNEL_MINOR = 31

# opcodes
FUSE_OPEN = 14
FUSE_READ = 15
FUSE_WRITE = 16
FUSE_RELEASE = 18
FUSE_FSYNC = 20
FUSE_FLUSH = 25
FUSE_INIT = 26
FUSE_INTERRUPT = 36
FUSE_DESTROY = 38
FUSE_IOCTL = 39
FUSE_POLL = 40
CUSE_INIT = 4096

CUSE_UNRESTRICTED_IOCTL = 1 << 0
FOPEN_DIRECT_IO = 1 << 0
FOPEN_NONSEEKABLE = 1 << 2

FUSE_IOCTL_COMPAT = 1 << 0
FUSE_IOCTL_UNRESTRICTED = 1 << 1
FUSE_IOCTL_RETRY = 1 << 2
FUSE_IOCTL_32BIT = 1 << 3

IN_HEADER = struct.Struct("<IIQQIIIHH")  # 40 bytes
OUT_HEADER = struct.Struct("<IiQ")  # 16 bytes
CUSE_INIT_IN = struct.Struct("<IIII")
CUSE_INIT_OUT = struct.Struct("<IIIIIIII40x")  # + spare[10]
OPEN_IN = struct.Struct("<II")
OPEN_OUT = struct.Struct("<QII")
READ_IN = struct.Struct("<QQIIQII")  # 40 bytes
WRITE_IN = struct.Struct("<QQIIQII")  # 40 bytes
WRITE_OUT = struct.Struct("<II")
RELEASE_IN = struct.Struct("<QIIQ")
IOCTL_IN = struct.Struct("<QIIQII")  # 32 bytes
IOCTL_OUT = struct.Struct("<iIII")
IOCTL_IOVEC = struct.Struct("<QQ")

MAX_IO = 8192
READ_BUFFER = 256 * 1024


class CuseError(Exception):
    def __init__(self, err: int):
        super().__init__(os.strerror(err))
        self.errno = err


@dataclass
class IoctlRetry:
    """Ask the kernel to re-issue an ioctl with the given user memory mapped.

    ``in_iovs``: (address, length) regions to copy *from* the caller.
    ``out_iovs``: (address, length) regions the reply data is copied *to*.
    """

    in_iovs: list[tuple[int, int]]
    out_iovs: list[tuple[int, int]]


@dataclass
class IoctlRequest:
    fh: int
    cmd: int
    arg: int
    flags: int
    in_data: bytes
    out_size: int

    @property
    def is_32bit(self) -> bool:
        return bool(self.flags & FUSE_IOCTL_32BIT)


class CuseDevice:
    """Override the ``on_*`` methods; raise :class:`CuseError` for failures."""

    def on_open(self, flags: int) -> int:
        """Return a file handle number."""
        return 0

    def on_release(self, fh: int) -> None:
        pass

    def on_read(self, fh: int, size: int, offset: int) -> bytes:
        raise CuseError(errno.ENOSYS)

    def on_write(self, fh: int, data: bytes, offset: int) -> int:
        raise CuseError(errno.ENOSYS)

    def on_ioctl(self, req: IoctlRequest) -> tuple[int, bytes] | IoctlRetry:
        raise CuseError(errno.ENOTTY)


class CuseServer:
    def __init__(self, devname: str, device: CuseDevice, cuse_path: str = "/dev/cuse"):
        self.devname = devname
        self.device = device
        self.cuse_path = cuse_path
        self.fd = -1
        self.ready = False
        self._wake_r, self._wake_w = os.pipe()
        self._stopping = False

    # -- lifecycle ---------------------------------------------------------
    def open(self) -> None:
        self.fd = os.open(self.cuse_path, os.O_RDWR | os.O_CLOEXEC)
        os.set_blocking(self.fd, False)

    def stop(self) -> None:
        self._stopping = True
        try:
            os.write(self._wake_w, b"x")
        except OSError:
            pass

    def close(self) -> None:
        for fd in (self.fd, self._wake_r, self._wake_w):
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
        self.fd = -1

    def serve_forever(self) -> None:
        if self.fd < 0:
            self.open()
        try:
            while not self._stopping:
                r, _, _ = select.select([self.fd, self._wake_r], [], [])
                if self._wake_r in r:
                    break
                try:
                    buf = os.read(self.fd, READ_BUFFER)
                except BlockingIOError:
                    continue
                except InterruptedError:
                    continue
                except OSError as e:
                    if e.errno == errno.ENOENT:  # request aborted by kernel
                        continue
                    if e.errno == errno.ENODEV:
                        log.error("%s: CUSE channel closed by kernel", self.devname)
                        break
                    raise
                if buf:
                    self._dispatch(buf)
        finally:
            self.close()

    # -- protocol ----------------------------------------------------------
    def _reply(self, unique: int, payload: bytes = b"", error: int = 0) -> None:
        if error:
            payload = b""
        out = OUT_HEADER.pack(OUT_HEADER.size + len(payload), -error, unique) + payload
        try:
            os.write(self.fd, out)
        except OSError as e:
            # ENOENT: request was interrupted meanwhile; nothing to do.
            if e.errno != errno.ENOENT:
                log.warning("%s: reply failed: %s", self.devname, e)

    def _dispatch(self, buf: bytes) -> None:
        length, opcode, unique, _nodeid, _uid, _gid, _pid, _ext, _ = IN_HEADER.unpack_from(buf)
        body = buf[IN_HEADER.size:length]
        try:
            if opcode == CUSE_INIT:
                self._init(unique, body)
            elif opcode == FUSE_OPEN:
                flags, _ = OPEN_IN.unpack_from(body)
                fh = self.device.on_open(flags)
                self._reply(unique, OPEN_OUT.pack(fh, FOPEN_DIRECT_IO | FOPEN_NONSEEKABLE, 0))
            elif opcode == FUSE_RELEASE:
                fh = RELEASE_IN.unpack_from(body)[0]
                self.device.on_release(fh)
                self._reply(unique)
            elif opcode == FUSE_READ:
                fh, offset, size, *_ = READ_IN.unpack_from(body)
                self._reply(unique, self.device.on_read(fh, size, offset))
            elif opcode == FUSE_WRITE:
                fh, offset, size, *_ = WRITE_IN.unpack_from(body)
                data = body[WRITE_IN.size:WRITE_IN.size + size]
                n = self.device.on_write(fh, data, offset)
                self._reply(unique, WRITE_OUT.pack(n, 0))
            elif opcode == FUSE_IOCTL:
                self._ioctl(unique, body)
            elif opcode == FUSE_INTERRUPT:
                pass  # no reply allowed; our requests never block
            elif opcode == FUSE_FLUSH:
                self._reply(unique)
            elif opcode == FUSE_DESTROY:
                self._reply(unique)
                self._stopping = True
            else:
                self._reply(unique, error=errno.ENOSYS)
        except CuseError as e:
            self._reply(unique, error=e.errno)
        except Exception:
            log.exception("%s: error handling opcode %d", self.devname, opcode)
            self._reply(unique, error=errno.EIO)

    def _init(self, unique: int, body: bytes) -> None:
        major, minor, _unused, _flags = CUSE_INIT_IN.unpack_from(body)
        if major != FUSE_KERNEL_VERSION:
            raise CuseError(errno.EPROTO)
        out = CUSE_INIT_OUT.pack(
            FUSE_KERNEL_VERSION,
            min(minor, FUSE_KERNEL_MINOR),
            0,
            CUSE_UNRESTRICTED_IOCTL,
            MAX_IO,  # max_read
            MAX_IO,  # max_write
            0,  # dev_major: dynamic
            0,  # dev_minor
        )
        info = f"DEVNAME={self.devname}\0".encode()
        self._reply(unique, out + info)
        self.ready = True
        log.debug("%s: CUSE init done (kernel protocol 7.%d)", self.devname, minor)

    def _ioctl(self, unique: int, body: bytes) -> None:
        fh, flags, cmd, arg, in_size, out_size = IOCTL_IN.unpack_from(body)
        req = IoctlRequest(
            fh=fh,
            cmd=cmd,
            arg=arg,
            flags=flags,
            in_data=bytes(body[IOCTL_IN.size:IOCTL_IN.size + in_size]),
            out_size=out_size,
        )
        res = self.device.on_ioctl(req)
        if isinstance(res, IoctlRetry):
            if not flags & FUSE_IOCTL_UNRESTRICTED:
                raise CuseError(errno.EIO)
            iovs = b"".join(IOCTL_IOVEC.pack(a, n) for a, n in res.in_iovs + res.out_iovs)
            payload = IOCTL_OUT.pack(0, FUSE_IOCTL_RETRY, len(res.in_iovs), len(res.out_iovs))
            self._reply(unique, payload + iovs)
            return
        result, out = res
        self._reply(unique, IOCTL_OUT.pack(result, 0, 0, 0) + out[:out_size])
