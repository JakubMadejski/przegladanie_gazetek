"""Kanały alertów na telefon: ntfy i e-mail. Domyślnie wyłączone — bez pliku ustawień nic nie opuszcza komputera.

Ustawienia są poza repozytorium i poza bazą, w pliku tylko dla właściciela (0600):
~/.config/gazetkoagent/powiadomienia.json. Temat ntfy działa jak hasło, więc też tam siedzi.
Hasło SMTP i token ntfy: zmienna środowiskowa albo osobny plik 0600 — nigdy baza, log ani argument polecenia.
Komunikaty błędów nie zawierają tematu, adresów ani odpowiedzi serwera, bo trafiają do data/sync.log.
"""
import ipaddress
import json
import os
import re
import secrets
import smtplib
import ssl
import stat
import time
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path
from typing import Callable, Dict, List, Optional
from urllib.parse import urlsplit

import httpx

CHANNELS = ("ntfy", "email")
PUBLIC_NTFY = "https://ntfy.sh"
TOPIC_RE = re.compile(r"[-_A-Za-z0-9]{1,64}")
TOPIC_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"   # bez znaków, które łatwo pomylić przy przepisywaniu
TIMEOUT = 20.0
RETRY_DELAYS = (2.0, 8.0)   # ponowienia od razu; potem dopiero przy następnym pobraniu gazetek
SMTP_PASSWORD_ENV, NTFY_TOKEN_ENV = "GAZETKO_SMTP_PASSWORD", "GAZETKO_NTFY_TOKEN"


class AlertError(Exception):
    """Nie wysłano; treść jest dla klienta (bez sekretów). transient: warto zaraz spróbować ponownie."""

    def __init__(self, message: str, transient: bool = False):
        super().__init__(message)
        self.transient = transient


# ---------- Ustawienia ----------

def config_dir() -> Path:
    return Path(os.environ.get("GAZETKO_CONFIG_DIR") or Path.home() / ".config" / "gazetkoagent")


def config_path() -> Path:
    return config_dir() / "powiadomienia.json"


def smtp_password_path() -> Path:
    return config_dir() / "smtp-haslo"


def ntfy_token_path() -> Path:
    return config_dir() / "ntfy-token"


def write_private(path: Path, text: str) -> None:
    """Zapisuje plik czytelny tylko dla właściciela (0600 od pierwszej chwili, podmiana w całości)."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def load_config() -> Dict[str, dict]:
    try:
        if config_path().stat().st_mode & 0o077:
            os.chmod(config_path(), 0o600)   # plik edytowany ręcznie: temat ntfy to też sekret
        data = json.loads(config_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        raise AlertError(f"nie da się odczytać ustawień: {config_path()}") from None
    return {k: v for k, v in data.items() if k in CHANNELS and isinstance(v, dict)} if isinstance(data, dict) else {}


def save_config(config: Dict[str, dict]) -> None:
    write_private(config_path(), json.dumps(config, ensure_ascii=False, indent=2))


def enabled_channels(config: Optional[Dict[str, dict]] = None) -> List[str]:
    config = load_config() if config is None else config
    return [c for c in CHANNELS if config.get(c, {}).get("enabled")]


def inside_git(path: Path) -> bool:
    return any((p / ".git").exists() for p in path.resolve().parents)


def read_secret(env: str, path: Path) -> Optional[str]:
    """Sekret ze zmiennej środowiskowej albo z pliku 0600 poza repozytorium; None, gdy nie ma żadnego."""
    if os.environ.get(env):
        return os.environ[env]
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.getuid():
        raise AlertError(f"plik z hasłem mogą czytać inni — popraw: chmod 600 {path}")
    if inside_git(path):
        raise AlertError("plik z hasłem leży w repozytorium git — przenieś go poza nie")
    return path.read_text(encoding="utf-8").strip() or None


# ---------- Sprawdzanie danych ----------

def new_topic() -> str:
    """Losowy temat ntfy, którego nie da się zgadnąć (ok. 128 bitów)."""
    return "".join(secrets.choice(TOPIC_ALPHABET) for _ in range(26))


def is_local_host(host: str) -> bool:
    """Komputer w domu: localhost, prywatny adres IP albo nazwa bez domeny / z końcówką sieci domowej."""
    try:
        address = ipaddress.ip_address(host)
        return address.is_private or address.is_loopback
    except ValueError:
        return "." not in host or host.endswith((".local", ".lan", ".home", ".home.arpa", ".internal"))


def is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


def clean_server(url: str) -> str:
    """Adres serwera ntfy; ValueError z komunikatem, gdy jest zły albo niebezpieczny."""
    url = url.strip().rstrip("/")
    try:
        parts = urlsplit(url if "://" in url else f"https://{url}")
        host, port = parts.hostname, parts.port
    except ValueError:
        host = port = None
    if not host or parts.scheme not in ("http", "https") or parts.path or parts.query or parts.fragment:
        raise ValueError("Adres serwera to np. https://ntfy.sh albo http://192.168.1.10:8080 (bez tematu na końcu).")
    if parts.username or parts.password:
        raise ValueError("Nie podawaj hasła w adresie serwera — zostałoby w historii poleceń.")
    if parts.scheme == "http" and not is_local_host(host):
        raise ValueError("Serwer w internecie musi mieć adres https:// — inaczej treść może przeczytać każdy po drodze.")
    return f"{parts.scheme}://{f'[{host}]' if ':' in host else host}{f':{port}' if port else ''}"


def is_public_ntfy(server: str) -> bool:
    host = urlsplit(server).hostname or ""
    return host == "ntfy.sh" or host.endswith(".ntfy.sh")


# ---------- Wysyłanie ----------

def send_ntfy(settings: dict, title: str, body: str) -> None:
    # Temat w treści JSON, a nie w adresie: adresy lądują w logach serwerów pośredniczących
    payload = {"topic": settings["topic"], "title": title, "message": body, "tags": ["shopping_cart"]}
    token = read_secret(NTFY_TOKEN_ENV, ntfy_token_path())
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        status = httpx.post(settings["server"], json=payload, headers=headers, timeout=TIMEOUT,
                            follow_redirects=False).status_code
    except httpx.ReadTimeout:
        # Wiadomość mogła już dotrzeć — nie ponawiamy od razu, żeby jej nie powtórzyć
        raise AlertError("serwer ntfy nie odpowiedział na czas") from None
    except (httpx.HTTPError, httpx.InvalidURL, ValueError):
        raise AlertError("brak połączenia z serwerem ntfy", transient=True) from None
    if status in (401, 403):
        raise AlertError("serwer ntfy odmówił dostępu (temat zajęty albo potrzebny token)")
    if not 200 <= status < 300:
        raise AlertError(f"serwer ntfy zwrócił błąd {status}", transient=status == 429 or status >= 500)


def send_email(settings: dict, title: str, body: str) -> None:
    host, port, user = settings["host"], int(settings["port"]), settings.get("user")
    password = read_secret(SMTP_PASSWORD_ENV, smtp_password_path()) if user else None
    if user and not password:
        raise AlertError("brak hasła do poczty — uruchom: python -m cli.main powiadomienia email")
    message = EmailMessage()
    message["Subject"], message["From"], message["To"] = title, settings["from"], settings["to"]
    message["Date"] = formatdate(localtime=True)
    # Domyślny Message-ID i powitanie SMTP zdradzałyby nazwę tego komputera
    message["Message-ID"] = make_msgid(domain=settings["from"].rpartition("@")[2] or "localhost")
    message.set_content(body)
    context = ssl.create_default_context()
    try:
        if port == 465:
            smtp = smtplib.SMTP_SSL(host, port, local_hostname="localhost", timeout=TIMEOUT, context=context)
        else:
            smtp = smtplib.SMTP(host, port, local_hostname="localhost", timeout=TIMEOUT)
        try:
            smtp.ehlo()
            if port != 465:
                if smtp.has_extn("starttls"):
                    smtp.starttls(context=context)
                    smtp.ehlo()
                elif not is_loopback(host):
                    raise AlertError("serwer poczty nie obsługuje szyfrowania (użyj portu 465 albo 587)")
            if user:
                smtp.login(user, password)
            smtp.send_message(message)
        finally:
            try:
                smtp.quit()
            except (smtplib.SMTPException, OSError):
                smtp.close()   # wiadomość jest już przyjęta albo leci właściwy błąd
    except smtplib.SMTPAuthenticationError:
        raise AlertError("serwer poczty odrzucił login lub hasło (Gmail, Onet i WP wymagają hasła aplikacji)") from None
    except (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused):
        raise AlertError("serwer poczty odrzucił adres nadawcy lub odbiorcy") from None
    except smtplib.SMTPNotSupportedError:
        raise AlertError("serwer poczty nie obsługuje logowania na tym porcie (użyj 465 albo 587)") from None
    except ssl.SSLError:
        raise AlertError("nie udało się nawiązać szyfrowanego połączenia z serwerem poczty") from None
    except smtplib.SMTPResponseException as e:
        raise AlertError(f"serwer poczty zwrócił błąd {e.smtp_code}", transient=400 <= e.smtp_code < 500) from None
    except (smtplib.SMTPException, OSError):
        raise AlertError("brak połączenia z serwerem poczty", transient=True) from None


SENDERS: Dict[str, Callable[[dict, str, str], None]] = {"ntfy": send_ntfy, "email": send_email}


def send(channel: str, settings: dict, title: str, body: str) -> None:
    """Wysyła wiadomość; przy chwilowych błędach próbuje jeszcze dwa razy, potem AlertError."""
    for delay in RETRY_DELAYS + (None,):
        try:
            return SENDERS[channel](settings, title, body)
        except AlertError as e:
            if not e.transient or delay is None:
                raise
        except (KeyError, TypeError, ValueError):   # ręcznie zepsuty plik ustawień, niedozwolone znaki w adresie
            raise AlertError("niekompletne ustawienia — skonfiguruj kanał od nowa") from None
        time.sleep(delay)
