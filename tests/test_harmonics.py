import math

import pytest

np = pytest.importorskip("numpy")

from scopemcp.harmonics import analyze_harmonics
from scopemcp.models import Waveform


def _wf(f1=1234.5, fs=1e6, n=100_000, amps={1: 1.0, 3: 0.1, 5: 0.05}, dc=0.3, noise=0.0):
    t = np.arange(n) / fs
    y = dc + sum(a * np.sin(2 * math.pi * k * f1 * t + 0.3 * k) for k, a in amps.items())
    if noise:
        y = y + np.random.default_rng(1).normal(0, noise, n)
    return Waveform(channel=2, x0=0.0, dx=1 / fs, y=y.tolist())


def test_amplitudes_and_thd():
    r = analyze_harmonics(_wf(), n_harmonics=7)
    assert r.fundamental_hz == pytest.approx(1234.5, rel=1e-4)
    h = {x.order: x for x in r.harmonics}
    assert h[1].amplitude == pytest.approx(1.0, rel=2e-3)
    assert h[1].rms == pytest.approx(1 / math.sqrt(2), rel=2e-3)
    assert h[3].percent_of_fundamental == pytest.approx(10.0, rel=5e-3)
    assert h[5].percent_of_fundamental == pytest.approx(5.0, rel=5e-3)
    assert h[2].percent_of_fundamental < 0.05
    assert r.thd_percent == pytest.approx(math.sqrt(10**2 + 5**2), rel=5e-3)
    assert r.dc == pytest.approx(0.3, abs=5e-3)  # mean over a non-integer number of periods
    assert len(r.harmonics) == 7 and r.channel == 2


def test_given_fundamental_and_nyquist_limit():
    r = analyze_harmonics(_wf(f1=50.0, fs=2000, n=4000, amps={1: 2.0, 2: 0.2}), n_harmonics=50,
                          fundamental_hz=50.0)
    assert r.harmonics[1].amplitude == pytest.approx(0.2, rel=5e-3)
    assert max(x.frequency_hz for x in r.harmonics) < 1000  # nothing above Nyquist
    assert r.periods_in_record == pytest.approx(100, rel=1e-3)


def test_square_wave_odd_harmonics():
    fs, n, f1 = 1e6, 200_000, 1000.0
    t = np.arange(n) / fs
    y = np.sign(np.sin(2 * math.pi * f1 * t + 0.1))
    r = analyze_harmonics(Waveform(channel=1, x0=0, dx=1 / fs, y=y.tolist()), n_harmonics=9)
    h = {x.order: x for x in r.harmonics}
    assert h[1].amplitude == pytest.approx(4 / math.pi, rel=1e-2)
    assert h[3].percent_of_fundamental == pytest.approx(100 / 3, rel=2e-2)
    assert h[2].percent_of_fundamental < 1.0
    assert len(r.spectrum_freq_hz) == len(r.spectrum_amplitude) > 10


def test_noise_does_not_move_fundamental():
    r = analyze_harmonics(_wf(noise=0.05), n_harmonics=5)
    assert r.fundamental_hz == pytest.approx(1234.5, rel=1e-3)


def test_too_few_periods_is_refused():
    # like a 50 Hz signal at 5 ms/div: 2.5 periods in the record
    with pytest.raises(ValueError, match="only 2.5 periods"):
        analyze_harmonics(_wf(f1=50.0, fs=2e6, n=100_000, amps={1: 0.08, 3: 0.02}),
                          fundamental_hz=50.0)
