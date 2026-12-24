"""Lista zakupów na telefon: adres w sieci domowej i kod QR do zeskanowania aparatem."""
import io
import socket
from typing import Optional

LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
THIS_COMPUTER = LOCAL_HOSTS | {"0.0.0.0", "::"}   # adresy w pasku przeglądarki, które działają tylko tutaj


def lan_ip() -> Optional[str]:
    """Adres tego komputera w sieci lokalnej (UDP connect niczego nie wysyła, tylko wybiera interfejs)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            ip = s.getsockname()[0]
        return None if ip.startswith("127.") else ip
    except OSError:
        return None


def phone_base_url(request_host: str, request_port: Optional[int], bound_host: Optional[str]) -> Optional[str]:
    """Adres, pod którym telefon zobaczy serwer, albo None, gdy serwer słucha tylko na tym komputerze.

    Strona otwarta przez localhost → adres IP w sieci domowej; otwarta już przez IP/domenę → ten sam adres.
    bound_host: na czym serwer nasłuchuje (GAZETKI_BIND). Z połączenia tego nie widać: strona otwarta przez
    localhost zawsze łączy się z 127.0.0.1. Gdy nie wiadomo (sam uvicorn), sprawdzamy, czy serwer odpowiada w sieci.
    """
    if request_host not in THIS_COMPUTER:
        return None  # wołający użyje adresu z żądania
    if bound_host in LOCAL_HOSTS:
        return None
    port = request_port or 80
    if bound_host and bound_host not in THIS_COMPUTER:
        return f"http://{bound_host}:{port}"   # serwer słucha na jednym, konkretnym adresie
    ip = lan_ip()
    if not ip or (not bound_host and not _listens(ip, port)):
        return None
    return f"http://{ip}:{port}"


def _listens(ip: str, port: int) -> bool:
    try:
        with socket.create_connection((ip, port), timeout=0.5):
            return True
    except OSError:
        return False


def qr_svg(text: str) -> str:
    import segno
    buf = io.BytesIO()
    segno.make(text, error="m").save(buf, kind="svg", scale=5, border=2, xmldecl=False, svgns=True)
    return buf.getvalue().decode()
