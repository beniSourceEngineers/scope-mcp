"""Teledyne LeCroy MAUI oscilloscopes (WaveSurfer 3000z/4000HD, HDO4000A/6000B/8000A,
WaveRunner 8000HD/9000, WavePro HD, MDA, ...).

Almost everything goes through the MAUI Automation object model wrapped in the
``VBS`` remote command, because that is uniform across all MAUI scopes::

    VBS 'app.Acquisition.C1.VerScale = 0.5'          (write)
    VBS? 'return=app.Acquisition.C1.VerScale'        (query, reply "0.5")

A handful of classic (legacy) remote commands are used where the automation model
has no good equivalent or where binary data is involved:

* ``COMM_HEADER OFF``      replies without command headers (sent in ``__init__``)
* ``CFMT`` / ``CORD`` / ``WFSU`` / ``Cx:WF? ALL``    binary waveform transfer (``Fx:WF? ALL`` for math)
* ``HCSU`` / ``SCDP``      screen dump
* ``PNSU?`` / ``PNSU``     panel setup blob,  ``*SAV`` / ``*RCL`` internal slots
* ``FRTR``                 force trigger,  ``INR?`` new-acquisition flag
* ``CMR?`` / ``EXR?``      error registers

All enum <-> MAUI value mappings are module-level dicts below so they are easy to
review against the "MAUI Remote Control and Automation Manual".
"""

from __future__ import annotations

import math
import re
import struct
from typing import Optional

from ..base import Scope, ScopeError, UnsupportedFeature
from ..models import (
    MEASUREMENT_UNITS,
    AcquisitionConfig,
    AcquisitionMode,
    ChannelConfig,
    Coupling,
    ImageFormat,
    MathConfig,
    MathOperation,
    MeasurementResult,
    MeasurementType,
    PulseCondition,
    RunState,
    Termination,
    TimebaseConfig,
    TriggerConfig,
    TriggerCoupling,
    TriggerMode,
    TriggerSlope,
    TriggerSource,
    TriggerType,
    TWO_SOURCE_MATH,
    Waveform,
)
from ..transport import Transport, parse_ieee_block

# --------------------------------------------------------------------------- mappings

#: (coupling, termination) -> app.Acquisition.Cx.Coupling. MAUI folds termination
#: into the coupling enum. There is no AC 50 Ohm setting on MAUI front ends.
CHANNEL_COUPLING: dict[tuple[Coupling, Termination], str] = {
    (Coupling.DC, Termination.MEG): "DC1M",
    (Coupling.AC, Termination.MEG): "AC1M",
    (Coupling.DC, Termination.FIFTY): "DC50",
}
#: GND has no termination component.
CHANNEL_COUPLING_GND = "Gnd"

#: app.Acquisition.Cx.Coupling -> (coupling, termination); termination None for Gnd.
CHANNEL_COUPLING_REVERSE: dict[str, tuple[Coupling, Optional[Termination]]] = {
    "DC1M": (Coupling.DC, Termination.MEG),
    "AC1M": (Coupling.AC, Termination.MEG),
    "DC50": (Coupling.DC, Termination.FIFTY),
    "GND": (Coupling.GND, None),
    # with a probe on the input (e.g. ADP305, ProBus active/differential probes) the enum
    # becomes "DC" / "AC" / "Gnd": the probe fixes the termination
    "DC": (Coupling.DC, None),
    "AC": (Coupling.AC, None),
}

#: Coupling values used while a probe owns the input (Coupling.Range == "DC,Gnd,AC").
PROBE_COUPLING: dict[Coupling, str] = {
    Coupling.DC: "DC",
    Coupling.AC: "AC",
    Coupling.GND: "Gnd",
}

#: Bandwidth limit in Hz -> app.Acquisition.Cx.BandwidthLimit. Which values exist
#: depends on the model (all have "Full" and "20MHz"; most have "200MHz").
BANDWIDTH_LIMITS: dict[float, str] = {
    0.0: "Full",
    20e6: "20MHz",
    100e6: "100MHz",
    200e6: "200MHz",
    250e6: "250MHz",
    350e6: "350MHz",
    500e6: "500MHz",
    1e9: "1GHz",
    2e9: "2GHz",
    3e9: "3GHz",
    4e9: "4GHz",
    6e9: "6GHz",
    8e9: "8GHz",
}

TRIGGER_TYPES: dict[TriggerType, str] = {
    TriggerType.EDGE: "Edge",
    TriggerType.PULSE_WIDTH: "Width",
}
#: MAUI trigger types read back as API types ("Glitch" is a width-less-than trigger).
TRIGGER_TYPES_REVERSE: dict[str, TriggerType] = {
    "EDGE": TriggerType.EDGE,
    "WIDTH": TriggerType.PULSE_WIDTH,
    "GLITCH": TriggerType.PULSE_WIDTH,
}

TRIGGER_SLOPES: dict[TriggerSlope, str] = {
    TriggerSlope.RISING: "Positive",
    TriggerSlope.FALLING: "Negative",
    TriggerSlope.EITHER: "Either",
}

#: TriggerSource -> app.Acquisition.Trigger.Source. An HDO6034 (MAUI 11.6) offers
#: C1..C4, Ext, Line (Trigger.Source.Range); the Ext/10 name is unverified, so every
#: non-channel source is checked against Source.Range before it is set.
TRIGGER_SOURCES: dict[TriggerSource, str] = {
    TriggerSource.LINE: "Line",
    TriggerSource.EXT: "Ext",
    TriggerSource.EXT10: "ExtDivide10",
}
TRIGGER_SOURCES_REVERSE: dict[str, TriggerSource] = {v.upper(): k for k, v in TRIGGER_SOURCES.items()}
TRIGGER_SOURCES_REVERSE["EXT10"] = TriggerSource.EXT10

#: app.Acquisition.Trigger.<src>.Coupling. Noise reject is not a coupling on MAUI.
TRIGGER_COUPLINGS: dict[TriggerCoupling, str] = {
    TriggerCoupling.DC: "DC",
    TriggerCoupling.AC: "AC",
    TriggerCoupling.HF_REJECT: "HFREJ",
    TriggerCoupling.LF_REJECT: "LFREJ",
}

#: app.Acquisition.TriggerMode. "Stopped" has no TriggerMode equivalent.
TRIGGER_MODES: dict[TriggerMode, str] = {
    TriggerMode.AUTO: "Auto",
    TriggerMode.NORMAL: "Normal",
    TriggerMode.SINGLE: "Single",
}

RUN_STATES: dict[str, RunState] = {
    "AUTO": RunState.RUN,
    "NORMAL": RunState.RUN,
    "SINGLE": RunState.SINGLE,
    "STOPPED": RunState.STOP,
}

#: app.Acquisition.Trigger.Width.Condition
PULSE_CONDITIONS: dict[PulseCondition, str] = {
    PulseCondition.LESS_THAN: "LessThan",
    PulseCondition.GREATER_THAN: "GreaterThan",
}

#: ERES setting used for AcquisitionMode.HIGH_RES (app.Acquisition.Cx.EnhanceResType).
HIGH_RES_ERES = "1bits"
#: Default number of sweeps when mode=AVERAGE is requested without ``averages``.
DEFAULT_AVERAGES = 16

#: MeasurementType -> app.Measure.Px.ParamEngine.
#: DELAY uses "DeltaTimeAtLevel" (time from an edge on Source1 to the next edge on
#: Source2, default 50 % levels): that is the two-channel delay other vendors call
#: "delay". MAUI's own "Delay" parameter is single-source (trigger -> first 50 %
#: crossing) and "DeltaDelay" is the difference of two such trigger-relative delays.
MEASUREMENT_PARAMS: dict[MeasurementType, str] = {
    MeasurementType.FREQUENCY: "Freq",
    MeasurementType.PERIOD: "Period",
    MeasurementType.AMPLITUDE: "Amplitude",
    MeasurementType.PK_PK: "PeakToPeak",
    MeasurementType.MAXIMUM: "Maximum",
    MeasurementType.MINIMUM: "Minimum",
    MeasurementType.MEAN: "Mean",
    MeasurementType.RMS: "RMS",
    MeasurementType.HIGH: "Top",
    MeasurementType.LOW: "Base",
    MeasurementType.RISE_TIME: "Rise",
    MeasurementType.FALL_TIME: "Fall",
    MeasurementType.POSITIVE_WIDTH: "Width",
    MeasurementType.NEGATIVE_WIDTH: "WidthNegative",
    MeasurementType.DUTY_CYCLE: "Duty",
    MeasurementType.POSITIVE_OVERSHOOT: "OvershootPositive",
    MeasurementType.NEGATIVE_OVERSHOOT: "OvershootNegative",
    MeasurementType.DELAY: "DeltaTimeAtLevel",
    MeasurementType.PHASE: "Phase",
}
MEASUREMENT_PARAMS_REVERSE: dict[str, MeasurementType] = {
    v.upper(): k for k, v in MEASUREMENT_PARAMS.items()
}
#: also accept the legacy short names when reading back a table made on the front panel
MEASUREMENT_PARAMS_REVERSE.update(
    {"FREQUENCY": MeasurementType.FREQUENCY, "AMPL": MeasurementType.AMPLITUDE,
     "PKPK": MeasurementType.PK_PK}
)
TWO_SOURCE_MEASUREMENTS = {MeasurementType.DELAY, MeasurementType.PHASE}

#: ParamEngine value of an empty parameter slot.
PARAM_NULL = "Null"
#: Words in Out.Result.StatusDescription that mean "no valid value".
INVALID_STATUS_WORDS = (
    "no data", "invalid", "not available", "insufficient", "no valid",
    "not enough", "cannot", "no edge", "no pulse", "no period", "undefined",
)

#: MathOperation -> app.Math.Fx.Operator1 (MathMode "OneOperator"). These are the names of
#: Operator1.Range; a few read back under an internal name (see MATH_OPERATORS_REVERSE).
#: Checked on an HDO6034 (MAUI 11.6).
MATH_OPERATORS: dict[MathOperation, str] = {
    MathOperation.ADD: "Sum",
    MathOperation.SUBTRACT: "Difference",
    MathOperation.MULTIPLY: "Product",
    MathOperation.DIVIDE: "Ratio",
    MathOperation.NEGATE: "Invert",
    MathOperation.ABS: "Absolute",  # reads back as "AbsoluteValue"
    MathOperation.SQUARE: "Square",
    MathOperation.SQRT: "Square root",  # reads back as "SquareRoot"
    MathOperation.INTEGRAL: "Integral",
    MathOperation.DERIVATIVE: "Derivative",
    MathOperation.AVERAGE: "Average",
    MathOperation.RECIPROCAL: "Reciprocal",
    MathOperation.RESCALE: "Rescale",
    MathOperation.FFT: "FFT",
}
MATH_OPERATORS_REVERSE: dict[str, MathOperation] = {
    v.upper(): k for k, v in MATH_OPERATORS.items()
}
MATH_OPERATORS_REVERSE.update(
    {"ABSOLUTEVALUE": MathOperation.ABS, "SQUAREROOT": MathOperation.SQRT}
)
#: app.Math.Fx.MathMode for a single operator (Range shows it as "single").
MATH_MODE_SINGLE = "OneOperator"
#: Trace names accepted as math sources: channels, math, memories, zooms.
_MATH_SOURCE = re.compile(r"([CFMZ])(\d+)")

#: ImageFormat -> HCSU DEV,<device>
SCREENSHOT_FORMATS: dict[ImageFormat, str] = {
    ImageFormat.PNG: "PNG",
    ImageFormat.BMP: "BMP",
    ImageFormat.JPG: "JPEG",
}
_IMAGE_MAGIC: dict[ImageFormat, bytes] = {
    ImageFormat.PNG: b"\x89PNG",
    ImageFormat.BMP: b"BM",
    ImageFormat.JPG: b"\xff\xd8",
}

#: CMR? (command error register) codes, from the remote control manual.
CMR_ERRORS: dict[int, str] = {
    1: "unrecognized command/query header",
    2: "illegal header path",
    3: "illegal number",
    4: "illegal number suffix",
    5: "unrecognized keyword",
    6: "string error",
    7: "GET embedded in another message",
    10: "arbitrary data block expected",
    11: "non-digit character in byte count field of arbitrary data block",
    12: "EOI detected during definite length data block transfer",
    13: "extra bytes detected during definite length data block transfer",
}
#: EXR? (execution error register), the most common codes only.
EXR_ERRORS: dict[int, str] = {
    21: "permission error",
    22: "environment error",
    23: "option error",
    24: "unresolved parsing error",
    25: "parameter error",
    26: "command not implemented",
    27: "parameter missing",
    30: "hex data error",
    31: "waveform error",
    32: "waveform descriptor error",
    33: "waveform text error",
    34: "waveform time error",
    35: "invalid data block",
    36: "panel setup error",
}

#: Number of horizontal divisions on MAUI displays.
HOR_DIVISIONS = 10
#: Internal setup memories addressable with *SAV / *RCL.
SETUP_SLOTS = range(1, 7)

# WAVEDESC (template LECROY_2_3) byte offsets
_WD_COMM_TYPE = 32
_WD_COMM_ORDER = 34
_WD_WAVE_DESCRIPTOR = 36
_WD_USER_TEXT = 40
_WD_TRIGTIME_ARRAY = 48
_WD_RIS_TIME_ARRAY = 52
_WD_RES_ARRAY1 = 56
_WD_WAVE_ARRAY_1 = 60
_WD_WAVE_ARRAY_COUNT = 116
_WD_SPARSING_FACTOR = 136
_WD_VERTICAL_GAIN = 156
_WD_VERTICAL_OFFSET = 160
_WD_HORIZ_INTERVAL = 176
_WD_HORIZ_OFFSET = 180
_WD_VERTUNIT = 196
_WD_HORUNIT = 244
_WD_MIN_LENGTH = 346


# --------------------------------------------------------------------------- helpers


#: Reply MAUI sends to every query (except *IDN?) when the session's protocol does not
#: match Utilities > Utilities Setup > Remote, e.g. VXI-11 while the scope is set to TCPIP (VICP).
_WRONG_INTERFACE = "WARNING : CURRENT REMOTE CONTROL INTERFACE IS"


def _strip_reply(reply: str) -> str:
    r = reply.strip()
    if re.sub(r"\s+", "", r.upper()).startswith(_WRONG_INTERFACE.replace(" ", "")):
        current = r.rsplit(" ", 1)[-1]
        raise ScopeError(
            f"the scope's remote interface is set to {current}, which does not match this "
            "connection; on the scope set Utilities > Utilities Setup > Remote to "
            "'LXI (VXI-11)' for TCPIP0::<ip>::inst0::INSTR (or 'USBTMC' for USB)"
        )
    if r.upper() == "VBS":  # empty VBS? result ("VBS " with the space stripped by the transport)
        return ""
    if r[:4].upper() == "VBS ":
        r = r[4:].strip()
    if len(r) >= 2 and r[0] == r[-1] == '"':
        r = r[1:-1]
    return r


def _to_float(text: str) -> Optional[float]:
    try:
        v = float(text)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _to_bool(text: str) -> bool:
    t = text.strip().upper()
    if t in ("-1", "1", "TRUE", "ON"):
        return True
    if t in ("0", "FALSE", "OFF", ""):
        return False
    raise ScopeError(f"cannot interpret {text!r} as a boolean")


def _vb_literal(value) -> str:
    """Format a Python value as a VBScript literal."""
    if isinstance(value, bool):
        return "True" if value else "False"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return f"{value:.12g}"
    s = str(value)
    if "'" in s:
        # the whole VBS command is wrapped in single quotes
        raise ScopeError("text sent to a LeCroy scope must not contain a single quote (')")
    return '"' + s.replace('"', '""') + '"'


_SI = {"": 1.0, "K": 1e3, "M": 1e6, "G": 1e9}


def parse_bandwidth(text: str) -> Optional[float]:
    """'Full' -> 0, '20MHz' -> 20e6, '1GHz' -> 1e9. None if unknown."""
    t = text.strip().upper()
    if t in ("FULL", "OFF"):
        return 0.0
    m = re.fullmatch(r"([\d.]+)\s*([KMG]?)HZ", t)
    if not m:
        return None
    return float(m.group(1)) * _SI[m.group(2)]


def _channel_from_source(text: str) -> Optional[int]:
    m = re.fullmatch(r"C(\d+)", text.strip().upper())
    return int(m.group(1)) if m else None


def parse_wavedesc(block: bytes) -> dict:
    """Parse the binary WAVEDESC + WAVE_ARRAY_1 returned by ``Cx:WF? ALL``.

    Returns a dict with the descriptor fields used here and ``"raw"`` (list of ints).
    """
    start = block.find(b"WAVEDESC")
    if start < 0:
        raise ScopeError("waveform reply has no WAVEDESC descriptor")
    d = block[start:]
    if len(d) < _WD_MIN_LENGTH:
        raise ScopeError("waveform descriptor truncated")
    end = "<" if d[_WD_COMM_ORDER : _WD_COMM_ORDER + 2] == b"\x01\x00" else ">"

    def u16(off):
        return struct.unpack_from(end + "H", d, off)[0]

    def i32(off):
        return struct.unpack_from(end + "i", d, off)[0]

    def f32(off):
        return struct.unpack_from(end + "f", d, off)[0]

    def f64(off):
        return struct.unpack_from(end + "d", d, off)[0]

    def text(off, n):
        return d[off : off + n].split(b"\x00", 1)[0].decode("ascii", "replace").strip()

    comm_type = u16(_WD_COMM_TYPE)  # 0 = byte, 1 = word
    desc_len = i32(_WD_WAVE_DESCRIPTOR)
    data_off = (
        desc_len
        + i32(_WD_USER_TEXT)
        + i32(_WD_TRIGTIME_ARRAY)
        + i32(_WD_RIS_TIME_ARRAY)
        + i32(_WD_RES_ARRAY1)
    )
    nbytes = i32(_WD_WAVE_ARRAY_1)
    width = 2 if comm_type == 1 else 1
    data = d[data_off : data_off + nbytes]
    if len(data) < nbytes:
        raise ScopeError(f"waveform data truncated: expected {nbytes} bytes, got {len(data)}")
    count = nbytes // width
    raw = list(struct.unpack(f"{end}{count}{'h' if width == 2 else 'b'}", data[: count * width]))
    return {
        "comm_type": comm_type,
        "wave_array_count": i32(_WD_WAVE_ARRAY_COUNT),
        "sparsing_factor": max(1, i32(_WD_SPARSING_FACTOR)),
        "vertical_gain": f32(_WD_VERTICAL_GAIN),
        "vertical_offset": f32(_WD_VERTICAL_OFFSET),
        "horiz_interval": f32(_WD_HORIZ_INTERVAL),
        "horiz_offset": f64(_WD_HORIZ_OFFSET),
        "vertunit": text(_WD_VERTUNIT, 48),
        "horunit": text(_WD_HORUNIT, 48),
        "raw": raw,
    }


# --------------------------------------------------------------------------- driver


class LeCroyScope(Scope):
    driver_name = "lecroy"

    #: Parameter slots P1..P<measure_slots>. Most MAUI scopes have 8 (WaveSurfer 3000z: 6).
    measure_slots: int = 8
    #: Math traces F1..F<math_slots> (HDO6000 / WaveRunner: 8).
    math_slots: int = 8

    def __init__(
        self, transport: Transport, idn: Optional[str] = None, io_timeout: Optional[float] = None
    ):
        # restored after long operations; default: the timeout the transport was opened with
        if io_timeout is None:
            io_timeout = float(getattr(transport, "timeout", 10.0))
        self.io_timeout = io_timeout
        # replies without "C1:VDIV " style headers; must precede every query
        transport.write("COMM_HEADER OFF")
        if idn is not None:
            idn = _strip_reply(idn)
            if idn.upper().startswith("*IDN "):
                idn = idn[5:]
        super().__init__(transport, idn)
        self._run_mode = "Auto"  # mode that run() restores after stop/single
        self._triggered_latch = False
        self._pending_averages: Optional[int] = None

    @property
    def reserved_slot(self) -> int:
        """Parameter slot used by :meth:`measure` (never handed out by add_measurement)."""
        return self.measure_slots

    def _detect_channel_count(self) -> int:
        model = self._model.upper()
        if model.startswith("MDA"):
            return 8
        m = re.search(r"(\d{3,4})", model)
        if m and m.group(1)[-1] in "248":
            return int(m.group(1)[-1])
        return 4

    # ------------------------------------------------------------------ VBS plumbing

    def _vbs(self, statement: str) -> None:
        if "'" in statement:
            raise ScopeError("VBS statement must not contain a single quote")
        self.transport.write(f"VBS '{statement}'")

    def _set(self, path: str, value) -> None:
        self._vbs(f"app.{path} = {_vb_literal(value)}")

    def _get(self, path: str) -> str:
        return _strip_reply(self.transport.query(f"VBS? 'return=app.{path}'"))

    def _get_float(self, path: str) -> Optional[float]:
        return _to_float(self._get(path))

    def _get_bool(self, path: str) -> bool:
        return _to_bool(self._get(path))

    @staticmethod
    def _src(ch: int) -> str:
        return f"C{ch}"

    # ------------------------------------------------------------------ general

    def reset(self) -> None:
        self.transport.write("*RST")
        self.wait_complete()
        self._run_mode = "Auto"
        self._pending_averages = None

    def autoset(self) -> None:
        self._vbs("app.AutoSetup")
        self.wait_complete()

    def wait_complete(self, timeout: float = 10.0) -> None:
        self.transport.set_timeout(timeout + 2.0)
        try:
            idle = _strip_reply(
                self.transport.query(f"VBS? 'return=app.WaitUntilIdle({timeout:g})'")
            )
            self.transport.query("*OPC?")
        finally:
            self.transport.set_timeout(self.io_timeout)
        # WaitUntilIdle returns False while the scope waits for a trigger in Normal/Single
        # mode; the command itself completed (*OPC? answered), so that is not an error.
        del idle

    # ------------------------------------------------------------------ channels

    def configure_channel(self, channel: int, config: ChannelConfig) -> None:
        self._check_channel(channel)
        ch = f"Acquisition.C{channel}"
        if config.offset is not None and config.position is not None:
            raise ScopeError(
                "LeCroy has a single vertical offset (V); set offset or position, not both"
            )
        if config.enabled is not None:
            self._set(f"{ch}.View", config.enabled)
        if config.probe_attenuation is not None:
            # before VerScale: changing the probe factor rescales V/div
            self._set(f"{ch}.ProbeAttenuation", float(config.probe_attenuation))
        if config.coupling is not None or config.termination is not None:
            self._set(f"{ch}.Coupling", self._coupling_value(ch, config))
        if config.bandwidth_limit is not None:
            self._set(f"{ch}.BandwidthLimit", self._bandwidth_value(config.bandwidth_limit))
        if config.scale is not None:
            self._set(f"{ch}.VerScale", float(config.scale))
        if config.offset is not None:
            # MAUI adds VerOffset to the signal (centre of screen = -VerOffset, cf. WAVEDESC
            # value = gain * code - VERTICAL_OFFSET); the API offset is the centre voltage
            self._set(f"{ch}.VerOffset", -float(config.offset))
        if config.position is not None:
            scale = config.scale if config.scale is not None else self._get_float(f"{ch}.VerScale")
            if scale is None:
                raise ScopeError("could not read VerScale to convert position to offset")
            self._set(f"{ch}.VerOffset", float(config.position) * scale)
        if config.invert is not None:
            self._set(f"{ch}.Invert", config.invert)
        if config.label is not None:
            self._set(f"{ch}.LabelsText", config.label)
            self._set(f"{ch}.ViewLabels", bool(config.label))

    def _probe_owns_coupling(self, ch: str, current: str) -> bool:
        """True if a probe is on the input, so Coupling only takes DC / AC / Gnd.

        Probes such as the ADP305 replace the DC1M/AC1M/DC50 enum with "DC,Gnd,AC"
        (the probe decides the termination); "AC1M" etc. are then silently rejected.
        """
        cur = current.upper()
        if cur in ("DC", "AC"):
            return True
        if cur != "GND":
            return False
        # Gnd exists in both enums: ask for the allowed values
        allowed = {v.strip().upper() for v in self._get(f"{ch}.Coupling.Range").split(",")}
        return "DC1M" not in allowed and "DC" in allowed

    def _coupling_value(self, ch: str, config: ChannelConfig) -> str:
        coupling, term = config.coupling, config.termination
        if coupling == Coupling.GND:
            return CHANNEL_COUPLING_GND
        current = self._get(f"{ch}.Coupling")
        if self._probe_owns_coupling(ch, current):
            if term == Termination.FIFTY:
                raise UnsupportedFeature(
                    "a probe is connected to this input; its termination is fixed by the "
                    "probe (choices: DC, AC, Gnd)"
                )
            if coupling is None:  # termination-only change: nothing to do with a probe
                coupling = CHANNEL_COUPLING_REVERSE.get(current.upper(), (Coupling.DC, None))[0]
            return PROBE_COUPLING[coupling]
        if coupling is None or term is None:
            cur_c, cur_t = CHANNEL_COUPLING_REVERSE.get(
                current.upper(), (Coupling.DC, Termination.MEG)
            )
            if coupling is None:
                coupling = Coupling.DC if cur_c == Coupling.GND else cur_c
            if term is None:
                term = cur_t or Termination.MEG
        if coupling == Coupling.GND:
            return CHANNEL_COUPLING_GND
        try:
            return CHANNEL_COUPLING[(coupling, term)]
        except KeyError:
            raise UnsupportedFeature(
                f"LeCroy MAUI inputs have no {coupling.value.upper()} coupling with "
                f"{term.value} Ohm termination (choices: DC1M, AC1M, DC50, Gnd)"
            ) from None

    @staticmethod
    def _bandwidth_value(hz: float) -> str:
        for k, v in BANDWIDTH_LIMITS.items():
            if math.isclose(k, hz, rel_tol=1e-6, abs_tol=1.0):
                return v
        raise ScopeError(
            f"bandwidth limit {hz:g} Hz not available; choose one of "
            + ", ".join(f"{k:g}" for k in BANDWIDTH_LIMITS)
            + " (0 = full; the set actually available depends on the model)"
        )

    def get_channel(self, channel: int) -> ChannelConfig:
        self._check_channel(channel)
        ch = f"Acquisition.C{channel}"
        scale = self._get_float(f"{ch}.VerScale")
        offset = self._get_float(f"{ch}.VerOffset")
        coupling, term = CHANNEL_COUPLING_REVERSE.get(
            self._get(f"{ch}.Coupling").upper(), (None, None)
        )
        bw = parse_bandwidth(self._get(f"{ch}.BandwidthLimit"))
        label = self._get(f"{ch}.LabelsText")
        return ChannelConfig(
            enabled=self._get_bool(f"{ch}.View"),
            label=label,
            scale=scale,
            offset=(-offset + 0.0) if offset is not None else None,
            position=(offset / scale) if (offset is not None and scale) else None,
            coupling=coupling,
            termination=term,
            bandwidth_limit=bw,
            probe_attenuation=self._get_float(f"{ch}.ProbeAttenuation") or None,
            invert=self._get_bool(f"{ch}.Invert"),
        )

    # ------------------------------------------------------------------ trigger

    def _trigger_source_name(self) -> str:
        return self._get("Acquisition.Trigger.Source") or "C1"

    def _trigger_source_value(self, source) -> str:
        """API trigger source -> app.Acquisition.Trigger.Source value."""
        if isinstance(source, int):
            self._check_channel(source)
            return self._src(source)
        name = TRIGGER_SOURCES.get(source)
        if name is not None:
            allowed = {v.strip().upper() for v in self._get("Acquisition.Trigger.Source.Range").split(",")}
            if name.upper() in allowed:
                return name
        raise UnsupportedFeature(
            f"this scope has no {source.value} trigger source "
            f"(available: {self._get('Acquisition.Trigger.Source.Range')})"
        )

    def configure_trigger(self, config: TriggerConfig) -> None:
        trg = "Acquisition.Trigger"
        new_src = self._trigger_source_value(config.source) if config.source is not None else None
        if config.coupling == TriggerCoupling.NOISE_REJECT:
            raise UnsupportedFeature(
                "LeCroy MAUI has no noise-reject trigger coupling (use HFREJ/LFREJ or hysteresis)"
            )
        if new_src is not None:
            src = new_src
        elif any(v is not None for v in (config.level, config.slope, config.coupling)):
            src = self._trigger_source_name()
        else:
            src = None
        line = src is not None and src.upper() == "LINE"
        if line:
            if config.level is not None:
                raise UnsupportedFeature("the line (mains) trigger has no level")
            if config.coupling not in (None, TriggerCoupling.DC):
                raise UnsupportedFeature("the line (mains) trigger coupling is fixed to DC")
            if config.type not in (None, TriggerType.EDGE):
                raise UnsupportedFeature("the line (mains) trigger is an edge trigger only")
        if config.type is not None:
            self._set(f"{trg}.Type", TRIGGER_TYPES[config.type])
        elif line and new_src is not None:
            self._set(f"{trg}.Type", TRIGGER_TYPES[TriggerType.EDGE])
        if new_src is not None:
            self._set(f"{trg}.Source", new_src)
        if config.level is not None:
            self._set(f"{trg}.{src}.Level", float(config.level))
        if config.slope is not None:
            self._set(f"{trg}.{src}.Slope", TRIGGER_SLOPES[config.slope])
        if config.coupling is not None and not line:
            self._set(f"{trg}.{src}.Coupling", TRIGGER_COUPLINGS[config.coupling])
        if config.holdoff is not None:
            if config.holdoff == 0:
                self._set(f"{trg}.HoldoffType", "Off")
            else:
                self._set(f"{trg}.HoldoffType", "Time")
                self._set(f"{trg}.HoldoffTime", float(config.holdoff))
        if config.pulse_condition is not None:
            self._set(f"{trg}.Width.Condition", PULSE_CONDITIONS[config.pulse_condition])
        if config.pulse_width is not None:
            cond = config.pulse_condition
            if cond is None:
                cur = self._get(f"{trg}.Width.Condition").upper()
                cond = PulseCondition.GREATER_THAN if cur == "GREATERTHAN" else PulseCondition.LESS_THAN
            limit = "UpperValue" if cond == PulseCondition.LESS_THAN else "LowerValue"
            self._set(f"{trg}.Width.{limit}", float(config.pulse_width))
        if config.mode is not None:
            if config.mode != TriggerMode.SINGLE:
                self._run_mode = TRIGGER_MODES[config.mode]
            else:
                self._triggered_latch = False
                self._read_inr()  # clear the "new acquisition" bit before arming
            self._set("Acquisition.TriggerMode", TRIGGER_MODES[config.mode])

    def get_trigger(self) -> TriggerConfig:
        trg = "Acquisition.Trigger"
        ttype = TRIGGER_TYPES_REVERSE.get(self._get(f"{trg}.Type").upper())
        src_name = self._trigger_source_name()
        # analog channels and Ext have per-source Level/Slope/Coupling; Line only a Slope
        line = src_name.upper() == "LINE"
        has_src_obj = _channel_from_source(src_name) is not None or src_name.upper().startswith("EXT")
        slope = coupling = level = None
        if line:
            slope = {v.upper(): k for k, v in TRIGGER_SLOPES.items()}.get(
                self._get(f"{trg}.Line.Slope").upper()
            )
        if has_src_obj:
            slope = {v.upper(): k for k, v in TRIGGER_SLOPES.items()}.get(
                self._get(f"{trg}.{src_name}.Slope").upper()
            )
            coupling = {v.upper(): k for k, v in TRIGGER_COUPLINGS.items()}.get(
                self._get(f"{trg}.{src_name}.Coupling").upper()
            )
            level = self._get_float(f"{trg}.{src_name}.Level")
        mode_text = self._get("Acquisition.TriggerMode")
        mode = {v.upper(): k for k, v in TRIGGER_MODES.items()}.get(mode_text.upper())
        if mode in (TriggerMode.AUTO, TriggerMode.NORMAL):
            self._run_mode = TRIGGER_MODES[mode]
        holdoff_type = self._get(f"{trg}.HoldoffType").upper()
        holdoff = (
            0.0 if holdoff_type == "OFF"
            else self._get_float(f"{trg}.HoldoffTime") if holdoff_type == "TIME"
            else None
        )
        cond = width = None
        if ttype == TriggerType.PULSE_WIDTH:
            cond = {v.upper(): k for k, v in PULSE_CONDITIONS.items()}.get(
                self._get(f"{trg}.Width.Condition").upper()
            )
            if cond is not None:
                limit = "UpperValue" if cond == PulseCondition.LESS_THAN else "LowerValue"
                width = self._get_float(f"{trg}.Width.{limit}")
        return TriggerConfig(
            type=ttype,
            source=_channel_from_source(src_name) or TRIGGER_SOURCES_REVERSE.get(src_name.upper()),
            level=level,
            slope=slope,
            coupling=coupling,
            mode=mode,
            holdoff=holdoff,
            pulse_condition=cond,
            pulse_width=width if width and width > 0 else None,
        )

    def force_trigger(self) -> None:
        self.transport.write("FRTR")

    # ------------------------------------------------------------------ timebase

    def configure_timebase(self, config: TimebaseConfig) -> None:
        hor = "Acquisition.Horizontal"
        if config.position is not None and config.delay is not None:
            # accept a read-back TimebaseConfig as long as both describe the same offset
            scale = config.scale if config.scale is not None else self._get_float(f"{hor}.HorScale")
            from_pos = (float(config.position) - 50.0) / 100.0 * HOR_DIVISIONS * (scale or 0.0)
            if not scale or abs(from_pos + float(config.delay)) > 1e-3 * HOR_DIVISIONS * scale:
                raise ScopeError(
                    "LeCroy has a single horizontal offset; set position or delay, not both"
                )
            config = config.model_copy(update={"position": None})
        if config.scale is not None:
            self._set(f"{hor}.HorScale", float(config.scale))
        if config.delay is not None:
            # HorOffset > 0 moves the trigger point right (pre-trigger), so the time at
            # screen centre - the API's "delay" - is -HorOffset.
            self._set(f"{hor}.HorOffset", -float(config.delay))
        if config.position is not None:
            scale = config.scale if config.scale is not None else self._get_float(f"{hor}.HorScale")
            if scale is None:
                raise ScopeError("could not read HorScale to convert position to HorOffset")
            offset = (float(config.position) - 50.0) / 100.0 * HOR_DIVISIONS * scale
            self._set(f"{hor}.HorOffset", offset)

    def get_timebase(self) -> TimebaseConfig:
        hor = "Acquisition.Horizontal"
        scale = self._get_float(f"{hor}.HorScale")
        offset = self._get_float(f"{hor}.HorOffset")
        position = None
        if scale and offset is not None:
            position = 50.0 + offset / (HOR_DIVISIONS * scale) * 100.0
        return TimebaseConfig(
            scale=scale,
            position=position,
            delay=(-offset + 0.0) if offset is not None else None,
        )

    # ------------------------------------------------------------------ acquisition

    def _all_channels(self):
        return range(1, self.num_channels + 1)

    def _current_mode(self) -> tuple[AcquisitionMode, int]:
        sweeps = int(self._get_float("Acquisition.C1.AverageSweeps") or 1)
        if sweeps > 1:
            return AcquisitionMode.AVERAGE, sweeps
        if self._get("Acquisition.C1.EnhanceResType").upper() not in ("NONE", ""):
            return AcquisitionMode.HIGH_RES, sweeps
        return AcquisitionMode.SAMPLE, sweeps

    def configure_acquisition(self, config: AcquisitionConfig) -> None:
        hor = "Acquisition.Horizontal"
        if config.record_length is not None and config.sample_rate is not None:
            raise ScopeError(
                "LeCroy SmartMemory fixes either the record length or the sample rate; "
                "set record_length or sample_rate, not both"
            )
        mode = config.mode
        if mode == AcquisitionMode.PEAK_DETECT:
            raise UnsupportedFeature("LeCroy MAUI scopes have no peak-detect acquisition mode")
        if mode is None and config.averages is not None:
            cur, _ = self._current_mode()
            if cur == AcquisitionMode.AVERAGE:
                mode = AcquisitionMode.AVERAGE
            else:
                self._pending_averages = config.averages  # applied when averaging starts
        if mode is not None:
            if mode == AcquisitionMode.AVERAGE:
                n = config.averages or self._pending_averages or DEFAULT_AVERAGES
                self._pending_averages = None
                sweeps, eres = n, "None"
            elif mode == AcquisitionMode.HIGH_RES:
                sweeps, eres = 1, HIGH_RES_ERES
            else:
                sweeps, eres = 1, "None"
            for ch in self._all_channels():
                self._set(f"Acquisition.C{ch}.AverageSweeps", sweeps)
                self._set(f"Acquisition.C{ch}.EnhanceResType", eres)
        if config.record_length is not None:
            self._set(f"{hor}.SmartMemory", "SetMaximumMemory")
            self._set(f"{hor}.MaxSamples", int(config.record_length))
        if config.sample_rate is not None:
            self._set(f"{hor}.SmartMemory", "FixedSampleRate")
            self._set(f"{hor}.SamplingRate", float(config.sample_rate))

    def get_acquisition(self) -> AcquisitionConfig:
        hor = "Acquisition.Horizontal"
        mode, sweeps = self._current_mode()
        averages = sweeps if sweeps >= 2 else self._pending_averages
        npts = self._get_float(f"{hor}.NumPoints")
        return AcquisitionConfig(
            mode=mode,
            averages=averages,
            record_length=int(npts) if npts else None,
            sample_rate=self._get_float(f"{hor}.SamplingRate") or None,
        )

    # ------------------------------------------------------------------ run control

    def run(self) -> None:
        self._set("Acquisition.TriggerMode", self._run_mode)

    def stop(self) -> None:
        self._remember_run_mode()
        self._set("Acquisition.TriggerMode", "Stopped")

    def single(self) -> None:
        self._remember_run_mode()
        self._triggered_latch = False
        self._read_inr()  # reading INR clears it
        self._set("Acquisition.TriggerMode", "Single")

    def _remember_run_mode(self) -> None:
        cur = self._get("Acquisition.TriggerMode")
        if cur.upper() in ("AUTO", "NORMAL"):
            self._run_mode = cur.capitalize()

    def get_run_state(self) -> RunState:
        text = self._get("Acquisition.TriggerMode").upper()
        try:
            return RUN_STATES[text]
        except KeyError:
            raise ScopeError(f"unexpected TriggerMode {text!r}") from None

    def _read_inr(self) -> int:
        try:
            return int(float(_strip_reply(self.transport.query("INR?"))))
        except ValueError:
            return 0

    def is_triggered(self) -> bool:
        # INR bit 0: "a new signal has been acquired". Reading INR clears it, so latch.
        if not self._triggered_latch and self._read_inr() & 1:
            self._triggered_latch = True
        return self._triggered_latch

    # ------------------------------------------------------------------ measurements

    def _validate_measurement(self, type: MeasurementType, source: int, source2: Optional[int]):
        self._check_channel(source)
        if type in TWO_SOURCE_MEASUREMENTS:
            if source2 is None:
                raise ScopeError(f"{type.value} needs source2")
        if source2 is not None:
            self._check_channel(source2)
        if type not in MEASUREMENT_PARAMS:
            raise UnsupportedFeature(f"measurement {type.value} not supported on LeCroy")

    def _define_param(self, slot: int, type: MeasurementType, source: int, source2: Optional[int]):
        p = f"Measure.P{slot}"
        self._set(f"{p}.ParamEngine", MEASUREMENT_PARAMS[type])
        self._set(f"{p}.Source1", self._src(source))
        if source2 is not None:
            self._set(f"{p}.Source2", self._src(source2))
        self._set(f"{p}.View", True)

    def _read_value(self, slot: int) -> Optional[float]:
        res = f"Measure.P{slot}.Out.Result"
        value = _to_float(self._get(f"{res}.Value"))
        if value is None:
            return None
        status = self._get(f"{res}.Status")
        if _to_float(status) in (None, 0.0):
            return value
        # non-zero status: some flags are only warnings, so look at the description
        desc = self._get(f"{res}.StatusDescription").lower()
        if any(w in desc for w in INVALID_STATUS_WORDS):
            return None
        return value

    def measure(self, type: MeasurementType, source: int, source2: Optional[int] = None) -> MeasurementResult:
        self._validate_measurement(type, source, source2)
        slot = self.reserved_slot
        self._set("Measure.MeasureMode", "MyMeasure")
        self._define_param(slot, type, source, source2)
        try:
            # the new parameter is computed on the last acquisition, also when stopped
            self.transport.query("VBS? 'return=app.WaitUntilIdle(5)'")
            value = self._read_value(slot)
        finally:
            self._set(f"Measure.P{slot}.View", False)
            self._set(f"Measure.P{slot}.ParamEngine", PARAM_NULL)
        return MeasurementResult(
            type=type, source=source, source2=source2, value=value, unit=MEASUREMENT_UNITS[type]
        )

    def add_measurement(self, type: MeasurementType, source: int, source2: Optional[int] = None) -> int:
        self._validate_measurement(type, source, source2)
        for slot in range(1, self.reserved_slot):
            p = f"Measure.P{slot}"
            if not self._get_bool(f"{p}.View") or self._get(f"{p}.ParamEngine").upper() == PARAM_NULL.upper():
                break
        else:
            raise ScopeError(
                f"all measurement slots P1..P{self.reserved_slot - 1} are in use "
                f"(P{self.reserved_slot} is reserved for one-shot measure())"
            )
        self._set("Measure.MeasureMode", "MyMeasure")
        self._set("Measure.StatsOn", True)
        self._define_param(slot, type, source, source2)
        return slot

    def get_measurements(self) -> list[MeasurementResult]:
        out = []
        for slot in range(1, self.reserved_slot):
            p = f"Measure.P{slot}"
            if not self._get_bool(f"{p}.View"):
                continue
            mtype = MEASUREMENT_PARAMS_REVERSE.get(self._get(f"{p}.ParamEngine").upper())
            if mtype is None:
                continue  # empty slot or a parameter the API has no type for
            source = _channel_from_source(self._get(f"{p}.Source1"))
            if source is None:
                continue  # measuring a math/memory trace
            source2 = (
                _channel_from_source(self._get(f"{p}.Source2"))
                if mtype in TWO_SOURCE_MEASUREMENTS else None
            )
            num = self._get_float(f"{p}.num.Result.Value")
            out.append(
                MeasurementResult(
                    type=mtype,
                    source=source,
                    source2=source2,
                    value=self._read_value(slot),
                    unit=MEASUREMENT_UNITS[mtype],
                    mean=self._get_float(f"{p}.mean.Result.Value"),
                    minimum=self._get_float(f"{p}.min.Result.Value"),
                    maximum=self._get_float(f"{p}.max.Result.Value"),
                    std_dev=self._get_float(f"{p}.sdev.Result.Value"),
                    count=int(num) if num is not None else None,
                )
            )
        return out

    def clear_measurements(self) -> None:
        self._vbs("app.Measure.ClearAll")
        self._vbs("app.Measure.ClearSweeps")

    # ------------------------------------------------------------------ waveform data

    def get_waveform(self, channel: int, max_points: Optional[int] = None) -> Waveform:
        self._check_channel(channel)
        return self._read_trace(f"C{channel}", channel, max_points)

    def _read_trace(self, trace: str, number: int, max_points: Optional[int]) -> Waveform:
        """Binary transfer of trace ``trace`` ("C1", "F2", ...)."""
        self.transport.write("COMM_FORMAT DEF9,WORD,BIN")
        self.transport.write("COMM_ORDER LO")
        sparsing = 0
        if max_points:
            total = int(self._get_float("Acquisition.Horizontal.NumPoints") or 0)
            if total > max_points:
                sparsing = math.ceil(total / max_points)
            self.transport.write(f"WAVEFORM_SETUP SP,{sparsing},NP,{max_points},FP,0,SN,0")
        else:
            self.transport.write("WAVEFORM_SETUP SP,0,NP,0,FP,0,SN,0")
        block = self.transport.query_binary(f"{trace}:WAVEFORM? ALL")
        wd = parse_wavedesc(block)
        if not wd["raw"]:
            raise ScopeError(f"{trace} has no waveform data (is it enabled and acquired?)")
        gain, off = wd["vertical_gain"], wd["vertical_offset"]
        y = [gain * r - off for r in wd["raw"]]
        if max_points:
            y = y[:max_points]
        dx = wd["horiz_interval"]
        if sparsing > 1:
            # sparsed transfers keep the acquisition's HORIZ_INTERVAL in the descriptor
            dx *= wd["sparsing_factor"]
        return Waveform(
            channel=number,
            x0=wd["horiz_offset"],
            dx=dx,
            y=y,
            unit_x=wd["horunit"] or "s",
            unit_y=wd["vertunit"] or "V",
            source=trace,
        )

    # ------------------------------------------------------------------ math traces

    def _math_source(self, name: str, slot: int) -> str:
        m = _MATH_SOURCE.fullmatch(name.strip().upper())
        if not m:
            raise ScopeError(f"math source {name!r} is not a trace name like C1, F2, M1 or Z1")
        kind, n = m.group(1), int(m.group(2))
        if kind == "C":
            self._check_channel(n)
        elif kind == "F":
            if not 1 <= n <= self.math_slots:
                raise ScopeError(f"math trace F{n} out of range F1..F{self.math_slots}")
            if n == slot:
                raise ScopeError(f"F{slot} cannot use itself as a source")
        return f"{kind}{n}"

    def _math_operation(self, f: str) -> Optional[MathOperation]:
        if self._get(f"{f}.MathMode").upper() != MATH_MODE_SINGLE.upper():
            return None  # dual operator / graphing / web edit: not representable
        return MATH_OPERATORS_REVERSE.get(self._get(f"{f}.Operator1").upper())

    def configure_math(self, slot: int, config: MathConfig) -> None:
        self._check_math_slot(slot)
        f = f"Math.F{slot}"
        op = config.operation
        if op is not None and op not in MATH_OPERATORS:
            raise UnsupportedFeature(f"math operation {op.value} not supported on LeCroy")
        src1 = self._math_source(config.source1, slot) if config.source1 is not None else None
        src2 = self._math_source(config.source2, slot) if config.source2 is not None else None
        if op in TWO_SOURCE_MATH and src2 is None:
            if not _MATH_SOURCE.fullmatch(self._get(f"{f}.Source2").upper()):
                raise ScopeError(f"{op.value} needs source2")
        rescale = config.rescale_gain is not None or config.rescale_offset is not None
        effective = op
        if op is None and (config.averages is not None or rescale):
            effective = self._math_operation(f)
        if config.averages is not None and effective != MathOperation.AVERAGE:
            raise ScopeError("averages only applies to operation=average")
        if rescale and effective != MathOperation.RESCALE:
            raise ScopeError("rescale_gain / rescale_offset only apply to operation=rescale")

        if op is not None:
            self._set(f"{f}.MathMode", MATH_MODE_SINGLE)
        if src1 is not None:
            self._set(f"{f}.Source1", src1)
        if src2 is not None:
            self._set(f"{f}.Source2", src2)
        if op is not None:
            self._set(f"{f}.Operator1", MATH_OPERATORS[op])
        if config.averages is not None:
            self._set(f"{f}.Operator1Setup.Sweeps", int(config.averages))
        if config.rescale_gain is not None:
            self._set(f"{f}.Operator1Setup.Multiplier", float(config.rescale_gain))
        if config.rescale_offset is not None:
            self._set(f"{f}.Operator1Setup.Adder", float(config.rescale_offset))
        if config.label is not None:
            self._set(f"{f}.LabelsText", config.label)
            self._set(f"{f}.ViewLabels", bool(config.label))
        if config.scale is not None or config.offset is not None:
            self._set(f"{f}.Zoom.VariableVerZoom", True)  # any scale, not only 1-2-5 steps
        if config.scale is not None:
            self._set(f"{f}.Zoom.VerScale", float(config.scale))
        if config.offset is not None:
            self._set(f"{f}.Zoom.VerCenter", float(config.offset))
        if config.enabled is not None:
            self._set(f"{f}.View", config.enabled)  # last: the trace is complete when shown

    def get_math(self, slot: int) -> MathConfig:
        self._check_math_slot(slot)
        f = f"Math.F{slot}"
        op = self._math_operation(f)
        src2 = self._get(f"{f}.Source2") if op in TWO_SOURCE_MATH else None
        rescale = op == MathOperation.RESCALE
        sweeps = self._get_float(f"{f}.Operator1Setup.Sweeps") if op == MathOperation.AVERAGE else None
        return MathConfig(
            enabled=self._get_bool(f"{f}.View"),
            operation=op,
            source1=self._get(f"{f}.Source1") or None,
            source2=src2 or None,
            label=self._get(f"{f}.LabelsText"),
            scale=self._get_float(f"{f}.Zoom.VerScale") or None,
            offset=self._get_float(f"{f}.Zoom.VerCenter"),
            rescale_gain=self._get_float(f"{f}.Operator1Setup.Multiplier") if rescale else None,
            rescale_offset=self._get_float(f"{f}.Operator1Setup.Adder") if rescale else None,
            averages=int(sweeps) if sweeps else None,
            equation=self._get(f"{f}.Equation") or None,
        )

    def get_math_waveform(self, slot: int, max_points: Optional[int] = None) -> Waveform:
        self._check_math_slot(slot)
        return self._read_trace(f"F{slot}", slot, max_points)

    # ------------------------------------------------------------------ screenshots

    def _hardcopy_port(self) -> str:
        res = str(getattr(self.transport, "resource", "")).upper()
        if res.startswith("USB"):
            return "USB"
        if res.startswith("GPIB"):
            return "GPIB"
        return "NET"

    def screenshot(self, fmt: ImageFormat = ImageFormat.PNG) -> bytes:
        dev = SCREENSHOT_FORMATS.get(fmt)
        if dev is None:
            raise UnsupportedFeature(f"screenshot format {fmt} not supported on LeCroy")
        self.transport.write(
            f"HARDCOPY_SETUP DEV,{dev},FORMAT,LANDSCAPE,BCKG,BLACK,DEST,REMOTE,"
            f"PORT,{self._hardcopy_port()},AREA,DSOWINDOW"
        )
        # SCDP answers with the raw image file (no IEEE 488.2 block header)
        read_raw = getattr(self.transport, "read_raw", None)
        if callable(read_raw):
            self.transport.write("SCREEN_DUMP")
            data = read_raw()
        else:
            data = self.transport.query_binary("SCREEN_DUMP")
        if data[:1] == b"#" and data[1:2].isdigit():
            data = parse_ieee_block(data)
        magic = _IMAGE_MAGIC[fmt]
        idx = data.find(magic)
        if idx < 0:
            raise ScopeError(f"screen dump is not a {fmt.value.upper()} image")
        return data[idx:]

    # ------------------------------------------------------------------ setups

    def get_setup(self) -> bytes:
        data = self.transport.query_binary("PANEL_SETUP?")
        if not data:
            raise ScopeError("scope returned an empty panel setup")
        return data

    def set_setup(self, data: bytes) -> None:
        if not data:
            raise ScopeError("empty setup blob")
        n = str(len(data))
        # MAUI panel setups are VBScript text, so a latin-1 round trip is lossless
        self.transport.write(f"PANEL_SETUP #{len(n)}{n}" + data.decode("latin-1"))
        self.wait_complete()

    def _check_slot(self, slot: int) -> None:
        if slot not in SETUP_SLOTS:
            raise ScopeError(
                f"setup slot {slot} out of range {SETUP_SLOTS.start}..{SETUP_SLOTS.stop - 1}"
            )

    def save_setup_slot(self, slot: int) -> None:
        self._check_slot(slot)
        self.transport.write(f"*SAV {slot}")
        self.wait_complete()

    def recall_setup_slot(self, slot: int) -> None:
        self._check_slot(slot)
        self.transport.write(f"*RCL {slot}")
        self.wait_complete()

    # ------------------------------------------------------------------ errors

    def get_errors(self) -> list[str]:
        errors = []
        for cmd, table in (("CMR?", CMR_ERRORS), ("EXR?", EXR_ERRORS)):
            try:
                code = int(float(_strip_reply(self.transport.query(cmd))))
            except ValueError:
                continue
            if code:
                errors.append(f"{cmd[:-1]} {code}: {table.get(code, 'see remote control manual')}")
        return errors
