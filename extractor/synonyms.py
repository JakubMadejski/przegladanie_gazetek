from typing import List, Optional, Set, Tuple
from .normalizer import same_word, strip_accents

# W gazetkach energetyk to często sama marka ("Napój Monster") albo skrót ("Napój energet.")
ENERGY_DRINKS = ["energetyczn", "energetyk", "energet", "monster", "red bull", "tiger", "bepower", "be power", "kong strong"]

# Słownik synonimów, powiązanych marek i pojęć handlowych w polskich sklepach
SYNONYM_GROUPS = {
    "energetyk": ENERGY_DRINKS,
    "energetyki": ENERGY_DRINKS,
    "energy": ENERGY_DRINKS,
    "monster": ["monster", "energetyczn"],
    "redbull": ["red bull", "energetyczn"],
    "tiger": ["tiger", "energetyczn"],
    "wodka": ["wodka", "zubrowka", "bocian", "soplica", "wyborowa", "finlandia", "krupnik", "pan tadeusz", "absolut", "alkohol"],
    "wodki": ["wodka", "zubrowka", "bocian", "soplica", "wyborowa", "finlandia", "krupnik", "alkohol"],
    "alkohol": ["wodka", "piwo", "wino", "zubrowka", "bocian", "soplica"],
    "alkohole": ["wodka", "piwo", "wino", "zubrowka", "bocian", "soplica"],
    "zubrowka": ["zubrowka", "wodka"],
    "bocian": ["bocian", "wodka"],
    "soplica": ["soplica", "wodka"],
    "wyborowa": ["wyborowa", "wodka"],
    "finlandia": ["finlandia", "wodka"],
    "krupnik": ["krupnik", "wodka"],
    "piwo": ["piwo", "zywiec", "tyskie", "browar", "jasne pelne"],
    "piwa": ["piwo", "zywiec", "tyskie", "browar", "jasne pelne"],
    "chipsy": ["chipsy", "czipsy", "lays", "crunchips", "chrupki"],
    "czipsy": ["chipsy", "czipsy", "lays", "crunchips", "chrupki"],
    "chrupki": ["chipsy", "czipsy", "lays", "crunchips", "chrupki"],
    "parowki": ["parowki", "berlinki", "morliny"],
    "parowka": ["parowki", "berlinki", "morliny"],
    "jajka": ["jaja", "jajka", "chowaniec", "nioska"],
    "jaja": ["jaja", "jajka", "chowaniec", "nioska"],
    "maslo": ["maslo"],
    "mleko": ["mleko"],
    "kurczak": ["kurczak", "filet z piersi"],
    "filet": ["filet", "kurczak"],
    "schab": ["schab", "wieprzow"],
    "kawa": ["kawa", "lavazza", "jacobs", "tchibo"],
    "papier": ["papier", "velvet", "floralys", "regina"],
    "proszek": ["proszek", "kapsulki", "ariel", "persil"],
    "pranie": ["proszek", "kapsulki", "ariel", "persil"],
    "kapsulki": ["kapsulki", "ariel", "persil", "pranie"],
    "cola": ["coca cola", "cola", "pepsi"],
    "pieluchy": ["pieluchy", "pieluszki", "pieluchomajtki", "pampers", "huggies", "dada", "pantsy"],
    "pampersy": ["pampers", "pieluchy", "pieluszki", "pantsy"],
    "woda": ["woda", "zywiec zdroj", "saguaro", "cisowianka"],
    "pomidory": ["pomidor", "pomidory"],
    "pomidor": ["pomidor", "pomidory"],
    "jablka": ["jablka", "jablko", "szampion", "ligol", "jonagold"],
    "jablko": ["jablka", "jablko", "szampion", "ligol", "jonagold"],
    "banany": ["banan", "banany"],
    "banan": ["banan", "banany"],
    "ser": ["ser", "gouda"],
    "czekolada": ["czekolada", "milka", "fin carre"],
    "sledz": ["sledz", "sledzie", "sledziow"],
    "sledzie": ["sledz", "sledzie", "sledziow"],
    "twarog": ["twarog", "twarogow"],
    "szyneczka": ["szynka"],
    "bulka": ["bulka", "bulki"],
    "bulki": ["bulka", "bulki"],
    "soczek": ["soczek", "soczki", "sok"],
    "soczki": ["soczek", "soczki", "sok"],
    "slodycze": ["czekolada", "milka", "baton", "ciastka", "chipsy"]
}

# Różne słowa na to samo: "Udo z kurcząt" to udka z kurczaka
SAME_THING = [
    ("udka", "udko", "udek", "udo", "uda"),
    ("kurczak", "kurczaka", "kurczaki", "kurczat", "kurczeta", "kurcze"),
]


def same_thing(word: str) -> Tuple[str, ...]:
    """Inne słowa na ten sam produkt, bez polskich znaków ('udka' → 'udo', 'uda'...)."""
    return next((tuple(w for w in group if w != word) for group in SAME_THING if word in group), ())


# Końcówki fleksyjne w języku polskim do prostego rdzeniowania (stemmingu)
POLISH_SUFFIXES = [
    "ami", "ach", "ego", "emu", "ych", "ich",
    "owie", "om", "em", "ie", "owi", "ow", "ow",
    "ka", "ki", "ce", "ku", "ek",
    "y", "i", "e", "a", "u", "ą"
]


def stem_polish_word(word: str) -> str:
    """Upraszcza polskie słowo odcinając typowe końcówki deklinacyjne/liczby mnogiej."""
    norm = strip_accents(word)
    if len(norm) <= 3:
        return norm
    for suffix in POLISH_SUFFIXES:
        if norm.endswith(suffix) and len(norm) - len(suffix) >= 3:
            return norm[:-len(suffix)]
    return norm


def expand_search_terms(query: str) -> List[str]:
    """Zwraca listę słów kluczowych i synonimów dla zapytania.

    Literówek tu nie poprawiamy: robi to wyszukiwarka w ostatnim kroku i mówi o tym klientowi.
    """
    norm = strip_accents(query)
    tokens = [t for t in norm.split() if len(t) > 1]

    expanded: Set[str] = set(tokens)
    expanded.update(SYNONYM_GROUPS.get(norm, []))
    for tok in tokens:
        expanded.update(SYNONYM_GROUPS.get(tok, []))
        # Sprawdzamy po rdzeniu słowa — tylko dla słów spoza słownika: 'wódka' i 'woda' mają ten sam
        # rdzeń 'wod', ale to różne produkty
        stem = stem_polish_word(tok)
        expanded.add(stem)
        if tok in SYNONYM_GROUPS:
            continue
        for key, syns in SYNONYM_GROUPS.items():
            if stem == stem_polish_word(key) or same_word(tok, key):
                expanded.update(syns)

    return list(expanded)


def kind_brands(word: str) -> Tuple[Optional[str], List[str]]:
    """Marki, które znaczą dokładnie to, co hasło, i rodzaj produktu, w którym to obowiązuje.

    'energetyki' → napoje Monster, Red Bull...; poza napojami już nie ('Zabawka Hot Wheels Monster Trucks').
    """
    if word == "energy" or word.startswith("energetyk"):
        return "napoje", ENERGY_DRINKS
    return None, []
