"""The single, vendor-neutral scope API.

Every driver subclasses :class:`Scope` and implements the abstract methods.
Users (and the MCP server) only ever call methods on :class:`Scope`.
"""

from __future__ import annotations

import time
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Optional, Union

from .models import (
    AcquisitionConfig,
    ChannelConfig,
    ImageFormat,
    MathConfig,
    MeasurementResult,
    MeasurementType,
    RunState,
    ScopeInfo,
    TimebaseConfig,
    TriggerConfig,
    Waveform,
)
from .transport import Transport


class ScopeError(RuntimeError):
    pass


class UnsupportedFeature(ScopeError):
    """The connected scope (or this driver) cannot do what was asked."""


class Scope(ABC):
    #: driver name, e.g. "tektronix"
    driver_name: str = "base"

    def __init__(self, transport: Transport, idn: Optional[str] = None):
        self.transport = transport
        self._idn = idn if idn is not None else transport.query("*IDN?")
        parts = [p.strip() for p in self._idn.split(",")]
        parts += [""] * (4 - len(parts))
        self._vendor, self._model, self._serial, self._firmware = parts[:4]
        self.num_channels = self._detect_channel_count()

    # ------------------------------------------------------------------ plumbing

    def write(self, cmd: str) -> None:
        """Send a raw command (escape hatch for anything not covered by the API)."""
        self.transport.write(cmd)

    def query(self, cmd: str) -> str:
        """Send a raw query (escape hatch)."""
        return self.transport.query(cmd)

    def close(self) -> None:
        self.transport.close()

    def __enter__(self) -> "Scope":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _check_channel(self, ch: int) -> None:
        if not 1 <= ch <= self.num_channels:
            raise ScopeError(f"channel {ch} out of range 1..{self.num_channels}")

    def _detect_channel_count(self) -> int:
        """Override if the model string does not encode the channel count."""
        return 4

    # ------------------------------------------------------------------ identity

    def info(self) -> ScopeInfo:
        return ScopeInfo(
            vendor=self._vendor,
            model=self._model,
            serial=self._serial,
            firmware=self._firmware,
            driver=self.driver_name,
            analog_channels=self.num_channels,
            resource=getattr(self.transport, "resource", ""),
        )

    # ------------------------------------------------------------------ general

    @abstractmethod
    def reset(self) -> None:
        """Factory default setup."""

    @abstractmethod
    def autoset(self) -> None:
        """Run the scope's autoset / auto-setup."""

    @abstractmethod
    def wait_complete(self, timeout: float = 10.0) -> None:
        """Block until previously sent commands have finished (``*OPC?``-style)."""

    # ------------------------------------------------------------------ channels

    @abstractmethod
    def configure_channel(self, channel: int, config: ChannelConfig) -> None:
        """Apply every non-None field of ``config`` to ``channel``."""

    @abstractmethod
    def get_channel(self, channel: int) -> ChannelConfig:
        """Read back the full channel setup."""

    def set_channel_label(self, channel: int, label: str) -> None:
        self.configure_channel(channel, ChannelConfig(label=label))

    def enable_channel(self, channel: int, enabled: bool = True) -> None:
        self.configure_channel(channel, ChannelConfig(enabled=enabled))

    # ------------------------------------------------------------------ trigger

    @abstractmethod
    def configure_trigger(self, config: TriggerConfig) -> None: ...

    @abstractmethod
    def get_trigger(self) -> TriggerConfig: ...

    @abstractmethod
    def force_trigger(self) -> None: ...

    # ------------------------------------------------------------------ horizontal / acquisition

    @abstractmethod
    def configure_timebase(self, config: TimebaseConfig) -> None: ...

    @abstractmethod
    def get_timebase(self) -> TimebaseConfig: ...

    @abstractmethod
    def configure_acquisition(self, config: AcquisitionConfig) -> None: ...

    @abstractmethod
    def get_acquisition(self) -> AcquisitionConfig: ...

    @abstractmethod
    def run(self) -> None: ...

    @abstractmethod
    def stop(self) -> None: ...

    @abstractmethod
    def single(self) -> None:
        """Arm for exactly one acquisition."""

    @abstractmethod
    def get_run_state(self) -> RunState: ...

    @abstractmethod
    def is_triggered(self) -> bool:
        """True once a single-shot acquisition has completed."""

    def wait_for_trigger(self, timeout: float = 10.0, poll: float = 0.1) -> bool:
        """Poll until the armed single acquisition completes. Returns False on timeout."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.is_triggered():
                return True
            time.sleep(poll)
        return False

    def single_and_wait(self, timeout: float = 10.0) -> bool:
        self.single()
        return self.wait_for_trigger(timeout)

    # ------------------------------------------------------------------ measurements

    @abstractmethod
    def measure(
        self,
        type: MeasurementType,
        source: int,
        source2: Optional[int] = None,
    ) -> MeasurementResult:
        """One-shot measurement on the last acquisition (does not touch the on-screen table)."""

    @abstractmethod
    def add_measurement(
        self,
        type: MeasurementType,
        source: int,
        source2: Optional[int] = None,
    ) -> int:
        """Add a measurement to the on-screen table. Returns its slot number."""

    @abstractmethod
    def get_measurements(self) -> list[MeasurementResult]:
        """Read all on-screen measurements (with statistics where available)."""

    @abstractmethod
    def clear_measurements(self) -> None: ...

    # ------------------------------------------------------------------ waveform data

    @abstractmethod
    def get_waveform(self, channel: int, max_points: Optional[int] = None) -> Waveform: ...

    # ------------------------------------------------------------------ math traces

    #: Number of math trace slots (F1..F<n>); 0 = the driver has no math support.
    math_slots: int = 0

    def _check_math_slot(self, slot: int) -> None:
        if not self.math_slots:
            raise UnsupportedFeature(f"math traces are not supported by the {self.driver_name} driver")
        if not 1 <= slot <= self.math_slots:
            raise ScopeError(f"math slot {slot} out of range 1..{self.math_slots}")

    def configure_math(self, slot: int, config: MathConfig) -> None:
        """Set up math trace F<slot>: apply every non-None field of ``config``."""
        self._check_math_slot(slot)
        raise UnsupportedFeature(f"math traces are not supported by the {self.driver_name} driver")

    def get_math(self, slot: int) -> MathConfig:
        """Read back the setup of math trace F<slot>."""
        self._check_math_slot(slot)
        raise UnsupportedFeature(f"math traces are not supported by the {self.driver_name} driver")

    def get_math_waveform(self, slot: int, max_points: Optional[int] = None) -> Waveform:
        """Samples of math trace F<slot> (it must be enabled)."""
        self._check_math_slot(slot)
        raise UnsupportedFeature(f"math traces are not supported by the {self.driver_name} driver")

    def get_trace_waveform(self, source: str, max_points: Optional[int] = None) -> Waveform:
        """Waveform by trace name: 'C1'.. (channel) or 'F1'.. (math trace)."""
        name = source.strip().upper()
        if name[:1] == "C" and name[1:].isdigit():
            return self.get_waveform(int(name[1:]), max_points=max_points)
        if name[:1] == "F" and name[1:].isdigit():
            return self.get_math_waveform(int(name[1:]), max_points=max_points)
        raise ScopeError(f"unknown trace {source!r} (use C1.. or F1..)")

    # ------------------------------------------------------------------ screenshots

    @abstractmethod
    def screenshot(self, fmt: ImageFormat = ImageFormat.PNG) -> bytes:
        """Return the current screen as image bytes."""

    def save_screenshot(
        self, path: Union[str, Path], fmt: Optional[ImageFormat] = None
    ) -> Path:
        """Save the screen to a file on the PC. Format follows the file extension."""
        path = Path(path)
        if fmt is None:
            ext = path.suffix.lower().lstrip(".")
            fmt = ImageFormat(ext if ext in {f.value for f in ImageFormat} else "png")
            if ext == "jpeg":
                fmt = ImageFormat.JPG
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(self.screenshot(fmt))
        return path

    # ------------------------------------------------------------------ setups (store / restore)

    @abstractmethod
    def get_setup(self) -> bytes:
        """Return the complete instrument setup as an opaque blob (store to PC)."""

    @abstractmethod
    def set_setup(self, data: bytes) -> None:
        """Restore a blob previously returned by :meth:`get_setup`."""

    @abstractmethod
    def save_setup_slot(self, slot: int) -> None:
        """Store the setup in the scope's internal memory slot."""

    @abstractmethod
    def recall_setup_slot(self, slot: int) -> None: ...

    def save_setup_file(self, path: Union[str, Path]) -> Path:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(self.get_setup())
        return path

    def load_setup_file(self, path: Union[str, Path]) -> None:
        self.set_setup(Path(path).read_bytes())

    # ------------------------------------------------------------------ errors

    def get_errors(self) -> list[str]:
        """Drain the instrument error queue. Drivers may override."""
        return []
