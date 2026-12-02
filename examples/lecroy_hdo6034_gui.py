"""DearPyGui front panel for a Teledyne LeCroy HDO6034 (4 ch, 350 MHz, MAUI).

Tabs on the left:
    Channels   C1..C4: on/off, label, V/div, offset, coupling/termination, BW limit, probe, invert
    Trigger    type, source (C1..C4, Line = mains, Ext), level, slope, coupling, mode, holdoff, pulse width + timebase,
               Run / Stop / Single / Force
    Math       F1..F8: A+B, A-B, A*B, A/B, -A, |A|, integral, derivative, average, rescale, FFT ...
    Harmonics  FFT of a channel or math trace: fundamental, THD, H1..Hn (V rms, %, dBc), spectrum, CSV export
Right side:  "Get image" pulls the current screen (JPG by default) and shows it right away.
             Optional auto-refresh and auto-save to ./out.

Install the GUI extra once, then run (uv, nothing goes into the system Python):
    uv sync --extra gui                      # + --extra pyvisa-py if no NI-VISA is installed
    uv run python examples/lecroy_hdo6034_gui.py "TCPIP0::192.168.1.60::inst0::INSTR"
    uv run python examples/lecroy_hdo6034_gui.py sim://     # no scope: simulator (PNG only)

On the scope: Utilities > Utilities Setup > Remote > "LXI (VXI-11)". VICP is not supported.
USB works too: "USB0::0x05FF::0x1023::<serial>::INSTR" (USBTMC mode on the scope).

Number fields take SI suffixes: 500m = 0.5, 2u = 2e-6, 10n, 1k, 1M ...

All scope I/O runs in one background thread, so the window stays responsive while a
screen dump (~0.3 - 1 s over LAN) is transferred.
"""

from __future__ import annotations

import os
import queue
import re
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

import dearpygui.dearpygui as dpg

import harmonics_panel  # examples/harmonics_panel.py
import math_panel  # examples/math_panel.py

from scopemcp import connect
from scopemcp.base import Scope
from scopemcp.models import (
    ChannelConfig,
    Coupling,
    ImageFormat,
    PulseCondition,
    Termination,
    TimebaseConfig,
    TriggerConfig,
    TriggerCoupling,
    TriggerMode,
    TriggerSlope,
    TriggerSource,
    TriggerType,
)

DEFAULT_RESOURCE = sys.argv[1] if len(sys.argv) > 1 else "TCPIP0::192.168.1.60::inst0::INSTR"
CHANNELS = 4
MATH_SLOTS = 8  # F1..F8
OUT = Path("out")

# GUI labels -> API values -------------------------------------------------------------
COUPLINGS = {  # MAUI folds the termination into the coupling setting
    "DC 1 MOhm": (Coupling.DC, Termination.MEG),
    "AC 1 MOhm": (Coupling.AC, Termination.MEG),
    "DC 50 Ohm": (Coupling.DC, Termination.FIFTY),
    "GND": (Coupling.GND, None),
    # with a probe on the input (e.g. ADP305) MAUI only offers DC / AC / Gnd; the probe
    # fixes the termination. The driver also maps "AC 1 MOhm" to plain AC there.
    "DC (probe)": (Coupling.DC, None),
    "AC (probe)": (Coupling.AC, None),
}
BW_LIMITS = {"Full (350 MHz)": 0.0, "200 MHz": 200e6, "20 MHz": 20e6}  # HDO6000 choices
TRIG_SOURCES = {**{f"C{c}": c for c in range(1, CHANNELS + 1)},
                "Line": TriggerSource.LINE, "Ext": TriggerSource.EXT}
TRIG_TYPES = {"Edge": TriggerType.EDGE, "Width": TriggerType.PULSE_WIDTH}
SLOPES = {"Rising": TriggerSlope.RISING, "Falling": TriggerSlope.FALLING, "Either": TriggerSlope.EITHER}
TRIG_COUPLINGS = {
    "DC": TriggerCoupling.DC,
    "AC": TriggerCoupling.AC,
    "HF reject": TriggerCoupling.HF_REJECT,
    "LF reject": TriggerCoupling.LF_REJECT,
}
TRIG_MODES = {"Auto": TriggerMode.AUTO, "Normal": TriggerMode.NORMAL, "Single": TriggerMode.SINGLE}
PULSE_CONDS = {"Shorter than": PulseCondition.LESS_THAN, "Longer than": PulseCondition.GREATER_THAN}
IMAGE_FORMATS = {"JPG": ImageFormat.JPG, "PNG": ImageFormat.PNG, "BMP": ImageFormat.BMP}

CH_COLORS = [(255, 220, 0), (255, 80, 200), (0, 200, 255), (60, 220, 60)]  # LeCroy C1..C4


def _key_for(mapping: dict, value, default: str = "") -> str:
    for k, v in mapping.items():
        if v == value:
            return k
    return default


# SI number parsing / formatting -------------------------------------------------------
_SI = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "µ": 1e-6, "m": 1e-3, "": 1.0, "k": 1e3, "M": 1e6, "G": 1e9}
_NUM = re.compile(r"^\s*([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)\s*([pnuµmkMG]?)\s*[A-Za-z%]*\s*$")


def parse_si(text: str) -> Optional[float]:
    """'500m' -> 0.5, '2us' -> 2e-6, '' -> None (leave unchanged)."""
    if not text.strip():
        return None
    m = _NUM.match(text)
    if not m:
        raise ValueError(f"not a number: {text!r}")
    return float(m.group(1)) * _SI[m.group(2)]


def fmt_si(value: Optional[float]) -> str:
    if value is None:
        return ""
    if value == 0:
        return "0"
    for suffix, f in (("G", 1e9), ("M", 1e6), ("k", 1e3), ("", 1.0), ("m", 1e-3), ("u", 1e-6),
                      ("n", 1e-9), ("p", 1e-12)):
        if abs(value) >= f * 0.9999:
            return f"{value / f:.4g}{suffix}"
    return f"{value:.4g}"


# Worker thread: the only place that talks to the scope --------------------------------
class ScopeWorker:
    def __init__(self) -> None:
        self.scope: Optional[Scope] = None
        self.jobs: "queue.Queue[tuple[str, Callable, Optional[Callable]]]" = queue.Queue()
        self.results: "queue.Queue[Callable[[], None]]" = queue.Queue()  # run on GUI thread
        self.busy = False
        threading.Thread(target=self._loop, daemon=True).start()

    def submit(self, what: str, job: Callable, done: Optional[Callable] = None) -> None:
        """Run ``job(scope)`` in the worker; ``done(result)`` later on the GUI thread."""
        self.jobs.put((what, job, done))

    def _loop(self) -> None:
        while True:
            what, job, done = self.jobs.get()
            self.busy = True
            self.results.put(lambda w=what: set_status(f"{w} ..."))
            t0 = time.perf_counter()
            try:
                res = job(self.scope)
            except Exception as exc:  # show every scope / parsing error in the status bar
                self.results.put(lambda w=what, e=exc: set_status(f"{w} failed: {e}", error=True))
            else:
                dt = time.perf_counter() - t0
                self.results.put(lambda w=what, d=dt: set_status(f"{w} done ({d:.2f} s)"))
                if done is not None:
                    self.results.put(lambda r=res, d=done: d(r))
            finally:
                self.busy = self.jobs.qsize() > 0

    def drain(self) -> None:
        """Called once per frame from the GUI thread."""
        while True:
            try:
                self.results.get_nowait()()
            except queue.Empty:
                return


worker = ScopeWorker()


def need_scope(scope: Optional[Scope]) -> Scope:
    if scope is None:
        raise RuntimeError("not connected")
    return scope


def set_status(text: str, error: bool = False) -> None:
    dpg.set_value("status", f"{datetime.now():%H:%M:%S}  {text}")
    dpg.configure_item("status", color=(255, 90, 90) if error else (180, 220, 180))


# Connection ---------------------------------------------------------------------------
def on_connect() -> None:
    resource = dpg.get_value("resource").strip()

    def job(_):
        if worker.scope is not None:
            worker.scope.close()
            worker.scope = None
        scope = connect(resource, timeout=10)
        worker.scope = scope
        return scope.info()

    def done(info) -> None:
        dpg.set_value("idn", f"{info.vendor} {info.model}  SN {info.serial}  fw {info.firmware}"
                             f"  ({info.analog_channels} ch, driver {info.driver})")
        if info.driver == "simulated":
            dpg.set_value("img_fmt", "PNG")  # the simulator only renders PNG
        if "6034" not in info.model and info.driver != "simulated":
            set_status(f"connected to {info.model} (example is tuned for the HDO6034)")
        read_all()

    worker.submit(f"Connect {resource}", job, done)


def on_disconnect() -> None:
    def job(_):
        if worker.scope is not None:
            worker.scope.close()
        worker.scope = None

    worker.submit("Disconnect", job, lambda _: dpg.set_value("idn", "not connected"))


def read_all() -> None:
    for ch in range(1, CHANNELS + 1):
        read_channel(ch)
    read_trigger()
    read_math()


# Channels -----------------------------------------------------------------------------
def channel_from_gui(ch: int) -> ChannelConfig:
    coupling, term = COUPLINGS[dpg.get_value(f"c{ch}_coupling")]
    return ChannelConfig(
        enabled=dpg.get_value(f"c{ch}_on"),
        label=dpg.get_value(f"c{ch}_label"),
        probe_attenuation=parse_si(dpg.get_value(f"c{ch}_probe")),
        scale=parse_si(dpg.get_value(f"c{ch}_scale")),
        offset=parse_si(dpg.get_value(f"c{ch}_offset")),
        coupling=coupling,
        termination=term,
        bandwidth_limit=BW_LIMITS[dpg.get_value(f"c{ch}_bw")],
        invert=dpg.get_value(f"c{ch}_invert"),
    )


def apply_channel(ch: int) -> None:
    try:
        cfg = channel_from_gui(ch)
    except ValueError as exc:
        set_status(f"C{ch}: {exc}", error=True)
        return
    worker.submit(f"Apply C{ch}", lambda s: need_scope(s).configure_channel(ch, cfg),
                  lambda _: read_channel(ch))


def read_channel(ch: int) -> None:
    def done(cfg: ChannelConfig) -> None:
        dpg.set_value(f"c{ch}_on", bool(cfg.enabled))
        dpg.set_value(f"c{ch}_label", cfg.label or "")
        dpg.set_value(f"c{ch}_probe", fmt_si(cfg.probe_attenuation))
        dpg.set_value(f"c{ch}_scale", fmt_si(cfg.scale))
        dpg.set_value(f"c{ch}_offset", fmt_si(cfg.offset))
        dpg.set_value(f"c{ch}_coupling", _key_for(COUPLINGS, (cfg.coupling, cfg.termination),
                                                  "GND" if cfg.coupling == Coupling.GND else "DC 1 MOhm"))
        bw = _key_for(BW_LIMITS, cfg.bandwidth_limit)
        if not bw and cfg.bandwidth_limit is not None:  # some other limit is active
            BW_LIMITS[bw := f"{fmt_si(cfg.bandwidth_limit)}Hz"] = cfg.bandwidth_limit
            for c in range(1, CHANNELS + 1):
                dpg.configure_item(f"c{c}_bw", items=list(BW_LIMITS))
        dpg.set_value(f"c{ch}_bw", bw or "Full (350 MHz)")
        dpg.set_value(f"c{ch}_invert", bool(cfg.invert))

    worker.submit(f"Read C{ch}", lambda s: need_scope(s).get_channel(ch), done)


def build_channel(ch: int) -> None:
    with dpg.collapsing_header(label=f"C{ch}", default_open=(ch == 1)) as hdr:
        dpg.bind_item_theme(hdr, _channel_theme(ch))
        with dpg.group(horizontal=True):
            dpg.add_checkbox(label="On", tag=f"c{ch}_on")
            dpg.add_checkbox(label="Invert", tag=f"c{ch}_invert")
        dpg.add_input_text(label="Label", tag=f"c{ch}_label", width=200, hint="shown on screen")
        dpg.add_input_text(label="V/div", tag=f"c{ch}_scale", width=120, hint="e.g. 500m")
        dpg.add_input_text(label="Offset [V]", tag=f"c{ch}_offset", width=120,
                           hint="centre voltage")
        dpg.add_combo(list(COUPLINGS), label="Coupling", tag=f"c{ch}_coupling",
                      default_value="DC 1 MOhm", width=120)
        dpg.add_combo(list(BW_LIMITS), label="BW limit", tag=f"c{ch}_bw",
                      default_value="Full (350 MHz)", width=120)
        dpg.add_input_text(label="Probe x", tag=f"c{ch}_probe", width=120, hint="10 = 10:1")
        with dpg.group(horizontal=True):
            dpg.add_button(label="Apply", callback=lambda: apply_channel(ch), width=90)
            dpg.add_button(label="Read", callback=lambda: read_channel(ch), width=90)
        dpg.add_spacer(height=4)


def _channel_theme(ch: int) -> int:
    with dpg.theme() as th:
        with dpg.theme_component(dpg.mvCollapsingHeader):  # header text only, not the fields
            dpg.add_theme_color(dpg.mvThemeCol_Text, CH_COLORS[ch - 1])
    return th


# Trigger + timebase -------------------------------------------------------------------
def apply_trigger() -> None:
    source = TRIG_SOURCES[dpg.get_value("t_source")]
    line = source == TriggerSource.LINE  # mains: edge only, no level / coupling
    try:
        cfg = TriggerConfig(
            type=TRIG_TYPES[dpg.get_value("t_type")],
            source=source,
            level=None if line else parse_si(dpg.get_value("t_level")),
            slope=SLOPES[dpg.get_value("t_slope")],
            coupling=None if line else TRIG_COUPLINGS[dpg.get_value("t_coupling")],
            holdoff=parse_si(dpg.get_value("t_holdoff")),
            mode=TRIG_MODES[dpg.get_value("t_mode")],
        )
        if cfg.type == TriggerType.PULSE_WIDTH:
            cfg.pulse_condition = PULSE_CONDS[dpg.get_value("t_pcond")]
            cfg.pulse_width = parse_si(dpg.get_value("t_pwidth"))
        tb = TimebaseConfig(scale=parse_si(dpg.get_value("h_scale")),
                            position=parse_si(dpg.get_value("h_pos")))
    except ValueError as exc:
        set_status(f"Trigger: {exc}", error=True)
        return

    def job(s):
        s = need_scope(s)
        s.configure_trigger(cfg)
        if tb.scale is not None or tb.position is not None:
            s.configure_timebase(tb)

    worker.submit("Apply trigger", job, lambda _: read_trigger())


def read_trigger() -> None:
    def job(s):
        s = need_scope(s)
        return s.get_trigger(), s.get_timebase()

    def done(res) -> None:
        trg, tb = res
        if trg.type is not None:
            dpg.set_value("t_type", _key_for(TRIG_TYPES, trg.type, "Edge"))
        if trg.source is not None:
            dpg.set_value("t_source", _key_for(TRIG_SOURCES, trg.source, "C1"))
        dpg.set_value("t_level", fmt_si(trg.level))
        if trg.slope is not None:
            dpg.set_value("t_slope", _key_for(SLOPES, trg.slope, "Rising"))
        if trg.coupling is not None:
            dpg.set_value("t_coupling", _key_for(TRIG_COUPLINGS, trg.coupling, "DC"))
        if trg.mode is not None:
            dpg.set_value("t_mode", _key_for(TRIG_MODES, trg.mode, "Auto"))
        dpg.set_value("t_holdoff", fmt_si(trg.holdoff))
        if trg.pulse_condition is not None:
            dpg.set_value("t_pcond", _key_for(PULSE_CONDS, trg.pulse_condition))
        dpg.set_value("t_pwidth", fmt_si(trg.pulse_width))
        dpg.set_value("h_scale", fmt_si(tb.scale))
        dpg.set_value("h_pos", f"{tb.position:.4g}" if tb.position is not None else "")
        _show_width_fields()

    worker.submit("Read trigger", job, done)


def _show_width_fields(*_) -> None:
    line = dpg.get_value("t_source") == "Line"
    if line:
        dpg.set_value("t_type", "Edge")  # the line trigger is an edge trigger only
    dpg.configure_item("t_width_group", show=dpg.get_value("t_type") == "Width")
    dpg.configure_item("t_level", show=not line)
    dpg.configure_item("t_coupling", show=not line)


def run_control(what: str) -> None:
    actions = {
        "Run": lambda s: need_scope(s).run(),
        "Stop": lambda s: need_scope(s).stop(),
        "Single": lambda s: need_scope(s).single(),
        "Force": lambda s: need_scope(s).force_trigger(),
    }
    worker.submit(what, actions[what])


def build_trigger() -> None:
    dpg.add_combo(list(TRIG_TYPES), label="Type", tag="t_type", default_value="Edge",
                  width=140, callback=_show_width_fields)
    dpg.add_combo(list(TRIG_SOURCES), label="Source", tag="t_source",
                  default_value="C1", width=140, callback=_show_width_fields)
    dpg.add_input_text(label="Level [V]", tag="t_level", width=140, hint="e.g. 1.65")
    dpg.add_combo(list(SLOPES), label="Slope", tag="t_slope", default_value="Rising", width=140)
    dpg.add_combo(list(TRIG_COUPLINGS), label="Coupling", tag="t_coupling",
                  default_value="DC", width=140)
    dpg.add_combo(list(TRIG_MODES), label="Mode", tag="t_mode", default_value="Auto", width=140)
    dpg.add_input_text(label="Holdoff [s]", tag="t_holdoff", width=140, hint="0 = off")
    with dpg.group(tag="t_width_group", show=False):
        dpg.add_combo(list(PULSE_CONDS), label="Pulse", tag="t_pcond",
                      default_value="Shorter than", width=140)
        dpg.add_input_text(label="Width [s]", tag="t_pwidth", width=140, hint="e.g. 200n")
    dpg.add_separator()
    dpg.add_text("Timebase")
    dpg.add_input_text(label="Time/div [s]", tag="h_scale", width=140, hint="e.g. 1u")
    dpg.add_input_text(label="Trigger pos [%]", tag="h_pos", width=140, hint="50 = centre")
    with dpg.group(horizontal=True):
        dpg.add_button(label="Apply", callback=apply_trigger, width=90)
        dpg.add_button(label="Read", callback=read_trigger, width=90)
    dpg.add_separator()
    dpg.add_text("Acquisition")
    with dpg.group(horizontal=True):
        for what in ("Run", "Stop", "Single", "Force"):
            dpg.add_button(label=what, width=64, callback=lambda s, a, u: run_control(u),
                           user_data=what)


def read_math() -> None:
    """Replaced by the Math tab's reader in build_gui()."""


# Screen image -------------------------------------------------------------------------
_texture: Optional[int] = None
_image_size = (0, 0)
_last_image: Optional[tuple[bytes, ImageFormat]] = None
_last_auto = 0.0


def get_image() -> None:
    fmt = IMAGE_FORMATS[dpg.get_value("img_fmt")]
    worker.submit(f"Screen dump ({fmt.value.upper()})",
                  lambda s: (need_scope(s).screenshot(fmt), fmt), show_image)


def show_image(res: tuple[bytes, ImageFormat]) -> None:
    """Decode the image (DearPyGui's built-in stb_image loader) and swap the texture."""
    global _texture, _image_size, _last_image
    data, fmt = res
    _last_image = res
    # load_image() only takes a path, so go through a temporary file
    fd, tmp = tempfile.mkstemp(suffix=f".{fmt.value}")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        loaded = dpg.load_image(tmp)
    finally:
        os.unlink(tmp)
    if loaded is None:
        set_status(f"could not decode the {fmt.value.upper()} image ({len(data)} bytes)", error=True)
        return
    w, h, _, pixels = loaded
    with dpg.texture_registry():
        new_tex = dpg.add_static_texture(w, h, pixels)
    _image_size = (w, h)
    dpg.configure_item("screen_img", texture_tag=new_tex, show=True)
    if _texture is not None:
        dpg.delete_item(_texture)
    _texture = new_tex
    fit_image()
    dpg.set_value("img_info", f"{w} x {h}, {fmt.value.upper()}, {len(data) / 1024:.0f} kB, "
                              f"{datetime.now():%H:%M:%S}")
    if dpg.get_value("img_autosave"):
        save_image()


def fit_image(*_) -> None:
    w, h = _image_size
    if not w:
        return
    avail_w = max(dpg.get_item_rect_size("img_panel")[0] - 20, 100)
    avail_h = max(dpg.get_item_rect_size("img_panel")[1] - 20, 100)
    k = min(avail_w / w, avail_h / h)
    if not dpg.get_value("img_upscale"):
        k = min(k, 1.0)
    dpg.configure_item("screen_img", width=int(w * k), height=int(h * k))


def save_image() -> None:
    if _last_image is None:
        set_status("no image yet", error=True)
        return
    data, fmt = _last_image
    OUT.mkdir(exist_ok=True)
    path = OUT / f"hdo6034_{datetime.now():%Y%m%d_%H%M%S}.{fmt.value}"
    path.write_bytes(data)
    set_status(f"saved {path.resolve()}")


def auto_refresh_tick() -> None:
    global _last_auto
    if not dpg.get_value("img_auto") or worker.scope is None or worker.busy:
        return
    if time.monotonic() - _last_auto >= dpg.get_value("img_period"):
        _last_auto = time.monotonic()
        get_image()


# Layout -------------------------------------------------------------------------------
def build_gui() -> None:
    global read_math
    dpg.create_context()
    dpg.create_viewport(title="LeCroy HDO6034 - scopemcp", width=1500, height=900)

    with dpg.window(tag="main"):
        with dpg.group(horizontal=True):
            dpg.add_input_text(tag="resource", default_value=DEFAULT_RESOURCE, width=380,
                               hint="TCPIP0::<ip>::inst0::INSTR, USB0::...::INSTR or sim://",
                               on_enter=True, callback=on_connect)
            dpg.add_button(label="Connect", callback=on_connect)
            dpg.add_button(label="Disconnect", callback=on_disconnect)
            dpg.add_button(label="Read all", callback=read_all)
            dpg.add_text("not connected", tag="idn", color=(160, 160, 160))
        dpg.add_separator()

        with dpg.group(horizontal=True):
            with dpg.child_window(width=430, height=-28, tag="left_panel"):
                with dpg.tab_bar():
                    with dpg.tab(label="Channels"):
                        for ch in range(1, CHANNELS + 1):
                            build_channel(ch)
                    with dpg.tab(label="Trigger"):
                        build_trigger()
                    with dpg.tab(label="Math"):
                        read_math = math_panel.build(worker.submit, need_scope, set_status,
                                                     CHANNELS, MATH_SLOTS, parse_si, fmt_si)
                    with dpg.tab(label="Harmonics"):
                        harmonics_panel.build(worker.submit, need_scope, set_status, CHANNELS, OUT,
                                              math_slots=MATH_SLOTS)

            with dpg.child_window(height=-28, tag="img_panel"):
                with dpg.group(horizontal=True):
                    dpg.add_button(label="Get image", callback=get_image, width=110)
                    dpg.add_combo(list(IMAGE_FORMATS), tag="img_fmt", default_value="JPG",
                                  width=70)
                    dpg.add_button(label="Save", callback=save_image)
                    dpg.add_checkbox(label="Auto-save", tag="img_autosave")
                    dpg.add_checkbox(label="Auto-refresh every", tag="img_auto")
                    dpg.add_input_float(tag="img_period", default_value=2.0, min_value=0.5,
                                        min_clamped=True, step=0.5, width=90, format="%.1f s")
                    dpg.add_checkbox(label="Upscale", tag="img_upscale", callback=fit_image)
                dpg.add_text("no image yet", tag="img_info", color=(160, 160, 160))
                with dpg.texture_registry():
                    placeholder = dpg.add_static_texture(1, 1, [0.0, 0.0, 0.0, 1.0])
                dpg.add_image(placeholder, tag="screen_img", show=False)

        dpg.add_text("", tag="status")

    dpg.set_primary_window("main", True)
    dpg.set_viewport_resize_callback(fit_image)
    dpg.setup_dearpygui()
    dpg.show_viewport()


def main() -> None:
    build_gui()
    if len(sys.argv) > 1:
        on_connect()  # resource given on the command line: connect right away
    while dpg.is_dearpygui_running():
        worker.drain()
        auto_refresh_tick()
        dpg.render_dearpygui_frame()

    def close(s):
        if s is not None:
            s.close()

    worker.submit("Close", close)
    time.sleep(0.2)
    dpg.destroy_context()


if __name__ == "__main__":
    main()
