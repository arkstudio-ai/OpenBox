"""Refuse server-side requests to the platform's own network (SSRF).

The backend, Redis, PostgreSQL, the desktop tunnels and the cloud metadata
service (``100.100.100.200`` on Alibaba Cloud, inside the 100.64.0.0/10 shared
range) are reachable from the backend host. A URL chosen by a model, a web
page or a user must not be able to reach them. Only globally routable unicast
addresses pass; an IPv4-mapped IPv6 address is judged by its IPv4 address.
"""
from __future__ import annotations

import asyncio
import ipaddress
import socket
from urllib.parse import urlsplit


class PrivateAddressError(ValueError):
    """The target is not a public internet address."""


def is_public_address(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


async def _resolve(host: str, port: int) -> list[str]:
    """Every address the host name resolves to now (tests replace this)."""
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [info[4][0] for info in infos]


async def require_public_url(url: str) -> list[str]:
    """The public addresses of ``url``'s host; PrivateAddressError unless it is http(s) and all are public.

    A name that does not resolve raises ``socket.gaierror``: the request could not succeed anyway.
    Connect to the returned addresses only: resolving the name again may answer
    a private address (DNS rebinding).
    """
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise PrivateAddressError("Only http and https URLs can be fetched")
    host = parts.hostname
    if not host:
        raise PrivateAddressError("The URL has no host")
    if host == "localhost" or host.endswith(".localhost"):
        raise PrivateAddressError("The URL points to the local machine")
    try:
        ipaddress.ip_address(host.split("%", 1)[0])
        addresses = [host]
    except ValueError:
        addresses = await _resolve(host, parts.port or (443 if parts.scheme == "https" else 80))
    if not addresses or not all(is_public_address(address) for address in addresses):
        raise PrivateAddressError("The URL points to a private, local or reserved network address")
    return list(dict.fromkeys(addresses))
