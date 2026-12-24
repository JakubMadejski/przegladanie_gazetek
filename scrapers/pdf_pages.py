"""Strony gazetki z PDF jako obrazy do OCR (za darmo, lokalnie): Quartz wbudowany w macOS, gdzie indziej pypdfium2."""
import sys
from pathlib import Path
from typing import Dict

from extractor.ocr import OcrUnavailable
from .common import ScraperError

WIDTH = 1500  # px — drobny druk (gramatura, cena za kg) czyta się pewnie


JPEG_QUALITY = 88


def _quartz():
    try:
        import Quartz
        from Foundation import NSURL
    except ImportError as e:
        raise OcrUnavailable("Brak pakietu do czytania PDF. Zainstaluj: pip install -r requirements.txt") from e
    return Quartz, NSURL


def _pdfium(pdf: Path):
    """Dokument otwarty przez pypdfium2 (Linux)."""
    try:
        import pypdfium2
    except ImportError as e:
        raise OcrUnavailable("Brak pakietu do czytania PDF. Zainstaluj: pip install -r requirements-ocr-linux.txt") from e
    try:
        return pypdfium2.PdfDocument(pdf)
    except pypdfium2.PdfiumError as e:
        raise ScraperError(f"Nie można otworzyć PDF: {pdf.name}") from e


def _open(pdf: Path):
    quartz, nsurl = _quartz()
    doc = quartz.CGPDFDocumentCreateWithURL(nsurl.fileURLWithPath_(str(pdf)))
    if doc is None:
        raise ScraperError(f"Nie można otworzyć PDF: {pdf.name}")
    return quartz, nsurl, doc


def pdf_page_count(pdf: Path) -> int:
    if sys.platform != "darwin":
        with _pdfium(pdf) as doc:
            return len(doc)
    quartz, _, doc = _open(pdf)
    return quartz.CGPDFDocumentGetNumberOfPages(doc)


def _render_pdfium(pdf: Path, dest: Dict[int, Path], width: int) -> None:
    with _pdfium(pdf) as doc:
        for number, path in dest.items():
            if not 1 <= number <= len(doc) or not doc[number - 1].get_width():
                raise ScraperError(f"PDF bez strony {number}: {pdf.name}")
            page = doc[number - 1]
            image = page.render(scale=width / page.get_width()).to_pil().convert("RGB")
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(path.suffix + ".part")
            image.save(tmp, "JPEG", quality=JPEG_QUALITY)
            tmp.replace(path)


def render_pdf(pdf: Path, dest: Dict[int, Path], width: int = WIDTH) -> None:
    """Zapisuje strony PDF (numer od 1 → plik JPEG)."""
    if sys.platform != "darwin":
        return _render_pdfium(pdf, dest, width)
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
                                          {quartz.kCGImageDestinationLossyCompressionQuality: JPEG_QUALITY / 100})
        if not quartz.CGImageDestinationFinalize(out):
            raise ScraperError(f"Nie udało się zapisać strony {number} z {pdf.name}")
        tmp.replace(path)
