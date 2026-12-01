"""Crop geometry and the maximum-area 4:3 integer crop recommendation.

Rules implemented (the "current rules"):

* The crop is an integer-pixel rectangle with an exact 4:3 ratio (w = 4t,
  h = 3t for some positive integer t).
* Every keep box (the exhibit that must be fully in frame) must be fully
  contained in the crop. Touching the crop edge is allowed.
* The crop must not overlap the interior of any forbidden box (the name and
  contact-information areas). Touching a forbidden box edge is allowed.
* The crop must stay inside the photo canvas; touching the canvas edge is
  allowed.
* Among all feasible crops the one with the largest area (largest t) is
  recommended. Ties are broken deterministically by choosing the position
  closest to the canvas centre.
"""

from __future__ import annotations

from typing import Any, Iterable, Sequence


def _x1(b: Any) -> int:
    return b["x"] + b["w"]


def _y1(b: Any) -> int:
    return b["y"] + b["h"]


def validate_boxes_against_canvas(
    boxes: Sequence[dict[str, int]], width: int, height: int
) -> str | None:
    """Return an error message if any box leaves the canvas, else None."""
    for b in boxes:
        if b["x"] < 0 or b["y"] < 0 or b["w"] <= 0 or b["h"] <= 0:
            return "box must have positive size and non-negative origin"
        if _x1(b) > width or _y1(b) > height:
            return f"box {b} extends outside the {width}x{height} canvas"
    return None


def interior_overlap(a: dict[str, int], b: dict[str, int]) -> bool:
    """True when two rectangles share interior pixels. Edge touching is free."""
    return (
        a["x"] < _x1(b)
        and _x1(a) > b["x"]
        and a["y"] < _y1(b)
        and _y1(a) > b["y"]
    )


def contains(outer: dict[str, int], inner: dict[str, int]) -> bool:
    """True when ``inner`` is fully inside ``outer`` (edge touching allowed)."""
    return (
        outer["x"] <= inner["x"]
        and outer["y"] <= inner["y"]
        and _x1(outer) >= _x1(inner)
        and _y1(outer) >= _y1(inner)
    )


def crop_compliance(
    width: int,
    height: int,
    crop: dict[str, int],
    keeps: Iterable[dict[str, int]],
    forbiddens: Iterable[dict[str, int]],
) -> tuple[bool, str | None]:
    """Re-check a crop against the current rules.

    Returns ``(True, None)`` when compliant, otherwise ``(False, reason)``.
    """
    if crop["w"] <= 0 or crop["h"] <= 0:
        return False, "crop must have positive size"
    if crop["w"] * 3 != crop["h"] * 4:
        return False, "crop ratio is not 4:3"
    if (
        crop["x"] < 0
        or crop["y"] < 0
        or _x1(crop) > width
        or _y1(crop) > height
    ):
        return False, "crop extends outside the canvas"
    keeps = list(keeps)
    if not keeps:
        return False, "record has no keep boxes"
    for k in keeps:
        if not contains(crop, k):
            return False, "crop does not contain every keep box"
    for f in forbiddens:
        if interior_overlap(crop, f):
            return False, "crop overlaps a forbidden box"
    return True, None


def _subtract_intervals(
    lo: int, hi: int, cuts: list[tuple[int, int]]
) -> list[tuple[int, int]]:
    """Subtract closed integer intervals ``cuts`` from ``[lo, hi]``."""
    intervals: list[tuple[int, int]] = [(lo, hi)]
    for cs, ce in sorted(cuts):
        nxt: list[tuple[int, int]] = []
        for a, b in intervals:
            if ce < a or cs > b:
                nxt.append((a, b))
                continue
            if a < cs:
                nxt.append((a, cs - 1))
            if ce < b:
                nxt.append((ce + 1, b))
        intervals = nxt
        if not intervals:
            break
    return intervals


def _closest(value_intervals: list[tuple[int, int]], center: float) -> int:
    best: int | None = None
    for lo, hi in value_intervals:
        v = max(lo, min(hi, int(center)))
        if best is None or abs(v - center) < abs(best - center):
            best = v
    assert best is not None
    return best


def recommend_crop(
    width: int,
    height: int,
    keeps: Sequence[dict[str, int]],
    forbiddens: Sequence[dict[str, int]],
) -> dict[str, int] | None:
    """Return the recommended crop, or ``None`` when no feasible crop exists.

    The search walks every feasible scale ``t`` from the largest possible
    down to the smallest 4x3 crop and returns the first feasible scale, so the
    result has maximum area. At a fixed scale a sweep over the forbidden-box
    y-intervals keeps the active x-constraints constant inside each segment,
    making the check linear in the (at most 20) forbidden boxes.
    """
    if not keeps or width < 4 or height < 3:
        return None

    kx0 = min(b["x"] for b in keeps)
    ky0 = min(b["y"] for b in keeps)
    kx1 = max(_x1(b) for b in keeps)
    ky1 = max(_y1(b) for b in keeps)

    t_max = min(width // 4, height // 3)

    for t in range(t_max, 0, -1):
        w, h = 4 * t, 3 * t

        # x/y positions whose crop still contains every keep box.
        x_lo = max(0, kx1 - w)
        x_hi = min(width - w, kx0)
        y_lo = max(0, ky1 - h)
        y_hi = min(height - h, ky0)
        if x_lo > x_hi or y_lo > y_hi:
            continue

        # For each forbidden box derive the y-positions where it can overlap
        # the crop vertically, and the matching x-positions that would then
        # create an interior overlap horizontally.
        y_cuts: list[tuple[int, int, int, int]] = []
        for f in forbiddens:
            ys = max(y_lo, f["y"] - h + 1)
            ye = min(y_hi, _y1(f) - 1)
            if ys > ye:
                continue
            xs = max(x_lo, f["x"] - w + 1)
            xe = min(x_hi, _x1(f) - 1)
            if xs <= xe:
                y_cuts.append((ys, ye, xs, xe))

        # Sweep segments in which the active constraint set is constant.
        breaks = {y_lo, y_hi + 1}
        for ys, ye, _, _ in y_cuts:
            breaks.add(ys)
            breaks.add(ye + 1)
        breaks = sorted(breaks)

        cx = (width - w) / 2
        cy = (height - h) / 2
        best: tuple[float, int, int] | None = None

        for a, b in zip(breaks, breaks[1:]):
            seg_end = b - 1
            if a > seg_end:
                continue
            active = [
                (xs, xe) for (ys, ye, xs, xe) in y_cuts if ys <= a <= ye
            ]
            x_intervals = _subtract_intervals(x_lo, x_hi, active)
            if not x_intervals:
                continue
            y_seg = max(a, min(seg_end, int(cy)))
            x = _closest(x_intervals, cx)
            distance = abs(x - cx) + abs(y_seg - cy)
            if best is None or distance < best[0]:
                best = (distance, x, y_seg)

        if best is not None:
            _, x, y = best
            return {"x": x, "y": y, "w": w, "h": h}

    return None


def explain_no_solution(
    width: int,
    height: int,
    keeps: Sequence[dict[str, int]],
    forbiddens: Sequence[dict[str, int]],
) -> str:
    """Human-readable reason for a missing recommendation."""
    for k in keeps:
        for f in forbiddens:
            if interior_overlap(k, f):
                return "a keep box overlaps a forbidden box, so no crop can comply"
    t_max = min(width // 4, height // 3)
    if t_max < 1:
        return "canvas is smaller than the minimum 4x3 crop"
    kx0 = min(b["x"] for b in keeps)
    ky0 = min(b["y"] for b in keeps)
    kx1 = max(_x1(b) for b in keeps)
    ky1 = max(_y1(b) for b in keeps)
    if kx1 - kx0 > 4 or ky1 - ky0 > 3:
        return "the keep boxes do not fit inside the smallest 4:3 crop"
    return "every 4:3 crop containing the keep boxes overlaps a forbidden box"
