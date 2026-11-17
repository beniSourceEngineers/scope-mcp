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
