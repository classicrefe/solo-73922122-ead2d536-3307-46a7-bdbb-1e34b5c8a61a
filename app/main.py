"""FastAPI application: archive photo crop recommendation, approval and
public crop serving with rule-based revocation.
"""

from __future__ import annotations

import json
import os
import secrets
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import Response
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from . import db as database
from . import replacement
from .geometry import (
    crop_compliance,
    explain_no_solution,
    recommend_crop,
    validate_boxes_against_canvas,
)
from .images import ImageError, crop_to_png, load_png
from .schemas import ApprovalRequest, Box, BoxList

DB_PATH = os.environ.get("ARCHIVE_DB", "/data/archive.db")
MAX_FORBIDDEN = database.MAX_FORBIDDEN_BOXES


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.db = database.Database(DB_PATH)
    yield


app = FastAPI(
    title="Archive Photo Crop & Publish API",
    version="1.0.0",
    description=(
        "Upload an archival PNG with mandatory keep boxes (the exhibit that "
        "must be fully in frame) and up to 20 forbidden boxes (name and "
        "contact information). The service recommends the largest 4:3 "
        "integer-pixel crop that contains every keep box without overlapping "
        "any forbidden box. An archivist approves a crop (re-checking the "
        "current rules) and receives a public link. Box edits immediately "
        "stop non-compliant crops; a reverted crop stays stopped until it is "
        "approved again."
        "\n\n"
        "A complete re-export of the same original can replace the stored"
        " PNG with PUT /records/{id}/image: every keep box, forbidden box and"
        " crop (approved or stopped) moves by the supplied offset, and every"
        " existing crop must stay pixel-identical in RGBA. The swap is one"
        " transaction and fails without changing anything otherwise."
    ),
    lifespan=lifespan,
)


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def get_db(request: Request) -> database.Database:
    return request.app.state.db


def err_422(code: str, message: str) -> HTTPException:
    return HTTPException(status_code=422, detail={"code": code, "message": message})


def err_http(status_code: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status_code, detail={"code": code, "message": message})


def must_get_record(db: database.Database, conn, record_id: int):
    record = db.get_record(conn, record_id)
    if record is None:
        raise HTTPException(status_code=404, detail=f"record {record_id} not found")
    return record


def validate_group(
    boxes: list[dict[str, int]], width: int, height: int, kind: str
) -> None:
    if kind == "keep" and not boxes:
        raise err_422("empty_keep_group", "at least one keep box is required")
    if kind == "forbidden" and len(boxes) > MAX_FORBIDDEN:
        raise err_422(
            "too_many_forbidden_boxes",
            f"at most {MAX_FORBIDDEN} forbidden boxes are allowed",
        )
    message = validate_boxes_against_canvas(boxes, width, height)
    if message is not None:
        raise err_422("box_outside_canvas", message)


def parse_box_list(raw: str, field: str) -> list[dict[str, int]]:
    try:
        payload = BoxList.model_validate(json.loads(raw))
    except (json.JSONDecodeError, ValidationError) as exc:
        raise err_422("invalid_box_list", f"field {field!r} is invalid: {exc}") from exc
    return [box.model_dump() for box in payload.boxes]


def current_boxes(db: database.Database, conn, record_id: int):
    keeps = database.box_dicts(db.list_boxes(conn, record_id, "keep"))
    forbiddens = database.box_dicts(db.list_boxes(conn, record_id, "forbidden"))
    return keeps, forbiddens


def recheck_and_revoke(db: database.Database, conn, record_id: int) -> list[str]:
    """Revoke approved crops that no longer satisfy the current rules."""
    record = db.get_record(conn, record_id)
    keeps, forbiddens = current_boxes(db, conn, record_id)
    revoked_tokens: list[str] = []
    for crop in db.list_crops(conn, record_id):
        if crop["status"] != "approved":
            continue
        ok, reason = crop_compliance(
            record["width"], record["height"], database.crop_box(crop), keeps, forbiddens
        )
        if not ok:
            db.revoke_crop(conn, crop["id"], reason or "no longer compliant")
            revoked_tokens.append(crop["token"])
    return revoked_tokens


def serialize_crop(row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "record_id": row["record_id"],
        "box": database.crop_box(row),
        "token": row["token"],
        "url": f"/public/crops/{row['token']}",
        "status": row["status"],
        "approved_at": row["approved_at"],
        "revoked_at": row["revoked_at"],
        "revoke_reason": row["revoke_reason"],
    }


def serialize_record(db: database.Database, conn, row) -> dict[str, Any]:
    record_id = row["id"]
    keeps, forbiddens = current_boxes(db, conn, record_id)
    body = {
        "id": record_id,
        "filename": row["filename"],
        "width": row["width"],
        "height": row["height"],
        "created_at": row["created_at"],
        "image_updated_at": row["image_updated_at"],
        "keep_boxes": keeps,
        "forbidden_boxes": forbiddens,
        "crops": [serialize_crop(c) for c in db.list_crops(conn, record_id)],
    }
    return body


# --------------------------------------------------------------------------
# Health & records
# --------------------------------------------------------------------------


@app.get("/health", tags=["system"])
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/records", status_code=201, tags=["records"])
async def create_record(
    file: UploadFile = File(..., description="The archival PNG photo"),
    keep_boxes: str = Form(
        ..., description='JSON, e.g. {"boxes":[{"x":10,"y":10,"w":100,"h":80}]}'
    ),
    forbidden_boxes: str = Form(
        '{"boxes":[]}', description="JSON group of at most 20 forbidden boxes"
    ),
    db: database.Database = Depends(get_db),
):
    data = await file.read()
    try:
        image = load_png(data)
    except ImageError as exc:
        raise err_422("invalid_image", str(exc)) from exc
    width, height = image.width, image.height

    keeps = parse_box_list(keep_boxes, "keep_boxes")
    forbiddens = parse_box_list(forbidden_boxes, "forbidden_boxes")
    validate_group(keeps, width, height, "keep")
    validate_group(forbiddens, width, height, "forbidden")

    with db.transaction() as conn:
        record_id = db.insert_record(
            conn,
            filename=file.filename or "upload.png",
            width=width,
            height=height,
            image=data,
            keep_boxes=keeps,
            forbidden_boxes=forbiddens,
        )
    conn = db.connect()
    try:
        return serialize_record(db, conn, db.get_record(conn, record_id))
    finally:
        conn.close()


@app.get("/records", tags=["records"])
def list_records(db: database.Database = Depends(get_db)):
    conn = db.connect()
    try:
        return [
            serialize_record(db, conn, row) for row in db.list_records(conn)
        ]
    finally:
        conn.close()


@app.get("/records/{record_id}", tags=["records"])
def get_record(record_id: int, db: database.Database = Depends(get_db)):
    conn = db.connect()
    try:
        record = must_get_record(db, conn, record_id)
        return serialize_record(db, conn, record)
    finally:
        conn.close()


@app.get("/records/{record_id}/image", tags=["records"])
def get_original_image(record_id: int, db: database.Database = Depends(get_db)):
    conn = db.connect()
    try:
        record = must_get_record(db, conn, record_id)
        return Response(content=record["image"], media_type="image/png")
    finally:
        conn.close()


# --------------------------------------------------------------------------
# Whole-group box replacement
# --------------------------------------------------------------------------


@app.put("/records/{record_id}/boxes/{kind}", tags=["records"])
def replace_box_group(
    record_id: int,
    kind: str,
    payload: BoxList,
    db: database.Database = Depends(get_db),
):
    if kind not in ("keep", "forbidden"):
        raise HTTPException(
            status_code=404, detail="box group must be 'keep' or 'forbidden'"
        )
    boxes = [box.model_dump() for box in payload.boxes]
    with db.transaction() as conn:
        record = must_get_record(db, conn, record_id)
        validate_group(boxes, record["width"], record["height"], kind)

        db.replace_boxes(conn, record_id, kind, boxes)
        revoked_tokens = recheck_and_revoke(db, conn, record_id)

    conn = db.connect()
    try:
        body = serialize_record(db, conn, db.get_record(conn, record_id))
    finally:
        conn.close()
    body["revoked_crop_tokens"] = revoked_tokens
    return body


# --------------------------------------------------------------------------
# Recommendation & approval
# --------------------------------------------------------------------------


@app.get("/records/{record_id}/recommendation", tags=["crops"])
def get_recommendation(record_id: int, db: database.Database = Depends(get_db)):
    conn = db.connect()
    try:
        record = must_get_record(db, conn, record_id)
        keeps, forbiddens = current_boxes(db, conn, record_id)
        box = recommend_crop(record["width"], record["height"], keeps, forbiddens)
        if box is None:
            raise err_422(
                "no_solution",
                explain_no_solution(
                    record["width"], record["height"], keeps, forbiddens
                ),
            )
        ok, reason = crop_compliance(
            record["width"], record["height"], box, keeps, forbiddens
        )
        assert ok, f"internal error: recommendation violates rules ({reason})"
        return {
            "box": box,
            "ratio": "4:3",
            "area": box["w"] * box["h"],
            "compliant": True,
        }
    finally:
        conn.close()


@app.post("/records/{record_id}/approvals", tags=["crops"])
def approve_crop(
    record_id: int,
    payload: ApprovalRequest | None = None,
    db: database.Database = Depends(get_db),
):
    # Read the record, boxes and crops under the write lock so the approval
    # is checked against exactly the state it commits into. An image
    # replacement either happened before this read (its coordinates are used)
    # or waits for this approval and includes the new crop in its comparison.
    with db.transaction() as conn:
        record = must_get_record(db, conn, record_id)
        keeps, forbiddens = current_boxes(db, conn, record_id)

        if payload is None or payload.box is None:
            box = recommend_crop(
                record["width"], record["height"], keeps, forbiddens
            )
            if box is None:
                raise err_422(
                    "no_solution",
                    explain_no_solution(
                        record["width"], record["height"], keeps, forbiddens
                    ),
                )
        else:
            box = payload.box.model_dump()
            canvas_error = validate_boxes_against_canvas(
                [box], record["width"], record["height"]
            )
            if canvas_error is not None:
                raise err_422("box_outside_canvas", canvas_error)
            ok, reason = crop_compliance(
                record["width"], record["height"], box, keeps, forbiddens
            )
            if not ok:
                raise err_422("non_compliant", reason or "crop violates the rules")

        existing = db.find_crop_by_box(conn, record_id, box)
        if existing is not None:
            if existing["status"] == "approved":
                return {"outcome": "already_approved", "crop": serialize_crop(existing)}
            db.reactivate_crop(conn, existing["id"])
            return {
                "outcome": "reactivated",
                "crop": serialize_crop(db.get_crop_by_token(conn, existing["token"])),
            }

        token = secrets.token_urlsafe(16)
        while db.get_crop_by_token(conn, token) is not None:
            token = secrets.token_urlsafe(16)
        crop_id = db.insert_crop(conn, record_id, box, token)
        return {
            "outcome": "created",
            "crop": serialize_crop(
                conn.execute("SELECT * FROM crops WHERE id = ?", (crop_id,)).fetchone()
            ),
        }


@app.get("/records/{record_id}/crops", tags=["crops"])
def list_record_crops(record_id: int, db: database.Database = Depends(get_db)):
    conn = db.connect()
    try:
        must_get_record(db, conn, record_id)
        return [serialize_crop(c) for c in db.list_crops(conn, record_id)]
    finally:
        conn.close()


@app.put("/records/{record_id}/image", tags=["records"])
async def replace_record_image(
    record_id: int,
    file: UploadFile = File(..., description="Complete PNG export of the same original"),
    offset_x: int = Form(..., ge=0, description="Old image left edge in the new PNG"),
    offset_y: int = Form(..., ge=0, description="Old image top edge in the new PNG"),
    db: database.Database = Depends(get_db),
):
    """Replace the original with a complete PNG export of the same image.

    ``offset_x``/``offset_y`` give the old image's top-left corner in the new
    PNG. Keep boxes, forbidden boxes and every crop (approved, revoked or
    simply issued) move by the same offset. Any rectangle leaving the new
    canvas, or any crop that would not be pixel-identical in RGBA, rejects the
    request. On success the original and all coordinates switch together;
    tokens and supply status stay as they are.
    """
    data = await file.read()
    try:
        # Run the snapshot + pixel comparison off the event loop so a slow
        # comparison never blocks concurrent box edits or approvals.
        plan = await run_in_threadpool(
            replacement.prepare, db, record_id, data, offset_x, offset_y
        )
        result = await run_in_threadpool(replacement.apply, db, plan)
    except replacement.ReplacementError as exc:
        raise err_http(exc.status_code, exc.code, exc.message) from exc

    conn = db.connect()
    try:
        record = must_get_record(db, conn, record_id)
        body = serialize_record(db, conn, record)
    finally:
        conn.close()
    body.update(
        {
            "outcome": "replaced",
            "offset": {"x": result.offset_x, "y": result.offset_y},
            "old_image": {
                "width": result.old_width,
                "height": result.old_height,
                "sha256": result.old_sha256,
            },
            "new_image": {
                "width": result.new_width,
                "height": result.new_height,
                "sha256": result.new_sha256,
            },
            "verified_crops": result.verified_crops,
        }
    )
    return body


@app.get("/records/{record_id}/replacements", tags=["records"])
def list_image_replacements(record_id: int, db: database.Database = Depends(get_db)):
    """Audit trail of completed image replacements for a record."""
    conn = db.connect()
    try:
        must_get_record(db, conn, record_id)
        return [
            {
                "id": row["id"],
                "old_image_sha256": row["old_image_sha256"],
                "new_image_sha256": row["new_image_sha256"],
                "old_size": [row["old_width"], row["old_height"]],
                "new_size": [row["new_width"], row["new_height"]],
                "offset": {"x": row["offset_x"], "y": row["offset_y"]},
                "verified_crops": row["verified_crops"],
                "created_at": row["created_at"],
            }
            for row in db.list_replacements(conn, record_id)
        ]
    finally:
        conn.close()


@app.get("/archiver/crops", tags=["crops"])
def list_all_crops(db: database.Database = Depends(get_db)):
    """Archivist overview of every crop and its supply status."""
    conn = db.connect()
    try:
        return [serialize_crop(c) for c in db.list_crops(conn)]
    finally:
        conn.close()


# --------------------------------------------------------------------------
# Public links
# --------------------------------------------------------------------------


@app.get("/public/crops/{token}", tags=["public"])
def serve_public_crop(token: str, db: database.Database = Depends(get_db)):
    # Read the crop, the record image and the current boxes from one snapshot.
    # An image replacement commits image and all coordinates in one write
    # transaction, so a reader sees either the complete old or the complete
    # new set of data, never a mixture.
    with db.read_transaction() as conn:
        crop = db.get_crop_by_token(conn, token)
        if crop is None:
            raise HTTPException(status_code=404, detail="crop not found")
        if crop["status"] != "approved":
            raise HTTPException(
                status_code=404,
                detail="crop supply is stopped; re-approval is required",
            )

        record = db.get_record(conn, crop["record_id"])
        keeps, forbiddens = current_boxes(db, conn, crop["record_id"])
        image_bytes = bytes(record["image"])
        crop_box = database.crop_box(crop)

    ok, reason = crop_compliance(
        record["width"],
        record["height"],
        crop_box,
        keeps,
        forbiddens,
    )
    if not ok:
        # Defense in depth: never serve a crop that fails the current
        # rules, even if a revocation event was missed.
        conn = db.connect()
        try:
            db.revoke_crop(conn, crop["id"], reason or "no longer compliant")
            conn.commit()
        finally:
            conn.close()
        raise HTTPException(
            status_code=404,
            detail="crop supply is stopped; re-approval is required",
        )

    png = crop_to_png(image_bytes, crop_box)
    return Response(
        content=png,
        media_type="image/png",
        headers={"Cache-Control": "no-store"},
    )
