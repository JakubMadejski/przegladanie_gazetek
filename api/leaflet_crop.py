"""Wycinek strony gazetki z ofertą — żeby samemu sprawdzić cenę odczytaną przez OCR."""
import io
from pathlib import Path
from typing import Optional

from models import ProductDeal
from scrapers.common import LEAFLETS_DIR, slugify

# Margines wokół oferty (ułamek strony): widać sąsiednie napisy, np. "z kartą" czy "przy zakupie 2 szt."
PAD = 0.03
MAX_WIDTH = 760


def page_image(deal: ProductDeal) -> Optional[Path]:
    """Obraz strony gazetki z tą ofertą (z cache sync), albo None."""
    if not deal.page_number:
        return None
    folder = LEAFLETS_DIR / slugify(deal.store.value) / slugify(deal.leaflet_id)
    pages = [p for p in folder.glob(f"page-{deal.page_number:03d}[-.]*") if p.suffix not in (".json", ".part")]
    return max(pages, key=lambda p: p.stat().st_mtime) if pages else None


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
