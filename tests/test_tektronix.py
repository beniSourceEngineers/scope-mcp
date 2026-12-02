import struct

import pytest

from fake_transport import FakeTransport
from scopemcp import ScopeError, UnsupportedFeature, connect
from scopemcp.drivers.tektronix import (
    LEGACY,
    NEW,
    TektronixScope,
    channels_from_model,
    detect_family,
)
from scopemcp.drivers.simulated import _tiny_png
from scopemcp.models import *

IDN_NEW = "TEKTRONIX,MSO58,C012345,CF:91.1CT FV:1.44.3.433"
IDN_OLD = "TEKTRONIX,MSO4104,C000123,CF:91.1CT FV:v2.13"


class TekSim(FakeTransport):
    """FakeTransport that remembers 'HEADER value' writes and answers 'HEADER?' from them."""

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


def make(idn=IDN_NEW, **answers):
    t = TekSim(idn, answers)
    return t, TektronixScope(t)


# ---------------------------------------------------------------- detection


@pytest.mark.parametrize(
    "model,family,nch",
    [
        ("MSO58", NEW, 8),
        ("MSO44", NEW, 4),
        ("MSO64B", NEW, 4),
        ("MSO58LP", NEW, 8),
        ("LPD64", NEW, 4),
        ("MSO24", NEW, 4),
        ("MSO2024B", LEGACY, 4),
        ("DPO3032", LEGACY, 2),
        ("MSO4104", LEGACY, 4),
        ("MDO4104C", LEGACY, 4),
        ("DPO5054B", LEGACY, 4),
    ],
)
def test_family_and_channels(model, family, nch):
    assert detect_family(model) == family
    assert channels_from_model(model) == nch


def test_init_sends_header_off_and_branches():
    t, s = make(IDN_NEW)
    assert t.writes()[:2] == ["HEADer OFF", "VERBose ON"]
    assert s.family == NEW and s.num_channels == 8
    t2, s2 = make(IDN_OLD)
    assert s2.family == LEGACY and s2.num_channels == 4
    assert s.info().model == "MSO58" and s.info().driver == "tektronix"


# ---------------------------------------------------------------- channels


def test_channel_config_new_series_writes_only_given_fields():
    t, s = make(IDN_NEW, **{"CH2:PRObe:GAIN?": "0.1"})
    t.log.clear()
    s.configure_channel(2, ChannelConfig(scale=0.5, enabled=True))
    assert t.writes() == ["DISplay:GLObal:CH2:STATE ON", "CH2:SCAle 0.5"]


def test_channel_roundtrip_new_series():
    t, s = make(IDN_NEW, **{"CH2:PRObe:GAIN?": "0.1"})
    t.state.update({"CH2:TERMINATION": "1.0E+6", "CH2:BANDWIDTH": "2.0E+8"})
    s.configure_channel(
        2,
        ChannelConfig(
            enabled=True,
            label="VBUS",
            scale=0.5,
            offset=0.1,
            position=-1,
            coupling=Coupling.AC,
            probe_attenuation=10,
            invert=False,
            bandwidth_limit=20e6,
        ),
    )
    w = t.writes()
    assert 'CH2:LABel:NAMe "VBUS"' in w
    assert "CH2:COUPling AC" in w
    assert "CH2:PROBEFunc:EXTAtten 1" in w  # 10x total with a 10x probe -> ext 1
    assert "CH2:BANdwidth 2e+07" in w
    c = s.get_channel(2)
    assert c.enabled is True and c.label == "VBUS"
    assert (c.scale, c.offset, c.position) == (0.5, 0.1, -1.0)
    assert c.coupling == Coupling.AC
    assert c.termination == Termination.MEG
    assert c.bandwidth_limit == 20e6
    assert c.probe_attenuation == pytest.approx(10)
    assert c.invert is False


def test_label_and_enable_legacy():
    t, s = make(IDN_OLD)
    t.log.clear()
    s.set_channel_label(1, "CLK")
    s.enable_channel(3, False)
    s.configure_channel(1, ChannelConfig(termination=Termination.FIFTY, bandwidth_limit=0))
    assert t.writes() == [
        'CH1:LABel "CLK"',
        "SELect:CH3 OFF",
        "CH1:TERmination FIFty",
        "CH1:BANdwidth FULl",
    ]


def test_unsupported_coupling_and_channel_range():
    t, s = make(IDN_NEW)
    with pytest.raises(UnsupportedFeature):
        s.configure_channel(1, ChannelConfig(coupling=Coupling.GND))
    with pytest.raises(ScopeError):
        s.get_channel(9)
    t2, s2 = make(IDN_OLD)
    s2.configure_channel(1, ChannelConfig(coupling=Coupling.GND))
    assert t2.writes()[-1] == "CH1:COUPling GND"


# ---------------------------------------------------------------- trigger


def test_trigger_edge_roundtrip():
    t, s = make(IDN_NEW)
    t.log.clear()
    s.configure_trigger(
        TriggerConfig(
            type=TriggerType.EDGE,
            source=2,
            level=1.2,
            slope=TriggerSlope.FALLING,
            coupling=TriggerCoupling.HF_REJECT,
            mode=TriggerMode.NORMAL,
            holdoff=1e-6,
        )
    )
    assert t.writes() == [
        "TRIGger:A:TYPe EDGE",
        "TRIGger:A:EDGE:SOUrce CH2",
        "TRIGger:A:LEVel:CH2 1.2",
        "TRIGger:A:EDGE:SLOpe FALL",
        "TRIGger:A:EDGE:COUPling HFRej",
        "TRIGger:A:HOLDoff:BY TIMe",
        "TRIGger:A:HOLDoff:TIMe 1e-06",
        "TRIGger:A:MODe NORMal",
        "ACQuire:STOPAfter RUNSTop",
    ]
    # the scope answers in long form
    t.state.update(
        {
            "TRIGGER:A:TYPE": "EDGE",
            "TRIGGER:A:EDGE:SLOPE": "FALL",
            "TRIGGER:A:EDGE:COUPLING": "HFREJ",
            "TRIGGER:A:MODE": "NORMAL",
            "ACQUIRE:STOPAFTER": "RUNSTOP",
        }
    )
    tr = s.get_trigger()
    assert tr.type == TriggerType.EDGE
    assert (tr.source, tr.level, tr.slope) == (2, 1.2, TriggerSlope.FALLING)
    assert tr.coupling == TriggerCoupling.HF_REJECT
    assert tr.mode == TriggerMode.NORMAL and tr.holdoff == 1e-6


def test_trigger_level_uses_current_source_and_single_mode():
    t, s = make(IDN_NEW, **{"TRIGger:A:TYPe?": "EDGE", "TRIGger:A:EDGE:SOUrce?": "CH3"})
    t.log.clear()
    s.configure_trigger(TriggerConfig(level=0.4, mode=TriggerMode.SINGLE))
    assert t.writes() == [
        "TRIGger:A:LEVel:CH3 0.4",
        "ACQuire:STOPAfter SEQuence",
        "ACQuire:STATE RUN",
    ]


def test_trigger_ac_coupling_unsupported_on_new_series():
    t, s = make(IDN_NEW)
    with pytest.raises(UnsupportedFeature):
        s.configure_trigger(TriggerConfig(coupling=TriggerCoupling.AC))
    t2, s2 = make(IDN_OLD)
    s2.configure_trigger(TriggerConfig(coupling=TriggerCoupling.AC))
    assert t2.writes()[-1] == "TRIGger:A:EDGE:COUPling AC"


def test_pulse_width_trigger_per_family():
    t, s = make(IDN_NEW)
    t.log.clear()
    s.configure_trigger(
        TriggerConfig(
            type=TriggerType.PULSE_WIDTH,
            source=1,
            pulse_condition=PulseCondition.LESS_THAN,
            pulse_width=5e-9,
        )
    )
    assert t.writes() == [
        "TRIGger:A:TYPe WIDth",
        "TRIGger:A:PULSEWidth:SOUrce CH1",
        "TRIGger:A:PULSEWidth:WHEn LESSthan",
        "TRIGger:A:PULSEWidth:LOWLimit 5e-09",
    ]
    t2, s2 = make(IDN_OLD)
    t2.log.clear()
    s2.configure_trigger(
        TriggerConfig(
            type=TriggerType.PULSE_WIDTH,
            pulse_condition=PulseCondition.GREATER_THAN,
            pulse_width=1e-6,
        )
    )
    assert t2.writes() == [
        "TRIGger:A:TYPe PULse",
        "TRIGger:A:PULse:CLAss WIDth",
        "TRIGger:A:PULSEWidth:WHEn MOREthan",
        "TRIGger:A:PULSEWidth:WIDth 1e-06",
    ]


# ---------------------------------------------------------------- timebase / acquisition


def test_timebase_per_family():
    t, s = make(IDN_NEW)
    t.log.clear()
    s.configure_timebase(TimebaseConfig(scale=1e-6, position=20, delay=0))
    assert t.writes() == [
        "HORizontal:MODe:SCAle 1e-06",
        "HORizontal:DELay:MODe OFF",
        "HORizontal:POSition 20",
    ]
    tb = s.get_timebase()
    assert (tb.scale, tb.position, tb.delay) == (1e-6, 20.0, 0.0)
    t2, s2 = make(IDN_OLD)
    s2.configure_timebase(TimebaseConfig(scale=2e-3, delay=1e-3))
    assert t2.writes()[-3:] == [
        "HORizontal:SCAle 0.002",
        "HORizontal:DELay:MODe ON",
        "HORizontal:DELay:TIMe 0.001",
    ]
    t2.state["HORIZONTAL:POSITION"] = "50"
    assert s2.get_timebase().delay == 1e-3


def test_acquisition_average():
    t, s = make(IDN_NEW)
    t.log.clear()
    s.configure_acquisition(AcquisitionConfig(mode=AcquisitionMode.AVERAGE, averages=64))
    assert t.writes() == ["ACQuire:MODe AVErage", "ACQuire:NUMAVg 64"]
    t.state.update({"ACQUIRE:MODE": "AVERAGE", "HORIZONTAL:RECORDLENGTH": "10000", "HORIZONTAL:MODE:SAMPLERATE": "6.25E+9"})
    a = s.get_acquisition()
    assert a.mode == AcquisitionMode.AVERAGE and a.averages == 64
    assert a.record_length == 10000 and a.sample_rate == 6.25e9


def test_acquisition_sample_rate_legacy_unsupported_and_derived():
    t, s = make(IDN_OLD, **{"ACQuire:MODe?": "SAM", "ACQuire:NUMAVg?": "16",
                               "HORizontal:RECOrdlength?": "10000", "HORizontal:SCAle?": "1.0E-6"})
    with pytest.raises(UnsupportedFeature):
        s.configure_acquisition(AcquisitionConfig(sample_rate=1e9))
    a = s.get_acquisition()
    assert a.mode == AcquisitionMode.SAMPLE
    assert a.sample_rate == pytest.approx(1e9)


def test_run_states():
    t, s = make(IDN_NEW)
    s.single()
    t.state["ACQUIRE:STATE"] = "1"
    assert s.get_run_state() == RunState.SINGLE
    assert not s.is_triggered()
    t.state["ACQUIRE:STATE"] = "0"
    assert s.is_triggered()
    assert s.get_run_state() == RunState.STOP
    s.run()
    t.state["ACQUIRE:STATE"] = "1"
    assert s.get_run_state() == RunState.RUN
    s.force_trigger()
    assert t.writes()[-1] == "TRIGger FORCe"


# ---------------------------------------------------------------- measurements


def test_measure_new_series_temp_slot():
    t, s = make(
        IDN_NEW,
        **{"MEASUrement:LIST?": "MEAS1,MEAS2", "MEASUrement:MEAS3:RESUlts:CURRentacq:MEAN?": "1.0E+3"},
    )
    t.log.clear()
    r = s.measure(MeasurementType.FREQUENCY, 1)
    assert r.value == 1000.0 and r.unit == "Hz"
    assert t.writes() == [
        'MEASUrement:ADDNew "MEAS3"',
        "MEASUrement:MEAS3:TYPe FREQuency",
        "MEASUrement:MEAS3:SOUrce1 CH1",
        'MEASUrement:DELete "MEAS3"',
    ]


def test_measure_no_value_is_none_and_slot_deleted_on_error():
    t, s = make(
        IDN_NEW,
        **{"MEASUrement:LIST?": "NONE", "MEASUrement:MEAS1:RESUlts:CURRentacq:MEAN?": "9.91E+37"},
    )
    assert s.measure(MeasurementType.RISE_TIME, 2).value is None
    assert t.writes()[-1] == 'MEASUrement:DELete "MEAS1"'
    with pytest.raises(ScopeError):
        s.measure(MeasurementType.DELAY, 1)  # needs source2


def test_measure_legacy_immediate():
    t, s = make(IDN_OLD, **{"MEASUrement:IMMed:VALue?": "9.9100E+37"})
    t.log.clear()
    r = s.measure(MeasurementType.PHASE, 1, 2)
    assert r.value is None and r.source2 == 2
    assert t.writes() == [
        "MEASUrement:IMMed:TYPe PHAse",
        "MEASUrement:IMMed:SOUrce1 CH1",
        "MEASUrement:IMMed:SOUrce2 CH2",
    ]


def test_measurement_table_new_series():
    stats = {
        "MEASUrement:LIST?": "MEAS1",
        "MEASUrement:MEAS1:TYPe?": "PK2PK",
        "MEASUrement:MEAS1:SOUrce1?": "CH2",
        "re:MEASUrement:MEAS1:RESUlts:CURRentacq:MEAN\\?": "2.0",
        "MEASUrement:MEAS1:RESUlts:ALLAcqs:MEAN?": "2.01",
        "MEASUrement:MEAS1:RESUlts:ALLAcqs:MINimum?": "1.9",
        "MEASUrement:MEAS1:RESUlts:ALLAcqs:MAXimum?": "2.1",
        "MEASUrement:MEAS1:RESUlts:ALLAcqs:STDDev?": "0.05",
        "MEASUrement:MEAS1:RESUlts:ALLAcqs:POPUlation?": "120",
    }
    t, s = make(IDN_NEW, **stats)
    [r] = s.get_measurements()
    assert r.type == MeasurementType.PK_PK and r.source == 2
    assert (r.value, r.mean, r.minimum, r.maximum, r.std_dev, r.count) == (2.0, 2.01, 1.9, 2.1, 0.05, 120)
    t.answers["MEASUrement:LIST?"] = "MEAS1"
    assert s.add_measurement(MeasurementType.MEAN, 1) == 2
    s.clear_measurements()
    assert t.writes()[-1] == "MEASUrement:DELETEALL"


def test_measurement_table_legacy():
    t, s = make(IDN_OLD, **{"MEASUrement:MEAS1:STATE?": "1", "re:MEASUrement:MEAS[2-8]:STATE\\?": "0"})
    n = s.add_measurement(MeasurementType.RISE_TIME, 3)
    assert n == 2
    assert t.writes()[-3:] == [
        "MEASUrement:MEAS2:TYPe RISe",
        "MEASUrement:MEAS2:SOUrce1 CH3",
        "MEASUrement:MEAS2:STATE ON",
    ]
    s.clear_measurements()
    assert t.writes()[-1] == "MEASUrement:MEAS8:STATE OFF"


# ---------------------------------------------------------------- waveform / screenshot


def test_waveform():
    raw = struct.pack("<4h", 0, 100, -100, 50)
    t, s = make(
        IDN_NEW,
        **{
            "HORizontal:RECOrdlength?": "4",
            "WFMOutpre:XINcr?": "1.0E-9",
            "WFMOutpre:XZEro?": "-2.0E-9",
            "WFMOutpre:YMUlt?": "0.01",
            "WFMOutpre:YOFf?": "0",
            "WFMOutpre:YZEro?": "0.5",
            "CURVe?": raw,
        },
    )
    w = s.get_waveform(1)
    assert w.y == pytest.approx([0.5, 1.5, -0.5, 1.0])
    assert (w.x0, w.dx) == (-2e-9, 1e-9)
    assert "DATa:ENCdg SRIbinary" in t.writes()
    w2 = s.get_waveform(1, max_points=2)
    assert w2.y == pytest.approx([0.5, -0.5]) and w2.dx == 2e-9


def test_screenshot_new_series_raw_read():
    png = _tiny_png()
    t, s = make(IDN_NEW, **{'FILESystem:READFile "C:/scopemcp_tmp.png"': png + b"\n"})
    assert s.screenshot() == png
    assert t.writes()[2] == 'SAVe:IMAGe "C:/scopemcp_tmp.png"'
    assert t.writes()[-1] == 'FILESystem:DELEte "C:/scopemcp_tmp.png"'


def test_screenshot_legacy_hardcopy():
    png = _tiny_png()
    t, s = make(IDN_OLD, **{"HARDCopy STARt": png})
    assert s.screenshot() == png
    assert "SAVe:IMAGe:FILEFormat PNG" in t.writes()


# ---------------------------------------------------------------- setups / errors


def test_setup_get_set_and_slots():
    blob = ':HEADER 1;:VERBOSE 1;:CH1:SCALE 1.0E+0;:CH1:LABEL:NAME "VBUS"'
    t, s = make(IDN_NEW, **{"SET?": blob})
    data = s.get_setup()
    assert data == blob.encode()
    t.log.clear()
    s.set_setup(data)
    assert t.writes() == [blob, "HEADer OFF", "VERBose ON"]
    s.save_setup_slot(3)
    s.recall_setup_slot(3)
    assert "*SAV 3" in t.log and "*RCL 3" in t.log
    with pytest.raises(ScopeError):
        s.save_setup_slot(11)


def test_get_errors():
    t, s = make(IDN_NEW, **{"*ESR?": "32", "ALLEv?": '-113,"Undefined header; Command not found",410,"Query INTERRUPTED"'})
    assert s.get_errors() == ["-113: Undefined header; Command not found", "410: Query INTERRUPTED"]
    t.answers["ALLEv?"] = '0,"No events to report - queue empty"'
    assert s.get_errors() == []


# ---------------------------------------------------------------- factory


def test_factory_autodetects_tektronix():
    t = FakeTransport(IDN_NEW)
    s = connect("fake", transport=t)
    assert isinstance(s, TektronixScope)
    assert s.num_channels == 8 and s.family == NEW
    assert t.log.count("*IDN?") == 1


# ---------------------------------------------------------------- review fixes


def test_pulse_width_new_series_uses_lowlimit_for_both_conditions():
    # 4/5/6 manual: LOWLimit is the single limit for LESSthan/MOREthan; HIGHLimit is
    # only the upper bound of a WIThin/OUTside range.
    t, s = make(IDN_NEW, **{"TRIGger:A:TYPe?": "WIDTH", "TRIGger:A:PULSEWidth:WHEn?": "MORETHAN"})
    t.log.clear()
    s.configure_trigger(TriggerConfig(pulse_width=2e-6))
    assert t.writes() == ["TRIGger:A:PULSEWidth:LOWLimit 2e-06"]


def test_termination_numeric_on_new_series():
    t, s = make(IDN_NEW)
    t.log.clear()
    s.configure_channel(1, ChannelConfig(termination=Termination.FIFTY))
    s.configure_channel(1, ChannelConfig(termination=Termination.MEG))
    assert t.writes() == ["CH1:TERmination 50", "CH1:TERmination 1.0E+6"]


def _legacy_channel_answers(ch=1):
    return {
        f"SELect:CH{ch}?": "1",
        f"CH{ch}:LABel?": '"CLK"',
        f"CH{ch}:COUPling?": "DC",
        f"CH{ch}:BANdwidth?": "2.0E+7",
        f"CH{ch}:SCAle?": "0.5",
        f"CH{ch}:OFFSet?": "0.0",
        f"CH{ch}:POSition?": "0.0",
        f"CH{ch}:INVert?": "0",
    }


def test_legacy_probe_attenuation_uses_probe_gain():
    # MSO/DPO2000/3000/4000 have no CH<x>:PROBEFunc:EXTAtten; querying it would make
    # get_channel time out on a real scope.
    t, s = make(IDN_OLD, **_legacy_channel_answers(), **{"CH1:TERmination?": "1.0E+6", "CH1:PRObe:GAIN?": "0.1"})
    t.log.clear()
    s.configure_channel(1, ChannelConfig(probe_attenuation=10))
    assert t.writes() == ["CH1:PRObe:GAIN 0.1"]
    c = s.get_channel(1)
    assert c.probe_attenuation == pytest.approx(10)
    assert not any("EXTAtten" in cmd for cmd in t.log)


def test_dpo5000_keeps_extatten():
    t, s = make("TEKTRONIX,DPO5054B,C1,FV:1", **{"CH1:PRObe:GAIN?": "1"})
    t.log.clear()
    s.configure_channel(1, ChannelConfig(probe_attenuation=10))
    assert t.writes() == ["CH1:PROBEFunc:EXTAtten 10"]


def test_2000_series_has_no_termination_command():
    t, s = make("TEKTRONIX,MSO2024B,C1,FV:1", **_legacy_channel_answers(), **{"CH1:PRObe:GAIN?": "1"})
    c = s.get_channel(1)
    assert c.termination == Termination.MEG
    assert not any("TERmination" in cmd for cmd in t.log)
    with pytest.raises(UnsupportedFeature):
        s.configure_channel(1, ChannelConfig(termination=Termination.FIFTY))
    t.log.clear()
    s.configure_channel(1, ChannelConfig(termination=Termination.MEG))
    assert t.writes() == []


def test_wait_complete_restores_transport_timeout():
    class T(TekSim):
        timeout = 42.0

        def set_timeout(self, seconds):
            self.timeouts = getattr(self, "timeouts", []) + [seconds]

    t = T(IDN_NEW)
    s = TektronixScope(t)
    s.wait_complete(30.0)
    assert t.timeouts == [30.0, 42.0]


def test_trim_png_ignores_iend_inside_idat():
    from scopemcp.drivers.tektronix import _trim_image
    import zlib

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", b"\0" * 13) + chunk(b"IDAT", b"xxIENDyy") + chunk(b"IEND", b"")
    assert _trim_image(b"junk" + png + b"\n", ImageFormat.PNG) == png



def test_trigger_line_and_aux_sources():
    from scopemcp.models import TriggerSource

    t, s = make(IDN_NEW, **{"TRIGger:A:TYPe?": "EDGE"})
    t.log.clear()
    s.configure_trigger(TriggerConfig(source=TriggerSource.LINE, slope=TriggerSlope.FALLING))
    assert t.writes() == ["TRIGger:A:EDGE:SOUrce LINE", "TRIGger:A:EDGE:SLOpe FALL"]
    t.state.update({"TRIGGER:A:EDGE:SOURCE": "LINE", "TRIGGER:A:EDGE:SLOPE": "FALL",
                    "TRIGGER:A:EDGE:COUPLING": "DC", "TRIGGER:A:MODE": "AUTO",
                    "ACQUIRE:STOPAFTER": "RUNSTOP", "TRIGGER:A:HOLDOFF:TIME": "0"})
    tr = s.get_trigger()
    assert tr.source == TriggerSource.LINE and tr.level is None
    s.configure_trigger(TriggerConfig(source="ext"))
    assert t.writes()[-1] == "TRIGger:A:EDGE:SOUrce AUXiliary"
    t.state["TRIGGER:A:EDGE:SOURCE"] = "AUX"
    assert s.get_trigger().source == TriggerSource.EXT
    with pytest.raises(UnsupportedFeature):
        s.configure_trigger(TriggerConfig(source="line", level=1.0))
    with pytest.raises(UnsupportedFeature):
        s.configure_trigger(TriggerConfig(source="ext10"))
    with pytest.raises(UnsupportedFeature):
        s.configure_trigger(TriggerConfig(source="line", type=TriggerType.PULSE_WIDTH))
