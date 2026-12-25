"""Codzienne pobieranie gazetek na serwerze bez crona i launchd (usługa `sync` w docker-compose.yml).

Uruchomienie: python deploy/codzienny_sync.py  (godzina w GAZETKI_SYNC, domyślnie 7:30, strefa czasowa z TZ).
Gdy baza jest pusta, pierwsze pobranie rusza od razu.
"""
import os
import re
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
RETRY_HOURS = (3, 5)


def parse_time(text: str) -> tuple:
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", text.strip())
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise SystemExit(f"GAZETKI_SYNC={text}: podaj godzinę jak 7:30")
    return int(m.group(1)), int(m.group(2))


def next_run(now: datetime, hour: int, minute: int) -> datetime:
    """Najbliższa taka godzina po `now` (dziś albo jutro)."""
    run = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return run if run > now else run + timedelta(days=1)


def sync() -> None:
    """Pobiera gazetki; gdy któregoś sklepu się nie udało, próbuje jeszcze za RETRY_HOURS godzin (tylko brakujące)."""
    for wait in (0, *RETRY_HOURS):
        if wait:
            print(f"Nie wszystko się pobrało; następna próba za {wait} godz.", flush=True)
            time.sleep(wait * 3600)
        code = subprocess.run([sys.executable, "-m", "cli.main", "sync", "--jesli-trzeba"], cwd=PROJECT_DIR).returncode
        if not code:
            return
    print("Nadal czegoś brakuje; następna próba jutro.", flush=True)


def database_empty() -> bool:
    sys.path.insert(0, str(PROJECT_DIR))
    from db.database import Database
    return Database().get_stats()["deals_count"] == 0


def main() -> None:
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))   # szybkie `docker compose stop`
    hour, minute = parse_time(os.environ.get("GAZETKI_SYNC") or "7:30")
    if database_empty():
        sync()
    while True:
        run = next_run(datetime.now(), hour, minute)
        print(f"Następne pobranie gazetek: {run:%d.%m.%Y %H:%M}", flush=True)
        # Krótkie drzemki zamiast jednej długiej: zmiana czasu i uśpienie komputera nie przesuwają godziny
        while datetime.now() < run:
            time.sleep(30)
        sync()


if __name__ == "__main__":
    main()
