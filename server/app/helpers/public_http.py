"""HTTP sessions for fetching URLs that users supply.

Every connection, including each redirect hop, resolves its host once,
refuses it unless all its addresses are public, and connects to those
vetted addresses. Nothing resolves the name again between check and
connect, so a host cannot answer with a public address for the check and
a private one for the connection.
"""

import ipaddress
import socket

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.util.connection import allowed_gai_family, create_connection

MAX_REDIRECTS = 10


class NonPublicAddressError(OSError):
    """The host resolves to an address on a private or special-purpose network."""


def is_public_address(address: str) -> bool:
    """Whether an IP address is reachable on the public internet.

    Loopback, private, link-local, carrier-grade NAT, multicast, reserved
    and unspecified addresses are not, whether IPv4 or IPv6. `is_global`
    judges an IPv4-mapped IPv6 address by the IPv4 address it carries.
    """
    ip = ipaddress.ip_address(address)
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


def _public_addresses(host: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(
        host.strip("[]"), port, allowed_gai_family(), socket.SOCK_STREAM
    )
    addresses = list(dict.fromkeys(str(info[4][0]) for info in infos))
    for address in addresses:
        if not is_public_address(address):
            raise NonPublicAddressError(f"{host} resolves to non-public {address}")
    return addresses


def _connect_public(conn: HTTPConnection) -> socket.socket:
    error: OSError | None = None
    for address in _public_addresses(conn._dns_host, conn.port):
        try:
            return create_connection(
                (address, conn.port),
                conn.timeout,
                source_address=conn.source_address,
                socket_options=conn.socket_options,
            )
        except OSError as e:
            error = e
    raise error or OSError(f"No address found for {conn.host}")


class _PublicHTTPConnection(HTTPConnection):
    def _new_conn(self) -> socket.socket:
        return _connect_public(self)


class _PublicHTTPSConnection(HTTPSConnection):
    def _new_conn(self) -> socket.socket:
        return _connect_public(self)


class _PublicHTTPConnectionPool(HTTPConnectionPool):
    ConnectionCls = _PublicHTTPConnection


class _PublicHTTPSConnectionPool(HTTPSConnectionPool):
    ConnectionCls = _PublicHTTPSConnection


class _PublicAdapter(HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs) -> None:  # type: ignore[no-untyped-def]
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {
            "http": _PublicHTTPConnectionPool,
            "https": _PublicHTTPSConnectionPool,
        }


def public_session() -> requests.Session:
    """A session that reaches only public HTTP(S) addresses.

    Environment proxies are ignored, since a proxy would resolve the
    host itself. Any other scheme fails with `requests.InvalidSchema`.
    """
    session = requests.Session()
    session.trust_env = False
    session.max_redirects = MAX_REDIRECTS
    adapter = _PublicAdapter()
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session
