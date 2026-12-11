"""Tests for the macOS menu bar glyph (#236): a template image whose shape names the state.

Pure Python: these run on every system.

uv run pytest packages/launcher/tests/test_glyph.py -q
"""

from __future__ import annotations

import pytest

from polder_launcher import glyph, pngscale
from polder_launcher.tray import TrayState

SIZES = glyph.PIXEL_SIZES


def _inside(state: TrayState, x: float, y: float) -> bool:
    """Whether the point (``x``, ``y``), in points, is part of the glyph of ``state``."""
    return glyph.shape(state)(x, y) < 0


@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize("state", list(TrayState))
def test_each_state_is_a_black_template_image_of_the_requested_size(
    state: TrayState, size: int
) -> None:
    rgba = glyph.rgba(state, size)

    assert len(rgba) == size * size * 4
    assert not any(rgba[i] for i in range(len(rgba)) if i % 4 != 3), "a template image is black"
    alphas = set(rgba[3::4])
    assert 0 in alphas, "a transparent background"
    assert max(alphas) > 0


@pytest.mark.parametrize("size", SIZES)
def test_running_stopped_starting_and_problem_differ_in_shape(size: int) -> None:
    images = {state: glyph.alpha(state, size) for state in TrayState}

    shapes = {state: bytes(1 if a else 0 for a in image) for state, image in images.items()}
    assert shapes[TrayState.STARTING] == shapes[TrayState.STOPPING]  # both on the way
    assert len({shapes[s] for s in (TrayState.RUNNING, TrayState.STARTING, TrayState.PROBLEM)}) == 3
    # Stopped is the running glyph, faded: the same shape, never fully opaque.
    assert shapes[TrayState.STOPPED] == shapes[TrayState.RUNNING]
    assert max(images[TrayState.STOPPED]) <= round(255 * glyph.STOPPED_ALPHA)
    assert max(images[TrayState.RUNNING]) == 255


def test_the_ring_is_hollow_and_the_problem_badge_is_filled_with_an_exclamation_mark() -> None:
    cx, cy, r = glyph._BADGE
    starting, problem = TrayState.STARTING, TrayState.PROBLEM

    # The ring: solid on its line, open at its center.
    assert _inside(starting, cx - r + glyph._RING_WIDTH / 2, cy)
    assert not _inside(starting, cx, cy)
    # The problem badge: filled beside the mark, open on the mark's bar and on its dot.
    assert _inside(problem, cx - 1.5, cy)
    assert _inside(problem, cx, cy + 0.6)  # between the bar and the dot
    assert not _inside(problem, cx, cy - 1.0)
    assert not _inside(problem, cx, cy + 1.5)


def test_the_badge_sits_in_a_notch_below_a_strip_of_land() -> None:
    cx, cy, _r = glyph._BADGE
    left, top = glyph._NOTCH
    assert _inside(TrayState.RUNNING, left + 0.3, top + 0.5), "without a badge: land, no notch"
    for state in (TrayState.STARTING, TrayState.PROBLEM):
        assert not _inside(state, left + 0.3, top + 0.5), "a gap left of the badge"
        assert not _inside(state, cx, top + 0.5), "a gap above the badge"
        assert _inside(state, 16.5, glyph._LAND[1] + 0.5), "the horizon runs on above it"
        assert _inside(state, left - 0.5, cy), "land left of the notch"


def test_the_glyph_shows_the_sun_and_ditches_cut_into_the_land() -> None:
    running = TrayState.RUNNING
    sun_x, sun_y, _r = glyph._SUN

    assert _inside(running, sun_x, sun_y)
    assert not _inside(running, 9.0, 8.0)  # sky between the sun and the land
    assert _inside(running, 9.0, 14.0)  # the field between the ditches
    vx, vy = glyph._VANISHING
    bottom = glyph._LAND[3]
    for at in glyph._DITCHES_AT_BOTTOM:
        y = 14.0
        x = vx + (at - vx) * (y - vy) / (bottom - vy)
        assert not _inside(running, x, y), "open where the ditch runs"
        assert _inside(running, x - 1.5, y)
        assert _inside(running, x + 1.5, y)


@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize("state", list(TrayState))
def test_every_pixel_well_inside_or_outside_the_shape_is_opaque_or_clear(
    state: TrayState, size: int
) -> None:
    distance = glyph.shape(state)
    alpha = glyph.alpha(state, size)
    full = round(255 * (glyph.STOPPED_ALPHA if state is TrayState.STOPPED else 1.0))
    scale = size / glyph.POINT_SIZE
    for row in range(size):
        for column in range(size):
            d = distance((column + 0.5) / scale, (row + 0.5) / scale) * scale
            if d <= -0.5:
                assert alpha[row * size + column] == full
            elif d >= 0.5:
                assert alpha[row * size + column] == 0


@pytest.mark.parametrize("state", list(TrayState))
def test_the_png_holds_exactly_the_glyph(state: TrayState) -> None:
    image = pngscale.decode(glyph.png(state, 36))

    assert image is not None
    assert (image.width, image.height) == (36, 36)
    assert image.rgba == glyph.rgba(state, 36)


def test_a_size_must_be_positive() -> None:
    with pytest.raises(ValueError, match="positive"):
        glyph.alpha(TrayState.RUNNING, 0)
