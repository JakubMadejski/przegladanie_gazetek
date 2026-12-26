"""Polski słownik systemu jako ostatnia deska ratunku dla nazw z OCR: zgubione ogonki i przyimek sklejony ze słowem.

Słownik (NSSpellChecker) jest w macOS za darmo i działa bez internetu; gdzie go nie ma, nazwy zostają bez zmian.
Ruszamy tylko słowa, których nie zna żaden słownik, i tylko ogonki: litery muszą się zgadzać, a najbliższa poprawka
musi być jedna. "Mikolaje" to "Mikołaje", ale z "Imiacia sawiord" niczego nie zgadujemy.
"""
from functools import lru_cache
from itertools import product
from typing import Callable, Optional, Tuple

from .normalizer import strip_accents

_MARKS = {"a": "aą", "c": "cć", "e": "eę", "l": "lł", "n": "nń", "o": "oó", "s": "sś", "z": "zżź"}
_FOREIGN = ("en", "de", "fr", "it", "es")                # "rose" to nie "rosę"
Known = Callable[[str, str], bool]                       # (słowo, język) → czy słownik je zna


@lru_cache(maxsize=1)
def system_dictionary() -> Optional[Known]:
    try:
        from AppKit import NSSpellChecker
        checker = NSSpellChecker.sharedSpellChecker()
        if "pl" not in list(checker.availableLanguages()):
            return None
    except Exception:                    # inny system albo brak pyobjc
        return None

    @lru_cache(maxsize=50000)
    def known(word: str, lang: str) -> bool:
        return checker.checkSpellingOfString_startingAt_language_wrap_inSpellDocumentWithTag_wordCount_(
            word, 0, lang, False, 0, None)[0].length == 0
    return known


def is_word(low: str, known: Known) -> bool:
    """Czy słowo (także jako imię albo nazwa własna) zna któryś słownik."""
    return any(known(w, lang) for lang in ("pl", *_FOREIGN) for w in (low, low.capitalize()))


def with_marks(low: str, known: Known) -> str:
    """"zelątyna" → "żelatyna"; słowo znane, za krótkie albo z kilkoma możliwymi poprawkami zostaje."""
    plain = strip_accents(low)
    places = [_MARKS.get(c, c) for c in plain]
    if len(low) < 5 or len(plain) != len(low) or sum(len(p) > 1 for p in places) > 9 or is_word(low, known):
        return low
    fits = {}
    for letters in product(*places):
        word = "".join(letters)
        changed = sum(a != b for a, b in zip(word, low))
        if 0 < changed <= 2 and not (word[-1] == "ś" != low[-1]) and known(word, "pl"):     # "cenoś", "takiś" to nie towary
            fits.setdefault(changed, []).append(word)
    best = fits[min(fits)] if fits else []
    return best[0] if len(best) == 1 else low


def unglued(word: str, known: Known) -> Optional[Tuple[str, str]]:
    """"zkurczaka" → ("z", "kurczaka"), "Olejz" → ("Olej", "z")."""
    low = word.lower()
    if low[-3:] in ("ipa", "apa") and len(low) > 7 and not is_word(low, known):      # piwo "SPOKÓJIPA"
        first = with_marks(low[:-3], known)
        if known(first, "pl"):
            return (first.upper() if word.isupper() else first.capitalize() if word[0].isupper() else first), word[-3:].upper()
    if len(low) < 5 or "z" not in (low[0], low[-1]) or is_word(low, known):
        return None
    if low[0] == "z" and len(low) > 5 and known(low[1:], "pl"):
        return word[0], word[1:]
    if low[-1] == "z" and known(low[:-1], "pl") and not known(low[:-1], "en"):               # "Friendz" to marka
        return word[:-1], word[-1]
    return None
