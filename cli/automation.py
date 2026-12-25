"""Codzienne pobieranie gazetek w tle (launchd na macOS) i powiadomienia o obserwowanych produktach.

Wszystko darmowe i lokalne: launchd uruchamia `python -m cli.main sync --powiadom --jesli-trzeba` o wybranej godzinie.
Gdy Mac wtedy spał, launchd robi to po wybudzeniu; gdy był wyłączony — nie robi nic, dlatego sprawdzamy też po
zalogowaniu (RunAtLoad) i jeszcze dwa razy w ciągu dnia. Gdy dzisiejsze gazetki już są, takie sprawdzenie nic nie pobiera.
"""
import os
import plistlib
import subprocess
import sys
from pathlib import Path
from typing import List, Optional

from models import WatchStatus

LABEL = "pl.gazetkoagent.sync"
PROJECT_DIR = Path(__file__).resolve().parent.parent
LOG_PATH = PROJECT_DIR / "data" / "sync.log"


def plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


RETRY_HOURS = (4, 8)   # tyle godzin po pierwszej próbie zaglądamy jeszcze raz


def build_plist(hour: int, minute: int, python: Optional[str] = None) -> dict:
    return {
        "Label": LABEL,
        # caffeinate: Mac nie zaśnie w połowie pobierania
        "ProgramArguments": ["/usr/bin/caffeinate", "-i", python or sys.executable, "-m", "cli.main", "sync", "--powiadom",
                             "--jesli-trzeba"],
        "WorkingDirectory": str(PROJECT_DIR),
        "StartCalendarInterval": [{"Hour": h, "Minute": minute} for h in (hour, *(hour + r for r in RETRY_HOURS)) if h < 24],
        "RunAtLoad": True,
        "StandardOutPath": str(LOG_PATH),
        "StandardErrorPath": str(LOG_PATH),
        "EnvironmentVariables": {"PYTHONUNBUFFERED": "1", "NO_COLOR": "1"},
    }


def _launchctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True)


def enable(hour: int = 7, minute: int = 30) -> Path:
    """Instaluje i włącza codzienny sync (nadpisuje poprzednie ustawienie)."""
    path = plist_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    domain = f"gui/{os.getuid()}"
    if path.exists():
        _launchctl("bootout", domain, str(path))
    with open(path, "wb") as f:
        plistlib.dump(build_plist(hour, minute), f)
    res = _launchctl("bootstrap", domain, str(path))
    if res.returncode != 0 and "already" not in (res.stderr or ""):
        raise RuntimeError(res.stderr.strip() or "launchctl bootstrap nie zadziałał")
    return path


def disable() -> bool:
    path = plist_path()
    if not path.exists():
        return False
    _launchctl("bootout", f"gui/{os.getuid()}", str(path))
    path.unlink()
    return True


def status() -> Optional[dict]:
    """Ustawienia codziennego sync albo None, gdy jest wyłączony."""
    path = plist_path()
    if not path.exists():
        return None
    with open(path, "rb") as f:
        data = plistlib.load(f)
    when = data.get("StartCalendarInterval") or {}
    when = when[0] if isinstance(when, list) else when
    loaded = _launchctl("print", f"gui/{os.getuid()}/{LABEL}").returncode == 0
    return {"hour": when.get("Hour"), "minute": when.get("Minute"), "loaded": loaded, "log": str(LOG_PATH),
            "outdated": "--jesli-trzeba" not in data.get("ProgramArguments", [])}


def trim_log(max_bytes: int = 1_000_000, keep_bytes: int = 200_000) -> None:
    """Log codziennego sync nie rośnie w nieskończoność: zostawiamy ostatnie ~200 KB."""
    try:
        if LOG_PATH.exists() and LOG_PATH.stat().st_size > max_bytes:
            with open(LOG_PATH, "rb") as f:
                f.seek(-keep_bytes, os.SEEK_END)
                tail = f.read()
            with open(LOG_PATH, "wb") as f:
                f.write(tail[tail.find(b"\n") + 1:])
    except OSError:
        pass


def watch_notification(statuses: List[WatchStatus]) -> Optional[str]:
    """Treść powiadomienia o nowych promocjach obserwowanych produktów (None, gdy nic nowego)."""
    lines = []
    for st in statuses:
        new = set(st.new_ids)
        deals = [d for d in st.deals if d.id in new]
        groups = [g for g in st.group_offers if g.id in new]
        if deals:
            d = deals[0]
            price = f"{d.unit_price:.2f} zł/kg" if d.sold_by_weight and d.unit_price else f"{d.promo_price:.2f} zł"
            lines.append(f"{st.item.query}: {d.store.value} {price}".replace(".", ","))
        elif groups:
            g = groups[0]
            lines.append(f"{st.item.query}: {g.store.value} {g.mechanic}")
    if not lines:
        return None
    head = f"{len(lines)} {'obserwowany produkt' if len(lines) == 1 else 'obserwowane produkty' if len(lines) < 5 else 'obserwowanych produktów'} w nowej promocji"
    return head + "\n" + "\n".join(lines[:4]) + ("\n…" if len(lines) > 4 else "")


def notify(message: str, title: str = "GazetkoAgent") -> bool:
    """Powiadomienie macOS (Centrum powiadomień). Zwraca False, gdy się nie udało."""
    head, _, rest = message.partition("\n")
    script = f'display notification {_as(rest or head)} with title {_as(title)} subtitle {_as(head if rest else "")}'
    try:
        return subprocess.run(["osascript", "-e", script], capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _as(text: str) -> str:
    """Tekst jako literał AppleScript."""
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'
