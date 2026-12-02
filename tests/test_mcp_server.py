import asyncio

import pytest

pytest.importorskip("mcp")
from scopemcp import mcp_server  # noqa: E402


def call(tool, **args):
    return asyncio.run(mcp_server.mcp.call_tool(tool, args))


def text(result):
    # call_tool returns content blocks (and maybe structured output) depending on SDK version
    blocks = result[0] if isinstance(result, tuple) else getattr(result, "content", result)
    return " ".join(getattr(b, "text", "") for b in blocks)


@pytest.fixture(autouse=True)
def _clean():
    mcp_server._scopes.clear()
    yield
    mcp_server._scopes.clear()


def test_full_flow_on_simulator(tmp_path):
    assert "SIM4000" in text(call("connect_scope", resource="sim://"))
    assert "VBUS" in text(call("rename_channel", channel=2, label="VBUS"))
    out = text(call("configure_trigger", config={"source": 2, "level": 1.5, "slope": "falling"}))
    assert '"level":1.5' in out.replace(" ", "")
    out = text(call("measure", type="frequency", source=2))
    assert "2000" in out
    call("save_setup", path=str(tmp_path / "s.json"))
    call("reset_scope")
    call("restore_setup", path=str(tmp_path / "s.json"))
    assert "VBUS" in text(call("get_channel", channel=2))
    call("screenshot", save_path=str(tmp_path / "shot.png"))
    assert (tmp_path / "shot.png").read_bytes().startswith(b"\x89PNG")
    out = text(call("get_waveform", channel=1, max_points=10, save_csv=str(tmp_path / "w.csv")))
    assert '"points_total":10000' in out.replace(" ", "")
    assert (tmp_path / "w.csv").read_text().startswith("time_s,volts")
    out = text(call("acquisition_control", action="single", wait_timeout=1))
    assert "true" in out


def test_unknown_scope_name_errors():
    with pytest.raises(Exception, match="no scope named"):
        call("scope_info", name="nope")


def test_get_waveform_never_returns_more_than_max_points():
    import json

    call("connect_scope", resource="sim://")
    call("configure_acquisition", config={"record_length": 1999})
    out = call("get_waveform", channel=1, max_points=1000)
    data = json.loads(text(out))
    assert data["points_total"] == 1999
    assert len(data["y"]) <= 1000


def test_math_tools_on_simulator(tmp_path):
    import json

    call("connect_scope", resource="sim://")
    out = json.loads(text(call("configure_math", slot=1, config={
        "enabled": True, "operation": "subtract", "source1": "C2", "source2": "C1"})))
    assert out["operation"] == "subtract" and out["equation"] == "(C2-C1)"
    assert json.loads(text(call("get_math", slot=1)))["source2"] == "C1"
    data = json.loads(text(call("get_math_waveform", slot=1, max_points=100,
                                save_csv=str(tmp_path / "f1.csv"))))
    assert data["source"] == "F1" and len(data["y"]) <= 100 and data["points_total"] == 10000
    assert (tmp_path / "f1.csv").read_text().startswith("time_s,volts")
    with pytest.raises(Exception, match="needs|fft|FFT"):
        call("configure_math", slot=2, config={"operation": "fft"})



def test_configure_trigger_line_via_mcp():
    import json

    call("connect_scope", resource="sim://")
    out = json.loads(text(call("configure_trigger", config={"source": "line", "slope": "rising"})))
    assert out["source"] == "line"
    out = json.loads(text(call("configure_trigger", config={"source": 3})))
    assert out["source"] == 3
