import struct
import zlib

import pytest

from fake_transport import FakeTransport
from scopemcp import ScopeError, UnsupportedFeature, connect
from scopemcp.drivers.rigol import (
    DS1000Z,
    DS2000,
    MSO5000,
    RigolScope,
    bmp_to_png,
    channels_from_model,
    detect_family,
)
from scopemcp.models import *

IDN_DS2000 = "RIGOL TECHNOLOGIES,DS2072A,DS2D1234567890,00.03.05"
IDN_DS1000Z = "RIGOL TECHNOLOGIES,DS1054Z,DS1ZA000000001,00.04.04.SP3"
IDN_MSO5000 = "RIGOL TECHNOLOGIES,MSO5074,MS5A000000001,00.01.02.03.00"


class RigolSim(FakeTransport):
    """FakeTransport that remembers 'HEADER value' writes and answers 'HEADER?' from them."""

    def __init__(self, idn, answers=None):
        super().__init__(idn, answers)
        self.state: dict[str, str] = {}
        self.raw_writes: list[bytes] = []
        self.timeouts: list[float] = []
        self.timeout = 10.0

    def write(self, cmd):
        super().write(cmd)
        hdr, _, arg = cmd.partition(" ")
        if arg and not hdr.startswith("*"):
            self.state[hdr.upper()] = arg

    def write_raw(self, data: bytes):
        self.log.append("<write_raw>")
        self.raw_writes.append(data)

    def set_timeout(self, seconds):
        self.timeouts.append(seconds)

    def query(self, cmd):
        key = cmd[:-1].upper()
        if cmd not in self.answers and key in self.state:
            self.log.append(cmd)
            return self.state[key]
        return super().query(cmd)


def make(idn=IDN_DS2000, **answers):
    t = RigolSim(idn, answers)
    s = RigolScope(t)
    s.busy_settle = 0.0
    s.command_delay = 0.0
    s.settle_timeout = 0.0
    return t, s


def block(payload: bytes) -> bytes:
    n = str(len(payload))
    return f"#{len(n)}{n}".encode() + payload


# ---------------------------------------------------------------- detection


@pytest.mark.parametrize(
    "model,family,nch",
    [
        ("DS2072A", DS2000, 2),
        ("DS2072", DS2000, 2),
        ("MSO2302A", DS2000, 2),
        ("DS4054", DS2000, 4),
        ("DS1054Z", DS1000Z, 4),
        ("DS1202Z-E", DS1000Z, 2),
        ("MSO1104Z-S", DS1000Z, 4),
        ("MSO5074", MSO5000, 4),
        ("MSO5072", MSO5000, 2),
        ("DS7034", MSO5000, 4),
        ("MSO8104", MSO5000, 4),
        ("DHO804", MSO5000, 4),
    ],
)
def test_family_and_channels(model, family, nch):
    assert detect_family(model) == family
    assert channels_from_model(model) == nch


def test_old_ds1000e_rejected():
    with pytest.raises(ScopeError):
        detect_family("DS1102E")


def test_init_and_info():
    t, s = make(IDN_DS2000)
    assert s.family == DS2000 and s.num_channels == 2
    info = s.info()
    assert info.vendor == "RIGOL TECHNOLOGIES" and info.model == "DS2072A"
    assert info.driver == "rigol" and info.firmware == "00.03.05"
    assert t.writes() == []  # nothing sent on connect


@pytest.mark.parametrize("idn,family,nch", [(IDN_DS1000Z, DS1000Z, 4), (IDN_MSO5000, MSO5000, 4)])
def test_init_other_families(idn, family, nch):
    _, s = make(idn)
    assert (s.family, s.num_channels) == (family, nch)


# ---------------------------------------------------------------- factory


def test_connect_autodetects_rigol():
    t = RigolSim(IDN_DS1000Z)
    s = connect("fake", transport=t)
    assert isinstance(s, RigolScope) and s.family == DS1000Z


def test_connect_forced_rigol():
    t = RigolSim(IDN_DS2000)
    s = connect("fake", transport=t, driver="rigol")
    assert isinstance(s, RigolScope)


# ---------------------------------------------------------------- channels


def test_channel_writes_only_given_fields():
    t, s = make()
    s.configure_channel(2, ChannelConfig(scale=0.5, enabled=True))
    assert t.writes() == [":CHANnel2:DISPlay 1", ":CHANnel2:SCALe 0.5"]


def test_channel_config_and_readback_ds2000():
    t, s = make()
    s.configure_channel(
        1,
        ChannelConfig(
            enabled=True,
            scale=0.2,
            offset=1.5,
            coupling=Coupling.AC,
            termination=Termination.FIFTY,
            bandwidth_limit=20e6,
            probe_attenuation=10,
            invert=False,
        ),
    )
    assert t.writes() == [
        ":CHANnel1:DISPlay 1",
        ":CHANnel1:PROBe 10",
        ":CHANnel1:COUPling AC",
        ":CHANnel1:IMPedance FIFTy",
        ":CHANnel1:BWLimit 20M",
        ":CHANnel1:SCALe 0.2",
        ":CHANnel1:OFFSet -1.5",  # Rigol offset sign is opposite to "voltage at centre"
        ":CHANnel1:INVert 0",
    ]
    # scope replies in its own short forms
    t.state.update({":CHANNEL1:IMPEDANCE": "FIFT", ":CHANNEL1:OFFSET": "-1.500000e+00"})
    c = s.get_channel(1)
    assert c.enabled is True and c.label is None
    assert (c.scale, c.offset, c.position) == (0.2, 1.5, 0.0)
    assert c.coupling == Coupling.AC and c.termination == Termination.FIFTY
    assert c.bandwidth_limit == 20e6 and c.probe_attenuation == 10 and c.invert is False


def test_bandwidth_off_and_invalid():
    t, s = make(IDN_DS1000Z)
    s.configure_channel(3, ChannelConfig(bandwidth_limit=0))
    assert t.writes() == [":CHANnel3:BWLimit OFF"]
    with pytest.raises(UnsupportedFeature):
        s.configure_channel(3, ChannelConfig(bandwidth_limit=100e6))  # DS1000Z: 20M only
    with pytest.raises(UnsupportedFeature):
        s.configure_channel(3, ChannelConfig(probe_attenuation=3))


def test_ds1000z_has_no_50_ohm_and_reads_meg():
    t, s = make(IDN_DS1000Z)
    with pytest.raises(UnsupportedFeature):
        s.configure_channel(1, ChannelConfig(termination=Termination.FIFTY))
    s.configure_channel(1, ChannelConfig(termination=Termination.MEG))  # no-op
    assert t.writes() == []
    t.answers.update(
        {
            ":CHANnel1:DISPlay?": "1",
            ":CHANnel1:SCALe?": "1.000000e+00",
            ":CHANnel1:OFFSet?": "0.000000e+00",
            ":CHANnel1:COUPling?": "DC",
            ":CHANnel1:BWLimit?": "OFF",
            ":CHANnel1:PROBe?": "1.000000e+01",
            ":CHANnel1:INVert?": "0",
        }
    )
    c = s.get_channel(1)
    assert c.termination == Termination.MEG and c.bandwidth_limit == 0 and c.offset == 0.0
    assert not any("IMPedance" in x for x in t.log)


def test_label_supported_on_mso5000():
    t, s = make(IDN_MSO5000)
    s.set_channel_label(2, "VBUS")
    assert t.writes() == [":CHANnel2:LABel:CONTent VBUS", ":CHANnel2:LABel:SHOW 1"]
    t.answers[":CHANnel2:LABel:CONTent?"] = '"VBUS"'
    t.state.update({":CHANNEL2:" + k: v for k, v in {
        "DISPLAY": "1", "SCALE": "1", "OFFSET": "0", "COUPLING": "DC",
        "BWLIMIT": "OFF", "PROBE": "1", "INVERT": "0"}.items()})
    assert s.get_channel(2).label == "VBUS"


@pytest.mark.parametrize("idn", [IDN_DS2000, IDN_DS1000Z])
def test_label_unsupported(idn):
    t, s = make(idn)
    with pytest.raises(UnsupportedFeature):
        s.set_channel_label(1, "CLK")
    assert t.writes() == []


def test_position_and_channel_range():
    t, s = make()
    with pytest.raises(UnsupportedFeature):
        s.configure_channel(1, ChannelConfig(position=1))
    with pytest.raises(ScopeError):
        s.configure_channel(3, ChannelConfig(scale=1))  # DS2072A has 2 channels


# ---------------------------------------------------------------- trigger


def test_edge_trigger():
    t, s = make()
    s.configure_trigger(
        TriggerConfig(
            type=TriggerType.EDGE,
            source=2,
            level=1.25,
            slope=TriggerSlope.FALLING,
            coupling=TriggerCoupling.HF_REJECT,
            mode=TriggerMode.NORMAL,
            holdoff=1e-6,
        )
    )
    assert t.writes() == [
        ":TRIGger:MODE EDGE",
        ":TRIGger:EDGe:SOURce CHAN2",
        ":TRIGger:EDGe:LEVel 1.25",
        ":TRIGger:EDGe:SLOPe NEGative",
        ":TRIGger:COUPling HFReject",
        ":TRIGger:HOLDoff 1e-06",
        ":TRIGger:SWEep NORMal",
    ]
    t.state.update(
        {
            ":TRIGGER:MODE": "EDGE",
            ":TRIGGER:EDGE:SOURCE": "CHAN2",
            ":TRIGGER:EDGE:SLOPE": "NEG",
            ":TRIGGER:COUPLING": "HFR",
            ":TRIGGER:SWEEP": "NORM",
        }
    )
    tr = s.get_trigger()
    assert tr.type == TriggerType.EDGE and tr.source == 2 and tr.level == 1.25
    assert tr.slope == TriggerSlope.FALLING and tr.coupling == TriggerCoupling.HF_REJECT
    assert tr.mode == TriggerMode.NORMAL and tr.holdoff == 1e-6
    assert tr.pulse_condition is None


def test_pulse_trigger_and_readback():
    t, s = make(IDN_DS1000Z)
    s.configure_trigger(
        TriggerConfig(
            type=TriggerType.PULSE_WIDTH,
            source=1,
            slope=TriggerSlope.RISING,
            pulse_condition=PulseCondition.LESS_THAN,
            pulse_width=2e-6,
        )
    )
    assert t.writes() == [
        ":TRIGger:MODE PULSe",
        ":TRIGger:PULSe:SOURce CHAN1",
        ":TRIGger:PULSe:WHEN PLESs",
        ":TRIGger:PULSe:UWIDth 2e-06",
    ]
    t.state.update(
        {
            ":TRIGGER:MODE": "PULS",
            ":TRIGGER:PULSE:SOURCE": "CHAN1",
            ":TRIGGER:PULSE:LEVEL": "0.5",
            ":TRIGGER:PULSE:WHEN": "PLES",
            ":TRIGGER:COUPLING": "DC",
            ":TRIGGER:SWEEP": "AUTO",
            ":TRIGGER:HOLDOFF": "1.6e-08",
        }
    )
    tr = s.get_trigger()
    assert tr.type == TriggerType.PULSE_WIDTH and tr.slope == TriggerSlope.RISING
    assert tr.pulse_condition == PulseCondition.LESS_THAN and tr.pulse_width == 2e-6
    # changing only the condition keeps the polarity
    t.state[":TRIGGER:PULSE:WHEN"] = "NLES"
    t.log.clear()
    s.configure_trigger(TriggerConfig(pulse_condition=PulseCondition.GREATER_THAN, pulse_width=1e-3))
    assert t.writes() == [":TRIGger:PULSe:WHEN NGReater", ":TRIGger:PULSe:LWIDth 0.001"]


def test_trigger_unsupported():
    t, s = make()
    with pytest.raises(UnsupportedFeature):
        s.configure_trigger(TriggerConfig(coupling=TriggerCoupling.NOISE_REJECT))
    with pytest.raises(ScopeError):
        s.configure_trigger(TriggerConfig(type=TriggerType.EDGE, pulse_width=1e-6))


def test_single_run_and_state():
    t, s = make(**{":TRIGger:STATus?": "WAIT"})
    t.state[":TRIGGER:SWEEP"] = "NORM"
    s.single()
    assert t.writes() == [":SINGle"]
    t.state[":TRIGGER:SWEEP"] = "SING"
    assert s.get_run_state() == RunState.SINGLE and s.is_triggered() is False
    t.answers[":TRIGger:STATus?"] = "STOP"
    assert s.is_triggered() is True and s.get_run_state() == RunState.STOP
    t.log.clear()
    s.run()  # leaves single-shot sweep, restoring the previous one
    assert t.writes() == [":TRIGger:SWEep NORMal", ":RUN"]
    s.force_trigger()
    assert t.writes()[-1] == ":TFORce"


# ---------------------------------------------------------------- timebase / acquisition


def test_timebase_position_maps_to_offset():
    t, s = make(IDN_DS1000Z)  # 12 divisions
    s.configure_timebase(TimebaseConfig(scale=1e-3, position=25))
    # trigger at 25 % of a 12 ms screen -> centre is 3 ms after the trigger
    assert t.writes() == [":TIMebase:MAIN:SCALe 0.001", ":TIMebase:MAIN:OFFSet 0.003"]
    tb = s.get_timebase()
    assert tb.scale == 1e-3 and tb.position == pytest.approx(25) and tb.delay == 0
    t.state[":TIMEBASE:MAIN:OFFSET"] = "0.02"  # beyond the screen
    tb = s.get_timebase()
    assert tb.position == 0 and tb.delay == pytest.approx(0.014)


def test_average_acquisition():
    t, s = make()
    s.configure_acquisition(AcquisitionConfig(mode=AcquisitionMode.AVERAGE, averages=64))
    assert t.writes() == [":ACQuire:TYPE AVERages", ":ACQuire:AVERages 64"]
    t.state.update({":ACQUIRE:TYPE": "AVER"})
    t.answers.update({":ACQuire:SRATe?": "2.000000e+09", ":ACQuire:MDEPth?": "AUTO",
                      ":TIMebase:MAIN:SCALe?": "1.0e-06"})
    a = s.get_acquisition()
    assert a.mode == AcquisitionMode.AVERAGE and a.averages == 64
    assert a.sample_rate == 2e9 and a.record_length == 28000  # 2 GS/s * 14 us
    with pytest.raises(ScopeError):
        s.configure_acquisition(AcquisitionConfig(averages=10))
    with pytest.raises(UnsupportedFeature):
        s.configure_acquisition(AcquisitionConfig(sample_rate=1e9))


def test_memory_depth_formats():
    t, s = make(IDN_MSO5000)
    s.configure_acquisition(AcquisitionConfig(record_length=10_000_000))
    t2, s2 = make(IDN_DS1000Z)
    s2.configure_acquisition(AcquisitionConfig(record_length=12_000_000))
    assert t.writes() == [":ACQuire:MDEPth 10M"]
    assert t2.writes() == [":ACQuire:MDEPth 12000000"]


# ---------------------------------------------------------------- measurements


def test_measure_ds2000_syntax():
    t, s = make(
        **{
            ":MEASure:VPP? CHAN1": "3.120000e+00",
            ":MEASure:FREQuency? CHAN2": "9.9E37",
            ":MEASure:RDELay? CHAN1,CHAN2": "1.0e-06",
            ":MEASure:PDUTy? CHAN1": "5.000000e-01",
        }
    )
    r = s.measure(MeasurementType.PK_PK, 1)
    assert r.value == 3.12 and r.unit == "V"
    assert s.measure(MeasurementType.FREQUENCY, 2).value is None
    assert s.measure(MeasurementType.DELAY, 1, 2).value == 1e-6
    assert s.measure(MeasurementType.DUTY_CYCLE, 1).value == pytest.approx(50.0)
    assert all("?" in c for c in t.log)  # queries only
    with pytest.raises(ScopeError):
        s.measure(MeasurementType.DELAY, 1)


def test_measure_ds1000z_syntax():
    t, s = make(
        IDN_DS1000Z,
        **{
            ":MEASure:ITEM? VPP,CHAN3": "2.0e+00",
            ":MEASure:ITEM? FREQuency,CHAN1": "9.9E37",
        },
    )
    assert s.measure(MeasurementType.PK_PK, 3).value == 2.0
    assert s.measure(MeasurementType.FREQUENCY, 1).value is None


def test_screen_measurements_ds1000z():
    t, s = make(
        IDN_DS1000Z,
        **{
            ":MEASure:ITEM? VRMS,CHAN1": "1.0",
            r"re::MEASure:STATistic:ITEM\? (AVERages|MINimum|MAXimum),VRMS,CHAN1": "1.1",
            ":MEASure:STATistic:ITEM? DEViation,VRMS,CHAN1": "9.9E37",
        },
    )
    assert s.add_measurement(MeasurementType.RMS, 1) == 1
    assert t.writes() == [":MEASure:ITEM VRMS,CHAN1", ":MEASure:STATistic:DISPlay 1"]
    [m] = s.get_measurements()
    assert (m.type, m.source, m.value, m.mean, m.maximum, m.std_dev) == (
        MeasurementType.RMS, 1, 1.0, 1.1, 1.1, None
    )
    s.clear_measurements()
    assert t.writes()[-1] == ":MEASure:CLEar ALL" and s.get_measurements() == []


def test_screen_measurements_ds2000():
    t, s = make(
        **{
            ":MEASure:VPP? CHAN2": "2.0",
            r"re::MEASure:VPP:S(AVerage|MINimum|MAXimum|DEViation)\? CHAN2": "2.5",
        }
    )
    assert s.add_measurement(MeasurementType.PK_PK, 2) == 1
    assert t.writes()[0] == ":MEASure:VPP CHAN2"
    [m] = s.get_measurements()
    assert m.value == 2.0 and m.mean == 2.5 and m.std_dev == 2.5
    s.clear_measurements()
    assert t.writes()[-1] == ":MEASure:CLEar"


def test_mso5000_delay_item_name():
    t, s = make(IDN_MSO5000, **{":MEASure:ITEM? RRDelay,CHAN1,CHAN3": "5e-9"})
    assert s.measure(MeasurementType.DELAY, 1, 3).value == 5e-9


# ---------------------------------------------------------------- waveform


def test_waveform_scaling_from_preamble():
    data = bytes([127, 152, 102, 0])
    t, s = make(
        IDN_DS1000Z,
        **{
            # format,type,points,count,xinc,xorig,xref,yinc,yorig,yref
            ":WAVeform:PREamble?": "0,0,4,1,1.000000e-06,-6.000000e-06,0,4.000000e-02,-25,127",
            ":WAVeform:DATA?": data,
            ":TRIGger:STATus?": "RUN",
            ":CHANnel2:OFFSet?": "-1.0",  # = yorig (counts) * yinc
        },
    )
    wf = s.get_waveform(2)
    assert t.writes() == [":WAVeform:SOURce CHAN2", ":WAVeform:FORMat BYTE", ":WAVeform:MODE NORMal"]
    assert wf.x0 == -6e-6 and wf.dx == 1e-6
    # V = (byte - yorig - yref) * yinc
    assert wf.y == pytest.approx([1.0, 2.0, 0.0, -4.08])
    wf2 = s.get_waveform(2, max_points=2)
    assert wf2.y == pytest.approx([1.0, 0.0]) and wf2.dx == 2e-6


def test_waveform_raw_mode_when_stopped():
    pre_norm = "0,0,2,1,1e-6,0,0,1,0,0"
    pre_raw = "0,2,6,1,1e-7,0,0,1,0,0"
    t, s = make(IDN_DS1000Z, **{":TRIGger:STATus?": "STOP"})
    t.answers[":WAVeform:PREamble?"] = lambda c: pre_raw if t.state.get(":WAVEFORM:MODE") == "RAW" else pre_norm
    t.answers[":WAVeform:DATA?"] = lambda c: (bytes(range(int(t.state[":WAVEFORM:STARt".upper()]) - 1,
                                                          int(t.state[":WAVEFORM:STOP"]))))
    import scopemcp.drivers.rigol as rig
    old, rig.RAW_CHUNK = rig.RAW_CHUNK, 4
    try:
        wf = s.get_waveform(1, max_points=100)
    finally:
        rig.RAW_CHUNK = old
    assert wf.y == [0, 1, 2, 3, 4, 5] and wf.dx == 1e-7
    assert ":WAVeform:STARt 5" in t.writes() and ":WAVeform:STOP 6" in t.writes()


# ---------------------------------------------------------------- screenshot


def _bmp(w=2, h=2):
    # bottom-up 24-bit: row0 (bottom) = blue, red ; row1 (top) = green, white
    rows = [bytes([255, 0, 0, 0, 0, 255]), bytes([0, 255, 0, 255, 255, 255])]
    stride = (w * 3 + 3) & ~3
    pix = b"".join(r + b"\0" * (stride - len(r)) for r in rows)
    hdr = b"BM" + struct.pack("<IHHI", 54 + len(pix), 0, 0, 54)
    dib = struct.pack("<IiiHHIIiiII", 40, w, h, 1, 24, 0, len(pix), 0, 0, 0, 0)
    return hdr + dib + pix


def _png_pixels(png):
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    pos, idat, ihdr = 8, b"", None
    while pos < len(png):
        ln = struct.unpack(">I", png[pos : pos + 4])[0]
        tag, body = png[pos + 4 : pos + 8], png[pos + 8 : pos + 8 + ln]
        assert struct.unpack(">I", png[pos + 8 + ln : pos + 12 + ln])[0] == zlib.crc32(tag + body)
        if tag == b"IHDR":
            ihdr = struct.unpack(">IIBBBBB", body)
        elif tag == b"IDAT":
            idat += body
        pos += 12 + ln
    return ihdr, zlib.decompress(idat)


def test_bmp_to_png():
    ihdr, raw = _png_pixels(bmp_to_png(_bmp()))
    assert ihdr[:4] == (2, 2, 8, 2)
    # top row first, RGB
    assert raw == b"\x00" + bytes([0, 255, 0, 255, 255, 255]) + b"\x00" + bytes([0, 0, 255, 255, 0, 0])


def test_screenshot_ds2000_converts_bmp():
    t, s = make(**{":DISPlay:DATA?": _bmp()})
    png = s.screenshot(ImageFormat.PNG)
    assert png.startswith(b"\x89PNG")
    assert s.screenshot(ImageFormat.BMP) == _bmp()
    with pytest.raises(UnsupportedFeature):
        s.screenshot(ImageFormat.JPG)
    assert t.timeouts and t.timeouts[-1] == 10.0  # timeout restored


def test_screenshot_ds1000z_png():
    png = b"\x89PNG\r\n\x1a\nfake"
    t, s = make(IDN_DS1000Z, **{":DISPlay:DATA? ON,OFF,PNG": png})
    assert s.screenshot() == png


# ---------------------------------------------------------------- setups / errors


def test_setup_get_set():
    blob = bytes(range(256))
    t, s = make(IDN_DS1000Z, **{":SYSTem:SETup?": blob})
    assert s.get_setup() == blob
    s.set_setup(blob)
    assert t.raw_writes == [b":SYSTem:SETup #3256" + blob + b"\n"]
    assert t.log[-1] == "*OPC?"
    with pytest.raises(ScopeError):
        s.set_setup(b"")


def test_setup_slots():
    t, s = make(IDN_MSO5000)
    s.save_setup_slot(3)
    s.recall_setup_slot(3)
    assert t.writes() == [":SAVE:SETup C:/scopemcp_setup3.stp", ":LOAD:SETup C:/scopemcp_setup3.stp"]
    with pytest.raises(ScopeError):
        s.save_setup_slot(0)
    _, s2 = make(IDN_DS2000)
    with pytest.raises(UnsupportedFeature):
        s2.save_setup_slot(1)


def test_errors_and_reset():
    errs = iter(['-113,"Undefined header"', '0,"No error"'])
    t, s = make(**{":SYSTem:ERRor?": lambda c: next(errs)})
    assert s.get_errors() == ["-113: Undefined header"]
    s.reset()
    s.autoset()
    assert t.writes() == ["*RST", ":AUToscale"]


def test_command_delay(monkeypatch):
    t, s = make()
    slept = []
    import scopemcp.drivers.rigol as rig
    monkeypatch.setattr(rig.time, "sleep", slept.append)
    s.command_delay = 0.05
    s.stop()
    assert slept == [0.05]


# ---------------------------------------------------------------- review follow-ups


def test_pulse_trigger_mso5000_uses_greater_less():
    # DS7000/MSO5000 guide: :TRIGger:PULSe:WHEN {GREater|LESS|GLESs}, no PGReater/NLESs
    t, s = make(IDN_MSO5000)
    s.configure_trigger(
        TriggerConfig(
            type=TriggerType.PULSE_WIDTH,
            slope=TriggerSlope.FALLING,
            pulse_condition=PulseCondition.LESS_THAN,
            pulse_width=2e-6,
        )
    )
    assert t.writes() == [
        ":TRIGger:MODE PULSe",
        ":TRIGger:PULSe:POLarity NEGative",
        ":TRIGger:PULSe:WHEN LESS",
        ":TRIGger:PULSe:UWIDth 2e-06",
    ]
    t.state.update(
        {
            ":TRIGGER:MODE": "PULS",
            ":TRIGGER:PULSE:SOURCE": "CHAN2",
            ":TRIGGER:PULSE:LEVEL": "0.1",
            ":TRIGGER:PULSE:WHEN": "GRE",
            ":TRIGGER:PULSE:LWIDTH": "1e-06",
            ":TRIGGER:COUPLING": "DC",
            ":TRIGGER:SWEEP": "NORM",
            ":TRIGGER:HOLDOFF": "1e-08",
        }
    )
    tr = s.get_trigger()
    assert tr.pulse_condition == PulseCondition.GREATER_THAN and tr.pulse_width == 1e-6
    assert ":TRIGger:PULSe:POLarity?" not in t.log
    t.log.clear()
    s.configure_trigger(TriggerConfig(pulse_width=5e-6))  # condition read back: GREater
    assert t.writes() == [":TRIGger:PULSe:LWIDth 5e-06"]


def test_is_triggered_ignores_stale_stop_right_after_single(monkeypatch):
    import scopemcp.drivers.rigol as rig

    now = [100.0]
    monkeypatch.setattr(rig.time, "monotonic", lambda: now[0])
    t, s = make(**{":TRIGger:STATus?": "STOP"})
    t.state[":TRIGGER:SWEEP"] = "AUTO"
    s.single()
    # :SINGle not processed yet: the old STOP must not count as "triggered"
    assert s.is_triggered() is False
    now[0] += rig.SINGLE_ARM_GRACE  # never saw it armed: trust STOP after the grace period
    assert s.is_triggered() is True
    s.single()
    t.answers[":TRIGger:STATus?"] = "WAIT"
    assert s.is_triggered() is False
    t.answers[":TRIGger:STATus?"] = "STOP"
    assert s.is_triggered() is True  # armed was seen: no grace needed


def test_waveform_raw_ds2000_uses_begin_status_end():
    pre_norm = "0,0,2,1,1e-6,0,0,1,0,0"
    pre_raw = "0,2,6,1,1e-7,0,0,1,0,0"
    t, s = make(IDN_DS2000, **{":TRIGger:STATus?": "STOP"})
    t.answers[":WAVeform:PREamble?"] = lambda c: pre_raw if t.state.get(":WAVEFORM:MODE") == "RAW" else pre_norm
    blocks = [bytes([0, 1, 2, 3]), bytes([4, 5])]
    statuses = ["READ,6", "IDLE,2"]
    t.answers[":WAVeform:STATus?"] = lambda c: statuses.pop(0)
    t.answers[":WAVeform:DATA?"] = lambda c: blocks.pop(0)
    wf = s.get_waveform(1, max_points=100)
    assert wf.y == [0, 1, 2, 3, 4, 5] and wf.dx == 1e-7
    w = t.writes()
    assert w[w.index(":WAVeform:MODE RAW"):] == [
        ":WAVeform:MODE RAW",
        ":WAVeform:RESet",
        ":WAVeform:BEGin",
        ":WAVeform:END",
    ]
    assert not any(c.startswith(":WAVeform:STARt") for c in w)


def test_reset_waits_before_opc(monkeypatch):
    """DS2302 fw 00.02.01 drops *OPC? sent right after *RST: settle first."""
    import scopemcp.drivers.rigol as rigol_mod

    t, s = make(idn="RIGOL TECHNOLOGIES,DS2302,DS2A152001017,00.02.01")
    s.busy_settle = 5.0
    events = []
    monkeypatch.setattr(rigol_mod.time, "sleep", lambda d: events.append(("sleep", d, len(t.log))))
    s.reset()
    rst = t.log.index("*RST")
    opc = t.log.index("*OPC?", rst)
    assert ("sleep", 5.0, rst + 1) in events  # slept after *RST, before *OPC?
    assert opc == rst + 1


def test_ds2000_default_command_delay():
    t = RigolSim("RIGOL TECHNOLOGIES,DS2302,DS2A152001017,00.02.01", {})
    assert RigolScope(t).command_delay == pytest.approx(0.1)
    t2 = RigolSim(IDN_DS1000Z, {})
    assert RigolScope(t2).command_delay == 0.0


def test_waveform_yorigin_in_volts_ds2302():
    """Real DS2302 fw 00.02.01: YORigin is the offset in volts (20), not counts."""
    t, s = make(
        "RIGOL TECHNOLOGIES,DS2302,DS2A152001017,00.02.01",
        **{
            ":WAVeform:PREamble?": "0,0,1400,1,1e-08,-7e-06,0,0.4,20,127",
            ":WAVeform:DATA?": bytes([177, 175, 178]),
            ":TRIGger:STATus?": "RUN",
            ":CHANnel1:OFFSet?": "20",
        },
    )
    wf = s.get_waveform(1)
    assert wf.y == pytest.approx([0.0, -0.8, 0.4])


def test_reset_waits_until_state_stable(monkeypatch):
    import scopemcp.drivers.rigol as rigol_mod

    t, s = make(idn="RIGOL TECHNOLOGIES,DS2302,DS2A152001017,00.02.01")
    s.settle_timeout = 10.0
    monkeypatch.setattr(rigol_mod.time, "sleep", lambda d: None)
    reads = iter(["10", "1", "1", "1", "1", "1", "1"])
    t.answers[":CHANnel1:PROBe?"] = lambda c: next(reads)
    t.answers[":CHANnel1:SCALe?"] = "1"
    t.answers[":CHANnel1:OFFSet?"] = "2"
    t.answers[":TRIGger:SWEep?"] = "AUTO"
    s.reset()
    # 10 (changing) -> 1, 1, 1: three equal snapshots end the wait after 4 polls
    assert t.log.count(":CHANnel1:PROBe?") == 4


def test_raw_write_is_paced(monkeypatch):
    import scopemcp.drivers.rigol as rigol_mod

    t, s = make()
    s.command_delay = 0.1
    sleeps = []
    monkeypatch.setattr(rigol_mod.time, "sleep", sleeps.append)
    s.write(":RUN")
    assert t.log[-1] == ":RUN" and sleeps == [0.1]



def test_trigger_line_and_ext_sources_per_family():
    from scopemcp.models import TriggerSource

    t, s = make(**{":TRIGger:MODE?": "EDGE"})  # DS2000
    t.log.clear()
    s.configure_trigger(TriggerConfig(source=TriggerSource.LINE))
    assert t.writes() == [":TRIGger:EDGe:SOURce AC"]
    t.state.update({":TRIGGER:EDGE:SOURCE": "AC", ":TRIGGER:EDGE:SLOPE": "POS",
                    ":TRIGGER:COUPLING": "DC", ":TRIGGER:SWEEP": "AUTO", ":TRIGGER:HOLDOFF": "1e-7"})
    tr = s.get_trigger()
    assert tr.source == TriggerSource.LINE and tr.level is None
    s.configure_trigger(TriggerConfig(source="ext5", level=0.5))
    assert t.writes()[-2:] == [":TRIGger:EDGe:SOURce EXT5", ":TRIGger:EDGe:LEVel 0.5"]
    with pytest.raises(UnsupportedFeature):
        s.configure_trigger(TriggerConfig(source="line", level=1.0))
    with pytest.raises(UnsupportedFeature):
        s.configure_trigger(TriggerConfig(source="ext10"))
    # 4-channel DS1000Z: line yes, ext no
    t4, s4 = make(IDN_DS1000Z,
                  **{":TRIGger:MODE?": "EDGE"})
    s4.configure_trigger(TriggerConfig(source="line"))
    assert t4.writes()[-1] == ":TRIGger:EDGe:SOURce AC"
    with pytest.raises(UnsupportedFeature, match="no ext"):
        s4.configure_trigger(TriggerConfig(source="ext"))
