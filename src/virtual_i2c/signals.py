"""Time-varying value sources for emulated sensor readings.

A value spec is either a number (constant) or a mapping with ``type``::

    25.0
    {type = "sine",   min = 20, max = 30, period = 60}
    {type = "ramp",   min = 0,  max = 100, period = 10}
    {type = "noise",  center = 50, amplitude = 2}
    {type = "walk",   start = 20, step = 0.1, min = 15, max = 30}
    {type = "square", min = 0, max = 1, period = 2}
"""

from __future__ import annotations

import json
import math
import random
import time
from typing import Any


class Signal:
    kind = "signal"

    def value(self) -> float:
        raise NotImplementedError

    def spec(self) -> Any:
        return {"type": self.kind, **{k: v for k, v in vars(self).items() if not k.startswith("_")}}


class Constant(Signal):
    kind = "constant"

    def __init__(self, value: float):
        self.value_ = value

    def value(self) -> float:
        return self.value_

    def spec(self) -> Any:
        return self.value_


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

    def value(self) -> float:
        s = (1 - math.cos(2 * math.pi * self._frac())) / 2  # starts at min
        return self.min + (self.max - self.min) * s


class Ramp(_Periodic):
    kind = "ramp"

    def value(self) -> float:
        return self.min + (self.max - self.min) * self._frac()


class Square(_Periodic):
    kind = "square"

    def value(self) -> float:
        return self.min if self._frac() < 0.5 else self.max


class Noise(Signal):
    kind = "noise"

    def __init__(self, center: float = 0.0, amplitude: float = 1.0):
        self.center, self.amplitude = center, amplitude

    def value(self) -> float:
        return self.center + random.uniform(-self.amplitude, self.amplitude)


class Walk(Signal):
    """Random walk, one step per read, bounded to [min, max]."""

    kind = "walk"

    def __init__(self, start: float = 0.0, step: float = 1.0, min: float = -math.inf, max: float = math.inf):
        self.start, self.step, self.min, self.max = start, step, min, max
        self._v = start

    def value(self) -> float:
        self._v = min(self.max, max(self.min, self._v + random.uniform(-self.step, self.step)))
        return self._v


KINDS: dict[str, type[Signal]] = {c.kind: c for c in (Constant, Sine, Ramp, Square, Noise, Walk)}


def make_signal(spec: Any) -> Signal:
    if isinstance(spec, Signal):
        return spec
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
        return KINDS[kind](**args)
    raise ValueError(f"invalid value spec: {spec!r}")
