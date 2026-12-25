import re
import unicodedata
from functools import lru_cache
from typing import Optional, Tuple


@lru_cache(maxsize=32768)   # korekta literówek pyta o te same słowa setki tysięcy razy
def strip_accents(text: str) -> str:
    """Zamienia polskie znaki diakrytyczne na ich łacińskie odpowiedniki."""
    if not text:
        return ""
    text = text.lower().strip()
    replacements = {
        'ą': 'a', 'ć': 'c', 'ę': 'e', 'ł': 'l', 'ń': 'n',
        'ó': 'o', 'ś': 's', 'ź': 'z', 'ż': 'z'
    }
    for pl, lat in replacements.items():
        text = text.replace(pl, lat)
    text = unicodedata.normalize('NFKD', text)
    return ''.join(c for c in text if not unicodedata.combining(c))


_ENDINGS = ("ami", "ach", "ow", "ów", "ę", "ą", "em", "om", "ia", "ie", "a", "u", "y", "i", "e", "o")


@lru_cache(maxsize=32768)
def _word_stem(word: str) -> str:
    """'mleka' → 'mlek', 'jajek' → 'jajk', 'cukru'/'cukier' → 'cukr' (z polskimi znakami, jeśli są)."""
    stem = next((word[:-len(s)] for s in _ENDINGS if word.endswith(s) and len(word) - len(s) >= 3), word)
    return re.sub(r"i?e([kr])$", r"\1", stem) if len(stem) >= 5 else stem


def same_word(a: str, b: str) -> bool:
    """Czy to odmiany jednego słowa. Krótkie rdzenie porównujemy z polskimi znakami: 'mak' to nie 'mąka'."""
    a, b = a.lower(), b.lower()
    if strip_accents(a) == strip_accents(b):
        return True
    sa, sb = _word_stem(a), _word_stem(b)
    return sa == sb or (len(sa) > 3 and strip_accents(sa) == strip_accents(sb))


def parse_price(price_str: str) -> Optional[float]:
    """Konwertuje napis cenowy np. '3,99', '19.99 zł', '4 99' na float."""
    if not price_str:
        return None
    cleaned = price_str.strip().lower()
    cleaned = cleaned.replace("zł", "").replace("zl", "").replace("pln", "").strip()
    # Zamiana przecinka na kropkę
    cleaned = cleaned.replace(",", ".")
    # Wyciągamy pierwszy wzorzec liczbowy typu 12.34 lub 12
    match = re.search(r"(\d+(?:\.\d{1,2})?)", cleaned)
    if match:
        try:
            return round(float(match.group(1)), 2)
        except ValueError:
            return None
    return None


UNIT_PRICE_FRAGMENT_RE = re.compile(r"\)?\d*[,.]?\d+\s*z[łl1]\s*/\s*(?:\d+\s*)?(?:kg|g|l|ml)\b")


# "6 x 500 ml", "4x100g", "4 szt. x 85 g", "3*50 g"
MULTIPACK_RE = re.compile(r"(?<![\d,.])(\d{1,3})\s*(?:szt\.?|t\.|tor\w*|sasz\w*)?\s*(?:[x×]\s*|\*(?=\d))(\d+(?:[.,]\d+)?)\s*(kg|g|ml|cl|l)\b", re.I)
# "4-pak 500 ml", "4-pak PIWO … 500 ml" — przy napojach podana jest pojemność jednej puszki
N_PACK_RE = re.compile(r"(?<!\d)(\d{1,2})\s*-?\s*pak\b", re.I)
# "A8x150l" (rolki x listki), "worki 35l", "11-17kg" (waga dziecka) — to nie litry i kilogramy
PAPER_RE = re.compile(r"papier\w* toal|r[eę]cznik\w* pap|chusteczk|serwetk|\bworki na [sś]mieci", re.I)
NAPPY_RE = re.compile(r"pieluch|pielusz|pampers|pants|huggies", re.I)
_TO_BASE = {"kg": ("kg", 1.0), "g": ("kg", 0.001), "l": ("l", 1.0), "cl": ("l", 0.01), "ml": ("l", 0.001)}


def multipack(text: str) -> Optional[Tuple[int, str, float]]:
    """'Heineken 6 x 500 ml' → (6, 'l', 0.5); None, gdy to nie wielopak."""
    if PAPER_RE.search(text):
        return None
    m = MULTIPACK_RE.search(text)
    if not m or int(m.group(1)) < 2:
        return None
    unit, factor = _TO_BASE[m.group(3).lower()]
    size = float(m.group(2).replace(",", ".")) * factor
    if unit == "l" and size >= 10:
        size /= 10                      # "6x15L" — OCR zgubił przecinek z "6 x 1,5 L"
    return int(m.group(1)), unit, size


def extract_unit_and_quantity(text: str) -> Tuple[str, float]:
    """Wyciąga jednostkę i ilość z nazwy produktu (np. '1kg', '500g', '6 x 1.5l', '10 szt')."""
    if not text:
        return ("szt.", 1.0)

    if PAPER_RE.search(text) or NAPPY_RE.search(text):
        count = pack_count(text)
        return ("szt.", float(count or 1))
    multi = multipack(text)
    if multi:
        count, unit, size = multi
        return (unit, round(count * size, 4))
    # Ceny jednostkowe ("1,70 zł/100 g", "12,59 zł/kg") nie są gramaturą opakowania
    text_lower = UNIT_PRICE_FRAGMENT_RE.sub(" ", text.lower())

    # Waga w kg lub g
    kg_match = re.search(r"(\d+(?:[.,]\d+)?)\s*kg", text_lower)
    if kg_match:
        qty = float(kg_match.group(1).replace(",", "."))
        return ("kg", qty)

    g_match = re.search(r"(?<![\d,.])(\d+(?:[.,]\d+)?)\s*g\b", text_lower)
    if g_match:
        qty = float(g_match.group(1).replace(",", ".")) / 1000.0
        return ("kg", qty)

    # Objętość w l lub ml
    # OCR czyta "1l" jako "1I"
    l_match = re.search(r"(\d+(?:[.,]\d+)?)\s*l\b", text_lower) or re.search(r"(\d+(?:[.,]\d+)?)\s*I\b", text)
    if l_match:
        qty = float(l_match.group(1).replace(",", "."))
        n_pack = N_PACK_RE.search(text_lower)
        return ("l", qty * int(n_pack.group(1)) if n_pack and qty < 1 else qty)

    ml_match = re.search(r"(\d+)\s*ml\b", text_lower)
    if ml_match:
        qty = float(ml_match.group(1)) / 1000.0
        n_pack = N_PACK_RE.search(text_lower)
        if n_pack:
            qty *= int(n_pack.group(1))
        return ("l", qty)

    # Dino: "Filet nacinany z karpia kg" — towar na wagę, cena za 1 kg
    if re.search(r"(?<![\w/])kg\.?\s*$", text_lower.strip()):
        return ("kg", 1.0)

    # Sztuki / jaja
    return ("szt.", float(pack_count(text) or 1))


# Liczby sztuk, które nie są zawartością opakowania: limity, progi promocji, ceny za sztukę, zakresy
_NOT_COUNT_RE = re.compile(
    r"limit\w*[^\d]{0,40}\d+\s*\w+|(?:przy\s+)?z?a?[kr]up\w*\s*(?:min\.?\s*)?\d+\s*(?:szt|opak)\w*\.?|wielokrotno\S+\s+\d+\s*\w+"
    r"|\d+[,.]\d{2}\s*(?:z\S{1,2})?\s*/\s*\w+|\bza\s+\d+\s*szt\w*|\b\d+\s*szt\w*\.?\s*[-–=:]\s*[(€]?\d+[,.]\d{2}"
    r"|\b1\s*(?:opak|szt|rolk)\w*\.?|\d+\s*-\s*\d+\s*szt", re.I)
_COUNT_RE = re.compile(
    r"(?<![\d,.\-–x])(\d{1,3})\s*(?:szt|jaj|role?k|rolki|tabl|kaps|saszet|toreb)\w*", re.I)
# Dino: "Papier toalet. A8x150l" — 8 rolek; POLOmarket: "1 opak. - 4x 70 g" (także z nieczytelną jednostką)
_ROLLS_RE = re.compile(r"(?:\ba|opak\.?\s*-\s*)(\d{1,2})\s*x\s*\d+", re.I)


def pack_count(text: str) -> Optional[int]:
    """Ile sztuk jest w opakowaniu: 'Jaja 10 szt.' → 10, '16 rolek' → 16, 'Heineken 6 x 500 ml' → 6; None = nie wiadomo."""
    m = _ROLLS_RE.search(text)
    if m:
        return int(m.group(1))
    multi = multipack(text)
    if multi:
        count, unit, size = multi
        return count if unit == "l" or size >= 0.03 else None     # "20 x 2 g" to herbata, a nie 20 sztuk
    m = _COUNT_RE.search(_NOT_COUNT_RE.sub(" ; ", re.sub(r"makaron\w* \d+ jaj", "makaron", text, flags=re.I)))
    if m and int(m.group(1)) > 1:
        return int(m.group(1))
    m = N_PACK_RE.search(text)
    return int(m.group(1)) if m and int(m.group(1)) > 1 else None


# Ceny za jednostkę i limity w opisie: "100 g - 2,50 zł", "1 kg = 7,39/8,10", "7,48 zł/kg", "/100 g", "17,49/1 kg", "limit 5 kg"
_NOT_SIZE_RE = re.compile(
    r"\b1(?:00?)?\s*(?:kg|g|ml|l|szt\.?)\s*[-–=]\s*\d[\d,.]*(?:\s*(?:zł|zl|zt)?\s*[-–/]\s*\d+[,.]\d+)?"
    r"|(?:\d+[,.]\d{2}\s*[-–]\s*)?\d+[,.]\d{2}\s*(?:z\S{0,2})?\s*/\s*(?:\d+\s*)?(?:kg|g|l|ml)\b|/\s*(?:1\s*|100\s*)?(?:kg|g|l|ml)\b"
    r"|limit\w*[^\d]{0,40}\d+\s*\w+|\bod \d+\s*(?:kg|g|l|ml)\b", re.I)
_RANGE_RE = re.compile(r"(?<![\d,.])(\d+(?:[.,]\d+)?)\s*(?:kg|g|ml|cl|l)?\s*[-–/]\s*(\d+(?:[.,]\d+)?)\s*(kg|g|ml|cl|l)\b", re.I)
_SINGLE_SIZE_RE = re.compile(r"(?<![\d,.])(\d+(?:[.,]\d+)?)\s*(kg|g|ml|cl|l)\b", re.I)
_BONUS_RE = re.compile(r"(?<![\d,.])(\d+(?:[.,]\d+)?)\s*(kg|g|ml|l)\s*\+\s*(\d+(?:[.,]\d+)?)\s*(kg|g|ml|l)\b", re.I)
# "HOT DOG + NAPÓJ 0,5 L": pojemność napoju nie jest wielkością zestawu
_SET_RE = re.compile(r"\+\s*[^\W\d_]{3,}[^+]*\d\s*(?:g|ml|l)\b|\d\s*(?:g|ml|l)\b\s*\+\s*[^\W\d_]{3,}", re.I)
_IN_PACK_RE = re.compile(r"\bopak\w*\.?,?\s*[-–]?\s*(\d{1,3})\s*szt\b|(?<![\d,.\-–])(\d{1,3})\s*(?:tabl|kaps|sasz|toreb)", re.I)


def is_set(name: str) -> bool:
    return bool(_SET_RE.search(name)) and not _BONUS_RE.search(name) and not multipack(name)


def count_in_pack(text: str) -> Optional[int]:
    """"opak. 19 szt.", "30 tabl." w opisie: tak pisze się tylko o zawartości opakowania, nie o progu promocji."""
    m = _IN_PACK_RE.search(_NOT_SIZE_RE.sub(" ; ", text or ""))
    count = int(m.group(1) or m.group(2)) if m else 0
    return count if count > 1 else None


def size_label(name: str, raw_text: str = "", unit_info: str = "", count: Optional[int] = None,
               counted: bool = False) -> Optional[str]:
    """Wielkość opakowania tak, jak ją wydrukowano: "6 szt.", "300 g", "6 x 500 ml", "150-175 g"; None = nie wiadomo.

    count: liczba sztuk ustalona już dla oferty (pack_count). counted: towar liczony na sztuki (jajka), nie na wagę.
    """
    def number(x: str) -> str:
        x = x.replace(".", ",")
        return x.rstrip("0").rstrip(",") if "," in x else x

    if is_set(name):
        return None
    by_count = counted or PAPER_RE.search(name) or NAPPY_RE.search(name)
    for text in (name, raw_text) if not by_count else ():
        text = _NOT_SIZE_RE.sub(" ; ", text or "")
        m = MULTIPACK_RE.search(text)
        if m and int(m.group(1)) > 1:
            return f"{m.group(1)} x {number(m.group(2))} {m.group(3).lower()}"
        m = _BONUS_RE.search(text)
        if m:
            return f"{number(m.group(1))} {m.group(2).lower()} + {number(m.group(3))} {m.group(4).lower()}"
        m = _RANGE_RE.search(text)
        if m and 0 < float(m.group(1).replace(",", ".")) < float(m.group(2).replace(",", ".")):
            return f"{number(m.group(1))}-{number(m.group(2))} {m.group(3).lower()}"
        m = _SINGLE_SIZE_RE.search(text)
        if m and float(m.group(1).replace(",", ".")) > 0:
            single = f"{number(m.group(1))} {m.group(2).lower()}"
            return f"{count} x {single}" if count and N_PACK_RE.search(text) else single
    if count and count > 1:
        return f"{count} {'rolek' if count > 4 else 'rolki'}" if re.search(r"papier\w* toal|r[eę]cznik\w* pap", name, re.I) else f"{count} szt."
    unit, size = extract_unit_and_quantity(unit_info) if unit_info and not by_count else ("szt.", 0)
    if unit in ("kg", "l") and size:
        small = size < 1
        value = f"{size * 1000 if small else size:.3f}".rstrip("0").rstrip(".").replace(".", ",")
        return f"{value} {('g' if unit == 'kg' else 'ml') if small else unit}"
    return None


def detect_deposit(text: str) -> Optional[str]:
    """Kaucja za butelkę lub puszkę, doliczana przy kasie: '+ kaucja 0,50 zł' albo '+ kaucja'."""
    norm = strip_accents(text or "")
    m = re.search(r"\+\s*kaucj\w*(?:\s*(\d+[,.]\d{2}))?", norm)
    if m:
        return "+ kaucja" + (f" {m.group(1).replace('.', ',')} zł" if m.group(1) else "")
    return "+ kaucja" if re.search(r"bez kaucji|nie zawiera\w* kaucji", norm) else None


def detect_category(name: str) -> str:
    """Kategoria produktu do wyświetlenia (z taksonomii: rodzaj po głównym rzeczowniku nazwy)."""
    from extractor.taxonomy import classify, kind_label
    return kind_label(classify(name))


def detect_conditions(text: str) -> Optional[str]:
    """Wykrywa warunki specjalne promocji (np. karta lojalnościowa, wielopaki)."""
    norm = strip_accents(text)
    conditions = []

    if "aplikacj" in norm or "karta" in norm or "moja biedronka" in norm or "lidl plus" in norm or "skarbonka" in norm or "zappka" in norm or "żappka" in norm or "kaufland" in norm or "carrefour" in norm:
        if "moja biedronka" in norm:
            conditions.append("z aplikacją Moja Biedronka")
        elif "lidl plus" in norm:
            conditions.append("z aplikacją Lidl Plus")
        elif "skarbonka" in norm:
            conditions.append("z kartą Skarbonka Auchan")
        elif "zappka" in norm or "żappka" in norm:
            conditions.append("z aplikacją żappka")
        elif "kaufland" in norm:
            conditions.append("z Kaufland Card")
        elif "carrefour" in norm:
            conditions.append("z aplikacją Mój Carrefour")
        else:
            conditions.append("wymagana aplikacja / karta lojalnościowa")

    if "1+1 gratis" in norm:
        conditions.append("1+1 gratis")
    elif "2+1 gratis" in norm:
        conditions.append("2+1 gratis")
    elif "drugi" in norm and ("taniej" in norm or "%" in norm):
        match = re.search(r"drugi\s+(\d+%)\s+taniej", norm)
        if match:
            conditions.append(f"drugi produkt {match.group(1)} taniej")
        else:
            conditions.append("drugi produkt taniej")
    elif "przy zakupie 2" in norm or "kup 2" in norm:
        conditions.append("przy zakupie min. 2 sztuk")
    elif "przy zakupie 3" in norm or "kup 3" in norm:
        conditions.append("przy zakupie min. 3 sztuk")

    if "limit" in norm:
        match = re.search(r"limit\s+(\d+\s*(?:szt|kg)?)", norm)
        if match:
            conditions.append(f"limit: {match.group(1)}")

    return ", ".join(conditions) if conditions else None

