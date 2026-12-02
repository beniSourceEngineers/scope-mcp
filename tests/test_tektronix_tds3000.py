import struct

import pytest

from fake_transport import FakeTransport
from scopemcp import ScopeError, UnsupportedFeature, connect
from scopemcp.drivers.tektronix import TektronixScope
from scopemcp.drivers.tektronix_tds3000 import (
    TDS3000Scope,
    absolute_commands,
    is_tds3000,
    tds3000_channels,
)
from scopemcp.models import *

# as documented in the TDS3000 programmer manual: model with a space, modules after FV
IDN = "TEKTRONIX,TDS 3044B,0,CF:91.1CT FV:v3.41 TDS3FFT:v1.00 TDS3TRG:v1.00"
IDN_AAM = "TEKTRONIX,TDS 3054C,0,CF:91.1CT FV:v4.05 TDS3AAM:v1.00"
IDN_2CH = "TEKTRONIX,TDS 3012B,0,CF:91.1CT FV:v3.41"
IDN_NO_FFT = "TEKTRONIX,TDS 3044B,0,CF:91.1CT FV:v3.41 TDS3TRG:v1.00"


class TekSim(FakeTransport):
    """Remembers 'HEADER value' writes and answers 'HEADER?' from them."""

    def __init__(self, idn, answers=None):
        super().__init__(idn, answers)
        self.state: dict[str, str] = {}

    def write(self, cmd):
        super().write(cmd)
        hdr, _, arg = cmd.partition(" ")
        if arg and not hdr.startswith("*"):
            self.state[hdr.upper()] = arg

    def query(self, cmd):
        key = cmd[:-1].upper()
        if cmd not in self.answers and key in self.state:
            self.log.append(cmd)
            return self.state[key]
        return super().query(cmd)


def make(idn=IDN, **answers):
    t = TekSim(idn, answers)
    return t, TDS3000Scope(t)


# ---------------------------------------------------------------- detection


@pytest.mark.parametrize(
    "model,ok,nch",
    [
        ("TDS 3044B", True, 4),
        ("TDS3054C", True, 4),
        ("TDS 3012B", True, 2),
        ("TDS 3032", True, 2),
        ("MSO4104", False, 4),
        ("TDS 2024B", False, 4),
    ],
)
def test_model_detection(model, ok, nch):
    assert is_tds3000(model) == ok
    if ok:
        assert tds3000_channels(model) == nch


def test_connect_picks_tds3000_driver():
    s = connect("tcp://fake", transport=FakeTransport(IDN))
    assert type(s) is TDS3000Scope
    assert s.num_channels == 4 and s.info().model == "TDS 3044B" and s.info().driver == "tektronix"
    s2 = connect("tcp://fake", transport=FakeTransport(IDN), driver="tektronix")
    assert type(s2) is TDS3000Scope
    s3 = connect("tcp://fake", transport=FakeTransport("TEKTRONIX,MSO4104,C1,FV:v2"))
    assert type(s3) is TektronixScope


def test_init_header_off():
    t, s = make()
    assert t.writes()[:2] == ["HEADer OFF", "VERBose ON"]


# ---------------------------------------------------------------- channels


def test_configure_channel_commands():
    t, s = make()
    t.log.clear()
    s.configure_channel(
        2,
        ChannelConfig(
            enabled=True, probe_attenuation=10, coupling=Coupling.AC, termination=Termination.FIFTY,
            bandwidth_limit=20e6, scale=0.5, offset=0.1, position=-1, invert=True,
        ),
    )
    assert t.writes() == [
        "SELect:CH2 ON",
        "CH2:PRObe 10",  # attenuation, verified on a TDS3044B v3.36
        "CH2:COUPling AC",
        "CH2:IMPedance FIFty",
        "CH2:BANdwidth TWEnty",
        "CH2:SCAle 0.5",
        "CH2:OFFSet 0.1",
        "CH2:POSition -1",
        "CH2:INVert ON",
    ]


def test_channel_rejects_label_and_odd_bandwidth():
    t, s = make()
    with pytest.raises(UnsupportedFeature):
        s.configure_channel(1, ChannelConfig(label="VBUS"))
    with pytest.raises(UnsupportedFeature):
        s.configure_channel(1, ChannelConfig(bandwidth_limit=100e6))
    s.configure_channel(1, ChannelConfig(label=""))  # empty label: no-op, no error


def test_get_channel_parses_long_forms():
    t, s = make(**{
        "SELect:CH1?": "1", "CH1:SCAle?": "2.0E-1", "CH1:OFFSet?": "0.0E0", "CH1:POSition?": "1.5E0",
        "CH1:COUPling?": "DC", "CH1:IMPedance?": "MEG", "CH1:BANdwidth?": "ONEFIFTY",
        "CH1:PRObe?": "1.0E1", "CH1:INVert?": "0",
    })
    c = s.get_channel(1)
    assert c.enabled and c.scale == 0.2 and c.position == 1.5
    assert c.coupling == Coupling.DC and c.termination == Termination.MEG
    assert c.bandwidth_limit == 150e6
    assert c.probe_attenuation == pytest.approx(10)
    assert c.invert is False and c.label is None


# ---------------------------------------------------------------- trigger


def test_edge_trigger():
    t, s = make()
    t.log.clear()
    s.configure_trigger(TriggerConfig(
        type=TriggerType.EDGE, source=3, level=1.65, slope=TriggerSlope.FALLING,
        coupling=TriggerCoupling.HF_REJECT, holdoff=1e-6, mode=TriggerMode.NORMAL,
    ))
    assert t.writes() == [
        "TRIGger:A:TYPe EDGe",
        "TRIGger:A:EDGe:SOUrce CH3",
        "TRIGger:A:LEVel 1.65",
        "TRIGger:A:EDGe:SLOpe FALL",
        "TRIGger:A:EDGe:COUPling HFRej",
        "TRIGger:A:HOLdoff:TIMe 1e-06",
        "TRIGger:A:MODe NORMal",
        "ACQuire:STOPAfter RUNSTop",
    ]


def test_pulse_width_trigger():
    t, s = make()
    t.log.clear()
    s.configure_trigger(TriggerConfig(
        type=TriggerType.PULSE_WIDTH, source=1, slope=TriggerSlope.RISING,
        pulse_condition=PulseCondition.LESS_THAN, pulse_width=200e-9,
    ))
    assert t.writes() == [
        "TRIGger:A:TYPe PULse",
        "TRIGger:A:PULse:CLAss WIDth",
        "TRIGger:A:PULse:SOUrce CH1",
        "TRIGger:A:PULse:WIDth:POLarity POSITIVe",
        "TRIGger:A:PULse:WIDth:WHEn LESSThan",
        "TRIGger:A:PULse:WIDth:WIDth 2e-07",
    ]


def test_trigger_line_and_ext():
    t, s = make()
    t.log.clear()
    s.configure_trigger(TriggerConfig(type=TriggerType.EDGE, source=TriggerSource.LINE))
    assert "TRIGger:A:EDGe:SOUrce LINE" in t.writes()
    with pytest.raises(UnsupportedFeature):  # no EXT input on 4-channel models
        s.configure_trigger(TriggerConfig(type=TriggerType.EDGE, source=TriggerSource.EXT))
    with pytest.raises(UnsupportedFeature):
        s.configure_trigger(TriggerConfig(type=TriggerType.EDGE, source=TriggerSource.LINE, level=0.5))
    with pytest.raises(UnsupportedFeature):
        s.configure_trigger(TriggerConfig(type=TriggerType.EDGE, slope=TriggerSlope.EITHER))
    with pytest.raises(UnsupportedFeature):
        s.configure_trigger(TriggerConfig(coupling=TriggerCoupling.AC))
    t2, s2 = make(IDN_2CH)
    s2.configure_trigger(TriggerConfig(type=TriggerType.EDGE, source=TriggerSource.EXT10))
    assert "TRIGger:A:EDGe:SOUrce EXT10" in t2.writes()


def test_get_trigger_pulse():
    t, s = make(**{
        "TRIGger:A:TYPe?": "PULSE", "TRIGger:A:PULse:CLAss?": "WIDTH", "TRIGger:A:PULse:SOUrce?": "CH2",
        "TRIGger:A:LEVel?": "1.4E0", "TRIGger:A:PULse:WIDth:POLarity?": "NEGATIVE",
        "TRIGger:A:EDGe:COUPling?": "NOISEREJ", "ACQuire:STOPAfter?": "RUNSTOP",
        "TRIGger:A:MODe?": "AUTO", "TRIGger:A:HOLdoff:TIMe?": "2.5E-7",
        "TRIGger:A:PULse:WIDth:WHEn?": "MORETHAN", "TRIGger:A:PULse:WIDth:WIDth?": "1.188E-6",
    })
    g = s.get_trigger()
    assert g.type == TriggerType.PULSE_WIDTH and g.source == 2 and g.level == 1.4
    assert g.slope == TriggerSlope.FALLING and g.coupling == TriggerCoupling.NOISE_REJECT
    assert g.mode == TriggerMode.AUTO and g.pulse_condition == PulseCondition.GREATER_THAN
    assert g.pulse_width == pytest.approx(1.188e-6)


def test_get_trigger_line_has_no_level():
    t, s = make(**{
        "TRIGger:A:TYPe?": "EDGE", "TRIGger:A:EDGe:SOUrce?": "LINE", "TRIGger:A:EDGe:SLOpe?": "RISE",
        "TRIGger:A:EDGe:COUPling?": "DC", "ACQuire:STOPAfter?": "SEQUENCE", "TRIGger:A:HOLdoff:TIMe?": "0",
    })
    g = s.get_trigger()
    assert g.source == TriggerSource.LINE and g.level is None and g.mode == TriggerMode.SINGLE
    assert "TRIGger:A:LEVel?" not in t.log


# ---------------------------------------------------------------- timebase / acquisition


def test_timebase():
    t, s = make()
    t.log.clear()
    s.configure_timebase(TimebaseConfig(scale=1e-3, position=20, delay=0))
    assert t.writes() == [
        "HORizontal:MAIn:SCAle 0.001",
        "HORizontal:DELay:STATE OFF",
        "HORizontal:TRIGger:POSition 20",
    ]
    tb = s.get_timebase()
    assert tb.scale == 1e-3 and tb.position == 20 and tb.delay == 0


def test_acquisition():
    t, s = make(**{"ACQuire:NUMAVg?": "16"})
    s.configure_acquisition(AcquisitionConfig(mode=AcquisitionMode.AVERAGE, record_length=10000))
    assert "ACQuire:MODe AVErage" in t.writes() and "HORizontal:RECORDLength 10000" in t.writes()
    t.state["HORIZONTAL:MAIN:SCALE"] = "1e-3"
    a = s.get_acquisition()
    assert a.mode == AcquisitionMode.AVERAGE and a.averages == 16 and a.sample_rate == pytest.approx(1e6)
    for bad in (AcquisitionConfig(mode=AcquisitionMode.HIGH_RES), AcquisitionConfig(record_length=1000),
                AcquisitionConfig(sample_rate=1e9)):
        with pytest.raises(UnsupportedFeature):
            s.configure_acquisition(bad)


# ---------------------------------------------------------------- measurements


def test_measure_immediate():
    t, s = make(**{"MEASUrement:IMMed:VALue?": "1.0E3"})
    r = s.measure(MeasurementType.RISE_TIME, 1)
    assert "MEASUrement:IMMed:TYPe RISe" in t.writes() and r.value == 1000


def test_four_measurement_slots_and_no_stats_without_aam():
    t, s = make(**{"re:MEASUrement:MEAS\\d:STATE\\?": "1", "re:MEASUrement:MEAS\\d:TYPe\\?": "FREQUENCY",
                   "re:MEASUrement:MEAS\\d:SOUrce1\\?": "CH1", "re:MEASUrement:MEAS\\d:VALue\\?": "5.0E1"})
    res = s.get_measurements()
    assert len(res) == 4 and res[0].value == 50 and res[0].mean is None
    assert not any("MEAN" in c for c in t.log)


def test_stats_with_aam():
    t, s = make(IDN_AAM, **{
        "MEASUrement:MEAS1:STATE?": "1", "re:MEASUrement:MEAS[234]:STATE\\?": "0",
        "MEASUrement:MEAS1:TYPe?": "PK2PK", "MEASUrement:MEAS1:SOUrce1?": "CH2",
        "MEASUrement:MEAS1:VALue?": "1.0", "MEASUrement:MEAS1:MEAN?": "0.9",
        "MEASUrement:MEAS1:MINImum?": "0.8", "MEASUrement:MEAS1:MAXimum?": "1.1",
        "MEASUrement:MEAS1:STDdev?": "0.01", "MEASUrement:MEAS1:COUNt?": "42",
    })
    (r,) = s.get_measurements()
    assert r.type == MeasurementType.PK_PK and r.source == 2 and r.mean == 0.9 and r.count == 42


# ---------------------------------------------------------------- waveform


def _curve_answers(counts):
    raw = struct.pack(f"<{len(counts)}h", *counts)
    return {
        "HORizontal:RECORDLength?": str(len(counts)), "WFMPre:XINcr?": "1.0E-6", "WFMPre:XZEro?": "-5.0E-3",
        "WFMPre:YMUlt?": "1.0E-3", "WFMPre:YOFf?": "0", "WFMPre:YZEro?": "0",
        "WFMPre:XUNit?": '"s"', "WFMPre:YUNit?": '"V"', "CURVe?": raw,
    }


def test_get_waveform():
    t, s = make(**_curve_answers([0, 100, -100, 200]))
    w = s.get_waveform(1)
    assert "DATa:WIDth 2" in t.writes() and "DATa:SOUrce CH1" in t.writes()
    assert not any(c.startswith("WFMOutpre") for c in t.log)
    assert w.y == pytest.approx([0, 0.1, -0.1, 0.2]) and w.dx == 1e-6 and w.source == "C1"
    w2 = s.get_waveform(1, max_points=2)
    assert len(w2.y) == 2 and w2.dx == 2e-6


# ---------------------------------------------------------------- math


def test_math_dual_and_fft():
    t, s = make()
    t.log.clear()
    s.configure_math(1, MathConfig(enabled=True, operation=MathOperation.SUBTRACT, source1="C1", source2="C2"))
    assert t.writes() == ["MATH:TYPe DUAL", 'MATH:DEFINE "CH1-CH2"', "SELect:MATH ON"]
    t.log.clear()
    s.configure_math(1, MathConfig(operation=MathOperation.FFT, source1="C3", scale=10.0, offset=-20))
    assert t.writes() == ["MATH:TYPe FFT", 'MATH:DEFINE "FFT(CH3)"', "MATH:VERTical:SCAle 10",
                          "MATH:VERTical:POSition 2"]
    with pytest.raises(ScopeError):
        s.configure_math(2, MathConfig(enabled=True))  # only F1
    with pytest.raises(UnsupportedFeature):
        s.configure_math(1, MathConfig(operation=MathOperation.INTEGRAL, source1="C1"))  # needs TDS3AAM


def test_math_fft_needs_module():
    t, s = make(IDN_NO_FFT)
    with pytest.raises(UnsupportedFeature):
        s.configure_math(1, MathConfig(operation=MathOperation.FFT, source1="C1"))


def test_math_advanced_with_aam():
    t, s = make(IDN_AAM)
    t.log.clear()
    s.configure_math(1, MathConfig(operation=MathOperation.INTEGRAL, source1="C2"))
    assert t.writes() == ["MATH:TYPe ADVanced", 'MATH:DEFINE "INTG(CH2)"']


@pytest.mark.parametrize(
    "mtype,define,op,s1,s2",
    [
        ("DUAL", '"CH1*REF2"', MathOperation.MULTIPLY, "C1", "REF2"),
        ("FFT", '"FFT( CH3, HAMM, LINEARRMS )"', MathOperation.FFT, "C3", None),
        ("ADVANCED", '"DIFF(CH4)"', MathOperation.DERIVATIVE, "C4", None),
        ("ADVANCED", '"INTG(REF1*CH3)+DELAY(CH1,CH2)"', None, None, None),
    ],
)
def test_get_math(mtype, define, op, s1, s2):
    t, s = make(**{"MATH:TYPe?": mtype, "MATH:DEFINE?": define, "MATH:VERTical:SCAle?": "0.5",
                   "MATH:VERTical:POSition?": "-2", "SELect:MATH?": "1"})
    m = s.get_math(1)
    assert m.operation == op and m.source1 == s1 and m.source2 == s2
    assert m.enabled and m.offset == pytest.approx(1.0) and m.equation == define.strip('"')


def test_math_waveform():
    t, s = make(**{"SELect:MATH?": "1", **_curve_answers([10, 20])})
    t.answers["WFMPre:XUNit?"] = '"Hz"'
    t.answers["WFMPre:YUNit?"] = '"dB"'
    w = s.get_trace_waveform("F1")
    assert "DATa:SOUrce MATH" in t.writes() and w.source == "F1" and w.unit_x == "Hz" and w.unit_y == "dB"
    t.answers["SELect:MATH?"] = "0"
    with pytest.raises(ScopeError):
        s.get_math_waveform(1)


# ---------------------------------------------------------------- screenshot


def test_screenshot_png():
    from scopemcp.drivers.simulated import _tiny_png

    png = _tiny_png()
    t, s = make(**{"HARDCopy STARt": png + b"\n"})
    t.log.clear()
    assert s.screenshot(ImageFormat.PNG) == png
    assert t.writes()[:5] == ["HARDCopy:FORMat PNG", "HARDCopy:LAYout PORTRait", "HARDCopy:INKSaver OFF",
                              "HARDCopy:PORT GPIb", "HARDCopy STARt"]
    with pytest.raises(UnsupportedFeature):
        s.screenshot(ImageFormat.JPG)


# ---------------------------------------------------------------- e*Scope web interface


class EScopeSim(TekSim):
    """Text-only transport like EScopeTransport: no binary blocks, screen via get_screen_png."""

    supports_binary = False
    MAX_COMMAND = 120

    def __init__(self, idn, answers=None, png=b""):
        super().__init__(idn, answers)
        self.png = png

    def write(self, cmd):
        assert len(cmd) <= self.MAX_COMMAND, cmd
        super().write(cmd)

    def query_binary(self, cmd):
        raise AssertionError("binary transfer over e*Scope")

    def get_screen_png(self):
        return self.png


def test_ascii_waveform_over_escope():
    answers = _curve_answers([0])
    answers["CURVe?"] = "0,100,-100,200"
    t = EScopeSim(IDN, answers)
    s = TDS3000Scope(t)
    w = s.get_waveform(2)
    assert "DATa:ENCdg ASCIi" in t.writes()
    assert w.y == pytest.approx([0, 0.1, -0.1, 0.2])


def test_screenshot_over_escope():
    from scopemcp.drivers.simulated import _tiny_png

    png = _tiny_png()
    t = EScopeSim(IDN, png=png + b"junk")
    s = TDS3000Scope(t)
    assert s.screenshot(ImageFormat.PNG) == png
    assert not any(c.startswith("HARDCopy") for c in t.log)
    with pytest.raises(UnsupportedFeature):
        s.screenshot(ImageFormat.BMP)


def test_set_setup_is_chunked_over_escope():
    t = EScopeSim(IDN)
    s = TDS3000Scope(t)
    items = [f":CH{c}:SCALE 1.0E0;POSITION 0.0E0;OFFSET 0.0E0" for c in (1, 2, 3, 4)] * 3
    setup = ";".join(items)
    t.log.clear()
    s.set_setup(setup.encode())
    sent = [c for c in t.writes() if c.startswith(":CH")]
    assert len(sent) > 1 and all(len(c) <= 120 for c in sent)
    assert ";".join(sent).split(";") == absolute_commands(setup)


def test_absolute_commands():
    text = (':HEADER 1;:CH1:SCALE 1.0E0;POSITION 0.0E0;:MEASUREMENT:MEAS1:TYPE FREQUENCY;'
            'DELAY:DIRECTION FORWARDS;EDGE1 RISE;*ESE 0;:CH1:LABEL "a;b"')
    assert absolute_commands(text) == [
        ":HEADER 1", ":CH1:SCALE 1.0E0", ":CH1:POSITION 0.0E0", ":MEASUREMENT:MEAS1:TYPE FREQUENCY",
        ":MEASUREMENT:MEAS1:DELAY:DIRECTION FORWARDS", ":MEASUREMENT:MEAS1:DELAY:EDGE1 RISE",
        "*ESE 0", ':CH1:LABEL "a;b"',
    ]


def test_escope_transport_parses_textarea(monkeypatch):
    import io
    import urllib.request

    from scopemcp.transport import EScopeTransport, TransportError, open_transport

    posted = []

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=None):
        if isinstance(req, str):  # Image.png
            return Resp(b"\x89PNG...")
        posted.append(req.data)
        cmd = req.data.decode().split("\r\n")[0][len("COMMAND="):]
        reply = {"*IDN?": IDN, "CH1:SCAle?": "1.0E0", "MATH:DEFINE?": '"CH1&lt;CH2"'}.get(cmd, "")
        page = f'<HTML><FORM><TEXTAREA READONLY NAME="name">{reply}</TEXTAREA></FORM></HTML>'
        return Resp(page.encode())

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    t = open_transport("http://192.0.2.1/")
    assert isinstance(t, EScopeTransport) and t.resource == "http://192.0.2.1"
    assert t.query("CH1:SCAle?") == "1.0E0"
    assert t.query("MATH:DEFINE?") == '"CH1<CH2"'  # HTML entities decoded
    assert posted[-1] == b"COMMAND=MATH:DEFINE?\r\ngpibsend=Send\r\n"
    assert t.get_screen_png().startswith(b"\x89PNG")
    with pytest.raises(TransportError):
        t.write("X" * 121)  # would crash the scope's web server
    with pytest.raises(TransportError):
        t.query_binary("CURVe?")
    s = connect("http://192.0.2.1", transport=t)
    assert type(s) is TDS3000Scope


def test_no_value_as_sent_by_tds3000():
    # a TDS3044B v3.36 reports "no measurement" as 9.9E37 (not 9.91E37)
    t, s = make(**{"MEASUrement:IMMed:VALue?": "9.9E37"})
    assert s.measure(MeasurementType.FREQUENCY, 1).value is None
