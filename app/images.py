"""PNG decoding and crop rendering on top of Pillow."""

from __future__ import annotations

import io

from PIL import Image


class ImageError(ValueError):
    """Raised when an upload is not a valid PNG."""


def load_png(data: bytes) -> Image.Image:
    if not data:
        raise ImageError("uploaded file is empty")
    try:
        image = Image.open(io.BytesIO(data))
        image.load()
    except Exception as exc:  # Pillow raises a variety of decoder errors
        raise ImageError("uploaded file is not a readable image") from exc
    if image.format != "PNG":
        raise ImageError(f"only PNG images are supported (got {image.format})")
    return image


def png_dimensions(data: bytes) -> tuple[int, int]:
    image = load_png(data)
    return image.width, image.height


def crop_to_png(data: bytes, box: dict[str, int]) -> bytes:
    """Render ``box`` out of the stored PNG and return PNG bytes."""
    image = load_png(data)
    cropped = image.crop(
        (box["x"], box["y"], box["x"] + box["w"], box["y"] + box["h"])
    )
    out = io.BytesIO()
    cropped.save(out, format="PNG")
    return out.getvalue()
