"""End-to-end smoke test against a running server (default localhost:8000).

Run the service first (see README), then:
    .venv/bin/python -I scripts/e2e_check.py
"""

from __future__ import annotations

import io
import json
import sys

import httpx
from PIL import Image

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
SAMPLE = "/workspace/data/sample-archive.png"

KEEP = [{"x": 40, "y": 60, "w": 280, "h": 300}]
FORBIDDEN = [
    {"x": 420, "y": 40, "w": 180, "h": 90},
    {"x": 420, "y": 380, "w": 180, "h": 80},
]

passed: list[str] = []
failed: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    tag = "PASS" if condition else "FAIL"
    print(f"[{tag}] {name}" + (f" -- {detail}" if detail else ""))
    (passed if condition else failed).append(name)


def main() -> int:
    client = httpx.Client(base_url=BASE, timeout=10)

    # 0. health & docs
    check("health endpoint", client.get("/health").json() == {"status": "ok"})
    check("interactive docs at /docs", client.get("/docs").status_code == 200)

    # 1. upload the archival PNG with keep + forbidden box groups
    with open(SAMPLE, "rb") as fh:
        created = client.post(
            "/records",
            files={"file": ("sample-archive.png", fh, "image/png")},
            data={
                "keep_boxes": json.dumps({"boxes": KEEP}),
                "forbidden_boxes": json.dumps({"boxes": FORBIDDEN}),
            },
        )
    check("record created (201)", created.status_code == 201, created.text)
    record = created.json()
    rid = record["id"]
    check(
        "record stores both box groups",
        len(record["keep_boxes"]) == 1 and len(record["forbidden_boxes"]) == 2,
    )

    # 2. recommendation: max-area 4:3 integer crop
    rec = client.get(f"/records/{rid}/recommendation")
    check("recommendation available", rec.status_code == 200, rec.text)
    box = rec.json()["box"]
    expected = {"x": 0, "y": 60, "w": 420, "h": 315}
    check("recommendation is max-area 4:3 crop", box == expected, str(box))
    check("integer 4:3 ratio", box["w"] * 3 == box["h"] * 4)

    # 3. archivist approves the recommendation (current rules re-checked)
    approval = client.post(f"/records/{rid}/approvals")
    check("approval succeeds", approval.status_code == 200, approval.text)
    crop = approval.json()["crop"]
    token, url = crop["token"], crop["url"]
    check("public link issued", url == f"/public/crops/{token}")

    # 4. public link serves a real PNG crop of the approved size
    served = client.get(url)
    check("public crop served (200)", served.status_code == 200, served.text)
    check("content type is image/png", served.headers["content-type"] == "image/png")
    image = Image.open(io.BytesIO(served.content))
    check(
        "served crop pixel size matches approval",
        (image.width, image.height) == (420, 315),
        f"{image.width}x{image.height}",
    )

    # 5. a second, independent record keeps serving later on
    with open(SAMPLE, "rb") as fh:
        other = client.post(
            "/records",
            files={"file": ("other.png", fh, "image/png")},
            data={
                "keep_boxes": json.dumps(
                    {"boxes": [{"x": 10, "y": 10, "w": 100, "h": 80}]}
                ),
                "forbidden_boxes": json.dumps({"boxes": []}),
            },
        ).json()
    other_url = client.post(f"/records/{other['id']}/approvals").json()["crop"]["url"]
    check("second record link works", client.get(other_url).status_code == 200)

    # 6. replace the forbidden group so the approved crop becomes non-compliant
    edit = client.put(
        f"/records/{rid}/boxes/forbidden",
        json={"boxes": [{"x": 200, "y": 0, "w": 440, "h": 480}]},
    )
    check("forbidden group replaced (200)", edit.status_code == 200, edit.text)
    check(
        "non-compliant crop immediately revoked",
        token in edit.json()["revoked_crop_tokens"],
        str(edit.json().get("revoked_crop_tokens")),
    )
    stopped = client.get(url)
    check("stopped link returns 404", stopped.status_code == 404, stopped.text)
    check(
        "other record link still serves",
        client.get(other_url).status_code == 200,
    )

    # 7. reverting the boxes does NOT restore the link: re-approval required
    revert = client.put(
        f"/records/{rid}/boxes/forbidden", json={"boxes": FORBIDDEN}
    )
    check("forbidden group reverted", revert.status_code == 200, revert.text)
    check(
        "link stays stopped after revert",
        client.get(url).status_code == 404,
    )

    # 8. re-approval under the current rules restores the same link
    again = client.post(f"/records/{rid}/approvals")
    check("re-approval succeeds", again.status_code == 200, again.text)
    check(
        "re-approval reactivates the same token",
        again.json()["outcome"] == "reactivated"
        and again.json()["crop"]["token"] == token,
        again.json()["outcome"],
    )
    check("restored link serves again", client.get(url).status_code == 200)
    check("other link still unaffected", client.get(other_url).status_code == 200)

    # 9. no-solution case must be reported, not crash
    with open(SAMPLE, "rb") as fh:
        hopeless = client.post(
            "/records",
            files={"file": ("hopeless.png", fh, "image/png")},
            data={
                "keep_boxes": json.dumps(
                    {"boxes": [{"x": 0, "y": 0, "w": 80, "h": 60}]}
                ),
                # forbidden strip blocks every crop that contains the keep box
                "forbidden_boxes": json.dumps(
                    {"boxes": [{"x": 40, "y": 0, "w": 600, "h": 480}]}
                ),
            },
        ).json()
    no_sol = client.get(f"/records/{hopeless['id']}/recommendation")
    check(
        "no-solution reported with 422",
        no_sol.status_code == 422 and no_sol.json()["detail"]["code"] == "no_solution",
        no_sol.text,
    )
    no_approval = client.post(f"/records/{hopeless['id']}/approvals")
    check("approval also refuses no-solution case", no_approval.status_code == 422)

    # 10. replace the original with a padded, complete PNG export
    with open(SAMPLE, "rb") as fh:
        source = Image.open(fh).convert("RGB")
    new = Image.new("RGB", (source.width + 70, source.height + 50), (255, 255, 255))
    new.paste(source, (60, 40))
    nb = io.BytesIO()
    new.save(nb, format="PNG")

    served_before = client.get(url).content
    before_rgba = Image.open(io.BytesIO(served_before)).convert("RGBA")

    swapped = client.put(
        f"/records/{rid}/image",
        files={"file": ("re-export.png", nb.getvalue(), "image/png")},
        data={"offset_x": "60", "offset_y": "40"},
    )
    check("image replacement accepted (200)", swapped.status_code == 200, swapped.text)
    body = swapped.json()
    check("new canvas size stored", (body["width"], body["height"]) == (710, 530))
    check(
        "keep box translated by the offset",
        body["keep_boxes"] == [{"x": 100, "y": 100, "w": 280, "h": 300}],
        str(body["keep_boxes"]),
    )
    check(
        "forbidden boxes translated by the offset",
        body["forbidden_boxes"]
        == [
            {"x": 480, "y": 80, "w": 180, "h": 90},
            {"x": 480, "y": 420, "w": 180, "h": 80},
        ],
        str(body["forbidden_boxes"]),
    )
    moved = body["crops"][0]
    check(
        "crop box translated, token and status unchanged",
        moved["token"] == token
        and moved["status"] == "approved"
        and moved["box"] == {"x": 60, "y": 100, "w": 420, "h": 315},
        str(moved),
    )
    check("verified crop count reported", body["verified_crops"] == 1)

    served_after = client.get(url)
    check("same public link still serves", served_after.status_code == 200)
    after_rgba = Image.open(io.BytesIO(served_after.content)).convert("RGBA")
    check(
        "crop pixels are RGBA-identical after the swap",
        after_rgba.size == before_rgba.size
        and after_rgba.tobytes() == before_rgba.tobytes(),
        f"{after_rgba.size} vs {before_rgba.size}",
    )
    record_after = client.get(f"/records/{rid}").json()
    check(
        "record image endpoint returns the new export",
        Image.open(io.BytesIO(client.get(f"/records/{rid}/image").content)).size
        == (710, 530),
        record_after["filename"],
    )
    audit = client.get(f"/records/{rid}/replacements").json()
    check(
        "replacement audit recorded",
        len(audit) == 1 and audit[0]["offset"] == {"x": 60, "y": 40},
        str(audit),
    )

    # 11. a wrong offset (claiming the old image sits elsewhere) must fail and
    #     leave image, annotations and links untouched
    mismatched = Image.new("RGB", (720, 540), (0, 0, 0))
    mismatched.paste(new, (10, 10))
    mb = io.BytesIO()
    mismatched.save(mb, format="PNG")
    rejected = client.put(
        f"/records/{rid}/image",
        files={"file": ("bad.png", mb.getvalue(), "image/png")},
        data={"offset_x": "0", "offset_y": "0"},
    )
    check(
        "wrong offset refused with a reason",
        rejected.status_code == 422
        and rejected.json()["detail"]["code"] == "crop_pixels_changed",
        rejected.text,
    )
    still = client.get(url)
    still_rgba = Image.open(io.BytesIO(still.content)).convert("RGBA")
    check(
        "refused replacement left the crop untouched",
        still.status_code == 200 and still_rgba.tobytes() == before_rgba.tobytes(),
    )
    still_record = client.get(f"/records/{rid}").json()
    check(
        "refused replacement left image and boxes untouched",
        (still_record["width"], still_record["height"]) == (710, 530)
        and still_record["keep_boxes"] == body["keep_boxes"]
        and len(client.get(f"/records/{rid}/replacements").json()) == 1,
    )

    # 12. an approval issued after the swap uses the translated coordinates
    later = client.post(f"/records/{rid}/approvals")
    check("approval after swap uses new coordinates", later.status_code == 200, later.text)
    later_crop = later.json()["crop"]
    check(
        "post-swap approval framed within the new canvas",
        later_crop["box"]["x"] + later_crop["box"]["w"] <= 710
        and later_crop["box"]["y"] + later_crop["box"]["h"] <= 530,
        str(later_crop["box"]),
    )
    check(
        "post-swap approval and old token both serve",
        client.get(later_crop["url"]).status_code == 200
        and client.get(url).status_code == 200,
    )

    print(f"\n{len(passed)} passed, {len(failed)} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
