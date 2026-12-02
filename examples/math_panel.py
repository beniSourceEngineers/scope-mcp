"""Math tab for the DearPyGui scope examples (used by lecroy_hdo6034_gui.py).

Sets up the scope's math traces F1..Fn: add / subtract / multiply / divide two traces,
or negate, abs, square, sqrt, integral, derivative, average, reciprocal, rescale, FFT
of one. The scope computes and displays the trace; "Get image" shows it.
"""

from __future__ import annotations

from typing import Callable, Optional

import dearpygui.dearpygui as dpg

from scopemcp.models import TWO_SOURCE_MATH, MathConfig, MathOperation

#: GUI label -> operation (A = source 1, B = source 2)
OPERATIONS: dict[str, MathOperation] = {
    "A + B": MathOperation.ADD,
    "A - B": MathOperation.SUBTRACT,
    "A * B": MathOperation.MULTIPLY,
    "A / B": MathOperation.DIVIDE,
    "-A (negate)": MathOperation.NEGATE,
    "|A| (abs)": MathOperation.ABS,
    "A^2 (square)": MathOperation.SQUARE,
    "sqrt(A)": MathOperation.SQRT,
    "1/A (reciprocal)": MathOperation.RECIPROCAL,
    "integral(A)": MathOperation.INTEGRAL,
    "d(A)/dt (derivative)": MathOperation.DERIVATIVE,
    "average(A)": MathOperation.AVERAGE,
    "rescale a*A + b": MathOperation.RESCALE,
    "FFT(A)": MathOperation.FFT,
}
OTHER = "(other, see equation)"


def _label_for(op: Optional[MathOperation]) -> str:
    for k, v in OPERATIONS.items():
        if v == op:
            return k
    return OTHER


def build(submit: Callable, need_scope: Callable, set_status: Callable, channels: int,
          math_slots: int, parse_si: Callable, fmt_si: Callable,
          operations: Optional[list[MathOperation]] = None,
          note: Optional[str] = None) -> Callable[[], None]:
    """Create the tab contents; returns ``read()`` (reads the selected slot).

    ``operations`` limits the operation list to what the scope offers; ``note`` replaces
    the help text under the controls.
    """
    # with a single math trace it cannot be its own source
    sources = [f"C{c}" for c in range(1, channels + 1)]
    if math_slots > 1:
        sources += [f"F{f}" for f in range(1, math_slots + 1)]
    ops = [k for k, v in OPERATIONS.items() if operations is None or v in operations]

    def slot() -> int:
        return int(dpg.get_value("m_slot")[1:])

    def show_fields(*_) -> None:
        op = OPERATIONS.get(dpg.get_value("m_op"))
        dpg.configure_item("m_src2", show=op in TWO_SOURCE_MATH)
        dpg.configure_item("m_rescale", show=op == MathOperation.RESCALE)
        dpg.configure_item("m_avg", show=op == MathOperation.AVERAGE)

    def config_from_gui() -> MathConfig:
        op = OPERATIONS.get(dpg.get_value("m_op"))  # None for OTHER: leave unchanged
        avg = parse_si(dpg.get_value("m_sweeps")) if op == MathOperation.AVERAGE else None
        return MathConfig(
            enabled=dpg.get_value("m_on"),
            operation=op,
            source1=dpg.get_value("m_src1"),
            source2=dpg.get_value("m_src2") if op in TWO_SOURCE_MATH else None,
            label=dpg.get_value("m_label"),
            scale=parse_si(dpg.get_value("m_scale")),
            offset=parse_si(dpg.get_value("m_offset")),
            rescale_gain=parse_si(dpg.get_value("m_gain")) if op == MathOperation.RESCALE else None,
            rescale_offset=parse_si(dpg.get_value("m_adder")) if op == MathOperation.RESCALE else None,
            averages=int(avg) if avg else None,
        )

    def apply() -> None:
        n = slot()
        try:
            cfg = config_from_gui()
        except ValueError as exc:
            set_status(f"F{n}: {exc}", error=True)
            return
        submit(f"Apply F{n}", lambda s: need_scope(s).configure_math(n, cfg), lambda _: read())

    def read(*_) -> None:
        n = slot()

        def done(m: MathConfig) -> None:
            dpg.set_value("m_on", bool(m.enabled))
            dpg.set_value("m_op", _label_for(m.operation))
            if m.source1 in sources:
                dpg.set_value("m_src1", m.source1)
            if m.source2 in sources:
                dpg.set_value("m_src2", m.source2)
            dpg.set_value("m_label", m.label or "")
            dpg.set_value("m_scale", fmt_si(m.scale))
            dpg.set_value("m_offset", fmt_si(m.offset))
            dpg.set_value("m_gain", fmt_si(m.rescale_gain) if m.rescale_gain is not None else "1")
            dpg.set_value("m_adder", fmt_si(m.rescale_offset) if m.rescale_offset is not None else "0")
            if m.averages:
                dpg.set_value("m_sweeps", str(m.averages))
            dpg.set_value("m_eq", f"F{n} = {m.equation or '?'}" + ("" if m.enabled else "   (off)"))
            show_fields()

        submit(f"Read F{n}", lambda s: need_scope(s).get_math(n), done)

    def turn_off() -> None:
        n = slot()
        submit(f"F{n} off", lambda s: need_scope(s).configure_math(n, MathConfig(enabled=False)),
               lambda _: read())

    dpg.add_combo([f"F{f}" for f in range(1, math_slots + 1)], label="Trace", tag="m_slot",
                  default_value="F1", width=140, callback=read)
    dpg.add_checkbox(label="On", tag="m_on")
    dpg.add_combo(ops + [OTHER], label="Operation", tag="m_op",
                  default_value="A - B", width=180, callback=show_fields)
    dpg.add_combo(sources, label="Source A", tag="m_src1", default_value="C1", width=140)
    dpg.add_combo(sources, label="Source B", tag="m_src2", default_value="C2", width=140)
    with dpg.group(tag="m_rescale", show=False):
        dpg.add_input_text(label="a (gain)", tag="m_gain", width=140, default_value="1")
        dpg.add_input_text(label="b (offset)", tag="m_adder", width=140, default_value="0")
    with dpg.group(tag="m_avg", show=False):
        dpg.add_input_text(label="Sweeps", tag="m_sweeps", width=140, default_value="16")
    dpg.add_input_text(label="Label", tag="m_label", width=200, hint="shown on screen")
    dpg.add_input_text(label="Scale [/div]", tag="m_scale", width=140, hint="empty = unchanged")
    dpg.add_input_text(label="Centre", tag="m_offset", width=140, hint="value at screen centre")
    with dpg.group(horizontal=True):
        dpg.add_button(label="Apply", callback=apply, width=90)
        dpg.add_button(label="Read", callback=read, width=90)
        dpg.add_button(label="Off", callback=turn_off, width=60)
    dpg.add_text("", tag="m_eq", color=(150, 200, 255), wrap=380)
    if note is None:
        note = (f"Sources: C1..C{channels} channels"
                + (f", F1..F{math_slots} other math traces" if math_slots > 1 else "")
                + ".\nThe Harmonics tab can analyze F traces too.")
    dpg.add_text(note, color=(150, 150, 150), wrap=380)
    return read
