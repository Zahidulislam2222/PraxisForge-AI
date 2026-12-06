"""Phase 5 egress: the executor reaches only allowlisted destinations, at a pinned address.

A destination is resolved once per request; the request then goes to that exact address (the
Host header and TLS server name keep the original name), so a second DNS answer cannot redirect
it (no rebinding). Redirects are never followed. Loopback, link-local (including cloud metadata),
multicast, reserved and unspecified addresses are always refused; private and unique-local
addresses are allowed only for hosts named as the private actions network.
"""

from __future__ import annotations

import ipaddress
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx

Resolver = Callable[[str, int], list[str]]
# Cloud instance metadata endpoints, refused even if a resolver claims otherwise.
METADATA = {ipaddress.ip_address("169.254.169.254"), ipaddress.ip_address("fd00:ec2::254"), ipaddress.ip_address("100.100.100.200")}
# 0.0.0.0/8, written as (address, prefix).
THIS_NETWORK = ipaddress.IPv4Network((0, 8))


class EgressRefused(ValueError):
    """The destination is not one the executor may reach."""


@dataclass(frozen=True)
class Destination:
    url: str  # the request URL with the pinned address in place of the host name
    host: str  # the original host name, sent as Host and as the TLS server name
    address: str


def system_resolver(host: str, port: int) -> list[str]:
    return sorted({str(info[4][0]) for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)})


def allowed_address(address: str, private_ok: bool) -> bool:
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address):
        # IPv6 forms that carry an IPv4 address (mapped, 6to4, Teredo) are judged by that address.
        embedded = ip.ipv4_mapped or ip.sixtofour or (ip.teredo[1] if ip.teredo else None)
        if embedded is not None and not allowed_address(str(embedded), private_ok):
            return False
        if ip.ipv4_mapped:
            ip = ip.ipv4_mapped
    if ip in METADATA or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip.is_reserved:
        return False
    # 0.0.0.0/8 ("this network") reaches the local host on common systems.
    if isinstance(ip, ipaddress.IPv4Address) and ip in THIS_NETWORK:
        return False
    if ip.is_global:
        return True
    # Not global: RFC 1918, unique-local fc00::/7, shared 100.64/10 and similar private ranges.
    return private_ok and (ip.is_private or (isinstance(ip, ipaddress.IPv4Address) and ip in ipaddress.ip_network("100.64.0.0/10")))


def destination(base_url: str, path: str, allowlist: dict[str, str], private_hosts: list[str], resolve: Resolver = system_resolver) -> Destination:
    """Validate base_url against the allowlist and return the pinned request target for path."""
    if base_url not in allowlist.values():
        raise EgressRefused("Destination is not allowlisted")
    parts = urlsplit(base_url)
    host = parts.hostname or ""
    if parts.scheme not in {"http", "https"} or not host or parts.username or parts.password:
        raise EgressRefused("Destination must be a plain http(s) URL")
    # An empty path is the base URL itself (an endpoint such as a token URL).
    if (path and not path.startswith("/")) or "//" in path or ".." in path or "@" in path or "?" in path or "#" in path:
        raise EgressRefused("Destination path is not allowed")
    port = parts.port or (443 if parts.scheme == "https" else 80)
    private_ok = host in private_hosts
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    try:
        addresses = [str(literal)] if literal else resolve(host, port)
    except OSError as problem:
        raise EgressRefused("Destination did not resolve") from problem
    if not addresses:
        raise EgressRefused("Destination did not resolve")
    # Every answer must be allowed: a mixed answer is a rebinding attempt, refused outright.
    if not all(allowed_address(address, private_ok) for address in addresses):
        raise EgressRefused("Destination resolves to a refused address")
    address = addresses[0]
    netloc = ("[" + address + "]" if ":" in address else address) + ":" + str(port)
    return Destination(url=parts.scheme + "://" + netloc + parts.path.rstrip("/") + path, host=host, address=address)

def call(
    client: httpx.Client,
    method: str,
    base_url: str,
    path: str,
    *,
    allowlist: dict[str, str],
    private_hosts: list[str],
    resolve: Resolver,
    limit_seconds: float,
    max_bytes: int,
    headers: dict[str, str] | None = None,
    **kwargs: Any,
) -> tuple[int, bytes]:
    """(status, body) from an allowlisted destination at its pinned address, within one total deadline.

    Raises EgressRefused before any connection, or httpx.HTTPError when there is no usable answer.
    Each phase (connect, write, each read, pool) gets a quarter of the limit and the deadline is
    checked after every chunk, so the whole call ends within 1.25 x the limit; a provider that drips
    bytes cannot hold it open. Compressed answers are refused: they could expand past max_bytes
    before being counted. Redirects are never followed.
    """
    target = destination(base_url, path, allowlist, private_hosts, resolve)
    sent = {"host": target.host, **(headers or {}), "accept-encoding": "identity"}
    extensions = {"sni_hostname": target.host} if target.url.startswith("https://") else {}
    deadline = time.monotonic() + limit_seconds
    with client.stream(
        method,
        target.url,
        headers=sent,
        timeout=httpx.Timeout(limit_seconds / 4),
        follow_redirects=False,
        extensions=extensions,
        **kwargs,
    ) as response:
        if response.headers.get("content-encoding", "identity").strip().lower() not in {"", "identity"}:
            raise httpx.RemoteProtocolError("The provider answered with a compressed body")
        body = bytearray()
        for chunk in response.iter_bytes():
            body.extend(chunk)
            if len(body) > max_bytes:
                raise httpx.RemoteProtocolError("The provider answer is too large")
            if time.monotonic() > deadline:
                raise httpx.ReadTimeout("The provider did not answer within the deadline")
        if time.monotonic() > deadline:
            raise httpx.ReadTimeout("The provider did not answer within the deadline")
        return response.status_code, bytes(body)
