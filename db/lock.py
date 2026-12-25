"""Blokada na pliku: dwa pobierania gazetek naraz (ręczne i to z rana) nie mogą sobie przeszkadzać.

System zwalnia ją sam, gdy program się skończy — także przerwany albo zabity, więc nie ma czego sprzątać.
"""
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

from .problems import SyncBusy

try:
    import fcntl
except ImportError:   # Windows: bez blokady
    fcntl = None


def lock_path(db_path: Path) -> Path:
    return Path(db_path).with_suffix(".lock")


def busy_text(db_path: Path) -> str:
    try:
        since = lock_path(db_path).read_text(encoding="utf-8").strip()
    except OSError:
        since = ""
    return ("Gazetki są właśnie pobierane" + (f" (od {since[11:16]})" if len(since) > 15 else "")
            + ". Poczekaj, aż tamto pobieranie się skończy.")


class SyncLock:
    """`with SyncLock(ścieżka bazy): ...` — SyncBusy, gdy ktoś inny ją trzyma."""

    def __init__(self, db_path: Path, wait: float = 1.0):
        self.db_path, self.path, self.wait = db_path, lock_path(db_path), wait
        self._fd: Optional[int] = None

    def __enter__(self) -> "SyncLock":
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        deadline = time.monotonic() + self.wait   # chwila cierpliwości: running() też na moment bierze blokadę
        while fcntl:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    os.close(fd)
                    raise SyncBusy(busy_text(self.db_path)) from None
                time.sleep(0.05)
        os.ftruncate(fd, 0)
        os.write(fd, datetime.now().isoformat(timespec="seconds").encode())
        self._fd = fd
        return self

    def __exit__(self, *_):
        os.close(self._fd)   # zamknięcie pliku zwalnia blokadę
        self._fd = None


def sync_running(db_path: Path) -> bool:
    """Czy w tej chwili ktoś pobiera gazetki."""
    path = lock_path(db_path)
    if not fcntl or not path.exists():
        return False
    fd = os.open(path, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return False
    except OSError:
        return True
    finally:
        os.close(fd)
