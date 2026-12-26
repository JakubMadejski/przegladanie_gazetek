"""Drugi odczyt nazwy z powiększonego opisu: OCR całej strony gubi ogonki i kreski ("jabtka", "Napoj", "RZEZNIK").

Słowo zmieniamy tylko na podstawie zgodnych odczytów, nigdy na podstawie samego podobieństwa do innego słowa.
"""
import re
from collections import Counter
from typing import List, Optional, Sequence

from .normalizer import strip_accents
from .ocr import OcrLine
from .spelling import is_word, system_dictionary

# "ł" czytane bez kreski
_CROSSED = set("tlkf1i")
# Litery z ogonkiem albo kreską wystarczy zobaczyć raz: OCR je gubi, ale nie dodaje. Tylko w WIELKICH LITERACH dodaje "Ą" i "Ę"
_MARKED = set("ąćęńóśźż")
# Znaki spoza polskiego: liczą się tylko, gdy żaden odczyt nie jest polski
_FOREIGN = str.maketrans("žŽşŞšŠåẹẸẠạ", "żŻśŚśŚaęĘĄą")
# Przyimki i spójniki: mogą stać osobno, więc nie sklejamy ich z następnym słowem
_SHORT_WORDS = {"i", "a", "o", "u", "w", "z", "na", "do", "ze", "we", "po", "za", "od", "ku", "ipa", "apa"}


def _skeleton(word: str) -> str:
    return strip_accents(word).lower()


def _letter(chars: Sequence[str], caps: bool) -> str:
    """Najpewniejsza litera; chars: ta sama litera w kolejnych odczytach, pierwsza ze strony; caps: słowo WIELKIMI LITERAMI."""
    chars = [c for c in chars if c == c.translate(_FOREIGN)] or [c.translate(_FOREIGN) for c in chars]
    seen = set(chars)
    if "ł" in seen and seen <= _CROSSED | {"ł"}:
        return "ł"
    count = Counter(strip_accents(c) for c in chars)
    if not caps and set(count) <= set("aogq") and ("a" in count or len(count) > 1) and set(count) & set("gq"):
        return "ą"                       # krój Biedronki: "ą" czytane jako "g", "q" albo "a", "a" jako "o"
    if not caps and set(count) == {"a", "o"}:
        best = "a"
    elif len(count) == len(chars):
        return chars[0]                  # każdy odczyt inny: zostaje litera ze strony
    else:
        best = count.most_common(1)[0][0]
    votes = Counter(c for c in chars if strip_accents(c) == best)
    return max(votes, key=lambda c: (c in _MARKED and (c not in "ąę" or not caps or votes[c] > 1 or len(chars) < 3), votes[c]))


def _drops_a(short: str, long: str) -> bool:
    """"Lctourea", "nturalny": krój Biedronki gubi literę "a"."""
    return len(long) == len(short) + 1 and any(long[i] == "a" and "a" not in (long[i - 1:i], long[i + 1:i + 2]) and long[:i] + long[i + 1:] == short for i in range(len(long)))


def _only_big_is_word(page: str, big: Sequence[str]) -> bool:
    known = system_dictionary()
    return bool(known) and len(big[0]) > 3 and big[0].isalpha() and not is_word(page.lower(), known) and any(known(r.lower(), "pl") for r in big)


def pick_word(page: str, big: Sequence[str]) -> str:
    """Słowo ze strony i te same słowa z powiększeń → najpewniejsza pisownia."""
    reads = [r for r in (page, *big) if r]
    if re.fullmatch(r"\d+/\d+", page) and len(big) > 1 and len(set(big)) == 1 and re.fullmatch(re.escape(page) + r"\d", big[0]):
        return big[0]                                        # wymiar świecy "40/6" i dwa razy "40/60"
    if len(set(reads)) == 1 or re.search(r"\d", page):
        return page                                          # liczbami zajmuje się odczyt gramatury i ceny
    if len(big) > 1 and len({_skeleton(r) for r in big}) == 1 and _skeleton(big[0]) != _skeleton(page) and _only_big_is_word(page, big):
        reads = list(big)                                    # "WIECI JALEC" i dwa razy "ŚWIECA WALEC"
    lengths = Counter(map(len, reads))
    longer = next((r for r in reads for q in reads if _drops_a(_skeleton(q), _skeleton(r))), None)
    length = len(longer) if longer else max(map(len, reads), key=lambda n: lengths[n])
    same = [r for r in reads if len(r) == length and len(r.lower()) == length]
    if not same or len(same) == 1 and same[0] != reads[0] and not longer:
        return page
    word = ""
    for i in range(length):
        letter = _letter([r[i].lower() for r in same], page.isupper())
        source = next((r[i] for r in same if r[i].lower() == letter), None)
        word += source or letter
    if re.search(r"\d", word):
        return page
    return word.upper() if page.isupper() else word


def _overlaps(a: OcrLine, b: OcrLine) -> bool:
    return (min(a.y2, b.y2) - max(a.y, b.y) > 0.5 * min(a.h, b.h)
            and min(a.x2, b.x2) - max(a.x, b.x) > 0.5 * min(a.w, b.w))


def _same_line(line: OcrLine, read: List[OcrLine]) -> List[str]:
    found = sorted((l for l in read if _overlaps(line, l)), key=lambda l: l.x)
    return " ".join(l.text for l in found).split()


def _better_split(words: List[str], others: List[str]) -> bool:
    changed = [w.lower() for w in set(others) ^ set(words)]
    if len(others) > len(words):
        return any(w in _SHORT_WORDS or w.isdigit() for w in changed)
    return any(len(w) < 3 and w not in _SHORT_WORDS and w.isalpha() for w in changed)


def better_line(line: OcrLine, reads: Sequence[List[OcrLine]]) -> str:
    """Tekst linii poprawiony słowo po słowie odczytami z powiększeń (każdy to linie wycinka)."""
    words = line.text.split()
    others = [w for w in (_same_line(line, r) for r in reads) if w]
    solid = "".join(words)
    # "LU BELLA", "ZEZWISAJĄCYMI": podział na słowa z powiększeń, gdy oba są zgodne
    if len(others) > 1 and len(others[0]) == len(others[1]) != len(words) and all(
            _skeleton("".join(o)) == _skeleton(solid) for o in others) and _better_split(words, others[0]):
        words = others[0]
    same = [o for o in others if len(o) == len(words)]
    return " ".join(pick_word(w, [o[i] for o in same]) for i, w in enumerate(words)) if same else line.text


def missing_first_line(first: OcrLine, seen: Sequence[OcrLine], reads: Sequence[List[OcrLine]]) -> Optional[OcrLine]:
    """Pierwsza linia nazwy, której OCR strony nie przeczytał ("KOC" nad "ŚWIĄTECZNY"): to samo pismo, równo z następną."""
    found = []
    for read in reads:
        above = [l for l in read if l.y2 <= first.y + 0.35 * first.h and first.y - l.y2 < 0.7 * first.h
                 and 0.75 < l.h / first.h < 1.35 and min(abs(l.x - first.x), abs(l.x2 - first.x2)) < 0.6 * first.h
                 and l.text.isupper() == first.text.isupper() and not any(_overlaps(l, s) for s in seen)
                 and len(l.text) >= 3 and re.fullmatch(r"[^\W\d_][^\W\d_ .,&'’-]*(?: [^\W\d_][^\W_ .,&'’-]*)*", l.text)]
        if not above:
            return None
        found.append(max(above, key=lambda l: l.y))
    same = found and len({_skeleton(l.text) for l in found}) == 1
    return max(found, key=lambda l: sum(c != strip_accents(c) for c in l.text.lower())) if same else None
