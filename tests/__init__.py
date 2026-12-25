"""Testy nigdy nie dotykają prawdziwej bazy ani ustawień alertów — inaczej test synchronizacji mógłby coś skasować albo wysłać."""
import atexit
import os
import tempfile

_config = tempfile.TemporaryDirectory(prefix="gazetko-testy-")
atexit.register(_config.cleanup)
os.environ["GAZETKO_CONFIG_DIR"] = _config.name
os.environ["GAZETKI_DB"] = os.path.join(_config.name, "gazetki.db")
for _name in ("GAZETKO_SMTP_PASSWORD", "GAZETKO_NTFY_TOKEN", "GAZETKI_HASLO", "GAZETKI_HOSTS", "GAZETKI_ORIGINS", "GAZETKI_ADRES"):
    os.environ.pop(_name, None)
os.environ["GAZETKI_LIMITY"] = "0"   # setki żądań na minutę z jednego adresu; same limity sprawdza test_limits

# Link na telefon sprawdza, czy strona odpowiada w sieci domowej — w testach nie zaczepiamy prawdziwego serwera
from api import phone  # noqa: E402
phone.lan_ip = lambda: None
