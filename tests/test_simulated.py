import pytest
from scopemcp import connect, ScopeError
from scopemcp.models import *


def test_sim_roundtrip(tmp_path):
    s = connect("sim://")
    s.set_channel_label(2, "VBUS")
    s.configure_channel(2, ChannelConfig(scale=0.5, enabled=True))
    assert s.get_channel(2).label == "VBUS"
    assert s.get_channel(2).scale == 0.5
    s.configure_trigger(TriggerConfig(source=2, level=1.2, slope=TriggerSlope.FALLING))
    t = s.get_trigger()
    assert (t.source, t.level, t.slope) == (2, 1.2, TriggerSlope.FALLING)
    assert s.measure(MeasurementType.FREQUENCY, 3).value == 3000
    p = s.save_setup_file(tmp_path / "a.json")
    s.reset()
    assert s.get_channel(2).label == "C2"
    s.load_setup_file(p)
    assert s.get_channel(2).label == "VBUS"
    png = s.save_screenshot(tmp_path / "x.png")
    assert png.read_bytes().startswith(b"\x89PNG")
    assert s.single_and_wait(1)
    with pytest.raises(ScopeError):
        s.get_channel(5)


def test_sim_math():
    from scopemcp import UnsupportedFeature

    s = connect("sim://")
    assert s.math_slots == 4
    with pytest.raises(ScopeError, match="no waveform"):
        s.get_math_waveform(1)  # off
    s.configure_math(1, MathConfig(enabled=True, operation=MathOperation.ADD,
                                   source1="C1", source2="C2"))
    c1, c2 = s.get_waveform(1, 500).y, s.get_waveform(2, 500).y
    f1 = s.get_math_waveform(1, 500)
    assert f1.source == "F1" and f1.y == pytest.approx([a + b for a, b in zip(c1, c2)])
    assert s.get_math(1).equation == "(C1+C2)"
    s.configure_math(2, MathConfig(enabled=True, operation=MathOperation.SUBTRACT,
                                   source1="F1", source2="C2"))  # F2 = F1 - C2 = C1
    assert s.get_math_waveform(2, 500).y == pytest.approx(c1)
    s.configure_math(3, MathConfig(enabled=True, operation=MathOperation.RESCALE, source1="C1",
                                   rescale_gain=2.0, rescale_offset=1.0))
    assert s.get_math_waveform(3, 500).y == pytest.approx([2 * v + 1 for v in c1])
    s.configure_math(3, MathConfig(operation=MathOperation.ABS))
    assert min(s.get_math_waveform(3, 500).y) >= 0
    assert s.get_trace_waveform("F3", 10).source == "F3"
    with pytest.raises(UnsupportedFeature):
        s.configure_math(1, MathConfig(operation=MathOperation.FFT))
    with pytest.raises(ScopeError):
        s.configure_math(1, MathConfig(source1="F1"))  # itself
    with pytest.raises(ScopeError):
        s.get_math(5)


def test_math_unsupported_on_drivers_without_it():
    from scopemcp import UnsupportedFeature
    from scopemcp.drivers.rigol import RigolScope

    assert RigolScope.math_slots == 0
    s = connect("sim://")
    s.math_slots = 0
    with pytest.raises(UnsupportedFeature):
        s.get_math(1)



def test_trigger_source_model_accepts_int_and_names():
    from pydantic import ValidationError

    assert TriggerConfig(source=2).source == 2
    assert TriggerConfig(source="line").source == TriggerSource.LINE
    assert TriggerConfig(source=TriggerSource.EXT).source == TriggerSource.EXT
    assert TriggerConfig.model_validate({"source": "ext10"}).source == TriggerSource.EXT10
    for bad in ("foo", 0, -1):
        with pytest.raises(ValidationError):
            TriggerConfig(source=bad)


def test_sim_line_trigger():
    s = connect("sim://")
    s.configure_trigger(TriggerConfig(source="line"))
    assert s.get_trigger().source == TriggerSource.LINE
