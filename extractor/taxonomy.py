"""Rodzaj produktu z nazwy w gazetce — po polsku, bez AI i bez płatnych usług.

Nazwa w gazetce zwykle zaczyna się od rzeczownika, który mówi, czym produkt jest
("Nuggetsy z kurczaka" to danie, nie kurczak; "Makaron 4-jajeczny" to makaron, nie jajka).
Dlatego rodzaj ustalamy tak:
  1. reguły nadrzędne dla całej nazwy (karma dla psa, AGD, marki słodyczy: "Jajko Kinder" to słodycz);
  2. pierwszy rzeczownik z leksykonu ("Schab", "Parówki", "Mop");
  3. modyfikatory, które zmieniają rodzaj ("schab wędzony" to wędlina, "śledź w oleju" to konserwa).
Tak samo klasyfikujemy zapytanie klienta, więc "schab" szuka mięsa, a "jajka" — jaj.
"""
import re
from functools import lru_cache
from typing import Dict, List, Optional, Tuple

from extractor.normalizer import strip_accents  # noqa: E402  (normalizer nie importuje taksonomii)

# Rodzaj -> etykieta widoczna w aplikacji
KIND_LABELS: Dict[str, str] = {
    "mieso": "Mięso",
    "wedliny": "Wędliny",
    "ryby": "Ryby",
    "ryby_przetw": "Ryby wędzone i konserwy",
    "nabial": "Nabiał",
    "jaja": "Jaja",
    "pieczywo": "Pieczywo",
    "owoce_warzywa": "Owoce i warzywa",
    "przetwory": "Przetwory i sosy",
    "sypkie": "Mąka, kasze, makarony",
    "tluszcze": "Oleje i tłuszcze",
    "dania": "Dania gotowe i mrożonki",
    "slodycze": "Słodycze i przekąski",
    "kawa_herbata": "Kawa i herbata",
    "napoje": "Napoje",
    "alkohol": "Alkohole",
    "chemia": "Chemia domowa",
    "kosmetyki": "Kosmetyki i zdrowie",
    "dziecko": "Dla dziecka",
    "zwierzeta": "Dla zwierząt",
    "dom": "Dom i inne",
}

NON_FOOD = {"chemia", "kosmetyki", "dziecko", "zwierzeta", "dom"}

# 1. Reguły nadrzędne — sprawdzane na całej nazwie, przed rzeczownikiem
OVERRIDES: List[Tuple[str, str]] = [
    ("chemia", r"papier\w* toalet|reczniki? (?:pap\b|papierow)"),       # "3w" to trzy warstwy, a nie waty
    ("zwierzeta", r"dla (psa|psow|kota|kotow|ptakow|gryzoni)|\bkarma\b|zwirek|whiskas|pedigree|sheba|gourmet gold|friskies"),
    ("slodycze", r"\bpralin"),                                          # "pralinki baileys, guinness"
    ("alkohol", r"\b(lech|tyskie|zywiec(?!\s+zdr)|desperados|budweiser|budvar|kasztelan|tatra|perla|zlaty|warka|harnas|okocim|"
                r"heineken|carlsberg|guinness|perlenbacher|argus|jack daniel'?s|jim beam|jameson|captain morgan|tullamore|evan williams|cin&cin|edelkirsch|jagermeister|"
                r"lomza|kozel|porter|aperitivo|martini|(?<!herbatka )grzaniec|spirytus|shot|miod pitny|"
                r"zestaw piw|ballantine|bacardi|zoladkowa)\b"),
    ("dom", r"\b\d+\s*w\b|silvercrest|parkside|livarno|ernesto|crivit|\bmop\b|odkurzacz|ekspres do kawy|czajnik|toster|blender|"
            r"patelni|garnk|garnek|\blamp|lampki|swiec|znicz|bombk|choinka sztuczn|zabawk|klock|ksiazk|kredki|puzzle|"
            r"posciel|przescierad|reczniki? (?!papier)|skarpet|rajstop|podkolanow|kapcie|pizam|kurtk|bluz|spodnie|koszul|"
            r"termos|pojemnik|nozyczk|wiertark|bateri|zarowk|(?<!kinder )(?<!kitkat )(?<!kit kat )(?<!milka )figurk(?!.*czekolad)|ozdob|dekorac|\bkwiat|doniczk|ogni(?!sk)|zimny ogien|petard|"
            r"wieszak|koc\b|poduszk|kubek z lodem|lod w kostkach|serwetki|bieznik|drzewko|jodla|swierk|storczyk|"
            r"gwiazda betlejemska|jemiol|galazka|czapka|dlugopis|naklejki|kolorowank|\bbalon(?!ow[aey]j?\b)|rekawiczki|termofor|"
            r"torba|uchwyt|mlynek|pierogownic|rekaw do pieczenia|woreczki|wklad olejowy|\blinek|\bled\b|rozdzk|kalendarz (?!adwent)|terminarz|wyrzutni|fontann|pirotechn|wulkan|zestaw rakiet|dzbanek|baner\b|wiszac|sianko na|odmrazacz|do pakowania|minifrytkownic|cisnieniomierz|lopatk\w* do (?:ciast|tort|grill|nales)"),
    ("dziecko", r"gerber|bobovita|\blu ?pilu\b|\bhipp\b|\bniemowl|dla juniora|\bnan optipro|combiotik|mleko nastepne|pieluszk|pieluch|pampers|pantsy|chusteczki nawilzane dla dzieci|bebiko|bebilon|mleko modyfikowane"),
    # Mleko zagęszczone/kokosowe to dodatek do ciast i kuchni, nie mleko do picia
    ("przetwory", r"mlek\w* (zageszczon|skondensowan|kokosow)|mleczko kokosowe"),
    ("kosmetyki", r"platki kosmet|plyn\w* micelarn|waciki|szampon|zel pod prysznic|\bzel do\b|(?<!uniwersalny )(?<!uniwersalne )mydl|dezodorant|antyperspirant|krem (do|na)|balsam|pasta do zebow|"
                  r"szczoteczk|perfum|wody? perfumowan|toaletow(a|e) wod|wod(a|y) toaletow|maszynk|golenia|kosmetyk|odzywka do wlosow|"
                  r"lakier do|farba do wlosow|plyn do higieny|podpaski|tampon|patyczki higien|oral-b|colgate|elmex|nivea|"
                  r"rexona|old spice|elseve|gliss|schauma|ziaja|higieny intymnej|wkladki hig|serum|suplement|(?<!woda )(?<!lemoniada )(?<!napoj )witamin|"
                  r"tabletki|\btonik\b|blyszczyk"),
    ("chemia", r"proszek(?! do pieczenia)(?!.*gellwe)|kapsulki do prania|\bzel do prania|plyn do (naczyn|prania|plukania|mycia|szyb|wc)|plyn uniwersal|plyn dezynfek|\bcif\b|"
               r"papier toaletow|reczniki? papierow|chusteczk|worki na smieci|zawieszk\w* (do wc|wc|toalet)|odswiezacz|tabletki do zmywar|"
               r"finish|domestos|ariel|persil|lenor|vizir|perwoll|coccolino|vanish|ludwik|fairy|glade|bref|cillit|"
               r"sidolux|\bzmywak|gabk|scierk|folia (spoz|aluminiow)|papier do pieczenia|kostka do wc|ocet"),
    ("tluszcze", r"\bdelma\b|\bpro ?activ\b|tluszcz roslinny"),
    ("dania", r"paluszki rybn"),
    ("ryby_przetw", r"\bsurimi\b|\btatar\w* (?:z )?(?:losos|tunczyk|sledz)|(krajank\w*|koreczki|platy?) sledziow"),
    ("slodycze", r"\bkinder\b|bake rolls|milka|wedel|lindt|raffaello|ferrero|rocher|haribo|prince polo|m&m|snickers|twix|bounty|"
                 r"kitkat|kit kat|toffifee|merci|delicje|princessa|grzeski|mentos|chupa|oreo|alpejskie mleczko|"
                 r"w czekoladzie|z czekolad"),
    ("kawa_herbata", r"\bkawa\b|\bkawy\b|espresso|cappuccino|lavazza|jacobs|tchibo|nescafe|\bherbat(?!nik)|lipton|dilmah|"
                     r"dolce gusto|coffee"),
]

# 2. Rzeczowniki (całe słowa, po zdjęciu polskich znaków): rodzaj -> wzorce
NOUNS: Dict[str, List[str]] = {
    "mieso": [r"kurcza(k|ka|ki|kow)", r"schab(u|y)?", r"karkow(ka|ki)", r"lopatk[ai]", r"golon(ka|ki|ko)", r"zeberk[ao]",
              r"boczek|boczku", r"tatar", r"udziec|udzca", r"mies[oa]", r"mielone", r"wolowin[ay]", r"wieprzowin[ay]", r"cielecin[ay]", r"indy(k|ka)",
              r"kacz(ka|ki|ce)", r"ges|gesi", r"krolik(a)?", r"perliczk[ai]", r"jagniecin[ay]", r"tusz(ka|ki)", r"pod[ru]dzi[ae]",
              r"skrzydl(a|o|ka)|skrzydelk[ao]", r"udk[ao]|ud(a|o)", r"polędwiczk[ai]|poledwiczk[ai]", r"rostbef", r"antrykot",
              r"ligaw[ay]", r"kotlet(y)?", r"gulasz(owe)?", r"medaliony", r"watrob(ka|ki)", r"zoladki", r"serca",
              r"podgardle", r"szponder", r"wolowe|wieprzowe|drobiowe"],
    "wedliny": [r"minisalami", r"jamon", r"szyn(ka|ki|ek)|szynecz(ka|ki)", r"kielbas(a|y|ki)", r"parow(ki|ka|ek)", r"kabanos(y|ki|ow)?", r"salami", r"pasztet(y)?",
                r"mielonka", r"baleron", r"krakowska", r"podwawelska", r"slaska", r"wedlin(a|y)", r"salceson", r"kaszanka",
                r"leberka", r"frankfurter(ki)?", r"polędwica|poledwica", r"bekon", r"pastrami", r"kindziuk", r"mortadel(a|i)",
                r"chorizo", r"ligaw(ka|ki)", r"pasztetow(a|y)|pasztetow", r"metk(a|i)", r"serdel(ki|ek)", r"winerki",
                r"wedlink(a|i)", r"kielbaski", r"zestaw konesera", r"karczek pieczony", r"zrazowk[ai]", r"klops(y|iki)?", r"pieczen wiedenska", r"wedzok", r"kruchutka", r"kaski piwosza", r"prosciutto", r"fuet"],
    "ryby": [r"karp(ia|ie)?", r"loso(s|sia|sie)", r"tosos", r"dorsz(a)?", r"mintaj(a)?", r"pstrag(a)?",
             r"makrel[ai]", r"pang[ai]", r"halibut(a)?", r"krewetk[ia]", r"ryb(a|y|na|ne|ny)", r"sandacz(a)?",
             r"szczupak(a)?", r"tilapi[ai]", r"morszczuk(a)?", r"sielaw[ay]", r"dorad(a|y)?", r"kalmar(y|ow)?", r"owoce morza"],
    # Śledź w sklepie to prawie zawsze filety w oleju, w śmietanie, matjasy — nie świeża ryba
    "ryby_przetw": [r"sled(z|zie|zia|zik|ziki)", r"sledziow(e|y|a)", r"matjas(y|a)?", r"szprot(y|ki)?", r"tunczyk(a|i|ow)?", r"sardynk[ia]",
                    r"rolmops(y)?", r"paprykarz"],
    "nabial": [r"mlek[oa]", r"ser(a|em|y|ow|ek|ki|ka|kiem)?", r"twarog|twarozek|twarozki", r"jogurt(y|u)?",
               r"smietan(a|ka|y)", r"masl(o|a)", r"kefir(y)?", r"maslank[ai]", r"mozzarell[ai]", r"gorgonzol[ai]", r"brie",
               r"camembert", r"mascarpone", r"feta", r"gouda", r"edamer", r"parmezan", r"ricott[ai]", r"halloumi", r"skyr",
               r"budyn", r"deser(y)?", r"actimel", r"danio", r"mullermilch", r"jogobella"],
    "jaja": [r"jaj(a|ka|ko|ek)", r"jajeczk[ai]"],
    "pieczywo": [r"chleb(a|y)?", r"bul(ka|ki|ek|eczki|eczka)", r"kajzer(ka|ki)", r"(?:pol)?bagiet(ka|ki)", r"rogal(e|ik|iki)?",
                 r"croissant(y)?", r"ciabatt[ai]", r"chalk[ai]", r"pieczywo", r"tortill[ai]", r"pitt?[ay]", r"grahamk[ai]",
                 r"bochen(ek)?", r"chleb(?:ek|ki)", r"schiacci[ao]t(a|y)", r"bajgle", r"wrap(y)?", r"rozek", r"suchar(y|ki)?", r"tost(y)?"],
    "owoce_warzywa": [r"jablk(a|o)|jablek", r"banan(y|ow)?", r"cytryn(y|a)?", r"pomarancz(e|a|y)", r"mandaryn(ki|ka|ek)",
                      r"winogron(a|o)?", r"gruszk(a|i)|gruszek", r"sliwk(i|a)|sliwek", r"kiwi", r"ananas(y)?", r"awokado", r"granat(y)?",
                      r"pomelo", r"nektaryn(ki|ka)", r"brzoskwini(e|a)", r"liczi", r"kaki", r"sharon", r"zurawin(a|y)",
                      r"borowk(i|a)", r"truskaw(ki|ka)", r"malin(y|a)", r"pomidor(y|ow|ki|ek)?", r"ogor(ki|ek|kow)",
                      r"ziemniak(i|ow)?", r"cebul(a|i|ka)", r"marchew|marchewk(a|i)", r"papryk(a|i)", r"salat(a|y)", r"mix salat", r"cykori[ai]",
                      r"kapust(a|y)", r"broku(l|ly)", r"kalafior(y)?", r"pietruszk(a|i)", r"seler(y)?", r"por(y)?",
                      r"czosnek|czosnku", r"imbir", r"buraki|burak|buraczki", r"rzodkiewk(a|i)", r"cukini(a|e)?",
                      r"bakłazan|baklazan", r"pieczark(i|a)", r"grzyby", r"szpinak", r"rukol(a|i)", r"wloszczyzn(a|y)",
                      r"dyni(a|e)", r"kukurydz(a|y)", r"fasolk(a|i)", r"ziol(a)", r"bazyli(a|i)", r"grzyb(y|ow)",
                      r"borowik(i)?", r"podgrzyb(ek|ki)", r"kurki", r"groszek", r"wisni(e|a)", r"minipomidory",
                      r"minisalata", r"mango", r"melon(y)?", r"arbuz(y|a)?", r"limonk(a|i)|limonek", r"gr[ae][jp]e?p?fruit?(y|ow)?|grejpfrut(y|ow)?", r"kokos(y)?",
                      r"marakuj(a|e)", r"batat(y|ow)?", r"jarmuz", r"jagod(a|y)", r"mi[ae]t(a|y)", r"wroszczyzna", r"botwin(a|ka)", r"szparag(i|ow)", r"owoce", r"czeresni(e|a)", r"natk(a|i)", r"koper(ek|ku)?", r"szczypior(ek|ku)?"],
    "przetwory": [r"przecier", r"koncentrat", r"passat(a|y)", r"polpa", r"pelati", r"ketchup", r"majonez", r"musztard(a|y)",
                  r"sos(y)?", r"dzem(y)?", r"konfitur(a|y)", r"powidl(a)", r"miod", r"korniszon(y)?", r"oliwki", r"kapary",
                  r"chrzan", r"konserw(a|y)", r"pesto", r"hummus", r"zupa w proszku", r"przypraw(a|y)", r"aromat",
                  r"drozdze", r"tabasco", r"proszek do pieczenia", r"cukier wanilinowy", r"budyn", r"galaretk(a|i)", r"kisiel", r"mus(y)?", r"zakwas",
                  r"cwikl(a|y)", r"bulion", r"zelatyn(a|y)", r"cynamon(u)?", r"sniezka", r"koreczki bankietowe", r"kompozycja miodowa", r"krem", r"nutella", r"barszcz", r"mieszanka warzywna",
                  r"lukier", r"posypk(a|i)", r"mas(a|y)", r"pieprz(u)?"],
    "sypkie": [r"mak(a|i)", r"cukier|cukru", r"ryz(u)?", r"kasz(a|y|ka)", r"makaron(y|u)?", r"platki", r"musli",
               r"granol(a|i)", r"bulgur", r"kuskus", r"sol", r"spaghetti", r"penne", r"lazanki", r"nitki", r"swiderki",
               r"tagliatelle", r"bulka tarta", r"groch", r"soczewic(a|y)", r"skrobia", r"erytrytol", r"ksylitol", r"panierk[ai]", r"mak niebieski", r"fasola", r"ciecierzyc(a|y)", r"spody",
               r"tortelloni|tortellini"],
    "tluszcze": [r"olej(u)?", r"oliw(a|y)", r"margaryn(a|y)", r"smalec", r"maslo klarowane", r"ghee", r"finuu", r"flora original", r"kasia", r"optima omega"],
    "dania": [r"dani(e|a)", r"zup(a|y|ka|ki)", r"pulpet(y|ow)|pulpeciki", r"tempura chunks", r"pierog(i|ow)", r"uszk(a)", r"krokiet(y)?", r"pizz(a|e)", r"pins(a|y)",
              r"nuggets(y|ow)?", r"burger(y)?", r"zapiekank(a|i)", r"golabk(i)", r"bigos", r"salatk(a|i)", r"kanapk(a|i)",
              r"ravioli", r"lasagne", r"frytki", r"placki", r"nalesnik(i)", r"paluszki rybne", r"hot", r"hamburger(y)?", r"sajgonki", r"pielmieni", r"chinkali", r"surowk(a|i)", r"rosol(u)?",
              r"kebab", r"sushi", r"calzone|minicalzone", r"minipizza", r"paszteciki?", r"kopytka", r"kluski", r"gnocchi",
              r"pyzy", r"kapusniak", r"rolad(ka|ki) wolow", r"roladka", r"flaki", r"lunchbox", r"nuggetsow"],
    "slodycze": [r"mleczk[oa]", r"czekolad(a|y|ki)", r"baton(y|ik)?", r"cukierk(i|ow)", r"praliny", r"wafel(ek|ki)?|wafl(e|i)",
                 r"ciast(ka|ek|eczka)", r"polksiezyc(e)?", r"herbatniki", r"zelki", r"lizak(i)?", r"chips(y)?", r"chrupki", r"paluszki",
                 r"orzeszki|orzechy", r"pierni(k|ki|czki)", r"marcepan(ka)?", r"chalwa", r"krakers(y)?", r"popcorn",
                 r"bakalie", r"migdaly", r"rodzynki", r"daktyle", r"figi", r"pistacje", r"draze", r"drops", r"gum(a|y)?",
                 r"bombonier(a|ka)", r"kalendarz adwentowy", r"figurk(a|i) z czekolad", r"mikolaj", r"krowki",
                 r"sezamki", r"delicje", r"precle", r"nachos", r"tortilla chips", r"kulki", r"tort(y)?", r"sernik(i)?",
                 r"ciast(o|a|ko)", r"babk(a|i)", r"lody", r"krajank(a|i)", r"makowiec", r"keks", r"miodownik",
                 r"strucl(a|e)", r"szarlotk(a|i)", r"faworki", r"paczek|paczki", r"rolad(a|y)", r"piernikowy",
                 r"cantuccini", r"trufle", r"kuwertur(a|y)", r"lubisie", r"markizy", r"marmoladki", r"pastylki",
                 r"precelki", r"obwarzanki", r"prazynki", r"ziemniaczki", r"pianki", r"makaroniki", r"biszkopty",
                 r"batonik(i)?", r"mieszanka", r"pestki", r"nasiona", r"chatwa", r"paleczki", r"przekask(a|i)",
                 r"choinka piernikowa", r"oplat(ek|ki|kow)", r"ciasteczk(o|a)", r"wafle", r"donut(y)?", r"cynamonka", r"gofr(y)?", r"cookie", r"warkocz", r"orzech|nerkowce", r"slonecznik", r"nacho",
                 r"pancakes?"],
    "kawa_herbata": [r"kaw(a|y)", r"herbat(a|y)", r"kakao", r"cappuccino", r"espresso", r"yerba"],
    "napoje": [r"wod(a|y)", r"sok(i)?", r"napoj(e)?|n1poj|npoj", r"nektar(y)?", r"lemoniad(a|y)", r"energetyk(i)?",
               r"cola", r"pepsi", r"fanta", r"sprite", r"oranzad(a|y)", r"syrop(y)?", r"tymbark", r"kubus", r"oshee",
               r"izotonik", r"smoothie", r"socz(ek|ki|kow)"],
    "alkohol": [r"piw(o|a)", r"win(o|a)", r"wodk(a|i)", r"whisk(y|ey)", r"likier(y)?", r"brandy", r"koniak", r"gin",
                r"rum", r"tequila", r"szampan", r"prosecco", r"cydr", r"nalewk(a|i)", r"cytrynowka", r"jagermeister",
                r"drink", r"aperitif", r"spritz", r"lezak", r"radler"],
    "dom": [r"szklan(ka|ki)", r"kielisz(ek|ki)"],
}

# "Filet", "płat", "porcja" same nic nie mówią — rozstrzyga kolejne słowo ("filet z karpia", "filet z kurczaka")
CUTS = r"filet(y|a)?|plat(y)?|porcj(a|e)|pier(s|si)|polędwic(a|y)|poledwic(a|y)|kawal(ek|ki)|plastr(y)?|dzwonk(o|a|i)"

# 3. Modyfikatory: (rodzaj wyjściowy, wzorzec w nazwie, nowy rodzaj)
MODIFIERS: List[Tuple[str, str, str]] = [
    ("mieso", r"faszerowan|z puree|nadziewan|panierowan|w sosie|w sos\b|z kasz|voila|teriyaki|do piekarnika|nuggets|w panierce|gotowe do pieczenia|"
              r"po mysliwsku|w marynacie|z boczkiem", "dania"),
    ("mieso", r"wedzon|pieczon|gotowan|w plastrach|plastry|krojon|konserwow|dojrzewaj|od krajana|pikok|kraina wedlin|"
              r"krakus|tarczynski|sokolow|morliny|berlinki|z wedzarni|szynkow", "wedliny"),
    ("wedliny", r"^(?!.*(?:kielbas|parow|kabanos|wedz)).*\brzeznik\b|surow(a|y|e) (szynka|boczek)|bez kosci 1 kg", "mieso"),
    ("ryby", r"wedzon|marynowan|w oleju|w sosie|w pomidor|konserw|po grecku|matjas|w zalewie|pasta|salatk|"
             r"w galarecie|po kaszubsku|pieczon|filety? z .* w ", "ryby_przetw"),
    ("ryby", r"panierowan|paluszki", "dania"),
    ("owoce_warzywa", r"konserwow|w zalewie|suszon|kandyzow|marynowan|w puszce|krojone w|przecier|koncentrat|"
                      r"passata|pelati|polpa|sos |dzem|mus |kiszon|tarte|obiadowe|korniszon", "przetwory"),
    ("owoce_warzywa", r"mrozon", "dania"),
    ("nabial", r"klarowan", "tluszcze"),
    ("sypkie", r"(na|z) pateln", "dania"),
    ("nabial", r"lody|w czekoladzie|wafel", "slodycze"),
    ("sypkie", r"\bmak(i)? (tort|poznan|pszen|zytn|orkisz|ziemniacz)", "sypkie"),
]

_NOUN_RES = [(kind, re.compile(r"^(?:" + "|".join(pats) + r")$")) for kind, pats in NOUNS.items()]
# Wpisy z kilku słów ("karczek pieczony") rozstrzygają dopiero wtedy, gdy żadne pojedyncze słowo nic nie mówi
_PHRASE_RES = [(kind, re.compile(r"\b(?:" + "|".join(p for p in pats if " " in p) + r")\b"))
               for kind, pats in NOUNS.items() if any(" " in p for p in pats)]
_CUTS_RE = re.compile(r"^(?:" + CUTS + r")$")
_OVERRIDE_RES = [(kind, re.compile(p)) for kind, p in OVERRIDES]
_MODIFIER_RES = [(src, re.compile(p), dst) for src, p, dst in MODIFIERS]
# Dopiski sklepów przed nazwą: "Szukaj na standzie", "Gotowe do pieczenia", "mrożony", "chłodzony"
_PREFIX_RE = re.compile(r"^(szukaj na standzie|wybrane kawalki miesa|takze na lidl\.?pl|mrozon[ya]|chlodzon[ya]|produkt polski)\s+")


_NOT_HOUSEWARE_RE = re.compile(r"dekoracyjn\w*|(?:na|z) pateln\w*|kwiat\w*|\bz mlynka|w torb\w*")


def _tokens(norm: str) -> List[str]:
    return [t for t in re.split(r"[^a-z0-9]+", norm) if t]


def _noun_kind(token: str) -> Optional[str]:
    for kind, rx in _NOUN_RES:
        if rx.match(token):
            return kind
    return None


@lru_cache(maxsize=32768)
def noun_kind(word: str) -> Optional[str]:
    """Rodzaj pojedynczego słowa ('groszek' → 'owoce_warzywa') albo None, gdy leksykon go nie zna."""
    return _noun_kind(strip_accents(word))


@lru_cache(maxsize=8192)
def head_noun(name: str) -> Optional[str]:
    """Pierwszy rozpoznany rzeczownik nazwy: 'Czekolada mleczna z orzechami' → 'czekolada'.

    To on mówi, czym produkt jest — orzechy w czekoladzie są dodatkiem, nie produktem.
    """
    tokens = _tokens(_PREFIX_RE.sub("", strip_accents(name or "").replace("ł", "l")))
    for i, t in enumerate(tokens[:8]):
        if _CUTS_RE.match(t):
            # "Filet z karpia" to karp, "Płat ze skórą" to po prostu płat
            return next((t2 for t2 in tokens[i + 1:i + 6] if _noun_kind(t2)), t)
        if _noun_kind(t):
            return t
    return None


@lru_cache(maxsize=8192)
def classify(name: str) -> Optional[str]:
    """Rodzaj produktu ('mieso', 'wedliny', 'jaja', ...) albo None, gdy nie wiadomo."""
    norm = _PREFIX_RE.sub("", strip_accents(name or "").replace("ł", "l"))
    tokens = _tokens(norm)
    if not tokens:
        return None

    # Rzeczownik na początku nazwy jest ważniejszy od marki dalej ("Ogórki konserwowe Krakus"),
    # ale reguły nadrzędne wygrywają z rzeczownikiem spoza jedzenia ("Jajko Kinder", "Kubek z lodem")
    head_kind = None
    head_index = None
    for i, t in enumerate(tokens[:8]):
        if _CUTS_RE.match(t):
            # "Filet z mintaja" -> ryby; "Płat ze skórą" bez dalszego rzeczownika -> mięso
            for t2 in tokens[i + 1:i + 6]:
                k = _noun_kind(t2)
                if k in ("mieso", "ryby", "ryby_przetw", "wedliny"):
                    head_kind, head_index = k, i
                    break
            if head_kind is None:
                if re.match(r"polędwic|poledwic", t):
                    head_kind = "wedliny"
                else:
                    head_kind = "mieso"
                head_index = i
            break
        k = _noun_kind(t)
        if k:
            head_kind, head_index = k, i
            break

    food_first = (head_index == 0 or head_kind == "przetwory") and head_kind not in NON_FOOD | {"slodycze"}
    for kind, rx in _OVERRIDE_RES:
        # "Majonez dekoracyjny", "Makaron na patelnię", "Mus z kwiatów pomarańczy" to nadal jedzenie
        if rx.search(_NOT_HOUSEWARE_RE.sub(" ", norm) if kind == "dom" and food_first else norm):
            # Marka słodyczy nie zmienia "Kawy Jacobs"; "Ogórki Krakus" to nadal ogórki
            if head_kind and head_index == 0 and kind in ("slodycze", "kawa_herbata") and head_kind not in ("jaja", "slodycze"):
                break
            head_kind = kind
            return head_kind

    if head_kind is None:
        return next((kind for kind, rx in _PHRASE_RES if rx.search(norm)), None)
    rest = " ".join(tokens)
    for src, rx, dst in _MODIFIER_RES:
        if head_kind == src and rx.search(rest):
            return dst
    return head_kind


def kind_label(kind: Optional[str]) -> str:
    return KIND_LABELS.get(kind or "", "Inne")
