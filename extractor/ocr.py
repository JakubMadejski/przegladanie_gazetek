"""Darmowy, lokalny OCR stron gazetek: Apple Vision na macOS, RapidOCR (extractor/ocr_rapidocr.py) gdzie indziej.

Bez kluczy API i opłat. Silnik wybiera zmienna GAZETKI_OCR: auto (domyślnie), vision albo rapidocr.

Wynik dla każdego obrazu jest zapisywany obok niego jako <obraz>.ocr.json razem z nazwą silnika, więc
ponowne przetwarzanie tej samej gazetki nie powtarza OCR. Są tam też odczyty powiększonych wycinków ("crops"). Plik bez nazwy silnika pochodzi z Vision.
"""
import importlib.util
import json
import logging
import os
import sys
import threading
from dataclasses import asdict, dataclass
from pathlib import Path
import tempfile
from typing import Dict, List, Optional, Tuple

log = logging.getLogger(__name__)

ENGINES = ("vision", "rapidocr")
RAPIDOCR_HINT = "pip install -r requirements-ocr-linux.txt"


class OcrUnavailable(RuntimeError):
    """Żaden silnik OCR nie jest dostępny albo wybrany silnik nie działa na tym komputerze."""


def _installed(module: str) -> bool:
    return importlib.util.find_spec(module) is not None


def engine_name() -> str:
    """Silnik OCR dla tego komputera: z GAZETKI_OCR, a bez niej Vision na macOS i RapidOCR gdzie indziej."""
    wanted = os.environ.get("GAZETKI_OCR", "").strip().lower() or "auto"
    if wanted in ENGINES:
        return wanted
    if wanted != "auto":
        raise OcrUnavailable(f"Nieznany silnik OCR: GAZETKI_OCR={wanted}. Możliwe: auto, {', '.join(ENGINES)}.")
    if sys.platform == "darwin" and _installed("Vision"):
        return "vision"
    if _installed("rapidocr"):
        return "rapidocr"
    if sys.platform == "darwin":
        raise OcrUnavailable("Brak silnika OCR. Zainstaluj Apple Vision: pip install -r requirements.txt")
    raise OcrUnavailable(f"Brak silnika OCR. Zainstaluj RapidOCR (darmowy, lokalny): {RAPIDOCR_HINT}")


@dataclass
class OcrLine:
    x: int      # lewy górny róg, piksele
    y: int
    w: int
    h: int
    text: str
    conf: float

    @property
    def x2(self) -> int:
        return self.x + self.w

    @property
    def y2(self) -> int:
        return self.y + self.h

    @property
    def cx(self) -> float:
        return self.x + self.w / 2

    @property
    def cy(self) -> float:
        return self.y + self.h / 2


@dataclass
class OcrPage:
    width: int
    height: int
    lines: List[OcrLine]
    path: Optional[Path] = None  # obraz źródłowy — do ponownego OCR fragmentu (np. groszy)


def _load_vision():
    if sys.platform != "darwin":
        raise OcrUnavailable("Apple Vision działa tylko na macOS. Ustaw GAZETKI_OCR=rapidocr albo auto.")
    try:
        import Quartz  # noqa: F401
        import Vision  # noqa: F401
        from Foundation import NSURL  # noqa: F401
    except ImportError as e:
        raise OcrUnavailable(
            "Brak pakietu pyobjc-framework-Vision. Zainstaluj: pip install pyobjc-framework-Vision pyobjc-framework-Quartz"
        ) from e


def _run_vision(path: Path) -> OcrPage:
    import Quartz
    import Vision
    from Foundation import NSURL

    src = Quartz.CGImageSourceCreateWithURL(NSURL.fileURLWithPath_(str(path)), None)
    if src is None:
        raise ValueError(f"Nie można otworzyć obrazu: {path}")
    img = Quartz.CGImageSourceCreateImageAtIndex(src, 0, None)
    width, height = Quartz.CGImageGetWidth(img), Quartz.CGImageGetHeight(img)

    request = Vision.VNRecognizeTextRequest.alloc().init()
    request.setRecognitionLevel_(Vision.VNRequestTextRecognitionLevelAccurate)
    request.setRecognitionLanguages_(["pl-PL"])
    request.setUsesLanguageCorrection_(False)  # korekta językowa psuje ceny i gramatury
    handler = Vision.VNImageRequestHandler.alloc().initWithCGImage_options_(img, None)
    ok, error = handler.performRequests_error_([request], None)
    if not ok:
        raise RuntimeError(f"Apple Vision nie przetworzył obrazu {path}: {error}")

    lines = []
    for obs in request.results() or []:
        cand = obs.topCandidates_(1)[0]
        box = obs.boundingBox()  # współrzędne znormalizowane, początek w lewym dolnym rogu
        lines.append(OcrLine(
            x=round(box.origin.x * width),
            y=round((1 - box.origin.y - box.size.height) * height),
            w=round(box.size.width * width),
            h=round(box.size.height * height),
            text=str(cand.string()),
            conf=round(float(cand.confidence()), 3),
        ))
    return OcrPage(width=width, height=height, lines=lines)


def _run(path: Path) -> Tuple[OcrPage, str]:
    """OCR całego obrazu wybranym silnikiem; zwraca też nazwę silnika do zapisania w cache."""
    engine = engine_name()
    if engine == "vision":
        _load_vision()
        return _run_vision(path), engine
    from PIL import Image

    from . import ocr_rapidocr
    with Image.open(path) as im:
        return OcrPage(width=im.width, height=im.height, lines=ocr_rapidocr.read_image(im)), engine


def _cache_usable(cached_engine: str, image: Path) -> bool:
    """Czy gotowy wynik OCR nadaje się do użycia przy obecnym silniku.

    Wyniki Vision są dobre wszędzie (np. data/ skopiowane z Maca na serwer), więc ich nie powtarzamy.
    Wynik RapidOCR na Macu z Vision czytamy od nowa, żeby jedna gazetka nie mieszała obu silników.
    """
    if cached_engine == "vision":
        return True
    try:
        current = engine_name()
    except OcrUnavailable:
        log.warning("Brak silnika OCR — używam gotowego wyniku %s: %s", cached_engine, image.name)
        return True
    return cached_engine == current


def ocr_image(path: Path, use_cache: bool = True) -> OcrPage:
    path = Path(path)
    cache = path.with_name(path.name + ".ocr.json")
    if use_cache and cache.exists():
        data = json.loads(cache.read_text(encoding="utf-8"))
        cached_engine = data.get("engine", "vision")
        if _cache_usable(cached_engine, path):
            return OcrPage(data["width"], data["height"], [OcrLine(**l) for l in data["lines"]], path=path)
        log.info("OCR %s: wynik silnika %s zastępuję nowym", path.name, cached_engine)

    page, engine = _run(path)
    page.path = path
    cache.write_text(json.dumps(
        {"engine": engine, "width": page.width, "height": page.height, "lines": [asdict(l) for l in page.lines]},
        ensure_ascii=False
    ), encoding="utf-8")
    return page


# Odczyty powiększonych wycinków stron: ta sama gazetka przy kolejnym odświeżeniu nie czeka na nie drugi raz
_crops: Dict[Path, dict] = {}
_crops_lock = threading.Lock()


def _page_cache(path: Path) -> Optional[dict]:
    """Zapisany wynik OCR strony (razem z wycinkami) albo None, gdy obraz nie jest odczytaną stroną gazetki."""
    cache = path.with_name(path.name + ".ocr.json")
    try:
        stamp = cache.stat().st_mtime_ns
        if path not in _crops or _crops[path]["stamp"] != stamp:
            if len(_crops) > 20:
                _crops.clear()
            _crops[path] = {"stamp": stamp, "data": json.loads(cache.read_text(encoding="utf-8"))}
    except (OSError, ValueError):
        return None
    return _crops[path]


def ocr_region(path: Path, box: Tuple[int, int, int, int], scale: int = 3) -> List[OcrLine]:
    """OCR powiększonego wycinka obrazu (x1, y1, x2, y2) — drobne/ozdobne cyfry czyta pewniej."""
    path = Path(path)
    key = ",".join(str(int(v)) for v in (*box, scale))
    with _crops_lock:
        saved = _page_cache(path)
        ready = saved["data"].get("crops", {}).get(key) if saved else None
    if ready is not None:
        return [OcrLine(*l) for l in ready]
    lines = _read_region(path, box, scale)
    if lines is None:
        return []
    with _crops_lock:
        saved = _page_cache(path)
        if saved:
            saved["data"].setdefault("crops", {})[key] = [[l.x, l.y, l.w, l.h, l.text, l.conf] for l in lines]
            cache = path.with_name(path.name + ".ocr.json")
            part = cache.with_name(f"{cache.name}.{os.getpid()}.part")
            try:
                part.write_text(json.dumps(saved["data"], ensure_ascii=False), encoding="utf-8")
                part.replace(cache)
                saved["stamp"] = cache.stat().st_mtime_ns
            except OSError as e:         # brak miejsca albo praw do zapisu: wycinek przeczytamy następnym razem
                log.warning("Nie zapisuję wycinka strony %s: %s", path.name, e)
                part.unlink(missing_ok=True)
                _crops.pop(path, None)
    return lines


def _read_region(path: Path, box: Tuple[int, int, int, int], scale: int) -> Optional[List[OcrLine]]:
    from PIL import Image

    if engine_name() == "rapidocr":
        # RapidOCR czyta ceny dwoma modelami już na całej stronie; na wycinkach mylił się o rząd wielkości
        # ("199" → 19,99), więc parser zostaje przy pierwszym odczycie
        return None
    with Image.open(path) as im:
        crop = im.crop(box).convert("L")
        crop = crop.resize((max(1, crop.width * scale), max(1, crop.height * scale)))
    _load_vision()
    with tempfile.NamedTemporaryFile(suffix=".png") as tmp:
        crop.save(tmp.name)
        return _run_vision(Path(tmp.name)).lines
