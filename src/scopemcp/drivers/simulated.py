"""In-memory scope for development and tests without hardware.

Channel n carries a sine of (n * 1 kHz), amplitude n V, so measurements return
predictable numbers. Math traces F1..F4 compute add / subtract / multiply / divide,
negate, abs, square, sqrt, integral, derivative, average, reciprocal and rescale on
those signals (no FFT). Resource string: ``sim://`` (optionally ``sim://8`` for 8 channels).
"""

from __future__ import annotations

import json
import math
import struct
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
    MathConfig,
    MathOperation,
    MeasurementResult,
    MeasurementType,
    RunState,
    Termination,
    TimebaseConfig,
    TriggerConfig,
    TriggerCoupling,
    TriggerMode,
    TriggerSlope,
    TriggerType,
    TWO_SOURCE_MATH,
    Waveform,
)

_MATH_SYMBOLS = {
    MathOperation.ADD: "+",
    MathOperation.SUBTRACT: "-",
    MathOperation.MULTIPLY: "*",
    MathOperation.DIVIDE: "/",
}


class _NullTransport:
    def __init__(self, resource: str):
        self.resource = resource

    def write(self, cmd: str) -> None:
        pass

    def query(self, cmd: str) -> str:
        return ""

    def query_binary(self, cmd: str) -> bytes:
        return b""

    def set_timeout(self, seconds: float) -> None:
        pass

    def close(self) -> None:
        pass


def _merge(current, update):
    data = current.model_dump()
    data.update(update.model_dump(exclude_none=True))
    return type(current)(**data)


def _tiny_png(width: int = 8, height: int = 8) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    raw = b"".join(b"\x00" + b"\x20\x80\x20" * width for _ in range(height))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


class SimulatedScope(Scope):
    driver_name = "simulated"
    math_slots = 4

    def __init__(self, resource: str = "sim://", channels: int = 4):
        self._channels_n = channels
        super().__init__(_NullTransport(resource), idn=f"SIMULATED,SIM{channels}000,0001,1.0")
        self._defaults()
        self._slots: dict[int, bytes] = {}

    def _detect_channel_count(self) -> int:
        return self._channels_n

    def _defaults(self) -> None:
        self._ch = {
            n: ChannelConfig(
                enabled=n == 1,
                label=f"C{n}",
                scale=1.0,
                offset=0.0,
                position=0.0,
                coupling=Coupling.DC,
                termination=Termination.MEG,
                bandwidth_limit=0.0,
                probe_attenuation=1.0,
                invert=False,
            )
            for n in range(1, self.num_channels + 1)
        }
        self._trig = TriggerConfig(
            type=TriggerType.EDGE,
            source=1,
            level=0.0,
            slope=TriggerSlope.RISING,
            coupling=TriggerCoupling.DC,
            mode=TriggerMode.AUTO,
            holdoff=0.0,
        )
        self._tb = TimebaseConfig(scale=200e-6, position=50.0, delay=0.0)
        self._acq = AcquisitionConfig(
            mode=AcquisitionMode.SAMPLE, averages=16, record_length=10000, sample_rate=1e9
        )
        self._state = RunState.RUN
        self._table: list[tuple[MeasurementType, int, Optional[int]]] = []
        self._math = {
            n: MathConfig(enabled=False, operation=MathOperation.ADD, source1="C1", source2="C2",
                          label="", scale=1.0, offset=0.0, rescale_gain=1.0, rescale_offset=0.0,
                          averages=16)
            for n in range(1, self.math_slots + 1)
        }

    # general
    def reset(self) -> None:
        self._defaults()

    def autoset(self) -> None:
        for n in self._ch:
            self._ch[n] = _merge(self._ch[n], ChannelConfig(enabled=True, scale=n / 2.5))

    def wait_complete(self, timeout: float = 10.0) -> None:
        pass

    # channels
    def configure_channel(self, channel: int, config: ChannelConfig) -> None:
        self._check_channel(channel)
        self._ch[channel] = _merge(self._ch[channel], config)

    def get_channel(self, channel: int) -> ChannelConfig:
        self._check_channel(channel)
        return self._ch[channel].model_copy()

    # trigger
    def configure_trigger(self, config: TriggerConfig) -> None:
        if isinstance(config.source, int):
            self._check_channel(config.source)
        self._trig = _merge(self._trig, config)
        if config.mode == TriggerMode.SINGLE:
            self._state = RunState.SINGLE

    def get_trigger(self) -> TriggerConfig:
        return self._trig.model_copy()

    def force_trigger(self) -> None:
        if self._state == RunState.SINGLE:
            self._state = RunState.STOP

    # timebase / acquisition
    def configure_timebase(self, config: TimebaseConfig) -> None:
        self._tb = _merge(self._tb, config)

    def get_timebase(self) -> TimebaseConfig:
        return self._tb.model_copy()

    def configure_acquisition(self, config: AcquisitionConfig) -> None:
        self._acq = _merge(self._acq, config)

    def get_acquisition(self) -> AcquisitionConfig:
        return self._acq.model_copy()

    def run(self) -> None:
        self._state = RunState.RUN

    def stop(self) -> None:
        self._state = RunState.STOP

    def single(self) -> None:
        # a simulated signal is always present, so the single shot completes at once
        self._state = RunState.STOP

    def get_run_state(self) -> RunState:
        return self._state

    def is_triggered(self) -> bool:
        return self._state == RunState.STOP

    # signal model
    def _signal(self, ch: int):
        f = 1e3 * ch
        a = float(ch)
        return f, a

    def measure(self, type: MeasurementType, source: int, source2: Optional[int] = None) -> MeasurementResult:
        self._check_channel(source)
        if type in (MeasurementType.DELAY, MeasurementType.PHASE):
            if source2 is None:
                raise ScopeError(f"{type.value} needs source2")
            self._check_channel(source2)
        f, a = self._signal(source)
        values = {
            MeasurementType.FREQUENCY: f,
            MeasurementType.PERIOD: 1 / f,
            MeasurementType.AMPLITUDE: 2 * a,
            MeasurementType.PK_PK: 2 * a,
            MeasurementType.MAXIMUM: a,
            MeasurementType.MINIMUM: -a,
            MeasurementType.MEAN: 0.0,
            MeasurementType.RMS: a / math.sqrt(2),
            MeasurementType.HIGH: a,
            MeasurementType.LOW: -a,
            MeasurementType.RISE_TIME: 0.2952 / f,  # 10-90 % of a sine
            MeasurementType.FALL_TIME: 0.2952 / f,
            MeasurementType.POSITIVE_WIDTH: 0.5 / f,
            MeasurementType.NEGATIVE_WIDTH: 0.5 / f,
            MeasurementType.DUTY_CYCLE: 50.0,
            MeasurementType.POSITIVE_OVERSHOOT: 0.0,
            MeasurementType.NEGATIVE_OVERSHOOT: 0.0,
            MeasurementType.DELAY: 0.0,
            MeasurementType.PHASE: 0.0,
        }
        return MeasurementResult(
            type=type, source=source, source2=source2, value=values[type], unit=MEASUREMENT_UNITS[type]
        )

    def add_measurement(self, type: MeasurementType, source: int, source2: Optional[int] = None) -> int:
        self.measure(type, source, source2)  # validates
        self._table.append((type, source, source2))
        return len(self._table)

    def get_measurements(self) -> list[MeasurementResult]:
        out = []
        for t, s, s2 in self._table:
            r = self.measure(t, s, s2)
            r.mean = r.minimum = r.maximum = r.value
            r.std_dev = 0.0
            r.count = 1
            out.append(r)
        return out

    def clear_measurements(self) -> None:
        self._table.clear()

    # data
    def get_waveform(self, channel: int, max_points: Optional[int] = None) -> Waveform:
        self._check_channel(channel)
        n = self._acq.record_length or 10000
        if max_points:
            n = min(n, max_points)
        span = self._tb.scale * 10
        dx = span / n
        x0 = -span * (self._tb.position or 50.0) / 100.0
        f, a = self._signal(channel)
        y = [a * math.sin(2 * math.pi * f * (x0 + i * dx)) for i in range(n)]
        return Waveform(channel=channel, x0=x0, dx=dx, y=y, source=f"C{channel}")

    # math
    def _math_source(self, name: str, slot: int) -> str:
        t = name.strip().upper()
        kind, num = t[:1], t[1:]
        if kind not in ("C", "F") or not num.isdigit():
            raise ScopeError(f"math source {name!r} must be C1..C{self.num_channels} or F1..F{self.math_slots}")
        if kind == "C":
            self._check_channel(int(num))
        elif int(num) == slot or not 1 <= int(num) <= self.math_slots:
            raise ScopeError(f"math source {t} not allowed for F{slot}")
        return t

    def configure_math(self, slot: int, config: MathConfig) -> None:
        self._check_math_slot(slot)
        if config.operation == MathOperation.FFT:
            raise UnsupportedFeature("the simulator has no FFT math")
        update = config.model_copy(update={"equation": None})
        if config.source1 is not None:
            update.source1 = self._math_source(config.source1, slot)
        if config.source2 is not None:
            update.source2 = self._math_source(config.source2, slot)
        self._math[slot] = _merge(self._math[slot], update)

    def get_math(self, slot: int) -> MathConfig:
        self._check_math_slot(slot)
        m = self._math[slot]
        op = m.operation
        if op in TWO_SOURCE_MATH:
            eq = f"({m.source1}{_MATH_SYMBOLS[op]}{m.source2})"
        else:
            eq = f"{op.value}({m.source1})"
        two = op in TWO_SOURCE_MATH
        return m.model_copy(update={
            "equation": eq,
            "source2": m.source2 if two else None,
            "rescale_gain": m.rescale_gain if op == MathOperation.RESCALE else None,
            "rescale_offset": m.rescale_offset if op == MathOperation.RESCALE else None,
            "averages": m.averages if op == MathOperation.AVERAGE else None,
        })

    def get_math_waveform(self, slot: int, max_points: Optional[int] = None) -> Waveform:
        self._check_math_slot(slot)
        if not self._math[slot].enabled:
            raise ScopeError(f"F{slot} has no waveform data (is it enabled and acquired?)")
        return self._compute_math(slot, max_points, depth=0)

    def _compute_math(self, slot: int, max_points: Optional[int], depth: int) -> Waveform:
        if depth > self.math_slots:
            raise ScopeError("math traces reference each other in a loop")
        m = self._math[slot]

        def trace(name: str) -> Waveform:
            if name.startswith("F"):
                return self._compute_math(int(name[1:]), max_points, depth + 1)
            return self.get_waveform(int(name[1:]), max_points=max_points)

        a = trace(m.source1)
        x, dx = a.y, a.dx
        op = m.operation
        if op in TWO_SOURCE_MATH:
            b = trace(m.source2).y
            fn = {
                MathOperation.ADD: lambda u, v: u + v,
                MathOperation.SUBTRACT: lambda u, v: u - v,
                MathOperation.MULTIPLY: lambda u, v: u * v,
                MathOperation.DIVIDE: lambda u, v: u / v if v else 0.0,  # 0 where source2 is 0
            }[op]
            y = [fn(u, v) for u, v in zip(x, b)]
        elif op == MathOperation.INTEGRAL:
            y, acc = [], 0.0
            for v in x:
                acc += v * dx
                y.append(acc)
        elif op == MathOperation.DERIVATIVE:
            y = [(x[i + 1] - x[i]) / dx for i in range(len(x) - 1)] + ([0.0] if x else [])
        else:
            g, o = m.rescale_gain or 0.0, m.rescale_offset or 0.0
            fn = {
                MathOperation.NEGATE: lambda v: -v,
                MathOperation.ABS: abs,
                MathOperation.SQUARE: lambda v: v * v,
                MathOperation.SQRT: lambda v: math.sqrt(v) if v > 0 else 0.0,
                MathOperation.RECIPROCAL: lambda v: 1.0 / v if v else 0.0,
                MathOperation.RESCALE: lambda v: g * v + o,
                MathOperation.AVERAGE: lambda v: v,  # the simulated signal never changes
            }[op]
            y = [fn(v) for v in x]
        return Waveform(channel=slot, x0=a.x0, dx=dx, y=y, source=f"F{slot}")

    # screenshots
    def screenshot(self, fmt: ImageFormat = ImageFormat.PNG) -> bytes:
        if fmt != ImageFormat.PNG:
            raise ScopeError("simulator only renders PNG")
        return _tiny_png()

    # setups
    def get_setup(self) -> bytes:
        state = {
            "channels": {str(k): v.model_dump(mode="json") for k, v in self._ch.items()},
            "trigger": self._trig.model_dump(mode="json"),
            "timebase": self._tb.model_dump(mode="json"),
            "acquisition": self._acq.model_dump(mode="json"),
        }
        return json.dumps(state).encode()

    def set_setup(self, data: bytes) -> None:
        state = json.loads(data)
        self._ch = {int(k): ChannelConfig(**v) for k, v in state["channels"].items()}
        self._trig = TriggerConfig(**state["trigger"])
        self._tb = TimebaseConfig(**state["timebase"])
        self._acq = AcquisitionConfig(**state["acquisition"])

    def save_setup_slot(self, slot: int) -> None:
        self._slots[slot] = self.get_setup()

    def recall_setup_slot(self, slot: int) -> None:
        if slot not in self._slots:
            raise ScopeError(f"setup slot {slot} is empty")
        self.set_setup(self._slots[slot])
