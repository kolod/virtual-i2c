"""Value sources for emulated sensor readings.

A value spec is a number (constant), a Python callable, or a mapping with
``type``::

    25.0
    lambda: read_my_model()                       # callable (Python API)
    {type = "callback", function = "scenario.py:temperature", offset = 2}
    {type = "sequence", values = [20, 25, 30], interval = 5}
    {type = "sine",   min = 20, max = 30, period = 60}
    {type = "ramp",   min = 0,  max = 100, period = 10}
    {type = "noise",  center = 50, amplitude = 2}
    {type = "walk",   start = 20, step = 0.1, min = 15, max = 30}
    {type = "square", min = 0, max = 1, period = 2}

The device evaluates its value source every time the emulated chip samples,
for example on every SHT3x measurement command. A callback can therefore
return a new value for every read.
"""

from __future__ import annotations

import inspect
import json
import math
import random
import time
from collections.abc import Callable
from typing import Any


class Signal:
    kind = "signal"

    def value(self, device: Any = None) -> Any:
        raise NotImplementedError

    def spec(self) -> Any:
        return {"type": self.kind, **{k: v for k, v in vars(self).items() if not k.startswith("_")}}


class Constant(Signal):
    kind = "constant"

    def __init__(self, value: Any):
        self.value_ = value

    def value(self, device: Any = None) -> Any:
        return self.value_

    def spec(self) -> Any:
        return self.value_


class Callback(Signal):
    """Calls a Python function to get the value.

    The function may take the device as its first positional argument
    (optional) and any extra keyword arguments given in the spec::

        def temperature(device, offset=0.0):
            return 20.0 + offset + device.bus.number

    Elapsed time since the callback was installed is available as
    ``Callback.elapsed`` (and ``device`` gives access to all device state).
    """

    kind = "callback"

    def __init__(self, function: Callable[..., Any], **kwargs: Any):
        if not callable(function):
            raise TypeError(f"callback function must be callable, got {function!r}")
        self.function = function
        self.kwargs = kwargs
        self._t0 = time.monotonic()
        self._wants_device = _takes_positional(function)

    @property
    def elapsed(self) -> float:
        return time.monotonic() - self._t0

    def value(self, device: Any = None) -> Any:
        if self._wants_device:
            return self.function(device, **self.kwargs)
        return self.function(**self.kwargs)

    def spec(self) -> Any:
        name = getattr(self.function, "__qualname__", repr(self.function))
        mod = getattr(self.function, "__module__", "")
        out: dict[str, Any] = {"type": "callback", "function": f"{mod}:{name}" if mod else name}
        if self.kwargs:
            out["kwargs"] = self.kwargs
        return out


def _takes_positional(fn: Callable[..., Any]) -> bool:
    try:
        params = inspect.signature(fn).parameters.values()
    except (TypeError, ValueError):
        return False
    kinds = (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.VAR_POSITIONAL)
    return any(p.kind in kinds for p in params)


class Sequence(Signal):
    """Steps through ``values``: every ``interval`` seconds, or on every read
    when ``interval`` is 0. With ``repeat = false`` it stays on the last value."""

    kind = "sequence"

    def __init__(self, values: list[Any], interval: float = 0.0, repeat: bool = True):
        if not values:
            raise ValueError("sequence needs at least one value")
        self.values, self.interval, self.repeat = list(values), interval, repeat
        self._t0 = time.monotonic()
        self._reads = 0

    def value(self, device: Any = None) -> Any:
        if self.interval > 0:
            i = int((time.monotonic() - self._t0) / self.interval)
        else:
            i, self._reads = self._reads, self._reads + 1
        n = len(self.values)
        return self.values[i % n if self.repeat else min(i, n - 1)]


class _Periodic(Signal):
    def __init__(self, min: float = 0.0, max: float = 1.0, period: float = 10.0, phase: float = 0.0):
        if period <= 0:
            raise ValueError("period must be > 0")
        self.min, self.max, self.period, self.phase = min, max, period, phase
        self._t0 = time.monotonic()

    def _frac(self) -> float:
        return ((time.monotonic() - self._t0) / self.period + self.phase) % 1.0


class Sine(_Periodic):
    kind = "sine"

    def value(self, device: Any = None) -> float:
        s = (1 - math.cos(2 * math.pi * self._frac())) / 2  # starts at min
        return self.min + (self.max - self.min) * s


class Ramp(_Periodic):
    kind = "ramp"

    def value(self, device: Any = None) -> float:
        return self.min + (self.max - self.min) * self._frac()


class Square(_Periodic):
    kind = "square"

    def value(self, device: Any = None) -> float:
        return self.min if self._frac() < 0.5 else self.max


class Noise(Signal):
    kind = "noise"

    def __init__(self, center: float = 0.0, amplitude: float = 1.0):
        self.center, self.amplitude = center, amplitude

    def value(self, device: Any = None) -> float:
        return self.center + random.uniform(-self.amplitude, self.amplitude)


class Walk(Signal):
    """Random walk, one step per read, bounded to [min, max]."""

    kind = "walk"

    def __init__(self, start: float = 0.0, step: float = 1.0, min: float = -math.inf, max: float = math.inf):
        self.start, self.step, self.min, self.max = start, step, min, max
        self._v = start

    def value(self, device: Any = None) -> float:
        self._v = min(self.max, max(self.min, self._v + random.uniform(-self.step, self.step)))
        return self._v


KINDS: dict[str, type[Signal]] = {
    c.kind: c for c in (Constant, Callback, Sequence, Sine, Ramp, Square, Noise, Walk)
}

#: Resolves ``"module:function"`` / ``"file.py:function"`` strings for callbacks;
#: replaced by the config loader so relative paths work.
function_loader: Callable[[str], Callable[..., Any]] | None = None


def make_signal(spec: Any) -> Signal:
    if isinstance(spec, Signal):
        return spec
    if callable(spec):
        return Callback(spec)
    if isinstance(spec, bool):
        return Constant(float(spec))
    if isinstance(spec, (int, float)):
        return Constant(spec)
    if isinstance(spec, str):
        s = spec.strip()
        try:
            return make_signal(float(s))
        except ValueError:
            return make_signal(json.loads(s))
    if isinstance(spec, dict):
        args = dict(spec)
        kind = args.pop("type", None)
        if kind not in KINDS:
            raise ValueError(f"unknown signal type {kind!r}; expected one of {sorted(KINDS)}")
        if kind == "constant":
            return Constant(float(args["value"]))
        if kind == "callback":
            fn = args.pop("function", None)
            if isinstance(fn, str):
                fn = _load_function(fn)
            kwargs = args.pop("kwargs", {})
            return Callback(fn, **kwargs, **args)
        return KINDS[kind](**args)
    raise ValueError(f"invalid value spec: {spec!r}")


def _load_function(ref: str) -> Callable[..., Any]:
    if function_loader is not None:
        return function_loader(ref)
    from .devices import load_object

    return load_object(ref)
