"""Miniaturki ofert: przy sync wycinamy zdjęcia produktów ze stron gazetek i zapisujemy małe JPEG-i.

Leżą w data/leaflets/<sklep>/<gazetka>/thumbs/ i znikają razem z gazetką. Obok jest zapisany wynik każdej strony
(page-007.json), więc kolejny sync tej samej gazetki niczego nie liczy od nowa.
"""
import hashlib
import json
import logging
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

from extractor.ocr import OcrLine, ocr_image, ocr_region
from extractor.product_photo import GRID, VERSION, Offer, PagePhotos, available, brands_of, image_labels, words_of
from models import ProductDeal, StoreName
from .common import LEAFLETS_DIR, folder_name, slugify

log = logging.getLogger(__name__)

Pin = Tuple[float, float]
WORKERS = 6
# Stały układ strony: w Stokrotce zdjęcie stoi między nazwą a ceną, w Lidlu na prawo od opisu, w Aldi nigdy pod nim
PLACES = {StoreName.STOKROTKA: "inside", StoreName.LIDL: "right", StoreName.ALDI: "above"}
# Sklepy, w których za dużo zdjęć byłoby cudzych: zostaje emoji
SWITCHED_OFF = set()


def leaflet_folder(deal: ProductDeal) -> Path:
    return LEAFLETS_DIR / slugify(deal.store.value) / folder_name(deal.leaflet_id)


def page_path(deal: ProductDeal) -> Optional[Path]:
    """Obraz strony gazetki z tą ofertą (z cache sync), albo None."""
    if not deal.page_number:
        return None
    pages = [p for p in leaflet_folder(deal).glob(f"page-{deal.page_number:03d}[-.]*") if p.suffix not in (".json", ".part")]
    return max(pages, key=lambda p: p.stat().st_mtime) if pages else None


def thumb_path(deal: ProductDeal) -> Path:
    """Plik miniaturki; nazwa to skrót id, więc nic z zewnątrz nie trafia do ścieżki."""
    return leaflet_folder(deal) / "thumbs" / (hashlib.sha1(deal.id.encode()).hexdigest()[:16] + ".jpg")


def pin_hint(point: Pin) -> str:
    """Pinezka Dino na zdjęciu produktu, zapisana w thumb_box do czasu, aż add_thumbs() policzy prostokąt."""
    return f"{point[0]:.4f},{point[1]:.4f},0,0"


def _pin(deal: ProductDeal) -> Optional[Pin]:
    if not deal.thumb_box or not deal.thumb_box.endswith(",0,0"):
        return None
    x, y = (float(v) for v in deal.thumb_box.split(",")[:2])
    return x, y


def drop_pins(deals: List[ProductDeal]) -> None:
    for d in deals:
        if _pin(d):
            d.thumb_box = None


def _is_pin_box(deal: ProductDeal) -> bool:
    """Prostokąt wokół pinezki (Dino bez odczytanego opisu) nie jest miejscem opisu."""
    return deal.store == StoreName.DINO and bool(deal.source_box) and deal.source_box.endswith(",0.3200,0.2200")


def add_thumbs(deals: List[ProductDeal], known_names: Iterable[str] = ()) -> int:
    """Uzupełnia thumb_box ofert i zapisuje miniaturki; zwraca liczbę ofert ze zdjęciem. Nigdy nie przerywa sync.

    known_names: nazwy ofert z bazy (także innych sklepów) — po markach widać, że na zdjęciu jest coś innego.
    """
    pages: Dict[Tuple[StoreName, str, int], List[ProductDeal]] = defaultdict(list)
    names = [*known_names, *(d.name for d in deals)]
    vocabulary, brands = words_of(names), brands_of(names)
    for d in deals:
        if d.page_number and d.store not in SWITCHED_OFF:
            pages[(d.store, d.leaflet_id, d.page_number)].append(d)
    folders: Dict[Path, set] = defaultdict(set)

    def work(mine: List[ProductDeal]) -> None:
        try:
            _page_thumbs(mine, vocabulary, brands)
        except Exception as e:                       # miniaturka to ozdoba: bez niej jest emoji
            log.warning("Miniaturki %s, strona %s: %s", mine[0].leaflet_id, mine[0].page_number, e)
            for d in mine:
                d.thumb_box = None

    available()                                      # wczytuje Vision, zanim ruszą wątki
    # Vision i Pillow liczą poza Pythonem, więc wątki naprawdę przyspieszają
    with ThreadPoolExecutor(WORKERS) as pool:
        list(pool.map(work, pages.values()))
    for mine in pages.values():
        folders[leaflet_folder(mine[0]) / "thumbs"] |= {thumb_path(d).name for d in mine if d.thumb_box}
    for d in deals:
        if d.store in SWITCHED_OFF:
            d.thumb_box = None
    drop_pins(deals)
    for folder, names in folders.items():            # miniaturki ofert, których już nie ma
        for f in folder.glob("*.jpg"):
            if f.name not in names:
                f.unlink()
    return sum(bool(d.thumb_box) for d in deals)


def _page_thumbs(deals: List[ProductDeal], vocabulary: set, brands: set) -> None:
    image = page_path(deals[0])
    pins = {d.id: p for d in deals for p in [_pin(d)] if p}
    for d in deals:
        d.thumb_box = None
    if image is None:
        return
    record = leaflet_folder(deals[0]) / "thumbs" / f"page-{deals[0].page_number:03d}.json"
    saved = _load(record)
    if saved.get("image") == image.name:             # oferta zachowana z poprzedniego sync nie ma już pinezki
        pins = {**{i: tuple(p) for i, p in saved.get("pins", {}).items()}, **pins}
    pins = {d.id: pins[d.id] for d in deals if d.id in pins}
    asked = sorted([d.id, d.name, d.source_box or "", *map(str, pins.get(d.id, ()))] for d in deals)
    key = hashlib.sha1(json.dumps([VERSION, image.name, asked]).encode()).hexdigest()
    boxes = saved.get("boxes", {}) if saved.get("key") == key else None
    if boxes is None or any(d.id in boxes and not thumb_path(d).exists() for d in deals):
        if available():
            boxes = _find(image, deals, pins, vocabulary, brands)
            record.parent.mkdir(exist_ok=True)
            record.write_text(json.dumps({"key": key, "image": image.name, "pins": pins, "boxes": boxes}), encoding="utf-8")
        else:                                        # serwer bez Vision: zostają miniaturki policzone wcześniej na Macu
            old = saved.get("boxes", {}) if saved.get("image") == image.name else {}
            boxes = {d.id: old[d.id] for d in deals if d.id in old and thumb_path(d).exists()}
    for d in deals:
        d.thumb_box = boxes.get(d.id)


def _read_closer(image: Path, box: Tuple[int, int, int, int], scale: int = 3) -> List[OcrLine]:
    """Napisy z powiększonego wycinka, we współrzędnych strony; bez nich zostaje pierwszy odczyt."""
    try:
        lines = ocr_region(image, box, scale)
    except Exception as e:
        log.debug("Miniaturki, odczyt wycinka %s: %s", image.name, e)
        return []
    return [OcrLine(x=box[0] + l.x // scale, y=box[1] + l.y // scale, w=l.w // scale, h=l.h // scale, text=l.text, conf=l.conf)
            for l in lines]


def _labels(picture) -> Dict[str, float]:
    try:
        return image_labels(picture)
    except Exception as e:
        log.debug("Miniaturki, rozpoznawanie: %s", e)
        return {}


def _load(record: Path) -> dict:
    try:
        return json.loads(record.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _picture(photos: PagePhotos, key: str):
    """Ładnie wycięty produkt; błąd przy jednym nie zabiera zdjęć całej stronie."""
    try:
        return photos.portrait(key)
    except Exception as e:
        log.warning("Miniaturka %s: %s", key, e)
        return photos.cutout(photos.photos[key].blob)


def _find(image: Path, deals: List[ProductDeal], pins: Dict[str, Pin], vocabulary: set, brands: set) -> Dict[str, str]:
    from PIL import Image

    page = ocr_image(image)
    height = max(1, round(page.height * GRID / page.width))

    def offer(d: ProductDeal) -> Offer:
        box = None
        if d.source_box and not _is_pin_box(d):
            x, y, w, h = (float(v) for v in d.source_box.split(","))
            box = (x * GRID, y * height, (x + w) * GRID, (y + h) * height)
        pin = pins.get(d.id)
        return Offer(d.id, d.name, box, (pin[0] * GRID, pin[1] * height) if pin else None, d.raw_text or "", d.promo_price,
                     place=PLACES.get(d.store))

    with Image.open(image) as im:
        photos = PagePhotos(im.convert("RGB"), page, [offer(d) for d in deals], vocabulary=vocabulary, brands=brands,
                            read=lambda box: _read_closer(image, box), look=_labels)
    boxes = {}
    for d in deals:
        photo = photos.photos.get(d.id)
        picture = photo and _picture(photos, d.id)
        if picture:
            path = thumb_path(d)
            path.parent.mkdir(exist_ok=True)
            tmp = path.with_suffix(".part")
            picture.save(tmp, "JPEG", quality=80, optimize=True)
            tmp.replace(path)
            boxes[d.id] = photo.box
    return boxes
