# GazetkoAgent na Linuksie (x86_64 albo ARM 64-bit, np. Raspberry Pi 4/5). Instrukcja: DEPLOYMENT.md.
FROM python:3.13-slim

ENV TZ=Europe/Warsaw \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    GAZETKI_OCR=rapidocr \
    GAZETKO_CONFIG_DIR=/app/data/konfiguracja

RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt requirements-ocr-linux.txt ./
RUN pip install --no-cache-dir -r requirements.txt -r requirements-ocr-linux.txt

COPY . .
# Modele OCR trafiają do obrazu przy budowaniu (z kontrolą SHA-256), więc kontener niczego już nie dociąga
RUN python -m extractor.ocr_rapidocr

# Aplikacja działa bez uprawnień roota i pisze tylko do /app/data (wolumen)
RUN useradd --uid 1000 --create-home gazetki \
    && mkdir -p data \
    && chown gazetki:gazetki data
USER gazetki

EXPOSE 8000
# --no-access-log: w adresach są wyszukiwane hasła i linki do list. 0.0.0.0 dotyczy wnętrza kontenera; o tym, kto widzi port, decyduje `ports` w docker-compose.yml (domyślnie localhost)
CMD ["uvicorn", "api.app:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log", "--no-server-header"]
