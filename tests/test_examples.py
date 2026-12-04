"""Run the example thermostat (unmodified smbus2 code) against the emulated room."""

import ctypes
from pathlib import Path

from virtual_i2c import Bus, Msg
from virtual_i2c.config import load
from virtual_i2c.devices import load_module

EXAMPLES = Path(__file__).parent.parent / "examples"


class SMBusOverBus:
    """The subset of smbus2.SMBus the thermostat uses, routed to a Bus in-process."""

    def __init__(self, bus: Bus):
        self.bus = bus

    def write_byte(self, addr, value):
        self.bus.transfer([Msg.write(addr, [value])])

    def write_i2c_block_data(self, addr, reg, data):
        self.bus.transfer([Msg.write(addr, [reg, *data])])

    def i2c_rdwr(self, *msgs):
        ours = [Msg.read(m.addr, m.len) if m.flags & 1 else Msg.write(m.addr, bytes(m)) for m in msgs]
        results = iter(self.bus.transfer(ours))
        for m in msgs:
            if m.flags & 1:
                data = next(results)
                ctypes.memmove(m.buf, data, m.len)


def test_thermostat_controls_emulated_room():
    app, _ = load(EXAMPLES / "thermostat.toml")
    scenario = app.scripts[0]
    scenario.setup(app)
    try:
        thermostat = load_module(str(EXAMPLES / "thermostat.py"))
        smbus = SMBusOverBus(app.buses[1])
        ctl = thermostat.Thermostat(smbus, smbus, setpoint=20.0, hysteresis=0.5)
        room = scenario.room

        room.temp = 18.0
        t, _, heater = ctl.step()
        assert abs(t - 18.0) < 0.3 and heater and room.heater  # scenario saw the PCF8574 write

        room.temp = 20.25  # inside the hysteresis band: stays on
        assert ctl.step()[2] and room.heater

        room.temp = 21.0
        assert not ctl.step()[2] and not room.heater

        room.temp = 20.25  # inside the band from above: stays off
        assert not ctl.step()[2]
    finally:
        scenario.teardown(app)
