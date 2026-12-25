from typing import Dict, Iterable, List, Optional, Set, Tuple
from .normalizer import same_word, strip_accents


def damerau_levenshtein_distance(s1: str, s2: str) -> int:
    """Oblicza odległość Damerau-Levenshteina (uwzględnia zamiany sąsiednich liter, usunięcia, wstawienia)."""
    d: Dict[Tuple[int, int], int] = {}
    len1 = len(s1)
    len2 = len(s2)

    for i in range(-1, len1 + 1):
        d[(i, -1)] = i + 1
    for j in range(-1, len2 + 1):
        d[(-1, j)] = j + 1

    for i in range(len1):
        for j in range(len2):
            cost = 0 if s1[i] == s2[j] else 1
            d[(i, j)] = min(
                d[(i - 1, j)] + 1,        # usunięcie
                d[(i, j - 1)] + 1,        # wstawienie
                d[(i - 1, j - 1)] + cost   # zamiana
            )
            if i > 0 and j > 0 and s1[i] == s2[j - 1] and s1[i - 1] == s2[j]:
                d[(i, j)] = min(d[(i, j)], d[(i - 2, j - 2)] + cost)  # transpozycja sąsiednich liter

    return d[(len1 - 1, len2 - 1)]


def find_best_typo_match(word: str, candidates: Iterable[str]) -> Optional[str]:
    """Znajduje słowo, którego literówką jest `word` ('kruczak' → 'kurczak'), albo None.

    Lepiej nic nie znaleźć, niż podać inny produkt ('opłatek' to nie 'płatki', 'soczki' to nie 'kaczki'),
    więc: ta sama pierwsza litera (albo zamienione dwie pierwsze) i 1 błąd, a 2 dopiero od 7 liter.
    Słowo, które leksykon zna, nie jest literówką — zostają tylko jego odmiany ('buraki' → 'buraczki').
    """
    norm_word = strip_accents(word)
    if len(norm_word) < 4:
        return None
    from .taxonomy import classify, noun_kind
    kind = classify(norm_word)
    max_dist = 1 if len(norm_word) <= 6 else 2

    best = None
    for cand in candidates:
        norm_cand = strip_accents(cand)
        if len(norm_cand) < 4 or abs(len(norm_word) - len(norm_cand)) > 2:
            continue
        if same_word(norm_word, norm_cand):
            limit = 4   # odmiana, nie błąd: 'bułek' → 'bułki'
        elif kind:
            if norm_cand[:4] != norm_word[:4] or noun_kind(norm_cand) != kind:
                continue
            limit = 2
        else:
            if norm_cand[0] != norm_word[0] and norm_cand[:2] != norm_word[1::-1]:
                continue
            limit = max_dist if abs(len(norm_word) - len(norm_cand)) < 2 else 1      # "suchary" to nie "sucha"
        dist = damerau_levenshtein_distance(norm_word, norm_cand)
        if dist <= limit:
            # Przy tej samej odległości: znane słowo przed nieznanym (może samo być błędem OCR), potem alfabetycznie
            key = (dist if limit < 4 else 0, noun_kind(norm_cand) is None, norm_cand)
            if best is None or key < best[0]:
                best = (key, cand)
    return best[1] if best else None


def correct_query_typos(query: str, vocabulary: Iterable[str]) -> Tuple[str, bool]:
    """Poprawia literówki w całym zapytaniu na podstawie dostępnego słownika."""
    norm_query = strip_accents(query)
    words = norm_query.split()
    corrected_words = []
    has_corrections = False

    cand_list = set(vocabulary)

    for w in words:
        if len(w) <= 2:
            corrected_words.append(w)
            continue

        # Jeśli słowo już idealnie pasuje albo w słowniku jest jego odmiana ('mielone' przy 'mielona')
        # — to nie literówka, tylko brak promocji ('mielone' nie może stać się 'zielone')
        if w in cand_list or (len(w) >= 5 and any(c[:3] == w[:3] and same_word(w, c) for c in cand_list)):
            corrected_words.append(w)
            continue

        # Szukamy korekty
        match = find_best_typo_match(w, cand_list)
        if match and match != w:
            corrected_words.append(match)
            has_corrections = True
        else:
            corrected_words.append(w)

    return " ".join(corrected_words), has_corrections

