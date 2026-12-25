"""Kłopoty z bazą i dyskiem opisane po polsku: zajęta, uszkodzona, brak miejsca."""
import errno
import sqlite3
from typing import Optional

DAMAGED = "Baza danych jest uszkodzona. Przywróć kopię zapasową: python -m cli.main kopie przywroc"
BUSY = "Baza jest teraz zajęta (pewnie trwa pobieranie gazetek). Spróbuj za chwilę."
DISK_FULL = "Brakuje miejsca na dysku. Zwolnij trochę i spróbuj jeszcze raz."
NO_ACCESS = "Nie można otworzyć albo zapisać bazy danych. Sprawdź, czy katalog „data” istnieje i czy masz do niego dostęp."


class SyncBusy(RuntimeError):
    """Inne pobieranie gazetek właśnie trwa."""


def _code(e: BaseException) -> int:
    return (getattr(e, "sqlite_errorcode", None) or 0) & 0xFF


def is_damaged(e: BaseException) -> bool:
    return isinstance(e, sqlite3.DatabaseError) and _code(e) in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB)


def is_busy(e: BaseException) -> bool:
    return isinstance(e, sqlite3.Error) and _code(e) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


def is_disk_full(e: BaseException) -> bool:
    return (isinstance(e, sqlite3.Error) and _code(e) == sqlite3.SQLITE_FULL) or \
        (isinstance(e, OSError) and e.errno in (errno.ENOSPC, errno.EDQUOT))


def problem_text(e: BaseException) -> Optional[str]:
    """Zdanie dla klienta albo None, gdy to nie jest kłopot z bazą ani dyskiem."""
    if is_damaged(e):
        return DAMAGED
    if is_busy(e):
        return BUSY
    if is_disk_full(e):
        return DISK_FULL
    if isinstance(e, sqlite3.Error) and _code(e) in (sqlite3.SQLITE_READONLY, sqlite3.SQLITE_CANTOPEN,
                                                     sqlite3.SQLITE_IOERR, sqlite3.SQLITE_PERM):
        return NO_ACCESS
    return None
