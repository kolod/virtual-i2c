"""Real-time values: callbacks, sequences, transaction listeners, scripts, client."""

import itertools
import threading
import time

import pytest

from virtual_i2c import Bus, I2CError, Msg, Sequence, VirtualI2C
from virtual_i2c.client import Client
from virtual_i2c.config import build
from virtual_i2c.devices import SHT3x


def sht_measure(bus, addr=0x44):
    bus.transfer([Msg.write(addr, [0x24, 0x00])])
    d = bus.transfer([Msg.read(addr, 6)])[0]
    t = -45 + 175 * ((d[0] << 8) | d[1]) / 65535
    h = 100 * ((d[3] << 8) | d[4]) / 65535
    return round(t, 1), round(h, 1)


def make_sht(**opts):
    bus = Bus(1)
    return bus, bus.add(0x44, SHT3x(**opts))


def test_callable_gives_new_value_every_measurement():
    temps = itertools.count(20.0, 0.5)
    bus, sht = make_sht()
    sht.temperature = lambda: next(temps)
    assert [sht_measure(bus)[0] for _ in range(4)] == [20.0, 20.5, 21.0, 21.5]


def test_callback_receives_device_and_none_keeps_value():
    calls = []

    def temp(device):
        calls.append(device)
        return None if len(calls) > 1 else 30.0

    bus, sht = make_sht(temperature=temp)
    assert sht_measure(bus)[0] == 30.0
    assert sht_measure(bus)[0] == 30.0  # None -> previous value
    assert calls == [sht, sht]


def test_callback_in_constructor_and_state_driven():
    state = {"t": 10.0}
    bus, sht = make_sht(temperature=lambda: state["t"], humidity=55)
    assert sht_measure(bus) == (10.0, 55.0)
    state["t"] = -5.0  # e.g. changed by another thread / test step
    assert sht_measure(bus) == (-5.0, 55.0)


def test_listing_does_not_call_callbacks():
    n = []
    bus, sht = make_sht(temperature=lambda: n.append(1) or 25.0)
    sht.get_params()
    assert n == []
    sht_measure(bus)
    assert n == [1]
    assert sht.get_params()["temperature"]["value"] == 25.0


def test_sequence_per_read_and_interval():
    bus, sht = make_sht(temperature={"type": "sequence", "values": [1, 2, 3], "repeat": False})
    assert [sht_measure(bus)[0] for _ in range(5)] == [1, 2, 3, 3, 3]
    seq = Sequence([5, 6], interval=0.05)
    sht.temperature = seq
    assert sht_measure(bus)[0] == 5
    time.sleep(0.06)
    assert sht_measure(bus)[0] == 6


def test_callback_error_becomes_bus_error():
    bus, sht = make_sht(temperature=lambda: 1 / 0)
    with pytest.raises(I2CError):
        bus.transfer([Msg.write(0x44, [0x24, 0x00])])


def test_callback_from_config_file_relative(tmp_path):
    (tmp_path / "model.py").write_text("def temp(device, offset=0):\n    return 20 + offset\n")
    app = build({"bus": [{"number": 1, "device": [
        {"type": "sht3x", "temperature": {"type": "callback", "function": "model.py:temp", "offset": 3}},
    ]}]}, tmp_path)
    assert sht_measure(app.buses[1])[0] == 23.0


def test_transaction_listeners():
    bus, sht = make_sht()
    dev_events, bus_events = [], []
    sht.on_transaction(dev_events.append)
    bus.on_transaction(bus_events.append)
    sht_measure(bus)
    with pytest.raises(I2CError):
        bus.transfer([Msg.read(0x10, 1)])
    assert [e.written for e in dev_events] == [b"\x24\x00", b""]
    assert len(dev_events[1].read) == 6
    assert bus_events[-1].address == 0x10 and bus_events[-1].error == "AddressNack"
    assert "i2c-1 0x44 W [24 00]" in str(dev_events[0])


def test_script_setup_and_teardown(tmp_path):
    (tmp_path / "scn.py").write_text(
        "log = []\n"
        "def setup(app):\n"
        "    app.find('SHT3x').temperature = lambda: 42\n"
        "    log.append('setup')\n"
        "def teardown(app):\n"
        "    log.append('teardown')\n"
    )
    app = build({"scripts": ["scn.py"], "bus": [{"number": 1, "device": [{"type": "sht3x"}]}]}, tmp_path)
    mod = app.scripts[0]
    sock = str(tmp_path / "ctl.sock")
    for m in app.scripts:  # what start() does before creating the /dev nodes
        m.setup(app)
        app._started_scripts.append(m)
    app.start_control(sock)
    try:
        assert sht_measure(app.buses[1])[0] == 42.0
    finally:
        app.stop()
    assert mod.log == ["setup", "teardown"]


def test_example_scenario_closed_loop():
    from pathlib import Path

    examples = Path(__file__).parent.parent / "examples"
    app = build({"scripts": ["scenario.py"], "bus": [{"number": 1, "device": [
        {"type": "sht3x"}, {"type": "pcf8574"},
    ]}]}, examples)
    scn = app.scripts[0]
    scn.setup(app)
    try:
        bus = app.buses[1]
        t0 = sht_measure(bus)[0]
        bus.transfer([Msg.write(0x20, [0xFE])])  # P0 low: heater on
        assert scn.room.heater
        scn.room._last -= 60  # pretend a minute passed
        assert sht_measure(bus)[0] > t0 + 5
    finally:
        scn.teardown(app)


def test_client_set_get_monitor(tmp_path):
    app = VirtualI2C()
    app.add(1, 0x44, SHT3x(temperature=20))
    sock = str(tmp_path / "ctl.sock")
    app.start_control(sock)
    try:
        emu = Client(sock)
        emu.set(1, 0x44, "temperature", {"type": "sequence", "values": [30, 31]})
        bus = app.buses[1]
        events = []

        def watch():
            for ev in emu.monitor(bus=1, address=0x44):
                events.append(ev)
                if len(events) == 2:
                    return

        t = threading.Thread(target=watch, daemon=True)
        t.start()
        time.sleep(0.2)
        assert [sht_measure(bus)[0] for _ in range(2)] == [30.0, 31.0]
        assert emu.value(1, 0x44, "temperature") == 31
        t.join(3)
        assert events[0]["ops"][0] == ["W", "2400"]
        emu.set(1, 0x44, "enabled", False)
        with pytest.raises(I2CError):
            sht_measure(bus)
    finally:
        app.stop()
