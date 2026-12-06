"""Generate the synthetic badge/business-card eval corpus (no real PII — all fake data).

Produces:
  server/eval/images/<id>.jpg        — the 12 eval images
  server/eval/ground_truth.json      — expected extraction per image (the eval's answer key)
  ios/App/Resources/SampleBadges/sample_badge.jpg — the bundled badge the iOS fake
                                                     capture source "photographs" in tests/sim

Run via Docker (keeps the host clean):
  docker run --rm -v "$PWD":/w -w /w python:3.15-slim sh -c \
    "apt-get update -qq && apt-get install -y -qq fonts-dejavu-core >/dev/null && \
     pip install -q pillow && python eval/generate_images.py"
"""

import json
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "server" / "eval" / "images"
SAMPLE = ROOT / "ios" / "App" / "Resources" / "SampleBadges"
OUT.mkdir(parents=True, exist_ok=True)
SAMPLE.mkdir(parents=True, exist_ok=True)

_FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
_FONT_B = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"


def font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    try:
        return ImageFont.truetype(_FONT_B if bold else _FONT, size)
    except OSError:
        return ImageFont.load_default()


# Each line: (text, size, bold). A blank ("",) line is vertical spacing.
def render_card(lines, w=1000, h=600, bg=(250, 250, 248), fg=(20, 20, 30), pad=70):
    img = Image.new("RGB", (w, h), bg)
    d = ImageDraw.Draw(img)
    y = pad
    for text, size, bold in lines:
        if not text:
            y += size
            continue
        f = font(size, bold)
        d.text((pad, y), text, fill=fg, font=f)
        y += size + 14
    return img


def centered(lines, w=1000, h=600, bg=(15, 30, 70), fg=(255, 255, 255)):
    img = Image.new("RGB", (w, h), bg)
    d = ImageDraw.Draw(img)
    total = sum(s + 18 for _, s, _ in lines)
    y = (h - total) // 2
    for text, size, bold in lines:
        f = font(size, bold)
        tw = d.textlength(text, font=f)
        d.text(((w - tw) / 2, y), text, fill=fg, font=f)
        y += size + 18
    return img


# (id, kind, expect_needs_review, ground_truth, builder)
SPECS = []


def spec(id, kind, needs_review, truth, builder):
    SPECS.append((id, kind, needs_review, truth, builder))


spec("img01_clean_card_full", "business_card", False,
     {"email": "dana.whitfield@acme-robotics.example", "first_name": "Dana", "last_name": "Whitfield",
      "company": "Acme Robotics, Inc.", "job_title": "VP of Engineering", "country": "United States",
      "phone": "+14155550142"},
     lambda: render_card([
         ("Acme Robotics, Inc.", 40, True), ("", 20, False),
         ("Dana Whitfield", 52, True), ("VP of Engineering", 34, False), ("", 16, False),
         ("dana.whitfield@acme-robotics.example", 30, False),
         ("+1 (415) 555-0142", 30, False), ("San Francisco, United States", 30, False),
     ]))

spec("img02_clean_badge_horizontal", "badge", False,
     {"email": "priya.nair@northwind.example", "first_name": "Priya", "last_name": "Nair",
      "company": "Northwind Labs", "job_title": "Staff Security Engineer", "country": None, "phone": None},
     lambda: centered([
         ("DEVWORLD 2026", 34, True), ("", 24, False),
         ("Priya Nair", 64, True), ("Staff Security Engineer", 36, False),
         ("Northwind Labs", 40, True), ("priya.nair@northwind.example", 30, False),
     ]))

spec("img03_vertical_badge", "badge", False,
     {"email": "tomas.eklund@cloudbyte.example", "first_name": "Tomas", "last_name": "Eklund",
      "company": "CloudByte AB", "job_title": "Platform Lead", "country": None, "phone": None},
     lambda: centered([
         ("Reg #A4F92C81", 26, False), ("", 30, False),
         ("Tomas", 60, True), ("Eklund", 60, True), ("", 20, False),
         ("CloudByte AB", 38, True), ("Platform Lead", 32, False),
         ("tomas.eklund@cloudbyte.example", 28, False),
     ], w=600, h=1000).rotate(90, expand=True))

spec("img04_name_with_accents", "business_card", False,
     {"email": "beatriz.munoz@grupotera.example", "first_name": "Beatriz", "last_name": "Muñoz",
      "company": "Grupo Terra S.A.", "job_title": "Directora de Producto", "country": "España",
      "phone": "+34600555014"},
     lambda: render_card([
         ("Beatriz Muñoz", 52, True), ("Directora de Producto", 34, False),
         ("Grupo Terra S.A.", 38, True), ("", 12, False),
         ("beatriz.munoz@grupotera.example", 30, False),
         ("+34 600 555 014", 30, False), ("Madrid, España", 30, False),
     ]))

spec("img05_all_caps_card", "business_card", False,
     {"email": "marcus.reinholt@heliospay.example", "first_name": "Marcus", "last_name": "Reinholt",
      "company": "HELIOS PAYMENTS GMBH", "job_title": "CHIEF TECHNOLOGY OFFICER", "country": "GERMANY",
      "phone": None},
     lambda: render_card([
         ("HELIOS PAYMENTS GMBH", 38, True), ("", 24, False),
         ("MARCUS REINHOLT", 48, True), ("CHIEF TECHNOLOGY OFFICER", 30, False), ("", 16, False),
         ("MARCUS.REINHOLT@HELIOSPAY.EXAMPLE", 26, False), ("BERLIN, GERMANY", 28, False),
     ]))

spec("img06_dense_multi_contact", "business_card", False,
     {"email": "wei.chen@meridiandata.example", "first_name": "Wei", "last_name": "Chen",
      "company": "Meridian Data Co.", "job_title": "Solutions Architect", "country": "USA",
      "phone": "+12065550188"},
     lambda: render_card([
         ("Wei Chen", 50, True), ("Solutions Architect", 32, False),
         ("Meridian Data Co.", 38, True), ("", 12, False),
         ("Direct: +1 206 555 0188", 28, False), ("Main: +1 206 555 0100", 28, False),
         ("wei.chen@meridiandata.example", 28, False), ("support@meridiandata.example", 28, False),
         ("Seattle, USA", 28, False),
     ]))

spec("img07_missing_email_badge", "badge", True,
     {"email": None, "first_name": "Fatima", "last_name": "Al-Sayed", "company": "Zenith Telecom",
      "job_title": "Head of Infrastructure", "country": None, "phone": None},
     lambda: centered([
         ("CLOUD SUMMIT 2026", 34, True), ("", 24, False),
         ("Fatima Al-Sayed", 60, True), ("Head of Infrastructure", 34, False),
         ("Zenith Telecom", 40, True),
     ]))

spec("img08_invalid_email_card", "business_card", True,
     {"email": None, "first_name": "Greg", "last_name": "Sandoval", "company": "Pinnacle Software",
      "job_title": "Account Executive", "country": None, "phone": "+13125550170"},
     lambda: render_card([
         ("Greg Sandoval", 52, True), ("Account Executive", 34, False),
         ("Pinnacle Software", 38, True), ("", 12, False),
         ("greg.sandoval(at)pinnacle-sw", 30, False), ("+1 312 555 0170", 30, False),
     ]))

spec("img09_no_lastname_company_only", "badge", True,
     {"email": "info@orbitalsec.example", "first_name": None, "last_name": None,
      "company": "Orbital Security", "job_title": None, "country": None, "phone": None},
     lambda: centered([
         ("RSAC EXPO", 34, True), ("", 30, False),
         ("Visit us!", 48, True), ("Orbital Security", 44, True),
         ("info@orbitalsec.example", 30, False),
     ]))

spec("img10_sponsor_logo", "non_badge", True,
     {"email": None, "first_name": None, "last_name": None, "company": "VERTEX CLOUD",
      "job_title": None, "country": None, "phone": None},
     lambda: centered([("VERTEX CLOUD", 90, True), ("", 30, False), ("Platinum Sponsor", 36, False)],
                      bg=(30, 60, 120)))

spec("img11_blurry_low_confidence", "degraded", True,
     {"email": "lena.vogt@stratos.example", "first_name": "Lena", "last_name": "Vogt",
      "company": "Stratos Analytics", "job_title": "Data Engineer", "country": None, "phone": None},
     lambda: render_card([
         ("Lena Vogt", 50, True), ("Data Engineer", 32, False),
         ("Stratos Analytics", 38, True), ("lena.vogt@stratos.example", 30, False),
     ], bg=(210, 210, 205), fg=(120, 120, 125)).filter(ImageFilter.GaussianBlur(5)))

spec("img12_non_badge_object", "non_badge", True,
     {"email": None, "first_name": None, "last_name": None, "company": None,
      "job_title": None, "country": None, "phone": None},
     None)  # built specially below


def build_mug() -> Image.Image:
    img = Image.new("RGB", (1000, 700), (200, 195, 185))
    d = ImageDraw.Draw(img)
    d.rectangle([0, 480, 1000, 700], fill=(150, 130, 110))  # table
    d.rounded_rectangle([360, 250, 640, 520], radius=30, fill=(225, 235, 245), outline=(120, 130, 140), width=6)
    d.ellipse([360, 230, 640, 300], fill=(245, 250, 255), outline=(120, 130, 140), width=6)
    d.arc([620, 320, 720, 460], start=300, end=60, fill=(120, 130, 140), width=18)  # handle
    return img


def main():
    truth = {}
    for id, kind, needs_review, gt, builder in SPECS:
        img = build_mug() if builder is None else builder()
        img = img.convert("RGB")
        img.save(OUT / f"{id}.jpg", "JPEG", quality=88)
        truth[id] = {"kind": kind, "expect_needs_review": needs_review, "ground_truth": gt}
    (OUT.parent / "ground_truth.json").write_text(json.dumps(truth, indent=2, ensure_ascii=False))

    # Bundled sample badge for the iOS fake capture source — matches FakeAPI's canned result
    # (Ada Lovelace / Analytical Engines) so the simulated capture→extract demo is coherent.
    centered([
        ("SCANME DEMO 2026", 34, True), ("", 24, False),
        ("Ada Lovelace", 64, True), ("Chief Mathematician", 36, False),
        ("Analytical Engines", 40, True), ("ada@analyticalengines.example", 28, False),
    ]).convert("RGB").save(SAMPLE / "sample_badge.jpg", "JPEG", quality=88)

    print(f"wrote {len(SPECS)} eval images to {OUT}")
    print(f"wrote ground truth to {OUT.parent / 'ground_truth.json'}")
    print(f"wrote sample badge to {SAMPLE / 'sample_badge.jpg'}")


if __name__ == "__main__":
    main()
