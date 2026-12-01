"""Image replacement: offset translation, pixel identity, atomic swap."""

from __future__ import annotations

import io
import json
import os
import tempfile

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

_tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_tmp.close()
os.environ["ARCHIVE_DB"] = _tmp.name

from app.main import app  # noqa: E402


@pytest.fixture()
def client():
    with TestClient(app) as c:
        db = c.app.state.db
        conn = db.connect()
        conn.execute("DELETE FROM image_replacements")
        conn.execute("DELETE FROM crops")
        conn.execute("DELETE FROM forbidden_boxes")
        conn.execute("DELETE FROM keep_boxes")
        conn.execute("DELETE FROM records")
        conn.commit()
        conn.close()
        yield c


def make_source(width=400, height=300) -> Image.Image:
    """A photo whose pixels differ everywhere, so offsets are visible."""
    image = Image.new("RGB", (width, height), (10, 20, 30))
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, 99, 99), fill=(200, 0, 0))
    draw.rectangle((150, 120, 260, 220), fill=(0, 170, 90))
    draw.ellipse((280, 40, 380, 140), fill=(30, 60, 240))
    draw.point([(i * 7 % width, i * 11 % height) for i in range(500)], fill=(255, 255, 0))
    return image


def png_bytes(image: Image.Image) -> bytes:
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


def padded(image: Image.Image, left: int, top: int, right=0, bottom=0) -> Image.Image:
    new = Image.new("RGB", (left + image.width + right, top + image.height + bottom), (255, 255, 255))
    new.paste(image, (left, top))
    return new


def create(client, source: Image.Image, keeps, forbiddens=None):
    response = client.post(
        "/records",
        files={"file": ("photo.png", png_bytes(source), "image/png")},
        data={
            "keep_boxes": json.dumps({"boxes": keeps}),
            "forbidden_boxes": json.dumps({"boxes": forbiddens or []}),
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def replace(client, record_id, new_image: Image.Image, offset_x, offset_y, filename="new.png"):
    return client.put(
        f"/records/{record_id}/image",
        files={"file": (filename, png_bytes(new_image), "image/png")},
        data={"offset_x": str(offset_x), "offset_y": str(offset_y)},
    )


def decode(data: bytes) -> Image.Image:
    return Image.open(io.BytesIO(data)).convert("RGBA")


# --------------------------------------------------------------------------
# Happy path
# --------------------------------------------------------------------------


def test_replace_pads_and_translates_every_coordinate(client):
    source = make_source()
    record = create(
        client,
        source,
        keeps=[{"x": 10, "y": 10, "w": 50, "h": 40}],
        forbiddens=[{"x": 300, "y": 20, "w": 60, "h": 50}],
    )
    approved = client.post(f"/records/{record['id']}/approvals").json()["crop"]
    before_png = client.get(approved["url"]).content
    before = decode(before_png)

    new = padded(source, 60, 40, 30, 20)
    response = replace(client, record["id"], new, 60, 40)
    assert response.status_code == 200, response.text
    body = response.json()

    assert body["outcome"] == "replaced"
    assert (body["width"], body["height"]) == new.size
    assert body["keep_boxes"] == [{"x": 70, "y": 50, "w": 50, "h": 40}]
    assert body["forbidden_boxes"] == [{"x": 360, "y": 60, "w": 60, "h": 50}]
    crop = body["crops"][0]
    assert crop["token"] == approved["token"]
    assert crop["status"] == "approved"
    assert crop["box"] == {
        "x": approved["box"]["x"] + 60,
        "y": approved["box"]["y"] + 40,
        "w": approved["box"]["w"],
        "h": approved["box"]["h"],
    }
    assert body["verified_crops"] == 1

    after = decode(client.get(crop["url"]).content)
    assert after.size == before.size
    assert after.tobytes() == before.tobytes()

    replacements = client.get(f"/records/{record['id']}/replacements").json()
    assert len(replacements) == 1
    assert replacements[0]["offset"] == {"x": 60, "y": 40}
    assert replacements[0]["verified_crops"] == 1


def test_replace_translates_custom_crop_and_keep_link_address(client):
    source = make_source()
    record = create(
        client,
        source,
        keeps=[{"x": 0, "y": 0, "w": 80, "h": 60}],
    )
    crop = client.post(
        f"/records/{record['id']}/approvals",
        json={"box": {"x": 0, "y": 0, "w": 200, "h": 150}},
    ).json()["crop"]
    token, url = crop["token"], crop["url"]
    before = decode(client.get(url).content)

    response = replace(client, record["id"], padded(source, 100, 50), 100, 50)
    assert response.status_code == 200, response.text
    moved = response.json()["crops"][0]
    # The link address and supply status are unchanged; only the box moved.
    assert moved["token"] == token
    assert moved["url"] == url
    assert moved["box"] == {"x": 100, "y": 50, "w": 200, "h": 150}
    assert decode(client.get(url).content).tobytes() == before.tobytes()


def test_replace_with_zero_offset_keeps_coordinates(client):
    source = make_source()
    record = create(client, source, keeps=[{"x": 10, "y": 10, "w": 50, "h": 40}])
    crop = client.post(f"/records/{record['id']}/approvals").json()["crop"]
    response = replace(client, record["id"], source, 0, 0)
    assert response.status_code == 200, response.text
    assert response.json()["crops"][0]["box"] == crop["box"]


def test_replace_accepts_2048_canvas(client):
    source = make_source(200, 150)
    record = create(client, source, keeps=[{"x": 10, "y": 10, "w": 50, "h": 40}])
    new = padded(source, 1848, 1898)
    assert new.size == (2048, 2048)
    response = replace(client, record["id"], new, 1848, 1898)
    assert response.status_code == 200, response.text


# --------------------------------------------------------------------------
# Stopped crops are still compared
# --------------------------------------------------------------------------


def test_stopped_crop_is_pixel_compared_and_moved(client):
    source = make_source()
    record = create(
        client,
        source,
        keeps=[{"x": 10, "y": 10, "w": 50, "h": 40}],
    )
    crop = client.post(f"/records/{record['id']}/approvals").json()["crop"]
    # Stop the crop by adding a forbidden box over the whole canvas.
    client.put(
        f"/records/{record['id']}/boxes/forbidden",
        json={"boxes": [{"x": 0, "y": 0, "w": 400, "h": 300}]},
    )
    assert client.get(crop["url"]).status_code == 404

    response = replace(client, record["id"], padded(source, 20, 10), 20, 10)
    assert response.status_code == 200, response.text
    moved = response.json()["crops"][0]
    assert moved["status"] == "revoked"
    assert moved["box"] == {
        "x": crop["box"]["x"] + 20,
        "y": crop["box"]["y"] + 10,
        "w": crop["box"]["w"],
        "h": crop["box"]["h"],
    }
    # Still stopped after the swap: status was not reactivated.
    assert client.get(moved["url"]).status_code == 404
    assert response.json()["verified_crops"] == 1


def test_issued_but_unserved_crop_is_compared(client):
    """A revoked crop whose pixels never changed still has to match."""
    source = make_source()
    record = create(client, source, keeps=[{"x": 10, "y": 10, "w": 50, "h": 40}])
    crop = client.post(f"/records/{record['id']}/approvals").json()["crop"]
    client.put(
        f"/records/{record['id']}/boxes/forbidden",
        json={"boxes": [{"x": 10, "y": 10, "w": 50, "h": 40}]},
    )

    # Replace the pixels under the stopped crop with something different:
    # the comparison must reject it even though the link is not serving.
    altered = source.copy()
    draw = ImageDraw.Draw(altered)
    box = crop["box"]
    draw.rectangle(
        (box["x"], box["y"], box["x"] + box["w"] - 1, box["y"] + box["h"] - 1),
        fill=(7, 7, 7),
    )
    response = replace(client, record["id"], padded(altered, 5, 5), 5, 5)
    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "crop_pixels_changed"


def test_every_historical_crop_is_translated_and_compared(client):
    """Multiple issued links (approved and stopped) all move and all match."""
    source = make_source()
    record = create(
        client,
        source,
        keeps=[{"x": 10, "y": 10, "w": 50, "h": 40}],
    )
    # Two issued links: the full-canvas recommendation and a smaller custom
    # crop. A forbidden box in the bottom-right revokes the full-canvas crop
    # but not the smaller one (and not the keep box).
    first = client.post(f"/records/{record['id']}/approvals").json()["crop"]
    second = client.post(
        f"/records/{record['id']}/approvals",
        json={"box": {"x": 0, "y": 0, "w": 200, "h": 150}},
    ).json()["crop"]
    client.put(
        f"/records/{record['id']}/boxes/forbidden",
        json={"boxes": [{"x": 300, "y": 200, "w": 50, "h": 50}]},
    )
    assert client.get(first["url"]).status_code == 404
    assert client.get(second["url"]).status_code == 200

    response = replace(client, record["id"], padded(source, 7, 3), 7, 3)
    assert response.status_code == 200, response.text
    crops = {crop["token"]: crop for crop in response.json()["crops"]}
    assert set(crops) == {first["token"], second["token"]}
    for original in (first, second):
        moved = crops[original["token"]]
        assert moved["box"] == {
            "x": original["box"]["x"] + 7,
            "y": original["box"]["y"] + 3,
            "w": original["box"]["w"],
            "h": original["box"]["h"],
        }
    assert crops[first["token"]]["status"] == "revoked"
    assert crops[second["token"]]["status"] == "approved"
    assert client.get(first["url"]).status_code == 404
    assert client.get(second["url"]).status_code == 200
    assert response.json()["verified_crops"] == 2


# --------------------------------------------------------------------------
# Refusals leave everything untouched
# --------------------------------------------------------------------------


def snapshot(client, record_id):
    record = client.get(f"/records/{record_id}").json()
    image = client.get(f"/records/{record_id}/image").content
    return record, image


def assert_untouched(client, record_id, record_before, image_before):
    record_after = client.get(f"/records/{record_id}").json()
    image_after = client.get(f"/records/{record_id}/image").content
    assert (record_after["width"], record_after["height"]) == (
        record_before["width"],
        record_before["height"],
    )
    assert record_after["keep_boxes"] == record_before["keep_boxes"]
    assert record_after["forbidden_boxes"] == record_before["forbidden_boxes"]
    assert record_after["crops"] == record_before["crops"]
    assert image_after == image_before
    assert client.get(f"/records/{record_id}/replacements").json() == []


def test_keep_box_out_of_bounds_is_rejected(client):
    source = make_source()
    record = create(
        client,
        source,
        keeps=[{"x": 340, "y": 10, "w": 50, "h": 40}],
    )
    record_before, image_before = snapshot(client, record["id"])

    # The canvas grew by 10 px on the right; shifting the old image by 21
    # pushes the translated keep box's right edge (340+50+21 = 411) past the
    # new 410-wide canvas.
    new = padded(source, 0, 0, 10, 0)  # 410x300
    response = replace(client, record["id"], new, 21, 0)
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "box_outside_canvas"
    assert "keep box" in response.json()["detail"]["message"]
    assert_untouched(client, record["id"], record_before, image_before)


def test_translated_crop_out_of_bounds_is_rejected(client):
    source = make_source()
    record = create(client, source, keeps=[{"x": 0, "y": 0, "w": 40, "h": 30}])
    crop = client.post(f"/records/{record['id']}/approvals").json()["crop"]
    assert crop["box"]["w"] == 400
    record_before, image_before = snapshot(client, record["id"])
    # The whole-width crop cannot move right without leaving the canvas.
    response = replace(client, record["id"], padded(source, 0, 0), 1, 0)
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "box_outside_canvas"
    assert "crop" in response.json()["detail"]["message"]
    assert_untouched(client, record["id"], record_before, image_before)


def test_changed_pixels_are_rejected(client):
    source = make_source()
    record = create(client, source, keeps=[{"x": 10, "y": 10, "w": 50, "h": 40}])
    crop = client.post(f"/records/{record['id']}/approvals").json()["crop"]
    record_before, image_before = snapshot(client, record["id"])

    altered = source.copy()
    draw = ImageDraw.Draw(altered)
    draw.point((crop["box"]["x"] + 5, crop["box"]["y"] + 5), fill=(0, 255, 0))
    response = replace(client, record["id"], padded(altered, 30, 30), 30, 30)
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "crop_pixels_changed"
    assert assert_untouched(client, record["id"], record_before, image_before) is None


def test_size_limit_applies_to_both_images(client):
    source = make_source(300, 200)
    record = create(client, source, keeps=[{"x": 0, "y": 0, "w": 40, "h": 30}])
    record_before, image_before = snapshot(client, record["id"])

    too_wide = Image.new("RGB", (2049, 100), (1, 2, 3))
    response = replace(client, record["id"], too_wide, 0, 0)
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "image_too_large"
    assert_untouched(client, record["id"], record_before, image_before)


def test_wrong_offset_detected_by_pixel_comparison(client):
    source = make_source()
    record = create(client, source, keeps=[{"x": 10, "y": 10, "w": 50, "h": 40}])
    client.post(f"/records/{record['id']}/approvals")
    record_before, image_before = snapshot(client, record["id"])

    # The old image was pasted at (50, 10); claiming (40, 10) points the crop
    # at the wrong pixels. The pixel comparison must catch the mismatch.
    new = padded(source, 50, 10)
    response = replace(client, record["id"], new, 40, 10)
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "crop_pixels_changed"
    assert_untouched(client, record["id"], record_before, image_before)


def test_invalid_upload_and_negative_offset(client):
    source = make_source()
    record = create(client, source, keeps=[{"x": 10, "y": 10, "w": 50, "h": 40}])
    record_before, image_before = snapshot(client, record["id"])

    bad = client.put(
        f"/records/{record['id']}/image",
        files={"file": ("x.png", b"not a png", "image/png")},
        data={"offset_x": "0", "offset_y": "0"},
    )
    assert bad.status_code == 422
    assert bad.json()["detail"]["code"] == "invalid_image"

    negative = replace(client, record["id"], padded(source, 1, 1), -1, 0)
    assert negative.status_code in (422,)
    assert_untouched(client, record["id"], record_before, image_before)


def test_offset_out_of_bounds_is_rejected_even_without_crops(client):
    """A wrong offset is caught by the complete-export rule, not just pixels."""
    source = make_source(400, 300)
    record = create(client, source, keeps=[{"x": 0, "y": 0, "w": 1, "h": 1}])
    record_before, image_before = snapshot(client, record["id"])
    assert record_before["crops"] == []
    # Offset 400 puts the old 400px-wide image entirely outside a 401px canvas.
    response = replace(client, record["id"], make_source(401, 300), 400, 0)
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "offset_out_of_bounds"
    assert_untouched(client, record["id"], record_before, image_before)


def test_unknown_record_404(client):
    response = replace(client, 9999, make_source(), 0, 0)
    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "record_not_found"


# --------------------------------------------------------------------------
# Interleaving: edits and approvals during the comparison
# --------------------------------------------------------------------------


def test_approval_committed_during_comparison_is_included(client, monkeypatch):
    """An approval that lands mid-comparison must be verified by the swap."""
    source = make_source()
    record = create(
        client,
        source,
        keeps=[{"x": 10, "y": 10, "w": 50, "h": 40}],
    )
    new = padded(source, 40, 20)

    original_verify = __import__("app.replacement", fromlist=["_verify_pixels"])._verify_pixels
    state = {"done": False}

    def verify_then_approve(plan, crops, translated):
        result = original_verify(plan, crops, translated)
        if not state["done"]:
            state["done"] = True
            # An archivist approves a custom crop while the comparison runs.
            approved = client.post(
                f"/records/{record['id']}/approvals",
                json={"box": {"x": 0, "y": 0, "w": 200, "h": 150}},
            )
            assert approved.status_code == 200, approved.text
            state["token"] = approved.json()["crop"]["token"]
            return result
        # Second call is the commit re-check: it must receive exactly the
        # crop approved during the comparison for a fresh pixel comparison.
        state["commit_crops"] = [crop["token"] for crop in crops]
        return result

    import app.replacement as replacement_module

    monkeypatch.setattr(replacement_module, "_verify_pixels", verify_then_approve)

    response = replace(client, record["id"], new, 40, 20)
    assert response.status_code == 200, response.text
    body = response.json()
    tokens = {crop["token"]: crop for crop in body["crops"]}
    assert state["token"] in tokens
    moved = tokens[state["token"]]
    assert moved["box"] == {"x": 40, "y": 20, "w": 200, "h": 150}
    # The crop did not exist when the comparison started; it was created
    # during the comparison and included in the commit verification.
    assert body["verified_crops"] == 1
    assert state["commit_crops"] == [state["token"]]
    assert decode(client.get(moved["url"]).content).size == (200, 150)


def test_box_edit_during_comparison_is_verified(client, monkeypatch):
    source = make_source()
    record = create(client, source, keeps=[{"x": 10, "y": 10, "w": 50, "h": 40}])
    client.post(f"/records/{record['id']}/approvals")

    original_verify = __import__("app.replacement", fromlist=["_verify_pixels"])._verify_pixels
    state = {"done": False}

    def verify_then_edit(plan, crops, translated):
        result = original_verify(plan, crops, translated)
        if not state["done"]:
            state["done"] = True
            edit = client.put(
                f"/records/{record['id']}/boxes/forbidden",
                json={"boxes": [{"x": 300, "y": 200, "w": 50, "h": 50}]},
            )
            assert edit.status_code == 200, edit.text
        return result

    import app.replacement as replacement_module

    monkeypatch.setattr(replacement_module, "_verify_pixels", verify_then_edit)

    response = replace(client, record["id"], padded(source, 10, 10), 10, 10)
    assert response.status_code == 200, response.text
    # The forbidden box committed during the comparison is translated too.
    assert response.json()["forbidden_boxes"] == [{"x": 310, "y": 210, "w": 50, "h": 50}]


def test_box_edit_leaving_crop_non_compliant_is_included(client, monkeypatch):
    source = make_source()
    record = create(client, source, keeps=[{"x": 10, "y": 10, "w": 50, "h": 40}])
    crop = client.post(f"/records/{record['id']}/approvals").json()["crop"]

    original_verify = __import__("app.replacement", fromlist=["_verify_pixels"])._verify_pixels
    original_translate = __import__("app.replacement", fromlist=["_translate_all"])._translate_all
    state = {"done": False}

    def edit_once():
        if state["done"]:
            return
        state["done"] = True
        # This edit revokes the crop (forbidden box covers the whole canvas),
        # which is fine: revocation is not an image change.
        edit = client.put(
            f"/records/{record['id']}/boxes/forbidden",
            json={"boxes": [{"x": 0, "y": 0, "w": 400, "h": 300}]},
        )
        assert edit.status_code == 200, edit.text

    def verify_then_edit(plan, crops, translated):
        edit_once()
        return original_verify(plan, crops, translated)

    def translate_then_maybe_edit(plan, keeps, forbiddens, crops):
        edit_once()
        return original_translate(plan, keeps, forbiddens, crops)

    import app.replacement as replacement_module

    monkeypatch.setattr(replacement_module, "_verify_pixels", verify_then_edit)
    monkeypatch.setattr(replacement_module, "_translate_all", translate_then_maybe_edit)

    response = replace(client, record["id"], padded(source, 10, 10), 10, 10)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["forbidden_boxes"] == [{"x": 10, "y": 10, "w": 400, "h": 300}]
    moved = body["crops"][0]
    assert moved["token"] == crop["token"]
    assert moved["status"] == "revoked"


def test_second_image_swap_during_comparison_is_refused(client, monkeypatch):
    source = make_source()
    record = create(client, source, keeps=[{"x": 10, "y": 10, "w": 50, "h": 40}])
    client.post(f"/records/{record['id']}/approvals")

    original_verify = __import__("app.replacement", fromlist=["_verify_pixels"])._verify_pixels
    state = {"done": False}

    def verify_then_swap(plan, crops, translated):
        result = original_verify(plan, crops, translated)
        if not state["done"]:
            state["done"] = True
            # A competing swap of the same record commits first.
            other = client.put(
                f"/records/{record['id']}/image",
                files={"file": ("other.png", png_bytes(padded(source, 5, 5)), "image/png")},
                data={"offset_x": "5", "offset_y": "5"},
            )
            assert other.status_code == 200, other.text
        return result

    import app.replacement as replacement_module

    monkeypatch.setattr(replacement_module, "_verify_pixels", verify_then_swap)

    stale = replace(client, record["id"], padded(source, 7, 7), 7, 7)
    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"]["code"] == "image_changed_during_comparison"

    # The competing swap's data is intact; the stale one wrote nothing.
    record_after = client.get(f"/records/{record['id']}").json()
    assert record_after["width"] == source.width + 5
    assert len(client.get(f"/records/{record['id']}/replacements").json()) == 1


def test_failed_comparison_keeps_public_links_and_edits(client):
    source = make_source()
    record = create(client, source, keeps=[{"x": 10, "y": 10, "w": 50, "h": 40}])
    crop = client.post(f"/records/{record['id']}/approvals").json()["crop"]
    before = decode(client.get(crop["url"]).content)

    altered = source.copy()
    ImageDraw.Draw(altered).rectangle((0, 0, 399, 299), fill=(1, 1, 1))
    failed = replace(client, record["id"], padded(altered, 10, 10), 10, 10)
    assert failed.status_code == 422

    served = client.get(crop["url"])
    assert served.status_code == 200
    assert decode(served.content).tobytes() == before.tobytes()
    # Annotation edits still work and their coordinates are the old ones.
    edit = client.put(
        f"/records/{record['id']}/boxes/keep",
        json={"boxes": [{"x": 20, "y": 20, "w": 50, "h": 40}]},
    )
    assert edit.status_code == 200
    assert edit.json()["keep_boxes"] == [{"x": 20, "y": 20, "w": 50, "h": 40}]


# --------------------------------------------------------------------------
# Atomic visibility for public readers
# --------------------------------------------------------------------------


def test_public_reader_sees_old_or_new_state_never_a_mix(client, monkeypatch):
    """While the swap transaction is open, readers still get the old set.

    The replacement pauses after writing the image and every coordinate but
    before committing. A public read issued in that window must return the
    old image at the old box; after the commit it must return the new image at
    the new box. It must never pair one with the other.
    """
    source = make_source()
    record = create(client, source, keeps=[{"x": 10, "y": 10, "w": 50, "h": 40}])
    crop = client.post(f"/records/{record['id']}/approvals").json()["crop"]
    old_png = client.get(crop["url"]).content
    old_pixels = decode(old_png).tobytes()

    import threading

    import app.db as db_module

    entered = threading.Event()
    release = threading.Event()
    original_insert = db_module.Database.insert_replacement

    def insert_then_pause(self, conn, **kwargs):
        result = original_insert(self, conn, **kwargs)
        entered.set()
        assert release.wait(10), "test did not release the paused commit"
        return result

    monkeypatch.setattr(db_module.Database, "insert_replacement", insert_then_pause)

    outcome = {}

    def run_replace():
        outcome["response"] = replace(client, record["id"], padded(source, 40, 20), 40, 20)

    worker = threading.Thread(target=run_replace)
    worker.start()
    assert entered.wait(10), "replacement never reached the commit phase"

    during = client.get(crop["url"])
    assert during.status_code == 200
    during_image = decode(during.content)
    assert during_image.size == (crop["box"]["w"], crop["box"]["h"])
    assert during_image.tobytes() == old_pixels

    release.set()
    worker.join(10)
    assert not worker.is_alive()
    assert outcome["response"].status_code == 200, outcome["response"].text

    after = client.get(crop["url"])
    assert after.status_code == 200
    after_image = decode(after.content)
    assert after_image.size == (crop["box"]["w"], crop["box"]["h"])
    assert after_image.tobytes() == old_pixels  # same crop pixels, new location
