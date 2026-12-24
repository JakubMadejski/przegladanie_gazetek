"""Strony gazetki z PDF jako obrazy do OCR — przez wbudowany w macOS framework Quartz (za darmo, lokalnie)."""
from pathlib import Path
from typing import Dict

from extractor.ocr import OcrUnavailable
from .common import ScraperError

WIDTH = 1500  # px — drobny druk (gramatura, cena za kg) czyta się pewnie


def _quartz():
    try:
        import Quartz
        from Foundation import NSURL
    except ImportError as e:
        raise OcrUnavailable("Odczyt gazetek z PDF działa tylko na macOS (pyobjc-framework-Quartz).") from e
    return Quartz, NSURL


def _open(pdf: Path):
    quartz, nsurl = _quartz()
    doc = quartz.CGPDFDocumentCreateWithURL(nsurl.fileURLWithPath_(str(pdf)))
    if doc is None:
        raise ScraperError(f"Nie można otworzyć PDF: {pdf.name}")
    return quartz, nsurl, doc


def pdf_page_count(pdf: Path) -> int:
    quartz, _, doc = _open(pdf)
    return quartz.CGPDFDocumentGetNumberOfPages(doc)


def render_pdf(pdf: Path, dest: Dict[int, Path], width: int = WIDTH) -> None:
    """Zapisuje strony PDF (numer od 1 → plik JPEG)."""
    quartz, nsurl, doc = _open(pdf)
    for number, path in dest.items():
        page = quartz.CGPDFDocumentGetPage(doc, number)
        box = quartz.CGPDFPageGetBoxRect(page, quartz.kCGPDFCropBox)
        if page is None or not box.size.width:
            raise ScraperError(f"PDF bez strony {number}: {pdf.name}")
        scale = width / box.size.width
        height = int(box.size.height * scale)
        ctx = quartz.CGBitmapContextCreate(None, width, height, 8, width * 4,
                                           quartz.CGColorSpaceCreateDeviceRGB(), quartz.kCGImageAlphaPremultipliedLast)
        quartz.CGContextSetRGBFillColor(ctx, 1, 1, 1, 1)
        quartz.CGContextFillRect(ctx, quartz.CGRectMake(0, 0, width, height))
        quartz.CGContextScaleCTM(ctx, scale, scale)
        quartz.CGContextTranslateCTM(ctx, -box.origin.x, -box.origin.y)
        quartz.CGContextDrawPDFPage(ctx, page)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".part")   # przerwany zapis nie zostawia uszkodzonej strony
        out = quartz.CGImageDestinationCreateWithURL(nsurl.fileURLWithPath_(str(tmp)), "public.jpeg", 1, None)
        quartz.CGImageDestinationAddImage(out, quartz.CGBitmapContextCreateImage(ctx),
                                          {quartz.kCGImageDestinationLossyCompressionQuality: 0.88})
        if not quartz.CGImageDestinationFinalize(out):
            raise ScraperError(f"Nie udało się zapisać strony {number} z {pdf.name}")
        tmp.replace(path)
