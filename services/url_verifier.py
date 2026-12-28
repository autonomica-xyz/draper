"""SSRF-safe outbound URL verifier for draft copy.

HEAD/GET each HTTP(S) URL found in a draft and require a 2xx/3xx status.
Private, loopback, link-local, and metadata addresses are refused before
any request. Redirects are followed manually so every hop is re-validated.
The HTTP client is injectable so tests stay deterministic.
"""

from __future__ import annotations

import ipaddress
import socket
from dataclasses import dataclass
from typing import Any, Callable, Iterable, List, Optional
from urllib.parse import urljoin, urlparse

DEFAULT_TIMEOUT_SECONDS = 3.0
MAX_REDIRECTS = 5
ALLOWED_SCHEMES = frozenset({"http", "https"})
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})

UrlClient = Callable[[str, float], Any]


@dataclass
class HttpHop:
    status_code: int
    location: Optional[str] = None


@dataclass
class UrlCheckResult:
    url: str
    ok: bool
    status_code: Optional[int] = None
    reason: str = ""

    def to_dict(self) -> dict:
        return {
            "url": self.url,
            "ok": self.ok,
            "status_code": self.status_code,
            "reason": self.reason,
        }


def _is_blocked_ip(ip: ipaddress._BaseAddress) -> bool:
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or (ip.version == 4 and ip in ipaddress.ip_network("169.254.169.254/32"))
    )


def hostname_is_ssrf_safe(hostname: str) -> tuple[bool, str]:
    """Return (ok, reason). Resolves DNS and rejects non-public addresses."""
    host = (hostname or "").strip().rstrip(".").lower()
    if not host:
        return False, "missing_host"
    if host in {"localhost", "localhost.localdomain"} or host.endswith(".localhost"):
        return False, "loopback_host"
    try:
        parsed_ip = ipaddress.ip_address(host)
    except ValueError:
        parsed_ip = None
    if parsed_ip is not None:
        if _is_blocked_ip(parsed_ip):
            return False, "blocked_ip"
        return True, ""
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return False, "dns_resolution_failed"
    if not infos:
        return False, "dns_resolution_failed"
    for info in infos:
        addr = info[4][0]
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            return False, "unparseable_resolved_ip"
        if _is_blocked_ip(ip):
            return False, "resolved_to_blocked_ip"
    return True, ""


def validate_http_url(url: str, resolver: Callable[[str], tuple[bool, str]]) -> tuple[bool, str]:
    parsed = urlparse((url or "").strip())
    if parsed.scheme.lower() not in ALLOWED_SCHEMES:
        return False, "unsupported_scheme"
    if parsed.username or parsed.password:
        return False, "userinfo_not_allowed"
    return resolver(parsed.hostname or "")


def default_http_status(url: str, timeout: float) -> HttpHop:
    """HEAD, falling back to GET. Redirects are never followed automatically."""
    import httpx

    with httpx.Client(follow_redirects=False, timeout=timeout) as client:
        try:
            response = client.head(url)
            if response.status_code in {405, 501}:
                response = client.get(url)
        except httpx.HTTPError:
            response = client.get(url)
        location = response.headers.get("location")
        return HttpHop(status_code=int(response.status_code), location=location)


def _normalize_hop(result: Any) -> HttpHop:
    if isinstance(result, HttpHop):
        return result
    if isinstance(result, dict):
        status = result.get("status_code", result.get("status", 0))
        return HttpHop(int(status or 0), result.get("location"))
    if isinstance(result, tuple) and result:
        location = result[1] if len(result) > 1 else None
        return HttpHop(int(result[0]), location)
    return HttpHop(int(result), None)


class UrlVerifier:
    """Verify outbound URLs with an injectable HTTP status client."""

    def __init__(
        self,
        client: Optional[UrlClient] = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        resolver: Optional[Callable[[str], tuple[bool, str]]] = None,
        max_redirects: int = MAX_REDIRECTS,
    ):
        self.client = client or default_http_status
        self.timeout = timeout
        self.resolver = resolver or hostname_is_ssrf_safe
        self.max_redirects = max_redirects

    def check_url(self, url: str) -> UrlCheckResult:
        current = (url or "").strip()
        hops = 0
        last_status: Optional[int] = None
        while True:
            safe, reason = validate_http_url(current, self.resolver)
            if not safe:
                return UrlCheckResult(url, False, last_status, reason or "ssrf_blocked")
            try:
                hop = _normalize_hop(self.client(current, self.timeout))
            except Exception as exc:
                return UrlCheckResult(
                    url, False, reason=f"request_failed:{exc.__class__.__name__}"
                )
            last_status = hop.status_code
            if hop.status_code in REDIRECT_STATUSES and hop.location:
                hops += 1
                if hops > self.max_redirects:
                    return UrlCheckResult(url, False, last_status, "too_many_redirects")
                current = urljoin(current, hop.location)
                continue
            if 200 <= hop.status_code < 400:
                return UrlCheckResult(url, True, status_code=hop.status_code)
            return UrlCheckResult(
                url, False, status_code=hop.status_code, reason=f"http_{hop.status_code}"
            )

    def check_urls(self, urls: Iterable[str]) -> List[UrlCheckResult]:
        seen = set()
        results: List[UrlCheckResult] = []
        for url in urls:
            key = (url or "").strip()
            if not key or key in seen:
                continue
            seen.add(key)
            results.append(self.check_url(key))
        return results


def extract_http_urls(text: str) -> List[str]:
    import re

    found = re.findall(r"https?://[^\s<>\"')\]]+", text or "", flags=re.IGNORECASE)
    cleaned: List[str] = []
    for item in found:
        cleaned.append(item.rstrip(".,;:!?)]}"))
    return cleaned
