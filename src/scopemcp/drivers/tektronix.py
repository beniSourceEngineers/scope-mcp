"""Tektronix oscilloscope driver.

Two command-set families are handled:

* ``NEW`` - the "new UI" platform: 4/5/6 Series MSO (MSO44/46, MSO54/56/58/58LP,
  MSO64/68, the B variants), LPD64, 2 Series MSO (MSO22/24) and 3 Series MDO
  (MDO32/34). Source of truth: *4/5/6 Series MSO Programmer Manual* (077-1305-xx).
* ``LEGACY`` - MSO/DPO2000, MSO/DPO3000, MSO/DPO4000, MDO3000, MDO4000 and
  MSO/DPO5000. Source: the respective series programmer manuals.

Family detection: new-UI models have a *two digit* model number after the prefix
(``MSO58``, ``MSO64B``, ``LPD64``, ``MSO24``, ``MDO34``), the older ones four digits
(``MSO2024B``, ``DPO3034``, ``MSO4104``, ``MDO4104C``, ``DPO5054B``).

The driver switches the instrument to ``HEADer OFF`` / ``VERBose ON`` on connect,
so query responses are bare values.

All enum <-> SCPI mappings are module-level dicts below. Enum keyword values are
written as Tek long/short-form mnemonics (upper case = required short form);
responses are matched with :func:`_mnemonic_matches`, which accepts short or long
form in any case.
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
    Waveform,
)

NEW = "new"
LEGACY = "legacy"

#: Tek returns this for "no valid measurement value" (the TDS3000 sends 9.9E37)
TEK_NO_VALUE = 9.9e37

# --------------------------------------------------------------------------- mappings

COUPLING_MAP: dict[str, dict[Coupling, str]] = {
    NEW: {Coupling.DC: "DC", Coupling.AC: "AC"},  # no GND on 4/5/6 series
    LEGACY: {Coupling.DC: "DC", Coupling.AC: "AC", Coupling.GND: "GND"},
}

TERMINATION_MAP: dict[Termination, str] = {
    Termination.FIFTY: "FIFty",
    Termination.MEG: "MEG",
}
#: 4/5/6 series: CH<x>:TERmination only takes a number (<NR3>, 50 or 1.0E+6)
TERMINATION_NUMERIC: dict[Termination, str] = {
    Termination.FIFTY: "50",
    Termination.MEG: "1.0E+6",
}

TRIGGER_SLOPE_MAP: dict[TriggerSlope, str] = {
    TriggerSlope.RISING: "RISe",
    TriggerSlope.FALLING: "FALL",
    TriggerSlope.EITHER: "EITher",
}

#: pulse-width trigger polarity derived from the slope field
PULSE_POLARITY_MAP: dict[TriggerSlope, str] = {
    TriggerSlope.RISING: "POSitive",
    TriggerSlope.FALLING: "NEGative",
}

TRIGGER_COUPLING_MAP: dict[str, dict[TriggerCoupling, str]] = {
    # 4/5/6 series edge trigger coupling: DC | HFRej | LFRej | NOISErej (no AC)
    NEW: {
        TriggerCoupling.DC: "DC",
        TriggerCoupling.HF_REJECT: "HFRej",
        TriggerCoupling.LF_REJECT: "LFRej",
        TriggerCoupling.NOISE_REJECT: "NOISErej",
    },
    LEGACY: {
        TriggerCoupling.DC: "DC",
        TriggerCoupling.AC: "AC",
        TriggerCoupling.HF_REJECT: "HFRej",
        TriggerCoupling.LF_REJECT: "LFRej",
        TriggerCoupling.NOISE_REJECT: "NOISErej",
    },
}

TRIGGER_MODE_MAP: dict[TriggerMode, str] = {
    TriggerMode.AUTO: "AUTO",
    TriggerMode.NORMAL: "NORMal",
    # SINGLE is not a trigger mode on Tek: it is ACQuire:STOPAfter SEQuence
}

#: TRIGger:A:TYPe value per family
TRIGGER_TYPE_MAP: dict[str, dict[TriggerType, str]] = {
    NEW: {TriggerType.EDGE: "EDGE", TriggerType.PULSE_WIDTH: "WIDth"},
    # legacy: pulse width is TYPe PULse + TRIGger:A:PULse:CLAss WIDth
    LEGACY: {TriggerType.EDGE: "EDGe", TriggerType.PULSE_WIDTH: "PULse"},
}

PULSE_CONDITION_MAP: dict[PulseCondition, str] = {
    PulseCondition.LESS_THAN: "LESSthan",
    PulseCondition.GREATER_THAN: "MOREthan",
}

ACQ_MODE_MAP: dict[AcquisitionMode, str] = {
    AcquisitionMode.SAMPLE: "SAMple",
    AcquisitionMode.PEAK_DETECT: "PEAKdetect",
    AcquisitionMode.HIGH_RES: "HIRes",
    AcquisitionMode.AVERAGE: "AVErage",
}

MEAS_TYPE_MAP: dict[str, dict[MeasurementType, str]] = {
    NEW: {
        MeasurementType.FREQUENCY: "FREQuency",
        MeasurementType.PERIOD: "PERIod",
        MeasurementType.AMPLITUDE: "AMPlitude",
        MeasurementType.PK_PK: "PK2Pk",
        MeasurementType.MAXIMUM: "MAXimum",
        MeasurementType.MINIMUM: "MINImum",
        MeasurementType.MEAN: "MEAN",
        MeasurementType.RMS: "RMS",
        MeasurementType.HIGH: "TOP",
        MeasurementType.LOW: "BASE",
        MeasurementType.RISE_TIME: "RISETime",
        MeasurementType.FALL_TIME: "FALLTime",
        MeasurementType.POSITIVE_WIDTH: "PWIdth",
        MeasurementType.NEGATIVE_WIDTH: "NWIdth",
        MeasurementType.DUTY_CYCLE: "PDUty",
        MeasurementType.POSITIVE_OVERSHOOT: "POVershoot",
        MeasurementType.NEGATIVE_OVERSHOOT: "NOVershoot",
        MeasurementType.DELAY: "DELay",
        MeasurementType.PHASE: "PHAse",
    },
    LEGACY: {
        MeasurementType.FREQUENCY: "FREQuency",
        MeasurementType.PERIOD: "PERIod",
        MeasurementType.AMPLITUDE: "AMPlitude",
        MeasurementType.PK_PK: "PK2Pk",
        MeasurementType.MAXIMUM: "MAXimum",
        MeasurementType.MINIMUM: "MINImum",
        MeasurementType.MEAN: "MEAN",
        MeasurementType.RMS: "RMS",
        MeasurementType.HIGH: "HIGH",
        MeasurementType.LOW: "LOW",
        MeasurementType.RISE_TIME: "RISe",
        MeasurementType.FALL_TIME: "FALL",
        MeasurementType.POSITIVE_WIDTH: "PWIdth",
        MeasurementType.NEGATIVE_WIDTH: "NWIdth",
        MeasurementType.DUTY_CYCLE: "PDUty",
        MeasurementType.POSITIVE_OVERSHOOT: "POVershoot",
        MeasurementType.NEGATIVE_OVERSHOOT: "NOVershoot",
        MeasurementType.DELAY: "DELay",
        MeasurementType.PHASE: "PHAse",
    },
}

#: SAVe:IMAGe file extension (new UI: format follows the extension)
IMAGE_EXT_MAP: dict[ImageFormat, str] = {
    ImageFormat.PNG: "png",
    ImageFormat.BMP: "bmp",
    ImageFormat.JPG: "jpg",
}

#: SAVe:IMAGe:FILEFormat value on legacy families (used by HARDCopy STARt)
LEGACY_IMAGE_FORMAT_MAP: dict[ImageFormat, str] = {
    ImageFormat.PNG: "PNG",
    ImageFormat.BMP: "BMP",
    ImageFormat.JPG: "JPEG",
}

_TWO_SOURCE = (MeasurementType.DELAY, MeasurementType.PHASE)

TMP_IMAGE_BASE = "C:/scopemcp_tmp"
SETUP_SLOTS = range(1, 11)  # *SAV / *RCL 1..10 on all supported families


# --------------------------------------------------------------------------- helpers


def _mnemonic_matches(resp: str, mnemonic: str) -> bool:
    """SCPI keyword match: ``resp`` is the short form, the long form, or in between."""
    r = resp.strip().strip('"').upper()
    short = "".join(c for c in mnemonic if not c.islower())
    return r.startswith(short.upper()) and mnemonic.upper().startswith(r)


def _reverse(mapping: dict, resp: str):
    for key, mnemonic in mapping.items():
        if _mnemonic_matches(resp, mnemonic):
            return key
    return None


def _bool(resp: str) -> bool:
    r = resp.strip().upper()
    if r in ("1", "ON"):
        return True
    if r in ("0", "OFF"):
        return False
    try:
        return float(r) != 0
    except ValueError as exc:
        raise ScopeError(f"cannot parse boolean from {resp!r}") from exc


def _float(resp: str) -> float:
    try:
        return float(resp.strip().strip('"'))
    except ValueError as exc:
        raise ScopeError(f"cannot parse number from {resp!r}") from exc


def _value(resp: str) -> Optional[float]:
    """Parse a measurement value; Tek's 9.91E37 means 'no value'."""
    try:
        v = float(resp.strip())
    except ValueError:
        return None
    if math.isnan(v) or abs(v) >= TEK_NO_VALUE * 0.999:
        return None
    return v


def _unquote(resp: str) -> str:
    r = resp.strip()
    if len(r) >= 2 and r[0] == r[-1] and r[0] in "\"'":
        r = r[1:-1]
    return r


def _quote(s: str) -> str:
    return '"' + s.replace('"', "'") + '"'


#: TriggerSource -> TRIGger:A:EDGE:SOUrce. From the programmer manuals of both families
#: (LINE, AUXiliary = Aux In / Ext input); not yet verified on hardware.
TRIGGER_SOURCES: dict[TriggerSource, str] = {
    TriggerSource.LINE: "LINE",
    TriggerSource.EXT: "AUXiliary",
}


def _trigger_source_from(resp: str):
    """'CH2' -> 2, 'LINE' -> TriggerSource.LINE, 'AUX' / 'EXT' -> TriggerSource.EXT, else None."""
    ch = _channel_from(resp)
    if ch is not None:
        return ch
    r = resp.strip().strip('"').upper()
    if r == "LINE":
        return TriggerSource.LINE
    if r.startswith("AUX") or r == "EXT":
        return TriggerSource.EXT
    return None


def _channel_from(resp: str) -> Optional[int]:
    m = re.fullmatch(r"\s*\"?CH(\d+)\"?\s*", resp, re.IGNORECASE)
    return int(m.group(1)) if m else None


def _trim_image(data: bytes, fmt: ImageFormat) -> bytes:
    """Cut a raw image read to the end of the image (drops trailing terminator/junk)."""
    if fmt == ImageFormat.PNG:
        start = data.find(b"\x89PNG")
        if start < 0:
            raise ScopeError("screenshot: response is not a PNG")
        # walk the chunk list: the bytes "IEND" can also occur inside compressed IDAT data
        pos = start + 8
        while pos + 8 <= len(data):
            length = struct.unpack(">I", data[pos : pos + 4])[0]
            end = pos + 12 + length  # length + type + data + CRC
            if data[pos + 4 : pos + 8] == b"IEND":
                if end > len(data):
                    break
                return data[start:end]
            pos = end
        raise ScopeError("screenshot: PNG truncated (no IEND chunk)")
    if fmt == ImageFormat.BMP:
        start = data.find(b"BM")
        if start < 0 or len(data) < start + 6:
            raise ScopeError("screenshot: response is not a BMP")
        size = struct.unpack("<I", data[start + 2 : start + 6])[0]
        return data[start : start + size]
    start = data.find(b"\xff\xd8")
    end = data.rfind(b"\xff\xd9")
    if start < 0 or end < start:
        raise ScopeError("screenshot: response is not a JPEG")
    return data[start : end + 2]


def detect_family(model: str) -> str:
    """``NEW`` for the 4/5/6/2-Series-MSO UI family, ``LEGACY`` otherwise."""
    m = re.match(r"^(MSO|DPO|LPD|MDO)(\d+)", model.strip().upper())
    if m and len(m.group(2)) == 2:
        return NEW
    return LEGACY


def channels_from_model(model: str) -> int:
    """Last digit of the model number: MSO58 -> 8, MSO2024B -> 4, MDO4104C -> 4."""
    m = re.match(r"^[A-Z]+(\d+)", model.strip().upper())
    if m:
        n = int(m.group(1)[-1])
        if 1 <= n <= 8:
            return n
    return 4


# --------------------------------------------------------------------------- driver


class TektronixScope(Scope):
    driver_name = "tektronix"

    def __init__(self, transport, idn: Optional[str] = None):
        super().__init__(transport, idn)
        self.family = detect_family(self._model)
        # restored after long operations; keep whatever timeout the transport was opened with
        self._timeout = float(getattr(transport, "timeout", 10.0))
        self._init_interface()

    def _init_interface(self) -> None:
        self.transport.write("HEADer OFF")
        self.transport.write("VERBose ON")

    def _detect_channel_count(self) -> int:
        return channels_from_model(self._model)

    @property
    def is_new_ui(self) -> bool:
        return self.family == NEW

    def _legacy_series(self) -> str:
        """First digit of a legacy 4-digit model number ('2' for MSO2024B, '4' for MDO4104C)."""
        m = re.match(r"^[A-Z]+(\d)\d{3}", self._model.strip().upper())
        return m.group(1) if m else ""

    @property
    def _has_extatten(self) -> bool:
        # CH<x>:PROBEFunc:EXTAtten exists on the new UI and the DPO/MSO5000; the
        # 2000/3000/4000 families only have a settable CH<x>:PRObe:GAIN.
        return self.is_new_ui or self._legacy_series() == "5"

    @property
    def _has_termination(self) -> bool:
        # MSO/DPO2000 inputs are 1 MOhm only and have no CH<x>:TERmination command
        return self.is_new_ui or self._legacy_series() != "2"

    # short-hands
    def _w(self, cmd: str) -> None:
        self.transport.write(cmd)

    def _q(self, cmd: str) -> str:
        return self.transport.query(cmd).strip()

    # ------------------------------------------------------------------ general

    def reset(self) -> None:
        self._w("*RST")
        self.wait_complete(30)
        self._init_interface()

    def autoset(self) -> None:
        self._w("AUTOSet EXECute")
        self.wait_complete(30.0)

    def wait_complete(self, timeout: float = 10.0) -> None:
        self.transport.set_timeout(timeout)
        try:
            self._q("*OPC?")
        finally:
            self.transport.set_timeout(self._timeout)

    def get_errors(self) -> list[str]:
        # *ESR? moves pending events into the event queue, ALLEv? drains it
        self._q("*ESR?")
        resp = self._q("ALLEv?")
        out = []
        for code, msg in re.findall(r'(-?\d+)\s*,\s*"((?:[^"]|"")*)"', resp):
            if int(code) in (0, 1):  # "No events to report"
                continue
            out.append(f"{code}: {msg.replace(chr(34) * 2, chr(34))}")
        return out

    # ------------------------------------------------------------------ channels

    def _probe_gain(self, ch: int) -> float:
        g = _float(self._q(f"CH{ch}:PRObe:GAIN?"))
        return g if g > 0 else 1.0

    def configure_channel(self, channel: int, config: ChannelConfig) -> None:
        self._check_channel(channel)
        c = f"CH{channel}"
        coupling_map = COUPLING_MAP[self.family]
        if config.coupling is not None and config.coupling not in coupling_map:
            raise UnsupportedFeature(
                f"{self._model}: channel coupling {config.coupling.value!r} not available "
                f"(supported: {', '.join(k.value for k in coupling_map)})"
            )
        if config.termination == Termination.FIFTY and not self._has_termination:
            raise UnsupportedFeature(f"{self._model}: inputs are 1 MOhm only (no 50 Ohm termination)")
        if config.enabled is not None:
            on = "ON" if config.enabled else "OFF"
            if self.is_new_ui:
                self._w(f"DISplay:GLObal:{c}:STATE {on}")
            else:
                self._w(f"SELect:{c} {on}")
        if config.label is not None:
            if self.is_new_ui:
                self._w(f"{c}:LABel:NAMe {_quote(config.label)}")
            else:
                self._w(f"{c}:LABel {_quote(config.label)}")
        if config.probe_attenuation is not None:
            # Total attenuation = probe attenuation (1/PRObe:GAIN, from the probe ID
            # or 1 for a plain BNC) * external attenuation. Set EXTAtten so the total
            # equals the requested value; get_channel reports the same total.
            if self._has_extatten:
                ext = config.probe_attenuation * self._probe_gain(channel)
                self._w(f"{c}:PROBEFunc:EXTAtten {ext:.6g}")
            else:
                self._w(f"{c}:PRObe:GAIN {1.0 / config.probe_attenuation:.6g}")
        if config.coupling is not None:
            self._w(f"{c}:COUPling {coupling_map[config.coupling]}")
        if config.termination is not None and self._has_termination:
            tmap = TERMINATION_NUMERIC if self.is_new_ui else TERMINATION_MAP
            self._w(f"{c}:TERmination {tmap[config.termination]}")
        if config.bandwidth_limit is not None:
            bw = "FULl" if config.bandwidth_limit == 0 else f"{config.bandwidth_limit:.6g}"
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
        if self.is_new_ui:
            enabled = _bool(self._q(f"DISplay:GLObal:{c}:STATE?"))
            label = _unquote(self._q(f"{c}:LABel:NAMe?"))
        else:
            enabled = _bool(self._q(f"SELect:{c}?"))
            label = _unquote(self._q(f"{c}:LABel?"))
        coupling = _reverse(COUPLING_MAP[self.family], self._q(f"{c}:COUPling?"))
        if self._has_termination:
            term_raw = self._q(f"{c}:TERmination?")
            try:
                term = Termination.FIFTY if _float(term_raw) < 1000 else Termination.MEG
            except ScopeError:
                term = _reverse(TERMINATION_MAP, term_raw)
        else:
            term = Termination.MEG
        bw_raw = self._q(f"{c}:BANdwidth?")
        try:
            bw = _float(bw_raw)
        except ScopeError:
            bw = 0.0 if _mnemonic_matches(bw_raw, "FULl") else None
        if self._has_extatten:
            ext = _float(self._q(f"{c}:PROBEFunc:EXTAtten?"))
            atten = ext / self._probe_gain(channel)
        else:
            atten = 1.0 / self._probe_gain(channel)
        return ChannelConfig(
            enabled=enabled,
            label=label,
            scale=_float(self._q(f"{c}:SCAle?")),
            offset=_float(self._q(f"{c}:OFFSet?")),
            position=_float(self._q(f"{c}:POSition?")),
            coupling=coupling,
            termination=term,
            bandwidth_limit=bw,
            probe_attenuation=atten,
            invert=_bool(self._q(f"{c}:INVert?")),
        )

    # ------------------------------------------------------------------ trigger

    def _current_trigger_type(self) -> Optional[TriggerType]:
        t = _reverse(TRIGGER_TYPE_MAP[self.family], self._q("TRIGger:A:TYPe?"))
        if t == TriggerType.PULSE_WIDTH and not self.is_new_ui:
            if not _mnemonic_matches(self._q("TRIGger:A:PULse:CLAss?"), "WIDth"):
                return None
        return t

    def configure_trigger(self, config: TriggerConfig) -> None:
        special = config.source is not None and not isinstance(config.source, int)
        if config.source is not None and not special:
            self._check_channel(config.source)
        if special:
            if config.source not in TRIGGER_SOURCES:
                raise UnsupportedFeature(
                    f"trigger source {config.source.value} not supported on Tektronix "
                    f"(choices: channels, {', '.join(k.value for k in TRIGGER_SOURCES)})"
                )
            if config.level is not None:
                raise UnsupportedFeature(
                    f"trigger level for source {config.source.value} is not supported by this "
                    "driver (line has none; for Aux use raw_command TRIGger:A:LEVel:AUXiliary)"
                )
            if config.type == TriggerType.PULSE_WIDTH or (
                config.type is None and self._current_trigger_type() == TriggerType.PULSE_WIDTH
            ):
                raise UnsupportedFeature("line / aux trigger sources are supported for edge triggers only")
        tc_map = TRIGGER_COUPLING_MAP[self.family]
        if config.coupling is not None and config.coupling not in tc_map:
            raise UnsupportedFeature(
                f"{self._model}: trigger coupling {config.coupling.value!r} not available "
                f"(supported: {', '.join(k.value for k in tc_map)})"
            )

        # type
        if config.type is not None:
            self._w(f"TRIGger:A:TYPe {TRIGGER_TYPE_MAP[self.family][config.type]}")
            if config.type == TriggerType.PULSE_WIDTH and not self.is_new_ui:
                self._w("TRIGger:A:PULse:CLAss WIDth")
            ttype = config.type
        elif any(
            v is not None
            for v in (config.source, config.slope, config.level, config.pulse_condition, config.pulse_width)
        ):
            ttype = self._current_trigger_type()
        else:
            ttype = None
        sub = "PULSEWidth" if ttype == TriggerType.PULSE_WIDTH else "EDGE"

        if config.slope is not None and ttype == TriggerType.PULSE_WIDTH:
            if config.slope not in PULSE_POLARITY_MAP:
                raise UnsupportedFeature("pulse width trigger polarity must be rising or falling")
        if (config.pulse_condition is not None or config.pulse_width is not None) and (
            ttype != TriggerType.PULSE_WIDTH
        ):
            raise ScopeError("pulse_condition/pulse_width need trigger type pulse_width")

        if config.source is not None:
            value = TRIGGER_SOURCES[config.source] if special else f"CH{config.source}"
            self._w(f"TRIGger:A:{sub}:SOUrce {value}")
        if config.level is not None:
            src = config.source if config.source is not None else self._trigger_source(sub)
            if src is None:
                raise ScopeError("trigger level: current trigger source is not an analog channel")
            self._w(f"TRIGger:A:LEVel:CH{src} {config.level:.6g}")
        if config.slope is not None:
            if ttype == TriggerType.PULSE_WIDTH:
                self._w(f"TRIGger:A:PULSEWidth:POLarity {PULSE_POLARITY_MAP[config.slope]}")
            else:
                self._w(f"TRIGger:A:EDGE:SLOpe {TRIGGER_SLOPE_MAP[config.slope]}")
        if config.coupling is not None:
            self._w(f"TRIGger:A:EDGE:COUPling {tc_map[config.coupling]}")
        if config.holdoff is not None:
            if self.is_new_ui:
                self._w("TRIGger:A:HOLDoff:BY TIMe")
            self._w(f"TRIGger:A:HOLDoff:TIMe {config.holdoff:.6g}")
        cond = config.pulse_condition
        if cond is not None:
            self._w(f"TRIGger:A:PULSEWidth:WHEn {PULSE_CONDITION_MAP[cond]}")
        if config.pulse_width is not None:
            self._w(self._pulse_width_cmd(cond) + f" {config.pulse_width:.6g}")
        if config.mode is not None:
            if config.mode == TriggerMode.SINGLE:
                self.single()
            else:
                self._w(f"TRIGger:A:MODe {TRIGGER_MODE_MAP[config.mode]}")
                self._w("ACQuire:STOPAfter RUNSTop")

    def _pulse_width_cmd(self, cond: Optional[PulseCondition]) -> str:
        if not self.is_new_ui:
            return "TRIGger:A:PULSEWidth:WIDth"
        # 4/5/6: LOWLimit is the single limit for LESSthan/MOREthan/EQual/UNEQual;
        # HIGHLimit is only the upper bound of a WIThin/OUTside range.
        return "TRIGger:A:PULSEWidth:LOWLimit"

    def _trigger_source(self, sub: str) -> Optional[int]:
        return _channel_from(self._q(f"TRIGger:A:{sub}:SOUrce?"))

    def get_trigger(self) -> TriggerConfig:
        ttype = self._current_trigger_type()
        sub = "PULSEWidth" if ttype == TriggerType.PULSE_WIDTH else "EDGE"
        src = _trigger_source_from(self._q(f"TRIGger:A:{sub}:SOUrce?"))
        level = _float(self._q(f"TRIGger:A:LEVel:CH{src}?")) if isinstance(src, int) else None
        if ttype == TriggerType.PULSE_WIDTH:
            pol = _reverse(PULSE_POLARITY_MAP, self._q("TRIGger:A:PULSEWidth:POLarity?"))
            slope = pol
        else:
            slope = _reverse(TRIGGER_SLOPE_MAP, self._q("TRIGger:A:EDGE:SLOpe?"))
        coupling = _reverse(TRIGGER_COUPLING_MAP[self.family], self._q("TRIGger:A:EDGE:COUPling?"))
        if _mnemonic_matches(self._q("ACQuire:STOPAfter?"), "SEQuence"):
            mode = TriggerMode.SINGLE
        else:
            mode = _reverse(TRIGGER_MODE_MAP, self._q("TRIGger:A:MODe?"))
        holdoff = _float(self._q("TRIGger:A:HOLDoff:TIMe?"))
        cond = width = None
        if ttype == TriggerType.PULSE_WIDTH:
            cond = _reverse(PULSE_CONDITION_MAP, self._q("TRIGger:A:PULSEWidth:WHEn?"))
            width = _float(self._q(self._pulse_width_cmd(cond) + "?"))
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

    def force_trigger(self) -> None:
        self._w("TRIGger FORCe")

    # ------------------------------------------------------------------ timebase

    def configure_timebase(self, config: TimebaseConfig) -> None:
        if config.scale is not None:
            hdr = "HORizontal:MODe:SCAle" if self.is_new_ui else "HORizontal:SCAle"
            self._w(f"{hdr} {config.scale:.6g}")
        if config.delay is not None:
            if config.delay == 0:
                self._w("HORizontal:DELay:MODe OFF")
            else:
                self._w("HORizontal:DELay:MODe ON")
                self._w(f"HORizontal:DELay:TIMe {config.delay:.6g}")
        if config.position is not None:
            self._w(f"HORizontal:POSition {config.position:.6g}")

    def get_timebase(self) -> TimebaseConfig:
        hdr = "HORizontal:MODe:SCAle" if self.is_new_ui else "HORizontal:SCAle"
        delay_on = _bool(self._q("HORizontal:DELay:MODe?"))
        return TimebaseConfig(
            scale=_float(self._q(f"{hdr}?")),
            position=_float(self._q("HORizontal:POSition?")),
            delay=_float(self._q("HORizontal:DELay:TIMe?")) if delay_on else 0.0,
        )

    # ------------------------------------------------------------------ acquisition

    def configure_acquisition(self, config: AcquisitionConfig) -> None:
        if config.sample_rate is not None and not self.is_new_ui:
            raise UnsupportedFeature(
                f"{self._model}: sample rate cannot be set directly on this series; "
                "it follows from horizontal scale and record length"
            )
        if config.mode is not None:
            self._w(f"ACQuire:MODe {ACQ_MODE_MAP[config.mode]}")
        if config.averages is not None:
            self._w(f"ACQuire:NUMAVg {config.averages}")
        if config.sample_rate is not None:
            # needs manual horizontal mode on the 4/5/6 series
            self._w("HORizontal:MODe MANual")
            self._w(f"HORizontal:MODe:SAMPLERate {config.sample_rate:.6g}")
        if config.record_length is not None:
            self._w(f"HORizontal:RECOrdlength {config.record_length}")

    def get_acquisition(self) -> AcquisitionConfig:
        mode = _reverse(ACQ_MODE_MAP, self._q("ACQuire:MODe?"))
        avg = int(_float(self._q("ACQuire:NUMAVg?")))
        rl = int(_float(self._q("HORizontal:RECOrdlength?")))
        if self.is_new_ui:
            sr = _float(self._q("HORizontal:MODe:SAMPLERate?"))
        else:
            # legacy: sample rate = record length / (10 div * s/div)
            scale = _float(self._q("HORizontal:SCAle?"))
            sr = rl / (10 * scale) if scale > 0 else None
        return AcquisitionConfig(
            mode=mode, averages=avg if avg >= 2 else None, record_length=rl, sample_rate=sr
        )

    def run(self) -> None:
        self._w("ACQuire:STOPAfter RUNSTop")
        self._w("ACQuire:STATE RUN")

    def stop(self) -> None:
        self._w("ACQuire:STATE STOP")

    def single(self) -> None:
        self._w("ACQuire:STOPAfter SEQuence")
        self._w("ACQuire:STATE RUN")

    def get_run_state(self) -> RunState:
        if not _bool(self._q("ACQuire:STATE?")):
            return RunState.STOP
        if _mnemonic_matches(self._q("ACQuire:STOPAfter?"), "SEQuence"):
            return RunState.SINGLE
        return RunState.RUN

    def is_triggered(self) -> bool:
        # In single-sequence mode ACQuire:STATE drops to 0 once the record is complete.
        return not _bool(self._q("ACQuire:STATE?"))

    # ------------------------------------------------------------------ measurements

    def _meas_mnemonic(self, type: MeasurementType) -> str:
        try:
            return MEAS_TYPE_MAP[self.family][type]
        except KeyError:
            raise UnsupportedFeature(f"measurement {type.value!r} not supported") from None

    def _validate_meas(self, type: MeasurementType, source: int, source2: Optional[int]) -> None:
        self._check_channel(source)
        if type in _TWO_SOURCE:
            if source2 is None:
                raise ScopeError(f"{type.value} needs source2")
            self._check_channel(source2)
        elif source2 is not None:
            self._check_channel(source2)

    def _new_meas_slots(self) -> list[int]:
        resp = self._q("MEASUrement:LIST?")
        return [int(n) for n in re.findall(r"MEAS(\d+)", resp, re.IGNORECASE)]

    def _program_slot(self, n: int, type: MeasurementType, source: int, source2: Optional[int]) -> None:
        p = f"MEASUrement:MEAS{n}"
        self._w(f"{p}:TYPe {self._meas_mnemonic(type)}")
        self._w(f"{p}:SOUrce1 CH{source}")
        if source2 is not None:
            self._w(f"{p}:SOUrce2 CH{source2}")

    def measure(
        self, type: MeasurementType, source: int, source2: Optional[int] = None
    ) -> MeasurementResult:
        self._validate_meas(type, source, source2)
        if self.is_new_ui:
            # temporary measurement slot: add, read, delete
            used = self._new_meas_slots()
            n = max(used, default=0) + 1
            self._w(f'MEASUrement:ADDNew "MEAS{n}"')
            try:
                self._program_slot(n, type, source, source2)
                self._q("*OPC?")
                value = _value(self._q(f"MEASUrement:MEAS{n}:RESUlts:CURRentacq:MEAN?"))
            finally:
                self._w(f'MEASUrement:DELete "MEAS{n}"')
        else:
            mnem = self._meas_mnemonic(type)
            self._w(f"MEASUrement:IMMed:TYPe {mnem}")
            self._w(f"MEASUrement:IMMed:SOUrce1 CH{source}")
            if source2 is not None:
                self._w(f"MEASUrement:IMMed:SOUrce2 CH{source2}")
            self._q("*OPC?")
            value = _value(self._q("MEASUrement:IMMed:VALue?"))
        return MeasurementResult(
            type=type, source=source, source2=source2, value=value, unit=MEASUREMENT_UNITS[type]
        )

    @property
    def _legacy_meas_slots(self) -> int:
        # MSO/DPO2000, 3000 and MDO3000 have 4 slots, 4000/5000/MDO4000 have 8
        m = re.match(r"^[A-Z]+(\d)", self._model.upper())
        return 4 if m and m.group(1) in "23" else 8

    def add_measurement(
        self, type: MeasurementType, source: int, source2: Optional[int] = None
    ) -> int:
        self._validate_meas(type, source, source2)
        if self.is_new_ui:
            n = max(self._new_meas_slots(), default=0) + 1
            self._w(f'MEASUrement:ADDNew "MEAS{n}"')
            self._program_slot(n, type, source, source2)
            return n
        for n in range(1, self._legacy_meas_slots + 1):
            if not _bool(self._q(f"MEASUrement:MEAS{n}:STATE?")):
                self._program_slot(n, type, source, source2)
                self._w(f"MEASUrement:MEAS{n}:STATE ON")
                return n
        raise ScopeError(f"all {self._legacy_meas_slots} measurement slots are in use")

    def _read_slot(self, n: int) -> Optional[MeasurementResult]:
        p = f"MEASUrement:MEAS{n}"
        type = _reverse(MEAS_TYPE_MAP[self.family], self._q(f"{p}:TYPe?"))
        src = _channel_from(self._q(f"{p}:SOUrce1?"))
        if type is None or src is None:
            return None  # a measurement this API cannot represent (e.g. on MATH)
        src2 = _channel_from(self._q(f"{p}:SOUrce2?")) if type in _TWO_SOURCE else None
        if self.is_new_ui:
            r = f"{p}:RESUlts"
            value = _value(self._q(f"{r}:CURRentacq:MEAN?"))
            mean = _value(self._q(f"{r}:ALLAcqs:MEAN?"))
            mn = _value(self._q(f"{r}:ALLAcqs:MINimum?"))
            mx = _value(self._q(f"{r}:ALLAcqs:MAXimum?"))
            sd = _value(self._q(f"{r}:ALLAcqs:STDDev?"))
            cnt = _value(self._q(f"{r}:ALLAcqs:POPUlation?"))
        else:
            value = _value(self._q(f"{p}:VALue?"))
            mean = _value(self._q(f"{p}:MEAN?"))
            mn = _value(self._q(f"{p}:MINImum?"))
            mx = _value(self._q(f"{p}:MAXimum?"))
            sd = _value(self._q(f"{p}:STDdev?"))
            cnt = _value(self._q(f"{p}:COUNt?"))
        return MeasurementResult(
            type=type,
            source=src,
            source2=src2,
            value=value,
            unit=MEASUREMENT_UNITS[type],
            mean=mean,
            minimum=mn,
            maximum=mx,
            std_dev=sd,
            count=int(cnt) if cnt is not None else None,
        )

    def get_measurements(self) -> list[MeasurementResult]:
        if self.is_new_ui:
            slots = self._new_meas_slots()
        else:
            slots = [
                n
                for n in range(1, self._legacy_meas_slots + 1)
                if _bool(self._q(f"MEASUrement:MEAS{n}:STATE?"))
            ]
        out = []
        for n in slots:
            r = self._read_slot(n)
            if r is not None:
                out.append(r)
        return out

    def clear_measurements(self) -> None:
        if self.is_new_ui:
            self._w("MEASUrement:DELETEALL")
        else:
            for n in range(1, self._legacy_meas_slots + 1):
                self._w(f"MEASUrement:MEAS{n}:STATE OFF")

    # ------------------------------------------------------------------ waveform

    def get_waveform(self, channel: int, max_points: Optional[int] = None) -> Waveform:
        self._check_channel(channel)
        rl = int(_float(self._q("HORizontal:RECOrdlength?")))
        self._w(f"DATa:SOUrce CH{channel}")
        self._w("DATa:ENCdg SRIbinary")  # signed int, LSB first
        self._w("WFMOutpre:BYT_Nr 2")
        self._w("DATa:STARt 1")
        self._w(f"DATa:STOP {rl}")
        x_incr = _float(self._q("WFMOutpre:XINcr?"))
        x_zero = _float(self._q("WFMOutpre:XZEro?"))
        y_mult = _float(self._q("WFMOutpre:YMUlt?"))
        y_off = _float(self._q("WFMOutpre:YOFf?"))
        y_zero = _float(self._q("WFMOutpre:YZEro?"))
        raw = self.transport.query_binary("CURVe?")
        n = len(raw) // 2
        counts = struct.unpack(f"<{n}h", raw[: 2 * n])
        step = 1
        if max_points and n > max_points:
            step = math.ceil(n / max_points)
            counts = counts[::step]
        y = [(c - y_off) * y_mult + y_zero for c in counts]
        return Waveform(channel=channel, x0=x_zero, dx=x_incr * step, y=y)

    # ------------------------------------------------------------------ screenshot

    def _read_raw(self) -> bytes:
        reader = getattr(self.transport, "read_raw", None)
        if reader is None:
            raise UnsupportedFeature(
                "screenshot needs a transport with read_raw() (Tek sends image files "
                "as raw bytes, not as an IEEE 488.2 block)"
            )
        return reader()

    def screenshot(self, fmt: ImageFormat = ImageFormat.PNG) -> bytes:
        if self.is_new_ui:
            path = f"{TMP_IMAGE_BASE}.{IMAGE_EXT_MAP[fmt]}"
            self._w(f'SAVe:IMAGe "{path}"')
            self.wait_complete(30.0)
            self._w(f'FILESystem:READFile "{path}"')
            data = self._read_raw()
            self._w(f'FILESystem:DELEte "{path}"')
        else:
            self._w(f"SAVe:IMAGe:FILEFormat {LEGACY_IMAGE_FORMAT_MAP[fmt]}")
            self._w("SAVe:IMAGe:INKSaver OFF")
            self._w("HARDCopy STARt")
            data = self._read_raw()
        return _trim_image(data, fmt)

    # ------------------------------------------------------------------ setups

    def get_setup(self) -> bytes:
        # SET? returns the setup as a re-playable command string (always with headers)
        return self._q("SET?").encode("ascii", errors="replace")

    def set_setup(self, data: bytes) -> None:
        text = data.decode("ascii", errors="replace").strip()
        if not text:
            raise ScopeError("empty setup")
        self._w(text)
        self.wait_complete(30.0)
        self._init_interface()

    def _check_slot(self, slot: int) -> None:
        if slot not in SETUP_SLOTS:
            raise ScopeError(f"setup slot {slot} out of range {SETUP_SLOTS.start}..{SETUP_SLOTS.stop - 1}")

    def save_setup_slot(self, slot: int) -> None:
        self._check_slot(slot)
        self._w(f"*SAV {slot}")
        self.wait_complete()

    def recall_setup_slot(self, slot: int) -> None:
        self._check_slot(slot)
        self._w(f"*RCL {slot}")
        self.wait_complete()
