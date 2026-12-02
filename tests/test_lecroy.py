"""Unit tests for the Teledyne LeCroy MAUI driver (no hardware: scripted transport)."""

from __future__ import annotations

import re
import struct

import pytest

from fake_transport import FakeTransport
from scopemcp import connect
from scopemcp.base import ScopeError, UnsupportedFeature
from scopemcp.drivers.lecroy import LeCroyScope, parse_wavedesc
from scopemcp.models import (
    AcquisitionConfig,
    AcquisitionMode,
    ChannelConfig,
    Coupling,
    ImageFormat,
    MeasurementType,
    PulseCondition,
    RunState,
    Termination,
    TimebaseConfig,
    TriggerConfig,
    TriggerCoupling,
    TriggerMode,
    TriggerSlope,
    TriggerType,
)

IDN = "LECROY,WAVESURFER4104HD,LCRY1234N56789,9.6.0"

_VBS_SET = re.compile(r"VBS 'app\.(\S+) = (.*)'")
_VBS_GET = re.compile(r"VBS\? 'return=app\.(.+)'")


def _parse_literal(text: str) -> str:
    if text.startswith('"') and text.endswith('"'):
        return text[1:-1].replace('""', '"')
    return {"True": "-1", "False": "0"}.get(text, text)


class MauiFake(FakeTransport):
    """FakeTransport that keeps an app.* property store, like a MAUI scope would.

    ``VBS 'app.X = v'`` writes update ``state["X"]``; ``VBS? 'return=app.X'`` reads it
    (replies are prefixed with "VBS " to check the driver strips it).
    """

    def __init__(self, idn: str = IDN, state: dict | None = None, answers=None):
        super().__init__(idn, {"INR?": "0", "CMR?": "0", "EXR?": "0", **(answers or {})})
        self.state: dict[str, str] = {
            "WaitUntilIdle(5)": "-1",
            "WaitUntilIdle(10)": "-1",
            **(state or {}),
        }

    def write(self, cmd: str) -> None:
        super().write(cmd)
        m = _VBS_SET.fullmatch(cmd)
        if m:
            self.state[m.group(1)] = _parse_literal(m.group(2))

    def query(self, cmd: str) -> str:
        m = _VBS_GET.fullmatch(cmd)
        if m:
            self.log.append(cmd)
            key = m.group(1)
            if key not in self.state:
                raise KeyError(f"MauiFake: app.{key} not set")
            return "VBS " + self.state[key]
        return super().query(cmd)

    def vbs_writes(self) -> list[str]:
        return [c for c in self.log if c.startswith("VBS '")]


def make(state=None, answers=None, idn=IDN):
    t = MauiFake(idn, state, answers)
    return LeCroyScope(t, idn=idn), t


# ----------------------------------------------------------------- identity / init


def test_init_sends_comm_header_off_first():
    t = MauiFake()
    LeCroyScope(t)
    assert t.log[0] == "COMM_HEADER OFF"
    assert t.log[1] == "*IDN?"


@pytest.mark.parametrize(
    "model,n",
    [
        ("WAVESURFER4104HD", 4),
        ("HDO6104B", 4),
        ("HDO8108A", 8),
        ("WAVERUNNER9254", 4),
        ("HDO4022A", 2),
        ("WAVEPRO804HD", 4),
        ("WAVERUNNER8208HD", 8),
        ("MDA810A", 8),
        ("SDA813ZI-A", 4),
        ("SOMETHING", 4),
    ],
)
def test_channel_count(model, n):
    s, _ = make(idn=f"LECROY,{model},X,9.6.0")
    assert s.num_channels == n


def test_factory_autodetects_lecroy():
    t = MauiFake()
    s = connect("TCPIP0::1.2.3.4::inst0::INSTR", transport=t)
    assert isinstance(s, LeCroyScope)
    info = s.info()
    assert (info.vendor, info.model, info.driver) == ("LECROY", "WAVESURFER4104HD", "lecroy")
    assert info.analog_channels == 4
    assert "COMM_HEADER OFF" in t.log


def test_empty_vbs_reply_is_empty_string():
    from scopemcp.drivers.lecroy import _strip_reply

    assert _strip_reply("VBS") == ""
    assert _strip_reply("VBS ") == ""
    assert _strip_reply('VBS "VBUS"') == "VBUS"
    s, _ = make(state={"Acquisition.C1.LabelsText": ""})
    assert s._get("Acquisition.C1.LabelsText") == ""


def test_wrong_remote_interface_gives_clear_error():
    s, t = make()
    t.answers["re:VBS\\? .*"] = "WARNING : CURRENT REMOTE CONTROL INTERFACE IS TCPIP"
    t.state.clear()
    t.query = lambda cmd: FakeTransport.query(t, cmd)
    with pytest.raises(ScopeError, match="LXI \\(VXI-11\\)"):
        s.get_channel(1)


def test_idn_with_header_is_cleaned():
    t = MauiFake()
    s = LeCroyScope(t, idn="*IDN LECROY,HDO6104B,SN1,9.6.0")
    assert s.info().vendor == "LECROY"
    assert s.info().model == "HDO6104B"


# ----------------------------------------------------------------- channels


def test_configure_channel_writes_only_given_fields():
    s, t = make(state={"Acquisition.C2.Coupling": "DC1M"})
    s.configure_channel(2, ChannelConfig(scale=0.5, offset=-0.1, invert=True))
    assert t.vbs_writes() == [
        "VBS 'app.Acquisition.C2.VerScale = 0.5'",
        "VBS 'app.Acquisition.C2.VerOffset = 0.1'",  # MAUI sign is inverted
        "VBS 'app.Acquisition.C2.Invert = True'",
    ]


@pytest.mark.parametrize(
    "start,cfg,expected",
    [
        ("DC1M", ChannelConfig(coupling=Coupling.DC, termination=Termination.FIFTY), "DC50"),
        ("DC50", ChannelConfig(coupling=Coupling.AC, termination=Termination.MEG), "AC1M"),
        ("DC1M", ChannelConfig(termination=Termination.FIFTY), "DC50"),
        ("AC1M", ChannelConfig(coupling=Coupling.DC), "DC1M"),
        ("DC50", ChannelConfig(termination=Termination.MEG), "DC1M"),
        ("DC1M", ChannelConfig(coupling=Coupling.GND), "Gnd"),
        ("Gnd", ChannelConfig(termination=Termination.FIFTY), "DC50"),
    ],
)
def test_coupling_termination_mapping(start, cfg, expected):
    s, t = make(state={"Acquisition.C1.Coupling": start,
                       "Acquisition.C1.Coupling.Range": "DC1M,AC1M,DC50,Gnd"})
    s.configure_channel(1, cfg)
    assert t.state["Acquisition.C1.Coupling"] == expected


# With a probe on the input (seen on an HDO6034 with an ADP305) MAUI's Coupling enum is
# "DC,Gnd,AC"; "AC1M" is silently ignored (EXR? 24), so the plain names must be sent.
PROBE_RANGE = {"Acquisition.C1.Coupling.Range": "DC,Gnd,AC"}


@pytest.mark.parametrize(
    "start,cfg,expected",
    [
        ("DC", ChannelConfig(coupling=Coupling.AC), "AC"),
        ("DC", ChannelConfig(coupling=Coupling.AC, termination=Termination.MEG), "AC"),
        ("AC", ChannelConfig(coupling=Coupling.DC, termination=Termination.MEG), "DC"),
        ("AC", ChannelConfig(coupling=Coupling.GND), "Gnd"),
        ("Gnd", ChannelConfig(coupling=Coupling.AC), "AC"),
        ("Gnd", ChannelConfig(coupling=Coupling.DC), "DC"),
        ("AC", ChannelConfig(termination=Termination.MEG), "AC"),
    ],
)
def test_coupling_with_probe(start, cfg, expected):
    s, t = make(state={"Acquisition.C1.Coupling": start, **PROBE_RANGE})
    s.configure_channel(1, cfg)
    assert t.state["Acquisition.C1.Coupling"] == expected


def test_coupling_with_probe_rejects_50_ohm():
    s, _ = make(state={"Acquisition.C1.Coupling": "DC", **PROBE_RANGE})
    with pytest.raises(UnsupportedFeature):
        s.configure_channel(1, ChannelConfig(termination=Termination.FIFTY))


@pytest.mark.parametrize("value,expected", [("DC", Coupling.DC), ("AC", Coupling.AC)])
def test_get_channel_with_probe(value, expected):
    s, _ = make(state={
        "Acquisition.C1.Coupling": value,
        "Acquisition.C1.VerScale": "1",
        "Acquisition.C1.VerOffset": "0",
        "Acquisition.C1.BandwidthLimit": "Full",
        "Acquisition.C1.LabelsText": "",
        "Acquisition.C1.View": "-1",
        "Acquisition.C1.ProbeAttenuation": "50",
        "Acquisition.C1.Invert": "0",
    })
    c = s.get_channel(1)
    assert (c.coupling, c.termination) == (expected, None)


def test_ac_50_ohm_unsupported():
    s, _ = make(state={"Acquisition.C1.Coupling": "DC50"})
    with pytest.raises(UnsupportedFeature):
        s.configure_channel(1, ChannelConfig(coupling=Coupling.AC, termination=Termination.FIFTY))
    # AC alone on a 50 Ohm input keeps 50 Ohm -> also impossible
    with pytest.raises(UnsupportedFeature):
        s.configure_channel(1, ChannelConfig(coupling=Coupling.AC))


def test_bandwidth_and_probe_and_enable():
    s, t = make()
    s.configure_channel(
        3, ChannelConfig(enabled=True, bandwidth_limit=20e6, probe_attenuation=10)
    )
    assert t.state["Acquisition.C3.View"] == "-1"
    assert t.state["Acquisition.C3.BandwidthLimit"] == "20MHz"
    assert t.state["Acquisition.C3.ProbeAttenuation"] == "10"
    s.configure_channel(3, ChannelConfig(bandwidth_limit=0))
    assert t.state["Acquisition.C3.BandwidthLimit"] == "Full"
    with pytest.raises(ScopeError):
        s.configure_channel(3, ChannelConfig(bandwidth_limit=123e6))


def test_label():
    s, t = make()
    s.set_channel_label(1, 'V"BUS')
    assert "VBS 'app.Acquisition.C1.LabelsText = \"V\"\"BUS\"'" in t.log
    assert t.state["Acquisition.C1.LabelsText"] == 'V"BUS'
    assert t.state["Acquisition.C1.ViewLabels"] == "-1"
    with pytest.raises(ScopeError):
        s.set_channel_label(1, "it's")


def test_position_converts_to_offset():
    s, t = make(state={"Acquisition.C1.VerScale": "0.2"})
    s.configure_channel(1, ChannelConfig(position=2))
    assert float(t.state["Acquisition.C1.VerOffset"]) == pytest.approx(0.4)
    with pytest.raises(ScopeError):
        s.configure_channel(1, ChannelConfig(position=1, offset=0.1))


def test_get_channel_readback():
    s, t = make(
        state={
            "Acquisition.C2.View": "-1",
            "Acquisition.C2.LabelsText": "VBUS",
            "Acquisition.C2.VerScale": "0.5",
            "Acquisition.C2.VerOffset": "-1",
            "Acquisition.C2.Coupling": "DC50",
            "Acquisition.C2.BandwidthLimit": "200MHz",
            "Acquisition.C2.ProbeAttenuation": "10",
            "Acquisition.C2.Invert": "0",
        }
    )
    c = s.get_channel(2)
    assert c == ChannelConfig(
        enabled=True,
        label="VBUS",
        scale=0.5,
        offset=1.0,
        position=-2.0,
        coupling=Coupling.DC,
        termination=Termination.FIFTY,
        bandwidth_limit=200e6,
        probe_attenuation=10.0,
        invert=False,
    )
    t.state["Acquisition.C2.Coupling"] = "Gnd"
    t.state["Acquisition.C2.BandwidthLimit"] = "Full"
    c = s.get_channel(2)
    assert (c.coupling, c.termination, c.bandwidth_limit) == (Coupling.GND, None, 0.0)


def test_channel_roundtrip():
    s, _ = make(state={"Acquisition.C1.Coupling": "DC1M"})
    cfg = ChannelConfig(
        enabled=True, label="CLK", scale=0.1, offset=0.05, coupling=Coupling.AC,
        termination=Termination.MEG, bandwidth_limit=20e6, probe_attenuation=10, invert=True,
    )
    s.configure_channel(1, cfg)
    back = s.get_channel(1)
    assert back.model_dump(exclude={"position"}) == cfg.model_dump(exclude={"position"})


def test_channel_out_of_range():
    s, _ = make()
    with pytest.raises(ScopeError):
        s.configure_channel(5, ChannelConfig(scale=1))


# ----------------------------------------------------------------- trigger


def test_trigger_edge_config():
    s, t = make()
    s.configure_trigger(
        TriggerConfig(
            type=TriggerType.EDGE, source=2, level=1.25, slope=TriggerSlope.FALLING,
            coupling=TriggerCoupling.HF_REJECT, holdoff=1e-6, mode=TriggerMode.NORMAL,
        )
    )
    assert t.vbs_writes() == [
        "VBS 'app.Acquisition.Trigger.Type = \"Edge\"'",
        "VBS 'app.Acquisition.Trigger.Source = \"C2\"'",
        "VBS 'app.Acquisition.Trigger.C2.Level = 1.25'",
        "VBS 'app.Acquisition.Trigger.C2.Slope = \"Negative\"'",
        "VBS 'app.Acquisition.Trigger.C2.Coupling = \"HFREJ\"'",
        "VBS 'app.Acquisition.Trigger.HoldoffType = \"Time\"'",
        "VBS 'app.Acquisition.Trigger.HoldoffTime = 1e-06'",
        "VBS 'app.Acquisition.TriggerMode = \"Normal\"'",
    ]
    t.state["Acquisition.Trigger.C2.Coupling"] = "HFREJ"
    tr = s.get_trigger()
    assert tr == TriggerConfig(
        type=TriggerType.EDGE, source=2, level=1.25, slope=TriggerSlope.FALLING,
        coupling=TriggerCoupling.HF_REJECT, mode=TriggerMode.NORMAL, holdoff=1e-6,
    )


def test_trigger_level_uses_current_source():
    s, t = make(state={"Acquisition.Trigger.Source": "C3"})
    s.configure_trigger(TriggerConfig(level=0.5, slope=TriggerSlope.EITHER))
    assert t.state["Acquisition.Trigger.C3.Level"] == "0.5"
    assert t.state["Acquisition.Trigger.C3.Slope"] == "Either"


def test_trigger_pulse_width_and_holdoff_off():
    s, t = make()
    s.configure_trigger(
        TriggerConfig(
            type=TriggerType.PULSE_WIDTH, source=1, pulse_condition=PulseCondition.LESS_THAN,
            pulse_width=50e-9, holdoff=0,
        )
    )
    assert t.state["Acquisition.Trigger.Type"] == "Width"
    assert t.state["Acquisition.Trigger.Width.Condition"] == "LessThan"
    assert float(t.state["Acquisition.Trigger.Width.UpperValue"]) == 50e-9
    assert t.state["Acquisition.Trigger.HoldoffType"] == "Off"


def test_trigger_noise_reject_unsupported():
    s, _ = make()
    with pytest.raises(UnsupportedFeature):
        s.configure_trigger(TriggerConfig(coupling=TriggerCoupling.NOISE_REJECT))


def test_force_trigger():
    s, t = make()
    s.force_trigger()
    assert t.log[-1] == "FRTR"


# ----------------------------------------------------------------- timebase / acquisition


def test_timebase():
    s, t = make()
    s.configure_timebase(TimebaseConfig(scale=1e-3, delay=2e-3))
    assert t.state["Acquisition.Horizontal.HorScale"] == "0.001"
    assert float(t.state["Acquisition.Horizontal.HorOffset"]) == -2e-3
    tb = s.get_timebase()
    assert tb.scale == 1e-3
    assert tb.delay == pytest.approx(2e-3)
    assert tb.position == pytest.approx(30.0)
    s.configure_timebase(TimebaseConfig(position=60))
    assert float(t.state["Acquisition.Horizontal.HorOffset"]) == pytest.approx(1e-3)
    with pytest.raises(ScopeError):
        s.configure_timebase(TimebaseConfig(position=60, delay=0))


def test_acquisition_average_mode():
    s, t = make()
    s.configure_acquisition(AcquisitionConfig(mode=AcquisitionMode.AVERAGE, averages=64))
    for ch in range(1, 5):
        assert t.state[f"Acquisition.C{ch}.AverageSweeps"] == "64"
        assert t.state[f"Acquisition.C{ch}.EnhanceResType"] == "None"
    t.state["Acquisition.Horizontal.NumPoints"] = "10002"
    t.state["Acquisition.Horizontal.SamplingRate"] = "5e+09"
    acq = s.get_acquisition()
    assert acq == AcquisitionConfig(
        mode=AcquisitionMode.AVERAGE, averages=64, record_length=10002, sample_rate=5e9
    )
    # changing only the count while averaging rewrites the sweeps
    s.configure_acquisition(AcquisitionConfig(averages=8))
    assert t.state["Acquisition.C1.AverageSweeps"] == "8"
    s.configure_acquisition(AcquisitionConfig(mode=AcquisitionMode.SAMPLE))
    assert t.state["Acquisition.C1.AverageSweeps"] == "1"
    assert s.get_acquisition().mode == AcquisitionMode.SAMPLE


def test_acquisition_high_res_record_length_and_peak():
    s, t = make()
    s.configure_acquisition(AcquisitionConfig(mode=AcquisitionMode.HIGH_RES, record_length=100000))
    assert t.state["Acquisition.C2.EnhanceResType"] == "1bits"
    assert t.state["Acquisition.Horizontal.SmartMemory"] == "SetMaximumMemory"
    assert t.state["Acquisition.Horizontal.MaxSamples"] == "100000"
    s.configure_acquisition(AcquisitionConfig(sample_rate=1e9))
    assert t.state["Acquisition.Horizontal.SmartMemory"] == "FixedSampleRate"
    assert t.state["Acquisition.Horizontal.SamplingRate"] == "1000000000"
    with pytest.raises(UnsupportedFeature):
        s.configure_acquisition(AcquisitionConfig(mode=AcquisitionMode.PEAK_DETECT))
    with pytest.raises(ScopeError):
        s.configure_acquisition(AcquisitionConfig(record_length=1000, sample_rate=1e9))


def test_run_stop_single_and_triggered():
    inr = iter(["0", "0", "1", "0"])
    s, t = make(
        state={"Acquisition.TriggerMode": "Normal"},
        answers={"INR?": lambda _: next(inr)},
    )
    s.single()
    assert t.state["Acquisition.TriggerMode"] == "Single"
    assert s.get_run_state() == RunState.SINGLE
    assert s.is_triggered() is False
    assert s.is_triggered() is True
    assert s.is_triggered() is True  # latched although INR cleared
    t.state["Acquisition.TriggerMode"] = "Stopped"
    assert s.get_run_state() == RunState.STOP
    s.run()
    assert t.state["Acquisition.TriggerMode"] == "Normal"  # restored, not forced to Auto
    s.stop()
    assert t.state["Acquisition.TriggerMode"] == "Stopped"


# ----------------------------------------------------------------- measurements


def test_measure_one_shot_uses_reserved_slot():
    s, t = make(
        state={
            "Measure.P8.Out.Result.Value": "1000.5",
            "Measure.P8.Out.Result.Status": "0",
        }
    )
    r = s.measure(MeasurementType.FREQUENCY, 2)
    assert r.value == 1000.5 and r.unit == "Hz" and r.source == 2
    w = t.vbs_writes()
    assert "VBS 'app.Measure.P8.ParamEngine = \"Freq\"'" in w
    assert "VBS 'app.Measure.P8.Source1 = \"C2\"'" in w
    # slot is hidden and emptied afterwards
    assert t.state["Measure.P8.View"] == "0"
    assert t.state["Measure.P8.ParamEngine"] == "Null"


def test_measure_delay_two_sources():
    s, t = make(state={"Measure.P8.Out.Result.Value": "1e-9", "Measure.P8.Out.Result.Status": "0"})
    r = s.measure(MeasurementType.DELAY, 1, 2)
    assert r.value == 1e-9
    assert "VBS 'app.Measure.P8.ParamEngine = \"DeltaTimeAtLevel\"'" in t.log
    assert t.state["Measure.P8.Source2"] == "C2"
    with pytest.raises(ScopeError):
        s.measure(MeasurementType.PHASE, 1)


@pytest.mark.parametrize(
    "value,status,desc,expected",
    [
        ("", "0", "", None),
        ("No Data", "0", "", None),
        ("1.5", "4", "No data available", None),
        ("1.5", "8", "Insufficient data: no edges", None),
        ("1.5", "2", "Underflow", 1.5),  # warning only, keep the value
        ("1.5", "0", "", 1.5),
    ],
)
def test_measure_invalid_returns_none(value, status, desc, expected):
    s, _ = make(
        state={
            "Measure.P8.Out.Result.Value": value,
            "Measure.P8.Out.Result.Status": status,
            "Measure.P8.Out.Result.StatusDescription": desc,
        }
    )
    assert s.measure(MeasurementType.RISE_TIME, 1).value == expected


def test_measurement_table():
    state = {f"Measure.P{i}.View": "0" for i in range(1, 9)}
    state["Measure.P1.View"] = "-1"
    state["Measure.P1.ParamEngine"] = "Amplitude"
    s, t = make(state=state)
    slot = s.add_measurement(MeasurementType.PHASE, 1, 3)
    assert slot == 2
    assert t.state["Measure.MeasureMode"] == "MyMeasure"
    assert t.state["Measure.P2.ParamEngine"] == "Phase"
    t.state.update(
        {
            "Measure.P1.Source1": "C4",
            "Measure.P1.Out.Result.Value": "2.0",
            "Measure.P1.Out.Result.Status": "0",
            "Measure.P2.Out.Result.Value": "90",
            "Measure.P2.Out.Result.Status": "0",
        }
    )
    for i in (1, 2):
        for stat, v in (("mean", "1"), ("min", "0.5"), ("max", "1.5"), ("sdev", "0.1"), ("num", "42")):
            t.state[f"Measure.P{i}.{stat}.Result.Value"] = v
    res = s.get_measurements()
    assert [(r.type, r.source, r.source2) for r in res] == [
        (MeasurementType.AMPLITUDE, 4, None),
        (MeasurementType.PHASE, 1, 3),
    ]
    assert res[1].value == 90 and res[1].unit == "deg"
    assert (res[1].mean, res[1].minimum, res[1].maximum, res[1].std_dev, res[1].count) == (
        1.0, 0.5, 1.5, 0.1, 42
    )
    s.clear_measurements()
    assert t.log[-2:] == ["VBS 'app.Measure.ClearAll'", "VBS 'app.Measure.ClearSweeps'"]


def test_add_measurement_full():
    state = {f"Measure.P{i}.View": "-1" for i in range(1, 9)}
    state.update({f"Measure.P{i}.ParamEngine": "Mean" for i in range(1, 9)})
    s, _ = make(state=state)
    with pytest.raises(ScopeError):
        s.add_measurement(MeasurementType.MEAN, 1)


# ----------------------------------------------------------------- waveform


def build_wavedesc(raw: list[int], gain: float, voff: float, dx: float, x0: float,
                   word: bool = True, little: bool = True, sparsing: int = 1) -> bytes:
    e = "<" if little else ">"
    d = bytearray(346)
    d[0:8] = b"WAVEDESC"
    d[16:30] = b"LECROY_2_3\x00\x00\x00\x00"
    struct.pack_into(e + "H", d, 32, 1 if word else 0)
    struct.pack_into(e + "H", d, 34, 1 if little else 0)
    struct.pack_into(e + "i", d, 36, 346)
    data = struct.pack(f"{e}{len(raw)}{'h' if word else 'b'}", *raw)
    struct.pack_into(e + "i", d, 60, len(data))
    struct.pack_into(e + "i", d, 116, len(raw))
    struct.pack_into(e + "i", d, 136, sparsing)
    struct.pack_into(e + "f", d, 156, gain)
    struct.pack_into(e + "f", d, 160, voff)
    struct.pack_into(e + "f", d, 176, dx)
    struct.pack_into(e + "d", d, 180, x0)
    d[196:197] = b"V"
    d[244:245] = b"S"
    return bytes(d) + data


@pytest.mark.parametrize("word,little", [(True, True), (False, False), (True, False)])
def test_parse_wavedesc_scaling(word, little):
    blob = build_wavedesc([-100, 0, 100], gain=0.01, voff=0.5, dx=1e-9, x0=-5e-6,
                          word=word, little=little)
    wd = parse_wavedesc(b"ALL,#9" + b"0" * 9 + blob)  # tolerate a leading prefix
    assert wd["raw"] == [-100, 0, 100]
    assert wd["vertical_gain"] == pytest.approx(0.01)


def test_get_waveform_scaling():
    blob = build_wavedesc([-200, 0, 200, 400], gain=0.005, voff=0.25, dx=2e-9, x0=-1e-6)
    s, t = make(answers={"C1:WAVEFORM? ALL": blob})
    w = s.get_waveform(1)
    assert "COMM_FORMAT DEF9,WORD,BIN" in t.log
    assert "WAVEFORM_SETUP SP,0,NP,0,FP,0,SN,0" in t.log
    # value = VERTICAL_GAIN * raw - VERTICAL_OFFSET
    assert w.y == pytest.approx([-1.25, -0.25, 0.75, 1.75])
    assert w.dx == pytest.approx(2e-9)
    assert w.x0 == pytest.approx(-1e-6)
    assert w.unit_y == "V" and w.unit_x == "S"


def test_get_waveform_max_points_uses_sparsing():
    blob = build_wavedesc([1, 2, 3], gain=1.0, voff=0.0, dx=1e-9, x0=0.0, sparsing=4)
    s, t = make(
        state={"Acquisition.Horizontal.NumPoints": "10"},
        answers={"C2:WAVEFORM? ALL": blob},
    )
    w = s.get_waveform(2, max_points=3)
    assert "WAVEFORM_SETUP SP,4,NP,3,FP,0,SN,0" in t.log
    assert w.y == [1.0, 2.0, 3.0]
    assert w.dx == pytest.approx(4e-9)


def test_get_waveform_empty():
    blob = build_wavedesc([], gain=1.0, voff=0.0, dx=1e-9, x0=0.0)
    s, _ = make(answers={"C1:WAVEFORM? ALL": blob})
    with pytest.raises(ScopeError):
        s.get_waveform(1)


# ----------------------------------------------------------------- screenshot


PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


class NoRawFake(MauiFake):
    """A transport without the optional read_raw() extension."""

    read_raw = None


def test_screenshot_with_read_raw():
    t = MauiFake(answers={"SCREEN_DUMP": PNG})
    t.resource = "USB0::0x05FF::0x1023::LCRY::INSTR"
    s = LeCroyScope(t, idn=IDN)
    assert s.screenshot() == PNG
    assert t.log[-3:] == [
        "HARDCOPY_SETUP DEV,PNG,FORMAT,LANDSCAPE,BCKG,BLACK,DEST,REMOTE,PORT,USB,AREA,DSOWINDOW",
        "SCREEN_DUMP",
        "<read_raw>",
    ]


def test_screenshot_fallback_query_binary_and_format():
    jpg = b"\xff\xd8\xff\xe0JFIF"
    t = NoRawFake(answers={"SCREEN_DUMP": b"junk" + jpg})
    s = LeCroyScope(t, idn=IDN)
    assert s.screenshot(ImageFormat.JPG) == jpg
    assert "DEV,JPEG," in t.log[-2] and "PORT,NET" in t.log[-2]
    s2, _ = make(answers={"SCREEN_DUMP": b"not an image"})
    with pytest.raises(ScopeError):
        s2.screenshot()


def test_save_screenshot(tmp_path):
    s, _ = make(answers={"SCREEN_DUMP": PNG})
    p = s.save_screenshot(tmp_path / "shot.png")
    assert p.read_bytes() == PNG


# ----------------------------------------------------------------- setups / errors


def test_setup_get_set(tmp_path):
    panel = b"' XStreamDSO ConfigurationVBScript ...\r\nSet XStreamDSO = CreateObject(\"LeCroy.XStreamDSO\")\r\n"
    s, t = make(answers={"PANEL_SETUP?": panel})
    assert s.get_setup() == panel
    p = s.save_setup_file(tmp_path / "x.lss")
    s.load_setup_file(p)
    n = str(len(panel))
    assert f"PANEL_SETUP #{len(n)}{n}" + panel.decode("latin-1") in t.log
    assert t.log[-1] == "*OPC?"  # waits for the recall to finish
    with pytest.raises(ScopeError):
        s.set_setup(b"")


def test_setup_slots():
    s, t = make()
    s.save_setup_slot(3)
    s.recall_setup_slot(3)
    assert "*SAV 3" in t.log and "*RCL 3" in t.log
    with pytest.raises(ScopeError):
        s.save_setup_slot(0)


def test_reset_autoset_wait():
    s, t = make()
    s.reset()
    s.autoset()
    assert "*RST" in t.log
    assert "VBS 'app.AutoSetup'" in t.log
    t.state["WaitUntilIdle(1)"] = "0"
    s.wait_complete(1)  # waiting for a trigger is not an error


def test_timebase_readback_roundtrip():
    s, t = make()
    s.configure_timebase(TimebaseConfig(scale=1e-6, delay=2e-6))
    tb = s.get_timebase()
    s.configure_timebase(tb)  # read-back config (position + delay) must be accepted
    assert abs(s.get_timebase().delay - 2e-6) < 1e-12
    with pytest.raises(ScopeError):
        s.configure_timebase(TimebaseConfig(scale=1e-6, position=50, delay=2e-6))


def test_get_errors():
    s, _ = make(answers={"CMR?": "1", "EXR?": "25"})
    assert s.get_errors() == [
        "CMR 1: unrecognized command/query header",
        "EXR 25: parameter error",
    ]
    s2, _ = make()
    assert s2.get_errors() == []


def test_wait_complete_restores_transport_timeout():
    class T(MauiFake):
        timeout = 42.0

        def set_timeout(self, seconds):
            self.timeouts = getattr(self, "timeouts", []) + [seconds]

    t = T()
    s = LeCroyScope(t, idn=IDN)
    s.wait_complete(10)
    assert t.timeouts == [12.0, 42.0]


# ----------------------------------------------------------------- math traces


from scopemcp.models import MathConfig, MathOperation  # noqa: E402


def _math_state(slot=3, **over):
    f = f"Math.F{slot}"
    st = {
        f"{f}.View": "0", f"{f}.MathMode": "OneOperator", f"{f}.Operator1": "Track",
        f"{f}.Source1": "C4", f"{f}.Source2": "None", f"{f}.LabelsText": "",
        f"{f}.Zoom.VerScale": "1", f"{f}.Zoom.VerCenter": "0", f"{f}.Equation": "track(C4)",
    }
    st.update({f"{f}.{k}": v for k, v in over.items()})
    return st


def test_configure_math_two_sources():
    s, t = make(state=_math_state())
    s.configure_math(3, MathConfig(enabled=True, operation=MathOperation.SUBTRACT,
                                   source1="c1", source2="C2", label="diff"))
    assert t.vbs_writes() == [
        "VBS 'app.Math.F3.MathMode = \"OneOperator\"'",
        "VBS 'app.Math.F3.Source1 = \"C1\"'",
        "VBS 'app.Math.F3.Source2 = \"C2\"'",
        "VBS 'app.Math.F3.Operator1 = \"Difference\"'",
        "VBS 'app.Math.F3.LabelsText = \"diff\"'",
        "VBS 'app.Math.F3.ViewLabels = True'",
        "VBS 'app.Math.F3.View = True'",  # last
    ]


@pytest.mark.parametrize("op,name", [
    (MathOperation.ADD, "Sum"), (MathOperation.MULTIPLY, "Product"),
    (MathOperation.DIVIDE, "Ratio"), (MathOperation.NEGATE, "Invert"),
    (MathOperation.ABS, "Absolute"), (MathOperation.SQRT, "Square root"),
    (MathOperation.INTEGRAL, "Integral"), (MathOperation.FFT, "FFT"),
])
def test_math_operator_mapping(op, name):
    s, t = make(state=_math_state(Source2="C1"))
    s.configure_math(3, MathConfig(operation=op))
    assert t.state["Math.F3.Operator1"] == name


@pytest.mark.parametrize("readback,op", [
    ("AbsoluteValue", MathOperation.ABS), ("SquareRoot", MathOperation.SQRT),
    ("Sum", MathOperation.ADD), ("Invert", MathOperation.NEGATE), ("Track", None),
])
def test_get_math_readback_names(readback, op):
    s, _ = make(state=_math_state(Operator1=readback, Source2="C2"))
    assert s.get_math(3).operation == op


def test_get_math_full():
    s, _ = make(state=_math_state(View="-1", Operator1="Sum", Source1="C1", Source2="C2",
                                  LabelsText="sum", **{"Zoom.VerScale": "0.5",
                                                       "Zoom.VerCenter": "0.1",
                                                       "Equation": "(C1+C2)"}))
    assert s.get_math(3) == MathConfig(
        enabled=True, operation=MathOperation.ADD, source1="C1", source2="C2", label="sum",
        scale=0.5, offset=0.1, equation="(C1+C2)",
    )


def test_get_math_dual_operator_mode_has_no_operation():
    s, _ = make(state=_math_state(MathMode="TwoOperators", Operator1="Sum"))
    assert s.get_math(3).operation is None


def test_math_two_source_needs_source2():
    s, t = make(state=_math_state(Source2="None"))
    with pytest.raises(ScopeError, match="needs source2"):
        s.configure_math(3, MathConfig(operation=MathOperation.ADD, source1="C1"))
    assert t.vbs_writes() == []
    # an existing valid Source2 is fine
    s, t = make(state=_math_state(Source2="C2"))
    s.configure_math(3, MathConfig(operation=MathOperation.ADD, source1="C1"))
    assert t.state["Math.F3.Operator1"] == "Sum"


@pytest.mark.parametrize("src", ["C5", "F3", "F9", "X1", "C"])
def test_math_bad_sources(src):
    s, _ = make(state=_math_state())
    with pytest.raises(ScopeError):
        s.configure_math(3, MathConfig(source1=src))


def test_math_slot_range():
    s, _ = make()
    with pytest.raises(ScopeError, match="out of range"):
        s.get_math(9)


def test_math_rescale_average_and_scale():
    s, t = make(state=_math_state())
    s.configure_math(3, MathConfig(operation=MathOperation.RESCALE, rescale_gain=2.0,
                                   rescale_offset=-0.5, scale=0.2, offset=1.0))
    assert t.state["Math.F3.Operator1Setup.Multiplier"] == "2"
    assert t.state["Math.F3.Operator1Setup.Adder"] == "-0.5"
    assert t.state["Math.F3.Zoom.VariableVerZoom"] == "-1"
    assert (t.state["Math.F3.Zoom.VerScale"], t.state["Math.F3.Zoom.VerCenter"]) == ("0.2", "1")
    t.state["Math.F3.Operator1"] = "Rescale"
    assert s.get_math(3).rescale_gain == 2.0
    with pytest.raises(ScopeError, match="averages only"):
        s.configure_math(3, MathConfig(averages=8))  # current operation is rescale
    s.configure_math(3, MathConfig(operation=MathOperation.AVERAGE, averages=8))
    assert t.state["Math.F3.Operator1Setup.Sweeps"] == "8"
    assert s.get_math(3).averages == 8
    with pytest.raises(ScopeError, match="rescale"):
        s.configure_math(3, MathConfig(rescale_gain=3.0))


def test_get_math_waveform_uses_f_trace():
    blob = build_wavedesc([10, 20], gain=0.1, voff=0.0, dx=1e-9, x0=0.0)
    s, t = make(answers={"F2:WAVEFORM? ALL": blob})
    w = s.get_math_waveform(2)
    assert "F2:WAVEFORM? ALL" in t.log
    assert w.y == pytest.approx([1.0, 2.0])
    assert (w.channel, w.source) == (2, "F2")
    assert s.get_trace_waveform("f2").source == "F2"


def test_get_math_waveform_empty_names_trace():
    blob = build_wavedesc([], gain=1.0, voff=0.0, dx=1e-9, x0=0.0)
    s, _ = make(answers={"F1:WAVEFORM? ALL": blob})
    with pytest.raises(ScopeError, match="F1 has no waveform"):
        s.get_math_waveform(1)


def test_channel_waveform_has_source():
    blob = build_wavedesc([1], gain=1.0, voff=0.0, dx=1e-9, x0=0.0)
    s, _ = make(answers={"C3:WAVEFORM? ALL": blob})
    assert s.get_waveform(3).source == "C3"


# ----------------------------------------------------------------- trigger sources line / ext


from scopemcp.models import TriggerSource  # noqa: E402

_SRC_RANGE = {"Acquisition.Trigger.Source.Range": "C1,C2,C3,C4,Ext,Line"}


def test_trigger_line_source():
    s, t = make(state={**_SRC_RANGE, "Acquisition.Trigger.Source": "C1"})
    s.configure_trigger(TriggerConfig(source=TriggerSource.LINE, slope=TriggerSlope.FALLING))
    assert t.vbs_writes() == [
        "VBS 'app.Acquisition.Trigger.Type = \"Edge\"'",
        "VBS 'app.Acquisition.Trigger.Source = \"Line\"'",
        "VBS 'app.Acquisition.Trigger.Line.Slope = \"Negative\"'",
    ]
    t.state.update({"Acquisition.Trigger.Type": "Edge", "Acquisition.TriggerMode": "Auto",
                    "Acquisition.Trigger.HoldoffType": "Off"})
    tr = s.get_trigger()
    assert tr.source == TriggerSource.LINE and tr.slope == TriggerSlope.FALLING
    assert tr.level is None and tr.coupling is None
    s.configure_trigger(tr)  # a read-back config can be applied again


@pytest.mark.parametrize("cfg", [
    TriggerConfig(source="line", level=0.5),
    TriggerConfig(source="line", coupling=TriggerCoupling.AC),
    TriggerConfig(source="line", type=TriggerType.PULSE_WIDTH),
])
def test_trigger_line_rejects_level_coupling_width(cfg):
    s, t = make(state=_SRC_RANGE)
    with pytest.raises(UnsupportedFeature):
        s.configure_trigger(cfg)
    assert t.vbs_writes() == []


def test_trigger_level_on_current_line_source_rejected():
    s, _ = make(state={"Acquisition.Trigger.Source": "Line"})
    with pytest.raises(UnsupportedFeature, match="no level"):
        s.configure_trigger(TriggerConfig(level=1.0))


def test_trigger_ext_source_and_unavailable_ext10():
    s, t = make(state=_SRC_RANGE)
    s.configure_trigger(TriggerConfig(source=TriggerSource.EXT, level=0.4,
                                      coupling=TriggerCoupling.AC))
    assert t.state["Acquisition.Trigger.Source"] == "Ext"
    assert t.state["Acquisition.Trigger.Ext.Level"] == "0.4"
    assert t.state["Acquisition.Trigger.Ext.Coupling"] == "AC"
    with pytest.raises(UnsupportedFeature, match="ext10"):
        s.configure_trigger(TriggerConfig(source=TriggerSource.EXT10))
