"""The macOS menu bar glyph of Polder, drawn with the standard library (#236).

A menu bar icon on macOS is a *template image*: black with an alpha channel, which macOS tints
for a light, a dark, or a highlighted menu bar. The glyph takes the idea of the brand mark
(``docs/brand/polder-mark.svg``): flat land under a low sun, with ditches that run to the
horizon. The uploaded logo is not used here: a colored logo does not read as a template.

The states differ by shape, never by color alone (the menu's first line names the state too):

- running: the plain glyph;
- starting and stopping: a small hollow ring in the lower right corner;
- problem: a filled disc with an exclamation mark cut out of it, in the same corner;
- stopped: the plain glyph, faded.

Shapes are signed distance functions in points (an 18 x 18 point square, y down); a pixel's
alpha is how much of it lies inside, so the edges are smooth at 18 pixels (1x) and 36 (Retina).
"""

from __future__ import annotations

import math
from collections.abc import Callable

from polder_launcher import pngscale
from polder_launcher.tray import TrayState

#: The glyph's side in points: the height of a menu bar icon.
POINT_SIZE = 18
#: The pixel sides drawn: 1x and 2x (Retina).
PIXEL_SIZES = (18, 36)
#: How much of the glyph's alpha a stopped Polder keeps.
STOPPED_ALPHA = 0.4

Shape = Callable[[float, float], float]  # signed distance in points; negative inside

# The scene, in points. Edges that run straight lie on whole points, so they stay sharp at 1x.
_SUN = (13.5, 5.0, 2.5)  # center x, center y, radius
_LAND = (1.0, 10.0, 17.0, 17.0)  # left, top (the horizon), right, bottom
_LAND_CORNER = 1.5  # the bottom corners are round; the horizon runs straight
_VANISHING = (9.0, 4.0)  # where the ditches would meet, behind the horizon
_DITCHES_AT_BOTTOM = (2.2, 15.8)  # where each ditch leaves the land at the bottom
_DITCH_HALF_WIDTH = 0.55
# The badge in the lower right corner sits in a square notch of the land. The notch starts one
# point below the horizon, so a whole strip of land stays above the badge, and its edges cross
# the right ditch steeply, so no hairline of land is left between the two.
# The badge's center lies on a pixel's center at 1x, so the exclamation mark is one sharp column.
_BADGE = (14.5, 15.0, 3.0)  # center x, center y, radius
_NOTCH = (10.0, 11.0)  # the notch's left and top edge; square, on whole points
_RING_WIDTH = 1.1


def _circle(cx: float, cy: float, r: float) -> Shape:
    return lambda x, y: math.hypot(x - cx, y - cy) - r


def _box(left: float, top: float, right: float, bottom: float, r: float = 0.0) -> Shape:
    """A rectangle with corners of radius ``r``."""
    cx, cy = (left + right) / 2, (top + bottom) / 2
    hx, hy = (right - left) / 2 - r, (bottom - top) / 2 - r

    def distance(x: float, y: float) -> float:
        qx, qy = abs(x - cx) - hx, abs(y - cy) - hy
        outside = math.hypot(max(qx, 0.0), max(qy, 0.0))
        return outside + min(max(qx, qy), 0.0) - r

    return distance


def _land() -> Shape:
    """The land below the horizon: square at the top, round at the bottom corners."""
    left, top, right, bottom = _LAND
    rounded = _box(left, top - 2 * _LAND_CORNER, right, bottom, _LAND_CORNER)
    return lambda x, y: max(rounded(x, y), top - y)


def _capsule(ax: float, ay: float, bx: float, by: float, half_width: float) -> Shape:
    dx, dy = bx - ax, by - ay
    length2 = dx * dx + dy * dy

    def distance(x: float, y: float) -> float:
        t = max(0.0, min(1.0, ((x - ax) * dx + (y - ay) * dy) / length2))
        return math.hypot(x - ax - t * dx, y - ay - t * dy) - half_width

    return distance


def _union(*shapes: Shape) -> Shape:
    return lambda x, y: min(s(x, y) for s in shapes)


def _minus(shape: Shape, *cuts: Shape) -> Shape:
    return lambda x, y: max(shape(x, y), *(-c(x, y) for c in cuts))


def _ditches() -> Shape:
    vx, vy = _VANISHING
    bottom = _LAND[3] + 2.0  # past the land's edge, so each ditch cuts it cleanly
    lines = []
    for at in _DITCHES_AT_BOTTOM:
        # Extend the line from the vanishing point to below the land, along its own direction.
        t = (bottom - vy) / (_LAND[3] - vy)
        lines.append(_capsule(vx, vy, vx + (at - vx) * t, bottom, _DITCH_HALF_WIDTH))
    return _union(*lines)


def _badge(state: TrayState) -> tuple[Shape | None, Shape | None]:
    """The badge of ``state`` and the space cleared around it (both None without a badge)."""
    cx, cy, r = _BADGE
    left, top = _NOTCH
    clear = _box(left, top, POINT_SIZE + 2 * r, POINT_SIZE + 2 * r)
    if state in (TrayState.STARTING, TrayState.STOPPING):
        return _minus(_circle(cx, cy, r), _circle(cx, cy, r - _RING_WIDTH)), clear
    if state is TrayState.PROBLEM:
        bar = _capsule(cx, cy - 1.6, cx, cy - 0.4, 0.5)
        dot = _circle(cx, cy + 1.5, 0.55)
        return _minus(_circle(cx, cy, r), bar, dot), clear
    return None, None


def shape(state: TrayState) -> Shape:
    """The glyph of ``state`` as one signed distance function (in points)."""
    land = _minus(_land(), _ditches())
    scene = _union(_circle(*_SUN), land)
    badge, clear = _badge(state)
    if badge is None or clear is None:
        return scene
    return _union(_minus(scene, clear), badge)


def alpha(state: TrayState, size: int) -> bytes:
    """The glyph of ``state`` as ``size`` x ``size`` alpha values, row by row, top to bottom."""
    if size <= 0:
        raise ValueError("size must be positive")
    distance = shape(state)
    scale = size / POINT_SIZE  # pixels per point
    fade = STOPPED_ALPHA if state is TrayState.STOPPED else 1.0
    out = bytearray(size * size)
    for row in range(size):
        y = (row + 0.5) / scale
        for column in range(size):
            d = distance((column + 0.5) / scale, y) * scale  # in pixels
            coverage = min(1.0, max(0.0, 0.5 - d))
            out[row * size + column] = round(255 * coverage * fade)
    return bytes(out)


def rgba(state: TrayState, size: int) -> bytes:
    """The template image of ``state``: black pixels whose alpha is the glyph."""
    return b"".join(bytes((0, 0, 0, a)) for a in alpha(state, size))


def png(state: TrayState, size: int) -> bytes:
    """The template image of ``state`` as an RGBA PNG file of ``size`` x ``size`` pixels."""
    return pngscale.encode(pngscale.Image(size, size, rgba(state, size)))
