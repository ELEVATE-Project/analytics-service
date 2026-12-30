"""Whether a URL host is this machine itself. Standalone, used by the settings validator and the TaaS client."""
import ipaddress
from typing import Optional


def is_loopback_host(hostname: Optional[str]) -> bool:
    """True for `localhost` (and its subdomains) and for a loopback IP address (127.0.0.0/8, ::1); False for any other host
    name or address, and for None."""
    if hostname is None:
        return False
    name = hostname.strip().strip("[]").rstrip(".").lower()
    if name == "localhost" or name.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False
