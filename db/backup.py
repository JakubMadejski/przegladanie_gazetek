"""Kopie zapasowe bazy: jedna przed każdym pobraniem gazetek, spakowane, w data/kopie.

Oferty da się pobrać jeszcze raz, ale list, ustawień, obserwowanych i historii cen już nie. Dlatego uszkodzona
baza nie zatrzymuje programu: repair_if_damaged() odkłada ją na bok i wraca do ostatniej dobrej kopii.
"""
import gzip
import os
import re
import shutil
import sqlite3
import tempfile
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import List, NamedTuple, Optional

from .database import BUSY_TIMEOUT_S, DEFAULT_DB_PATH, Database
from .lock import SyncLock
from .problems import is_damaged

KEEP_DAYS = 7      # po jednej kopii z ostatnich tylu dni, w których pobierano gazetki…
KEEP_LATEST = 3    # …i zawsze tyle najnowszych
KEEP_DAMAGED = 3
NAME_RE = re.compile(r"gazetki-(\d{8}-\d{6})(?:-\d+)?\.db\.gz")
# Dane klienta (reszta wróci przy następnym pobraniu gazetek)
USER_TABLES = ("settings", "saved_lists", "watchlist", "hidden_deals", "shared_lists", "shared_list_items",
               "price_history", "alert_offers", "alert_watches", "alert_log")


class Backup(NamedTuple):
    path: Path
    made: datetime
    size: int


class DamagedBackup(RuntimeError):
    """Pliku kopii nie da się użyć."""


def backup_dir(db_path: Path) -> Path:
    return Path(db_path).parent / "kopie"


def list_backups(db_path: Path) -> List[Backup]:
    """Kopie od najnowszej."""
    out = []
    for path in backup_dir(db_path).glob("gazetki-*.db.gz"):
        m = NAME_RE.fullmatch(path.name)
        if m:
            out.append(Backup(path, datetime.strptime(m.group(1), "%Y%m%d-%H%M%S"), path.stat().st_size))
    return sorted(out, key=lambda b: (b.made, b.path.name), reverse=True)


def check(db_path: Path) -> Optional[str]:
    """None, gdy baza jest cała; inaczej opis pierwszego uszkodzenia."""
    try:
        with closing(sqlite3.connect(db_path, timeout=BUSY_TIMEOUT_S)) as conn:
            result = conn.execute("PRAGMA quick_check(1)").fetchone()[0]
        return None if result == "ok" else result
    except sqlite3.DatabaseError as e:
        if is_damaged(e):
            return str(e)
        raise


def _tables(conn: sqlite3.Connection) -> set:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def _is_empty(conn: sqlite3.Connection) -> bool:
    known = _tables(conn)
    return not any(conn.execute(f"SELECT EXISTS (SELECT 1 FROM {t})").fetchone()[0]
                   for t in (*USER_TABLES, "product_deals") if t in known)


def make_backup(db_path: Path) -> Optional[Path]:
    """Zapisuje kopię i usuwa najstarsze. None: baza jest pusta (jej kopia tylko wypchnęłaby dobre)."""
    folder = backup_dir(db_path)
    folder.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=folder, prefix=".robocze-") as tmp:
        plain = Path(tmp) / "kopia.db"
        with closing(sqlite3.connect(db_path, timeout=BUSY_TIMEOUT_S)) as src, closing(sqlite3.connect(plain)) as dst:
            if _is_empty(src):
                return None
            src.backup(dst)   # spójna kopia także wtedy, gdy strona właśnie coś zapisuje
        problem = check(plain)
        if problem:
            error = sqlite3.DatabaseError(problem)
            error.sqlite_errorcode = sqlite3.SQLITE_CORRUPT   # po tym poznaje ją problem_text()
            raise error
        packed = Path(tmp) / "kopia.db.gz"
        with open(plain, "rb") as f, gzip.open(packed, "wb", compresslevel=6) as out:
            shutil.copyfileobj(f, out)
        os.chmod(packed, 0o600)
        base = f"gazetki-{datetime.now():%Y%m%d-%H%M%S}"
        dest, n = folder / f"{base}.db.gz", 1
        while dest.exists():
            dest, n = folder / f"{base}-{n}.db.gz", n + 1
        os.replace(packed, dest)
    _drop_old(db_path)
    return dest


def _drop_old(db_path: Path) -> None:
    backups = list_backups(db_path)
    keep = {b.path for b in backups[:KEEP_LATEST]}
    days: dict = {}
    for b in backups:   # od najnowszej: pierwsza z danego dnia zostaje
        days.setdefault(b.made.date(), b.path)
    keep |= {days[d] for d in sorted(days, reverse=True)[:KEEP_DAYS]}
    for b in backups:
        if b.path not in keep:
            b.path.unlink(missing_ok=True)


def _unpack(backup: Path, dest: Path) -> None:
    try:
        with gzip.open(backup, "rb") as f, open(dest, "wb") as out:
            shutil.copyfileobj(f, out)
        broken = check(dest)
        if not broken:
            with closing(sqlite3.connect(dest)) as conn:
                broken = None if "product_deals" in _tables(conn) else "to nie jest baza GazetkoAgent"
    except (EOFError, gzip.BadGzipFile, sqlite3.DatabaseError) as e:
        broken = str(e)
    if broken:
        raise DamagedBackup(f"Kopia {backup.name} jest uszkodzona ({broken}).")


def check_backup(backup: Path) -> Optional[str]:
    """None, gdy kopia jest dobra; inaczej opis uszkodzenia."""
    with tempfile.TemporaryDirectory() as tmp:
        try:
            _unpack(backup, Path(tmp) / "kopia.db")
        except DamagedBackup as e:
            return str(e)
    return None


def restore(db_path: Path, backup: Path) -> None:
    """Zastępuje bazę kopią. Obecna baza też zostaje: cała jako nowa kopia, uszkodzona odłożona obok."""
    folder = backup_dir(db_path)
    with SyncLock(db_path), tempfile.TemporaryDirectory(dir=folder, prefix=".robocze-") as tmp:
        plain = Path(tmp) / "kopia.db"
        _unpack(backup, plain)
        if db_path.exists() and check(db_path) is None:
            make_backup(db_path)
            # Przez SQLite, a nie podmianą pliku: działająca strona od razu widzi nowe dane i niczego nie nadpisze
            with closing(sqlite3.connect(plain)) as src, \
                    closing(sqlite3.connect(db_path, timeout=BUSY_TIMEOUT_S)) as dst:
                src.backup(dst)
        else:
            _set_aside(db_path)
            os.replace(plain, db_path)
    Database(db_path)   # kopia ze starszej wersji programu: brakujące kolumny


def _set_aside(db_path: Path) -> Optional[Path]:
    """Odkłada uszkodzoną bazę. Razem z dziennikiem: inaczej SQLite wpisałby go do nowej bazy."""
    if not db_path.exists():
        return None
    aside = db_path.with_name(f"{db_path.stem}-uszkodzona-{datetime.now():%Y%m%d-%H%M%S}.db")
    os.replace(db_path, aside)
    for suffix in ("-journal", "-wal", "-shm"):
        extra = db_path.with_name(db_path.name + suffix)
        if extra.exists():
            os.replace(extra, aside.with_name(aside.name + suffix))
    for old in sorted(db_path.parent.glob(f"{db_path.stem}-uszkodzona-*.db"), reverse=True)[KEEP_DAMAGED:]:
        for f in old.parent.glob(old.name + "*"):
            f.unlink(missing_ok=True)
    return aside


def _salvage(damaged: Path, db_path: Path) -> None:
    """Dane klienta zmienione po ostatniej kopii: bierzemy tabele, które z uszkodzonej bazy czytają się w całości."""
    try:
        src = sqlite3.connect(damaged)
    except sqlite3.Error:
        return
    with closing(src), closing(sqlite3.connect(db_path, timeout=BUSY_TIMEOUT_S)) as dst:
        for table in USER_TABLES:
            try:
                cur = src.execute(f"SELECT * FROM {table}")
                columns, rows = [c[0] for c in cur.description], cur.fetchall()
                if not rows:
                    continue
                known = {r[1] for r in dst.execute(f"PRAGMA table_info({table})")}
                if not known:   # tabele alertów powstają dopiero po ich włączeniu
                    dst.execute(src.execute("SELECT sql FROM sqlite_master WHERE name = ?", (table,)).fetchone()[0])
                elif not known.issuperset(columns):
                    continue
                with dst:
                    dst.execute(f"DELETE FROM {table}")
                    dst.executemany(f"INSERT INTO {table} ({', '.join(columns)}) "
                                    f"VALUES ({', '.join('?' * len(columns))})", rows)
            except sqlite3.Error:
                continue   # ta tabela zostaje z kopii


def repair_if_damaged(db_path: Optional[Path] = None) -> Optional[str]:
    """Wołane przed otwarciem bazy. Zwraca zdanie dla klienta, gdy trzeba było ją ratować, a None, gdy jest cała."""
    path = Path(db_path or DEFAULT_DB_PATH)
    if not path.exists() or check(path) is None:
        return None
    with SyncLock(path, wait=60):
        if check(path) is None:   # inny program zdążył już naprawić
            return None
        damaged = _set_aside(path)
        used = None
        for b in list_backups(path):
            tmp = path.with_name(path.name + ".przywracana")
            try:
                _unpack(b.path, tmp)
            except DamagedBackup:
                tmp.unlink(missing_ok=True)
                continue
            os.replace(tmp, path)
            used = b
            break
        Database(path)
        _salvage(damaged, path)
    if used:
        what = f"Baza była uszkodzona, więc wróciła kopia z {used.made:%d.%m.%Y %H:%M}."
    else:
        what = "Baza była uszkodzona, a dobrej kopii nie ma, więc powstała nowa. Zostało w niej to, co dało się odczytać."
    return f"{what} Uszkodzony plik: {damaged}. Pobierz gazetki jeszcze raz: python -m cli.main sync"
