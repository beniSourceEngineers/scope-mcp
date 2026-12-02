"""Vendor-neutral data models shared by every scope driver and the MCP server.

All values are in SI base units (V, s, Hz, Ohm) unless the field name says otherwise.
Fields left as ``None`` in a config mean "do not change this setting".
"""

from __future__ import annotations

from enum import Enum
from typing import Annotated, Optional, Union

from pydantic import BaseModel, Field


# --------------------------------------------------------------------------- enums


class Coupling(str, Enum):
    DC = "dc"
    AC = "ac"
    GND = "gnd"


class Termination(str, Enum):
    MEG = "1M"   # 1 MOhm
    FIFTY = "50"  # 50 Ohm


class TriggerType(str, Enum):
    EDGE = "edge"
    PULSE_WIDTH = "pulse_width"


class TriggerSource(str, Enum):
    """Trigger sources other than an analog channel (which is given as its number)."""

    LINE = "line"  # AC mains
    EXT = "ext"  # external trigger input (Tektronix: Aux In)
    EXT5 = "ext5"  # external input / 5 (Rigol DS2000)
    EXT10 = "ext10"  # external input / 10


class TriggerSlope(str, Enum):
    RISING = "rising"
    FALLING = "falling"
    EITHER = "either"


class TriggerMode(str, Enum):
    AUTO = "auto"
    NORMAL = "normal"
    SINGLE = "single"


class TriggerCoupling(str, Enum):
    DC = "dc"
    AC = "ac"
    HF_REJECT = "hf_reject"
    LF_REJECT = "lf_reject"
    NOISE_REJECT = "noise_reject"


class PulseCondition(str, Enum):
    LESS_THAN = "less_than"
    GREATER_THAN = "greater_than"


class AcquisitionMode(str, Enum):
    SAMPLE = "sample"
    PEAK_DETECT = "peak_detect"
    HIGH_RES = "high_res"
    AVERAGE = "average"


class RunState(str, Enum):
    RUN = "run"
    STOP = "stop"
    SINGLE = "single"


class MeasurementType(str, Enum):
    FREQUENCY = "frequency"
    PERIOD = "period"
    AMPLITUDE = "amplitude"
    PK_PK = "pk_pk"
    MAXIMUM = "maximum"
    MINIMUM = "minimum"
    MEAN = "mean"
    RMS = "rms"
    HIGH = "high"
    LOW = "low"
    RISE_TIME = "rise_time"
    FALL_TIME = "fall_time"
    POSITIVE_WIDTH = "positive_width"
    NEGATIVE_WIDTH = "negative_width"
    DUTY_CYCLE = "duty_cycle"
    POSITIVE_OVERSHOOT = "positive_overshoot"
    NEGATIVE_OVERSHOOT = "negative_overshoot"
    DELAY = "delay"  # needs source2
    PHASE = "phase"  # needs source2


class MathOperation(str, Enum):
    """Operation of a math trace (F1..Fn on LeCroy). Which ones exist depends on the driver."""

    ADD = "add"  # source1 + source2
    SUBTRACT = "subtract"  # source1 - source2
    MULTIPLY = "multiply"  # source1 * source2
    DIVIDE = "divide"  # source1 / source2
    NEGATE = "negate"  # -source1
    ABS = "abs"
    SQUARE = "square"
    SQRT = "sqrt"
    INTEGRAL = "integral"
    DERIVATIVE = "derivative"
    AVERAGE = "average"  # over sweeps, see MathConfig.averages
    RECIPROCAL = "reciprocal"  # 1 / source1
    RESCALE = "rescale"  # rescale_gain * source1 + rescale_offset
    FFT = "fft"


#: Operations that take two sources.
TWO_SOURCE_MATH = frozenset(
    {MathOperation.ADD, MathOperation.SUBTRACT, MathOperation.MULTIPLY, MathOperation.DIVIDE}
)


class ImageFormat(str, Enum):
    PNG = "png"
    BMP = "bmp"
    JPG = "jpg"


# --------------------------------------------------------------------------- info


class ScopeInfo(BaseModel):
    vendor: str
    model: str
    serial: str = ""
    firmware: str = ""
    driver: str
    analog_channels: int
    resource: str = ""


# --------------------------------------------------------------------------- configs


class ChannelConfig(BaseModel):
    """Vertical setup of one analog channel. ``None`` = leave unchanged."""

    enabled: Optional[bool] = None
    label: Optional[str] = Field(None, description="Display name shown on screen, e.g. 'VBUS'")
    scale: Optional[float] = Field(None, gt=0, description="Volts per division")
    offset: Optional[float] = Field(
        None,
        description="Vertical offset in V: the voltage shown at the vertical centre of the "
        "screen (with position 0). Tektronix convention; drivers convert vendor signs.",
    )
    position: Optional[float] = Field(None, description="Vertical position in divisions")
    coupling: Optional[Coupling] = None
    termination: Optional[Termination] = None
    bandwidth_limit: Optional[float] = Field(
        None, ge=0, description="Bandwidth limit in Hz, 0 = full bandwidth"
    )
    probe_attenuation: Optional[float] = Field(None, gt=0, description="e.g. 10 for a 10:1 probe")
    invert: Optional[bool] = None


class TriggerConfig(BaseModel):
    """Trigger setup. ``None`` = leave unchanged."""

    type: Optional[TriggerType] = None
    source: Optional[Union[Annotated[int, Field(ge=1)], TriggerSource]] = Field(
        None,
        description="Analog channel number (1, 2, ...) or 'line' (AC mains), 'ext', 'ext5', "
        "'ext10' (external input, divided). Line is an edge trigger without level/coupling.",
    )
    level: Optional[float] = Field(None, description="Trigger level in V")
    slope: Optional[TriggerSlope] = None
    coupling: Optional[TriggerCoupling] = None
    mode: Optional[TriggerMode] = None
    holdoff: Optional[float] = Field(None, ge=0, description="Holdoff time in s")
    # pulse width trigger
    pulse_condition: Optional[PulseCondition] = None
    pulse_width: Optional[float] = Field(None, gt=0, description="Pulse width limit in s")


class TimebaseConfig(BaseModel):
    scale: Optional[float] = Field(None, gt=0, description="Seconds per division")
    position: Optional[float] = Field(
        None, description="Trigger position as percent of screen (0..100, 50 = centre)"
    )
    delay: Optional[float] = Field(None, description="Horizontal delay in s")


class AcquisitionConfig(BaseModel):
    mode: Optional[AcquisitionMode] = None
    averages: Optional[int] = Field(None, ge=2, description="Number of averages (mode=average)")
    record_length: Optional[int] = Field(None, gt=0, description="Points per record")
    sample_rate: Optional[float] = Field(None, gt=0, description="Samples per second")


class MathConfig(BaseModel):
    """A math trace computed by the scope from channels or other traces. ``None`` = unchanged.

    Sources are trace names: "C1".."C4" (analog channels), "F1".. (other math traces),
    "M1".. (memories), as the driver allows.
    """

    enabled: Optional[bool] = Field(None, description="Show (and compute) the trace")
    operation: Optional[MathOperation] = None
    source1: Optional[str] = Field(None, description="e.g. 'C1'")
    source2: Optional[str] = Field(
        None, description="Second source for add / subtract / multiply / divide, e.g. 'C2'"
    )
    label: Optional[str] = Field(None, description="Display name shown on screen")
    scale: Optional[float] = Field(None, gt=0, description="Vertical scale in result units per division")
    offset: Optional[float] = Field(
        None, description="Value shown at the vertical centre of the screen (result units)"
    )
    rescale_gain: Optional[float] = Field(None, description="RESCALE: multiplier a in a*x + b")
    rescale_offset: Optional[float] = Field(None, description="RESCALE: adder b in a*x + b")
    averages: Optional[int] = Field(None, ge=1, description="AVERAGE: number of sweeps")
    equation: Optional[str] = Field(
        None, description="Read-only: the formula as the scope shows it (ignored when configuring)"
    )


# --------------------------------------------------------------------------- results


class MeasurementResult(BaseModel):
    type: MeasurementType
    source: int
    source2: Optional[int] = None
    value: Optional[float] = Field(None, description="None if the scope could not measure")
    unit: str = ""
    # statistics if the scope provides them
    mean: Optional[float] = None
    minimum: Optional[float] = None
    maximum: Optional[float] = None
    std_dev: Optional[float] = None
    count: Optional[int] = None


class Waveform(BaseModel):
    channel: int = Field(description="Channel number (for a math trace: its slot number)")
    x0: float = Field(description="Time of first sample relative to trigger, s")
    dx: float = Field(description="Sample interval, s")
    y: list[float] = Field(description="Samples in V")
    unit_x: str = "s"
    unit_y: str = "V"
    source: Optional[str] = Field(None, description="Trace name, e.g. 'C1' or 'F2' for math")


MEASUREMENT_UNITS: dict[MeasurementType, str] = {
    MeasurementType.FREQUENCY: "Hz",
    MeasurementType.PERIOD: "s",
    MeasurementType.AMPLITUDE: "V",
    MeasurementType.PK_PK: "V",
    MeasurementType.MAXIMUM: "V",
    MeasurementType.MINIMUM: "V",
    MeasurementType.MEAN: "V",
    MeasurementType.RMS: "V",
    MeasurementType.HIGH: "V",
    MeasurementType.LOW: "V",
    MeasurementType.RISE_TIME: "s",
    MeasurementType.FALL_TIME: "s",
    MeasurementType.POSITIVE_WIDTH: "s",
    MeasurementType.NEGATIVE_WIDTH: "s",
    MeasurementType.DUTY_CYCLE: "%",
    MeasurementType.POSITIVE_OVERSHOOT: "%",
    MeasurementType.NEGATIVE_OVERSHOOT: "%",
    MeasurementType.DELAY: "s",
    MeasurementType.PHASE: "deg",
}
