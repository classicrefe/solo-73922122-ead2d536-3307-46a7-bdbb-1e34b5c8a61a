"""Replace the archived original with a complete export of the same photo.

The archivist re-exports the untouched original as PNG and supplies the
integer coordinates of the *old* image's top-left corner inside the new one.
Every annotated rectangle (keep boxes, forbidden boxes and every crop, no
matter whether it is still supplied) moves by that same offset.

The new image is only accepted when

* both the old and new images are at most 2048 pixels on each side,
* every translated rectangle still fits the new canvas,
* every existing crop -- approved, revoked, or issued but not yet supplied --
  renders **pixel-identical RGBA** pixels before and after the swap, and
* the base image did not change while the comparison was running.

The expensive pixel comparison happens outside the write lock. The swap itself
is a single ``BEGIN IMMEDIATE`` transaction: it re-reads the boxes and crops
under the write lock, so box edits and approvals committed during the
comparison are included in the verification. If they all still comply, the
swap commits; otherwise nothing is written and the request fails with a
reason. One transaction updates the image, every box and every crop box, so a
public reader sees either the complete old state or the complete new state.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass, field
from typing import Any, Sequence

from PIL import Image, ImageChops

from . import db as database
from .images import ImageError, load_png

MAX_SIDE = 2048


class ReplacementError(Exception):
    """A refused image replacement, carrying a stable machine code."""

    def __init__(self, code: str, message: str, *, status_code: int = 422):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


@dataclass
class ReplacementPlan:
    """Validated snapshot taken before the short commit transaction."""

    record_id: int
    old_sha256: str
    old_width: int
    old_height: int
    new_image: bytes
    new_sha256: str
    new_width: int
    new_height: int
    offset_x: int
    offset_y: int
    old_rgba: Image.Image
    new_rgba: Image.Image
    verified_crops: set[tuple[str, int, int, int, int]] = field(default_factory=set)


@dataclass
class ReplacementResult:
    record_id: int
    old_width: int
    old_height: int
    old_sha256: str
    new_width: int
    new_height: int
    new_sha256: str
    offset_x: int
    offset_y: int
    verified_crops: int
    translated_keep: list[dict[str, int]]
    translated_forbidden: list[dict[str, int]]
    translated: list[dict[str, Any]]


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _decode_new(data: bytes) -> Image.Image:
    try:
        image = load_png(data)
    except ImageError as exc:
        raise ReplacementError("invalid_image", str(exc)) from exc
    if image.width > MAX_SIDE or image.height > MAX_SIDE:
        raise ReplacementError(
            "image_too_large",
            f"the new PNG is {image.width}x{image.height}; each side must be"
            f" at most {MAX_SIDE} pixels",
        )
    return image


def _translate_box(box: dict[str, int], dx: int, dy: int) -> dict[str, int]:
    return {"x": box["x"] + dx, "y": box["y"] + dy, "w": box["w"], "h": box["h"]}


def _out_of_bounds(box: dict[str, int], width: int, height: int) -> str | None:
    if box["x"] < 0 or box["y"] < 0:
        return f"origin ({box['x']}, {box['y']}) is negative"
    if box["x"] + box["w"] > width or box["y"] + box["h"] > height:
        return (
            f"right/bottom edge ({box['x'] + box['w']},"
            f" {box['y'] + box['h']}) exceeds the canvas"
        )
    return None


def _translate_all(
    plan: ReplacementPlan,
    keeps: Sequence[dict[str, int]],
    forbiddens: Sequence[dict[str, int]],
    crops: Sequence[dict[str, Any]],
) -> tuple[list[dict[str, int]], list[dict[str, int]], list[dict[str, int]]]:
    """Apply one offset to every rectangle and reject anything out of bounds.

    Rectangles are grouped for the error message so the archivist knows which
    annotation (or crop token) fell outside the new image. Nothing is written;
    this is purely a validation step.
    """
    t_keeps = [_translate_box(b, plan.offset_x, plan.offset_y) for b in keeps]
    t_forbiddens = [_translate_box(b, plan.offset_x, plan.offset_y) for b in forbiddens]
    t_crops = [
        _translate_box(
            {"x": c["x"], "y": c["y"], "w": c["w"], "h": c["h"]},
            plan.offset_x,
            plan.offset_y,
        )
        for c in crops
    ]

    groups = (
        ("keep box", t_keeps),
        ("forbidden box", t_forbiddens),
        ("crop", t_crops),
    )
    for label, boxes in groups:
        for index, box in enumerate(boxes):
            message = _out_of_bounds(box, plan.new_width, plan.new_height)
            if message is None:
                continue
            if label == "crop":
                crop = crops[index]
                ident = f"{crop['token']} ({crop['status']})"
            else:
                ident = f"#{index}"
            raise ReplacementError(
                "box_outside_canvas",
                f"translated {label} {ident} would leave the new"
                f" {plan.new_width}x{plan.new_height} canvas: {message}",
            )
    return t_keeps, t_forbiddens, t_crops


def _box_of(row: Any) -> dict[str, int]:
    return {"x": row["x"], "y": row["y"], "w": row["w"], "h": row["h"]}


def _crop_key(crop: dict[str, Any]) -> tuple[str, int, int, int, int]:
    return (crop["token"], crop["x"], crop["y"], crop["w"], crop["h"])


def _verify_pixels(
    plan: ReplacementPlan,
    crops: Sequence[dict[str, Any]],
    translated: Sequence[dict[str, int]],
) -> set[tuple[str, int, int, int, int]]:
    """Require RGBA-identical pixels for every crop, supplied or stopped.

    Returns the identities of the crops compared, so the commit can tell
    whether any crop was added or moved after the comparison.
    """
    verified: set[tuple[str, int, int, int, int]] = set()
    for crop, box in zip(crops, translated):
        old = _box_of(crop)
        before = plan.old_rgba.crop(
            (old["x"], old["y"], old["x"] + old["w"], old["y"] + old["h"])
        )
        after = plan.new_rgba.crop(
            (box["x"], box["y"], box["x"] + box["w"], box["y"] + box["h"])
        )
        if before.tobytes() == after.tobytes():
            verified.add(_crop_key(crop))
            continue
        diff = ImageChops.difference(before, after).getbbox()
        raise ReplacementError(
            "crop_pixels_changed",
            f"crop {crop['token']} ({crop['status']}) would not be"
            f" pixel-identical: pixels at translated box {box} differ from the"
            f" old crop"
            + (f" (first differing region {diff})" if diff else ""),
        )
    return verified


def _snapshot_crops(
    db: database.Database, conn: sqlite3.Connection, record_id: int
) -> list[dict[str, Any]]:
    return [
        {
            "id": row["id"],
            "token": row["token"],
            "status": row["status"],
            "x": row["x"],
            "y": row["y"],
            "w": row["w"],
            "h": row["h"],
        }
        for row in db.list_crops(conn, record_id)
    ]


def _snapshot(
    db: database.Database, conn: sqlite3.Connection, record_id: int
) -> tuple[sqlite3.Row, list[dict[str, int]], list[dict[str, int]], list[dict[str, Any]]]:
    record = db.get_record(conn, record_id)
    if record is None:
        raise ReplacementError(
            "record_not_found", f"record {record_id} not found", status_code=404
        )
    keeps = database.box_dicts(db.list_boxes(conn, record_id, "keep"))
    forbiddens = database.box_dicts(db.list_boxes(conn, record_id, "forbidden"))
    crops = _snapshot_crops(db, conn, record_id)
    return record, keeps, forbiddens, crops


def prepare(
    db: database.Database,
    record_id: int,
    new_bytes: bytes,
    offset_x: int,
    offset_y: int,
) -> ReplacementPlan:
    """Validate the upload and take a consistent pre-comparison snapshot."""
    if offset_x < 0 or offset_y < 0:
        raise ReplacementError(
            "invalid_offset",
            "the old image's top-left corner must have non-negative coordinates",
        )
    new_image = _decode_new(new_bytes)

    with db.read_transaction() as conn:
        record, keeps, forbiddens, crops = _snapshot(db, conn, record_id)
        old_bytes = bytes(record["image"])

    try:
        old_image = load_png(old_bytes)
    except ImageError as exc:  # corrupted legacy record
        raise ReplacementError("invalid_original", str(exc)) from exc

    if old_image.width > MAX_SIDE or old_image.height > MAX_SIDE:
        raise ReplacementError(
            "image_too_large",
            f"the current original is {old_image.width}x{old_image.height};"
            f" each side must be at most {MAX_SIDE} pixels",
        )

    plan = ReplacementPlan(
        record_id=record_id,
        old_sha256=sha256(old_bytes),
        old_width=old_image.width,
        old_height=old_image.height,
        new_image=new_bytes,
        new_sha256=sha256(new_bytes),
        new_width=new_image.width,
        new_height=new_image.height,
        offset_x=offset_x,
        offset_y=offset_y,
        old_rgba=old_image.convert("RGBA"),
        new_rgba=new_image.convert("RGBA"),
    )

    # Every annotated rectangle must fit the new canvas after the shared
    # translation; a single out-of-bounds keep box, forbidden box or crop
    # rejects the whole request and nothing is written. The whole old image
    # must fit as well: the new PNG is a complete export of the same photo,
    # so the old photo sits entirely inside it at the supplied offset.
    translated = _translate_all(plan, keeps, forbiddens, crops)
    _validate_old_region(plan)
    plan.verified_crops = _verify_pixels(plan, crops, translated[2])
    return plan


def _validate_old_region(plan: ReplacementPlan) -> None:
    """The whole old image must lie inside the uploaded new PNG."""
    right = plan.offset_x + plan.old_width
    bottom = plan.offset_y + plan.old_height
    if right > plan.new_width or bottom > plan.new_height:
        raise ReplacementError(
            "offset_out_of_bounds",
            f"the old {plan.old_width}x{plan.old_height} image placed at"
            f" ({plan.offset_x}, {plan.offset_y}) would end at"
            f" ({right}, {bottom}), outside the new {plan.new_width}x"
            f"{plan.new_height} canvas; the new PNG must be a complete export"
            " containing the old photo",
        )


def apply(db: database.Database, plan: ReplacementPlan) -> ReplacementResult:
    """Re-check against the latest committed state and atomically swap.

    The transaction is taken with ``BEGIN IMMEDIATE`` before anything is read,
    so no box edit or approval can slip in between the re-check and the write.
    Box edits and approvals that committed during the earlier comparison are
    present in this read and are therefore included in the verification.
    """
    try:
        with db.transaction() as conn:
            record, keeps, forbiddens, crops = _snapshot(db, conn, plan.record_id)

            current_bytes = bytes(record["image"])
            if sha256(current_bytes) != plan.old_sha256:
                raise ReplacementError(
                    "image_changed_during_comparison",
                    "the original image was replaced while this comparison was"
                    " running; this replacement was rolled back",
                    status_code=409,
                )
            # The hash matches, so the pixels about to be replaced are exactly
            # the ones compared in ``prepare`` (``plan.old_rgba``).

            t_keeps, t_forbiddens, t_crops = _translate_all(
                plan, keeps, forbiddens, crops
            )
            # Crops compared in ``prepare`` still hold the same old pixels and
            # the same translated box, so only crops committed during the
            # comparison need a fresh pixel comparison here.
            pending = [
                (crop, box)
                for crop, box in zip(crops, t_crops)
                if _crop_key(crop) not in plan.verified_crops
            ]
            _verify_pixels(
                plan,
                [crop for crop, _ in pending],
                [box for _, box in pending],
            )

            db.replace_boxes(conn, plan.record_id, "keep", t_keeps)
            db.replace_boxes(conn, plan.record_id, "forbidden", t_forbiddens)
            for crop, box in zip(crops, t_crops):
                db.update_crop_box(conn, crop["id"], box)
            db.update_record_image(
                conn,
                plan.record_id,
                image=plan.new_image,
                width=plan.new_width,
                height=plan.new_height,
            )

            translation = [
                {
                    "token": crop["token"],
                    "status": crop["status"],
                    "old_box": _box_of(crop),
                    "new_box": box,
                }
                for crop, box in zip(crops, t_crops)
            ]
            db.insert_replacement(
                conn,
                record_id=plan.record_id,
                old_image_sha256=plan.old_sha256,
                new_image_sha256=plan.new_sha256,
                old_width=plan.old_width,
                old_height=plan.old_height,
                new_width=plan.new_width,
                new_height=plan.new_height,
                offset_x=plan.offset_x,
                offset_y=plan.offset_y,
                verified_crops=len(crops),
                plan_json=json.dumps(
                    {
                        "offset": {"x": plan.offset_x, "y": plan.offset_y},
                        "keep_boxes": t_keeps,
                        "forbidden_boxes": t_forbiddens,
                        "crops": translation,
                    },
                    sort_keys=True,
                ),
            )
    except sqlite3.OperationalError as exc:
        if "locked" in str(exc) or "busy" in str(exc):
            raise ReplacementError(
                "database_busy",
                "the archive is busy with another write; please retry",
                status_code=503,
            ) from exc
        raise

    return ReplacementResult(
        record_id=plan.record_id,
        old_width=plan.old_width,
        old_height=plan.old_height,
        old_sha256=plan.old_sha256,
        new_width=plan.new_width,
        new_height=plan.new_height,
        new_sha256=plan.new_sha256,
        offset_x=plan.offset_x,
        offset_y=plan.offset_y,
        verified_crops=len(crops),
        translated_keep=t_keeps,
        translated_forbidden=t_forbiddens,
        translated=translation,
    )
