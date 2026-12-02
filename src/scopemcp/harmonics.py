"""Harmonic analysis of a captured waveform (FFT on the PC, works with every driver).

    from scopemcp.harmonics import analyze_harmonics
    res = analyze_harmonics(scope.get_waveform(1), n_harmonics=20)
    print(res.fundamental_hz, res.thd_percent)
    for h in res.harmonics: print(h.order, h.frequency_hz, h.rms, h.percent_of_fundamental)

Needs numpy (``uv sync --extra gui`` or ``uv run --extra gui ...``).

Method: remove DC, apply a flat-top window for the amplitudes (amplitude error < 0.01 dB no matter where the
tone falls between FFT bins), find the fundamental as the largest peak (or use the one
given), refine it by parabolic interpolation on a Hann spectrum, then take the largest bin within +-3 bins of
each k * f1. Use at least ~10 periods of the fundamental in the record for clean results.
"""

from __future__ import annotations

import math
from typing import Optional, Sequence

from pydantic import BaseModel, Field

from .models import Waveform

#: Fewer periods of the fundamental in the record than this -> ValueError
MIN_PERIODS = 8


class Harmonic(BaseModel):
    order: int = Field(description="1 = fundamental")
    frequency_hz: float
    amplitude: float = Field(description="Peak amplitude in the waveform's unit (V)")
    rms: float = Field(description="RMS value = amplitude / sqrt(2)")
    percent_of_fundamental: float
    dbc: Optional[float] = Field(None, description="dB relative to the fundamental")


class HarmonicsResult(BaseModel):
    channel: int
    source: Optional[str] = Field(None, description="Trace name, e.g. 'C1' or 'F2'")
    fundamental_hz: float
    dc: float = Field(description="Mean value of the record")
    total_rms: float = Field(description="True RMS of the record incl. DC")
    thd_percent: float = Field(description="sqrt(sum H2..Hn^2) / H1 * 100 (THD-F)")
    harmonics: list[Harmonic]
    sample_rate_hz: float
    record_length: int
    resolution_hz: float = Field(description="FFT bin spacing")
    periods_in_record: float
    spectrum_freq_hz: list[float] = Field(default_factory=list, description="For plotting")
    spectrum_amplitude: list[float] = Field(default_factory=list, description="Peak V per bin")


def _flattop(n: int):
    import numpy as np

    # SRS / HFT "flattop" coefficients (as in scipy.signal.windows.flattop)
    a = (0.21557895, 0.41663158, 0.277263158, 0.083578947, 0.006947368)
    k = np.arange(n) * (2 * math.pi / (n - 1))
    return a[0] - a[1] * np.cos(k) + a[2] * np.cos(2 * k) - a[3] * np.cos(3 * k) + a[4] * np.cos(4 * k)


def analyze_harmonics(
    wf: Waveform,
    n_harmonics: int = 20,
    fundamental_hz: Optional[float] = None,
    min_frequency_hz: float = 0.0,
    spectrum_points: int = 4000,
) -> HarmonicsResult:
    """Amplitudes of the fundamental and its harmonics, plus THD.

    ``fundamental_hz``: known fundamental (e.g. 50.0 for mains); None = largest peak above
    ``min_frequency_hz``. Harmonics above Nyquist are left out.
    """
    try:
        import numpy as np
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("harmonic analysis needs numpy: uv run --extra gui ...") from exc

    y = np.asarray(wf.y, dtype=float)
    n = y.size
    if n < 16:
        raise ValueError("waveform too short for an FFT")
    fs = 1.0 / wf.dx
    dc = float(y.mean())
    total_rms = float(math.sqrt(np.mean(y * y)))
    w = _flattop(n)
    spec = np.abs(np.fft.rfft((y - dc) * w)) * 2.0 / w.sum()  # peak amplitude per bin
    # Hann spectrum only for the frequency estimate: its narrow, Gaussian-like main lobe
    # makes parabolic interpolation accurate to a few % of a bin (the flat-top is too flat)
    hann = np.abs(np.fft.rfft((y - dc) * np.hanning(n)))
    df = fs / n

    def peak_near(f: float, half_width: int = 3) -> tuple[float, float]:
        """(amplitude, refined frequency) of the largest bin near f."""
        c = int(round(f / df))
        lo, hi = max(c - half_width, 1), min(c + half_width + 1, spec.size)
        if lo >= hi:
            return 0.0, f
        i = lo + int(np.argmax(spec[lo:hi]))
        delta = 0.0
        j = lo + int(np.argmax(hann[lo:hi]))
        if 1 <= j < hann.size - 1:  # parabolic interpolation on the log Hann spectrum
            a, b, c2 = (math.log(max(v, 1e-300)) for v in hann[j - 1 : j + 2])
            den = a - 2 * b + c2
            if den != 0:
                delta = max(-0.5, min(0.5, 0.5 * (a - c2) / den))
        # flat-top: the max bin already holds the amplitude (scalloping < 0.01 dB)
        return float(spec[i]), ((j + delta) * df if 1 <= j < hann.size - 1 else i * df)

    if fundamental_hz is None:
        start = max(1, int(math.ceil(min_frequency_hz / df)), 3)  # skip DC leakage of the window
        if start >= spec.size:
            raise ValueError("min_frequency_hz is above Nyquist")
        i1 = start + int(np.argmax(spec[start:]))
        _, f1 = peak_near(i1 * df, 1)
    else:
        _, f1 = peak_near(fundamental_hz)
    if f1 <= 0:
        raise ValueError("no fundamental found")
    periods = f1 * n / fs
    if periods < MIN_PERIODS:
        # the flat-top main lobe is ~10 bins wide: with fewer periods neighbouring
        # harmonics share bins and the amplitudes / THD are meaningless
        raise ValueError(
            f"the record holds only {periods:.1f} periods of {f1:.4g} Hz; need at least "
            f"{MIN_PERIODS} (better 20+): set time/div to >= {2 / f1:.3g} s/div "
            f"for 20 periods on 10 divisions"
        )
    hw = max(1, min(3, int(f1 / df / 2) - 1))  # search window never reaches the next harmonic

    harmonics: list[Harmonic] = []
    a1 = None
    for k in range(1, n_harmonics + 1):
        fk = k * f1
        if fk >= fs / 2:
            break
        amp, f_ref = peak_near(fk, hw)
        if k == 1:
            a1 = amp or 1e-300
            f1 = f_ref
        pct = amp / a1 * 100.0
        harmonics.append(Harmonic(
            order=k, frequency_hz=f_ref if k == 1 else k * f1, amplitude=amp,
            rms=amp / math.sqrt(2), percent_of_fundamental=pct,
            dbc=20 * math.log10(amp / a1) if amp > 0 else None,
        ))
    thd = math.sqrt(sum(h.amplitude ** 2 for h in harmonics[1:])) / a1 * 100.0 if a1 else 0.0

    # decimated spectrum for plotting (max-hold per bucket keeps the peaks visible)
    f_max = min(fs / 2, (n_harmonics + 1.5) * f1)
    m = min(int(f_max / df) + 1, spec.size)
    step = max(1, m // spectrum_points)
    s = spec[: (m // step) * step].reshape(-1, step)
    idx = s.argmax(axis=1) + np.arange(s.shape[0]) * step
    return HarmonicsResult(
        channel=wf.channel, source=wf.source, fundamental_hz=f1, dc=dc, total_rms=total_rms, thd_percent=thd,
        harmonics=harmonics, sample_rate_hz=fs, record_length=n, resolution_hz=df,
        periods_in_record=f1 * n / fs,
        spectrum_freq_hz=(idx * df).tolist(), spectrum_amplitude=s.max(axis=1).tolist(),
    )
