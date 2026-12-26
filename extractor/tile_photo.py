"""Zdjęcie produktu z kafelka jednej oferty (Netto): cały obrazek jest jej, więc nie ma kogo pytać o właściciela.

Zostaje wybrać produkty spośród przedmiotów na kafelku: bez skrawków sąsiadów uciętych brzegiem i bez ozdób.
"""
from typing import Dict, List, Optional

from .product_photo import GRID, Blob, PagePhotos, Photo, Rect, _center_in, _free_rect, _gap, _same_word, _tag, _tokens


class TilePhotos(PagePhotos):
    """Jak PagePhotos, ale z jedną ofertą na całym obrazku."""

    def _tag(self, r: Rect) -> Rect:
        """Na kafelku metka dotyka produktu, więc jej pole rozlewa się czasem na etykietę: obcinamy je blisko cyfr."""
        w, h, got = r[2] - r[0], r[3] - r[1], _tag(self.small, r)
        return max(got[0], r[0] - 0.4 * w), max(got[1], r[1] - 0.4 * h), min(got[2], r[2] + 0.4 * w), min(got[3], r[3] + 0.4 * h)

    def _find(self) -> Dict[str, Photo]:
        o = self.offers[0]
        self.group, self.anchors, self.coarse = {o.key: o.key}, {}, list(self.blobs)
        room = self.w * self.h
        # Metki i opisy są już wycięte, więc duży przedmiot to produkt; prawie cały kafelek to jego tło
        found = [q for b in self.blobs for q in (self._unpack(b) if b.area > 0.6 * room else [b])]
        products = self._pick([b for b in found if b.area > 0.035 * room])
        if products:
            b = products[0] if len(products) == 1 else Blob(sorted(r for p in products for r in p.runs))
        else:
            b = self._scene()
            if b is None:
                self._skip([o], "brak przedmiotu")
                return {}
        self.blobs = [c for c in found if all(c is not p for p in products)]
        return {o.key: self._whole_photo(b)}

    def _whole_photo(self, b: Blob) -> Photo:
        x1, y1, x2, y2 = b.box
        return Photo(",".join(f"{v:.4f}" for v in (x1 / self.w, y1 / self.h, (x2 - x1) / self.w, (y2 - y1) / self.h)), "tile", blob=b)

    def _named(self, b: Blob) -> bool:
        return any(_same_word(w, t) for w in self.offers[0].words for t in self.words_on(b))

    def _pick(self, blobs: List[Blob]) -> List[Blob]:
        """Produkty oferty: największy (najlepiej z nazwą na opakowaniu) i podobnej wielkości obok niego."""
        if not blobs:
            return []
        big = max(b.area for b in blobs)
        top = max(blobs, key=lambda b: (self._named(b) and b.area > 0.3 * big, not self._at_edge(b) or b.area > 0.6 * big, b.area))
        out = [top]
        for b in sorted(blobs, key=lambda b: -b.area):
            if b is top or b.area < 0.3 * top.area or not self._named(b) and (self._at_edge(b) or self._named(top)):
                continue
            if min(_gap(b.box, c.box) for c in out) < 0.12 * GRID:
                out.append(b)
        return out

    def _make_cutter(self):
        cutter = super()._make_cutter()
        cutter.part = 0.04                           # skrawek sąsiada bywa wąski
        b = self.photos[self.offers[0].key].blob     # ta sama nazwa na produkcie to nadruk, a nie opis
        cutter.captions = [r for r in cutter.captions if not b.has((r[0] + r[2]) / 2 * self.k, (r[1] + r[3]) / 2 * self.k)]
        return cutter

    def _judge(self, o):
        """Sąsiad ucięty brzegiem kafelka i ozdoba bez napisu (kostki lodu, kieliszek) nie są z tej oferty."""
        def judge(boxes: List[Rect]) -> List[bool]:
            words = [{t for l in self.pack if _center_in(l, r, self.k) for t in _tokens(l.text)} for r in boxes]
            named = [any(_same_word(w, t) for w in o.words for t in seen) for seen in words]
            size = [(r[2] - r[0]) * (r[3] - r[1]) for r in boxes]
            keep = []
            for r, mine, seen, area in zip(boxes, named, words, size):
                edge = r[0] <= 3 or r[2] >= self.w - 3 or r[1] <= 3 or r[3] >= self.h - 3
                keep.append(mine or not (any(named) and not seen) and not (edge and area < 0.5 * max(size)))
            return keep if any(keep) else [True] * len(boxes)
        return judge

    def _scene(self) -> Optional[Blob]:
        """Vision nie widzi przedmiotu (pieczywo na stole): pole kafelka bez napisów."""
        r: Optional[Rect] = _free_rect((0, 0, self.w, self.h), self.cut, 6)
        if r is None or min(r[2] - r[0], r[3] - r[1]) < 0.25 * min(self.w, self.h) or not self._sharp(r, 5):
            return None
        b = Blob([(y, int(r[0]), int(r[2])) for y in range(int(r[1]), int(r[3]))])
        b.whole = True
        return b
