"""Harmonics tab for the DearPyGui scope examples (used by lecroy_hdo6034_gui.py).

Fetches a channel's (or math trace's) waveform, runs scopemcp.harmonics.analyze_harmonics on the PC and
shows THD, a bar chart of H2..Hn in % of the fundamental, a table and the spectrum.
"""

from __future__ import annotations

import math
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

import dearpygui.dearpygui as dpg

from scopemcp.harmonics import HarmonicsResult, analyze_harmonics

_last: Optional[HarmonicsResult] = None


def _num(text: str) -> Optional[float]:
    """'50', '1.5k', '' -> None. Same SI suffixes as the main window."""
    text = text.strip()
    if not text:
        return None
    mult = {"k": 1e3, "M": 1e6, "m": 1e-3}
    if text[-1] in mult:
        return float(text[:-1]) * mult[text[-1]]
    return float(text)


def _name(r: HarmonicsResult) -> str:
    return r.source or f"C{r.channel}"


def _fmt(v: float, unit: str = "") -> str:
    if v == 0:
        return f"0 {unit}".strip()
    for suf, f in (("G", 1e9), ("M", 1e6), ("k", 1e3), ("", 1), ("m", 1e-3), ("u", 1e-6), ("n", 1e-9)):
        if abs(v) >= f * 0.9999:
            return f"{v / f:.4g} {suf}{unit}".strip()
    return f"{v:.3g} {unit}".strip()


def build(submit: Callable, need_scope: Callable, set_status: Callable, channels: int,
          out_dir: Path, math_slots: int = 0) -> None:
    """Create the tab contents. ``submit(what, job(scope), done(result))`` runs on the worker."""

    def analyze() -> None:
        trace = dpg.get_value("hm_ch")
        n = int(dpg.get_value("hm_n"))
        try:
            f1 = _num(dpg.get_value("hm_f1"))
            maxp = _num(dpg.get_value("hm_maxp"))
        except ValueError as exc:
            set_status(f"Harmonics: {exc}", error=True)
            return

        def job(scope):
            wf = need_scope(scope).get_trace_waveform(trace, max_points=int(maxp) if maxp else None)
            return analyze_harmonics(wf, n_harmonics=n, fundamental_hz=f1)

        submit(f"Harmonics {trace}", job, show)

    def show(r: HarmonicsResult) -> None:
        global _last
        _last = r
        h1 = r.harmonics[0]
        warn = ""
        if r.periods_in_record < 10:
            warn = f"   ! only {r.periods_in_record:.1f} periods in the record: use a slower time/div"
        dpg.set_value("hm_summary",
                      f"{_name(r)}  f1 = {_fmt(r.fundamental_hz, 'Hz')}   "
                      f"H1 = {_fmt(h1.rms, 'V')} rms ({_fmt(h1.amplitude, 'V')} pk)   "
                      f"THD = {r.thd_percent:.3g} %   DC = {_fmt(r.dc, 'V')}   "
                      f"True RMS = {_fmt(r.total_rms, 'V')}\n"
                      f"{r.record_length} pts @ {_fmt(r.sample_rate_hz, 'S/s')}, "
                      f"resolution {_fmt(r.resolution_hz, 'Hz')}, "
                      f"{r.periods_in_record:.0f} periods, {datetime.now():%H:%M:%S}{warn}")
        dpg.configure_item("hm_summary", color=(255, 180, 80) if warn else (220, 220, 220))

        orders = [h.order for h in r.harmonics[1:]]
        pct = [h.percent_of_fundamental for h in r.harmonics[1:]]
        dpg.set_value("hm_bars", [orders, pct])
        dpg.set_axis_limits("hm_bar_x", 1.3, (orders[-1] if orders else 2) + 0.7)
        dpg.set_axis_limits("hm_bar_y", 0, max(pct + [0.1]) * 1.15)

        fs = r.spectrum_freq_hz
        db = [20 * math.log10(max(a, 1e-12)) for a in r.spectrum_amplitude]
        dpg.set_value("hm_spec", [fs, db])
        dpg.fit_axis_data("hm_spec_x")
        top = max(db) if db else 0
        dpg.set_axis_limits("hm_spec_y", top - 100, top + 5)

        for row in dpg.get_item_children("hm_table", 1) or []:
            dpg.delete_item(row)
        for h in r.harmonics:
            with dpg.table_row(parent="hm_table"):
                dpg.add_text(str(h.order))
                dpg.add_text(_fmt(h.frequency_hz, "Hz"))
                dpg.add_text(_fmt(h.rms, "V"))
                dpg.add_text(_fmt(h.amplitude, "V"))
                dpg.add_text(f"{h.percent_of_fundamental:.3g}")
                dpg.add_text("" if h.dbc is None else f"{h.dbc:.1f}")

    def save_csv() -> None:
        if _last is None:
            set_status("no harmonics result yet", error=True)
            return
        out_dir.mkdir(exist_ok=True)
        p = out_dir / f"harmonics_{_name(_last)}_{datetime.now():%Y%m%d_%H%M%S}.csv"
        with p.open("w") as f:
            f.write(f"# f1_hz={_last.fundamental_hz:.9g} thd_percent={_last.thd_percent:.6g} "
                    f"dc_v={_last.dc:.6g} true_rms_v={_last.total_rms:.6g}\n")
            f.write("order,frequency_hz,rms_v,peak_v,percent_of_fundamental,dbc\n")
            for h in _last.harmonics:
                f.write(f"{h.order},{h.frequency_hz:.9g},{h.rms:.6g},{h.amplitude:.6g},"
                        f"{h.percent_of_fundamental:.6g},{'' if h.dbc is None else f'{h.dbc:.3f}'}\n")
        set_status(f"saved {p.resolve()}")

    traces = [f"C{c}" for c in range(1, channels + 1)] + [f"F{f}" for f in range(1, math_slots + 1)]
    dpg.add_combo(traces, label="Trace", tag="hm_ch",
                  default_value="C1", width=140)
    dpg.add_input_int(label="Harmonics", tag="hm_n", default_value=20, min_value=2,
                      max_value=200, min_clamped=True, max_clamped=True, width=140)
    dpg.add_input_text(label="Fundamental [Hz]", tag="hm_f1", width=140, hint="empty = auto")
    dpg.add_input_text(label="Max points", tag="hm_maxp", width=140, hint="empty = full record")
    dpg.add_text("Tip: 10+ periods on screen, max points empty\n(decimating can alias "
                 "high harmonics).", color=(150, 150, 150))
    with dpg.group(horizontal=True):
        dpg.add_button(label="Analyze", callback=analyze, width=90)
        dpg.add_button(label="Save CSV", callback=save_csv, width=90)
    dpg.add_separator()
    dpg.add_text("no result yet", tag="hm_summary", wrap=400)

    with dpg.plot(label="Harmonics, % of fundamental", height=200, width=-1):
        dpg.add_plot_axis(dpg.mvXAxis, label="order", tag="hm_bar_x")
        with dpg.plot_axis(dpg.mvYAxis, label="%", tag="hm_bar_y"):
            dpg.add_bar_series([], [], weight=0.7, tag="hm_bars")
    with dpg.plot(label="Spectrum", height=180, width=-1):
        dpg.add_plot_axis(dpg.mvXAxis, label="Hz", tag="hm_spec_x")
        with dpg.plot_axis(dpg.mvYAxis, label="dBV pk", tag="hm_spec_y"):
            dpg.add_line_series([], [], tag="hm_spec")
    with dpg.table(tag="hm_table", header_row=True, borders_innerH=True, borders_outerH=True,
                   row_background=True, scrollY=True, height=260, resizable=True):
        for col in ("n", "f", "Vrms", "Vpk", "%", "dBc"):
            dpg.add_table_column(label=col)
