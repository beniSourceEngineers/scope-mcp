# scopemcp

One Python API, and one MCP server, for oscilloscopes from different vendors.
Today: **Tektronix** (4/5/6 Series MSO, 2 Series MSO, MSO/DPO 2000/3000/4000, MDO3000/4000, TDS3000/B/C e.g. TDS3044B; DPO/MSO5000 and DPO7000 are not supported yet) and
**Teledyne LeCroy** (MAUI scopes: WaveSurfer, HDO, WaveRunner, WavePro),
**Rigol** (DS2000/DS2000A e.g. DS2072A, DS1000Z/MSO1000Z e.g. DS1054Z, MSO5000/DS7000/MSO8000), plus a
**simulator** for trying things without hardware.

Connections: USB (USB-TMC), Ethernet (VXI-11, HiSLIP, raw socket). LeCroy over LAN: set the scope to
"LXI (VXI-11)" in Utilities > Remote; VICP (port 1861) is not supported yet. Rigol over LAN:
`TCPIP0::<ip>::inst0::INSTR` or the raw socket `<ip>:5555`. Tektronix TDS3000 over LAN:
`http://<ip>` (the scope's e*Scope web interface; works when the firmware has no VXI-11 server)
or `TCPIP0::<ip>::inst0::INSTR` where VXI-11 exists.

## Install from PyPI

Once released, the package is on PyPI as `oscilloscope-mcp` (import name and command: `scopemcp`):

```powershell
uv tool install oscilloscope-mcp      # just the `scopemcp` MCP server command
uv add oscilloscope-mcp               # as a dependency of your own uv project
```

`pip install oscilloscope-mcp` works too. Extras: `[pyvisa-py]`, `[usb]`, `[gui]`.
Maintainers: see [RELEASING.md](RELEASING.md).

## Quick start: from clone to a running scope

Everything runs through [uv](https://docs.astral.sh/uv/). uv downloads a matching Python
(3.10 or newer) if needed and puts all packages into a local `.venv` in this folder. Nothing
is installed into your system Python, and you never activate a venv by hand: prefix commands
with `uv run`.

### 1. Install uv (once per PC)

Windows (PowerShell):

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

Linux / macOS: `curl -LsSf https://astral.sh/uv/install.sh | sh`. Open a new terminal
afterwards and check with `uv --version`.

### 2. Clone and install

```powershell
git clone https://github.com/beniSourceEngineers/scope-mcp.git
cd scope-mcp
uv sync --extra gui --extra pyvisa-py
```

That one `uv sync` gives you everything: the library, the MCP server, the GUI examples
(DearPyGui + numpy), a pure-Python VISA backend for LAN/VXI-11 (no NI-VISA needed) and pytest.
Run it again after every `git pull`.

| Extra | Adds | Needed for |
|---|---|---|
| `gui` | DearPyGui, numpy | GUI examples, harmonics analysis |
| `pyvisa-py` | pure-Python VISA | `TCPIP0::...::INSTR` (VXI-11) and `::SOCKET` resources without a vendor VISA |
| `usb` | pyvisa-py + pyusb + libusb | USB-TMC without a vendor VISA (on Windows a vendor VISA is easier) |

### 3. Check the install, no scope needed

```powershell
uv run pytest                                                  # ~260 tests, a few seconds
uv run python examples/lecroy_hdo6034_gui.py sim://            # GUI against the built-in simulator
```

### 4. Connect your scope

Put the scope on the same network as the PC, then use one of these resource strings:

| Scope | Resource | Scope-side setting |
|---|---|---|
| Tektronix TDS3044B / TDS3000 | `http://<ip>` | Utility > System: I/O > Ethernet Network Settings ([details](#tektronix-tds3044b-tds3000--tds3000b--tds3000c)) |
| Tektronix 2/3/4/5/6 Series, MSO/DPO, MDO | `TCPIP0::<ip>::inst0::INSTR` or `<ip>:4000` | LAN enabled |
| Teledyne LeCroy (MAUI) | `TCPIP0::<ip>::inst0::INSTR` | Utilities > Remote > "LXI (VXI-11)" |
| Rigol | `<ip>:5555` or `TCPIP0::<ip>::inst0::INSTR` | LAN enabled |
| any, over USB | `USB0::...::INSTR` | list them with `uv run python -c "from scopemcp import list_resources; print(list_resources())"` |

Quick connection test (prints model, channel 1 and the error queue):

```powershell
uv run python -c "from scopemcp import connect; s=connect('http://192.168.177.123'); print(s.info()); print(s.get_channel(1)); print(s.get_errors())"
```

### 5. Start what you need

| What | Command |
|---|---|
| GUI, Tektronix TDS3044B | `uv run python examples/tektronix_tds3044b_gui.py http://192.168.177.123` |
| GUI, LeCroy HDO6034 | `uv run python examples/lecroy_hdo6034_gui.py "TCPIP0::<ip>::inst0::INSTR"` |
| Script example, Rigol DS2072 | `uv run python examples/rigol_ds2072.py <ip>:5555` |
| Your own script | `uv run python my_script.py` (see [Python API](#python-api)) |
| MCP server (for Claude) | `uv run scopemcp --connect "http://192.168.177.123"` (see [MCP server](#mcp-server)) |

Every example also takes `sim://` instead of a real scope. The GUIs connect at start when a
resource is given; otherwise type it into the field at the top and press Connect.

To use the scope from Claude Code, run this once in the repo folder, then ask Claude e.g.
"take a screenshot of the scope":

```powershell
claude mcp add scope -- uv run --directory "D:\git\scope-mcp" scopemcp --connect "http://192.168.177.123"
```

(Use your own clone path and scope address. For Claude Desktop see [MCP server](#mcp-server).)

### Updating and developing

```powershell
git pull
uv sync --extra gui --extra pyvisa-py      # picks up new or changed dependencies
uv run pytest
```

To add a dependency: `uv add <package>` (or `uv add --dev <package>`). It updates
`pyproject.toml` and `uv.lock`; commit both.

## Python API

Run your own scripts inside the project environment with `uv run python my_script.py`.
A complete Rigol example (setup, trigger, single shot, measurements, screenshot, CSV, setup file):
`uv run python examples/rigol_ds2072.py <ip>:5555` (or `sim://` without a scope).

GUI example for a LeCroy HDO6034 (DearPyGui): channel and trigger settings, run/stop/single,
"Get image" which pulls the screen as JPG (or PNG/BMP) and shows it in the window, with
optional auto-refresh and auto-save to `./out`, a Math tab (F1..F8: add / subtract / multiply /
divide channels, negate, abs, integral, derivative, average, rescale, FFT, ...) and a Harmonics
tab (FFT on the PC: THD, H1..Hn, spectrum, CSV; works on channels and math traces).
Run it with:
`uv run --extra gui python examples/lecroy_hdo6034_gui.py "TCPIP0::<ip>::inst0::INSTR"` (or `sim://`).
The same GUI for a Tektronix TDS3044B is described in
[Tektronix TDS3044B](#tektronix-tds3044b-tds3000--tds3000b--tds3000c).


```python
from scopemcp import connect
from scopemcp.models import *

with connect("TCPIP0::192.168.1.50::inst0::INSTR") as scope:   # or "USB0::...::INSTR", "sim://"
    print(scope.info())

    scope.set_channel_label(1, "VBUS")
    scope.configure_channel(1, ChannelConfig(enabled=True, scale=1.0, coupling=Coupling.DC,
                                             termination=Termination.MEG, probe_attenuation=10))
    scope.configure_timebase(TimebaseConfig(scale=1e-6, position=20))
    scope.configure_acquisition(AcquisitionConfig(mode=AcquisitionMode.AVERAGE, averages=16))
    scope.configure_trigger(TriggerConfig(type=TriggerType.EDGE, source=1, level=2.5,
                                          slope=TriggerSlope.RISING, mode=TriggerMode.NORMAL))
    # or on the mains: TriggerConfig(source=TriggerSource.LINE, slope=TriggerSlope.RISING)
    # (source also takes "ext"; Rigol DS2000 "ext5"; whatever the scope offers)

    if scope.single_and_wait(timeout=5):
        print(scope.measure(MeasurementType.RISE_TIME, 1))
        scope.save_screenshot("shots/vbus_rise.png")
        wf = scope.get_waveform(1)

    scope.save_setup_file("setups/vbus.set")      # store setup on the PC
    scope.load_setup_file("setups/vbus.set")      # restore it later (same scope model)
    scope.save_setup_slot(1); scope.recall_setup_slot(1)   # scope-internal memory
```

Math traces computed by the scope (LeCroy F1..F8, simulator F1..F4; other drivers raise
`UnsupportedFeature`):

```python
scope.configure_math(1, MathConfig(enabled=True, operation=MathOperation.SUBTRACT,
                                   source1="C1", source2="C2", label="C1-C2"))
print(scope.get_math(1).equation)            # e.g. "(C1-C2)"
wf = scope.get_math_waveform(1)              # or scope.get_trace_waveform("F1")
```

Operations: `add`, `subtract`, `multiply`, `divide` (two sources); `negate`, `abs`, `square`,
`sqrt`, `integral`, `derivative`, `average` (`averages=`), `reciprocal`, `rescale`
(`rescale_gain * x + rescale_offset`), `fft` (one source). Sources are trace names: `"C1"`..,
`"F1"`.. (other math traces), on LeCroy also `"M1"`.. (memories) and `"Z1"`.. (zooms).

Harmonics of a captured channel (FFT on the PC, needs numpy: `--extra gui`):
`from scopemcp.harmonics import analyze_harmonics; analyze_harmonics(scope.get_waveform(1), n_harmonics=20)`

Rules: all values in SI units (V, s, Hz). In every `*Config`, fields left at `None` are not
touched on the scope. Anything not covered yet: `scope.write(...)` / `scope.query(...)`.

## Tektronix TDS3044B (TDS3000 / TDS3000B / TDS3000C)

The TDS3000 series has its own driver (`drivers/tektronix_tds3000.py`), picked automatically
from `*IDN?`. It was tested on a TDS3044B with firmware v3.36 and the TDS3FFT and TDS3TRG
modules.

### Connect the scope

1. On the scope: **Utility > System: I/O > Ethernet Network Settings**. Set a fixed IP
   (e.g. `192.168.177.123`, mask `255.255.255.0`, DHCP off), or turn DHCP on and read
   the address it gets. Power-cycle the scope after changing these; the TDS3000 only applies
   network changes cleanly after a restart.
2. Check from the PC: open `http://<ip>` in a browser. The scope's e*Scope page
   ("TDS 3044B Home") must come up, with a live screen image.

The scope may not answer ping, so a failed ping on its own proves nothing. If the browser
doesn't load the page, run `arp -a` right after the attempt: a reachable TDS3000 shows a
Tektronix hardware address (`08-00-11-...`). If it isn't listed, the cable, switch or IP
settings are the problem, not this software.

### Which address to use

| Resource | Transport | When |
|---|---|---|
| `http://<ip>` | e*Scope web interface (`EScopeTransport`) | **TDS3044B v3.36 and any TDS3000 without a VXI-11 server.** No extra install. |
| `TCPIP0::<ip>::inst0::INSTR` | VXI-11 (`VisaTransport`) | Only if the firmware has a VXI-11 server. Needs `--extra pyvisa-py` or a vendor VISA. |
| `GPIB0::<n>::INSTR`, `ASRL...` | VISA | With a TDS3GM / TDS3GV communication module. |

A VISA connect that fails with `VI_ERROR_RSRC_NFOUND` while the e*Scope page works means
the scope has no VXI-11 server. Use `http://<ip>`.

How the e*Scope transport works, and its limits:

- Each command is one HTTP POST to the scope's Talk/Listen page (`Comm.html`). The reply is
  read back from the page. No session to open or close.
- **Commands are limited to 120 characters.** The transport refuses longer ones with a
  `TransportError`. On a TDS3044B a 166-character command crashed the scope's network
  stack, and only a power-cycle brought it back. Keep `scope.write(...)` and `raw_command`
  strings short; split long ones at `;:`. `set_setup` / `load_setup_file` already does this.
- Text only: waveforms are transferred as ASCII. A 10000-point record takes about 3 s;
  500 points is faster.
- Screenshots come from the live `Image.png`: PNG only, 640 x 480, about 2 s. BMP / JPG raise
  `UnsupportedFeature`.
- Every command is a separate request, so reading a full channel or trigger setup takes
  1 to 3 s. Fine for a GUI or a script, too slow for fast polling.

### Python

```python
from scopemcp import connect
from scopemcp.models import *

with connect("http://192.168.177.123") as scope:
    print(scope.info())          # TEKTRONIX TDS 3044B, fw CF:91.1CT FV:v3.36 TDS3FFT:v1.00 ...

    scope.configure_channel(1, ChannelConfig(enabled=True, scale=0.5, coupling=Coupling.DC,
                                             termination=Termination.MEG, probe_attenuation=10,
                                             bandwidth_limit=20e6))     # 0 = full, 20e6, 150e6
    scope.configure_timebase(TimebaseConfig(scale=1e-3, position=10))   # 1 ms/div, trigger at 10 %
    scope.configure_acquisition(AcquisitionConfig(record_length=10000)) # 500 or 10000 points
    scope.configure_trigger(TriggerConfig(type=TriggerType.EDGE, source=1, level=0.5,
                                          slope=TriggerSlope.RISING, mode=TriggerMode.NORMAL))

    if scope.single_and_wait(timeout=5):
        print(scope.measure(MeasurementType.FREQUENCY, 1))   # value None = no valid result
        wf = scope.get_waveform(1)                           # wf.x0, wf.dx, wf.y (volts)
        scope.save_screenshot("out/tds_shot.png")

    # the single MATH waveform is math slot 1 ("F1")
    scope.configure_math(1, MathConfig(enabled=True, operation=MathOperation.FFT, source1="C1"))
    spectrum = scope.get_math_waveform(1)                    # unit_x "Hz", unit_y "dB"

    setup = scope.get_setup(); scope.set_setup(setup)        # save / restore all settings
```

What the TDS3000 driver supports, and what is different from the other Tektronix scopes:

| Area | Supported | Not available |
|---|---|---|
| Channels | on/off, V/div, offset, position, coupling AC/DC/GND, 1 MΩ / 50 Ω, BW limit full / 150 MHz / 20 MHz, probe attenuation, invert | labels |
| Trigger | edge and pulse width (shorter / longer than), sources CH1..CH4 and Line, level, slope rising/falling, coupling DC / HF / LF / noise reject, auto / normal / single, holdoff | slope "either"; Ext / Ext10 (2-channel models only); AC trigger coupling (the scope stores it as LF reject) |
| Timebase / acquisition | time/div, trigger position %, delay, record length 500 / 10000, sample / peak detect / average | setting the sample rate directly, hi-res |
| Math | one trace (F1): C1..C4 or REF1..4 `+ - * /`; FFT (needs TDS3FFT or TDS3AAM); negate, square, 1/x, integral, derivative, rescale (need TDS3AAM) | label; more than one trace |
| Measurements | immediate measurements, 4 screen slots | statistics (mean / min / max / count) without the TDS3AAM module |
| Other | screenshots, waveforms, setups (`SET?`, slots 1..10), errors, run / stop / single / force | |

The installed modules are listed in `scope.info().firmware` (from `*IDN?`).

### GUI

`examples/tektronix_tds3044b_gui.py` is a DearPyGui front panel with the same layout as the
LeCroy example:

```bash
uv sync --extra gui                                                  # once
uv run python examples/tektronix_tds3044b_gui.py http://192.168.177.123
uv run python examples/tektronix_tds3044b_gui.py sim://             # try without a scope
```

- **Top bar**: resource field (defaults to `http://192.168.177.123`; Enter connects),
  Connect / Disconnect / Read all, and the scope's identity.
- **Channels** tab: CH1..CH4, each with On, Invert, V/div, offset, position, coupling +
  impedance, BW limit and probe factor. *Apply* writes the fields, *Read* loads them from the
  scope. Empty fields are left unchanged.
- **Trigger** tab: type (Edge / Width), source (CH1..CH4, Line), level, slope, coupling, mode
  (Auto / Normal / Single), holdoff, pulse condition and width; timebase (time/div, trigger
  position %) and record length; Run / Stop / Single / Force buttons.
- **Math** tab: the scope's MATH trace (F1). Pick the operation and sources, then *Apply*. The
  line below shows the expression as the scope reports it.
- **Harmonics** tab: reads a channel or F1 and runs an FFT on the PC: fundamental, THD,
  H1..Hn as V rms / % / dBc, bar chart, spectrum and CSV export to `./out`.
- **Right side**: *Get image* shows the scope screen (PNG). *Auto-refresh every* N s (5 s
  default, at least 2 s recommended over e*Scope), *Auto-save* and *Save* write PNGs to `./out`.
- Status bar at the bottom: every action with its duration, errors in red.

Number fields take SI suffixes: `500m`, `2u`, `10n`, `1k`, `1M`. All scope I/O runs in one
background thread, so the window stays responsive during a transfer.

### MCP

Pre-connect the scope when the server starts:

```bash
uv run scopemcp --connect "http://192.168.177.123"
```

```json
{
  "mcpServers": {
    "tds3044b": {
      "command": "uv",
      "args": ["run", "--directory", "D:\\git\\scope-mcp", "scopemcp",
               "--connect", "http://192.168.177.123"]
    }
  }
}
```

Or connect from the chat: "connect to the scope at http://192.168.177.123" calls
`connect_scope(resource="http://192.168.177.123")`. Every tool works as listed below. For
`raw_command`, the 120-character limit applies. `screenshot` returns PNG.

### Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `VI_ERROR_RSRC_NFOUND` with a `TCPIP0::...` resource | No VXI-11 server on this firmware: use `http://<ip>`. |
| `e*Scope request ... failed` / timeout | Scope not reachable: check `http://<ip>` in a browser and `arp -a` (see above). |
| Web page stopped answering after a long command | The scope's network stack crashed: power-cycle the scope. |
| Measurement `value` is `None` | The scope has no valid result (sent as 9.9E37), e.g. the signal doesn't cross the mid level. |
| `UnsupportedFeature: ... needs the TDS3AAM module` | That math operation or statistic needs an application module that isn't installed. |
| `F1 (MATH) is off` | Turn the math trace on (`enabled=True` / *On* in the GUI) before reading it. |

## MCP server

```bash
uv run scopemcp                            # stdio
uv run scopemcp --connect "sim://"         # pre-connect the simulator
uv run scopemcp --connect "192.168.1.70:5555"   # pre-connect e.g. a Rigol over LAN
```

Claude Desktop / Claude Code config (use the absolute path of this folder):

```json
{
  "mcpServers": {
    "scope": {
      "command": "uv",
      "args": ["run", "--directory", "D:\\git\\scope-mcp", "scopemcp"]
    }
  }
}
```

For Claude Code you can instead run, from this folder:
`claude mcp add scope -- uv run --directory "D:\git\scope-mcp" scopemcp`

Tools: `list_instruments`, `connect_scope`, `disconnect_scope`, `scope_info`, `get_state`,
`reset_scope`, `autoset`, `configure_channel`, `rename_channel`, `get_channel`,
`configure_trigger`, `get_trigger`, `configure_timebase`, `configure_acquisition`,
`acquisition_control` (run/stop/single/force), `measure`, `measure_many`,
`add_screen_measurement`, `get_screen_measurements`, `clear_screen_measurements`,
`screenshot` (returns the image, optional save to file), `get_waveform` (optional CSV),
`configure_math`, `get_math`, `get_math_waveform` (math traces F1..Fn),
`save_setup` / `restore_setup` (file or slot), `raw_command`, `get_errors`.
Several scopes can be open at once via the `name` argument.

## Adding a vendor

Subclass `scopemcp.base.Scope`, implement the abstract methods, and register it:

```python
from scopemcp import register_driver
register_driver(lambda idn: idn.startswith("ACME"), lambda: MyAcmeScope)
```

## Layout

```
src/scopemcp/
  models.py        vendor-neutral configs, enums, results
  base.py          the API (abstract Scope class)
  transport.py     VISA, raw socket, Tektronix e*Scope (HTTP)
  factory.py       connect() + *IDN? auto-detect
  drivers/         tektronix.py, tektronix_tds3000.py, lecroy.py, rigol.py, simulated.py
  mcp_server.py    MCP tools
tests/             driver tests with a scripted fake transport, MCP tests on the simulator
```

## Status

The drivers are unit-tested against scripted replies (260 tests). The **TDS3000 driver is
verified on a real TDS3044B** (firmware v3.36): channels, edge and pulse-width trigger,
timebase, record length, math (CH1-CH2, FFT), measurements, waveforms, screenshots and setup
save/restore. On that scope `CH<x>:PRObe` turned out to be the attenuation, not the gain
the programmer manual (071-0381-03) describes. The other drivers are **not yet tested on real
instruments**. Tektronix command names were cross-checked against Tektronix's `tm_devices`
command tables. LeCroy command names come partly from the MAUI automation manual and partly
from memory; check these first on a real scope (use the XStream Browser on the scope):

- `app.Measure.Px.ParamEngine` names (`Freq` vs `Frequency`, `PkPk`, `Duty`, `DeltaTimeAtLevel`, ...)
- `app.Measure.Px.mean/min/max/sdev/num.Result.Value` statistics
- `app.Acquisition.Trigger.Width.Condition / UpperValue / LowerValue`
- `PANEL_SETUP?` and `SCREEN_DUMP` reply framing
- sign of `VerOffset` (API `offset` = voltage at screen centre on both vendors)

Rigol commands come from the DS2000E programming guide, the `ds1054z` package, sigrok and
memory; check on a real scope:

- `:CHANnel<n>:OFFSet` sign (driver sends `-offset`) and `:TIMebase:MAIN:OFFSet` -> position/delay
- duty cycle / overshoot returned as ratio (driver multiplies by 100)
- DS2000 `:MEASure:<item>:SAVerage?`-style statistics; DS1000Z/MSO5000 `:MEASure:STATistic:ITEM?`
- MSO5000 family: `:CHANnel<n>:LABel:CONTent`, `:DISPlay:DATA? PNG`, `:ACQuire:MDEPth 10M`,
  `RRDelay`/`RRPHase`, setup slots via `:SAVE:SETup`/`:LOAD:SETup C:/...`
- `:SYSTem:SETup <block>` restore (binary write) and RAW waveform chunking on DS2000

Quick hardware check: `uv run python -c "from scopemcp import connect; s=connect('<resource>'); print(s.info()); print(s.get_channel(1)); print(s.get_errors())"`
