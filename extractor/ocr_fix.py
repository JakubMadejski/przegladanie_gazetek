"""Poprawki błędów OCR, których nie da się wyłapać na pojedynczej ofercie.

- cyfry w środku słów: "N1pój", "Tw1rog", "Szynk1" → "Napój", "Twarog", "Szynka" (OCR myli 'a'/'o' z '1');
  poprawiamy tylko wtedy, gdy wynik jest słowem, które występuje w innych nazwach z gazetek;
- ta sama oferta kilka razy z różnymi błędami OCR: "pakowana próżniowo Kraina Mięs" / "pkowana prózniowo
  Kraino Mies" — zostawiamy jedną, z najczystszą nazwą.
"""
import itertools
import re
from collections import Counter
from difflib import SequenceMatcher
from typing import Dict, Iterable, List, Tuple

from extractor.normalizer import strip_accents
from models import ProductDeal

# Co OCR czyta jako cyfrę: '1' to zwykle 'a', 'o', 'ł', 'l' albo 'i'; '0' to 'o'
DIGIT_LETTERS = {"1": "aolił", "0": "o"}
LETTER = r"[^\W\d_]"
# Gramatury i liczby sztuk to nie błędy: "10szt", "4x100g", "1opak", "28x37cm", "2szklanki"
SIZE_TOKEN_RE = re.compile(r"\d+(?:[.,]\d+)?(?:x\d+(?:[.,]\d+)?)*[^\W\d_]*(?:x\d+[^\W\d_]*)*", re.I)
TOKEN_RE = re.compile(r"[^\W_]+")


def _norm(word: str) -> str:
    return strip_accents(word).replace("ł", "l")


# Częste słowa z gazetek, które nie zawsze trafiają się poprawnie w innych nazwach
COMMON_WORDS = (
    "napoj napoje opak opakowanie dodatku dodatkiem cappuccino latte kakao czekolada czekoladowy waniliowy "
    "truskawkowy owocowy naturalny homogenizowany pikantny pikantnym lagodny swiezy mrozony wedzony gotowany "
    "pieczony mielona ziarnista rozpuszczalna gazowany niegazowany rodzaje rozne smaki wybrane kawa herbata "
    "szynka kielbasa parowki twarog serek jogurt mleko maslo smietana chleb bulka ciastka cukierki baton"
).split()


def word_counts(names: Iterable[str]) -> Counter:
    """Ile razy każde słowo (bez polskich znaków) występuje w nazwach — słownik do poprawek."""
    counts: Counter = Counter({w: 1 for w in COMMON_WORDS})
    for name in names:
        for tok in TOKEN_RE.findall(name):
            if not re.search(r"\d", tok) and len(tok) >= 3:
                counts[_norm(tok)] += 1
    return counts


def fix_token(token: str, vocab: Counter) -> str:
    """'N1pój' → 'Napój', jeśli 'napoj' jest w słowniku; inaczej bez zmian."""
    if not re.search(r"[01]", token) or not re.search(LETTER, token) or SIZE_TOKEN_RE.fullmatch(token):
        return token
    # Tylko cyfry sklejone z literami po obu stronach albo na końcu słowa ("Szynk1")
    spots = [m.start() for m in re.finditer(r"(?<=[^\W\d_])[01](?=[^\W\d_]|$)", token)]
    if not spots or len(spots) > 2 or re.search(r"[2-9]", token):
        return token
    best, best_count = token, 0
    for letters in itertools.product(*(DIGIT_LETTERS[token[i]] for i in spots)):
        chars = list(token)
        for i, ch in zip(spots, letters):
            nxt = token[i + 1] if i + 1 < len(token) else ""
            upper = nxt.isupper() or (not nxt and i >= 2 and token[:i].isupper())   # "SZYNK1" → "SZYNKA"
            chars[i] = ch.upper() if upper else ch
        cand = "".join(chars)
        count = vocab.get(_norm(cand), 0)
        if count > best_count:
            best, best_count = cand, count
    return best


# OCR gubi kreskę w "ł": "kosoś", "Satatka", "Kierbasa". Zamknięta lista słów, dla których taka pomyłka
# nie daje innego prawdziwego słowa (dlatego nie ma tu "masła": "maska" to co innego)
WORDS_WITH_L = ("łosoś", "łososia", "łososiem", "łopatka", "sałatka", "sałatki", "kiełbasa", "kiełbasy", "kiełbaski",
                "powidła", "jabłko", "jabłka", "jabłkowy", "wołowina", "wołowe", "wołowy")
LOST_L = re.compile("|".join(r"\b" + w.replace("ł", "[ktfrl]") + r"\b" for w in WORDS_WITH_L), re.I)
_BY_SHAPE = {re.compile(w.replace("ł", "[ktfrl]"), re.I): w for w in WORDS_WITH_L}


def fix_lost_l(name: str) -> str:
    """'kosoś norweski' → 'łosoś norweski', 'SATATKA' → 'SAŁATKA'."""
    def fix(m: re.Match) -> str:
        token = m.group(0)
        return _same_case(token, next(w for rx, w in _BY_SHAPE.items() if rx.fullmatch(token)))
    return LOST_L.sub(fix, name)


def fix_name(name: str, vocab: Counter) -> str:
    return fix_lost_l(TOKEN_RE.sub(lambda m: fix_token(m.group(0), vocab), name))


def fix_ocr_digits(deals: List[ProductDeal], vocab: Counter) -> List[ProductDeal]:
    from db.database import normalize_polish_text
    from extractor.normalizer import detect_category
    out = []
    for d in deals:
        name = fix_name(d.name, vocab)
        if name != d.name:
            update = {"name": name, "normalized_name": normalize_polish_text(name)}
            if not d.category or d.category == "Inne":
                update["category"] = detect_category(name)
            d = d.model_copy(update=update)
        out.append(d)
    return out


def _tokens(name: str) -> List[str]:
    return [_norm(t.lower()) for t in TOKEN_RE.findall(name)]


# "Żelki Bebeto surprise 400 g": wielkość na końcu nazwy, którą druga gazetka tego sklepu podaje tylko w opisie
END_SIZE_RE = re.compile(r"\s+\d+(?:[.,]\d+)?(?:\s*-\s*\d+(?:[.,]\d+)?)?\s*(?:kg|g|ml|l)\.?$", re.IGNORECASE)


def _without_lone_size(a: ProductDeal, b: ProductDeal) -> Tuple[str, str]:
    """Nazwy bez wielkości, gdy podaje ją tylko jedna, a ta sama cena za kg mówi, że to to samo opakowanie."""
    if (bool(END_SIZE_RE.search(a.name)) != bool(END_SIZE_RE.search(b.name)) and a.unit_price and b.unit_price
            and a.unit == b.unit and abs(a.unit_price - b.unit_price) <= 0.005 * a.unit_price):
        return END_SIZE_RE.sub("", a.name), END_SIZE_RE.sub("", b.name)
    return a.name, b.name


def same_offer(a: ProductDeal, b: ProductDeal) -> bool:
    """Ta sama oferta różniąca się tylko błędami OCR (nie innym wariantem ani gramaturą)."""
    if a.store != b.store or abs(a.promo_price - b.promo_price) > 0.001:
        return False
    ta, tb = map(_tokens, _without_lone_size(a, b))
    if len(ta) != len(tb) or ta == tb:
        return ta == tb
    for x, y in zip(ta, tb):
        if x == y:
            continue
        if re.search(r"\d", x) or re.search(r"\d", y):
            return False                       # inna gramatura / liczba sztuk
        if min(len(x), len(y)) < 4 or SequenceMatcher(None, x, y).ratio() < 0.75:
            return False                       # inne słowo: "Oro" ≠ "Rossa"
    return True


def name_quality(name: str, vocab: Counter) -> float:
    """Jaka część słów nazwy to słowa znane z innych ofert — wyżej = mniej błędów OCR."""
    toks = [t for t in _tokens(name) if not re.search(r"\d", t) and len(t) >= 3]
    if not toks:
        return 0.0
    return sum(1 for t in toks if vocab.get(t, 0) >= 2) / len(toks)


def merge_ocr_duplicates(deals: List[ProductDeal], vocab: Counter) -> List[ProductDeal]:
    """Scala oferty, które są tą samą promocją odczytaną kilka razy z różnymi błędami OCR."""
    by_price: Dict[tuple, List[ProductDeal]] = {}
    for d in deals:
        by_price.setdefault((d.store, round(d.promo_price, 2)), []).append(d)
    out = []
    for group in by_price.values():
        clusters: List[List[ProductDeal]] = []
        for d in group:
            for c in clusters:
                if same_offer(c[0], d):
                    c.append(d)
                    break
            else:
                clusters.append([d])
        for c in clusters:
            out.append(max(c, key=lambda d: (name_quality(d.name, vocab), len(d.conditions or ""),
                                             bool(END_SIZE_RE.search(d.name)), d.unit_price is not None)))
    return out


# Litery, które OCR myli na obrazkach niskiej rozdzielczości: "Satatka" → "Sałatka", "Smietana" → "Śmietana"
CONFUSABLE = {frozenset(p) for p in [
    ("t", "ł"), ("l", "ł"), ("i", "ł"), ("o", "ó"), ("s", "ś"), ("z", "ż"), ("z", "ź"), ("a", "ą"), ("e", "ę"),
    ("c", "ć"), ("n", "ń"), ("l", "i"), ("t", "l"), ("u", "ü"), ("e", "é"),
]}
WORD_RE = re.compile(r"[^\W\d_]{3,}")


def reference_vocab(texts: Iterable[str]) -> Counter:
    """Słowa z warstwy tekstowej gazetki (PDF) — pisownia pewna, w przeciwieństwie do OCR obrazka."""
    return Counter(w.lower() for t in texts for w in WORD_RE.findall(t or ""))


def _confusable_match(word: str, ref: str) -> bool:
    if len(word) != len(ref) or word == ref:
        return False
    diffs = [(a, b) for a, b in zip(word, ref) if a != b]
    return len(diffs) <= max(1, len(word) // 3) and all(frozenset(d) in CONFUSABLE for d in diffs)


def _same_case(src: str, word: str) -> str:
    if src.isupper():
        return word.upper()
    if src[:1].isupper():
        return word[:1].upper() + word[1:]
    return word


def fix_with_reference(deals: List[ProductDeal], vocab: Counter) -> List[ProductDeal]:
    """Poprawia słowa nazw, których nie ma w tekście gazetki, na pasujące słowo z tekstu ("Kietbasa" → "Kiełbasa")."""
    if not vocab:
        return deals
    by_len: Dict[int, List[str]] = {}
    for w in vocab:
        by_len.setdefault(len(w), []).append(w)

    def fix(m: re.Match) -> str:
        token = m.group(0)
        low = token.lower()
        if low in vocab:
            return token
        cands = [w for w in by_len.get(len(low), []) if _confusable_match(low, w)]
        if not cands:
            return token
        return _same_case(token, max(cands, key=lambda w: vocab[w]))

    from db.database import normalize_polish_text
    from extractor.normalizer import detect_category
    out = []
    for d in deals:
        name = WORD_RE.sub(fix, d.name)
        if name != d.name:
            update = {"name": name, "normalized_name": normalize_polish_text(name)}
            if not d.category or d.category == "Inne":
                update["category"] = detect_category(name)
            d = d.model_copy(update=update)
        out.append(d)
    return out
