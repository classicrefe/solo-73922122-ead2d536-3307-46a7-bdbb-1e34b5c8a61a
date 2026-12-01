"""Exhaustive cross-check of the recommendation algorithm on small canvases."""

from __future__ import annotations

import itertools
import random

from app.geometry import (
    crop_compliance,
    interior_overlap,
    recommend_crop,
    validate_boxes_against_canvas,
)


def brute_force(width, height, keeps, forbiddens):
    """Reference implementation: enumerate every 4:3 integer crop."""
    best = None
    t_max = min(width // 4, height // 3)
    for t in range(1, t_max + 1):
        w, h = 4 * t, 3 * t
        for x in range(0, width - w + 1):
            for y in range(0, height - h + 1):
                crop = {"x": x, "y": y, "w": w, "h": h}
                ok, _ = crop_compliance(width, height, crop, keeps, forbiddens)
                if ok:
                    best = {"x": x, "y": y, "w": w, "h": h}
    return best


def test_recommendation_matches_brute_force_on_random_canvases():
    rng = random.Random(20261130)
    for seed in range(300):
        rng.seed(seed)
        width = rng.randint(1, 40)
        height = rng.randint(1, 30)
        keeps = [
            {
                "x": rng.randint(0, width - 1),
                "y": rng.randint(0, height - 1),
                "w": rng.randint(1, width),
                "h": rng.randint(1, height),
            }
            for _ in range(rng.randint(1, 3))
        ]
        for k in keeps:
            k["w"] = min(k["w"], width - k["x"])
            k["h"] = min(k["h"], height - k["y"])
        forbiddens = [
            {
                "x": rng.randint(0, width - 1),
                "y": rng.randint(0, height - 1),
                "w": rng.randint(1, width),
                "h": rng.randint(1, height),
            }
            for _ in range(rng.randint(0, 4))
        ]
        for f in forbiddens:
            f["w"] = min(f["w"], width - f["x"])
            f["h"] = min(f["h"], height - f["y"])
        if validate_boxes_against_canvas(keeps + forbiddens, width, height):
            continue

        actual = recommend_crop(width, height, keeps, forbiddens)
        expected = brute_force(width, height, keeps, forbiddens)

        if expected is None:
            assert actual is None, (seed, width, height, keeps, forbiddens, actual)
        else:
            assert actual is not None, (seed, width, height, keeps, forbiddens)
            assert actual["w"] == expected["w"]
            assert actual["h"] == expected["h"]
            ok, reason = crop_compliance(
                width, height, actual, keeps, forbiddens
            )
            assert ok, (reason, actual)


def test_max_area_and_4_by_3_integer_ratio():
    keeps = [{"x": 10, "y": 10, "w": 40, "h": 30}]
    crop = recommend_crop(400, 300, keeps, [])
    assert crop == {"x": 0, "y": 0, "w": 400, "h": 300}
    assert crop["w"] * 3 == crop["h"] * 4


def test_edge_touching_is_allowed():
    # Forbidden box flush against the crop edge: touching is not overlap.
    keeps = [{"x": 0, "y": 0, "w": 4, "h": 3}]
    forbiddens = [{"x": 4, "y": 0, "w": 8, "h": 9}]
    crop = recommend_crop(12, 9, keeps, forbiddens)
    assert crop is not None
    ok, _ = crop_compliance(12, 9, crop, keeps, forbiddens)
    assert ok
    assert crop["x"] + crop["w"] <= 4 or not interior_overlap(crop, forbiddens[0])


def test_forbidden_box_blocks_maximum_crop():
    # 12x9 canvas; a forbidden band across the middle rules out the full
    # canvas crop, so the answer must be smaller.
    keeps = [{"x": 0, "y": 0, "w": 4, "h": 3}]
    forbiddens = [{"x": 0, "y": 3, "w": 12, "h": 3}]
    crop = recommend_crop(12, 9, keeps, forbiddens)
    assert crop is not None
    assert crop["h"] < 9
    ok, reason = crop_compliance(12, 9, crop, keeps, forbiddens)
    assert ok, reason


def test_no_solution_when_keep_inside_forbidden():
    keeps = [{"x": 10, "y": 10, "w": 20, "h": 15}]
    forbiddens = [{"x": 5, "y": 5, "w": 40, "h": 30}]
    assert recommend_crop(200, 150, keeps, forbiddens) is None
    assert interior_overlap(keeps[0], forbiddens[0])


def test_no_solution_when_every_crop_hits_forbidden():
    # Forbidden box covering the whole canvas except an unkeepable corner.
    keeps = [{"x": 0, "y": 0, "w": 8, "h": 6}]
    forbiddens = [{"x": 4, "y": 0, "w": 20, "h": 20}]
    assert recommend_crop(24, 18, keeps, forbiddens) is None


def test_recommendation_deterministic():
    keeps = [{"x": 30, "y": 20, "w": 60, "h": 45}]
    forbiddens = [{"x": 0, "y": 0, "w": 10, "h": 10}]
    first = recommend_crop(400, 300, keeps, forbiddens)
    for _ in range(5):
        assert recommend_crop(400, 300, keeps, forbiddens) == first


def test_box_validation_rejects_out_of_canvas():
    assert validate_boxes_against_canvas(
        [{"x": 0, "y": 0, "w": 10, "h": 10}], 8, 8
    ) is not None


def _all_crops(width, height):
    t_max = min(width // 4, height // 3)
    for t in range(1, t_max + 1):
        w, h = 4 * t, 3 * t
        for x, y in itertools.product(range(width - w + 1), range(height - h + 1)):
            yield {"x": x, "y": y, "w": w, "h": h}


def test_compliance_helper_rules():
    keeps = [{"x": 4, "y": 4, "w": 8, "h": 6}]
    forbiddens = [{"x": 20, "y": 0, "w": 40, "h": 40}]
    # Non-4:3 ratio rejected.
    ok, reason = crop_compliance(100, 100, {"x": 0, "y": 0, "w": 8, "h": 8}, keeps, forbiddens)
    assert not ok and "4:3" in reason
    # Crop outside canvas rejected.
    ok, _ = crop_compliance(
        100, 100, {"x": 90, "y": 0, "w": 8, "h": 6}, keeps, forbiddens
    )
    assert not ok
    # A good crop passes.
    crop = recommend_crop(100, 100, keeps, forbiddens)
    ok, reason = crop_compliance(100, 100, crop, keeps, forbiddens)
    assert ok, reason
