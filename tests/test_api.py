"""End-to-end API tests with a real SQLite database and real PNG bytes."""

from __future__ import annotations

import io
import os
import tempfile

import pytest
from fastapi.testclient import TestClient
from PIL import Image

_tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_tmp.close()
os.environ["ARCHIVE_DB"] = _tmp.name

from app.main import app  # noqa: E402


@pytest.fixture()
def client():
    with TestClient(app) as c:
        db = c.app.state.db
        conn = db.connect()
        conn.execute("DELETE FROM crops")
        conn.execute("DELETE FROM forbidden_boxes")
        conn.execute("DELETE FROM keep_boxes")
        conn.execute("DELETE FROM records")
        conn.commit()
        conn.close()
        yield c


def make_png(width: int, height: int, color=(120, 30, 90)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


def create_record(
    client,
    keep_boxes,
    forbidden_boxes=None,
    width=400,
    height=300,
):
    response = client.post(
        "/records",
        files={"file": ("photo.png", make_png(width, height), "image/png")},
        data={
            "keep_boxes": '{"boxes":' + _json(keep_boxes) + "}",
            "forbidden_boxes": '{"boxes":' + _json(forbidden_boxes or []) + "}",
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def _json(boxes):
    import json

    return json.dumps(boxes)


# --------------------------------------------------------------------------
# Upload & validation
# --------------------------------------------------------------------------


def test_health_and_openapi(client):
    assert client.get("/health").json() == {"status": "ok"}
    assert client.get("/openapi.json").status_code == 200


def test_upload_persists_record_with_boxes(client):
    record = create_record(
        client,
        keep_boxes=[{"x": 40, "y": 30, "w": 160, "h": 120}],
        forbidden_boxes=[{"x": 300, "y": 250, "w": 90, "h": 40}],
    )
    assert record["width"] == 400 and record["height"] == 300
    assert len(record["keep_boxes"]) == 1
    assert len(record["forbidden_boxes"]) == 1


def test_upload_rejects_non_png(client):
    response = client.post(
        "/records",
        files={"file": ("photo.jpg", b"not-a-png", "image/jpeg")},
        data={
            "keep_boxes": '{"boxes":[{"x":0,"y":0,"w":10,"h":10}]}',
            "forbidden_boxes": '{"boxes":[]}',
        },
    )
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "invalid_image"


def test_upload_rejects_empty_keep_group(client):
    response = client.post(
        "/records",
        files={"file": ("p.png", make_png(40, 30), "image/png")},
        data={"keep_boxes": '{"boxes":[]}', "forbidden_boxes": '{"boxes":[]}'},
    )
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "empty_keep_group"


def test_upload_limits_forbidden_group_to_20(client):
    twenty_one = [
        {"x": 0, "y": i, "w": 1, "h": 1} for i in range(21)
    ]
    response = client.post(
        "/records",
        files={"file": ("p.png", make_png(400, 300), "image/png")},
        data={
            "keep_boxes": '{"boxes":[{"x":0,"y":0,"w":4,"h":3}]}',
            "forbidden_boxes": '{"boxes":' + _json(twenty_one) + "}",
        },
    )
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "too_many_forbidden_boxes"

    twenty = twenty_one[:20]
    ok = client.post(
        "/records",
        files={"file": ("p.png", make_png(400, 300), "image/png")},
        data={
            "keep_boxes": '{"boxes":[{"x":0,"y":0,"w":4,"h":3}]}',
            "forbidden_boxes": '{"boxes":' + _json(twenty) + "}",
        },
    )
    assert ok.status_code == 201


def test_box_outside_canvas_rejected(client):
    response = client.post(
        "/records",
        files={"file": ("p.png", make_png(40, 30), "image/png")},
        data={
            "keep_boxes": '{"boxes":[{"x":30,"y":20,"w":20,"h":20}]}',
            "forbidden_boxes": '{"boxes":[]}',
        },
    )
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "box_outside_canvas"


# --------------------------------------------------------------------------
# Recommendation
# --------------------------------------------------------------------------


def test_recommendation_is_max_area_4_by_3(client):
    record = create_record(
        client, keep_boxes=[{"x": 40, "y": 30, "w": 100, "h": 80}]
    )
    rec = client.get(f"/records/{record['id']}/recommendation").json()
    box = rec["box"]
    assert box["w"] * 3 == box["h"] * 4
    assert (box["w"], box["h"]) == (400, 300)
    assert rec["ratio"] == "4:3" and rec["compliant"] is True


def test_recommendation_no_solution_returns_422(client):
    record = create_record(
        client,
        keep_boxes=[{"x": 0, "y": 0, "w": 8, "h": 6}],
        forbidden_boxes=[{"x": 4, "y": 0, "w": 116, "h": 90}],
        width=120,
        height=90,
    )
    response = client.get(f"/records/{record['id']}/recommendation")
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "no_solution"


# --------------------------------------------------------------------------
# Approval and public serving
# --------------------------------------------------------------------------


def test_approval_issues_public_png_link(client):
    record = create_record(
        client,
        keep_boxes=[{"x": 40, "y": 30, "w": 100, "h": 80}],
        forbidden_boxes=[{"x": 320, "y": 0, "w": 80, "h": 300}],
    )
    approval = client.post(f"/records/{record['id']}/approvals")
    assert approval.status_code == 200
    body = approval.json()
    assert body["outcome"] == "created"
    crop = body["crop"]
    assert crop["status"] == "approved"

    served = client.get(crop["url"])
    assert served.status_code == 200
    assert served.headers["content-type"] == "image/png"
    assert served.headers["cache-control"] == "no-store"
    image = Image.open(io.BytesIO(served.content))
    assert (image.width, image.height) == (crop["box"]["w"], crop["box"]["h"])


def test_approval_rechecks_current_rules(client):
    record = create_record(
        client,
        keep_boxes=[{"x": 0, "y": 0, "w": 40, "h": 30}],
        forbidden_boxes=[{"x": 200, "y": 0, "w": 200, "h": 300}],
    )
    # A custom crop overlapping the forbidden band must be refused.
    response = client.post(
        f"/records/{record['id']}/approvals",
        json={"box": {"x": 198, "y": 0, "w": 100, "h": 75}},
    )
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "non_compliant"


def test_unknown_public_token_404(client):
    assert client.get("/public/crops/does-not-exist").status_code == 404


# --------------------------------------------------------------------------
# Box edits: immediate stop, reversion needs re-approval, others unaffected
# --------------------------------------------------------------------------


def test_edit_forbidden_boxes_stops_only_non_compliant_crop(client):
    # Two records, each with an approved crop and a public link.
    r1 = create_record(
        client, keep_boxes=[{"x": 20, "y": 20, "w": 60, "h": 45}]
    )
    r2 = create_record(
        client, keep_boxes=[{"x": 20, "y": 20, "w": 60, "h": 45}]
    )
    crop1 = client.post(f"/records/{r1['id']}/approvals").json()["crop"]
    crop2 = client.post(f"/records/{r2['id']}/approvals").json()["crop"]
    assert client.get(crop1["url"]).status_code == 200
    assert client.get(crop2["url"]).status_code == 200

    # Replace the forbidden group of record 1 with one covering the whole
    # canvas: its approved crop becomes non-compliant and is revoked.
    edit = client.put(
        f"/records/{r1['id']}/boxes/forbidden",
        json={"boxes": [{"x": 0, "y": 0, "w": 400, "h": 300}]},
    )
    assert edit.status_code == 200
    assert crop1["token"] in edit.json()["revoked_crop_tokens"]

    stopped = client.get(crop1["url"])
    assert stopped.status_code == 404
    # The other record's link keeps serving normally.
    assert client.get(crop2["url"]).status_code == 200

    # Reverting the forbidden group does not restore the link by itself.
    revert = client.put(
        f"/records/{r1['id']}/boxes/forbidden", json={"boxes": []}
    )
    assert revert.status_code == 200
    assert client.get(crop1["url"]).status_code == 404

    # Re-approval against the current rules restores the same token/link.
    reapproved = client.post(f"/records/{r1['id']}/approvals").json()
    assert reapproved["outcome"] == "reactivated"
    assert reapproved["crop"]["token"] == crop1["token"]
    assert reapproved["crop"]["status"] == "approved"
    assert client.get(crop1["url"]).status_code == 200
    assert client.get(crop2["url"]).status_code == 200


def test_edit_keep_boxes_rechecks_crops(client):
    # A forbidden band on the right limits the approved crop to the
    # left 200x150 region instead of the whole 400x300 canvas.
    record = create_record(
        client,
        keep_boxes=[{"x": 0, "y": 0, "w": 40, "h": 30}],
        forbidden_boxes=[{"x": 200, "y": 0, "w": 200, "h": 300}],
    )
    crop = client.post(f"/records/{record['id']}/approvals").json()["crop"]
    assert crop["box"] == {"x": 0, "y": 0, "w": 200, "h": 150}
    assert client.get(crop["url"]).status_code == 200

    # Move the keep box outside the existing crop: it must be revoked.
    edit = client.put(
        f"/records/{record['id']}/boxes/keep",
        json={"boxes": [{"x": 300, "y": 200, "w": 40, "h": 30}]},
    )
    assert edit.status_code == 200
    assert edit.json()["revoked_crop_tokens"] == [crop["token"]]
    assert client.get(crop["url"]).status_code == 404


def test_compliant_crop_survives_unrelated_edit(client):
    # Initial crop is limited to the left 200x150 region by the band.
    record = create_record(
        client,
        keep_boxes=[{"x": 0, "y": 0, "w": 40, "h": 30}],
        forbidden_boxes=[{"x": 200, "y": 0, "w": 200, "h": 300}],
    )
    crop = client.post(f"/records/{record['id']}/approvals").json()["crop"]
    assert crop["box"] == {"x": 0, "y": 0, "w": 200, "h": 150}
    # Add a forbidden box far away from the approved crop.
    edit = client.put(
        f"/records/{record['id']}/boxes/forbidden",
        json={
            "boxes": [
                {"x": 200, "y": 0, "w": 200, "h": 300},
                {"x": 350, "y": 250, "w": 40, "h": 40},
            ]
        },
    )
    assert edit.json()["revoked_crop_tokens"] == []
    assert client.get(crop["url"]).status_code == 200


def test_approving_same_box_twice_is_idempotent(client):
    record = create_record(
        client, keep_boxes=[{"x": 10, "y": 10, "w": 40, "h": 30}]
    )
    first = client.post(f"/records/{record['id']}/approvals").json()
    second = client.post(f"/records/{record['id']}/approvals").json()
    assert first["outcome"] == "created"
    assert second["outcome"] == "already_approved"
    assert first["crop"]["token"] == second["crop"]["token"]


def test_archiver_overview_lists_all_statuses(client):
    record = create_record(
        client,
        keep_boxes=[{"x": 0, "y": 0, "w": 8, "h": 6}],
        forbidden_boxes=[{"x": 50, "y": 0, "w": 10, "h": 90}],
        width=100,
        height=90,
    )
    crop = client.post(f"/records/{record['id']}/approvals").json()["crop"]
    client.put(
        f"/records/{record['id']}/boxes/forbidden",
        json={"boxes": [{"x": 0, "y": 0, "w": 100, "h": 90}]},
    )
    overview = client.get("/archiver/crops").json()
    assert len(overview) == 1
    assert overview[0]["token"] == crop["token"]
    assert overview[0]["status"] == "revoked"
    assert overview[0]["revoke_reason"]
