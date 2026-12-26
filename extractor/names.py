"""Nazwy do pokazania klientowi: bez strzępków metki i napisów z opakowań, bez WIELKICH LITER i oczywistych błędów OCR.

Poprawki liter tylko na słowo, które znamy z pewnej pisowni (dane Dino i Netto nie przechodzą przez OCR, więc "Łaciate"
i "wędzony" są tam zapisane dobrze) i tylko, gdy odczytane słowo samo nie jest tam znane.
"""
import re
from collections import Counter, defaultdict
from typing import Dict, Iterable, List, Optional, Set, Tuple

from models import ProductDeal

from .normalizer import detect_category, strip_accents
from .spelling import Known, unglued, with_marks
from .taxonomy import classify, noun_kind

WORD_RE = re.compile(r"[^\W\d_]+")
# "ZŁ/SZT. KAWA MIELONA…", "49,99 zł/opak."
_PRICE_BIT_RE = re.compile(r"(?:\b\d{1,3}[,.]\d{2}\s*)?(?<![^\W_])(?:z[łl1t]|2t)\s?/\s?(?:szt|opak|kpl|szi)\b\.?|^\d{1,3}[,.]\d{2}\s+(?=[^\W\d_])", re.I)
# Resztki metki i znaków: "Iszt. Piwo Nepo", "•Pomelo", nawias bez pary "PILS (4 500 ml"
_LEFTOVER_RE = re.compile(r"^(?:[I1l]\s?szt\.?\s+|[•*›»·]+\s*)")
_OPEN_PAREN_RE = re.compile(r"\((?:\d\s)?(?=[^)]*$)|(?<![(\[])[\])](?=[^(\[]*$)(?<!\w\))")
_SPLIT_CYJN_RE = re.compile(r"\b([^\W\d_]{2,}cy) (jn[^\W\d_]{1,3})\b", re.I)
_UNITS = {"g", "kg", "ml", "l", "cl", "szt", "opak", "w", "m", "cm", "mm", "t", "x", "but", "zwr"}

# Słowa pisane wielkimi literami także w zwykłej nazwie
_ACRONYMS = {"XXL", "XL", "BIO", "UHT", "WC", "OSM", "SM", "LED", "DIY", "IPA", "APA", "BBQ", "JBB", "DHA", "SPF", "USB", "AA", "AAA",
             "ESL", "BE"}
# Marki, których nie ma w danych Dino i Netto albo są tam rzadko; w nazwie po polsku zostają z wielkiej litery
_BRANDS = set("""
adalbert after eight aleksandria almette alpro always ambi amber amolowicz angelina apetina apis arla artur aviko bacalis bakallan bakalland
bakello bake rolls bakerville barilla bebeto bebiko bebilon beck bella bellasan berlinki bieluch blanc blend bonduelle bosman bref brigitte bult
burn carlsberg carousel carlo cheetos chmielak cif cillit bang cisowianka citra clin coca cola coccolino colgate corega cornetto danio danone
decomorreno delecta delicje develey dolce domestos doritos dr droste drosed dziugas elmex energizer eurowafel exclusive faxe fanta felix finish
fitos fortuna foxy friskies frito lay fritolay frosta galbani gallo garage garso gellwe gerber giotto goplana granarolo grzeski grzeskach gusto
hazy heineken hellena hellmann herbapol hochland hortex hot wheels jacobs jagiello jogobella josera kanapinis kasztelan katarzynki kikkoman kinga
kitkat knoppers knorr kopernik koral kortos kozel krakus krasnystaw kronung kujawski kupiec lacalut lactalis lajkonik lavazza lay leibniz lenor
lisner lorenz lovett loyd lubella lublanka ludwik lwy madero malma manhattan meglio merci mexi milka mieszko minutka mirinda mirko
morliny moonsy mountain dew mullermilk namyslow nescafe nestle nic nac nickal nowel nuvelle okocim olewnik oliwier optivital oreo oro oshee
oskroba oyakata palmolive pastani paweta pedigree pepsi perlage peroni persil perwoll piast piatnica pik nik pilsner pieguski pitufo podravka
president primavera princessa prymat pudliszki pur purina queen supreme raffaello rama rexona roleski sidolux siedlce sielski smakowita
laciata laciate laciaty sokolow snickers mars orbit somat spellbound sprite studentska suempol superfish tabasco tarczynski teekanne tesori tiger turek twix tymbark
urquell valbon vegeta velvet vizir vifon warka weda wedel wedla winiary witt wloclawek woolite woseba wyborowa yuzu zewa zlaty zott
lewiatan lowicz krolewskie lezajsk zywiec kielecki kinder nimm2 dreamies felicja amarena garnier gardinia balcerzak rolnik ducali naturo pampers miedzychod
""".split())
# Pisownia, której w danych Dino i Netto z danego tygodnia może zabraknąć
_KNOWN = """łaciate łaciata łaciaty łowicz łowicka łomża leżajsk żywiec żubr okocim piątnica sokołów tarczyński mlekovita olewnik wedel
żółty żółta żółte świeży świeża świeże świąteczny świąteczna świąteczne świątecznym śliwka śliwki śliwką śliwkowy śliwkowa śliwkowe śliwkowymi
żurawina żurawiną żelatyna krążki pączek pączki łagodny łagodna łagodne mrożony mrożona mrożone wędzony wędzona wędzone truskawka mandarynka
mandarynki wędliniarnia mięsne wkład słoik śmietankowy słodka słodki słodkie białe biała biały masło jabłka jabłko płatki płatkami kapsułki śledzie łosoś pełne śląska śląskie żeberka""".split()
# Marki z kilku słów; każde z osobna to zwykłe słowo
_PHRASES = {tuple(strip_accents(w) for w in p.split()): p.split() for p in (
    "Alpen Gold", "Kraina Wędlin", "Kraina Mięs", "Nasza Spiżarnia", "Plony Natury", "Mroźna Kraina", "Farm Milk", "Well Done", "Prince Polo", "Activ Pet",
    "Daily Cup", "Bella Italia", "Bake Rolls", "Święty Spokój", "Czarna Perła", "Polski Karp", "Jak Dawniej")}


def _key(word: str) -> str:
    return strip_accents(word)


def _is_caps(word: str) -> bool:
    return len(word) > 1 and word.isupper()


def _ogonki(word: str) -> int:
    return sum(c in "ąćęłńóśźż" for c in word)


class NameFixer:
    """trusted: teksty bez OCR (pewna pisownia), names: pozostałe nazwy i opisy z gazetek (liczy się wyraźna większość).

    dictionary: słownik systemu dla słów, których te teksty nie znają."""

    def __init__(self, trusted: Iterable[str], names: Iterable[str], dictionary: Optional[Known] = None):
        self.dictionary = dictionary
        self.trusted: Counter = Counter()
        self.seen: Counter = Counter()
        self.capital: Counter = Counter()        # w środku nazwy z wielkiej litery: marka
        self.lower: Counter = Counter()
        for line in (l for t in trusted for l in t.split("\n")):
            words = WORD_RE.findall(line)
            mixed = any(w.islower() and len(w) > 2 for w in words)
            for i, w in enumerate(words):
                self.trusted[w.lower()] += 1
                if w.islower():
                    self.lower[_key(w)] += 1
                elif i and mixed and w[0].isupper():
                    self.capital[_key(w)] += 1
        self.trusted.update(2 * _KNOWN)
        for name in names:
            self.seen.update(w.lower() for w in WORD_RE.findall(name))
        self.spelling: Dict[str, List[str]] = defaultdict(list)
        self.by_len: Dict[int, List[str]] = defaultdict(list)
        for w in self.trusted.keys() | self.seen.keys():
            if len(w) >= 3:
                self.spelling[_key(w)].append(w)
            if self.trusted[w] >= 2 and len(w) >= 4:
                self.by_len[len(w)].append(w)
        self.cache: Dict[Tuple[str, bool], str] = {}

    # --- litery ---

    def _letters(self, low: str, logo: bool = False) -> str:
        if low in self.trusted or len(low) < 3:
            return low
        # Ta sama nazwa bez ogonków: "wedzony" → "wędzony". Ostatnia litera to odmiana ("zupa" i "zupą"), więc musi się zgadzać
        foreign = any(not c.isascii() and c not in "ąćęłńóśźżüöéèáñ" for c in low)                    # "faşola", "žurawina"
        for counts, least in ((self.trusted, 1 if foreign else 2), (self.seen, 3)):
            same = [w for w in self.spelling.get(_key(low), []) if len(w) == len(low) and counts[w] >= least
                    and (w[-1] == low[-1] or w[-1] not in "ąę") and (_ogonki(w) > _ogonki(low) or foreign and w.isascii())]
            best = max(same, key=lambda w: (counts[w], w), default=None)
            if best and (counts is self.trusted or counts[best] >= 3 * self.seen[low]):
                return best
        brand = logo or _key(low) in _BRANDS or self.capital[_key(low)] > self.lower[_key(low)]
        marked = with_marks(low, self.dictionary) if self.dictionary and not brand else low
        if marked != low:
            return marked
        if self.spelling.get(_key(low), [low]) != [low] or len(low) < 4:
            return low
        # OCR gubi kreskę w "ł": "raciate", "biata"
        fits = [w for w in self.by_len[len(low)] if _one_misread(low, w) and ("ł" in w or self.trusted[w] > 3 * self.seen[low])]
        return fits[0] if len(fits) == 1 else low

    def word(self, token: str, logo: bool = False) -> str:
        """logo: WIELKIE LITERY w nazwie pisanej zwykłymi to marka ("DULANO SELECTION Salami"), której słownik nie zna."""
        low = token.lower()
        if (low, logo) not in self.cache:
            self.cache[low, logo] = self._letters(low, logo)
        fixed = self.cache[low, logo]
        if fixed == low:
            return token
        return fixed.upper() if _is_caps(token) else fixed.capitalize() if token[0].isupper() else fixed

    # --- odstępy ---

    def _known(self, word: str) -> bool:
        return self.trusted[self._letters(word.lower(), logo=True)] >= 2

    def spaces(self, name: str) -> str:
        """"z jagnięciną iwarzywami", "trady cyjny": odstęp zgubiony albo dodany przez OCR, gdy same słowa są pewne."""
        def split(m: "re.Match") -> str:
            apart = by_counts(m)
            pair = unglued(apart, self.dictionary) if self.dictionary and apart == m.group(0) and _key(apart) not in _BRANDS else None
            return " ".join(pair) if pair and not self._known(apart) else apart

        def by_counts(m: "re.Match") -> str:
            word, rest = m.group(0), m.group(0)[1:]
            if word[-1].lower() in "zw" and len(word) > 5 and not self._known(word) and self.seen[word.lower()] < 3 and self.trusted[word[:-1].lower()] >= 2:
                return f"{word[:-1]} {word[-1]}"             # "Serwetkiz motywem"
            if len(rest) < 5 or word[0].lower() not in "izw" or self.trusted[word.lower()] or self._known(word) or not (self._known(rest) or self.trusted[rest.lower()] or self.seen[rest.lower()] >= 3):
                return word
            return f"{word[0]} {rest}"

        words = WORD_RE.sub(split, name).split(" ")
        out = words[:1]
        for w in words[1:]:
            a, known = out[-1], self._known(out[-1] + w)
            if known and a.isalpha() and w.isalpha() and min(len(a), len(w)) > 1 and a.isupper() == w.isupper() \
                    and not (self.trusted[a.lower()] and self.trusted[w.lower()]):
                out[-1] = a + w
            else:
                out.append(w)
        return " ".join(out)

    # --- wielkie litery ---

    def _case(self, m: "re.Match", first: bool) -> str:
        token, text = m.group(0), m.string
        if first:
            return token if token in _ACRONYMS else token.capitalize()
        before, after = text[:m.start()][-1:], text[m.end():][:1]
        if len(token) == 1:                  # "Z", "W", "60 G"; ale "O!MIĘSO", "H&S", "L. CASEI"
            return token if after in ("!", "&", ".") or before == "&" else token.lower()
        if not _is_caps(token):
            return token
        low = token.lower()
        if token in _ACRONYMS or low not in _UNITS and low != "dr" and len(token) <= 4 and not re.search(r"[AEIOUYĄĘÓ]", token):
            return token
        key = _key(token)
        brand = self.capital[key] > 2 * self.lower[key] or key in _BRANDS and self.lower[key] <= self.capital[key]
        return token.capitalize() if brand or low == "dr" else low

    def sentence_case(self, name: str) -> str:
        """"KAWA MIELONA LAVAZZA 250 g" → "Kawa mielona Lavazza 250 g"; "MLEKOVITA Masło polskie" zostaje: tam wielkie litery to marka."""
        words = [w for w in WORD_RE.findall(name) if w.lower() not in _UNITS and len(w) > 1]
        caps = [w for w in words if w.isupper()]
        if not caps or any(w[0].isupper() and not w.isupper() for w in words) or not words[0].isupper() \
                or len(caps) < 2 and len(caps) < len(words) or max(map(len, caps)) < 4:
            return name
        first = next(m.start() for m in WORD_RE.finditer(name))
        name = WORD_RE.sub(lambda m: self._case(m, m.start() == first), name)
        return _with_phrases(name)

    def fix(self, name: str) -> str:
        fixed = _PRICE_BIT_RE.sub(" ", _LEFTOVER_RE.sub("", name))
        fixed = _OPEN_PAREN_RE.sub("", _SPLIT_CYJN_RE.sub(r"\1\2", fixed))
        fixed = drop_package_text(re.sub(r"\s+", " ", fixed).strip(" .,;:/"))
        if len(WORD_RE.findall(fixed)) < 1 or len(fixed) < 3:
            fixed = name
        mixed = any(w.islower() and len(w) > 2 for w in WORD_RE.findall(fixed))
        fixed = self.sentence_case(WORD_RE.sub(lambda m: self.word(m.group(0), mixed and _is_caps(m.group(0))), self.spaces(fixed)))
        return fixed[:1].upper() + fixed[1:]


def _with_phrases(name: str) -> str:
    found = list(WORD_RE.finditer(name))
    for a, b in reversed(list(zip(found, found[1:]))):
        phrase = _PHRASES.get((_key(a.group(0)), _key(b.group(0))))
        if phrase and name[a.end():b.start()] == " ":
            name = name[:a.start()] + " ".join(phrase) + name[b.end():]
    return name


def drop_package_text(name: str) -> str:
    """"Lenor PŁYN DO NACZYŃ LUDWIK" → "PŁYN DO NACZYŃ LUDWIK": gdy nazwa jest WIELKIMI LITERAMI, reszta to napis z opakowania."""
    parts = name.split(" ")
    k = next((i for i, w in enumerate(parts) if len(w) > 2 and w.isupper() and not re.search(r"\d", w)), 0)
    head, rest = " ".join(parts[:k]), " ".join(parts[k:])
    if not k or not any(c.islower() for c in head) or any(noun_kind(w) for w in WORD_RE.findall(head)) or not classify(rest):
        return name
    if k > 2 and re.search(r"(?:^|\s)[^\W\d_a-ząćęłńóśźż]", head):
        return name
    words = [w for w in WORD_RE.findall(rest) if len(w) > 2 and w.lower() not in _UNITS]
    return rest if len(words) >= 2 and all(w.isupper() for w in words[:2]) and not any(w.istitle() for w in words) else name


# Co OCR czyta zamiast "ł" i samogłosek z ogonkiem
_CONFUSED = {frozenset(p) for p in ("tł", "lł", "rł", "fł", "kł", "ił", "il", "oa", "aą", "oą", "eę", "cę", "qą", "uü", "lj")}


def _one_misread(read: str, word: str) -> bool:
    """Jedna litera źle odczytana; ogonki mogą zginąć przy okazji. Ostatnia litera musi się zgadzać (odmiana)."""
    diffs = [(a, b) for a, b in zip(read, word) if a != b]
    real = [d for d in diffs if _key(d[0]) != _key(d[1])]
    return ((read[-1] == word[-1] or _key(read[-1]) == _key(word[-1]) and word[-1] not in "ąę") and len(real) == 1 and len(diffs) <= 2 and frozenset(real[0]) in _CONFUSED
            and ("ł" in real[0] or len(read) >= 7))


def clean_names(deals: List[ProductDeal], fixer: NameFixer) -> List[ProductDeal]:
    out = []
    for d in deals:
        name = fixer.fix(d.name)
        if name != d.name:
            update = {"name": name, "normalized_name": strip_accents(name)}
            if not d.category or d.category == "Inne":
                update["category"] = detect_category(name)
            d = d.model_copy(update=update)
        out.append(d)
    return out


def trusted_texts(deals: Iterable[ProductDeal]) -> Set[str]:
    """Teksty bez OCR: nazwy z danych Dino i opisy z danych Netto."""
    out = set()
    for d in deals:
        if d.store.value in ("Dino", "Netto"):
            out.add(d.name)
            if d.store.value == "Netto" and d.raw_text:
                out.add(d.raw_text)
    return out


def other_texts(deals: Iterable[ProductDeal]) -> Set[str]:
    """Nazwy i opisy odczytane z obrazków; ta sama oferta w bazie i w nowym sync liczy się raz."""
    return {t for d in deals if d.store.value not in ("Dino", "Netto") for t in (d.name, d.raw_text) if t}
