"""Refuse server-side requests to the platform's own network (SSRF).

The backend, Redis, PostgreSQL, the desktop tunnels and the cloud metadata
service (``100.100.100.200`` on Alibaba Cloud, inside the 100.64.0.0/10 shared
range) are reachable from the backend host. A URL chosen by a model, a web
page or a user must not be able to reach them. Only globally routable unicast
addresses pass; an IPv4-mapped or NAT64 IPv6 address is judged by its IPv4 address.

``PublicTransport`` sends such a request (web_fetch, cron webhooks): it
resolves the name once, checks the answer and connects only to it.
"""
from __future__ import annotations

import asyncio
import ipaddress
import socket
import time
import urllib.request
from urllib.parse import urlsplit

import httpcore
import httpx


class PrivateAddressError(ValueError):
    """The target is not a public internet address."""


_NOT_PUBLIC = "The URL points to a private, local or reserved network address"


#: NAT64 prefixes (RFC 6052, RFC 8215). A NAT64 gateway, such as a cloud VPC's,
#: forwards 64:ff9b::a.b.c.d to the IPv4 address a.b.c.d inside its network.
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_LOCAL_NAT64 = ipaddress.ip_network("64:ff9b:1::/48")


def is_public_address(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if ip.version == 6:
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif ip in _NAT64:
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        elif ip in _LOCAL_NAT64:
            return False  # Its IPv4 address may sit anywhere in it, by local choice.
    return ip.is_global and not ip.is_multicast


async def _resolve(host: str, port: int) -> list[str]:
    """Every address the host name resolves to now (tests replace this)."""
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [info[4][0] for info in infos]


def _is_address(host: str) -> bool:
    try:
        ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return False
    return True


def url_target(url: str) -> tuple[str, int]:
    """The host and port a request to ``url`` connects to; PrivateAddressError if no lookup can make it public.

    It refuses a scheme other than http(s), a missing host, a local name and a
    literal address that is not public. The URL is parsed, and an
    international name encoded (IDNA 2008), as httpx does when it connects:
    Python's own codec (IDNA 2003) maps some names to another domain
    (``straße.de`` to ``strasse.de``). ``httpx.InvalidURL`` if httpx cannot parse it.
    """
    parsed = httpx.URL(url)
    if parsed.scheme not in ("http", "https"):
        raise PrivateAddressError("Only http and https URLs are allowed")
    host = parsed.raw_host.decode("ascii")
    if not host:
        raise PrivateAddressError("The URL has no host")
    name = host.rstrip(".")
    if name == "localhost" or name.endswith(".localhost"):
        raise PrivateAddressError("The URL points to the local machine")
    if _is_address(host) and not is_public_address(host):
        raise PrivateAddressError(_NOT_PUBLIC)
    return host, parsed.port or (443 if parsed.scheme == "https" else 80)


async def require_public_url(url: str) -> list[str]:
    """The public addresses of ``url``'s host; PrivateAddressError unless it is http(s) and all are public.

    A name that does not resolve raises ``socket.gaierror``: the request could not succeed anyway.
    Connect to the returned addresses only: resolving the name again may answer
    a private address (DNS rebinding).
    """
    host, port = url_target(url)
    addresses = [host] if _is_address(host) else await _resolve(host, port)
    if not addresses or not all(is_public_address(address) for address in addresses):
        raise PrivateAddressError(_NOT_PUBLIC)
    return list(dict.fromkeys(addresses))


def _env_proxy(url: str) -> str | None:
    """The environment proxy (HTTP(S)_PROXY, ALL_PROXY less NO_PROXY) that carries a request to ``url``."""
    parts = urlsplit(url)
    proxies = urllib.request.getproxies_environment()
    proxy = proxies.get(parts.scheme) or proxies.get("all")
    if not proxy or urllib.request.proxy_bypass_environment(parts.hostname or ""):
        return None
    return proxy


class _VettedNetwork(httpcore.AsyncNetworkBackend):
    """Connects a host only to the addresses ``PublicTransport.vet`` checked for it.

    httpx would resolve the name again when it connects, and a DNS server can
    answer the check with a public address and the connection with a private
    one (DNS rebinding). The request keeps its URL, so the Host header, TLS SNI
    and certificate verification still use the name.
    """

    def __init__(self):
        self._backend = httpcore.AnyIOBackend()
        self.vetted: dict[str, list[str]] = {}

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        addresses = self.vetted.get(host)
        if not addresses:
            raise PrivateAddressError("The address of this host was not checked")
        # The connect timeout covers the host, not each of its addresses: a
        # name with many addresses that never answer would take it many times.
        deadline = None if timeout is None else time.monotonic() + timeout
        error = None
        for address in addresses:
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                break
            try:
                return await self._backend.connect_tcp(address, port, timeout=remaining,
                                                       local_address=local_address, socket_options=socket_options)
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                error = exc
        raise error or httpcore.ConnectTimeout("Timed out connecting to the host")

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise PrivateAddressError("Only internet addresses are connected to")

    async def sleep(self, seconds):
        await self._backend.sleep(seconds)


class PublicTransport(httpx.AsyncBaseTransport):
    """Sends a request to the vetted addresses of its host, or through the environment proxy."""

    def __init__(self):
        self._network = _VettedNetwork()
        ssl_context = httpx.create_ssl_context()
        self._direct = httpx.AsyncHTTPTransport(verify=ssl_context)
        # httpx takes no network backend; the httpcore pool it wraps does.
        self._direct._pool = httpcore.AsyncConnectionPool(ssl_context=ssl_context, network_backend=self._network)
        self._proxied: dict[str, httpx.AsyncHTTPTransport] = {}

    async def vet(self, url: str) -> None:
        """Check ``url`` before it is requested; a direct request connects only to the addresses checked here.

        Through a proxy the proxy resolves the name again, so a rebinding
        answer between the two lookups reaches whatever the proxy can reach. A
        deployment that sets a proxy relies on it to refuse private destinations.
        """
        addresses = await require_public_url(url)
        self._network.vetted[httpx.URL(url).raw_host.decode("ascii")] = addresses

    async def handle_async_request(self, request):
        proxy = _env_proxy(str(request.url))
        if proxy is None:
            return await self._direct.handle_async_request(request)
        if proxy not in self._proxied:
            self._proxied[proxy] = httpx.AsyncHTTPTransport(proxy=proxy)
        return await self._proxied[proxy].handle_async_request(request)

    async def aclose(self):
        for transport in (self._direct, *self._proxied.values()):
            await transport.aclose()
