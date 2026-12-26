"""Wycinek strony gazetki z ofertą — żeby samemu sprawdzić cenę odczytaną przez OCR."""
import io
from pathlib import Path
from typing import Optional

from extractor.photo_cut import SIZE as THUMB_SIZE
from models import ProductDeal
from scrapers.thumbs import page_path, thumb_path

# Margines wokół oferty (ułamek strony): widać sąsiednie napisy, np. "z kartą" czy "przy zakupie 2 szt."
PAD = 0.03
MAX_WIDTH = 760


def page_image(deal: ProductDeal) -> Optional[Path]:
    """Obraz strony gazetki z tą ofertą (z cache sync), albo None."""
    return page_path(deal)


def thumb_jpeg(deal: ProductDeal) -> Optional[bytes]:
    """Kwadratowe zdjęcie produktu: wycięte przy sync, a gdy pliku brak — prostokąt ze strony na białym tle."""
    if not deal.thumb_box:
        return None
    ready = thumb_path(deal)
    if ready.is_file():
        return ready.read_bytes()
    page = page_path(deal)
    if page is None:
        return None
    from PIL import Image

    x, y, w, h = (float(v) for v in deal.thumb_box.split(","))
    if w <= 0 or h <= 0:
        return None
    with Image.open(page) as im:
        crop = im.crop((int(x * im.width), int(y * im.height), round((x + w) * im.width), round((y + h) * im.height))).convert("RGB")
    crop.thumbnail((THUMB_SIZE, THUMB_SIZE))
    out = Image.new("RGB", (THUMB_SIZE, THUMB_SIZE), "white")
    out.paste(crop, ((THUMB_SIZE - crop.width) // 2, (THUMB_SIZE - crop.height) // 2))
    buf = io.BytesIO()
    out.save(buf, "JPEG", quality=82)
    return buf.getvalue()


def crop_jpeg(path: Path, box: str, max_width: int = MAX_WIDTH) -> bytes:
    """Wycina prostokąt 'x,y,w,h' (ułamki strony) z marginesem i zwraca JPEG."""
    from PIL import Image

    x, y, w, h = (float(v) for v in box.split(","))
    with Image.open(path) as im:
        width, height = im.size
        left, top = max(0.0, x - PAD) * width, max(0.0, y - PAD) * height
        right, bottom = min(1.0, x + w + PAD) * width, min(1.0, y + h + PAD) * height
        crop = im.crop((int(left), int(top), int(right), int(bottom))).convert("RGB")
    if crop.width > max_width:
        crop = crop.resize((max_width, max(1, round(crop.height * max_width / crop.width))))
    buf = io.BytesIO()
    crop.save(buf, "JPEG", quality=85)
    return buf.getvalue()
