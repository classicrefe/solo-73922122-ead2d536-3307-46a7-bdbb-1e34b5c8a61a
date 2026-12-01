"""Generate a sample archival PNG for manual end-to-end checks.

The 640x480 picture contains:
* an "exhibit" rectangle on the left, keep box (40, 60, 280, 300),
* a name panel (top-right) and a contact panel (bottom-right) acting as the
  forbidden boxes that the crop must not show.

The largest compliant 4:3 crop is (0, 60, 420, 315): it ends exactly on the
left edge of the right-hand panels, so edge-touching keeps them out of frame.
"""

from __future__ import annotations

import argparse
import io

from PIL import Image, ImageDraw

WIDTH, HEIGHT = 640, 480
KEEP = (40, 60, 320, 360)          # x0, y0, x1, y1 -> 280x300
NAME = (420, 40, 600, 130)         # 180x90
CONTACT = (420, 380, 600, 460)     # 180x80


def build() -> bytes:
    image = Image.new("RGB", (WIDTH, HEIGHT), (235, 230, 215))
    draw = ImageDraw.Draw(image)

    # Exhibit
    draw.rectangle(KEEP, fill=(60, 90, 140), outline=(20, 30, 60), width=3)
    draw.rectangle((90, 130, 270, 290), fill=(150, 180, 220))
    draw.ellipse((130, 170, 230, 270), fill=(210, 190, 120))

    # Name panel
    draw.rectangle(NAME, fill=(210, 210, 210), outline=(80, 80, 80), width=2)
    draw.line((432, 66, 588, 66), fill=(70, 70, 70), width=4)
    draw.line((432, 96, 550, 96), fill=(70, 70, 70), width=4)

    # Contact panel
    draw.rectangle(CONTACT, fill=(210, 210, 210), outline=(80, 80, 80), width=2)
    for i in range(3):
        draw.line((432, 398 + i * 20, 588, 398 + i * 20), fill=(70, 70, 70), width=3)

    draw.rectangle((0, 0, WIDTH - 1, HEIGHT - 1), outline=(40, 40, 40), width=2)

    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("out", help="output PNG path")
    args = parser.parse_args()
    with open(args.out, "wb") as fh:
        fh.write(build())
    print(f"wrote {args.out} ({WIDTH}x{HEIGHT} PNG)")
