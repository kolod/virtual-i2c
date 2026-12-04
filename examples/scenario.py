"""Scenario script: real-time sensor values from Python callbacks.

    sudo .venv/bin/virtual-i2c run examples/demo.toml --script examples/scenario.py

Closed-loop thermostat model for software-in-the-loop testing:

* The SHT3x temperature is a callback, evaluated on *every* measurement the
  software under test triggers. It follows a simple thermal model.
* PCF8574 pin P0 drives a "heater" (active low). When the software under test
  writes the expander, a transaction listener switches the heater, and the
  temperature starts rising or falling.
* A background timeline injects events: an open window (fast cooling) after
  30 s, and a humidity spike after 45 s.
"""

from __future__ import annotations

import math
import random
import threading
import time

from virtual_i2c import Transaction, VirtualI2C


class Room:
    def __init__(self) -> None:
        self.temp = 19.0
        self.outside = 8.0
        self.heater = False
        self.window_open = False
        self.humidity = 45.0
        self._last = time.monotonic()
        self.lock = threading.Lock()

    def step(self) -> float:
        """Advance the thermal model to 'now' and return the room temperature."""
        with self.lock:
            now = time.monotonic()
            dt, self._last = now - self._last, now
            leak = 0.02 * (8 if self.window_open else 1)
            self.temp += dt * ((0.15 if self.heater else 0.0) - leak * (self.temp - self.outside) / 10)
            return self.temp


room = Room()
_stop = threading.Event()


# -- value callbacks (called by the emulator on each measurement) -------------
def sht_temperature(device) -> float:
    return round(room.step() + random.gauss(0, 0.05), 2)


def sht_humidity() -> float:
    return room.humidity + 2 * math.sin(time.monotonic() / 20)


# -- reacting to what the software under test does ----------------------------
def on_expander_write(txn: Transaction) -> None:
    if txn.writes:
        heater = not (txn.written[-1] & 0x01)  # P0 low = heater on
        if heater != room.heater:
            room.step()
            room.heater = heater
            print(f"[scenario] heater {'ON' if heater else 'OFF'} at {room.temp:.2f} °C", flush=True)


def on_sht_command(txn: Transaction) -> None:
    if txn.written[:2] == b"\x30\xa2":
        print("[scenario] software soft-reset the SHT3x", flush=True)


# -- scripted timeline ----------------------------------------------------------
def timeline() -> None:
    if _stop.wait(30):
        return
    room.window_open = True
    print("[scenario] window opened", flush=True)
    if _stop.wait(15):
        return
    room.humidity = 80.0
    print("[scenario] humidity spike", flush=True)
    if _stop.wait(15):
        return
    room.window_open, room.humidity = False, 45.0
    print("[scenario] window closed", flush=True)


# -- entry points called by virtual-i2c ------------------------------------------
def setup(app: VirtualI2C) -> None:
    _stop.clear()
    sht = app.find("SHT3x")
    sht.temperature = sht_temperature   # any callable works
    sht.humidity = sht_humidity
    sht.on_transaction(on_sht_command)

    app.find("PCF8574").on_transaction(on_expander_write)

    threading.Thread(target=timeline, name="scenario", daemon=True).start()
    print(f"[scenario] running: SHT3x on i2c-{sht.bus.number} 0x{sht.address:02x}", flush=True)


def teardown(app: VirtualI2C) -> None:
    _stop.set()
