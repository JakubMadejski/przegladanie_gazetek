"""Czyta listę zakupów napisaną tak, jak piszą ludzie: nagłówki, notatki, skróty, miary kuchenne, kilka rzeczy w wierszu.

`read_list` oddaje dla każdego wiersza jego pozycje: ilość, jednostkę, nazwę i notatkę z nawiasu. Nazwy zostają tak, jak
wpisał je klient (bez ilości i dopisków); literówki, zdrobnienia i warianty rozumie dopiero wyszukiwanie.
"""
import re
from typing import Callable, List, NamedTuple, Optional, Tuple

from extractor.normalizer import strip_accents
from extractor.synonyms import canonical
from extractor.taxonomy import classify, noun_kind
from models import StoreName

# Ilości pisane słowami: 'pół kg karpia', 'półtora litra mleka', 'dwa masła', 'kilo jabłek'
NUMBER_WORDS = {
    "półtora": 1.5, "poltora": 1.5, "pół": 0.5, "pol": 0.5, "ćwierć": 0.25, "cwierc": 0.25,
    "jeden": 1, "jedna": 1, "jedno": 1, "dwa": 2, "dwie": 2, "trzy": 3, "cztery": 4, "pięć": 5,
    "piec": 5, "sześć": 6, "szesc": 6, "siedem": 7, "osiem": 8, "dziewięć": 9, "dziewiec": 9,
    "dziesięć": 10, "dziesiec": 10,
}
# Naczynia i opakowania: 'karton mleka', 'główka sałaty', '3 puszki tuńczyka'
CONTAINER = (r"karton(?:y|ów|ow|ik|iki)?|kostk(?:a|i|ę|e)|kostek|g[łl][óo]wk(?:a|i|ę|e)|g[łl][óo]wek|p[ęe]czk(?:i|a)|p[ęe]czek|tack(?:a|i|ę|e)|"
             r"tacek|s[łl]oik(?:i|a|ów|ow)?|s[łl]oicz(?:ek|ki)|butelk(?:a|i|ę|e)|butelek|butl(?:a|i|ę|e)|puszk(?:a|i|ę|e)|puszek|bochen(?:ek|ki|ka)|"
             r"siatk(?:a|i|ę|e)|siatek|tabliczk(?:a|i|ę|e)|tabliczek|tabl\.?|torebk(?:a|i|ę|e)|torebek|wor(?:ek|ki|ka)|worecz(?:ek|ki)|"
             r"kub(?:ek|ki|ka)|kubecz(?:ek|ki)|pude[łl]k(?:o|a)|pude[łl]ek|wi[ąa]zk(?:a|i|ę|e)|doniczk(?:a|i|ę|e)|bukiet|blok|tubk(?:a|i|ę|e)|"
             r"saszetk(?:a|i|ę|e)|saszetek|ki[śs][ćc](?:i|mi)?|p[ęe]t(?:o|a|ko|ka)|ga[łl][ąa]zk(?:a|i|ę|e)|wianusz(?:ek|ki)|la[sk]k(?:a|i|ę|e)")
# Miary z przepisu: ile by ich nie było, kupuje się jedno opakowanie
KITCHEN = (r"szklan(?:k(?:a|i|ę|e)|ek)|[łl]y[żz](?:k(?:a|i|ę|e)|ek|ecz\w+)|szczypt(?:a|y|ę|e)|gar[śs][ćc](?:i|mi)?|z[ąa]b(?:ek|ki|k[óo]w)|"
           r"plast(?:er|ry|r[óo]w|erk[óo]w|erki|erek)|kropl(?:a|i|e|ę)|kawa[łl](?:ek|ki|k[óo]w)")
UNIT_WORDS = [
    (r"kg|kilo(?:gram(?:a|y|ów|ow)?)?", "kg", 1.0),
    (r"dkg|dag|deko|dekagram(?:a|y|ów|ow)?", "g", 10.0),
    (r"g|gr|gram(?:a|y|ów|ow)?", "g", 1.0),
    (r"ml|mililitr(?:a|y|ów|ow)?", "ml", 1.0),
    (r"l|litr(?:a|y|ów|ow)?", "l", 1.0),
    (r"szt|sztuk[iaęe]?", "szt", 1.0),
    (r"opak(?:owani[ea]|owań|owan)?|op|paczk(?:a|i|ę|e)|paczek|paczuszk(?:a|i|ę|e)", "opak", 1.0),
    (r"rol(?:ek|ki|ka|kę)", "rolek", 1.0),
    (r"tuzin(?:y|a)?", "szt", 12.0),
    (r"zgrzew(?:k(?:a|i|ę|e)|ek)", "szt", 6.0),
    (r"skrzyn(?:k(?:a|i|ę|e)|ek)", "szt", 20.0),
    (CONTAINER, "container", 1.0),
    (KITCHEN, "kitchen", 1.0),
]
WEIGHT_UNITS = ("kg", "g", "l", "ml")
# Towar, o którym mówi się w sztukach, a kupuje opakowanie: "10 jajek", "30 tabletek do zmywarki"
PIECES_RE = re.compile(r"\bjaj|\brol(?:ek|ki)\b|kapsul|tablet|saszet|toreb|chustecz|pieluch|pielusz|pampers|podpas|serwet|\bwork(?:i|ow)\b")
PREPOSITIONS = {"z", "ze", "do", "w", "we", "na", "dla", "o", "od", "po", "bez"}

_NUM = r"\d+(?:[.,]\d+)?|" + "|".join(sorted(NUMBER_WORDS, key=len, reverse=True))
_UNIT = "|".join(f"(?:{u})" for u, _, _ in UNIT_WORDS)
AMOUNT_HEAD_RE = re.compile(rf"^(?P<num>{_NUM})?\s*(?:x\s*)?(?P<unit>{_UNIT})?\.?\s+(?:z\s+)?(?P<rest>.+)$")
AMOUNT_TAIL_RE = re.compile(rf"^(?P<rest>.+?)\s*[-–:,]?\s+(?:x\s*)?(?P<num>{_NUM})\s*(?:x\b)?\s*(?P<unit>{_UNIT})?\.?$")
_UNIT_TAIL_RE = re.compile(rf"^(?P<rest>.+?)\s+(?P<unit>(?!saszet)(?:{CONTAINER})|zgrzewka|skrzynka)$")
_MIDDLE_RE = re.compile(rf"^(?P<name>[^\d]+?)\s+(?P<amount>(?:{_NUM})\s*(?:kg|dag|dkg|g|l|ml|szt|op|opak|paczki|paczek)\b\.?)\s+(?P<more>[^\d]+)$")
# Liczba przy tych nazwach to rozmiar albo numer mleka, a nie liczba paczek
SIZE_NAME_RE = re.compile(r"pampers|pielu(?:ch|sz)|pants|huggies|dada|rozmiar|rozm\b|bebi|modyfikowan|nast[eę]pne|\bnan\b|\bhipp\b|\b(?:nr|numer|typ)$", re.I)
COUNT_X_RE = re.compile(r"^(?P<num>\d+(?:[.,]\d+)?)\s*[x×*]\s*(?P<rest>[^\d\s].*)$|^(?P<rest2>.+?)\s*[x×*]\s*(?P<num2>\d+(?:[.,]\d+)?)$")
# "woda 6x1,5l", "6 x 1,5 l wody", "piwo 4x0,5": sztuki razy wielkość jednej
_SIZE = r"(?P<n>\d{1,2})\s*(?:szt\.?\s*)?[x×*]\s*(?:po\s*)?(?P<size>\d+(?:[.,]\d+)?)\s*(?P<unit>kg|g|ml|l)?\b\.?"
_TIMES_RE = re.compile(rf"^(?P<rest>.+?)\s+{_SIZE}$|^(?P<n2>\d{{1,2}})\s*[x×*]\s*(?P<size2>\d+(?:[.,]\d+)?)\s*(?P<unit2>kg|g|ml|l)\s+(?P<rest2>.+)$")
_N_PACK_RE = re.compile(r"\b(?P<n>\d{1,2}|dwu|trzy|cztero|sze[śs]cio|o[śs]mio)\s*-?\s*(?:pak|pack)\w*\b", re.I)
_N_PACK_WORDS = {"dwu": 2, "trzy": 3, "cztero": 4, "szescio": 6, "osmio": 8}
_FRACTIONS = [(re.compile(r"(?<![\d/])1\s?/\s?2(?![\d/])|½"), "0,5"), (re.compile(r"(?<![\d/])1\s?/\s?4(?![\d/])|¼"), "0,25"),
              (re.compile(r"(?<![\d/])3\s?/\s?4(?![\d/])|¾"), "0,75")]
_RANGE_RE = re.compile(r"(?<![\d.,])\d{1,2}\s?[-–]\s?(\d{1,2})(?![\d.,%])")      # "2-3 cebule": kupujemy trzy

# "mleko 3,2", "śmietana 18", "masło 82" bez znaku % to zawartość tłuszczu, nie liczba sztuk
FAT_RE = re.compile(r"\b(?:(?:mlek|jogurt|kefir)\w* (?:0,5|1,5|3,2)|[śs]mietan\w* (?:12|18|22|30|36)|mas[łl]\w* 8[23])"
                    r"(?=$| (?!(?:kg|g|gr|l|ml|litr\w*|szt\w*|opak\w*|%)(?:\W|$)))")


def _number(tok: Optional[str]) -> Optional[float]:
    if not tok:
        return None
    if tok in NUMBER_WORDS:
        return float(NUMBER_WORDS[tok])
    return float(tok.replace(",", "."))


def _unit(tok: Optional[str]) -> Tuple[Optional[str], float]:
    if not tok:
        return None, 1.0
    for pattern, unit, factor in UNIT_WORDS:
        if re.fullmatch(pattern, tok):
            return unit, factor
    return None, 1.0


def _pack_unit(product: str) -> Optional[str]:
    """'opak' przy towarze liczonym na sztuki, żeby '2 opak. jajek' nie znaczyło dwóch jajek; inaczej None."""
    return "opak" if PIECES_RE.search(strip_accents(product)) else None


def _is_product(name: str) -> bool:
    return classify(canonical(name)) is not None


def parse_amount(part: str) -> Tuple[float, Optional[str], str]:
    """Rozdziela ilość i nazwę: '2x masło', 'pół kg karpia', 'mleko 2 l', 'kilo jabłek', 'masło x2', 'karton mleka'."""
    part = " ".join(part.split())
    for rx, value in _FRACTIONS:
        part = rx.sub(value, part)
    part = FAT_RE.sub(r"\g<0>%", _RANGE_RE.sub(r"\1", part))
    m = _N_PACK_RE.search(part)
    if m and _N_PACK_RE.sub("", part).strip():
        count = _N_PACK_WORDS.get(strip_accents(m.group("n"))) or int(m.group("n"))
        return float(count), None, " ".join(_N_PACK_RE.sub(" ", part).split())
    m = _TIMES_RE.match(part)
    if m:
        rest, n, size, unit = ((m.group("rest"), m.group("n"), m.group("size"), m.group("unit")) if m.group("rest")
                               else (m.group("rest2"), m.group("n2"), m.group("size2"), m.group("unit2")))
        unit = unit or ("l" if classify(rest) in ("alkohol", "napoje") else None)
        return float(n), None, f"{rest} {size}{unit}" if unit else rest
    m = COUNT_X_RE.match(part)
    if m:
        num, rest = (m.group("num"), m.group("rest")) if m.group("num") else (m.group("num2"), m.group("rest2"))
        rest = rest.strip()
        return float(num.replace(",", ".")), _pack_unit(rest), rest       # "2x jajka" to 2 opakowania, nie 2 jajka
    if re.search(r"\bwor(?:ki|k[óo]w)\b.* \d+ ?l$", part):
        return 1.0, None, part                                            # "worki na śmieci 60l": wielkość worka

    for regex in (AMOUNT_HEAD_RE, AMOUNT_TAIL_RE, _UNIT_TAIL_RE):
        m = regex.match(part)
        num = m.groupdict().get("num") if m else None
        if not m or not (num or m.group("unit")):
            continue
        rest = m.group("rest").strip()
        if regex is AMOUNT_TAIL_RE and not m.group("unit") and SIZE_NAME_RE.search(rest):
            continue  # 'pampersy 4' to rozmiar, nie 4 paczki
        unit, factor = _unit(m.group("unit"))
        if num is None and unit is None or not rest:
            continue
        if unit in ("container", "kitchen") or regex is _UNIT_TAIL_RE:
            # "kostka do wc", "torebki prezentowe", "kostki rosołowe" to nazwy, a nie miary
            words = rest.split()
            if words[0] in PREPOSITIONS or words[-1] in PREPOSITIONS or not (_is_product(rest) or num and unit == "container"):
                continue
        qty = _number(num)
        if qty is None:
            qty = 1.0  # 'kilo jabłek', 'litr mleka'
        if unit is None and num and re.fullmatch(r"\d+[.,]\d+", num) and classify(canonical(rest)) in ("alkohol", "napoje"):
            unit = "l"                                                    # "wódka 0,7", "woda 1,5"
        elif unit is None and num and re.fullmatch(r"\d+[.,]\d+", num) and _is_product(rest):
            unit = "kg"                                                   # "ziemniaki 1,5"
        if unit == "kitchen":
            qty, unit = 1.0, None
        elif unit == "container":
            tea = "herbat" in strip_accents(rest) and re.match(r"toreb|saszet", m.group("unit")) and qty >= 10
            unit = "torebek" if tea else _pack_unit(rest)
        elif unit == "szt":
            unit = None
        elif unit == "opak":
            unit = _pack_unit(rest)
        if unit not in WEIGHT_UNITS:
            qty = max(1.0, float(round(qty)))  # 'pół chleba' to i tak jeden bochenek
        if regex is AMOUNT_TAIL_RE and _UNIT_TAIL_RE.match(rest):                # "ziemniaki worek 5 kg"
            rest = parse_amount(rest)[2]
        if unit is None and num and qty >= 50 and not PIECES_RE.search(strip_accents(rest)):
            unit = "ml" if classify(canonical(rest)) in ("alkohol", "napoje") else "g"      # "mascarpone 250" to gramy, a nie sztuki
        if unit == "rolek" and re.fullmatch(r"papier\w*", rest):
            rest = "papier toaletowy"
        return qty * factor, unit, rest
    m = _MIDDLE_RE.match(part)                                            # "pizza 2 szt mrożona"
    if m:
        qty, unit, name = parse_amount(m.group("amount") + " " + m.group("name"))
        return qty, unit, f"{name} {m.group('more')}"
    return 1.0, None, part


# ---------- Wiersz listy ----------

class Entry(NamedTuple):
    quantity: float
    unit: Optional[str]
    query: str
    note: Optional[str] = None      # "dla Zosi" z "jogurt (dla Zosi)"


_BULLET_RE = re.compile(r"^\s*(?:\[[ x✓✔]?\]|\d{1,2}[.)](?=\s+[^\W\d_])|[^\w(\[]+)\s*", re.I)
_OPENING_RE = re.compile(
    r"^(?:(?:chc[eę]|chcia[łl]\w*(?: bym)?|musz[eę]|musimy|trzeba|prosz[eę]|mo[żz]esz|pami[eę]taj|nie zapomnij)\s+(?:te[żz]\s+)?(?:kupi[ćc]\b|o\b)|"
    r"gdzie najtaniej kupi[eę]|szukam|por[óo]wnaj|ile kosztuj[eą]|jaka jest cena|lista zakup[óo]w|koszyk|kup(?:i[ćc]|cie|my)?|trzeba|prosz[eę]|hej|"
    r"cze[śs][ćc]|no to|no|i|oraz|jeszcze|te[żz]|mo[żz]e(?: by[ćc])?|jaki[śs]|jakie[śs]|jak[aą][śs]|troch[eę]|kilka|par[eę]|aha|ew\.?|ewentualnie|we[źz]|"
    r"dodatkowo|koniecznie|plus|do tego|zakupy|oko[łl]o|ok\.?|z(?= (?:\d|dw|trzy|kilo))|ze(?= (?:\d|dw|trzy)))(?![\w-])[\s:,.]*", re.I)
_ENDING_RE = re.compile(r"[\s,]+(?:te[żz]|prosz[eę]|jeszcze|pls|plis|koniecznie|itp\.?|itd\.?|ok\.?|oko[łl]o)$", re.I)
# "jedzenie dla psa i kota" to dwie rzeczy; "schabowe na obiad 4 osoby", "papier duża paka", "ciasto jakieś": dopisek nic nie zmienia
_FOR_BOTH_RE = re.compile(r"\b((?:such|mokr)?\w* ?\w+) dla (psa|kota) i (?:dla )?(psa|kota)\b")
_ASIDE_RE = re.compile(r"(?<!\bco[śs])\s+(?:na (?:obiad|kolacj\w+|[śs]niadani\w+|jutro|sobot\w+|niedziel\w+|[śs]wi[ęe]ta)(?:\s+(?:dla )?\d+ os\w+)?|(?:dla )?\d+ os[óo]b\w*|"
                       r"(?:du[żz]\w+|ma[łl]\w+) (?:pak\w+|paczk\w+|opakowani\w+)|jaki[śs]|jakie[śs]|jak[aą][śs])$", re.I)
_CHATTER = {"dzieki", "dziekuje", "hej", "czesc", "aha", "itp", "itd", "pozdrawiam", "buziaki", "ok", "prosze", "zakupy", "lista", "to wszystko", "pa"}
# Nagłówki działów: "Nabiał:", "chemia - płyn do naczyń"
_HEADINGS = {"nabial", "warzywa", "owoce", "warzywa i owoce", "owoce i warzywa", "mieso", "miesa", "wedliny", "mieso i wedliny", "pieczywo", "chemia",
             "kosmetyki", "napoje", "slodycze", "inne", "rozne", "mrozonki", "sypkie", "produkty sypkie", "przyprawy", "dom", "dzieci", "dziecko", "zwierzeta",
             "apteka", "lista", "zakupy", "spozywcze", "drogeria", "alkohol", "alkohole", "sniadanie", "obiad", "kolacja", "przekaski", "reszta", "piekarnia",
             "do domu", "koniecznie", "wazne", "opcjonalnie"} | {strip_accents(s.value) for s in StoreName}
_STORES = {strip_accents(s.value) for s in StoreName}
_ABBREVIATIONS = [(re.compile(rf"\b{short}\.", re.I), full) for short, full in (
    (r"pap(?=\. ?toal)", "papier"), (r"toal(?:et)?", "toaletowy "), (r"r[ęe]cz(?:n)?", "ręczniki "), (r"nacz", "naczyń "), (r"konc", "koncentrat "),
    (r"ziemn", "ziemniaki "), (r"nieg(?:az)?", "niegazowana "), (r"gaz", "gazowana "), (r"jab[łl]k?", "jabłkowy "), (r"pomar", "pomarańczowy "),
    (r"[żz][óo][łl]", "żółty "), (r"jog", "jogurt "), (r"nat", "naturalny "), (r"kurcz", "kurczak "), (r"[śs]miet", "śmietana "), (r"past", "pasta "),
    (r"czek", "czekolada "), (r"majon", "majonez "), (r"marg", "margaryna "), (r"mro[żz]", "mrożony "), (r"w[ęe]dz", "wędzony "), (r"miel", "mielone "),
    (r"kie[łl]b", "kiełbasa "), (r"miner", "mineralna "), (r"rozp", "rozpuszczalna "), (r"homog", "homogenizowany "), (r"wiej", "wiejski "),
    (r"czerw", "czerwone "), (r"m[ąa]k", "mąka "), (r"mak(?:ar)?", "makaron "), (r"piecz", "pieczywo "), (r"warz", "warzywa "), (r"natur", "naturalny "),
    (r"b(?=\. ?laktoz)", "bez "), (r"pomid", "pomidorowy "))]
# Przecinek między cyframi to ułamek ("1,5 l mleka"), nie separator
_SEPARATOR_RE = re.compile(r",(?!\d)|(?<!\d),|[;\n]|\s+(?:oraz|i|&)\s+|(?<=[^\W\d_])\s*\+\s*(?=[^\W\d_])|\s+/\s+")
_ALTERNATIVE_RE = re.compile(r"\s+(?:lub|albo|ewentualnie|ew\.|czy)\s+|(?<=[^\W\d_]{3})/(?=[^\W\d_]{3})")
_NOTE_RE = re.compile(r"\s*\(([^()]*)(?:\)|$)")
_NOTE_AMOUNT_RE = re.compile(rf"^(?:ok\.?\s*|oko[łl]o\s*)?(?P<amount>x?\s*(?:{_NUM})\s*(?:{_UNIT})?\.?|(?:{CONTAINER}))(?:[\s,;]+(?P<left>.*))?$")

# Kilka produktów bez przecinka. Słowa, od których zaczyna się pozycja, a których nie ma wśród rzeczowników leksykonu
_HOUSEHOLD = {"papier", "szampon", "mydlo", "plyn", "proszek", "pasta", "reczniki", "worki", "gabki", "karma", "ocet", "domestos", "chusteczki", "pampersy",
              "pieluchy", "zwirek", "kapsulki", "tabletki", "zel", "dezodorant", "podpaski", "folia", "serwetki", "baterie", "znicze"}
# To drugie słowo mówi, jaki produkt, a nie co jeszcze kupić: "ser gouda", "makaron nitki", "mięso mielone", "kiełbasa śląska"
_KIND_OF = {"gouda", "edamer", "feta", "mozzarella", "camembert", "brie", "parmezan", "ricotta", "mascarpone", "gorgonzola", "halloumi", "nitki", "swiderki",
            "lazanki", "penne", "spaghetti", "tagliatelle", "kajzerki", "kajzerka", "grahamka", "grahamki", "mielone", "krakowska", "podwawelska", "slaska",
            "wolowe", "wieprzowe", "drobiowe", "gulaszowe", "gulasz", "salami", "chili", "parowki", "zytni", "nutella", "tymbark", "kubus", "pepsi", "cola",
            "fanta", "danio", "jogobella", "skyr", "actimel", "mieso", "udka", "udko", "skrzydelka", "skrzydla", "poledwiczki", "poledwiczka", "nuggets",
            "czekoladki", "ziola", "natka", "korniszony", "kakao", "krem", "budyn", "deser", "platki", "musli", "maki", "mieszanka", "pestki", "nasiona",
            "aromat", "bulgur", "kuskus", "babka", "ciasto", "kulki", "drink", "mus", "przecier"}
_CUT_WORDS = {"natka", "filet", "filety", "piers", "piersi", "udka", "udko", "udo", "uda", "skrzydelka", "skrzydla", "nogi", "noga", "podudzie", "podudzia", "watrobka",
              "zoladki", "serca", "poledwiczki", "poledwiczka", "lopatka", "tusz", "tuszka", "kotlety", "kotlet", "gulasz", "kawalki", "konserwa", "platy", "mieso"}
# Po tych słowach kolejny rzeczownik to smak albo skład: "jogurt truskawka", "pizza salami", "karma kurczak"
_FLAVOURED = {"jogurt", "jogurty", "serek", "sok", "soki", "nektar", "napoj", "dzem", "konfitura", "mus", "syrop", "herbata", "lody", "woda", "piwo", "wodka",
              "galaretka", "kisiel", "budyn", "ciasto", "ciastka", "cukierki", "zelki", "krem", "zupa", "sos", "pasta", "salatka", "pizza", "kanapka", "pierogi",
              "zapiekanka", "nalesniki", "krokiety", "uszka", "karma", "czekolada", "baton", "wafle", "wafelki", "chipsy", "chrupki", "deser", "nalewka",
              "likier", "smoothie", "danie", "hot", "burger", "tortilla", "bulion", "barszcz", "przyprawa", "pasztet", "lizaki", "mleczko", "mieszanka", "olej",
              "platki", "musli", "granola", "przekaska", "paluszki", "szynka", "ziola", "ocet"}

Together = Callable[[str, str], bool]


def _starts_item(word: str) -> bool:
    plain = strip_accents(word)
    if _unit(word)[0]:
        return False                                       # "bochenek chleba"
    return plain in _HOUSEHOLD or noun_kind(plain) is not None


def split_run(text: str, together: Together = lambda a, b: False) -> List[str]:
    """Pozycje wpisane bez przecinków: '2 mleka 1 chleb 10 jajek', 'ziemniaki 2 kg cebula 1 kg', 'chleb masło ser'.

    Dzielimy tylko, gdy każda część jest produktem, który znamy; together(a, b) mówi, że gazetki piszą te słowa razem.
    """
    amount = re.compile(rf"(?<![\w.,])(?:{_NUM})\s*(?:x\s*)?(?:(?:{_UNIT})\b)?(?![\w%,]|\.\d)\.?")
    spans = [m.span() for m in amount.finditer(text)]
    if len(spans) > 1 or spans and spans[0][0] > 0 and spans[0][1] < len(text):
        cuts = [s for s, _ in spans] if spans[0][0] == 0 else [0] + [e for _, e in spans]
        parts = [text[a:b].strip(" -:") for a, b in zip(cuts, cuts[1:] + [len(text)])]
        parts = [p for p in parts if p]
        names = [amount.sub(" ", p).split() for p in parts]
        if len(parts) > 1 and all(n and _starts_item(n[0]) for n in names):
            return [piece for p in parts for piece in split_run(p, together)]
        return [text]
    if spans:
        return [text]
    words = text.split()
    plain = [strip_accents(w) for w in words]
    if len(words) < 2 or not _starts_item(words[0]):
        return [text]
    starts = [0]
    for i in range(1, len(words)):
        head = plain[starts[-1]]
        if (not _starts_item(words[i]) or plain[i - 1] in PREPOSITIONS or plain[i] in _KIND_OF or head in _FLAVOURED or plain[i - 1] in _CUT_WORDS
                or head in _HOUSEHOLD and any(w in PREPOSITIONS for w in plain[starts[-1]:i]) and i - starts[-1] < 3 or together(words[i - 1], words[i])):
            continue
        starts.append(i)
    return [" ".join(words[a:b]) for a, b in zip(starts, starts[1:] + [len(words)])]


def _without_heading(line: str, last: bool) -> str:
    """'Nabiał:' → '', 'warzywa: sałata' → 'sałata', 'na rosół: włoszczyzna' → 'włoszczyzna'; 'mleko: 2' zostaje."""
    plain = strip_accents(line).strip()
    if plain in _STORES or re.fullmatch(r"(?:na|do|dla)\s+(?!(?:picia|jedzenia)\b)[^\W\d_]+:?", plain) and not last:
        return ""
    m = re.match(r"^([^:,\d]{2,40}?)\s*(?::|\s[-–](?=\s))\s*(.*)$", line)
    if not m:
        return line
    name, rest = strip_accents(m.group(1)).strip(), m.group(2).strip()
    known = name in _HEADINGS or re.match(r"(?:na|do|dla|zakupy|lista) ", name)
    if not rest:
        return "" if known or not last else name
    if ":" not in line[:m.start(2)] and not known or not rest[0].isalpha():
        return line                                        # "mąka - 2 kg"
    return rest if known or classify(name) is None or classify(rest) else line.replace(":", " ")


def _entry(part: str, together: Together) -> Optional[Entry]:
    notes = [n.strip() for n in _NOTE_RE.findall(part) if n.strip()]
    part = _NOTE_RE.sub(" ", part)
    alternative = _ALTERNATIVE_RE.split(part, maxsplit=1)
    if len(alternative) > 1 and alternative[0].strip():
        part, notes = alternative[0], notes + [f"lub {alternative[1].strip()}"]
    kept = []
    for note in notes:
        note = note.strip(" !?.")
        m = _NOTE_AMOUNT_RE.match(note)
        if m:                                              # "(20 dag, cienko)", "(8)"
            part, note = f"{part.strip()} {m.group('amount')}", (m.group("left") or "").strip()
        elif _is_variant(part, note) or re.fullmatch(r"[^\W\d_]+", note) and together(part.split()[-1] if part.split() else "", note):
            # "(bez laktozy)", "(czerwone wytrawne)", "(ziarnista)"
            part, note = f"{part.strip()} {note}", ""
        if note:
            kept.append(note)
    part = part.strip(" :-–\t?!.*•")
    quantity, unit, name = parse_amount(part)
    name = _ENDING_RE.sub("", name).strip(" :-–\t?!.")
    if re.match(r"jaj", name):
        name = re.sub(r"\s+(?:rozm\w*\.? )?(?:xl|l|m|s)$", "", name)        # wielkość jajek: gazetka i tak ją rzadko podaje
    if strip_accents(name) in _CHATTER or not re.search(r"\w", name):
        return None
    return Entry(quantity, unit, name, ", ".join(kept) or None)


def _as_typed(entry: Entry, raw: str) -> Entry:
    """Dopisek tak, jak napisał go klient: "dla Zosi", a nie "dla zosi"."""
    at = raw.lower().find(entry.note) if entry.note and len(raw) == len(raw.lower()) else -1
    return entry if at < 0 else entry._replace(note=raw[at:at + len(entry.note)])


def _is_variant(product: str, note: str) -> bool:
    from extractor.variants import read_query
    wanted = read_query(f"{product} {note}".strip())
    return wanted.precise and not read_query(product).precise or bool(wanted.head and not wanted.marked and read_query(product).marked)


def read_list(text: str, together: Together = lambda a, b: False) -> List[Tuple[str, List[Entry]]]:
    """[(wiersz, jego pozycje)] w kolejności z listy."""
    lines = [line for line in text.split("\n") if line.strip()]
    out = []
    for n, raw in enumerate(lines):
        line = _BULLET_RE.sub("", raw.lower(), count=1).strip()
        line = _without_heading(line, last=len(lines) == 1)
        for rx, full in _ABBREVIATIONS:
            line = rx.sub(full, line)
        line = re.sub(r"\bok\.?(?= \d)|\boko[łl]o(?= \d)", "", line)
        line = _FOR_BOTH_RE.sub(r"\1 dla \2, \1 dla \3", line)
        line = re.sub(r"(?<=[^\W\d_]{3})\.\s+(?=[^\W\d_])", lambda m: ", " if classify(line[:m.start()].split(",")[-1]) else " ", line)
        # Przecinek w nawiasie nie dzieli listy
        line = _NOTE_RE.sub(lambda m: m.group(0).replace(",", "\x00") if not re.search(r"\d,\d", m.group(0)) else m.group(0), line)
        entries: List[Entry] = []
        for part in _SEPARATOR_RE.split(line):
            part = part.replace("\x00", ",").strip(" :-–\t?!.*•")
            while _OPENING_RE.match(part) and _OPENING_RE.sub("", part):
                part = _OPENING_RE.sub("", part, count=1)
            part = _ASIDE_RE.sub("", _ENDING_RE.sub("", part))
            pieces = [part] if "(" in part or _ALTERNATIVE_RE.search(part) else split_run(part, together)
            entries += [e for e in (_entry(p, together) for p in pieces) if e]
        out.append((raw.strip(), [_as_typed(e, raw) for e in entries]))
    return out
