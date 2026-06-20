"""
SSRF egress guard for outbound URL fetches (knowledge-base crawler,
scraper, sitemap/JS discovery).

WHY THIS EXISTS
---------------
The crawler fetches user-supplied URLs and stores the response body in the
knowledge base, which is then surfaced verbatim through the public chat
widget. Without an egress allowlist a user could point a crawl at an
internal address — cloud metadata (169.254.169.254), localhost services,
or RFC-1918 hosts — and exfiltrate the response through their own chatbot.
This module is the single chokepoint that blocks that.

TWO LAYERS (use both)
---------------------
1. assert_public_url() / assert_public_url_async()
   Resolve the host and reject any URL that maps to a non-public IP, or
   that uses a non-HTTP(S) scheme. Call at the door (serializer validation)
   and immediately before any Playwright navigation (Playwright doesn't go
   through httpx, so the transport guard below can't see it).

2. SafeAsyncTransport / safe_async_client()
   A drop-in httpx.AsyncClient whose transport runs the same check on EVERY
   request — including each redirect hop — so a public URL that 302-redirects
   to an internal one is still blocked, and so are links/sitemap entries
   discovered mid-crawl.

KNOWN LIMITATION (documented follow-up)
---------------------------------------
Validation resolves the host and httpx resolves it again at connect time,
leaving a narrow DNS-rebinding window. Pinning the connection to the
validated IP is a future hardening step; the direct and redirect-based
exploits are closed today.
"""
from __future__ import annotations

import asyncio
import ipaddress
import socket
from urllib.parse import urlsplit

import httpx

ALLOWED_SCHEMES = {"http", "https"}

# Explicit denylist so coverage does NOT depend on Python-version-specific
# is_private/is_global semantics (e.g. CGNAT 100.64.0.0/10 only became
# is_private in CPython 3.12.4). These cover cloud metadata + special ranges
# that map to internal infrastructure.
_EXTRA_BLOCKED_NETS = (
    ipaddress.ip_network("100.64.0.0/10"),    # CGNAT — Alibaba metadata 100.100.100.100
    ipaddress.ip_network("169.254.0.0/16"),   # IPv4 link-local incl. 169.254.169.254 (AWS/GCP/Azure)
    ipaddress.ip_network("192.0.0.0/24"),     # IETF protocol assignments
    ipaddress.ip_network("198.18.0.0/15"),    # benchmarking
    ipaddress.ip_network("fd00::/8"),         # IPv6 ULA
    ipaddress.ip_network("fe80::/10"),        # IPv6 link-local
)


class SSRFError(ValueError):
    """Raised when a URL is not allowed to be fetched (non-public target)."""


def _ip_is_blocked(ip_str: str) -> bool:
    """True if the IP is loopback / private / link-local / otherwise non-public."""
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return True  # un-parseable → fail closed

    # Unwrap IPv4-mapped IPv6 so ::ffff:127.0.0.1 can't sneak past the checks.
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped

    if (
        ip.is_private        # RFC-1918, ULA, etc.
        or ip.is_loopback    # 127.0.0.0/8, ::1
        or ip.is_link_local  # 169.254.0.0/16, fe80::/10
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified  # 0.0.0.0, ::
    ):
        return True

    return any(ip in net for net in _EXTRA_BLOCKED_NETS)


def _scheme_and_host(url: str) -> tuple[str, str]:
    parts = urlsplit(url)
    scheme = (parts.scheme or "").lower()
    if scheme not in ALLOWED_SCHEMES:
        raise SSRFError(f"blocked URL scheme: {scheme or '(none)'}")
    host = parts.hostname
    if not host:
        raise SSRFError("blocked URL: missing host")
    return scheme, host


def _check_addrs(host: str, addrs: list[str]) -> None:
    for addr in addrs:
        if _ip_is_blocked(addr):
            raise SSRFError(f"blocked non-public address for host {host!r}: {addr}")


def assert_public_url(url: str) -> None:
    """Sync guard. Raise SSRFError if `url` is not a public http(s) target."""
    _, host = _scheme_and_host(url)
    try:
        ipaddress.ip_address(host)
        addrs = [host]
    except ValueError:
        try:
            infos = socket.getaddrinfo(host, None)
        except socket.gaierror as exc:
            raise SSRFError(f"could not resolve host: {host}") from exc
        addrs = [info[4][0] for info in infos]
    _check_addrs(host, addrs)


async def assert_public_url_async(url: str) -> None:
    """Async guard — same as assert_public_url, resolves via the event loop."""
    _, host = _scheme_and_host(url)
    try:
        ipaddress.ip_address(host)
        addrs = [host]
    except ValueError:
        loop = asyncio.get_event_loop()
        try:
            infos = await loop.getaddrinfo(host, None)
        except socket.gaierror as exc:
            raise SSRFError(f"could not resolve host: {host}") from exc
        addrs = [info[4][0] for info in infos]
    _check_addrs(host, addrs)


class SafeAsyncTransport(httpx.AsyncHTTPTransport):
    """httpx transport that validates every request — including redirect hops."""

    async def handle_async_request(self, request):
        await assert_public_url_async(str(request.url))
        return await super().handle_async_request(request)


def safe_async_client(
    *,
    timeout=None,
    follow_redirects: bool = True,
    headers=None,
    limits=None,
    verify: bool = True,
    http2: bool = False,
    **extra,
) -> httpx.AsyncClient:
    """
    Drop-in replacement for httpx.AsyncClient that blocks SSRF targets on
    every request and redirect hop.

    NOTE: when a custom transport is supplied, httpx expects connection-level
    options (`limits`, `verify`, `http2`) on the TRANSPORT, not the client —
    so they're forwarded there.
    """
    transport = SafeAsyncTransport(
        verify=verify,
        http2=http2,
        limits=limits if limits is not None else httpx.Limits(),
        retries=0,
    )
    kwargs = {"transport": transport, "follow_redirects": follow_redirects}
    if timeout is not None:
        kwargs["timeout"] = timeout
    if headers is not None:
        kwargs["headers"] = headers
    kwargs.update(extra)
    return httpx.AsyncClient(**kwargs)
