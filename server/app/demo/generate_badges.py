"""Generate the demo kit's fictional conference badges (app/demo/badges/*.jpg).

Fictional people and companies only (app/demo/data.py BADGES); emails use the reserved
`.example` TLD. Same approach as eval/generate_images.py: Pillow and DejaVu fonts in a throwaway
container, so neither is an app dependency. Run from server/:
  docker run --rm -v "$PWD":/w -w /w python:3.15-slim sh -c \
    "apt-get update -qq && apt-get install -y -qq fonts-dejavu-core >/dev/null && \
     pip install -q pillow && python -m app.demo.generate_badges"
"""

import random
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

from app.demo.data import BADGES

OUT = Path(__file__).resolve().parent / "badges"

_FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
_FONT_B = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"

W, H = 640, 960
HEADER = (20, 40, 70)
ROLE_COLORS = {
    "ATTENDEE": (46, 125, 220),
    "SPEAKER": (221, 64, 120),
    "VIP": (230, 160, 30),
    "PRESS": (40, 160, 110),
}


def font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    try:
        return ImageFont.truetype(_FONT_B if bold else _FONT, size)
    except OSError:
        return ImageFont.load_default()


def fit(d: ImageDraw.ImageDraw, text: str, size: int, bold: bool, width: int):
    """The largest font at or below `size` that fits `text` in `width` pixels."""
    while size > 14 and d.textlength(text, font=font(size, bold)) > width:
        size -= 2
    return font(size, bold)


def center(d: ImageDraw.ImageDraw, y: int, text: str, f, fill) -> None:
    d.text(((W - d.textlength(text, font=f)) / 2, y), text, fill=fill, font=f)


def badge(first: str, last: str, title: str, company: str, email: str | None, role: str):
    card = Image.new("RGB", (W, H), (252, 252, 250))
    d = ImageDraw.Draw(card)
    # Event header band, with the lanyard slot punched through it.
    d.rectangle([0, 0, W, 230], fill=HEADER)
    d.rounded_rectangle([W / 2 - 70, 30, W / 2 + 70, 52], radius=11, fill=(200, 200, 205))
    center(d, 92, "HARBORCONF 2026", font(46, True), (255, 255, 255))
    center(d, 158, "San Francisco  ·  October 2026", font(24), (170, 180, 230))
    # Attendee details.
    inner = W - 80
    center(d, 300, first, fit(d, first, 92, True, inner), (15, 15, 30))
    center(d, 410, last, fit(d, last, 64, True, inner), (15, 15, 30))
    center(d, 520, title, fit(d, title, 32, False, inner), (70, 70, 85))
    center(d, 575, company, fit(d, company, 40, True, inner), (25, 25, 60))
    if email:
        center(d, 650, email, fit(d, email, 26, False, inner), (70, 70, 85))
    # Role band.
    d.rectangle([0, H - 170, W, H], fill=ROLE_COLORS[role])
    center(d, H - 120, role, font(64, True), (255, 255, 255))
    return card


def photograph(card: Image.Image, rng: random.Random) -> Image.Image:
    """Lay the badge on a table at a slight angle, the way a rep's photo looks."""
    table = Image.new("RGB", (900, 1200), (rng.randint(150, 175), rng.randint(130, 150), 115))
    mask = Image.new("L", card.size, 255)
    angle = rng.uniform(-6, 6)
    tilted = card.rotate(angle, expand=True, resample=Image.BICUBIC, fillcolor=(0, 0, 0))
    tilted_mask = mask.rotate(angle, expand=True)
    shadow = Image.new("RGB", tilted.size, (60, 50, 40))
    x, y = (900 - tilted.width) // 2, (1200 - tilted.height) // 2
    table.paste(shadow, (x + 12, y + 14), tilted_mask.filter(ImageFilter.GaussianBlur(8)))
    table.paste(tilted, (x, y), tilted_mask)
    return table.filter(ImageFilter.GaussianBlur(0.6))


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    rng = random.Random(2026)
    for file, first, last, title, company, email, role in BADGES:
        img = photograph(badge(first, last, title, company, email, role), rng)
        img.save(OUT / file, "JPEG", quality=82, optimize=True)
        print(f"wrote {OUT / file} ({(OUT / file).stat().st_size // 1024} KB)")


if __name__ == "__main__":
    main()
