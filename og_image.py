"""Branded PNG fallback for part-page social previews.

The image proxy can return an SVG placeholder when no verified product photo is
available. Social networks generally do not accept SVG, so this module renders a
1200x630 PNG with the part name, category and estimated price.
"""
import io
import os

from PIL import Image, ImageDraw, ImageFont

BG = (15, 23, 42)
CARD = (30, 41, 59)
TEXT = (241, 245, 249)
MUTED = (167, 180, 200)
ACCENT = (96, 165, 250)
GREEN = (34, 197, 94)


def _font(size, bold=False):
    names = [
        "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf",
        "Arial Bold.ttf" if bold else "Arial.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold
        else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf" if bold
        else "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts",
                     "arialbd.ttf" if bold else "arial.ttf"),
    ]
    for name in names:
        try:
            return ImageFont.truetype(name, size)
        except Exception:
            continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _wrap(draw, text, font, max_width):
    words = text.split()
    lines, current = [], ""
    for word in words:
        candidate = (current + " " + word).strip()
        if draw.textlength(candidate, font=font) <= max_width or not current:
            current = candidate
        else:
            lines.append(current)
            current = word
    if current:
        lines.append(current)
    return lines


def render(name, category, price=None, symbol="$", site_host=None):
    image = Image.new("RGB", (1200, 630), BG)
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, 1200, 12), fill=ACCENT)
    draw.rounded_rectangle((64, 72, 1136, 558), radius=24, fill=CARD, outline=(51, 65, 85), width=2)

    draw.text((100, 108), "PC PARTS DEAL FINDER", font=_font(26, True), fill=ACCENT)
    draw.text((100, 154), str(category or "PC part").upper(), font=_font(22, True), fill=MUTED)

    title_font = _font(64, True)
    lines = _wrap(draw, str(name or "PC part"), title_font, 980)[:3]
    y = 205
    for line in lines:
        draw.text((100, y), line, font=title_font, fill=TEXT)
        y += 76

    y = min(max(y + 20, 410), 440)
    if price is not None:
        draw.text((100, y), "Estimated price", font=_font(24), fill=MUTED)
        draw.text((100, y + 34), f"{symbol}{price:,.2f}", font=_font(68, True), fill=GREEN)
    else:
        draw.text((100, y), "Price estimate unavailable", font=_font(38, True), fill=MUTED)

    draw.text((100, 585), "Specs · price history · alternatives · retailer links",
              font=_font(22), fill=MUTED)
    draw.text((820, 585), site_host or "pc-parts-an-deals.foo",
              font=_font(20), fill=MUTED)

    output = io.BytesIO()
    image.save(output, format="PNG", optimize=True)
    return output.getvalue()
