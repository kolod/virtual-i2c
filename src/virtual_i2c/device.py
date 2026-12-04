"""Base classes for emulated I2C slaves.

Bus-level protocol a device sees for every transaction::

    i2c_start(read)        # START / repeated START addressed to this device
    i2c_write(data)        # bytes written by the master   (write phase)
    data = i2c_read(n)     # bytes the master clocks out   (read phase)
    i2c_stop()             # STOP (once per transaction)

Raise :class:`~virtual_i2c.bus.AddressNack` from ``i2c_start`` to NACK the
address, or :class:`~virtual_i2c.bus.DataNack` from ``i2c_write``.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from .signals import Constant, Signal, make_signal

if TYPE_CHECKING:
    from .bus import Bus, Transaction


class Param:
    """Runtime-adjustable device attribute (settable from config and CLI).

    ``signal=True`` (default): the value may be a number, a signal spec
    (sine, noise, ...) or a callable, and reading the attribute returns the
    current value. A callable receives the device if it takes a positional
    argument; returning ``None`` keeps the previous value.
    ``signal=False``: a plain value, converted with ``type``.
    """

    def __init__(self, default: Any, doc: str = "", signal: bool = True, type: Any = None):
        self.default = default
        self.doc = doc
        self.signal = signal
        self.type = type

    def __set_name__(self, owner: type, name: str) -> None:
        self.name = name

    def __get__(self, obj: Any, owner: type | None = None) -> Any:
        if obj is None:
            return self
        raw = obj.__dict__.get("_params", {}).get(self.name, self.default)
        if not self.signal:
            return raw
        last = obj.__dict__.setdefault("_last", {})
        value = (raw if isinstance(raw, Signal) else make_signal(raw)).value(obj)
        if value is None:
            value = last.get(self.name, self.default)
        last[self.name] = value
        return value

    def __set__(self, obj: Any, value: Any) -> None:
        if self.signal:
            value = make_signal(value)
        elif self.type is not None and not isinstance(value, self.type):
            if self.type is int and isinstance(value, str):
                value = int(value, 0)
            elif self.type is bool and isinstance(value, str):
                value = value.strip().lower() in ("1", "true", "yes", "on")
            else:
                value = self.type(value)
        obj.__dict__.setdefault("_params", {})[self.name] = value

    def spec(self, obj: Any) -> Any:
        raw = obj.__dict__.get("_params", {}).get(self.name, self.default)
        return raw.spec() if isinstance(raw, Signal) else raw

    def is_dynamic(self, obj: Any) -> bool:
        raw = obj.__dict__.get("_params", {}).get(self.name, self.default)
        return self.signal and isinstance(raw, Signal) and not isinstance(raw, Constant)

    def last(self, obj: Any) -> Any:
        """Last value the device sampled (without evaluating the source again)."""
        return obj.__dict__.get("_last", {}).get(self.name)


class I2CDevice:
    """Base class: override the ``i2c_*`` hooks."""

    #: Short description shown by ``virtual-i2c types``.
    description = ""
    #: Default 7-bit address, used when the config omits ``address``.
    default_address: int | None = None

    def __init__(self, **options: Any):
        self.bus: Bus | None = None
        self.address: int | None = None
        self.name: str = options.pop("name", None) or type(self).__name__
        self.enabled = bool(options.pop("enabled", True))
        self.listeners: list[Callable[[Transaction], Any]] = []
        params = self.params()
        for key, value in options.items():
            if key not in params:
                raise TypeError(
                    f"{type(self).__name__}: unknown option {key!r} (valid: {', '.join(params) or 'none'})"
                )
            setattr(self, key, value)

    # -- bus protocol ----------------------------------------------------
    def i2c_start(self, read: bool) -> None:
        pass

    def i2c_write(self, data: bytes) -> None:
        pass

    def i2c_read(self, n: int) -> bytes:
        return b"\xff" * n

    def i2c_stop(self) -> None:
        pass

    # -- lifecycle -------------------------------------------------------
    def attach(self, bus: Bus, address: int) -> None:
        self.bus, self.address = bus, address

    def detach(self) -> None:
        self.bus = None

    def close(self) -> None:
        """Called on shutdown (persist state, etc.)."""

    # -- events ------------------------------------------------------------
    def on_transaction(self, fn: Callable[[Transaction], Any]) -> Callable[[Transaction], Any]:
        """Call ``fn(transaction)`` after every transaction addressed to this
        device. Returns ``fn``, so it also works as a decorator."""
        self.listeners.append(fn)
        return fn

    def remove_listener(self, fn: Callable[[Transaction], Any]) -> None:
        self.listeners.remove(fn)

    # -- introspection / control ------------------------------------------
    @classmethod
    def params(cls) -> dict[str, Param]:
        out: dict[str, Param] = {}
        for klass in reversed(cls.__mro__):
            for k, v in vars(klass).items():
                if isinstance(v, Param):
                    out[k] = v
        return out

    def get_params(self) -> dict[str, Any]:
        """Every parameter's value. For dynamic sources (callbacks, sequences,
        signals) this is the last sampled value plus the spec: listing does not
        call your callback or advance a sequence."""
        out: dict[str, Any] = {}
        for name, p in self.params().items():
            if p.is_dynamic(self):
                out[name] = {"value": p.last(self), "spec": p.spec(self)}
            else:
                out[name] = getattr(self, name)
        return out

    def status(self) -> dict[str, Any]:
        """Extra state shown by ``virtual-i2c get``; override to add more."""
        return {}

    def render(self, style: str = "") -> str | None:
        """Human-readable picture of the device (displays). ``None`` if n/a."""
        return None

    def snapshot(self, scale: int = 4) -> bytes | None:
        """PNG image of the device (displays). ``None`` if n/a."""
        return None


class RegisterDevice(I2CDevice):
    """Classic register-file slave.

    A write sets the register pointer (``address_bytes`` big-endian bytes) and
    any further bytes are written to consecutive registers. A read returns
    consecutive registers starting at the pointer. Override
    :meth:`read_register` / :meth:`write_register` for side effects.
    """

    register_count = 256
    address_bytes = 1
    auto_increment = True
    #: Registers ignored on write (read-only).
    read_only: frozenset[int] = frozenset()

    def __init__(self, **options: Any):
        super().__init__(**options)
        self.regs = bytearray(self.register_count)
        self.pointer = 0
        self._ptr_pending = 0
        self._ptr_acc = 0

    def i2c_start(self, read: bool) -> None:
        if not read:
            self._ptr_pending = self.address_bytes
            self._ptr_acc = 0

    def i2c_write(self, data: bytes) -> None:
        for b in data:
            if self._ptr_pending:
                self._ptr_acc = (self._ptr_acc << 8) | b
                self._ptr_pending -= 1
                if not self._ptr_pending:
                    self.pointer = self._ptr_acc % self.register_count
                    self.on_pointer(self.pointer)
            else:
                if self.pointer not in self.read_only:
                    self.write_register(self.pointer, b)
                self._advance()

    def i2c_read(self, n: int) -> bytes:
        out = bytearray()
        for _ in range(n):
            out.append(self.read_register(self.pointer) & 0xFF)
            self._advance()
        return bytes(out)

    def _advance(self) -> None:
        if self.auto_increment:
            self.pointer = (self.pointer + 1) % self.register_count

    def on_pointer(self, reg: int) -> None:
        """Hook: register pointer was set."""

    def read_register(self, reg: int) -> int:
        return self.regs[reg]

    def write_register(self, reg: int, value: int) -> None:
        self.regs[reg] = value

    def status(self) -> dict[str, Any]:
        return {"pointer": self.pointer}
