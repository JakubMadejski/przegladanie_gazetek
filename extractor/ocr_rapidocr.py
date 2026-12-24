"""Darmowy, lokalny OCR poza macOS: RapidOCR (modele PaddleOCR przez onnxruntime).

Dwa modele rozpoznawania, bo mylą się w różnych miejscach (pomiary: README, „Uruchomienie na serwerze (Linux)”):
- PP-OCRv6 small czyta nazwy z polskimi znakami, ale gubi ozdobne grosze ("19⁹⁹" → "199", "4⁹⁹" → "4991"),
- PP-OCRv5 latin dobrze czyta ceny, ale gubi co drugi polski znak.
Napisy z samych cyfr (ceny) czytamy więc drugim modelem, resztę pierwszym.
"""
import re
import threading
from dataclasses import dataclass, replace
from typing import List, Optional, Tuple

from .ocr import OcrLine, OcrUnavailable

DET_SIDE = 1600          # dłuższy bok przy szukaniu napisów (decyduje o pamięci); czytamy z pełnej rozdzielczości
_engines: Optional[Tuple[object, object]] = None
_lock = threading.Lock()


def _load() -> Tuple[object, object]:
    """Wczytuje modele przy pierwszym użyciu (model cen, ok. 8 MB, RapidOCR pobiera raz z internetu)."""
    global _engines
    with _lock:
        if _engines is None:
            try:
                from rapidocr import LangRec, ModelType, OCRVersion, RapidOCR
            except ImportError as e:
                raise OcrUnavailable(
                    "Brak pakietu rapidocr. Zainstaluj: pip install -r requirements-ocr-linux.txt") from e
            common = {"Global.use_cls": False, "Global.log_level": "error"}
            _engines = (
                RapidOCR(params={**common, "Global.max_side_len": 10000, "Det.limit_type": "max",
                                 "Det.limit_side_len": DET_SIDE, "Rec.rec_batch_num": 1}),
                RapidOCR(params={**common, "Global.use_det": False, "Global.text_score": 0.0,
                                 "Rec.lang_type": LangRec.LATIN, "Rec.ocr_version": OCRVersion.PPOCRV5,
                                 "Rec.model_type": ModelType.MOBILE}),
            )
    return _engines


# Cena z separatorem albo bez: "19,99", "1999", "18°9", "499 zł"
PRICE_RE = re.compile(r"^\D{0,2}\d{1,3}\s?[,.°'’`]?\s?\d{2}\D{0,3}$")
SEPARATOR_RE = re.compile(r"\d\s?[,.]\s?\d")
UNSURE = 0.6             # niżej parser czyta grosze jeszcze raz z powiększonego wycinka, a to tu pogarsza ceny


# "przedobniżką/", "pozapromocją:", "Cenaza 1 szt." — po tych etykietach parser poznaje cenę regularną i warunki
GLUED_LABEL_RE = re.compile(
    r"(cena|przed|poza|przy|limit)(?=za|przed|poza|obni|promoc|zestaw|pierwsz|zakup|dzienn|łączn)", re.I)


def clean_text(text: str) -> str:
    """Poprawia to, co model ogólny robi inaczej niż Vision: skleja słowa etykiet, a drobne "zł/" przy cenie
    czyta po chińsku ("549%日" → "549")."""
    text = GLUED_LABEL_RE.sub(r"\1 ", text)
    text = re.sub(r"[\u2e80-\u9fff\uff00-\uffef]+", "", text)
    return re.sub(r"^(\d{3,5})%", r"\1", text).strip()


def looks_like_price(text: str) -> bool:
    """"4991k", "19,99", "18°9 zł" — głównie cyfry, więc czyta je model od cen (nie "500 g" ani "-30%")."""
    digits = sum(c.isdigit() for c in text)
    others = sum(not c.isdigit() and not c.isspace() for c in text)
    return digits >= 2 and digits >= others and not re.search(r"[%+=:]|\d\s*(g|ml|l|szt\.?)$", text)


def _digits(text: str) -> str:
    return re.sub(r"\D", "", text)


def _drop_unit(digits: str, sure: bool) -> str:
    """Usuwa czwartą cyfrę, która jest śladem po drobnym "zł": "0990" → "099", "2491" → "249", "3990" → "399".

    Zero na końcu bywa prawdziwe (29,90), więc przy zgodnych odczytach (`sure`) zostaje.
    """
    if len(digits) == 4 and (digits[0] == "0" or digits.endswith("91") or digits.endswith("90") and not sure):
        return digits[:3]
    return digits


def pick_price(first: Tuple[str, float], second: Tuple[str, float]) -> Optional[Tuple[str, float]]:
    """Cena odczytana dwoma modelami: `first` ogólnym, `second` lepszym od cen.

    None, gdy modele różnią się o rząd wielkości i nie wiadomo, który ma rację: lepszy brak oferty niż zła cena.
    """
    texts = [t for t, _ in (first, second) if PRICE_RE.match(t) and "%" not in t]
    a, b = _digits(first[0]), _digits(second[0])
    if second[0] not in texts:
        text = first[0] if SEPARATOR_RE.search(first[0]) or not texts else _drop_unit(a, sure=False)
        return text, first[1]
    with_separator = next((t for t in texts if SEPARATOR_RE.search(t)), None)
    if a == b:
        # Przecinek w którymkolwiek odczycie rozstrzyga, gdzie kończą się złotówki
        return with_separator or _drop_unit(b, sure=True), max(first[1], second[1])
    conf = min(second[1], UNSURE)
    if SEPARATOR_RE.search(second[0]):
        return second[0], conf
    if len(b) == 3 and a.startswith(b) and a[2:4] == "99":
        # "2999"/"299" to równie często 29⁹⁹, co 2⁹⁹; "13991"/"139" to na pewno 13⁹⁹
        return (a[:4], conf) if len(a) == 5 else None
    return _drop_unit(b, sure=False), conf


def join_split_prices(lines: List[OcrLine]) -> List[OcrLine]:
    """Duże złotówki i małe grosze w indeksie górnym, znalezione jako dwa napisy: "6" + "50*" → "6,50"."""
    out = list(lines)
    for zl in lines:
        if not re.fullmatch(r"\d{1,3}", zl.text):
            continue
        for gr in lines:
            if (gr is not zl and re.fullmatch(r"\d{2}\W{0,2}", gr.text) and 0.25 * zl.h <= gr.h <= 0.85 * zl.h
                    and -0.35 * zl.h <= gr.x - zl.x2 <= 0.35 * zl.h and abs(gr.y - zl.y) < 0.3 * zl.h
                    and any(l is gr for l in out)):
                x2, y2 = max(zl.x2, gr.x2), max(zl.y2, gr.y2)
                y = min(zl.y, gr.y)
                joined = OcrLine(x=zl.x, y=y, w=x2 - zl.x, h=y2 - y, text=f"{zl.text},{gr.text[:2]}",
                                 conf=min(zl.conf, gr.conf))
                out = [joined if l is zl else l for l in out if l is not gr]
                break
    return out


# Ramki RapidOCR są wyższe i szersze niż Vision, a do proporcji z Vision dobrane są progi parsera (co jest dużą
# ceną, co stoi obok siebie). Mediany z 6 sklepów: tekst ×1,22 na wysokość, cyfry ×1,42
TEXT_BOX, PRICE_BOX = (0.97, 0.82), (0.84, 0.70)


def tighten(line: OcrLine) -> OcrLine:
    """Zmniejsza ramkę wokół środka do rozmiaru, jaki dałby Vision."""
    kw, kh = PRICE_BOX if looks_like_price(line.text) else TEXT_BOX
    w, h = round(line.w * kw), round(line.h * kh)
    return replace(line, x=round(line.cx - w / 2), y=round(line.cy - h / 2), w=w, h=h)


@dataclass
class RawLine:
    """Napis w ramce: odczyt ogólnym modelem i, dla cen, także modelem lepszym od cen."""
    x: int
    y: int
    x2: int
    y2: int
    first: Tuple[str, float]
    second: Optional[Tuple[str, float]] = None


def read_raw(image) -> List[RawLine]:
    import numpy as np

    text_engine, price_engine = _load()
    bgr = np.asarray(image.convert("RGB"))[:, :, ::-1]
    result = text_engine(bgr, use_det=True, use_cls=False, use_rec=True)
    if result.boxes is None:
        return []
    raw = []
    for quad, text, score in zip(result.boxes, result.txts, result.scores):
        x1, y1 = (max(0, round(float(v))) for v in quad.min(axis=0))
        x2, y2 = (round(float(v)) for v in quad.max(axis=0))
        line = RawLine(x1, y1, x2, y2, (clean_text(text), float(score)))
        if looks_like_price(line.first[0]) and x2 > x1 and y2 > y1:
            again = price_engine(bgr[y1:y2, x1:x2], use_det=False, use_cls=False, use_rec=True)
            if again.txts:
                line.second = (clean_text(again.txts[0]), float(again.scores[0]))
        raw.append(line)
    return raw


def assemble(raw: List[RawLine]) -> List[OcrLine]:
    lines = []
    for r in raw:
        reading = pick_price(r.first, r.second) if r.second else r.first
        if reading and reading[0]:
            text, conf = reading
            lines.append(OcrLine(x=r.x, y=r.y, w=r.x2 - r.x, h=r.y2 - r.y, text=text, conf=round(conf, 3)))
    return [tighten(l) for l in join_split_prices(lines)]


def read_image(image) -> List[OcrLine]:
    """Linie tekstu z obrazu PIL."""
    return assemble(read_raw(image))


def warm_up() -> None:
    """Wczytuje wszystkie modele (brakujące RapidOCR pobiera). Dockerfile robi to przy budowaniu obrazu."""
    import numpy as np

    blank = np.full((64, 320, 3), 255, dtype=np.uint8)
    text_engine, price_engine = _load()
    text_engine(blank, use_det=True, use_rec=False)
    for engine in (text_engine, price_engine):
        engine(blank, use_det=False, use_cls=False, use_rec=True)


if __name__ == "__main__":
    warm_up()
    print("Modele OCR gotowe.")
