"""Warianty produktu: "mleko" to zwykłe mleko, a nie mleko w proszku; "mleko 2%" to nie "3,2%".

Trzy rodzaje informacji w haśle i w nazwie oferty:
  - procent ("3,2%", "82%") — musi się zgadzać; oferta bez podanego procentu nie jest trafieniem;
  - cecha (FEATURES: "bez laktozy", "bezalkoholowe", "gazowana") — zapisana różnie ("0,0%", "bezalk.", "gaz."),
    więc nie szukamy jej jako słowa, tylko sprawdzamy w nazwie;
  - odmiana danego produktu (MARKED: cukier → puder, ser → camembert).
Hasło bez wariantu oznacza zwykły produkt: oferty z cechą lub odmianą, o którą klient nie prosił,
trafiają do "innych produktów". Nowy przypadek to zwykle jedno słowo dopisane w MARKED.
"""
import re
from dataclasses import dataclass
from functools import lru_cache
from typing import FrozenSet, List, Optional, Tuple

from extractor.normalizer import same_word, strip_accents
from extractor.synonyms import canonical
from extractor.taxonomy import NON_FOOD, classify, head_noun

# Cecha: (wzorzec bez polskich znaków, rodzaje produktów, w których odróżnia wariant od zwykłego produktu)
FEATURES = {
    "bez cukru": (r"(?:bez|zero|0\s?%) cukru|\bzero\b(?! kamien)|\blight\b", {"napoje", "przetwory", "slodycze"}),
    "bez laktozy": (r"bez ?laktoz\w*|\bb/l\b|0\s?% laktozy", {"nabial"}),
    "bezalkoholowe": (r"\bbezalk\w*|(?<![\d.,])0(?:[.,]0)?\s?%(?!\s*(?:alum|cuk|tl))", {"alkohol"}),
    "bezkofeinowe": (r"\bbezkofein\w*|bez kofeiny", {"kawa_herbata"}),
    "bezglutenowe": (r"\bbezgluten\w*|bez glutenu", {"pieczywo", "sypkie"}),
    "w proszku": (r"w proszku", {"nabial", "jaja"}),
    "w puszce": (r"w puszce|w soku|w syropie|\bkrojon\w*", {"owoce_warzywa"}),
    "suszone": (r"\bsuszon\w*|\bgranulowan\w*|\bmielon\w*", {"owoce_warzywa"}),
    "koktajlowe": (r"pomidor\w*(?: \w+)? (?:koktajl|cherry|daktyl|mini|truskawk)\w*|pomidorki|minipomidor", {"owoce_warzywa"}),
    "mokra": (r"\bmokr\w*|saszet\w*|\b[1-9]\d{1,2} g\b", set()),
    "sucha": (r"\bsuch[aey]\b|(?<![\d,.])\d{1,2} kg\b", set()),
    "dla dzieci": (r"dla dzieci|\bjunior\b|\bkids\b|\bdanonk\w*|\bbakus\w*|\bmonte\b", {"kosmetyki", "nabial"}),
    # "Elementy z kurczaka" albo filet to nie cały kurczak
    "w całości": (r"\bcal[yae]\b|\btuszk\w*|^(?:swiez\w* )?(?:kurczak|kaczka|ges|indyk)\b(?!.*\b(?:filet|udk|udzi|skrzyd|element|porcj|mielon|piers|wedzon|pieczon))", set()),
    "niegazowana": (r"\bniegaz\w*|zywiec zdroj|cisowianka(?! perlage)|\bkinga\b|primavera|naleczowianka", set()),
    "gazowana": (r"\bgaz(?:owan\w*|\b\.?)|perlage|nasycon|cechini|muszynian", set()),
    # Gazetka rzadko pisze "żółty": gouda, edam czy tylżycki to ser żółty
    "ser żółty": (r"\bzolt\w*|\b(?:goud|edam|tylz|maasdam|radamer|krolewsk|podlask|morsk|cheddar|ement|emment|"
                  r"mimolett|gruyer)\w*", set()),
}
# Cechy, które w haśle poznajemy inaczej niż w nazwie oferty ("ser gouda" to nie prośba o dowolny żółty)
QUERY_FEATURES = {"gazowana": r"\bgaz(?:owan\w*|\b\.?)", "koktajlowe": r"\bkoktajl\w*|\bcherry\b|\bdaktylow\w*", "niegazowana": r"\bniegaz\w*",
                  "w całości": r"(?<=kurczak )cal\w*|(?<=kurczaka )cal\w*|(?<=kaczka )cal\w*|(?<=kaczki )cal\w*|(?<=indyk )cal\w*|\bcal\w*(?= (?:kurcza|kacz|indy|ges))",
                  "mokra": r"(?<=karma )mokra|(?<=ta )mokra|(?<=sa )mokra|\bsaszet\w*", "sucha": r"(?<=karma )sucha|(?<=ta )sucha|(?<=sa )sucha",
                  "ser żółty": r"\bzolt\w*(?= ser)|(?<=\bser )zolt\w*|(?<=\bsera )zolt\w*|(?<=\bsery )zolt\w*"}
# "pampersy 4", "pieluchy rozmiar 5": rozmiar, a nie liczba paczek ani dzieci w kilogramach
# Wino: gazetka podaje kolor i smak w opisie albo po obcemu w nazwie ("Bianco", "Red"), czasem mówi o nim tylko szczep
WINE_RE = re.compile(r"\bwin(?:o|a|em)\b")
WINE_FEATURES = {
    "czerwone": r"\bczerwon\w*|\bross[oi]\b|\bred\b|\brouge\b|\btinto\b|merlot|cabernet|malbec|tempranillo|s[hy]iraz|syrah|chianti|"
                r"\brioja|primitivo|montepulciano|pinot no?ir|carmenere|zinfandel|negroamaro|sangiovese|bikaver",
    "białe": r"\bbial\w*|\bbianc[oa]\b|\bwhite\b|\bblanco?\b|chardonnay|riesling|sauvignon blanc|pinot (?:grigio|gris)|prosecco|"
             r"\bmuscat|moscato|gewurz|liebfrau|tokaj|verde\b|\bcava\b",
    "różowe": r"\brozow\w*|\brose\b|\brosato\b|\brosado\b",
    "wytrawne": r"(?<!pol)(?<!pol )\bwytrawn\w*|\bbrut\b|\bdry\b", "półwytrawne": r"\bpol ?wytrawn\w*",
    "słodkie": r"(?<!pol)(?<!pol )\bslodk\w*", "półsłodkie": r"\bpol ?slodk\w*",
}
# Dopiski, których gazetka przy tym produkcie nie drukuje, a które niczego nie zmieniają: pizza z gazetki to zawsze mrożona
# albo z lodówki, a kaszka jest dla dzieci
SOFT_WORDS = [(re.compile(r"\bpizz"), re.compile(r"\bmrozon\w*")), (re.compile(r"\bfrytk"), re.compile(r"\bmrozon\w*")),
              (re.compile(r"\b(?:kaszk|parow)"), re.compile(r"\bdla (?:dzieci|dziecka|niemowl\w*)"))]
DIAPERS_RE = re.compile(r"\b(?:pamper|pielu|pants|huggies|dada)")
SIZE_RE = re.compile(r"(?:\brozm\w*\.? ?)?(?<![\d.,-])\b([1-8])\b\+?(?![.,-]?\d)(?! ?(?:-|x\b|szt|opak|pacz|kg|pak\b|\+))")

# Początek nazwy produktu → odmiany, które nie są "po prostu" tym produktem (początki słów, bez polskich znaków)
MARKED = {
    # nabiał i jaja
    "mlek": r"shake|muller|nan\b|bebi|hipp\b|combiotik|nastepn|poczatkow|modyfik|smakow|czekolad|kakaow|truskawk|wanili|banan|kokos|soj|owsian|migdal|"
            r"ryzow|zagesz|skondens|kozi",
    "smietank": r"smietana\b|bita|w sprayu|czekolad|roslin",
    "smietan": r"smietank|bita|w sprayu|roslin",
    "masl(?!ank)": r"klarowan|orzech|roslin|smakow|czosnk|ziol|kakaow|shea",
    "jogurt": r"pitn|do picia|skyr|protein",
    "twarog": r"sernik|\bdeser|rolad",
    r"ser(?:a|em|y|ow)?\b": r"mozzarell|camembert|brie\b|plesn|gorgonzol|burrat|feta|typu? grec|grecki|w kostkach|almette|soser|do smarow|topion|"
           r"twarog|mascarpone|ricott|hallou|grill|kozi|parmezan|grana",
    "jaj": r"przepiorcz|gotowan|barwion",
    # pieczywo
    "chleb": r"tostow|chrupk|z (?:jabl|zuraw|musztard|czosn|oliwk|rodzyn)|czosnkow",
    "bul(?:k|ecz|ek)": r"tart|bao|pizz|z szarp|(?:ham)?burger|hot ?dog|maslan|slodk|z (?:serem|nadz|musztard)",
    "bagiet": r"z (?:masl|czosn|cebul|szynk|nadz)|czosnkow|po zboju",
    # mięso i wędliny
    "kurcza": r"z pieca|wedzon|grillow",
    r"losos|krewet": r"imitac|imiac|kawior|sawior|paluch|kieszonk",
    "wolowin": r"mielon|tatar|suszon",
    "szynk": r"mielon|konserw|drosed|z kurcz|z indyk|wolow|z (?:daniel|jeleni|dzik)|parmensk|szwarcwald|serrano|iberyjsk",
    "kielbas": r"bial|parowkow|surow|dojrzewaj|fuet|chorizo|z ges|z (?:daniel|jeleni|dzik)",
    "parow": r"roslin|wegan|sojow",
    "pasztet": r"roslin|wegan|sojow",
    # warzywa i owoce
    "pomidor": r"suszon",
    "ziemniak": r"ziemniaczk|\w*gotowan|smazon|pieczon|cwiart",
    "ogor": r"snack|kisz|konserw|tradycyjn|malosol|korniszon|kanapkow|chili|curry",
    "marche?w": r"snack|gotowan|tart|z grosz",
    "pieczark": r"marynow|smazon|grill",
    "cebul": r"czerwon|prazon|dymk|szalot",
    "kapust": r"pekinsk|wlosk|czerwon|brukselk",
    "papryk(?!arz)": r"konserw|marynow|jalapen|chili",
    "czosn": r"niedzwiedzi",
    "jabl": r"\d+ ?ml\b|\d ?l\b",          # "Świąteczne Jabłko 750 ml" to napój
    "zurawin": r"do mies",
    r"salat[ay]?\b": r"mix\b",             # główka sałaty to nie mieszanka krojonych liści
    "cynamon": r"lask",
    # sypkie, dodatki
    "cuk(?:ier(?!k)|r)": r"puder|smakow|wanil|trzcin|brazow|kokosow|brzozow|zeluj",
    r"mak[aie]\b": r"ziemniacz|kukurydz|ryzow|kokosow|migdal|zytni|orkisz|pelnoziarn|gryczan|owsian",
    "ryz": r"dmuchan|preparow|do sushi|czarn|dzik|na mleku",
    "kaszk": r"kasza\b|wysokobialk|gryczan|jeczmien|jaglan|\bdeser",
    "kasz(?!k|t)": r"\bkaszka",
    "makaron": r"pelnoziarn|razow|ryzow|sojow|zytni|gryczan|z (?:soczew|ciecierz)",
    r"sol[iea]?\b": r"peklow|do (?:kapiel|zmyw)|epsom|ziolow|czosnk",
    "olej": r"lnian|konopn|kokosow|sezam|ryzow|silnik|tloczon\w* na zimno|ekologicz|z (?:pestek|orzech|awokado|ostrop)",
    "majonez": r"lekki|wegan|czosnk",
    "ketchup": r"pikant|ostr",
    "sos": r"salatkow",
    # napoje, kawa, alkohole
    "wod[ay]": r"smakow|o sm|kokos|z sok|utlen|destyl|demineral",
    "sok": r"pomidor|z?burak|kiszon|marchw|z (?:marchw|burak|kapust)|cytryn|aloes",
    "cola": r"cherry|vanilla|wisni|lime\b",
    "napoj": r"piwn|winn|spirytus|kawow|energet|izoton|vitamin|alpro|roslin|soj|owsian|migdal|kokos|mleczn",
    r"kaw[aye]\b": r"zboz|inka\b|[23]w1|3in1|mrozon|kapsul|na wynos|\d+ ?ml\b|smakow|tommy|czekolad|pistacj|karmel|wanili|orzech",
    "herbat(?!nik)": r"ziol|owocow|malw|miet|rumian|melis|trawien|mrozon|zielon|bial|czerwon|herbaciany ogrod",
    "piw": r"smakow|radler|shandy|grzan|mojito|rosado|limao|na miodzie",
    r"win[oa]?\b": r"grzan|musuj",
    "wodk": r"smakow|cytryn|wisni|pigw|malin|orzech",
    "whisk": r"smakow|honey|apple|cherry",
    # słodycze i przekąski
    "czekolad(?!k)": r"gorzk|bial|do picia",
    "ciastk": r"ciasto\b|z jabl",
    "migdal": r"platk|mielon|slupk|w (?:czekol|karmel)",
    "orzech": r"w (?:czekol|karmel|miod)",
    "waf": r"tortow",
    "frytk": r"kurcz|batat",
    "nugget": r"\bfish|\bryb|wegan|roslin",
    "bateri": r"strzal|pxb|pirotech",
    "burak": r"cwikl|kisz",
    "pizz": r"na wynos|przypraw|spod",
    # chemia i kosmetyki
    "szampon": r"such",
    r"past[ay]\b": r"szczoteczk",
    "chusteczk": r"nawilz|do demakij|dezynf",
    "papier": r"nawilz",
}

_FEATURES = {name: (re.compile(rx), kinds) for name, (rx, kinds) in FEATURES.items()}
_QUERY_RES = {name: re.compile(QUERY_FEATURES.get(name, rx)) for name, (rx, _) in FEATURES.items()}
_MARKED = [(re.compile(r"\b(?:" + head + r")"), re.compile(r"\b(?:" + rx + r")")) for head, rx in MARKED.items()]
_WINE = {name: re.compile(rx) for name, rx in WINE_FEATURES.items()}
_PERCENT_RE = re.compile(r"(?<![\d.,-])(\d{1,3}(?:[.,]\d{1,2})?)\s?%(?!\s*(?:taniej|rabat|gratis))")
# "mleko zwykłe" = bez wariantu (także bez zapisanego "Twojego wariantu")
_PLAIN_RE = re.compile(r"\b(?:zwykl|dowoln)\w*")
# "Piwo Heineken Original, 0.0%", "Coca-Cola lub Coca-Cola Zero": jedna cena na kilka wariantów
_ALTERNATIVES_RE = re.compile(r",(?!\d)|/(?!\d)|;|:|\blub\b|\balbo\b")


def _norm(text: str) -> str:
    return " ".join(strip_accents(text or "").split())


def _percents(norm: str) -> FrozenSet[float]:
    return frozenset(float(p.replace(",", ".")) for p in _PERCENT_RE.findall(norm))


@dataclass(frozen=True)
class Wanted:
    """Hasło klienta rozłożone na produkt i wariant."""
    base: str                          # czego szukać w bazie: "mleko 3,2% bez laktozy" → "mleko"
    extra: str                         # wycięty wariant: "3,2% bez laktozy"
    percents: FrozenSet[float]
    sizes: FrozenSet[str]              # rozmiar pieluch
    features: FrozenSet[str]
    kind: Optional[str]
    head: Optional[re.Pattern]         # wpis z MARKED dla tego produktu
    marked: Optional[re.Pattern]       # odmiany do odrzucenia (None, gdy klient sam napisał odmianę)
    wine: FrozenSet[str] = frozenset()  # kolor i smak wina: szukamy ich także w opisie oferty

    @property
    def precise(self) -> bool:
        """Czy klient chce konkretnego wariantu, którego gazetka może nie podawać."""
        return bool(self.percents or self.sizes or self.features or self.wine)

    def right_wine(self, text: str) -> bool:
        norm = _norm(text)
        return all(_WINE[f].search(norm) for f in self.wine)

    def restore(self, corrected: Optional[str]) -> str:
        """Pełne hasło po poprawieniu literówki w nazwie produktu: 'mlkeo 2%' → 'mleko 2%'."""
        return f"{corrected or self.base} {self.extra}".strip()

    def matches(self, name: str) -> bool:
        """Czy oferta ma wszystko, o co prosił klient, i nie jest wariantem, o który nie prosił."""
        norm = _norm(name)
        if not self.percents <= _percents(norm):
            return False
        if not self.sizes <= set(SIZE_RE.findall(norm)):
            return False
        if not all(_FEATURES[f][0].search(norm) for f in self.features):
            return False
        parts = [p for p in _ALTERNATIVES_RE.split(norm) if p.strip()] or [norm]
        if self.head:   # "Kefir lub jogurt pitny" dla jogurtu: liczy się tylko część o jogurcie
            parts = [p for p in parts if self.head.search(p)] or parts
        return not all(self._is_marked(p) for p in parts)

    def _is_marked(self, part: str) -> bool:
        if self.marked and self.marked.search(part):
            return True
        return any(self.kind in kinds and name not in self.features and rx.search(part)
                   for name, (rx, kinds) in _FEATURES.items())


@lru_cache(maxsize=2048)
def read_query(query: str) -> Wanted:
    query = canonical(query)
    norm = _norm(query)
    kind = classify(query)
    rest, cut, features = norm, [], set()

    def take(rx: re.Pattern) -> bool:
        nonlocal rest
        found = [m.group(0).strip() for m in rx.finditer(rest)]
        cut.extend(found)
        rest = rx.sub(" ", rest)
        return bool(found)

    for head, soft in SOFT_WORDS:
        if head.search(norm):
            rest = soft.sub(" ", rest)
    wine = {name for name, rx in _WINE.items() if take(rx)} if WINE_RE.search(norm) and kind == "alkohol" else set()
    for name, rx in _QUERY_RES.items():
        if take(rx):
            features.add(name)
    percents = _percents(rest)
    take(_PERCENT_RE)
    sizes = frozenset(SIZE_RE.findall(rest)) if DIAPERS_RE.search(rest) else frozenset()
    if sizes:
        take(SIZE_RE)
    plain = _PLAIN_RE.sub(" ", rest)
    base = " ".join(plain.split())
    if not re.search(r"[a-z]{2}", base):   # samo "bezalkoholowe" — nie ma czego wyciąć
        return Wanted(query, "", frozenset(), frozenset(), frozenset(), kind, None, None)
    if not cut and base == norm:
        base = query
    noun = _norm(head_noun(base) or base)
    head, marked = next(((h, rx) for h, rx in _MARKED if h.match(noun)), (None, None))
    if marked and marked.search(_norm(base)):   # wzorce są bez polskich znaków: "pekińska" → "pekinska"
        marked = None   # "ser camembert" może być "pleśniowy"
    return Wanted(base, " ".join(cut), percents, sizes, frozenset(features), kind, head, marked, frozenset(wine))


_PET_RE = re.compile(r"\bdla (ps|kot)(?:a|ow)\b")


def keeps_variant(query: str, shorter: str) -> bool:
    """Czy krótsze hasło mówi o tym samym wariancie: "pomidory w puszce" to nie "pomidory", a "tuńczyk w puszce" to po prostu tuńczyk."""
    full, less = read_query(query), read_query(shorter)
    lost = {f for f in full.features - less.features if not _FEATURES[f][1] or less.kind in _FEATURES[f][1]}
    if full.kind in NON_FOOD and less.kind not in (None, full.kind):         # "puszki dla psa" to nie puszki
        return False
    if set(_PET_RE.findall(_norm(query))) - set(_PET_RE.findall(_norm(shorter))):   # "sucha karma dla kota" to nie "sucha karma": trafiłaby się psia
        return False
    return full.percents <= less.percents and full.sizes <= less.sizes and full.wine <= less.wine and not lost


def _ready_to_drink(wanted: Wanted, deal) -> bool:
    """'Kawa' za 6,50 zł za kubek to gorący napój na wynos, a nie kawa do domu — nazwa tego nie mówi, litry tak."""
    return bool(wanted.marked and wanted.kind == "kawa_herbata" and getattr(deal, "unit", None) == "l")


def split_variants(query: str, deals: List) -> Tuple[List, List]:
    """(oferty z właściwym wariantem, inne warianty tego samego produktu)."""
    wanted = read_query(query)
    # Karma: "85 g" albo "4 kg" mówi, czy to saszetka, czy sucha; bywa tylko w opisie
    pets = wanted.features & {"mokra", "sucha"}
    fits = [d for d in deals if wanted.matches(f"{d.name} {getattr(d, 'size_label', None) or ''}" if pets else d.name) and not _ready_to_drink(wanted, d)
            and (not wanted.wine or wanted.right_wine(f"{d.name} {getattr(d, 'raw_text', '') or ''}"))]
    kept = {id(d) for d in fits}
    return fits, [d for d in deals if id(d) not in kept]


# ---------- Zapisane warianty: "gdy piszę mleko, chodzi mi o 3,2% bez laktozy" ----------

def same_product(a: str, b: str) -> bool:
    wa, wb = a.split(), b.split()
    return len(wa) == len(wb) and all(same_word(x, y) for x, y in zip(wa, wb))


def find_preference(preferences: dict, query: str) -> Optional[Tuple[str, str]]:
    """(słowo, wariant) z ustawień, gdy hasło to samo to słowo — 'mleko 2%' jest już dokładniejsze."""
    return next(((w, v) for w, v in preferences.items() if same_product(w, query)), None)


def with_preference(preferences: dict, word: str, variant: Optional[str]) -> dict:
    """Ustawienia z dopisanym wariantem (pusty wariant usuwa); 'mleka' zastępuje 'mleko'."""
    out = {w: v for w, v in preferences.items() if not same_product(w, word)}
    if variant:
        out[word] = variant
    return out


def preferred_query(word: str, variant: str) -> str:
    """'mleko' + '3,2% bez laktozy' → 'mleko 3,2% bez laktozy'; 'masło' + 'masło klarowane' → 'masło klarowane'."""
    if any(same_word(w, word.split()[0]) for w in variant.split()):
        return variant.lower()
    return f"{word} {variant}".lower()
