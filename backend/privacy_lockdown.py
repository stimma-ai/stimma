"""Hard privacy lockdown for Stimma-owned network surfaces.

``STIMMA_PRIVACY_LOCKDOWN=1`` is stronger than the telemetry consent toggle:
the app must not contact Stimma services, send Stimma identifiers, sign in to
Stimma Cloud, or buffer volunteerable data for later submission.
"""

from __future__ import annotations

import ipaddress
import os
from urllib.parse import urlparse

PRIMARY_ENV = "STIMMA_PRIVACY_LOCKDOWN"

_TRUTHY = {"1", "true", "yes", "on"}


class PrivacyLockdownError(RuntimeError):
    """Raised when code attempts to use a Stimma service in lockdown."""


def _env_truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in _TRUTHY


def is_privacy_lockdown_enabled() -> bool:
    """True when the local-only privacy mode is active."""
    return _env_truthy(PRIMARY_ENV)


def active_env_name() -> str | None:
    """Return the env var currently enabling lockdown, if any."""
    if _env_truthy(PRIMARY_ENV):
        return PRIMARY_ENV
    return None


def disabled_message(feature: str = "Stimma services") -> str:
    return f"{feature} unavailable while Privacy Lockdown is enabled."


def raise_if_enabled(feature: str = "Stimma services") -> None:
    if is_privacy_lockdown_enabled():
        raise PrivacyLockdownError(disabled_message(feature))


def is_stimma_service_url(url: str | None) -> bool:
    """Return True for Stimma-owned service hosts."""
    if not url:
        return False
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return False
    return host == "stimma.ai" or host.endswith(".stimma.ai")


_TAILNET = ipaddress.ip_network("100.64.0.0/10")


def is_local_endpoint_url(url: str | None) -> bool:
    """Whether a model endpoint is on this machine or the person's own network, by its host.

    Local: loopback, private and link-local addresses, bare names such as
    ``http://gpu-box:8000``, ``.local``/``.lan``/``.internal``/``.home.arpa`` names, and
    Tailscale (100.64.0.0/10, ``*.ts.net``). Anything else, a URL without a
    host included, is hosted.
    """
    if not url:
        return False
    try:
        host = (urlparse(str(url).strip()).hostname or "").lower().rstrip(".")
    except Exception:
        return False
    if not host:
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:   # an address (IPv6 ones have no dot): its own verdict, never a name's
        if getattr(ip, "ipv4_mapped", None):
            ip = ip.ipv4_mapped
        return ip.is_loopback or ip.is_private or ip.is_link_local or (ip.version == 4 and ip in _TAILNET)
    if host == "localhost" or "." not in host:
        return True  # a bare name resolves only on this machine or the local network
    if host.endswith((".localhost", ".local", ".lan", ".internal", ".home.arpa")):
        return True
    return host == "ts.net" or host.endswith(".ts.net")


def raise_for_stimma_url_if_enabled(url: str | None, feature: str = "Stimma services") -> None:
    if is_privacy_lockdown_enabled() and is_stimma_service_url(url):
        raise PrivacyLockdownError(disabled_message(feature))
