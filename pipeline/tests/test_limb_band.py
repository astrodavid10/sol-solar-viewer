"""The limb guard is a band around each channel's own measured limb offset.

Measured 2026-10-04 at the fixed fit resolution (12 frames per channel): 0193
sits at +3.49% (8 of 12 frames over a zero-centred 3%), 0304 at +2.22%, 0171
at -0.87%. The band moved, its width did not (footgun 40).

0193 wanders. By 2026-12-23 it had dropped to about +0.6% and every frame fell
below an October-centred band, so its centre is set from the whole season.
"""

import pytest

from ..config import TEX_CHANNELS, TEX_LIMB_RADIUS_TOL
from ..texture.export import channel_for, limb_in_band

MEASURED = {
    # One fit per run, every 11th `data` run from 2026-10-22 to 2026-12-23.
    "0193": [0.74, 0.27, 1.79, 2.33, 2.20, 2.63, 2.23, 2.24, 2.05, 1.77,
             1.66, 1.39, 2.80, 2.92, 2.90, 1.26, 1.86, 1.19, 0.15],
    "0171": [-0.18, -0.75, -0.40, -0.58, -1.60, -0.64, -0.75, -1.23, -0.93, -1.14, -1.14, -1.11],
    "0304": [2.20, 2.25, 2.05, 2.03, 2.25, 2.27, 2.32, 2.08, 2.31, 2.15, 2.45, 2.23],
}


# The two extremes 0193 has been seen at, each 12 frames over two days.
EXTREMES_0193 = {
    "2026-10-04": [3.44, 2.88, 2.99, 4.16, 3.37, 4.64, 2.92, 3.84, 3.65, 2.97, 3.92, 3.06],
    "2026-12-23 min, mean, max": [-0.43, 0.63, 1.22],
}


@pytest.mark.parametrize("when", sorted(EXTREMES_0193))
def test_0193_passes_at_both_ends_of_its_range(when):
    ch = channel_for("0193")
    assert all(limb_in_band(x / 100.0, ch) for x in EXTREMES_0193[when])


def test_the_tolerance_was_not_widened():
    assert TEX_LIMB_RADIUS_TOL == 0.03


@pytest.mark.parametrize("code", sorted(MEASURED))
def test_every_measured_frame_passes(code):
    ch = channel_for(code)
    assert all(limb_in_band(x / 100.0, ch) for x in MEASURED[code])


@pytest.mark.parametrize("code", sorted(MEASURED))
@pytest.mark.parametrize("shift", [+0.035, -0.035])
def test_a_recrop_of_every_channel_is_still_caught(code, shift):
    ch = channel_for(code)
    mean = sum(MEASURED[code]) / len(MEASURED[code]) / 100.0
    assert not limb_in_band(mean + shift, ch)


def test_every_channel_declares_its_offset():
    assert all("limb_excess" in ch for ch in TEX_CHANNELS)
