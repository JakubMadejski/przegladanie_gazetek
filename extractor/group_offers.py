"""Promocje na całą grupę produktów, bez jednej ceny.

"WSZYSTKIE PARÓWKI TARCZYŃSKI — 2+2 GRATIS", "Wszystkie czekolady Fin Carré −30%",
"Piwo Lech Premium - 4+2 GRATIS" (stopka Żabki). Zwykły parser ofert ich nie widzi, bo szuka ceny.
"""
import re
import statistics
from typing import Dict, List, Optional

from extractor.normalizer import strip_accents
from extractor.ocr import OcrLine, OcrPage

HEADER_RE = re.compile(r"^\s*wszystkie\b", re.I)
GRATIS_RE = re.compile(r"(?<![\d,.])(\d{1,2})\s*\+\s*(\d{1,2})(?![\d,.%])")
PERCENT_RE = re.compile(r"(?<![\d,.])-?\s*(\d{1,2})\s*%")
SECOND_FOR_RE = re.compile(r"(\d+)\s*z[łl1]", re.I)
# Żabka: "Piwo Lech Premium - 4+2 GRATIS. Promocja obowiązuje od 16.12 do 22.12.2026"
FOOTNOTE_RE = re.compile(r"^(?P<name>[^.]{4,80}?)\s+-\s+(?P<a>\d{1,2})\s*\+\s*(?P<b>\d{1,2})\s*GRATIS(?P<rest>.*)$", re.I)
APP_RE = re.compile(r"z\s*kart|aplikacj|apk|lidl\s*plus|zappk|żappk", re.I)
# Linie, które nie są częścią nazwy grupy
NOT_TITLE_RE = re.compile(r"mieszaj|dowolnie|z\s*kart|aplikacj|apk|limit|gratis|taniej|drugi|cena|\d+\s*%|\d\s*\+\s*\d|^lub$|^moja$|^арка$",
                          re.I)


# Dopiski po nazwie grupy: "* Trzeci, najtańszy za grosz", "Szczegóły promocji...", "Od pon., 14.12", "→ MIESZAJ"
TITLE_TAIL_RE = re.compile(r"\s*(\*\s+\S|szczeg|od\s+(pon|wt|śr|sr|czw|pt|sob|ndz)|→|miieszaj|mieszaj).*$", re.I)


def _n(text: str) -> str:
    return strip_accents(text).lower()


def _center_dist(a: OcrLine, b: OcrLine) -> float:
    return ((a.cx - b.cx) ** 2 + (a.cy - b.cy) ** 2) ** 0.5


def _title(header: OcrLine, lines: List[OcrLine]) -> str:
    """Nagłówek "WSZYSTKIE ..." i linie tuż pod nim w tej samej kolumnie (np. marka: "TARCZYŃSKI")."""
    parts = [header.text.strip()]
    last = header
    below = sorted((l for l in lines if l.y > header.y and abs(l.x - header.x) < max(30, header.h)), key=lambda l: l.y)
    for l in below:
        if l.y - last.y2 > 1.2 * header.h or len(parts) >= 3:
            break
        if NOT_TITLE_RE.search(l.text) or l.h < 0.45 * header.h:
            if len(parts) == 1:
                continue        # pod samym "WSZYSTKIE" bywa drobny dopisek — szukamy dalej
            break
        parts.append(l.text.strip())
        last = l
    title = TITLE_TAIL_RE.sub("", " ".join(parts)).replace("*", "")
    title = re.sub(r"\s+", " ", title).strip(" -–,.")
    letters = [c for c in title if c.isalpha()]
    shouting = letters and sum(c.isupper() for c in letters) / len(letters) > 0.8
    return title[:1].upper() + title[1:].lower() if shouting else title


def _mechanic(header: OcrLine, lines: List[OcrLine], median_h: float, page: OcrPage) -> Optional[str]:
    """Najbliższy duży napis z mechanizmem promocji: "2+2", "DRUGI 50% TANIEJ", "-30%", "DRUGI ZA 1 zł"."""
    near = [l for l in lines
            if -4 * header.h <= l.cy - header.cy <= page.height * 0.22 and abs(l.cx - header.cx) < page.width * 0.45]
    near.sort(key=lambda l: _center_dist(l, header))
    big = [l for l in near if l.h >= 1.6 * median_h]
    text_near = " ".join(_n(l.text) for l in near[:25])
    for l in big:
        m = GRATIS_RE.search(l.text)
        if m and int(m.group(1)) >= 1 and int(m.group(2)) >= 1:
            return f"{int(m.group(1))}+{int(m.group(2))} gratis"
        m = PERCENT_RE.search(l.text)
        if m and 5 <= int(m.group(1)) <= 90:
            if "drugi" in text_near or "druga" in text_near:
                return f"drugi produkt {int(m.group(1))}% taniej"
            return f"-{int(m.group(1))}%"
        if "drugi za" in text_near:
            m = SECOND_FOR_RE.search(l.text.replace(" ", ""))
            if m:
                return f"drugi za {m.group(1)} zł"
    m = re.search(r"(\d{1,2})\s*\+\s*(\d{1,2})\s*gratis", text_near)
    if m:
        return f"{m.group(1)}+{m.group(2)} gratis"
    return None


def _conditions(header: OcrLine, lines: List[OcrLine], page: OcrPage) -> Optional[str]:
    near = [l for l in lines
            if -6 * header.h <= l.cy - header.cy <= page.height * 0.3 and abs(l.cx - header.cx) < page.width * 0.45]
    text = " ".join(l.text for l in sorted(near, key=lambda l: _center_dist(l, header))[:25])
    out = []
    if APP_RE.search(text):
        n = _n(text)
        out.append("z aplikacją Lidl Plus" if "lidl plus" in n
                   else "z aplikacją Żappka" if "zappk" in n
                   else "z kartą lub aplikacją Moja Biedronka" if "biedronk" in n or " mb" in n or "moja" in n
                   else "z kartą lub aplikacją")
    m = re.search(r"limit[^.]{0,40}?(\d+)\s*(szt|opak|kg)", text, re.I)
    if m:
        out.append(f"limit {m.group(1)} {m.group(2).lower()}.")
    return ", ".join(out) or None


def extract_group_offers(page: OcrPage, page_number: int = 1) -> List[Dict]:
    """Promocje "na wszystkie X" i "N+M gratis" bez jednej ceny produktu."""
    lines = page.lines
    heights = [l.h for l in lines if len(l.text) > 3]
    if not heights:
        return []
    median_h = statistics.median(heights)
    offers: List[Dict] = []

    for header in (l for l in lines if HEADER_RE.match(l.text) and l.h >= 0.9 * median_h and len(l.text) < 60):
        title = _title(header, lines)
        if len(title.split()) < 2:
            continue                     # samo "Wszystkie" bez nazwy grupy — nie wiemy, czego dotyczy
        mechanic = _mechanic(header, lines, median_h, page)
        if not mechanic:
            continue
        offers.append({"title": title, "mechanic": mechanic,
                       "conditions": _conditions(header, lines, page), "page_number": page_number,
                       "line_box": (header.x, header.y, header.x2, header.y2)})

    for l in lines:
        m = FOOTNOTE_RE.match(l.text.strip())
        if m:
            cond = "z aplikacją Żappka" if APP_RE.search(m.group("rest")) else None
            offers.append({"title": m.group("name").strip(), "mechanic": f"{m.group('a')}+{m.group('b')} gratis",
                           "conditions": cond, "page_number": page_number,
                           "line_box": (l.x, l.y, l.x2, l.y2)})

    # Ta sama promocja bywa na stronie dwa razy (nagłówek i stopka)
    seen, unique = set(), []
    for o in offers:
        key = (_n(o["title"]), o["mechanic"])
        if key not in seen:
            seen.add(key)
            unique.append(o)
    return unique
