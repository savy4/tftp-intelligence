"""Safe outbound HTTP fetching.

Guards against SSRF and oversized responses:
- http/https only, no credentials in URLs
- every hostname must resolve only to public IP addresses
- redirects are followed manually (max 5) and each hop is re-checked
- response bodies are capped (default 2 MB) and requests time out (default 15 s)

Known limitation: the hostname is resolved for the check and again by the HTTP
client, so a DNS-rebinding attacker could in theory switch addresses in between.
Acceptable for fetching public news sources; revisit if we ever fetch
arbitrary user-supplied URLs at scale.
"""

from __future__ import annotations

import ipaddress
import socket
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

import httpx

from tftp import __version__

MAX_BYTES = 2 * 1024 * 1024
TIMEOUT_SEC = 15.0
MAX_REDIRECTS = 5
USER_AGENT = f"tftp-intelligence/{__version__}"

Resolver = Callable[[str], list[str]]


class UnsafeURLError(ValueError):
    pass


class ResponseTooLargeError(RuntimeError):
    pass


def system_resolver(host: str) -> list[str]:
    infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    return sorted({info[4][0] for info in infos})


def is_public_ip(addr: str) -> bool:
    ip = ipaddress.ip_address(addr.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


def check_url(url: str, resolver: Resolver = system_resolver) -> None:
    """Raise UnsafeURLError unless `url` is safe to fetch."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise UnsafeURLError(f"scheme not allowed: {parts.scheme!r}")
    if parts.username or parts.password:
        raise UnsafeURLError("credentials in URL not allowed")
    host = parts.hostname
    if not host:
        raise UnsafeURLError("missing host")
    try:
        addrs = [host] if _is_ip_literal(host) else resolver(host)
    except OSError as exc:
        raise UnsafeURLError(f"cannot resolve {host}: {exc}") from exc
    if not addrs:
        raise UnsafeURLError(f"no addresses for {host}")
    bad = [a for a in addrs if not is_public_ip(a)]
    if bad:
        raise UnsafeURLError(f"{host} resolves to non-public address {bad[0]}")


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


@dataclass
class FetchResult:
    url: str  # final URL after redirects
    status_code: int
    headers: httpx.Headers
    content: bytes

    @property
    def text(self) -> str:
        return self.content.decode(_charset(self.headers), errors="replace")


def _charset(headers: httpx.Headers) -> str:
    ctype = headers.get("content-type", "")
    for part in ctype.split(";")[1:]:
        key, _, value = part.strip().partition("=")
        if key.lower() == "charset" and value:
            return value.strip('"')
    return "utf-8"


def safe_request(
    method: str,
    url: str,
    *,
    client: httpx.Client | None = None,
    resolver: Resolver = system_resolver,
    max_bytes: int = MAX_BYTES,
    max_redirects: int = MAX_REDIRECTS,
    headers: dict[str, str] | None = None,
    json: object | None = None,
    timeout: float = TIMEOUT_SEC,
) -> FetchResult:
    """Fetch `url` with SSRF checks on every hop, a size cap and a timeout.

    `timeout` defaults to 15 s. Only a source known to be slow (SAM.gov) passes more.

    Redirects of a non-GET request are followed with GET and no body (as browsers do
    for 301/302/303).
    """
    own_client = client is None
    client = client or httpx.Client(timeout=timeout, follow_redirects=False)
    req_headers = {"User-Agent": USER_AGENT, **(headers or {})}
    try:
        current = url
        for _ in range(max_redirects + 1):
            check_url(current, resolver)
            with client.stream(
                method, current, headers=req_headers, json=json, timeout=timeout
            ) as resp:
                if resp.is_redirect and "location" in resp.headers:
                    current = urljoin(current, resp.headers["location"])
                    if resp.status_code in (301, 302, 303):
                        method, json = "GET", None
                    continue
                declared = resp.headers.get("content-length")
                if declared and declared.isdigit() and int(declared) > max_bytes:
                    raise ResponseTooLargeError(f"{declared} bytes > {max_bytes}")
                body = bytearray()
                for chunk in resp.iter_bytes():
                    body.extend(chunk)
                    if len(body) > max_bytes:
                        raise ResponseTooLargeError(f"body exceeds {max_bytes} bytes")
                return FetchResult(current, resp.status_code, resp.headers, bytes(body))
        raise UnsafeURLError(f"more than {max_redirects} redirects")
    finally:
        if own_client:
            client.close()


def safe_get(url: str, **kwargs) -> FetchResult:
    return safe_request("GET", url, **kwargs)
