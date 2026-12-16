"""Darmowy OCR stron gazetek przez wbudowany w macOS framework Apple Vision.

Działa lokalnie, bez kluczy API i opłat. Wynik dla każdego obrazu jest zapisywany obok
niego jako <obraz>.ocr.json, więc ponowne przetwarzanie tej samej gazetki nie powtarza OCR.
"""
import json
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
import tempfile
from typing import List, Optional, Tuple


class OcrUnavailable(RuntimeError):
    """OCR wymaga macOS z zainstalowanym pakietem pyobjc-framework-Vision."""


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
        raise OcrUnavailable("OCR gazetek działa tylko na macOS (Apple Vision).")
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


def ocr_image(path: Path, use_cache: bool = True) -> OcrPage:
    path = Path(path)
    cache = path.with_name(path.name + ".ocr.json")
    if use_cache and cache.exists():
        data = json.loads(cache.read_text(encoding="utf-8"))
        return OcrPage(data["width"], data["height"], [OcrLine(**l) for l in data["lines"]], path=path)

    _load_vision()
    page = _run_vision(path)
    page.path = path
    cache.write_text(json.dumps(
        {"width": page.width, "height": page.height, "lines": [asdict(l) for l in page.lines]},
        ensure_ascii=False
    ), encoding="utf-8")
    return page


def ocr_region(path: Path, box: Tuple[int, int, int, int], scale: int = 3) -> List[OcrLine]:
    """OCR powiększonego wycinka obrazu (x1, y1, x2, y2) — drobne/ozdobne cyfry czyta pewniej."""
    from PIL import Image

    _load_vision()
    with Image.open(path) as im:
        crop = im.crop(box).convert("L")
        crop = crop.resize((max(1, crop.width * scale), max(1, crop.height * scale)))
    with tempfile.NamedTemporaryFile(suffix=".png") as tmp:
        crop.save(tmp.name)
        return _run_vision(Path(tmp.name)).lines
