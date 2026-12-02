"""Outbound URL safety checks (SSRF guard).

Every URL the scraper requests -- product pages, redirects, images, robots.txt,
sitemaps and Playwright sub-requests -- is checked here. By default only
``http``/``https`` URLs whose host resolves exclusively to public (global)
IP addresses are allowed, so a hostile URL list or redirect cannot make the
scraper reach ``localhost``, LAN devices, or cloud metadata endpoints such as
``169.254.169.254``.

Pass ``allow_private=True`` (CLI: ``--allow-private-hosts``) to scrape
intranet/test servers deliberately.
"""

from __future__ import annotations

import ipaddress
import socket
from typing import Any
from urllib.parse import urlparse

import requests

ALLOWED_SCHEMES = ("http", "https")


class UnsafeURLError(ValueError):
    """Raised when a URL targets a disallowed scheme or non-public address."""


def _resolve_ips(host: str, port: int) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    try:
        return [ipaddress.ip_address(host.strip("[]").split("%", 1)[0])]
    except ValueError:
        pass
    infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    ips = []
    for info in infos:
        addr = str(info[4][0]).split("%", 1)[0]
        ips.append(ipaddress.ip_address(addr))
    return ips


def check_url_safe(url: str, allow_private: bool = False) -> None:
    """Raise UnsafeURLError unless ``url`` is http(s) and resolves to public IPs only.

    DNS failures are *not* raised here; the subsequent request fails with a
    normal connection error, which is reported the usual way.
    """
    parsed = urlparse(url)
    if parsed.scheme.lower() not in ALLOWED_SCHEMES:
        raise UnsafeURLError(f"Unsupported URL scheme {parsed.scheme!r} (only http/https)")
    host = parsed.hostname
    if not host:
        raise UnsafeURLError("URL has no host")
    if allow_private:
        return

    try:
        port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    except ValueError as exc:
        raise UnsafeURLError(f"Invalid port in URL: {exc}") from exc

    try:
        ips = _resolve_ips(host, port)
    except (socket.gaierror, UnicodeError, OSError):
        return

    for ip in ips:
        mapped = getattr(ip, "ipv4_mapped", None)
        effective = mapped or ip
        if not effective.is_global or effective.is_multicast:
            raise UnsafeURLError(
                f"Host {host!r} resolves to non-public address {ip} "
                "(use --allow-private-hosts to permit)"
            )


def is_url_safe(url: str, allow_private: bool = False) -> bool:
    try:
        check_url_safe(url, allow_private)
        return True
    except UnsafeURLError:
        return False


class GuardedSession(requests.Session):
    """requests.Session that validates every outgoing request, including redirects.

    ``requests`` follows redirects by calling ``Session.send`` again for each
    hop, so overriding ``send`` covers the whole redirect chain.
    """

    def __init__(self, allow_private: bool = False, max_redirects: int = 10) -> None:
        super().__init__()
        self.allow_private = allow_private
        self.max_redirects = max_redirects

    def send(self, request: requests.PreparedRequest, **kwargs: Any) -> requests.Response:
        check_url_safe(request.url or "", self.allow_private)
        return super().send(request, **kwargs)
