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

## Setup (uv)

The project is managed with [uv](https://docs.astral.sh/uv/). uv picks the Python version
from `.python-version` and installs everything into a local `.venv`; nothing goes into your
system Python.

```bash
uv sync                          # create .venv with all dependencies from uv.lock (incl. pytest)
uv sync --extra pyvisa-py        # + pure-Python VISA backend, if no NI-VISA / Keysight IO / TekVISA is installed
uv sync --extra usb              # + USB-TMC via pyvisa-py (needs libusb; on Windows a vendor VISA is easier)
uv sync --extra gui              # + DearPyGui, for examples/lecroy_hdo6034_gui.py
uv run pytest                    # run the tests
```

After changing dependencies: `uv add <package>` (or `uv add --dev <package>`), which updates
`pyproject.toml` and `uv.lock`. Commit both.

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
  transport.py     VISA + raw socket
  factory.py       connect() + *IDN? auto-detect
  drivers/         tektronix.py, tektronix_tds3000.py, lecroy.py, rigol.py, simulated.py
  mcp_server.py    MCP tools
tests/             driver tests with a scripted fake transport, MCP tests on the simulator
```

## Status

The drivers are unit-tested against scripted replies (157 tests), **not yet against real
instruments**. Tektronix command names were cross-checked against Tektronix's `tm_devices`
command tables; the TDS3000 commands come from its programmer manual (071-0381-03). LeCroy command names come partly from the MAUI automation manual and partly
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
