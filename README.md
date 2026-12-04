# virtual-i2c

Virtual I2C buses for Linux whose slaves are **Python emulators**: sensors,
displays, EEPROMs, GPIO expanders and your own custom devices.

Each virtual bus is a real `/dev/i2c-N` character device, served from
userspace through the kernel's **CUSE** interface. Unmodified clients work
against it: `smbus2`, `periphery`, i2c-tools (`i2cdetect -y 30`,
`i2cget`, `i2ctransfer`), and C code using `ioctl(I2C_RDWR / I2C_SMBUS)`.

```
your app ──ioctl/read/write──▶ /dev/i2c-30 ──CUSE──▶ virtual-i2c (Python)
                                                     ├─ 0x48 LM75
                                                     ├─ 0x3c SSD1306  ──▶ terminal / PNG
                                                     └─ 0x30 MyDevice (your code)
```

## Requirements

* Linux with `CONFIG_CUSE` (`/dev/cuse`; `sudo modprobe cuse` if missing)
* Python ≥ 3.13 and [uv](https://docs.astral.sh/uv/). There are no runtime dependencies.
* root to open `/dev/cuse` (or see [Running without sudo](#running-without-sudo))

## Quick start

```bash
uv sync                                          # creates .venv
sudo .venv/bin/virtual-i2c run examples/demo.toml   # creates /dev/i2c-30, /dev/i2c-31

# in another terminal, as your normal user:
uv run python examples/client_demo.py
.venv/bin/virtual-i2c list -v
.venv/bin/virtual-i2c show 30 0x3c               # draw the OLED in the terminal
.venv/bin/virtual-i2c show 30 0x27               # the 16x2 LCD
.venv/bin/virtual-i2c set 30 0x48 temperature 31.5
.venv/bin/virtual-i2c snapshot 30 0x3c oled.png
```

Run the server with `.venv/bin/virtual-i2c`, not with `sudo uv run`, so that
root does not take ownership of `.venv` or the uv cache. The server makes the
sudo caller the owner of the `/dev/i2c-N` nodes and of the control socket
(mode `0660`, group `i2c`). Your normal user can therefore use them directly.

Add `-v` to `run` to log every transfer:

```
DEBUG virtual_i2c.bus: i2c-30: 0x76 W [f7] | 0x76 R [65 5a c0 7e 9b 00 6e 3c]
```

## Configuration (TOML)

```toml
socket = "/run/virtual-i2c.sock"   # control socket (default)
mode   = "0660"                     # /dev node permissions
group  = "i2c"

[[bus]]
number = 30                          # -> /dev/i2c-30 (must not exist yet)

[[bus.device]]
type = "lm75"
address = 0x48                       # optional when the type has a default
name = "room"                        # optional label
temperature = { type = "sine", min = 20, max = 30, period = 60 }
```

Any other key is passed to the device as an option. Run `virtual-i2c types -v`
to list every option.

### Values that change over time

You can give any sensor quantity as a number, a signal or a Python callback:

| spec | meaning |
|---|---|
| `22.5` | constant |
| `{type="callback", function="model.py:temp", ...kwargs}` | your Python function, called on every sample ([details](#real-time-values-with-callbacks)) |
| `{type="sequence", values=[20, 25, 30], interval=0, repeat=true}` | next value on every read (`interval=0`) or every `interval` seconds |
| `{type="sine", min, max, period, phase}` | smooth oscillation |
| `{type="ramp", min, max, period}` | sawtooth |
| `{type="square", min, max, period}` | toggling |
| `{type="noise", center, amplitude}` | uniform noise |
| `{type="walk", start, step, min, max}` | random walk (one step per read) |

The same specs work at runtime:
`virtual-i2c set 30 0x76 pressure '{"type":"noise","center":990,"amplitude":1}'`

## Real-time values with callbacks

For testing software, a sensor value can come from a **Python callback**. The
emulator calls it every time the emulated chip samples: each SHT3x
measurement command, each BME280 forced conversion, each LM75 or MPU-6050 read,
and so on. Every read can therefore return a different, test-controlled value.

```python
def temperature(device):             # the device argument is optional
    return model.room_temp()         # return None to keep the previous value

sht = app.find("SHT3x")              # or app.device(1, 0x44)
sht.temperature = temperature        # any callable: function, lambda, bound method
sht.humidity = lambda: 40 + random.random()
```

The same from config, with the path relative to the config file and extra
keys passed as keyword arguments:

```toml
temperature = { type = "callback", function = "model.py:temperature", offset = 1.5 }
```

**React to what the software under test does.** Transaction listeners see
every write and read:

```python
@sht.on_transaction                  # per device; app.bus(1).on_transaction for a whole bus
def seen(txn):                       # Transaction: bus, address, device, ops, error
    if txn.written[:2] == b"\x30\xa2":
        print("software soft-reset the sensor")
```

**Scenario scripts** put this together. A script defines `setup(app)` (and
optionally `teardown(app)`). It is loaded with `--script` or with
`scripts = ["scenario.py"]` in the config:

```bash
sudo .venv/bin/virtual-i2c run examples/demo.toml --script examples/scenario.py
```

`examples/scenario.py` is a closed-loop thermostat model. The SHT3x
temperature comes from a thermal model, a PCF8574 output pin is the heater,
and a timeline opens a window after 30 s. `examples/thermostat.py` is the
matching "software under test": plain smbus2 code with no emulator-specific
parts. Run both together:

```bash
sudo .venv/bin/virtual-i2c run examples/thermostat.toml   # SHT3x + PCF8574 on /dev/i2c-1, loads scenario.py
uv run python examples/thermostat.py                       # reads the sensor, switches the heater
```

```
   0.0s   18.97 °C   46.2 %RH  heater ON
  12.0s   20.50 °C   45.1 %RH  heater off  <- switched
  28.6s   19.97 °C   43.6 %RH  heater ON   <- switched   (window opened at 30 s: cooling faster)
```

`tests/test_examples.py` runs the same `Thermostat` class in-process against
the emulated bus, with no root or `/dev` node, and asserts the control
behaviour by setting the room temperature directly.

Callbacks run inside the bus thread while the bus is locked. Keep them fast,
and use a lock if other threads change the state they read. An exception in a
callback is logged, and the client gets `EIO`, so test failures stay visible.

**From a separate test process (no root).** `virtual_i2c.client.Client`
changes values and watches traffic through the control socket while your
software runs:

```python
from virtual_i2c.client import Client

emu = Client()
emu.set(1, 0x44, "temperature", 35.0)                         # takes effect on the next read
emu.set(1, 0x44, "temperature", {"type": "sequence", "values": [20, 30, 40]})
emu.set(1, 0x44, "enabled", False)                            # sensor "unplugged": NACKs
emu.value(1, 0x44, "temperature")                             # last value the software read
for txn in emu.monitor(bus=1, address=0x44):                  # live traffic
    print(txn["ops"])
```

`set` replaces the current value source, including a callback. Code that runs
inside the server (a script, or your own process using `VirtualI2C`) can set
callables; over the socket you can set numbers and JSON specs.

## Built-in devices

| type | default addr | emulation |
|---|---|---|
| `lm75` | 0x48 | pointer register, temp/config/Thyst/Tos, 9- or 11-bit |
| `bme280` / `bmp280` | 0x76 | full register map with calibration data. Raw ADC values come from inverting the Bosch compensation formulas, so real drivers read back exactly the configured values. Sleep, forced and normal modes, soft reset |
| `sht3x` / `sht31` | 0x44 | 16-bit commands with CRC-8: single shot, periodic + fetch, status, heater, serial, soft reset. NACKs a read when no data is ready |
| `bh1750` | 0x23 | opcodes, H/H2/L modes, MTreg |
| `mpu6050` | 0x68 | WHO_AM_I, sleep/reset, accel/gyro full-scale ranges, temperature |
| `ssd1306` / `sh1106` | 0x3c | control-byte protocol, command arguments split across transactions (Adafruit style), horizontal/vertical/page addressing, remap, invert, on/off, 128x64 or 128x32 |
| `hd44780` / `lcd1602` / `lcd2004` | 0x27 | HD44780 character LCD on a PCF8574 backpack, emulated nibble by nibble: 8→4-bit init, DDRAM/CGRAM, display shift, entry modes, busy-flag reads. Any size up to 80 characters, A00/A02 charmaps, configurable wiring ([details](#hd44780-lcd)) |
| `eeprom` / `24cxx` | 0x50 | 1- or 2-byte addressing, page-write wrap, write-protect, optional backing `file` |
| `pcf8574` | 0x20 | quasi-bidirectional port. The external pin levels come from `inputs` |
| `registers` | — | generic register-map slave defined only in config |

### HD44780 LCD

```toml
[[bus.device]]
type = "hd44780"
address = 0x27
cols = 20                     # 1-40
rows = 4                      # 1-4, cols * rows <= 80
row_offsets = [0x00, 0x40, 0x14, 0x54]  # optional; default [0x00, 0x40, cols, 0x40+cols]
charmap = "A02"               # A00 = Japanese ROM (default, most modules), A02 = European, ASCII
charmap_overrides = { 0x7E = "≈" }      # replace single glyphs
custom_chars = { 0 = "♥", 1 = "☺" }     # text shown for CGRAM chars 0-7 (default ▒)
pins = { rs = 0, rw = 1, e = 2, bl = 3, d4 = 4, d5 = 5, d6 = 6, d7 = 7 }  # PCF8574 bits
backlight_active_low = false
```

The charmap only controls how DDRAM codes are shown in `show`, `get` and
`lines()`. Your program still writes the raw bytes a real display expects:
`0xDF` is `°` in A00, and `0xB0` is `°` in A02. `virtual-i2c show 30 0x27 --style cgram`
draws the 8 custom characters as 5x8 pixel art. `virtual-i2c types -v` lists
every option.

### A custom slave without code

```toml
[[bus.device]]
type = "registers"
address = 0x20
size = 256
address_bytes = 1            # 2 for 16-bit register addresses
auto_increment = true
registers = { 0x00 = 0xA5, 0x10 = [1, 2, 3, 4] }
read_only = [0x00]
```

## Writing a device in Python

Load your own class with `type = "file.py:Class"` (path relative to the config
file) or with `type = "package.module:Class"`.

**Register-file devices** subclass `RegisterDevice` and override hooks:

```python
from virtual_i2c import RegisterDevice, Param

class Thermo(RegisterDevice):
    description = "my thermometer"
    default_address = 0x40
    temperature = Param(21.0, "degrees C")        # settable from config / CLI, accepts signals
    read_only = frozenset({0x00, 0x01, 0x02})

    def __init__(self, **options):
        super().__init__(**options)
        self.regs[0x00] = 0x5A                     # WHO_AM_I

    def read_register(self, reg):
        if reg == 0x01:                            # latch the 16-bit value on its first byte
            raw = int(self.temperature * 100)
            self.regs[0x01:0x03] = raw.to_bytes(2, "big", signed=True)
        return self.regs[reg]

    def write_register(self, reg, value):
        self.regs[reg] = value                     # add side effects here
```

**Arbitrary protocols** subclass `I2CDevice` and implement the bus events:

```python
from virtual_i2c import I2CDevice, AddressNack

class Proto(I2CDevice):
    def i2c_start(self, read: bool): ...    # START / repeated START to this address
    def i2c_write(self, data: bytes): ...   # bytes from the master
    def i2c_read(self, n: int) -> bytes: ...# bytes to the master (short reads are padded with 0xFF)
    def i2c_stop(self): ...                 # STOP
    # raise AddressNack() in i2c_start to NACK (for example, "not ready")
    # optional: status() -> dict, render(style) -> str, snapshot(scale) -> PNG bytes
```

See `examples/custom_device.py`.

### Without a config file

```python
from virtual_i2c import VirtualI2C
from virtual_i2c.devices import LM75, SSD1306

app = VirtualI2C()
app.add(30, 0x48, LM75(temperature=22))
oled = app.add(30, 0x3c, SSD1306(height=32))
app.serve_forever(control_socket="/run/virtual-i2c.sock")
```

`VirtualI2C` is also a context manager that serves in the background, which
suits pytest fixtures (the test process needs root, or the udev rule below):

```python
app = VirtualI2C()
sht = app.add(1, 0x44, SHT3x(temperature=lambda: model.temp))
with app:                   # /dev/i2c-1 exists inside the block
    run_software_under_test()
```

For tests that need no kernel, call `Bus` directly:
`bus.transfer([Msg.write(0x48, [0]), Msg.read(0x48, 2)])` or `bus.smbus(...)`.

## CLI

```
virtual-i2c run CONFIG [-v] [--no-socket] [--script FILE.py ...]   serve buses (root)
virtual-i2c types [-v]                     built-in types and their options
virtual-i2c list [-v]                      devices on the running server
virtual-i2c get BUS ADDR [PARAM]           parameters + internal state
virtual-i2c set BUS ADDR PARAM VALUE       change a parameter (or "enabled false" to unplug a device)
virtual-i2c show BUS ADDR [--style braille] [--watch 0.5]
virtual-i2c snapshot BUS ADDR out.png [--scale 4]
virtual-i2c monitor [BUS [ADDR]]           print bus traffic live
```

The control socket speaks newline-delimited JSON, so other tools can drive it
directly: `{"cmd":"set","bus":30,"address":72,"param":"temperature","value":30}`.

## Running without sudo

Let one group open `/dev/cuse` and the created nodes, with
`/etc/udev/rules.d/99-virtual-i2c.rules`:

```
KERNEL=="cuse", MODE="0660", GROUP="i2c"
SUBSYSTEM=="cuse", KERNEL=="i2c-*", MODE="0660", GROUP="i2c"
```

Then run `sudo usermod -aG i2c $USER`, `sudo udevadm control --reload`, log in
again, and set `socket` to a path you can write, or use the default under
`$XDG_RUNTIME_DIR`.

## Limitations

* Only userspace clients can use the bus. Kernel drivers cannot bind to it,
  and `i2cdetect -l` does not list it because it is not registered in
  `/sys/class/i2c-dev`. `i2cdetect -y 30` works.
* There is no electrical or timing model: no clock stretching, arbitration or
  bus speed. Transfers complete instantly.
* SMBus PEC is accepted but not checked or generated.
* Choose bus numbers that are not used by real adapters. `run` refuses an
  existing `/dev/i2c-N`.

## Development

```bash
uv run pytest
```
