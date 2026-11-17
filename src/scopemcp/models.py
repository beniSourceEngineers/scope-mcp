"""Vendor-neutral data models shared by every scope driver and the MCP server.

All values are in SI base units (V, s, Hz, Ohm) unless the field name says otherwise.
Fields left as ``None`` in a config mean "do not change this setting".
"""

from __future__ import annotations

from enum import Enum
from typing import Optional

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
    source: Optional[int] = Field(None, ge=1, description="Analog channel number")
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
    channel: int
    x0: float = Field(description="Time of first sample relative to trigger, s")
    dx: float = Field(description="Sample interval, s")
    y: list[float] = Field(description="Samples in V")
    unit_x: str = "s"
    unit_y: str = "V"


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
