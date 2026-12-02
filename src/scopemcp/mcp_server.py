"""MCP server exposing the unified scope API as tools.

Run:  ``scopemcp``  (stdio)  or  ``python -m scopemcp.mcp_server``

Several scopes can be open at once; each gets a name (default ``"scope"``).
Pass ``--connect RESOURCE`` to open one at start-up, e.g.
``scopemcp --connect "TCPIP0::192.168.1.50::inst0::INSTR"``.
"""

from __future__ import annotations

import argparse
import csv
import threading
from pathlib import Path
from typing import Literal, Optional

import functools

try:  # mcp >= 2
    from mcp.server.mcpserver import Image, MCPServer as _Server
    from mcp.server.mcpserver.exceptions import ToolError
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP as _Server, Image  # type: ignore
    from mcp.server.fastmcp.exceptions import ToolError  # type: ignore

from . import connect as _connect, list_resources
from .base import Scope, ScopeError
from .models import (
    AcquisitionConfig,
    ChannelConfig,
    ImageFormat,
    MathConfig,
    MeasurementResult,
    MeasurementType,
    ScopeInfo,
    TimebaseConfig,
    TriggerConfig,
    Waveform,
)

mcp = _Server(
    "scopemcp",
    instructions=(
        "Control oscilloscopes (Tektronix, Teledyne LeCroy, simulator) through one API. "
        "Call connect_scope first (use 'sim://' to try without hardware). All values are SI units: "
        "volts, seconds, hertz. In configure_* tools, omitted fields stay unchanged. "
        "Channels are numbered from 1."
    ),
)

def _tool(fn):
    """Register ``fn`` as an MCP tool. Instrument / IO errors are re-raised as ToolError
    so their message reaches the client (the SDK hides the text of other exceptions)."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except ToolError:
            raise
        except (ScopeError, OSError, ValueError, KeyError, TimeoutError) as exc:
            raise ToolError(f"{type(exc).__name__}: {exc}") from exc
        except Exception as exc:  # pyvisa errors etc.
            if type(exc).__module__.startswith("pyvisa"):
                raise ToolError(f"VISA error: {exc}") from exc
            raise

    return mcp.tool()(wrapper)


_scopes: dict[str, Scope] = {}
_lock = threading.RLock()


def _get(name: str) -> Scope:
    try:
        return _scopes[name]
    except KeyError:
        open_ = ", ".join(_scopes) or "none"
        raise ScopeError(f"no scope named '{name}' is connected (open: {open_}); call connect_scope") from None


# ------------------------------------------------------------------ connection


@_tool
def list_instruments() -> list[str]:
    """List VISA resources (USB / LAN instruments) visible on this PC."""
    return list_resources()


@_tool
def connect_scope(
    resource: str, name: str = "scope", driver: Optional[Literal["tektronix", "lecroy", "rigol"]] = None
) -> ScopeInfo:
    """Connect to a scope and auto-detect its driver.

    resource: VISA string (USB0::...::INSTR, TCPIP0::<ip>::inst0::INSTR, TCPIP0::<ip>::hislip0::INSTR),
    '<ip>:<port>' for a raw socket, or 'sim://' for the simulator.
    name: handle used by the other tools (lets you control several scopes at once).
    """
    with _lock:
        if name in _scopes:
            _scopes.pop(name).close()
        _scopes[name] = _connect(resource, driver=driver)
        return _scopes[name].info()


@_tool
def disconnect_scope(name: str = "scope") -> str:
    """Close the connection to a scope."""
    with _lock:
        _get(name).close()
        del _scopes[name]
    return f"disconnected {name}"


@_tool
def scope_info(name: str = "scope") -> ScopeInfo:
    """Vendor, model, serial, firmware, driver and channel count of a connected scope."""
    with _lock:
        return _get(name).info()


@_tool
def reset_scope(name: str = "scope") -> str:
    """Restore factory default setup. Overwrites the current setup on the scope."""
    with _lock:
        s = _get(name)
        s.reset()
        s.wait_complete()
    return "reset done"


@_tool
def autoset(name: str = "scope") -> str:
    """Run the scope's autoset."""
    with _lock:
        s = _get(name)
        s.autoset()
        s.wait_complete(30)
    return "autoset done"


@_tool
def get_state(name: str = "scope") -> dict:
    """Snapshot of the complete setup: every channel, trigger, timebase and acquisition."""
    with _lock:
        s = _get(name)
        return {
            "info": s.info().model_dump(mode="json"),
            "channels": {
                n: s.get_channel(n).model_dump(mode="json") for n in range(1, s.num_channels + 1)
            },
            "trigger": s.get_trigger().model_dump(mode="json"),
            "timebase": s.get_timebase().model_dump(mode="json"),
            "acquisition": s.get_acquisition().model_dump(mode="json"),
            "run_state": s.get_run_state().value,
        }


# ------------------------------------------------------------------ channels


@_tool
def configure_channel(channel: int, config: ChannelConfig, name: str = "scope") -> ChannelConfig:
    """Set up an analog channel (on/off, label, V/div, offset, coupling, 50 Ohm/1 MOhm,
    bandwidth limit, probe attenuation, invert). Returns the channel setup read back."""
    with _lock:
        s = _get(name)
        s.configure_channel(channel, config)
        return s.get_channel(channel)


@_tool
def rename_channel(channel: int, label: str, name: str = "scope") -> ChannelConfig:
    """Set the on-screen label of a channel, e.g. 'VBUS' or 'SW node'."""
    with _lock:
        s = _get(name)
        s.set_channel_label(channel, label)
        return s.get_channel(channel)


@_tool
def get_channel(channel: int, name: str = "scope") -> ChannelConfig:
    """Read back the setup of one analog channel."""
    with _lock:
        return _get(name).get_channel(channel)


# ------------------------------------------------------------------ trigger / horizontal / acquisition


@_tool
def configure_trigger(config: TriggerConfig, name: str = "scope") -> TriggerConfig:
    """Set up the trigger (edge or pulse width; source = channel number or 'line' (AC mains),
    'ext', 'ext5', 'ext10' where the scope has them; level in V, slope, coupling,
    mode auto/normal/single, holdoff). Returns the trigger setup read back."""
    with _lock:
        s = _get(name)
        s.configure_trigger(config)
        return s.get_trigger()


@_tool
def get_trigger(name: str = "scope") -> TriggerConfig:
    """Read back the trigger setup."""
    with _lock:
        return _get(name).get_trigger()


@_tool
def configure_timebase(config: TimebaseConfig, name: str = "scope") -> TimebaseConfig:
    """Set horizontal scale (s/div), trigger position (% of screen) and delay (s)."""
    with _lock:
        s = _get(name)
        s.configure_timebase(config)
        return s.get_timebase()


@_tool
def configure_acquisition(config: AcquisitionConfig, name: str = "scope") -> AcquisitionConfig:
    """Set acquisition mode (sample, peak_detect, high_res, average), number of averages,
    record length and sample rate."""
    with _lock:
        s = _get(name)
        s.configure_acquisition(config)
        return s.get_acquisition()


@_tool
def acquisition_control(
    action: Literal["run", "stop", "single", "force_trigger"],
    wait_timeout: float = 0.0,
    name: str = "scope",
) -> dict:
    """Run / stop / arm single / force a trigger. With action='single' and wait_timeout > 0
    the tool waits up to wait_timeout seconds for the trigger and reports whether it came."""
    with _lock:
        s = _get(name)
        triggered = None
        if action == "run":
            s.run()
        elif action == "stop":
            s.stop()
        elif action == "force_trigger":
            s.force_trigger()
        else:
            s.single()
            if wait_timeout > 0:
                triggered = s.wait_for_trigger(wait_timeout)
        return {"run_state": s.get_run_state().value, "triggered": triggered}


# ------------------------------------------------------------------ measurements


@_tool
def measure(
    type: MeasurementType, source: int, source2: Optional[int] = None, name: str = "scope"
) -> MeasurementResult:
    """Measure one value on the last acquisition (frequency, pk_pk, rms, rise_time, ...).
    delay and phase need source2. value is null if the scope could not measure it."""
    with _lock:
        return _get(name).measure(type, source, source2)


@_tool
def measure_many(
    types: list[MeasurementType], sources: list[int], name: str = "scope"
) -> list[MeasurementResult]:
    """Measure every type on every source channel (single-source measurements only)."""
    with _lock:
        s = _get(name)
        return [s.measure(t, ch) for ch in sources for t in types]


@_tool
def add_screen_measurement(
    type: MeasurementType, source: int, source2: Optional[int] = None, name: str = "scope"
) -> int:
    """Add a measurement to the scope's on-screen table (with statistics). Returns its slot."""
    with _lock:
        return _get(name).add_measurement(type, source, source2)


@_tool
def get_screen_measurements(name: str = "scope") -> list[MeasurementResult]:
    """Read all on-screen measurements including mean/min/max/std-dev statistics."""
    with _lock:
        return _get(name).get_measurements()


@_tool
def clear_screen_measurements(name: str = "scope") -> str:
    """Remove all measurements from the on-screen table."""
    with _lock:
        _get(name).clear_measurements()
    return "cleared"


# ------------------------------------------------------------------ screenshots & data


@_tool
def screenshot(save_path: Optional[str] = None, name: str = "scope") -> Image:
    """Capture the scope screen as PNG. If save_path is given the image is also written
    to that file on this PC."""
    with _lock:
        data = _get(name).screenshot(ImageFormat.PNG)
    if save_path:
        p = Path(save_path).expanduser()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    return Image(data=data, format="png")


@_tool
def get_waveform(
    channel: int, max_points: int = 1000, save_csv: Optional[str] = None, name: str = "scope"
) -> dict:
    """Read waveform samples of a channel (volts vs. seconds).

    Returns at most max_points samples (decimated) plus min/max/mean. Set save_csv to a
    file path to write the full record as CSV (time_s, volts) on this PC."""
    with _lock:
        wf = _get(name).get_waveform(channel)
    return {"channel": channel, **_waveform_summary(wf, max_points, save_csv)}


def _waveform_summary(wf: Waveform, max_points: int, save_csv: Optional[str]) -> dict:
    y = wf.y
    if save_csv:
        p = Path(save_csv).expanduser()
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("w", newline="") as f:
            w = csv.writer(f)
            if wf.unit_x.upper() == "S" and wf.unit_y.upper() == "V":
                w.writerow(["time_s", "volts"])
            else:
                w.writerow([f"x_{wf.unit_x}", f"y_{wf.unit_y}"])
            for i, v in enumerate(y):
                w.writerow([wf.x0 + i * wf.dx, v])
    step = max(1, -(-len(y) // max_points)) if max_points > 0 else 1  # ceil: <= max_points
    return {
        "points_total": len(y),
        "x0": wf.x0,
        "dx": wf.dx * step,
        "unit_x": wf.unit_x,
        "unit_y": wf.unit_y,
        "y": y[::step],
        "min": min(y) if y else None,
        "max": max(y) if y else None,
        "mean": sum(y) / len(y) if y else None,
        "csv": save_csv,
    }


# ------------------------------------------------------------------ math traces


@_tool
def configure_math(slot: int, config: MathConfig, name: str = "scope") -> MathConfig:
    """Set up math trace F<slot> computed by the scope: operation (add, subtract, multiply,
    divide on two sources; negate, abs, square, sqrt, integral, derivative, average,
    reciprocal, rescale, fft on one), sources ('C1'.. channels, 'F1'.. other math traces),
    on/off, label, vertical scale/offset, rescale gain/offset, averages.
    Returns the math setup read back (with the scope's equation text)."""
    with _lock:
        s = _get(name)
        s.configure_math(slot, config)
        return s.get_math(slot)


@_tool
def get_math(slot: int, name: str = "scope") -> MathConfig:
    """Read back the setup of math trace F<slot> (operation is null for setups the API
    cannot describe, e.g. two cascaded operators; equation shows what the scope computes)."""
    with _lock:
        return _get(name).get_math(slot)


@_tool
def get_math_waveform(
    slot: int, max_points: int = 1000, save_csv: Optional[str] = None, name: str = "scope"
) -> dict:
    """Read the samples of math trace F<slot> (it must be enabled). Same format as
    get_waveform; unit_x / unit_y tell the units (e.g. Hz and dB for an FFT)."""
    with _lock:
        wf = _get(name).get_math_waveform(slot)
    return {"slot": slot, "source": wf.source or f"F{slot}", **_waveform_summary(wf, max_points, save_csv)}


# ------------------------------------------------------------------ setups


@_tool
def save_setup(
    path: Optional[str] = None, slot: Optional[int] = None, name: str = "scope"
) -> str:
    """Store the complete scope setup, either to a file on this PC (path) or to the
    scope's internal memory (slot)."""
    if (path is None) == (slot is None):
        raise ScopeError("give exactly one of path or slot")
    with _lock:
        s = _get(name)
        if path:
            return f"saved to {s.save_setup_file(Path(path).expanduser())}"
        s.save_setup_slot(slot)
        return f"saved to slot {slot}"


@_tool
def restore_setup(
    path: Optional[str] = None, slot: Optional[int] = None, name: str = "scope"
) -> str:
    """Restore a setup previously stored with save_setup (file or internal slot).
    Overwrites the current setup on the scope."""
    if (path is None) == (slot is None):
        raise ScopeError("give exactly one of path or slot")
    with _lock:
        s = _get(name)
        if path:
            s.load_setup_file(Path(path).expanduser())
        else:
            s.recall_setup_slot(slot)
        s.wait_complete(30)
    return "restored"


# ------------------------------------------------------------------ escape hatch


@_tool
def raw_command(command: str, name: str = "scope") -> str:
    """Send a raw SCPI / vendor command for anything the API does not cover yet.
    Commands ending in '?' are queried and the reply returned."""
    with _lock:
        s = _get(name)
        if command.strip().endswith("?"):
            return s.query(command)
        s.write(command)
        return "ok"


@_tool
def get_errors(name: str = "scope") -> list[str]:
    """Read and clear the scope's error queue."""
    with _lock:
        return _get(name).get_errors()


# ------------------------------------------------------------------ entry point


def main(argv: Optional[list[str]] = None) -> None:
    ap = argparse.ArgumentParser(description="MCP server for oscilloscopes")
    ap.add_argument("--connect", metavar="RESOURCE", help="open this scope at start-up")
    ap.add_argument("--name", default="scope", help="handle for --connect (default: scope)")
    ap.add_argument(
        "--transport", default="stdio", choices=["stdio", "sse", "streamable-http"]
    )
    args = ap.parse_args(argv)
    if args.connect:
        _scopes[args.name] = _connect(args.connect)
    mcp.run(args.transport)


if __name__ == "__main__":
    main()
