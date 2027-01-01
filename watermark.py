"""Apply crisp corner text watermarks to DB photos using Pillow."""

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps

POSITIONS = ("bottom-right", "bottom-left", "top-right", "top-left", "center")
DEFAULT_TEXT = "@FreeDish1"
DEFAULT_POSITION = "bottom-right"


def _load_font(size):
    for font_path in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    ):
        if Path(font_path).is_file():
            try:
                return ImageFont.truetype(font_path, size=size)
            except OSError:
                pass
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def normalize_config(raw):
    if not isinstance(raw, dict):
        return {"enabled": False, "text": DEFAULT_TEXT, "position": DEFAULT_POSITION}
    text = str(raw.get("text") or "").strip()[:40]
    pos = str(raw.get("position") or DEFAULT_POSITION).strip().lower()
    if pos not in POSITIONS:
        pos = DEFAULT_POSITION
    return {
        "enabled": bool(raw.get("enabled") and text),
        "text": text or DEFAULT_TEXT,
        "position": pos,
    }


def apply_text_watermark(image_path, text, position=DEFAULT_POSITION):
    """Draw a semi-transparent promotional pill watermark on image_path in place."""
    text = (text or "").strip()[:40]
    if not text:
        return image_path
    if position not in POSITIONS:
        position = DEFAULT_POSITION

    path = Path(image_path)
    with Image.open(path) as raw_img:
        transposed = ImageOps.exif_transpose(raw_img)
        fmt = (raw_img.format or "").upper()
        base = transposed.convert("RGBA")
        w, h = base.size
        if w < 80 or h < 80:
            return image_path

        font_size = max(16, min(72, int(min(w, h) * 0.045)))
        overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)
        while True:
            font = _load_font(font_size)
            bbox = draw.textbbox((0, 0), text, font=font)
            tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
            pad_x = max(6, int(font_size * 0.55))
            pad_y = max(4, int(font_size * 0.30))
            box_w = tw + pad_x * 2
            box_h = th + pad_y * 2
            if box_w <= w - 12 or font_size <= 10:
                break
            font_size = max(10, font_size - 2)
        margin = max(12, int(min(w, h) * 0.03))

        if position == "top-left":
            x0, y0 = margin, margin
        elif position == "top-right":
            x0, y0 = w - box_w - margin, margin
        elif position == "bottom-left":
            x0, y0 = margin, h - box_h - margin
        elif position == "center":
            x0, y0 = (w - box_w) // 2, (h - box_h) // 2
        else:
            x0, y0 = w - box_w - margin, h - box_h - margin

        x0 = max(4, min(x0, w - box_w - 4))
        y0 = max(4, min(y0, h - box_h - 4))
        x1, y1 = min(w - 4, x0 + box_w), min(h - 4, y0 + box_h)
        radius = max(6, int(box_h * 0.35))

        draw.rounded_rectangle(
            [x0, y0, x1, y1],
            radius=radius,
            fill=(10, 12, 20, 155),
            outline=(255, 255, 255, 85),
            width=max(1, font_size // 18),
        )
        tx = x0 + pad_x - bbox[0]
        ty = y0 + pad_y - bbox[1]
        draw.text((tx, ty), text, font=font, fill=(255, 255, 255, 240))

        merged = Image.alpha_composite(base, overlay)
        suffix = path.suffix.lower()
        if fmt == "PNG" or suffix == ".png":
            merged.save(path, format="PNG", optimize=True)
        elif fmt == "WEBP" or suffix == ".webp":
            merged.save(path, format="WEBP", quality=92)
        else:
            merged.convert("RGB").save(path, format="JPEG", quality=92, optimize=True)
    return str(path)
