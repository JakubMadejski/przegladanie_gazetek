import re
from functools import lru_cache
from typing import Dict, List, Optional, Set, Tuple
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
    ("chleb", "chleba", "chlebek", "chlebki"),
    ("kurczak", "kurczaka", "kurczaki", "kurczat", "kurczeta", "kurcze"),
    ("marchew", "marchewka", "marchewki", "marchewek", "marchwi"),
    ("buraki", "burak", "buraczki", "burakow"),
    ("cebula", "cebulka", "cebulki", "cebule"),
    ("hamburger", "hamburgery", "hamburgera", "burger", "burgery"),
    ("kota", "kot", "koty", "kotow"),
    ("grejpfrut", "grejpfruty", "grejfrut", "grapefruit", "grapefruity"),
    ("psa", "pies", "psy", "psow"),
]


def same_thing(word: str) -> Tuple[str, ...]:
    """Inne słowa na ten sam produkt, bez polskich znaków ('udka' → 'udo', 'uda'...)."""
    out = next((tuple(w for w in group if w != word) for group in SAME_THING if word in group), ())
    # Ruchome "e": "ogórki" i "ogórek", "serki" i "serek"
    if re.fullmatch(r"\w{3,}k(?:i|a|u|ow)", word):
        out += (re.sub(r"k(?:i|a|u|ow)$", "ek", word),)
    elif re.fullmatch(r"\w{3,}ek", word):
        out += (word[:-2] + "ki", word[:-2] + "ka")
    return out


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
    return list(_expanded(query))


@lru_cache(maxsize=4096)
def _expanded(query: str) -> Tuple[str, ...]:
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

    return tuple(sorted(expanded))


def kind_brands(word: str) -> Tuple[Optional[str], List[str]]:
    """Marki, które znaczą dokładnie to, co hasło, i rodzaj produktu, w którym to obowiązuje.

    'energetyki' → napoje Monster, Red Bull...; poza napojami już nie ('Zabawka Hot Wheels Monster Trucks').
    """
    if word == "energy" or word.startswith("energetyk"):
        return "napoje", ENERGY_DRINKS
    return None, []


# ---------- Jak ludzie mówią, a jak piszą gazetki ----------

# Zdrobnienia, odmiana, w której zmienia się rdzeń, i częste błędy: słowo bez polskich znaków → słowo z gazetki
_SPOKEN = {
    "mąka": "make",
    "chleb": "chlebek chlebka chlebus hleb chlep hlebek", "masło": "maselko maselka masle maslem", "bułki": "buleczki buleczek buleczka bulek bolki bulke", "szynka": "szyneczka szyneczki szyneczke", "twaróg": "twarozek twarozku twarozki twarogu",
    "ziemniaki": "ziemniaczki ziemniaczkow kartofle kartofli pyry", "marchew": "marcheweczka marcheweczki",
    "cukierki": "cukiereczki cukierkow", "ciastka": "ciasteczka ciasteczek ciastek", "herbata": "herbatka herbatki herbatke",
    "kawa": "kawka kawusia kawke kawe", "jajka": "jajeczka", "jogurt": "jogurcik jogurciki", "ogórki": "ogoreczki ogorek ogorka ogurek ogurki",
    "kurczak": "kurczaczek kurczaczki kura", "kiełbasa": "kielbaska kielbaski kielbasek kielbase", "parówki": "paroweczki parowka parowek",
    "sok": "soku sokow", "piwo": "piwko piwka", "wino": "winko", "wódka": "wodeczka", "buraki": "buraczkow",
    "jabłka": "jabluszka jabluszko jablek", "banany": "bananki", "papryka": "papryczka", "zupa": "zupka",
    "serek": "serki serkow serka", "czekolada": "czekoladka czekolady czekolade", "żelki": "rzelki zelkow", "majonez": "majonezik majones",
    "jarzyny": "jazyny jarzynki", "śledzie": "sledzik sledziki", "tuńczyk": "tunczyka", "sałata": "salate", "cytryny": "cytrynka cytryna cytryne",
    "pomidory": "pomidor pomidorow", "pieczarki": "pieczarek", "kaszanka": "kaszaneczka", "ryż": "ryzu", "śmietana": "smietanke smietane",
    "kiszone": "kiszony kiszona kwaszone kwaszony", "ruskie": "roskie", "rogale": "rogaliki rogalik rogalikow", "świece": "swieczki swieczka swieczek",
    "mielone": "mielonego", "miód": "miodek miodu", "rosół": "rosolek", "dżem": "dzemik dzemu", "krem": "kremik",
}
_WORDS: Dict[str, str] = {variant: word for word, variants in _SPOKEN.items() for variant in variants.split()}
# Całe wyrażenia (bez polskich znaków)
_PHRASES = [(re.compile(rx), text) for rx, text in (
    (r"\btabsy?\b", "tabletki"),
    # Gazetka pisze "Talerzyki złote, 6 szt."; zwykłe talerze to "Talerz"
    (r"\b(?:papierow|jednorazow)\w* taler\w*|\btaler\w* (?:papierow|jednorazow)\w*", "talerzyki"),
    (r"\b(?:papierow|jednorazow)\w* kub\w*|\bkub\w* papierow\w*", "kubeczki jednorazowe"),
    (r"\b(such|mokr)[aey]\w* karm\w* dla (psa|psow|kota|kotow)\b", r"karma dla \2 \1a"),
    (r"\b(?:puszk\w*|saszet\w*|mokr\w+ jedzeni\w*) dla (psa|psow|kota|kotow)\b", r"karma dla \1 mokra"), (r"\bjedzeni\w* dla (psa|psow|kota|kotow)\b", r"karma dla \1"),
    (r"\bavokado|\bavocado|\bawocado", "awokado"), (r"\b(?:ser\w* )?mozz?arell?a\b", "mozzarella"), (r"\bfilecik\w*", "filet"),
    (r"\bser(?:ek|a|u)? bial\w*", "twaróg"), (r"\bmlek\w* (sojow|owsian|migdal|ryzow)\w*", r"napój \1"), (r"\bcukr?i?e?r?u? wanilio\w*", "cukier wanilinowy"),
    (r"\bpapier (?:do dupy|wc|toaletowka)", "papier toaletowy"), (r"\bkapust\w* (?:kiszona|kiszonej|kiszone)", "kapusta kiszona"),
    (r"\bsmietan\w* (30|36)\b", r"śmietanka \1"), (r"^mleczko(?= \d| uht| swiez| w karton|$)", "mleko"), (r"\bpap\w* toal\w*", "papier toaletowy"),
    (r"\bmokr\w+ chustecz\w*", "chusteczki nawilżane"), (r"^mielone(?:go)?$", "mięso mielone"), (r"\bpepsi[- ]cola\b", "pepsi"), (r"\b(?:coca[- ]?cola|koka[- ]?kola|cocacola)\b", "coca cola"), (r"\bcoli\b|\bcole\b", "cola"),
    (r"(?:\bc[hz]ips\w* )?\blay ?'?s\b", "chipsy lay's"), (r"\bczips\w*", "chipsy"), (r"\bsocz(?:ek|ki) (?!dla)(?=\w)", "sok "),
    (r"\b(kukurydz|groszek|fasol|tunczyk)(\w*) w puszce", r"\1\2"), (r"\bpaper? ?toal\w*", "papier toaletowy"), (r"\bprince ?polo\b", "prince polo"),
    (r"\bpiers\w* z (kurczak|indyk)\w*", r"filet z \1a"), (r"\b(kurczak|indyk)\w* (?:filet|piers)\w*", r"filet z \1a"),
    (r"\bpomidorki(?: koktajlowe| cherry)?\b", "pomidory koktajlowe"))]
# Hasło, pod którym gazetki piszą co innego: wszystko z listy jest tym, o co chodzi
SAME_AS: Dict[str, List[str]] = {
    "mleko modyfikowane": ["bebiko", "bebilon", "mleko nan", "mleko następne"], "parmezan": ["parmezan", "grana padano"],
    "tabletki do zmywarki": ["tabletki do zmywarki", "kapsułki do zmywarki"], "kapsulki do zmywarki": ["kapsułki do zmywarki", "tabletki do zmywarki"],
    "kostki rosolowe": ["kostki rosołowe", "rosół w kostkach", "bulion"], "kostka rosolowa": ["kostki rosołowe", "rosół w kostkach", "bulion"],
    "rogale": ["rogal", "croissant"], "ser do pizzy": ["mozzarella", "ser tarty", "ser gouda"], "pierogi z miesem": ["pierogi z mięsem", "pielmieni"],
    "kostki do wc": ["kostka do wc", "zawieszka do wc"], "kostka do wc": ["kostka do wc", "zawieszka do wc"], "musli": ["musli", "granola"],
    "kotlety schabowe": ["kotlety schabowe", "schab"], "schabowe": ["kotlety schabowe", "schab"], "sok malinowy": ["sok malinowy", "syrop o smaku malina"],
    "maka ziemniaczana": ["mąka ziemniaczana", "skrobia ziemniaczana"], "warzywa mrozone": ["warzywa mrożone", "mieszanka jarzynowa", "warzywa hortex"],
    "paluszki krabowe": ["paluszki krabowe", "paluszki surimi"],
    "odkamieniacz": ["odkamieniacz", "płyn do odkamieniania", "płyn zero kamienia"], "mak": ["mak", "masa makowa"], "zupa chinska": ["zupa chińska", "zupa vifon", "zupa błyskawiczna"], "zupki chinskie": ["zupa chińska", "zupa vifon", "zupa błyskawiczna"],
    "sos do spaghetti": ["sos do spaghetti", "sos pomidorowy", "sos boloński", "sos barilla"], "sos pomidorowy": ["sos pomidorowy", "sos barilla"],
    "sos bolonski": ["sos boloński", "sos barilla"], "plyn do podlog": ["płyn do podłóg", "płyn do mycia paneli", "płyn uniwersalny"],
    "porcja rosolowa": ["porcja rosołowa", "podudzie z kurcząt", "udo z kurcząt", "elementy z kurczaka"], "swiece": ["świece", "podgrzewacze"],
    "obiadek": ["obiadek", "danie bobovita", "danie gerber"], "sloiczek": ["danie bobovita", "danie gerber"], "gerber obiadek": ["danie gerber"],
    "sloiczek obiadek": ["danie bobovita", "danie gerber"], "deserek": ["deser bobovita", "mus bobovita"], "deserek owocowy": ["deser bobovita", "mus bobovita"],
    "mus owocowy": ["mus owocowy", "mus bobovita"], "soczki": ["kubuś", "soczek", "sok jabłkowy"], "soczek": ["kubuś", "soczek", "sok jabłkowy"],
    "woda smakowa": ["woda smakowa", "woda witaminowa", "napój aqua"], "przecier pomidorowy": ["przecier pomidorowy", "passata", "produkty pomidorowe"],
    "passata": ["passata", "przecier pomidorowy", "produkty pomidorowe"], "maszynki do golenia": ["maszynka do golenia", "masz. do golenia"], "maszynki": ["masz. do golenia"],
    "gulasz": ["gulasz", "wołowina"], "wolowina gulaszowa": ["wołowina"], "mieso gulaszowe": ["mięso gulaszowe", "wołowina"],
    "filet z kurczaka": ["filet z kurczaka", "polędwiczki z kurczaka"], "jogurt naturalny": ["jogurt naturalny", "jogurt grecki"],
    "serek homogenizowany": ["serek homogenizowany", "serek danio"], "chleb razowy": ["chleb razowy", "chleb graham"],
    "konserwy": ["konserwa", "szynka konserwowa"], "kompot z suszu": ["owoce suszone", "mieszanka owoców kompotowa"], "przysmaki dla kota": ["dreamies"],
    "bulki kajzerki": ["kajzerki", "bułki"], "kajzerki": ["kajzerki", "bułki"],
    "szampan": ["szampan", "wino musujące", "prosecco"],
    "piccolo": ["piccolo"], "ryba mrozona": ["mintaj", "dorsz", "ryba z pieca"], "warzywa na patelnie": ["warzywa na patelnię", "mieszanka jarzynowa"],
    "worki na smieci": ["worki na śmieci"], "owoce mrozone": ["jagoda mrożona", "truskawki mrożone", "wiśnie hortex"],
}
# Hasło ogólne: wybieramy pierwszy popularny produkt, który jest w promocji, i mówimy o tym klientowi
_FRUIT = ["jabłka", "banany", "mandarynki", "pomarańcze", "winogrona", "gruszki"]
_SWEETS = ["czekolada", "ciastka", "wafelki", "batony", "cukierki", "żelki"]
_MEAT = ["filet z kurczaka", "schab", "karkówka", "udo z kurczaka", "mięso mielone", "kurczak"]
_DRINKS = ["sok", "woda", "cola", "napój gazowany"]
GENERAL: Dict[str, List[str]] = {
    "owoce": _FRUIT, "jakies owoce": _FRUIT, "warzywa": ["pomidory", "ogórki", "papryka", "ziemniaki", "sałata", "cebula", "buraki"],
    "jarzyny": ["włoszczyzna", "ziemniaki", "buraki", "cebula"], "mieso": _MEAT, "mieso na obiad": _MEAT, "cos na obiad": _MEAT,
    "wedlina": ["szynka", "polędwica", "salami", "kiełbasa"], "wedliny": ["szynka", "polędwica", "salami", "kiełbasa"], "pieczywo": ["chleb", "bułki", "bagietka"],
    "slodycze": _SWEETS, "cos slodkiego": _SWEETS, "slodkie": _SWEETS, "przekaski": ["chipsy", "paluszki", "krakersy", "orzeszki"],
    "cos slonego": ["paluszki", "chipsy", "krakersy"], "cos do picia": _DRINKS, "napoje": _DRINKS, "napoj": _DRINKS, "nabial": ["ser żółty", "jogurt", "mleko", "twaróg"],
    "ryba": ["mintaj", "łosoś", "dorsz", "karp", "śledzie"], "ryby": ["mintaj", "łosoś", "dorsz", "karp", "śledzie"],
    "przyprawy": ["przyprawa warzywna", "przyprawa", "pieprz"], "cos do chleba": ["szynka", "ser żółty", "serek kanapkowy", "pasztet"],
    "cos na kanapki": ["szynka", "ser żółty", "serek kanapkowy", "pasztet"], "cos na kolacje": ["szynka", "ser żółty", "parówki", "pizza"],
}
# Dopiski, których gazetka nie drukuje, a które nie zmieniają produktu. Pomijamy je dopiero, gdy z nimi nic nie ma
_SOFT_RE = re.compile(
    r"\b(?:(?:mesk|damsk|lagodn|duz|klasyczn|tradycyjn|ekstra|extra|swiez|mrozon|konserwow|sredni|krojon|pszenn|dobr|mlod|ziarnist|rzepakow|"
    r"higieniczn|dlugoziarnist|czarn|premium|swojsk|najtansz|tani|mineraln|kuchenn|domow|slodk|korzen|plaster|plastr|kawal|lisciast|jadaln|cienk|grub|"
    r"stolow|deserow|prawdziw|kolor|kulk|czerwon|jasn|ciemn|zielon|fajn|pyszn|smaczn)\w*|(?:mal|such|now|cal|bial|gotow)(?:[aeyi]|ego|ych|ej)|aaa?)\b")
# "z torebki", "w kartonie", "do kawy", "na grilla": opakowanie i przeznaczenie
_PURPOSE_RE = re.compile(r"\s+(?:na|do|dla|w|z|ze) (?!kost|kurcz|indyk|wolow|wiep|cielec|ges|kacz|jagn|dorsz|losos|sledz)\w+(?: \w+)?$")
# Przy tych słowach przeznaczenie mówi, co to jest: "płyn do podłóg", "sól do zmywarki"
_VAGUE = re.compile(r"^(?:plyn|krem|zel|past[ay]|proszek|tabletki|kapsulki|papier|spray|olejek|mleczko|sos|przypraw|rekaw|karma|przysmak|mus\b|farba|sol\b|balsam|maska|"
                    r"lakier|preparat|srodek|filet|udk|skrzyd|podudz|noga|danie|zupa|ciasto|swiec|napoj|woda|baza|spod|foli|torb|worki|deser|salatka|pasztet|bulki|kasz|patyczk|oliwka|kula|kostk)")


# Kolor pomijamy, ale nie wolno wtedy podać innego: "winogrona białe" to nie "Winogrono ciemne"
_COLOURS = [r"\b(?:bial|jasn)\w*", r"\b(?:ciemn|czarn|czerwon|niebiesk)\w*", r"\bzielon\w*", r"\bzolt\w*"]


def other_colour(query: str, name: str) -> bool:
    """Czy klient napisał kolor, a oferta podaje inny."""
    query, name = strip_accents(query), strip_accents(name)
    asked = [rx for rx in _COLOURS if re.search(rx, query)]
    return bool(asked) and not any(re.search(rx, name) for rx in asked) and any(re.search(rx, name) for rx in _COLOURS)


_PREPOSITIONS = {"z", "ze", "do", "w", "we", "na", "dla", "o", "od", "po", "bez"}


@lru_cache(maxsize=4096)
def canonical(query: str) -> str:
    """Hasło słowami z gazetek: 'chlebek' → 'chleb', 'ser biały' → 'twaróg', 'mleko owsiane' → 'napój owsian'."""
    norm = " ".join(strip_accents(query).split())
    for rx, text in _PHRASES:
        changed = rx.sub(text, norm)
        if changed != norm:
            query = norm = changed
    # "soku jabłkowego", "wody niegazowanej": przymiotnik do formy z gazetki
    words = query.split()
    words = [w if len(w) < 7 or norm.startswith("cos ") or i and words[i - 1] in _PREPOSITIONS else re.sub(r"(?<=[^\W\d_]{4})ego$", "y", re.sub(r"(?<=[nwtł])ej$", "a", w)) for i, w in enumerate(words)]
    # "kup pietruszkę": biernik do formy z gazetki, zanim zgubimy ogonek ("pietruszke" pasuje też do "z pietruszką")
    words = [w[:-1] + "a" if len(w) >= 5 and w.endswith("ę") and w != "trochę" and not (i and words[i - 1] in _PREPOSITIONS) else w for i, w in enumerate(words)]
    # Po przyimku jest skład albo przeznaczenie ("sok z marchewki"), a "ciasteczka" po "lody" to smak
    out = [w if i and strip_accents(words[i - 1]) in _PREPOSITIONS else _WORDS.get(strip_accents(w).strip(".,"), w) for i, w in enumerate(words)]
    return " ".join(out)


def simpler(query: str) -> List[str]:
    """Coraz ogólniejsze hasła, które znaczą to samo: 'mleko do kawy' → 'mleko', 'dezodorant męski' → 'dezodorant'."""
    norm = " ".join(strip_accents(query).split())
    out = []
    shorter = _PURPOSE_RE.sub("", norm)
    if not _VAGUE.match(norm) or set(shorter.split()) & _PREPOSITIONS:      # "proszek do prania dla dzieci"
        if shorter != norm:
            out.append(shorter)
            norm = shorter
    first, _, rest = norm.partition(" ")
    if first in ("warzywa", "owoce"):                             # "warzywa mrożone" to nie dowolne warzywa
        return out
    if rest and _SOFT_RE.fullmatch(first):                       # "mrożony szpinak", "świeży chleb"
        first, _, rest = rest.partition(" ")
    kept = " ".join([first] + _SOFT_RE.sub(" ", rest).split())
    if kept != norm:
        out.append(kept)
    return out
