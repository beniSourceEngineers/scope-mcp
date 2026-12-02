"""Tektronix TDS3000 / TDS3000B / TDS3000C series (TDS3012..TDS3064, e.g. TDS3044B).

Source of truth: *TDS3000, TDS3000B, and TDS3000C Series Programmer Manual*
(071-0381-03). The TDS3000 predates the MSO/DPO "legacy" command set handled by
:class:`~scopemcp.drivers.tektronix.TektronixScope` and differs from it in many places:

* connection: Ethernet is VXI-11 only (``TCPIP0::<ip>::inst0::INSTR``, needs a VISA
  such as pyvisa-py); there is no raw SCPI socket. GPIB/RS-232 with a TDS3GM/TDS3GV module.
* channels: ``CH<x>:IMPedance`` (not TERmination), ``CH<x>:PRObe`` is the probe
  *attenuation* (10 for a 10x probe; the manual says gain, but a TDS3044B v3.36 scales
  V/div by 10 after ``CH3:PRObe 10``), bandwidth limit is ``TWEnty`` / ``ONEFifty`` / ``FULl``, and
  there are no channel labels.
* trigger: one ``TRIGger:A:LEVel`` for all sources; pulse width lives under
  ``TRIGger:A:PULse:...`` (``CLAss WIDth``); edge slope is rising or falling only; the
  EXT / EXT10 input exists on 2-channel models only.
* horizontal: ``HORizontal:MAIn:SCAle``, trigger position ``HORizontal:TRIGger:POSition``
  (percent), ``HORizontal:DELay:STATE``, record length 500 or 10000.
* waveform transfer: ``DATa:WIDth`` and ``WFMPre:...`` (not WFMOutpre).
* one math trace (``MATH``), exposed as F1: dual-waveform math (+ - * /), FFT with the
  TDS3FFT or TDS3AAM module, a few advanced-math expressions with TDS3AAM.
* screen dump: ``HARDCopy STARt`` to the remote port, PNG or color BMP.

Measurement statistics (``MEASUrement:MEAS<x>:MEAN?`` ...) need the TDS3AAM module;
installed modules are listed in ``*IDN?``.
"""

from __future__ import annotations

import math
import re
import struct
from typing import Optional

from ..base import ScopeError, UnsupportedFeature
from ..models import (
    MEASUREMENT_UNITS,
    TWO_SOURCE_MATH,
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
    Termination,
    TimebaseConfig,
    TriggerConfig,
    TriggerCoupling,
    TriggerMode,
    TriggerSlope,
    TriggerSource,
    TriggerType,
    Waveform,
)
from .tektronix import (
    LEGACY,
    MEAS_TYPE_MAP,
    TRIGGER_MODE_MAP,
    TektronixScope,
    _bool,
    _channel_from,
    _float,
    _mnemonic_matches,
    _reverse,
    _trim_image,
    _unquote,
    _value,
)

TDS3000 = "tds3000"

COUPLING_MAP: dict[Coupling, str] = {Coupling.DC: "DC", Coupling.AC: "AC", Coupling.GND: "GND"}
IMPEDANCE_MAP: dict[Termination, str] = {Termination.FIFTY: "FIFty", Termination.MEG: "MEG"}

#: bandwidth limit in Hz (0 = full) -> CH<x>:BANdwidth. ONEFifty is not on every model.
BANDWIDTH_MAP: dict[float, str] = {0.0: "FULl", 20e6: "TWEnty", 150e6: "ONEFifty"}

TRIGGER_TYPE_MAP: dict[TriggerType, str] = {TriggerType.EDGE: "EDGe", TriggerType.PULSE_WIDTH: "PULse"}
TRIGGER_SLOPE_MAP: dict[TriggerSlope, str] = {TriggerSlope.RISING: "RISe", TriggerSlope.FALLING: "FALL"}
PULSE_POLARITY_MAP: dict[TriggerSlope, str] = {
    TriggerSlope.RISING: "POSITIVe",
    TriggerSlope.FALLING: "NEGAtive",
}
PULSE_CONDITION_MAP: dict[PulseCondition, str] = {
    PulseCondition.LESS_THAN: "LESSThan",
    PulseCondition.GREATER_THAN: "MOREThan",
}
#: AC is accepted by the scope but stored (and read back) as LFRej, so it is left out
TRIGGER_COUPLING_MAP: dict[TriggerCoupling, str] = {
    TriggerCoupling.DC: "DC",
    TriggerCoupling.HF_REJECT: "HFRej",
    TriggerCoupling.LF_REJECT: "LFRej",
    TriggerCoupling.NOISE_REJECT: "NOISErej",
}
#: EXT / EXT10 exist on 2-channel models only
EXT_TRIGGER_SOURCES: dict[TriggerSource, str] = {
    TriggerSource.EXT: "EXT",
    TriggerSource.EXT10: "EXT10",
}

ACQ_MODE_MAP: dict[AcquisitionMode, str] = {
    AcquisitionMode.SAMPLE: "SAMple",
    AcquisitionMode.PEAK_DETECT: "PEAKdetect",
    AcquisitionMode.AVERAGE: "AVErage",
}
RECORD_LENGTHS = (500, 10000)

#: HARDCopy:FORMat per image format (no JPEG on the TDS3000)
IMAGE_FORMAT_MAP: dict[ImageFormat, str] = {ImageFormat.PNG: "PNG", ImageFormat.BMP: "BMPColor"}

MEAS_SLOTS = 4  # MEAS1..MEAS4

#: dual-waveform math operators
DUAL_OPERATORS: dict[MathOperation, str] = {
    MathOperation.ADD: "+",
    MathOperation.SUBTRACT: "-",
    MathOperation.MULTIPLY: "*",
    MathOperation.DIVIDE: "/",
}
#: single-source advanced math (TDS3AAM), "{a}" = source
ADVANCED_TEMPLATES: dict[MathOperation, str] = {
    MathOperation.NEGATE: "-{a}",
    MathOperation.SQUARE: "{a}*{a}",
    MathOperation.RECIPROCAL: "1/{a}",
    MathOperation.INTEGRAL: "INTG({a})",
    MathOperation.DERIVATIVE: "DIFF({a})",
}

_MODEL_RE = re.compile(r"^TDS\s*3(\d)(\d)(\d)([A-Z]?)$")
_SOURCE_RE = re.compile(r"\s*(CH|C|REF|R)(\d)\s*", re.IGNORECASE)


def is_tds3000(model: str) -> bool:
    """'TDS 3044B', 'TDS3054C', 'TDS 3012' -> True."""
    return bool(_MODEL_RE.match(model.strip().upper()))


def tds3000_channels(model: str) -> int:
    """Last digit of the model number: TDS 3044B -> 4, TDS 3012B -> 2."""
    m = _MODEL_RE.match(model.strip().upper())
    return int(m.group(3)) if m and m.group(3) in "24" else 4


def _split_commands(text: str) -> list[str]:
    """Split a SCPI message at ';' outside quoted strings."""
    out, cur, quote = [], [], None
    for ch in text:
        if quote:
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch == ";":
            out.append("".join(cur).strip())
            cur = []
            continue
        cur.append(ch)
    out.append("".join(cur).strip())
    return [c for c in out if c]


def absolute_commands(text: str) -> list[str]:
    """':CH1:SCALE 1;POSITION 0;:HEADER 1' -> [':CH1:SCALE 1', ':CH1:POSITION 0', ':HEADER 1'].

    SCPI resolves a header without a leading ':' relative to the path of the previous
    command (its header up to the last ':'); common commands (*xxx) leave the path alone.
    """
    out, path = [], ":"
    for cmd in _split_commands(text):
        if cmd.startswith("*"):
            out.append(cmd)
            continue
        full = cmd if cmd.startswith(":") else path + cmd
        header = full.split(" ", 1)[0].rstrip("?")
        path = header[: header.rfind(":") + 1]
        out.append(full)
    return out


def _scope_source(name: str, channels: int) -> str:
    """API trace name -> TDS source: 'C1' -> 'CH1', 'REF2' / 'R2' -> 'REF2'."""
    m = _SOURCE_RE.fullmatch(name)
    if not m:
        raise ScopeError(f"math source {name!r} must be C1..C{channels} or REF1..REF4")
    kind, n = m.group(1).upper(), int(m.group(2))
    if kind in ("CH", "C"):
        if not 1 <= n <= channels:
            raise ScopeError(f"math source {name!r}: channel out of range 1..{channels}")
        return f"CH{n}"
    if not 1 <= n <= 4:
        raise ScopeError(f"math source {name!r}: reference out of range 1..4")
    return f"REF{n}"


def _api_source(src: str) -> str:
    """TDS source -> API trace name: 'CH1' -> 'C1', 'REF2' -> 'REF2'."""
    s = src.strip().upper()
    return f"C{s[2:]}" if s.startswith("CH") else s


class TDS3000Scope(TektronixScope):
    """TDS3000 / TDS3000B / TDS3000C. Inherits run control, setups, errors and the
    immediate measurement from :class:`TektronixScope` and overrides everything else."""

    driver_name = "tektronix"
    math_slots = 1  # the single MATH waveform, as F1

    def __init__(self, transport, idn: Optional[str] = None):
        super().__init__(transport, idn)
        # the shared legacy maps (measurement types, trigger mode) apply as they are
        self.family = LEGACY
        self.series = TDS3000

    def _detect_channel_count(self) -> int:
        return tds3000_channels(self._model)

    # application modules are listed in *IDN?, e.g. "... FV:v3.41 TDS3FFT:v1.00 TDS3TRG:v1.00"
    def _has_module(self, name: str) -> bool:
        return name.upper() in self._idn.upper()

    @property
    def _has_fft(self) -> bool:
        return self._has_module("TDS3FFT") or self._has_module("TDS3AAM")

    @property
    def _has_advanced_math(self) -> bool:
        return self._has_module("TDS3AAM")

    @property
    def _legacy_meas_slots(self) -> int:
        return MEAS_SLOTS

    # ------------------------------------------------------------------ channels

    def configure_channel(self, channel: int, config: ChannelConfig) -> None:
        self._check_channel(channel)
        c = f"CH{channel}"
        if config.label:
            raise UnsupportedFeature(f"{self._model}: channels have no labels")
        bw = None
        if config.bandwidth_limit is not None:
            bw = BANDWIDTH_MAP.get(float(config.bandwidth_limit))
            if bw is None:
                raise UnsupportedFeature(
                    f"{self._model}: bandwidth limit must be full (0), 20 MHz or 150 MHz"
                )
        if config.enabled is not None:
            self._w(f"SELect:{c} {'ON' if config.enabled else 'OFF'}")
        if config.probe_attenuation is not None:
            self._w(f"{c}:PRObe {config.probe_attenuation:.6g}")
        if config.coupling is not None:
            self._w(f"{c}:COUPling {COUPLING_MAP[config.coupling]}")
        if config.termination is not None:
            self._w(f"{c}:IMPedance {IMPEDANCE_MAP[config.termination]}")
        if bw is not None:
            self._w(f"{c}:BANdwidth {bw}")
        if config.scale is not None:
            self._w(f"{c}:SCAle {config.scale:.6g}")
        if config.offset is not None:
            self._w(f"{c}:OFFSet {config.offset:.6g}")
        if config.position is not None:
            self._w(f"{c}:POSition {config.position:.6g}")
        if config.invert is not None:
            self._w(f"{c}:INVert {'ON' if config.invert else 'OFF'}")

    def get_channel(self, channel: int) -> ChannelConfig:
        self._check_channel(channel)
        c = f"CH{channel}"
        atten = _float(self._q(f"{c}:PRObe?"))
        return ChannelConfig(
            enabled=_bool(self._q(f"SELect:{c}?")),
            scale=_float(self._q(f"{c}:SCAle?")),
            offset=_float(self._q(f"{c}:OFFSet?")),
            position=_float(self._q(f"{c}:POSition?")),
            coupling=_reverse(COUPLING_MAP, self._q(f"{c}:COUPling?")),
            termination=_reverse(IMPEDANCE_MAP, self._q(f"{c}:IMPedance?")),
            bandwidth_limit=_reverse(BANDWIDTH_MAP, self._q(f"{c}:BANdwidth?")),
            probe_attenuation=atten if atten > 0 else 1.0,
            invert=_bool(self._q(f"{c}:INVert?")),
        )

    # ------------------------------------------------------------------ trigger

    def _current_trigger_type(self) -> Optional[TriggerType]:
        t = _reverse(TRIGGER_TYPE_MAP, self._q("TRIGger:A:TYPe?"))
        if t == TriggerType.PULSE_WIDTH and not _mnemonic_matches(
            self._q("TRIGger:A:PULse:CLAss?"), "WIDth"
        ):
            return None  # runt / slew rate
        return t

    def _trigger_source_value(self, source) -> str:
        if isinstance(source, int):
            self._check_channel(source)
            return f"CH{source}"
        if source == TriggerSource.LINE:
            return "LINE"
        if source in EXT_TRIGGER_SOURCES:
            if self.num_channels != 2:
                raise UnsupportedFeature(
                    f"{self._model}: the external trigger input exists on 2-channel models only"
                )
            return EXT_TRIGGER_SOURCES[source]
        raise UnsupportedFeature(f"trigger source {source.value} not supported on the TDS3000")

    def configure_trigger(self, config: TriggerConfig) -> None:
        src_value = None if config.source is None else self._trigger_source_value(config.source)
        if config.coupling is not None and config.coupling not in TRIGGER_COUPLING_MAP:
            raise UnsupportedFeature(
                f"{self._model}: trigger coupling {config.coupling.value!r} not available "
                f"(supported: {', '.join(k.value for k in TRIGGER_COUPLING_MAP)})"
            )
        if config.level is not None and config.source == TriggerSource.LINE:
            raise UnsupportedFeature("the line trigger has no level")

        if config.type is not None:
            ttype = config.type
        elif any(
            v is not None
            for v in (config.source, config.slope, config.pulse_condition, config.pulse_width)
        ):
            ttype = self._current_trigger_type()
        else:
            ttype = None
        pulse = ttype == TriggerType.PULSE_WIDTH
        if config.slope is not None:
            valid = PULSE_POLARITY_MAP if pulse else TRIGGER_SLOPE_MAP
            if config.slope not in valid:
                raise UnsupportedFeature(f"{self._model}: trigger slope must be rising or falling")
        if (config.pulse_condition is not None or config.pulse_width is not None) and not pulse:
            raise ScopeError("pulse_condition/pulse_width need trigger type pulse_width")

        if config.type is not None:
            self._w(f"TRIGger:A:TYPe {TRIGGER_TYPE_MAP[config.type]}")
            if pulse:
                self._w("TRIGger:A:PULse:CLAss WIDth")
        sub = "PULse" if pulse else "EDGe"
        if src_value is not None:
            self._w(f"TRIGger:A:{sub}:SOUrce {src_value}")
        if config.level is not None:
            self._w(f"TRIGger:A:LEVel {config.level:.6g}")
        if config.slope is not None:
            if pulse:
                self._w(f"TRIGger:A:PULse:WIDth:POLarity {PULSE_POLARITY_MAP[config.slope]}")
            else:
                self._w(f"TRIGger:A:EDGe:SLOpe {TRIGGER_SLOPE_MAP[config.slope]}")
        if config.coupling is not None:
            self._w(f"TRIGger:A:EDGe:COUPling {TRIGGER_COUPLING_MAP[config.coupling]}")
        if config.holdoff is not None:
            self._w(f"TRIGger:A:HOLdoff:TIMe {config.holdoff:.6g}")
        if config.pulse_condition is not None:
            self._w(f"TRIGger:A:PULse:WIDth:WHEn {PULSE_CONDITION_MAP[config.pulse_condition]}")
        if config.pulse_width is not None:
            self._w(f"TRIGger:A:PULse:WIDth:WIDth {config.pulse_width:.6g}")
        if config.mode is not None:
            if config.mode == TriggerMode.SINGLE:
                self.single()
            else:
                self._w(f"TRIGger:A:MODe {TRIGGER_MODE_MAP[config.mode]}")
                self._w("ACQuire:STOPAfter RUNSTop")

    def get_trigger(self) -> TriggerConfig:
        ttype = self._current_trigger_type()
        pulse = ttype == TriggerType.PULSE_WIDTH
        sub = "PULse" if pulse else "EDGe"
        raw_src = self._q(f"TRIGger:A:{sub}:SOUrce?").strip().upper()
        src = _channel_from(raw_src)
        if src is None:
            if raw_src == "LINE":
                src = TriggerSource.LINE
            elif raw_src == "EXT10":
                src = TriggerSource.EXT10
            elif raw_src == "EXT":
                src = TriggerSource.EXT
        level = None if src == TriggerSource.LINE else _float(self._q("TRIGger:A:LEVel?"))
        if pulse:
            slope = _reverse(PULSE_POLARITY_MAP, self._q("TRIGger:A:PULse:WIDth:POLarity?"))
        else:
            slope = _reverse(TRIGGER_SLOPE_MAP, self._q("TRIGger:A:EDGe:SLOpe?"))
        coupling = _reverse(TRIGGER_COUPLING_MAP, self._q("TRIGger:A:EDGe:COUPling?"))
        if _mnemonic_matches(self._q("ACQuire:STOPAfter?"), "SEQuence"):
            mode = TriggerMode.SINGLE
        else:
            mode = _reverse(TRIGGER_MODE_MAP, self._q("TRIGger:A:MODe?"))
        holdoff = _float(self._q("TRIGger:A:HOLdoff:TIMe?"))
        cond = width = None
        if pulse:
            cond = _reverse(PULSE_CONDITION_MAP, self._q("TRIGger:A:PULse:WIDth:WHEn?"))
            width = _float(self._q("TRIGger:A:PULse:WIDth:WIDth?"))
        return TriggerConfig(
            type=ttype,
            source=src,
            level=level,
            slope=slope,
            coupling=coupling,
            mode=mode,
            holdoff=holdoff,
            pulse_condition=cond,
            pulse_width=width,
        )

    # ------------------------------------------------------------------ timebase

    def configure_timebase(self, config: TimebaseConfig) -> None:
        if config.scale is not None:
            self._w(f"HORizontal:MAIn:SCAle {config.scale:.6g}")
        if config.delay is not None:
            if config.delay == 0:
                self._w("HORizontal:DELay:STATE OFF")
            else:
                self._w("HORizontal:DELay:STATE ON")
                self._w(f"HORizontal:DELay:TIMe {config.delay:.6g}")
        if config.position is not None:
            if not 0 <= config.position <= 100:
                raise ScopeError("trigger position must be 0..100 %")
            # <NR1>: whole percent
            self._w(f"HORizontal:TRIGger:POSition {int(round(config.position))}")

    def get_timebase(self) -> TimebaseConfig:
        delay_on = _bool(self._q("HORizontal:DELay:STATE?"))
        return TimebaseConfig(
            scale=_float(self._q("HORizontal:MAIn:SCAle?")),
            position=_float(self._q("HORizontal:TRIGger:POSition?")),
            delay=_float(self._q("HORizontal:DELay:TIMe?")) if delay_on else 0.0,
        )

    # ------------------------------------------------------------------ acquisition

    def configure_acquisition(self, config: AcquisitionConfig) -> None:
        if config.sample_rate is not None:
            raise UnsupportedFeature(
                f"{self._model}: sample rate follows from time/div and record length"
            )
        if config.mode is not None and config.mode not in ACQ_MODE_MAP:
            raise UnsupportedFeature(f"{self._model}: acquisition mode {config.mode.value!r} not available")
        if config.record_length is not None and config.record_length not in RECORD_LENGTHS:
            raise UnsupportedFeature(f"{self._model}: record length must be 500 or 10000")
        if config.mode is not None:
            self._w(f"ACQuire:MODe {ACQ_MODE_MAP[config.mode]}")
        if config.averages is not None:
            self._w(f"ACQuire:NUMAVg {config.averages}")
        if config.record_length is not None:
            self._w(f"HORizontal:RECORDLength {config.record_length}")

    def get_acquisition(self) -> AcquisitionConfig:
        mode = _reverse(ACQ_MODE_MAP, self._q("ACQuire:MODe?"))  # None for ENVelope
        avg = int(_float(self._q("ACQuire:NUMAVg?")))
        rl = int(_float(self._q("HORizontal:RECORDLength?")))
        scale = _float(self._q("HORizontal:MAIn:SCAle?"))
        return AcquisitionConfig(
            mode=mode,
            averages=avg if avg >= 2 else None,
            record_length=rl,
            sample_rate=rl / (10 * scale) if scale > 0 else None,
        )

    # ------------------------------------------------------------------ measurements

    def _read_slot(self, n: int) -> Optional[MeasurementResult]:
        p = f"MEASUrement:MEAS{n}"
        mtype = _reverse(MEAS_TYPE_MAP[LEGACY], self._q(f"{p}:TYPe?"))
        src = _channel_from(self._q(f"{p}:SOUrce1?"))
        if mtype is None or src is None:
            return None
        src2 = (
            _channel_from(self._q(f"{p}:SOUrce2?"))
            if mtype in (MeasurementType.DELAY, MeasurementType.PHASE)
            else None
        )
        value = _value(self._q(f"{p}:VALue?"))
        mean = mn = mx = sd = cnt = None
        if self._has_advanced_math:  # statistics need the TDS3AAM module
            mean = _value(self._q(f"{p}:MEAN?"))
            mn = _value(self._q(f"{p}:MINImum?"))
            mx = _value(self._q(f"{p}:MAXimum?"))
            sd = _value(self._q(f"{p}:STDdev?"))
            cnt = _value(self._q(f"{p}:COUNt?"))
        return MeasurementResult(
            type=mtype,
            source=src,
            source2=src2,
            value=value,
            unit=MEASUREMENT_UNITS[mtype],
            mean=mean,
            minimum=mn,
            maximum=mx,
            std_dev=sd,
            count=int(cnt) if cnt is not None else None,
        )

    # ------------------------------------------------------------------ waveforms

    def _read_curve(self, source: str, max_points: Optional[int]) -> tuple[float, float, list[float], str, str]:
        rl = int(_float(self._q("HORizontal:RECORDLength?")))
        binary = getattr(self.transport, "supports_binary", True)
        self._w(f"DATa:SOUrce {source}")
        # binary: signed int, LSB first; ASCII for text-only transports (e*Scope web page)
        self._w("DATa:ENCdg SRIbinary" if binary else "DATa:ENCdg ASCIi")
        self._w("DATa:WIDth 2")
        self._w("DATa:STARt 1")
        self._w(f"DATa:STOP {rl}")
        x_incr = _float(self._q("WFMPre:XINcr?"))
        x_zero = _float(self._q("WFMPre:XZEro?"))
        y_mult = _float(self._q("WFMPre:YMUlt?"))
        y_off = _float(self._q("WFMPre:YOFf?"))
        y_zero = _float(self._q("WFMPre:YZEro?"))
        x_unit = _unquote(self._q("WFMPre:XUNit?")) or "s"
        y_unit = _unquote(self._q("WFMPre:YUNit?")) or "V"
        if binary:
            raw = self.transport.query_binary("CURVe?")
            n = len(raw) // 2
            counts = struct.unpack(f"<{n}h", raw[: 2 * n])
        else:
            text = self._q("CURVe?")
            try:
                counts = [int(v) for v in text.split(",") if v.strip()]
            except ValueError as exc:
                raise ScopeError(f"cannot parse ASCII curve data: {text[:60]!r}") from exc
            n = len(counts)
        if not counts:
            raise ScopeError(f"{source}: no waveform data (is the trace displayed?)")
        step = 1
        if max_points and n > max_points:
            step = math.ceil(n / max_points)
            counts = counts[::step]
        y = [(c - y_off) * y_mult + y_zero for c in counts]
        return x_zero, x_incr * step, y, x_unit, y_unit

    def get_waveform(self, channel: int, max_points: Optional[int] = None) -> Waveform:
        self._check_channel(channel)
        x0, dx, y, ux, uy = self._read_curve(f"CH{channel}", max_points)
        return Waveform(channel=channel, x0=x0, dx=dx, y=y, unit_x=ux, unit_y=uy, source=f"C{channel}")

    # ------------------------------------------------------------------ math (F1 = MATH)

    def configure_math(self, slot: int, config: MathConfig) -> None:
        self._check_math_slot(slot)
        if config.label:
            raise UnsupportedFeature(f"{self._model}: the math trace has no label")
        op = config.operation
        define = mtype = None
        if op is not None or config.source1 is not None or config.source2 is not None:
            if op is None:
                cur = self.get_math(slot)
                op = cur.operation
                if op is None:
                    raise ScopeError("current math expression is not representable; give an operation")
                src1 = config.source1 or cur.source1
                src2 = config.source2 or cur.source2
            else:
                src1, src2 = config.source1, config.source2
            if src1 is None:
                raise ScopeError(f"math {op.value} needs source1")
            a = _scope_source(src1, self.num_channels)
            if op in DUAL_OPERATORS:
                if src2 is None:
                    raise ScopeError(f"math {op.value} needs source2")
                b = _scope_source(src2, self.num_channels)
                mtype, define = "DUAL", f"{a}{DUAL_OPERATORS[op]}{b}"
            elif op == MathOperation.FFT:
                if not self._has_fft:
                    raise UnsupportedFeature(f"{self._model}: FFT needs the TDS3FFT or TDS3AAM module")
                mtype, define = "FFT", f"FFT({a})"
            elif op in ADVANCED_TEMPLATES or op == MathOperation.RESCALE:
                if not self._has_advanced_math:
                    raise UnsupportedFeature(f"{self._model}: math {op.value} needs the TDS3AAM module")
                if op == MathOperation.RESCALE:
                    gain = 1.0 if config.rescale_gain is None else config.rescale_gain
                    add = 0.0 if config.rescale_offset is None else config.rescale_offset
                    define = f"{gain:.6g}*{a}+{add:.6g}"
                else:
                    define = ADVANCED_TEMPLATES[op].format(a=a)
                mtype = "ADVanced"
            else:
                raise UnsupportedFeature(f"{self._model}: math {op.value} not available")
        if mtype is not None:
            self._w(f"MATH:TYPe {mtype}")
            self._w(f'MATH:DEFINE "{define}"')
        if config.enabled is not None:
            self._w(f"SELect:MATH {'ON' if config.enabled else 'OFF'}")
        if config.scale is not None:
            self._w(f"MATH:VERTical:SCAle {config.scale:.6g}")
        if config.offset is not None:
            # the TDS3000 positions math in divisions: value at centre = -position * scale
            scale = config.scale if config.scale is not None else _float(self._q("MATH:VERTical:SCAle?"))
            self._w(f"MATH:VERTical:POSition {-config.offset / scale:.6g}")

    def get_math(self, slot: int) -> MathConfig:
        self._check_math_slot(slot)
        mtype = self._q("MATH:TYPe?").strip().upper()
        define = _unquote(self._q("MATH:DEFINE?"))
        expr = re.sub(r"\s+", "", define).upper()
        op = src1 = src2 = None
        m = re.fullmatch(r"(CH\d|REF\d)([-+*/])(CH\d|REF\d)", expr)
        f = re.fullmatch(r"FFT\((CH\d|REF\d)(?:,[^)]*)?\)", expr)
        if m:
            op = {v: k for k, v in DUAL_OPERATORS.items()}[m.group(2)]
            src1, src2 = _api_source(m.group(1)), _api_source(m.group(3))
        elif f:
            op, src1 = MathOperation.FFT, _api_source(f.group(1))
        elif mtype.startswith("ADV"):
            for o, tmpl in ADVANCED_TEMPLATES.items():
                t = re.escape(tmpl.upper()).replace(re.escape("{A}"), r"(CH\d|REF\d)")
                mm = re.fullmatch(t, expr)
                if mm and len(set(mm.groups())) == 1:
                    op, src1 = o, _api_source(mm.group(1))
                    break
        scale = _float(self._q("MATH:VERTical:SCAle?"))
        pos = _float(self._q("MATH:VERTical:POSition?"))
        return MathConfig(
            enabled=_bool(self._q("SELect:MATH?")),
            operation=op,
            source1=src1,
            source2=src2 if op in TWO_SOURCE_MATH else None,
            scale=scale,
            offset=-pos * scale,
            equation=define,
        )

    def get_math_waveform(self, slot: int, max_points: Optional[int] = None) -> Waveform:
        self._check_math_slot(slot)
        if not _bool(self._q("SELect:MATH?")):
            raise ScopeError("F1 (MATH) is off: enable it first")
        x0, dx, y, ux, uy = self._read_curve("MATH", max_points)
        return Waveform(channel=slot, x0=x0, dx=dx, y=y, unit_x=ux, unit_y=uy, source=f"F{slot}")

    # ------------------------------------------------------------------ setups

    def set_setup(self, data: bytes) -> None:
        limit = getattr(self.transport, "MAX_COMMAND", None)
        if limit is None:
            super().set_setup(data)
            return
        # e*Scope: commands are length-limited and every request starts at the root, so
        # turn the SET? string into absolute commands and send them in packed pieces
        text = data.decode("ascii", errors="replace").strip()
        if not text:
            raise ScopeError("empty setup")
        parts = absolute_commands(text)
        chunk = ""
        for p in parts:
            if len(p) > limit:
                raise ScopeError(f"setup item too long for this connection: {p[:40]}...")
            if chunk and len(chunk) + 1 + len(p) > limit:
                self._w(chunk)
                chunk = ""
            chunk = f"{chunk};{p}" if chunk else p
        if chunk:
            self._w(chunk)
        self.wait_complete(30.0)
        self._init_interface()

    # ------------------------------------------------------------------ screenshot

    def screenshot(self, fmt: ImageFormat = ImageFormat.PNG) -> bytes:
        if fmt not in IMAGE_FORMAT_MAP:
            raise UnsupportedFeature(f"{self._model}: screen dump as PNG or BMP only")
        screen_png = getattr(self.transport, "get_screen_png", None)
        if screen_png is not None:  # e*Scope web interface: the live screen as Image.png
            if fmt != ImageFormat.PNG:
                raise UnsupportedFeature("over the e*Scope web interface the screen is PNG only")
            return _trim_image(screen_png(), fmt)
        self._w(f"HARDCopy:FORMat {IMAGE_FORMAT_MAP[fmt]}")
        self._w("HARDCopy:LAYout PORTRait")
        self._w("HARDCopy:INKSaver OFF")
        # GPIb = the remote-control port; over VXI-11 the LAN interface acts as GPIB
        self._w("HARDCopy:PORT GPIb")
        self.transport.set_timeout(max(self._timeout, 30.0))
        try:
            self._w("HARDCopy STARt")
            data = self._read_raw()
        finally:
            self.transport.set_timeout(self._timeout)
        return _trim_image(data, fmt)
