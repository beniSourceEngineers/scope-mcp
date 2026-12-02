"""Rigol oscilloscope driver.

Three command-set families are handled:

* ``DS2000`` - DS2000 / DS2000A / DS2000E and MSO2000A (e.g. DS2072A). Also used,
  untested, for the closely related DS4000 / MSO4000. Source: *DS2000E Programming
  Guide* (same command set as the DS2000A guide) and the ``ds2000`` Python package.
* ``DS1000Z`` - DS1000Z / DS1000Z-E / MSO1000Z (e.g. DS1054Z, DS1202Z-E). Source:
  the ``ds1054z`` Python package and sigrok's ``rigol-ds`` driver.
* ``MSO5000`` - the newer "UltraVision II" scopes: MSO5000, DS7000 / MSO7000, MSO8000
  and (untested) DHO800/DHO900/DHO1000/DHO4000. Source: Rigol programming guides,
  partly from memory.

Family detection uses the model string (``*IDN?`` field 2). The channel count is the
last digit of the model number (DS2072A -> 2, DS1054Z -> 4, MSO5074 -> 4, DHO804 -> 4).

Conventions and conversions (documented here because Rigol differs from the API):

* **Vertical offset.** Rigol's ``:CHANnel<n>:OFFSet`` moves the *trace*: with
  ``OFFSet +1`` a 0 V signal is drawn 1 V above centre, so the voltage at screen centre
  is ``-OFFSet``. Evidence: the DS2000E guide gives the trigger-level range as
  ``-5 x Scale - OFFSet .. +5 x Scale - OFFSet``, sigrok converts old DS1000 data as
  ``(128 - byte) * vdiv - offset``, and ``:WAVeform:PREamble?`` has
  ``YORigin = OFFSet / YINCrement`` with ``V = (byte - YORigin - YREFerence) * YINCrement``.
  The API ``offset`` (voltage at screen centre) is therefore sent as ``-offset``.
* **Vertical position.** Rigol has no separate position; ``position`` other than 0
  raises :class:`UnsupportedFeature` and always reads back as 0.
* **Timebase.** Rigol has one horizontal parameter, ``:TIMebase:MAIN:OFFSet`` = the time
  (relative to the trigger) shown at screen centre. With ``W = divisions x scale`` the
  API maps as ``OFFSet = delay + (50 - position) / 100 * W``. Read-back puts as much
  as fits on screen into ``position`` (clamped to 0..100) and the rest into ``delay``.
  ``:TIMebase:DELay`` is the zoom window and is not used.
* **Measurements.** Rigol cannot list the on-screen measurement table over SCPI, so
  :meth:`get_measurements` returns the items added through :meth:`add_measurement` in
  this session. On DS2000 the query form ``:MEASure:<item>? <src>`` also switches the item
  on in the screen table (DS2000E guide), so :meth:`measure` is not side-effect free
  there. ``9.9E37`` means "no value" and becomes ``None``. Duty cycle and
  overshoot are returned by Rigol as a ratio and are converted to percent
  (:data:`RATIO_ITEMS`).
* **Waveform.** ``:WAVeform:MODE NORMal`` (the screen points: 1400 on DS2000, 1200 on
  DS1000Z, 1000 on MSO5000) by default. When ``max_points`` asks for more and the scope
  is stopped, ``RAW`` mode reads the whole memory and decimates to ``max_points``: in
  ``:WAVeform:STARt/STOP`` windows on DS1000Z/MSO5000, with the vendor's
  ``RESet/BEGin/STATus?/END`` block procedure on DS2000.
  ``V = (byte - YORigin - YREFerence) * YINCrement``,
  ``t = (i - XREFerence) * XINCrement + XORigin``.
* **Screenshot.** DS2000 only sends a 24-bit BMP; PNG is produced from it here in pure
  Python (zlib + struct). JPG is unsupported on DS2000.
* **Setup blob.** ``:SYSTem:SETup?`` returns an IEEE block; restoring it needs a binary
  write, which the :class:`~scopemcp.transport.Transport` protocol does not have yet:
  the driver uses ``transport.write_raw`` if present, else the VISA/socket handle.

Rigol firmware is sometimes slow to accept back-to-back commands: set
:attr:`RigolScope.command_delay` (seconds) to sleep after every write. It defaults to
0.1 s on DS2000: a DS2302 (fw 00.02.01) dropped writes and query replies without it.
That firmware also returns ``:WAVeform:PREamble?`` YORigin in volts instead of counts;
:meth:`RigolScope._yorigin_in_volts` detects this against ``:CHANnel<n>:OFFSet?``.
"""

from __future__ import annotations

import math
import re
import struct
import time
import zlib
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

DS2000 = "ds2000"
DS1000Z = "ds1000z"
MSO5000 = "mso5000"

#: Rigol returns this for "no valid measurement value"
RIGOL_NO_VALUE = 9.9e37

# --------------------------------------------------------------------------- mappings

COUPLING_MAP: dict[Coupling, str] = {
    Coupling.DC: "DC",
    Coupling.AC: "AC",
    Coupling.GND: "GND",
}

TERMINATION_MAP: dict[Termination, str] = {
    Termination.MEG: "OMEG",
    Termination.FIFTY: "FIFTy",
}

#: :CHANnel<n>:BWLimit values in Hz per family (0 = OFF). 100M on DS2000 exists on the
#: 200/300 MHz models only, MSO5000 limits depend on the model; the scope rejects the rest.
BW_LIMITS: dict[str, tuple[float, ...]] = {
    DS2000: (20e6, 100e6),
    DS1000Z: (20e6,),
    MSO5000: (20e6, 100e6, 200e6),
}

#: valid :CHANnel<n>:PROBe ratios (1-2-5 steps)
PROBE_RATIOS: dict[str, tuple[float, ...]] = {
    DS2000: (0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1, 2, 5, 10, 20, 50, 100, 200, 500, 1000),
    DS1000Z: (0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1, 2, 5, 10, 20, 50, 100, 200, 500, 1000),
    MSO5000: (
        0.0001, 0.0002, 0.0005, 0.001, 0.002, 0.005, 0.01, 0.02, 0.05, 0.1, 0.2, 0.5,
        1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000, 5000, 10000, 20000, 50000,
    ),
}

TRIGGER_TYPE_MAP: dict[TriggerType, str] = {
    TriggerType.EDGE: "EDGE",
    TriggerType.PULSE_WIDTH: "PULSe",
}

TRIGGER_SLOPE_MAP: dict[TriggerSlope, str] = {
    TriggerSlope.RISING: "POSitive",
    TriggerSlope.FALLING: "NEGative",
    TriggerSlope.EITHER: "RFALl",
}

TRIGGER_COUPLING_MAP: dict[TriggerCoupling, str] = {
    TriggerCoupling.DC: "DC",
    TriggerCoupling.AC: "AC",
    TriggerCoupling.HF_REJECT: "HFReject",
    TriggerCoupling.LF_REJECT: "LFReject",
}

#: :TRIGger:SWEep
TRIGGER_MODE_MAP: dict[TriggerMode, str] = {
    TriggerMode.AUTO: "AUTO",
    TriggerMode.NORMAL: "NORMal",
    TriggerMode.SINGLE: "SINGle",
}

#: :TRIGger:PULSe:WHEN by (polarity, condition)
PULSE_WHEN_MAP: dict[tuple[TriggerSlope, PulseCondition], str] = {
    (TriggerSlope.RISING, PulseCondition.GREATER_THAN): "PGReater",
    (TriggerSlope.RISING, PulseCondition.LESS_THAN): "PLESs",
    (TriggerSlope.FALLING, PulseCondition.GREATER_THAN): "NGReater",
    (TriggerSlope.FALLING, PulseCondition.LESS_THAN): "NLESs",
}

#: MSO5000 family (DS7000 guide, :TRIGger:PULSe:WHEN {GREater|LESS|GLESs}): the condition
#: carries no polarity; polarity is the separate :TRIGger:PULSe:POLarity (newer firmware)
MSO5000_PULSE_WHEN_MAP: dict[PulseCondition, str] = {
    PulseCondition.GREATER_THAN: "GREater",
    PulseCondition.LESS_THAN: "LESS",
}
MSO5000_PULSE_POLARITY_MAP: dict[TriggerSlope, str] = {
    TriggerSlope.RISING: "POSitive",
    TriggerSlope.FALLING: "NEGative",
}

#: width limit used per condition: "greater than" uses the lower limit, "less than"
#: the upper limit (DS2000E guide, :TRIGger:PULSe:LWIDth)
PULSE_WIDTH_CMD: dict[PulseCondition, str] = {
    PulseCondition.GREATER_THAN: ":TRIGger:PULSe:LWIDth",
    PulseCondition.LESS_THAN: ":TRIGger:PULSe:UWIDth",
}

ACQ_MODE_MAP: dict[AcquisitionMode, str] = {
    AcquisitionMode.SAMPLE: "NORMal",
    AcquisitionMode.AVERAGE: "AVERages",
    AcquisitionMode.PEAK_DETECT: "PEAK",
    AcquisitionMode.HIGH_RES: "HRESolution",
}

_COMMON_MEAS: dict[MeasurementType, str] = {
    MeasurementType.FREQUENCY: "FREQuency",
    MeasurementType.PERIOD: "PERiod",
    MeasurementType.AMPLITUDE: "VAMP",
    MeasurementType.PK_PK: "VPP",
    MeasurementType.MAXIMUM: "VMAX",
    MeasurementType.MINIMUM: "VMIN",
    MeasurementType.MEAN: "VAVG",
    MeasurementType.RMS: "VRMS",
    MeasurementType.HIGH: "VTOP",
    MeasurementType.LOW: "VBASe",
    MeasurementType.RISE_TIME: "RTIMe",
    MeasurementType.FALL_TIME: "FTIMe",
    MeasurementType.POSITIVE_WIDTH: "PWIDth",
    MeasurementType.NEGATIVE_WIDTH: "NWIDth",
    MeasurementType.DUTY_CYCLE: "PDUTy",
    MeasurementType.POSITIVE_OVERSHOOT: "OVERshoot",
    # Rigol "preshoot" = (Vbase - Vmin) / Vamp: the closest item to a negative overshoot
    MeasurementType.NEGATIVE_OVERSHOOT: "PREShoot",
}

MEAS_TYPE_MAP: dict[str, dict[MeasurementType, str]] = {
    DS2000: {**_COMMON_MEAS, MeasurementType.DELAY: "RDELay", MeasurementType.PHASE: "RPHase"},
    DS1000Z: {**_COMMON_MEAS, MeasurementType.DELAY: "RDELay", MeasurementType.PHASE: "RPHase"},
    MSO5000: {**_COMMON_MEAS, MeasurementType.DELAY: "RRDelay", MeasurementType.PHASE: "RRPHase"},
}

#: items Rigol returns as a ratio; multiplied by 100 to match the API unit "%"
RATIO_ITEMS = frozenset(
    {MeasurementType.DUTY_CYCLE, MeasurementType.POSITIVE_OVERSHOOT, MeasurementType.NEGATIVE_OVERSHOOT}
)

#: on-screen measurement slots per family
MEAS_SLOTS: dict[str, int] = {DS2000: 5, DS1000Z: 5, MSO5000: 10}

#: :MEASure:CLEar argument per family
MEAS_CLEAR_CMD: dict[str, str] = {
    DS2000: ":MEASure:CLEar",
    DS1000Z: ":MEASure:CLEar ALL",
    MSO5000: ":MEASure:CLEar ALL",
}

#: DS2000 per-item statistic queries -> MeasurementResult field
DS2000_STAT_SUFFIX: dict[str, str] = {
    "mean": "SAVerage",
    "minimum": "SMINimum",
    "maximum": "SMAXimum",
    "std_dev": "SDEViation",
}

#: DS1000Z / MSO5000 :MEASure:STATistic:ITEM? <type> -> MeasurementResult field
STAT_TYPE_MAP: dict[str, str] = {
    "mean": "AVERages",
    "minimum": "MINimum",
    "maximum": "MAXimum",
    "std_dev": "DEViation",
}

#: :DISPlay:DATA? image type per family (DS2000 always sends BMP)
IMAGE_FORMAT_MAP: dict[str, dict[ImageFormat, str]] = {
    DS1000Z: {ImageFormat.PNG: "PNG", ImageFormat.BMP: "BMP24", ImageFormat.JPG: "JPEG"},
    MSO5000: {ImageFormat.PNG: "PNG", ImageFormat.BMP: "BMP24", ImageFormat.JPG: "JPEG"},
}

#: horizontal divisions on screen
H_DIVISIONS: dict[str, int] = {DS2000: 14, DS1000Z: 12, MSO5000: 10}

#: bytes per :WAVeform:DATA? read in RAW mode (DS1000Z limit is 250000 for BYTE)
RAW_CHUNK = 250_000

#: seconds after :SINGle during which a STOP status is not trusted (see is_triggered)
SINGLE_ARM_GRACE = 0.5
#: pause after every write on DS2000 (verified on a DS2302, fw 00.02.01)
DS2000_COMMAND_DELAY = 0.1

#: safety limit on :WAVeform:DATA? blocks in one DS2000 RAW read
DS2000_RAW_MAX_BLOCKS = 10_000

#: setups stored by save_setup_slot on the MSO5000 family's internal disk
MSO5000_SETUP_PATH = "C:/scopemcp_setup{slot}.stp"
SETUP_SLOTS = range(1, 11)

_TWO_SOURCE = (MeasurementType.DELAY, MeasurementType.PHASE)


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
    """Parse a measurement value; Rigol's 9.9E37 means 'no value'."""
    try:
        v = float(resp.strip())
    except ValueError:
        return None
    if math.isnan(v) or abs(v) >= RIGOL_NO_VALUE * 0.999:
        return None
    return v


#: TriggerSource -> :TRIGger:EDGe:SOURce per family (from the programming guides; not yet
#: verified on hardware). DS1000Z: EXT only on the 2-channel models (checked in the driver).
TRIGGER_SOURCES: dict[str, dict[TriggerSource, str]] = {
    DS2000: {TriggerSource.LINE: "AC", TriggerSource.EXT: "EXT", TriggerSource.EXT5: "EXT5"},
    DS1000Z: {TriggerSource.LINE: "AC", TriggerSource.EXT: "EXT"},
    MSO5000: {TriggerSource.LINE: "ACLine"},
}


def _channel_from(resp: str) -> Optional[int]:
    m = re.fullmatch(r"\s*CHAN(?:NEL)?(\d+)\s*", resp, re.IGNORECASE)
    return int(m.group(1)) if m else None


def _model_number(model: str) -> Optional[str]:
    m = re.match(r"^[A-Z]+(\d+)", model.strip().upper())
    return m.group(1) if m else None


def detect_family(model: str) -> str:
    """Command-set family from the model string."""
    m = model.strip().upper()
    if re.match(r"^(DS|MSO)1\d{3}Z", m):
        return DS1000Z
    if re.match(r"^(DS|MSO)[24]\d{3}", m):
        return DS2000
    if re.match(r"^(MSO5|DS7|MSO7|MSO8|DHO|HDO)", m):
        return MSO5000
    if re.match(r"^DS1\d{3}[A-Z]?", m):
        raise ScopeError(f"Rigol {model}: the old DS1000E/D/B command set is not supported")
    return MSO5000


def channels_from_model(model: str) -> int:
    """Last digit of the model number: DS2072A -> 2, DS1054Z -> 4, MSO5074 -> 4."""
    num = _model_number(model)
    if num:
        n = int(num[-1])
        if 1 <= n <= 8:
            return n
    return 4


def _nearest(value: float, choices) -> float:
    return min(choices, key=lambda c: abs(c - value))


def _fmt(v: float) -> str:
    return f"{v:.6g}"


def bmp_to_png(bmp: bytes) -> bytes:
    """Convert an uncompressed 24/32-bit BMP to an 8-bit RGB PNG (pure Python)."""
    if bmp[:2] != b"BM" or len(bmp) < 54:
        raise ScopeError("screenshot: response is not a BMP")
    data_off = struct.unpack_from("<I", bmp, 10)[0]
    width, height = struct.unpack_from("<ii", bmp, 18)
    bpp = struct.unpack_from("<H", bmp, 28)[0]
    compression = struct.unpack_from("<I", bmp, 30)[0]
    if bpp not in (24, 32) or compression not in (0, 3):
        raise UnsupportedFeature(f"screenshot: cannot convert {bpp}-bit BMP (compression {compression})")
    top_down = height < 0
    height = abs(height)
    bpp_bytes = bpp // 8
    stride = (width * bpp_bytes + 3) & ~3
    if data_off + stride * height > len(bmp):
        raise ScopeError("screenshot: BMP truncated")
    raw = bytearray()
    for y in range(height):
        src_row = y if top_down else height - 1 - y
        start = data_off + src_row * stride
        row = bmp[start : start + width * bpp_bytes]
        rgb = bytearray(width * 3)
        rgb[0::3] = row[2::bpp_bytes]
        rgb[1::3] = row[1::bpp_bytes]
        rgb[2::3] = row[0::bpp_bytes]
        raw += b"\x00" + rgb  # filter type 0 (None)

    def chunk(tag: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", zlib.crc32(tag + body) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(bytes(raw), 6))
        + chunk(b"IEND", b"")
    )


# --------------------------------------------------------------------------- driver


class RigolScope(Scope):
    driver_name = "rigol"

    #: seconds to sleep after every write (some firmware drops back-to-back commands)
    command_delay: float = 0.0
    #: seconds to wait after *RST / :AUToscale before sending *OPC?. The DS2000 (seen on a
    #: DS2302, fw 00.02.01) silently drops queries sent while it is resetting, so an
    #: immediate *OPC? never gets an answer and the read times out.
    busy_settle: float = 5.0

    def __init__(self, transport, idn: Optional[str] = None):
        super().__init__(transport, idn)
        self.family = detect_family(self._model)
        if self.family == DS2000:
            # DS2302 fw 00.02.01 silently drops writes and query replies when commands
            # arrive back to back; 0.1 s between writes was verified on hardware.
            self.command_delay = DS2000_COMMAND_DELAY
        self._timeout = float(getattr(transport, "timeout", 10.0))
        # measurements added with add_measurement: Rigol cannot list the screen table
        self._screen_meas: list[tuple[MeasurementType, int, Optional[int]]] = []
        self._sweep_before_single = "AUTO"
        # single-shot arming: see is_triggered
        self._single_at: Optional[float] = None
        self._armed_seen = True

    def _detect_channel_count(self) -> int:
        return channels_from_model(self._model)

    @property
    def _has_impedance(self) -> bool:
        # DS2000(A/E) and DS7000/MSO8000 have 50 Ohm inputs; DS1000Z and MSO5000/DHO are 1 MOhm only
        if self.family == DS2000:
            return True
        return self.family == MSO5000 and bool(re.match(r"^(DS7|MSO7|MSO8)", self._model.upper()))

    @property
    def _has_label(self) -> bool:
        return self.family == MSO5000

    # short-hands
    def _w(self, cmd: str) -> None:
        self.transport.write(cmd)
        if self.command_delay:
            time.sleep(self.command_delay)

    def _q(self, cmd: str) -> str:
        return self.transport.query(cmd).strip()

    def _with_timeout(self, seconds: float, fn, *args):
        self.transport.set_timeout(max(seconds, self._timeout))
        try:
            return fn(*args)
        finally:
            self.transport.set_timeout(self._timeout)

    # ------------------------------------------------------------------ general

    def write(self, cmd: str) -> None:
        """Raw passthrough, paced like the driver's own writes (see command_delay)."""
        self._w(cmd)

    #: probes compared by :meth:`_wait_settled`
    _SETTLE_PROBES = (":CHANnel1:PROBe?", ":CHANnel1:SCALe?", ":CHANnel1:OFFSet?", ":TRIGger:SWEep?")
    #: max seconds :meth:`_wait_settled` waits for the state to stop changing
    settle_timeout: float = 10.0

    def _wait_settled(self) -> None:
        """After *RST / setup restore the DS2302 (fw 00.02.01) keeps changing its state for
        a few seconds after *OPC? already answered (probe ratio and offset were seen to flip).
        Poll a few settings until three reads in a row agree, or settle_timeout expires."""
        if self.family != DS2000 or self.settle_timeout <= 0:
            return
        deadline = time.monotonic() + self.settle_timeout
        last, same = None, 0
        while time.monotonic() < deadline:
            snap = tuple(self._q(q) for q in self._SETTLE_PROBES)
            same = same + 1 if snap == last else 0
            if same >= 2:
                return
            last = snap
            time.sleep(0.5)

    def reset(self) -> None:
        self._w("*RST")
        time.sleep(self.busy_settle)
        self.wait_complete(30.0)
        self._wait_settled()
        self._screen_meas.clear()

    def autoset(self) -> None:
        self._w(":AUToscale")
        time.sleep(self.busy_settle)
        self.wait_complete(30.0)

    def wait_complete(self, timeout: float = 10.0) -> None:
        self.transport.set_timeout(timeout)
        try:
            self._q("*OPC?")
        finally:
            self.transport.set_timeout(self._timeout)

    def get_errors(self) -> list[str]:
        out = []
        for _ in range(64):
            resp = self._q(":SYSTem:ERRor?")
            m = re.match(r'\s*([+-]?\d+)\s*,\s*"?(.*?)"?\s*$', resp)
            if not m or int(m.group(1)) == 0:
                break
            out.append(f"{int(m.group(1))}: {m.group(2)}")
        return out

    # ------------------------------------------------------------------ channels

    def configure_channel(self, channel: int, config: ChannelConfig) -> None:
        self._check_channel(channel)
        c = f":CHANnel{channel}"
        # validate everything before sending anything
        if config.label is not None and not self._has_label:
            raise UnsupportedFeature(f"{self._model}: channel labels cannot be set over SCPI")
        if config.position not in (None, 0, 0.0):
            raise UnsupportedFeature(
                "Rigol has no separate vertical position; use offset (voltage at screen centre)"
            )
        if config.termination == Termination.FIFTY and not self._has_impedance:
            raise UnsupportedFeature(f"{self._model}: inputs are 1 MOhm only (no 50 Ohm termination)")
        bw = None
        if config.bandwidth_limit is not None:
            if config.bandwidth_limit == 0:
                bw = "OFF"
            else:
                allowed = BW_LIMITS[self.family]
                hit = [b for b in allowed if abs(b - config.bandwidth_limit) < 1]
                if not hit:
                    raise UnsupportedFeature(
                        f"{self._model}: bandwidth limit must be 0 (full) or one of "
                        f"{', '.join(f'{b / 1e6:g} MHz' for b in allowed)}"
                    )
                bw = f"{int(hit[0] / 1e6)}M"
        probe = None
        if config.probe_attenuation is not None:
            ratios = PROBE_RATIOS[self.family]
            probe = _nearest(config.probe_attenuation, ratios)
            if abs(probe - config.probe_attenuation) > 1e-9 * max(1.0, probe):
                raise UnsupportedFeature(
                    f"probe ratio {config.probe_attenuation:g} not available "
                    f"(1-2-5 steps {ratios[0]:g}..{ratios[-1]:g}; nearest {probe:g})"
                )

        if config.enabled is not None:
            self._w(f"{c}:DISPlay {1 if config.enabled else 0}")
        if config.label is not None:
            self._w(f"{c}:LABel:CONTent {config.label}")
            self._w(f"{c}:LABel:SHOW {1 if config.label else 0}")
        if probe is not None:  # probe first: scale and offset are in probe-scaled volts
            self._w(f"{c}:PROBe {_fmt(probe)}")
        if config.coupling is not None:
            self._w(f"{c}:COUPling {COUPLING_MAP[config.coupling]}")
        if config.termination is not None and self._has_impedance:
            self._w(f"{c}:IMPedance {TERMINATION_MAP[config.termination]}")
        if bw is not None:
            self._w(f"{c}:BWLimit {bw}")
        if config.scale is not None:
            self._w(f"{c}:SCALe {_fmt(config.scale)}")
        if config.offset is not None:
            self._w(f"{c}:OFFSet {_fmt(-config.offset)}")  # Rigol sign: see module docstring
        if config.invert is not None:
            self._w(f"{c}:INVert {1 if config.invert else 0}")

    def get_channel(self, channel: int) -> ChannelConfig:
        self._check_channel(channel)
        c = f":CHANnel{channel}"
        label = None
        if self._has_label:
            label = self._q(f"{c}:LABel:CONTent?").strip().strip('"')
        if self._has_impedance:
            term = _reverse(TERMINATION_MAP, self._q(f"{c}:IMPedance?"))
        else:
            term = Termination.MEG
        bw_raw = self._q(f"{c}:BWLimit?").upper()
        if bw_raw == "OFF":
            bw = 0.0
        else:
            m = re.fullmatch(r"\s*([\d.]+)\s*M\s*", bw_raw)
            bw = float(m.group(1)) * 1e6 if m else None
        return ChannelConfig(
            enabled=_bool(self._q(f"{c}:DISPlay?")),
            label=label,
            scale=_float(self._q(f"{c}:SCALe?")),
            offset=-_float(self._q(f"{c}:OFFSet?")) + 0.0,  # + 0.0 turns -0.0 into 0.0
            position=0.0,
            coupling=_reverse(COUPLING_MAP, self._q(f"{c}:COUPling?")),
            termination=term,
            bandwidth_limit=bw,
            probe_attenuation=_float(self._q(f"{c}:PROBe?")),
            invert=_bool(self._q(f"{c}:INVert?")),
        )

    # ------------------------------------------------------------------ trigger

    def _current_trigger_type(self) -> Optional[TriggerType]:
        return _reverse(TRIGGER_TYPE_MAP, self._q(":TRIGger:MODE?"))

    def _special_sources(self) -> dict[TriggerSource, str]:
        sources = dict(TRIGGER_SOURCES[self.family])
        if self.family == DS1000Z and self.num_channels > 2:
            sources.pop(TriggerSource.EXT)  # the 4-channel DS1000Z has no EXT input
        return sources

    def _trigger_source_from(self, resp: str):
        ch = _channel_from(resp)
        if ch is not None:
            return ch
        r = resp.strip().upper()
        for k, v in TRIGGER_SOURCES[self.family].items():
            if r == v.upper() or (v.upper() == "ACLINE" and r == "ACL"):
                return k
        return None

    def configure_trigger(self, config: TriggerConfig) -> None:
        special = config.source is not None and not isinstance(config.source, int)
        if config.source is not None and not special:
            self._check_channel(config.source)
        if special:
            sources = self._special_sources()
            if config.source not in sources:
                raise UnsupportedFeature(
                    f"{self._model}: no {config.source.value} trigger source "
                    f"(choices: channels, {', '.join(k.value for k in sources)})"
                )
            if config.source == TriggerSource.LINE and config.level is not None:
                raise UnsupportedFeature("the line (AC mains) trigger has no level")
            if config.type == TriggerType.PULSE_WIDTH or (
                config.type is None and self._current_trigger_type() == TriggerType.PULSE_WIDTH
            ):
                raise UnsupportedFeature("line / ext trigger sources are supported for edge triggers only")
        if config.coupling is not None and config.coupling not in TRIGGER_COUPLING_MAP:
            raise UnsupportedFeature(
                f"trigger coupling {config.coupling.value!r} not available "
                f"(supported: {', '.join(k.value for k in TRIGGER_COUPLING_MAP)})"
            )
        if config.type is not None:
            ttype = config.type
        elif any(
            v is not None
            for v in (config.source, config.slope, config.level, config.pulse_condition, config.pulse_width)
        ):
            ttype = self._current_trigger_type()
            if ttype is None:
                raise UnsupportedFeature("current trigger type is neither edge nor pulse; set type first")
        else:
            ttype = None
        pulse = ttype == TriggerType.PULSE_WIDTH
        if (config.pulse_condition is not None or config.pulse_width is not None) and not pulse:
            raise ScopeError("pulse_condition/pulse_width need trigger type pulse_width")
        if pulse and config.slope == TriggerSlope.EITHER:
            raise UnsupportedFeature("pulse width trigger polarity must be rising or falling")

        if config.type is not None:
            self._w(f":TRIGger:MODE {TRIGGER_TYPE_MAP[config.type]}")
        sub = ":TRIGger:PULSe" if pulse else ":TRIGger:EDGe"
        if config.source is not None:
            value = self._special_sources()[config.source] if special else f"CHAN{config.source}"
            self._w(f"{sub}:SOURce {value}")
        if config.level is not None:
            self._w(f"{sub}:LEVel {_fmt(config.level)}")
        if pulse and self.family == MSO5000:
            cond = config.pulse_condition
            if config.slope is not None:
                self._w(f":TRIGger:PULSe:POLarity {MSO5000_PULSE_POLARITY_MAP[config.slope]}")
            if cond is not None:
                self._w(f":TRIGger:PULSe:WHEN {MSO5000_PULSE_WHEN_MAP[cond]}")
            if config.pulse_width is not None:
                if cond is None:
                    cond = self._pulse_when()[1] or PulseCondition.GREATER_THAN
                self._w(f"{PULSE_WIDTH_CMD[cond]} {_fmt(config.pulse_width)}")
        elif pulse:
            cond = config.pulse_condition
            if config.slope is not None or cond is not None:
                if config.slope is None or cond is None:
                    cur_pol, cur_cond = self._pulse_when()
                else:
                    cur_pol = cur_cond = None
                pol = config.slope or cur_pol or TriggerSlope.RISING
                cond = cond or cur_cond or PulseCondition.GREATER_THAN
                self._w(f":TRIGger:PULSe:WHEN {PULSE_WHEN_MAP[(pol, cond)]}")
            if config.pulse_width is not None:
                if cond is None:
                    cond = self._pulse_when()[1] or PulseCondition.GREATER_THAN
                self._w(f"{PULSE_WIDTH_CMD[cond]} {_fmt(config.pulse_width)}")
        elif config.slope is not None:
            self._w(f":TRIGger:EDGe:SLOPe {TRIGGER_SLOPE_MAP[config.slope]}")
        if config.coupling is not None:
            self._w(f":TRIGger:COUPling {TRIGGER_COUPLING_MAP[config.coupling]}")
        if config.holdoff is not None:
            self._w(f":TRIGger:HOLDoff {_fmt(config.holdoff)}")
        if config.mode is not None:
            if config.mode == TriggerMode.SINGLE:
                self.single()
            else:
                self._w(f":TRIGger:SWEep {TRIGGER_MODE_MAP[config.mode]}")

    def _pulse_when(self) -> tuple[Optional[TriggerSlope], Optional[PulseCondition]]:
        resp = self._q(":TRIGger:PULSe:WHEN?")
        if self.family == MSO5000:
            # polarity is not read back: :TRIGger:PULSe:POLarity? is missing on older firmware
            return None, _reverse(MSO5000_PULSE_WHEN_MAP, resp)
        key = _reverse(PULSE_WHEN_MAP, resp)
        return key if key is not None else (None, None)

    def get_trigger(self) -> TriggerConfig:
        ttype = self._current_trigger_type()
        pulse = ttype == TriggerType.PULSE_WIDTH
        sub = ":TRIGger:PULSe" if pulse else ":TRIGger:EDGe"
        src = level = slope = cond = width = None
        if ttype is not None:
            src = self._trigger_source_from(self._q(f"{sub}:SOURce?"))
            level = None if src == TriggerSource.LINE else _float(self._q(f"{sub}:LEVel?"))
            if pulse:
                slope, cond = self._pulse_when()
                if cond is not None:
                    width = _float(self._q(PULSE_WIDTH_CMD[cond] + "?"))
            else:
                slope = _reverse(TRIGGER_SLOPE_MAP, self._q(":TRIGger:EDGe:SLOPe?"))
        return TriggerConfig(
            type=ttype,
            source=src,
            level=level,
            slope=slope,
            coupling=_reverse(TRIGGER_COUPLING_MAP, self._q(":TRIGger:COUPling?")),
            mode=_reverse(TRIGGER_MODE_MAP, self._q(":TRIGger:SWEep?")),
            holdoff=_float(self._q(":TRIGger:HOLDoff?")),
            pulse_condition=cond,
            pulse_width=width,
        )

    def force_trigger(self) -> None:
        self._w(":TFORce")

    # ------------------------------------------------------------------ timebase

    @property
    def _divisions(self) -> int:
        return H_DIVISIONS[self.family]

    @staticmethod
    def _split_offset(offset: float, width: float) -> tuple[float, float]:
        """Rigol centre time -> (position %, delay s)."""
        if width <= 0:
            return 50.0, offset
        pos = min(100.0, max(0.0, 50.0 - offset / width * 100.0))
        delay = offset - (50.0 - pos) / 100.0 * width
        if abs(delay) < 1e-12 * max(1.0, abs(width)):
            delay = 0.0
        return pos, delay

    def configure_timebase(self, config: TimebaseConfig) -> None:
        if config.position is not None and not 0 <= config.position <= 100:
            raise ScopeError("timebase position must be 0..100 %")
        if config.scale is not None:
            self._w(f":TIMebase:MAIN:SCALe {_fmt(config.scale)}")
        if config.position is None and config.delay is None:
            return
        scale = config.scale if config.scale is not None else _float(self._q(":TIMebase:MAIN:SCALe?"))
        width = scale * self._divisions
        pos, delay = config.position, config.delay
        if pos is None:
            pos = self._split_offset(_float(self._q(":TIMebase:MAIN:OFFSet?")), width)[0]
        if delay is None:
            delay = 0.0
        offset = delay + (50.0 - pos) / 100.0 * width
        self._w(f":TIMebase:MAIN:OFFSet {_fmt(offset)}")

    def get_timebase(self) -> TimebaseConfig:
        scale = _float(self._q(":TIMebase:MAIN:SCALe?"))
        offset = _float(self._q(":TIMebase:MAIN:OFFSet?"))
        pos, delay = self._split_offset(offset, scale * self._divisions)
        return TimebaseConfig(scale=scale, position=pos, delay=delay)

    # ------------------------------------------------------------------ acquisition

    def _mdepth_arg(self, points: int) -> str:
        if self.family != MSO5000:
            return str(points)
        # MSO5000 family takes 1k/10k/.../1M/... style values
        for div, suffix in ((1_000_000, "M"), (1_000, "k")):
            if points >= div and points % div == 0:
                return f"{points // div}{suffix}"
        return str(points)

    def configure_acquisition(self, config: AcquisitionConfig) -> None:
        if config.sample_rate is not None:
            raise UnsupportedFeature(
                "Rigol sample rate cannot be set directly; it follows from timebase and memory depth"
            )
        if config.averages is not None and config.averages & (config.averages - 1):
            raise ScopeError(f"Rigol averages must be a power of 2, got {config.averages}")
        if config.mode is not None:
            self._w(f":ACQuire:TYPE {ACQ_MODE_MAP[config.mode]}")
        if config.averages is not None:
            self._w(f":ACQuire:AVERages {config.averages}")
        if config.record_length is not None:
            self._w(f":ACQuire:MDEPth {self._mdepth_arg(config.record_length)}")

    @staticmethod
    def _parse_points(resp: str) -> Optional[int]:
        m = re.fullmatch(r"\s*([\d.eE+-]+)\s*([kKmM]?)\s*(?:pts|PTS)?\s*", resp)
        if not m:
            return None
        mult = {"": 1, "K": 1_000, "M": 1_000_000}[m.group(2).upper()]
        try:
            return int(round(float(m.group(1)) * mult))
        except ValueError:
            return None

    def get_acquisition(self) -> AcquisitionConfig:
        mode = _reverse(ACQ_MODE_MAP, self._q(":ACQuire:TYPE?"))
        avg = int(_float(self._q(":ACQuire:AVERages?")))
        sr = _float(self._q(":ACQuire:SRATe?"))
        rl = self._parse_points(self._q(":ACQuire:MDEPth?"))
        if rl is None:  # AUTO: memory depth = sample rate * displayed time
            scale = _float(self._q(":TIMebase:MAIN:SCALe?"))
            rl = int(round(sr * scale * self._divisions)) or None
        return AcquisitionConfig(
            mode=mode, averages=avg if avg >= 2 else None, record_length=rl, sample_rate=sr
        )

    def run(self) -> None:
        if _mnemonic_matches(self._q(":TRIGger:SWEep?"), "SINGle"):
            self._w(f":TRIGger:SWEep {self._sweep_before_single}")
        self._w(":RUN")

    def stop(self) -> None:
        self._w(":STOP")

    def single(self) -> None:
        sweep = self._q(":TRIGger:SWEep?")
        if not _mnemonic_matches(sweep, "SINGle"):
            mode = _reverse(TRIGGER_MODE_MAP, sweep)
            self._sweep_before_single = TRIGGER_MODE_MAP.get(mode, "AUTO")
        self._w(":SINGle")
        self._single_at = time.monotonic()
        self._armed_seen = False

    def get_run_state(self) -> RunState:
        if self._q(":TRIGger:STATus?").upper() == "STOP":
            return RunState.STOP
        if _mnemonic_matches(self._q(":TRIGger:SWEep?"), "SINGle"):
            return RunState.SINGLE
        return RunState.RUN

    def is_triggered(self) -> bool:
        # after :SINGle the status goes WAIT -> (TD) -> STOP once the record is complete.
        # :SINGle is processed asynchronously, so right after it the status can still read
        # the old STOP: only trust STOP once a non-STOP status was seen, or after a grace
        # period (a fast trigger can finish before the first poll).
        if self._q(":TRIGger:STATus?").upper() != "STOP":
            self._armed_seen = True
            return False
        if self._armed_seen or self._single_at is None:
            return True
        if time.monotonic() - self._single_at >= SINGLE_ARM_GRACE:
            self._armed_seen = True
            return True
        return False

    # ------------------------------------------------------------------ measurements

    def _meas_item(self, type: MeasurementType) -> str:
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
            raise ScopeError(f"{type.value} takes a single source")
        self._meas_item(type)

    @staticmethod
    def _sources(source: int, source2: Optional[int]) -> str:
        return f"CHAN{source}" + (f",CHAN{source2}" if source2 is not None else "")

    @staticmethod
    def _scaled(type: MeasurementType, v: Optional[float]) -> Optional[float]:
        if v is not None and type in RATIO_ITEMS:
            return v * 100.0
        return v

    def _query_value(self, type: MeasurementType, source: int, source2: Optional[int]) -> Optional[float]:
        item, src = self._meas_item(type), self._sources(source, source2)
        if self.family == DS2000:
            resp = self._q(f":MEASure:{item}? {src}")
        else:
            resp = self._q(f":MEASure:ITEM? {item},{src}")
        return self._scaled(type, _value(resp))

    def measure(
        self, type: MeasurementType, source: int, source2: Optional[int] = None
    ) -> MeasurementResult:
        self._validate_meas(type, source, source2)
        return MeasurementResult(
            type=type,
            source=source,
            source2=source2,
            value=self._query_value(type, source, source2),
            unit=MEASUREMENT_UNITS[type],
        )

    def add_measurement(
        self, type: MeasurementType, source: int, source2: Optional[int] = None
    ) -> int:
        self._validate_meas(type, source, source2)
        key = (type, source, source2)
        if key in self._screen_meas:
            return self._screen_meas.index(key) + 1
        if len(self._screen_meas) >= MEAS_SLOTS[self.family]:
            raise ScopeError(f"all {MEAS_SLOTS[self.family]} measurement slots are in use")
        item, src = self._meas_item(type), self._sources(source, source2)
        if self.family == DS2000:
            self._w(f":MEASure:{item} {src}")
        else:
            self._w(f":MEASure:ITEM {item},{src}")
        self._w(":MEASure:STATistic:DISPlay 1")
        self._screen_meas.append(key)
        return len(self._screen_meas)

    def _read_stats(self, type: MeasurementType, source: int, source2: Optional[int]) -> dict:
        item, src = self._meas_item(type), self._sources(source, source2)
        out = {}
        if self.family == DS2000:
            for field, suffix in DS2000_STAT_SUFFIX.items():
                out[field] = _value(self._q(f":MEASure:{item}:{suffix}? {src}"))
        else:
            for field, stype in STAT_TYPE_MAP.items():
                out[field] = _value(self._q(f":MEASure:STATistic:ITEM? {stype},{item},{src}"))
        if type in RATIO_ITEMS:
            # std dev of a ratio scales the same way
            out = {k: self._scaled(type, v) for k, v in out.items()}
        return out

    def get_measurements(self) -> list[MeasurementResult]:
        out = []
        for type, source, source2 in self._screen_meas:
            out.append(
                MeasurementResult(
                    type=type,
                    source=source,
                    source2=source2,
                    value=self._query_value(type, source, source2),
                    unit=MEASUREMENT_UNITS[type],
                    **self._read_stats(type, source, source2),
                )
            )
        return out

    def clear_measurements(self) -> None:
        self._w(MEAS_CLEAR_CMD[self.family])
        self._screen_meas.clear()

    # ------------------------------------------------------------------ waveform

    def _preamble(self) -> dict:
        vals = [v.strip() for v in self._q(":WAVeform:PREamble?").split(",")]
        if len(vals) < 10:
            raise ScopeError(f"unexpected waveform preamble {vals!r}")
        keys = ("format", "type", "points", "count", "xinc", "xorig", "xref", "yinc", "yorig", "yref")
        p = dict(zip(keys, (float(v) for v in vals[:10])))
        p["points"] = int(p["points"])
        return p

    def get_waveform(self, channel: int, max_points: Optional[int] = None) -> Waveform:
        self._check_channel(channel)
        self._w(f":WAVeform:SOURce CHAN{channel}")
        self._w(":WAVeform:FORMat BYTE")
        self._w(":WAVeform:MODE NORMal")
        pre = self._preamble()
        if max_points and max_points > pre["points"] and self.get_run_state() == RunState.STOP:
            # deep memory: only readable while stopped
            self._w(":WAVeform:MODE RAW")
            pre = self._preamble()
            if self.family == DS2000:
                data = self._read_raw_ds2000(pre["points"])
            else:
                data = self._read_raw_chunked(pre["points"])
        else:
            data = self._with_timeout(30.0, self.transport.query_binary, ":WAVeform:DATA?")
        n = len(data)
        step = 1
        if max_points and n > max_points:
            step = math.ceil(n / max_points)
            data = data[::step]
        yinc, yorig, yref = pre["yinc"], pre["yorig"], pre["yref"]
        if self._yorigin_in_volts(channel, yorig, yinc):
            y = [(b - yref) * yinc - yorig for b in data]
        else:
            y = [(b - yorig - yref) * yinc for b in data]
        x0 = pre["xorig"] - pre["xref"] * pre["xinc"]
        return Waveform(channel=channel, x0=x0, dx=pre["xinc"] * step, y=y)

    def _yorigin_in_volts(self, channel: int, yorig: float, yinc: float) -> bool:
        """The programming guides define YORigin in ADC counts (= OFFSet / YINCrement), but
        DS2000 firmware 00.02.01 (DS2302) returns the channel offset in volts. Decide by
        comparing both readings with the channel's actual :OFFSet."""
        if yorig == 0 or not yinc:
            return False  # both formulas agree
        try:
            off = float(self._q(f":CHANnel{channel}:OFFSet?"))
        except ValueError:
            return False
        return abs(yorig - off) < abs(yorig * yinc - off)

    def _read_raw_ds2000(self, points: int) -> bytes:
        """DS2000 internal-memory read (DS2000 guide :WAVeform:DATA?, also sigrok and the
        ds2000 package): RESet, BEGin, then :WAVeform:DATA? until :WAVeform:STATus? says
        IDLE (each block has its own TMC header), then END."""
        self._w(":WAVeform:RESet")
        self._w(":WAVeform:BEGin")
        raw = bytearray()
        try:
            for _ in range(DS2000_RAW_MAX_BLOCKS):
                idle = self._q(":WAVeform:STATus?").upper().startswith("IDLE")
                raw += self._with_timeout(30.0, self.transport.query_binary, ":WAVeform:DATA?")
                if idle or len(raw) >= points:
                    break
        finally:
            self._w(":WAVeform:END")
        return bytes(raw[:points])

    def _read_raw_chunked(self, points: int) -> bytes:
        """DS1000Z / MSO5000 internal-memory read in :WAVeform:STARt/STOP windows."""
        raw = bytearray()
        start = 1
        while start <= points:
            stop = min(points, start + RAW_CHUNK - 1)
            self._w(f":WAVeform:STARt {start}")
            self._w(f":WAVeform:STOP {stop}")
            chunk = self._with_timeout(30.0, self.transport.query_binary, ":WAVeform:DATA?")
            if not chunk:
                break
            raw += chunk
            start = stop + 1
        return bytes(raw)

    # ------------------------------------------------------------------ screenshot

    def screenshot(self, fmt: ImageFormat = ImageFormat.PNG) -> bytes:
        if self.family == DS2000:
            if fmt == ImageFormat.JPG:
                raise UnsupportedFeature(f"{self._model}: screenshots are BMP only (PNG is converted here)")
            data = self._with_timeout(60.0, self.transport.query_binary, ":DISPlay:DATA?")
            start = data.find(b"BM")
            if start < 0:
                raise ScopeError("screenshot: response is not a BMP")
            data = data[start:]
            return bmp_to_png(data) if fmt == ImageFormat.PNG else data
        typ = IMAGE_FORMAT_MAP[self.family][fmt]
        cmd = f":DISPlay:DATA? ON,OFF,{typ}" if self.family == DS1000Z else f":DISPlay:DATA? {typ}"
        return self._with_timeout(60.0, self.transport.query_binary, cmd)

    # ------------------------------------------------------------------ setups

    def get_setup(self) -> bytes:
        data = self._with_timeout(30.0, self.transport.query_binary, ":SYSTem:SETup?")
        if not data:
            raise ScopeError("empty setup from scope")
        return data

    def _write_binary(self, header: str, payload: bytes) -> None:
        """Send ``header`` followed by ``payload`` as an IEEE 488.2 definite-length block."""
        n = str(len(payload))
        msg = header.encode("ascii") + b" #" + str(len(n)).encode() + n.encode() + payload + b"\n"
        t = self.transport
        if hasattr(t, "write_raw"):
            t.write_raw(msg)
        else:
            raise UnsupportedFeature("set_setup needs a transport that can write binary data")

    def set_setup(self, data: bytes) -> None:
        if not data:
            raise ScopeError("empty setup")
        self._write_binary(":SYSTem:SETup", data)
        self.wait_complete(30.0)
        self._wait_settled()

    def _slot_path(self, slot: int) -> str:
        if self.family != MSO5000:
            raise UnsupportedFeature(
                f"{self._model}: internal setup slots are not addressable over SCPI "
                "(use get_setup/set_setup or save_setup_file instead)"
            )
        if slot not in SETUP_SLOTS:
            raise ScopeError(f"setup slot {slot} out of range {SETUP_SLOTS.start}..{SETUP_SLOTS.stop - 1}")
        return MSO5000_SETUP_PATH.format(slot=slot)

    def save_setup_slot(self, slot: int) -> None:
        self._w(f":SAVE:SETup {self._slot_path(slot)}")
        self.wait_complete(30.0)

    def recall_setup_slot(self, slot: int) -> None:
        self._w(f":LOAD:SETup {self._slot_path(slot)}")
        self.wait_complete(30.0)
