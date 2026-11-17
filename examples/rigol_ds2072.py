"""Example: measure a digital signal on a Rigol DS2072A (works the same on DS1000Z / MSO5000).

Wiring: probe on CH1 (10:1), e.g. a 3.3 V clock or PWM signal. Optional second probe on CH2.

Run (from the project folder):
    uv run python examples/rigol_ds2072.py 192.168.1.70:5555          # LAN, raw socket
    uv run python examples/rigol_ds2072.py "TCPIP0::192.168.1.70::inst0::INSTR"   # LAN, VXI-11
    uv run python examples/rigol_ds2072.py "USB0::0x1AB1::0x04B0::DS2D123456789::INSTR"  # USB
    uv run python examples/rigol_ds2072.py sim://                     # no scope: simulator

Find the USB/LAN resource string with:
    uv run python -c "from scopemcp import list_resources; print(list_resources())"

Output goes to ./out: screenshot PNG, waveform CSV and the scope setup file.
"""

from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

from scopemcp import UnsupportedFeature, connect
from scopemcp.models import (
    AcquisitionConfig,
    AcquisitionMode,
    ChannelConfig,
    Coupling,
    MeasurementType,
    TimebaseConfig,
    TriggerConfig,
    TriggerMode,
    TriggerSlope,
    TriggerType,
)

RESOURCE = sys.argv[1] if len(sys.argv) > 1 else "192.168.1.70:5555"
OUT = Path("out")
STAMP = datetime.now().strftime("%Y%m%d_%H%M%S")


def main() -> None:
    with connect(RESOURCE, timeout=10) as scope:
        info = scope.info()
        print(f"Connected: {info.vendor} {info.model} (fw {info.firmware}), "
              f"{info.analog_channels} channels, driver={info.driver}")

        # --- start from a known state -------------------------------------------------
        scope.reset()

        # --- vertical: CH1 = 3.3 V logic signal, 10:1 probe -----------------------------
        scope.configure_channel(1, ChannelConfig(
            enabled=True,
            probe_attenuation=10,     # set the probe first, it rescales V/div
            scale=1.0,                # 1 V/div
            offset=1.65,              # centre of the screen at 1.65 V (middle of 0..3.3 V)
            coupling=Coupling.DC,
            bandwidth_limit=20e6,     # 20 MHz BW limit against noise; 0 = full bandwidth
        ))
        scope.configure_channel(2, ChannelConfig(enabled=False))

        # Channel labels: not available over SCPI on DS2000/DS1000Z (only MSO5000 class)
        try:
            scope.set_channel_label(1, "CLK")
        except UnsupportedFeature as exc:
            print(f"Label skipped: {exc}")

        # --- horizontal + acquisition --------------------------------------------------
        scope.configure_timebase(TimebaseConfig(scale=1e-6, position=50))  # 1 us/div, trigger centred
        scope.configure_acquisition(AcquisitionConfig(mode=AcquisitionMode.AVERAGE, averages=16))

        # --- trigger: rising edge on CH1 at mid level ----------------------------------
        scope.configure_trigger(TriggerConfig(
            type=TriggerType.EDGE,
            source=1,
            level=1.65,
            slope=TriggerSlope.RISING,
            mode=TriggerMode.NORMAL,
        ))
        print("Trigger:", scope.get_trigger().model_dump(mode="json", exclude_none=True))

        # --- acquire -------------------------------------------------------------------
        scope.run()                                   # let averaging settle
        if not scope.single_and_wait(timeout=5):
            print("No trigger within 5 s - check signal, probe and trigger level.")
            scope.run()
            return

        # --- measurements --------------------------------------------------------------
        for m in (
            MeasurementType.FREQUENCY,
            MeasurementType.PERIOD,
            MeasurementType.PK_PK,
            MeasurementType.HIGH,
            MeasurementType.LOW,
            MeasurementType.RISE_TIME,
            MeasurementType.FALL_TIME,
            MeasurementType.DUTY_CYCLE,
        ):
            r = scope.measure(m, 1)
            value = "n/a" if r.value is None else f"{r.value:.6g} {r.unit}"
            print(f"  {m.value:<12} {value}")

        # --- screenshot, waveform, setup ------------------------------------------------
        OUT.mkdir(exist_ok=True)
        png = scope.save_screenshot(OUT / f"rigol_{STAMP}.png")
        print("Screenshot:", png)

        wf = scope.get_waveform(1)
        csv_path = OUT / f"rigol_ch1_{STAMP}.csv"
        with csv_path.open("w") as f:
            f.write("time_s,volts\n")
            for i, v in enumerate(wf.y):
                f.write(f"{wf.x0 + i * wf.dx:.9e},{v:.6f}\n")
        print(f"Waveform: {len(wf.y)} points -> {csv_path}")

        setup = scope.save_setup_file(OUT / f"rigol_setup_{STAMP}.bin")
        print("Setup saved:", setup, "(restore later with scope.load_setup_file(...))")

        errors = scope.get_errors()
        if errors:
            print("Scope errors:", errors)

        scope.run()  # leave the scope running


if __name__ == "__main__":
    main()
