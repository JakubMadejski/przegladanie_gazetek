"""Testy nigdy nie czytają prawdziwych ustawień alertów — inaczej test synchronizacji mógłby coś wysłać na telefon."""
import atexit
import os
import tempfile

_config = tempfile.TemporaryDirectory(prefix="gazetko-testy-")
atexit.register(_config.cleanup)
os.environ["GAZETKO_CONFIG_DIR"] = _config.name
for _name in ("GAZETKO_SMTP_PASSWORD", "GAZETKO_NTFY_TOKEN"):
    os.environ.pop(_name, None)
