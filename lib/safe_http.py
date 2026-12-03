"""
Fetch user-supplied URLs without letting them reach our own network (SSRF).

Every connection resolves the host itself, refuses if any address it resolves to is not
a public unicast address, and connects to the vetted IP. Because the check happens when
the socket is opened, it covers every redirect hop and can't be bypassed by DNS
rebinding between "check" and "connect". TLS still verifies the certificate against the
hostname.
"""

import ipaddress
import socket
import time
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

import urllib3
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.exceptions import HTTPError

USER_AGENT = "Mozilla/5.0 (compatible; MySecretSantaBot/1.0; link previews)"
ALLOWED_SCHEMES = ("http", "https")
ALLOWED_PORTS = (80, 443)
MAX_REDIRECTS = 3
TIMEOUT_SECONDS = 5.0
REDIRECT_STATUSES = (301, 302, 303, 307, 308)
CHUNK_SIZE = 16 * 1024

# NAT64 prefix: the last 32 bits are an IPv4 address that must be checked too
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


class FetchError(Exception):
    """The URL can't or mustn't be fetched. The message is safe to show to users."""


class BlockedAddress(FetchError):
    pass


def is_public_ip(ip):
    """True only for globally routable unicast addresses."""
    ip = ipaddress.ip_address(ip)
    if isinstance(ip, ipaddress.IPv6Address):
        # ::ffff:127.0.0.1, 2002:7f00:1::, 64:ff9b::7f00:1 etc. smuggle IPv4 addresses
        embedded = ip.ipv4_mapped or ip.sixtofour
        if embedded is None and ip in _NAT64:
            embedded = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if embedded is None and ip.teredo:
            embedded = ip.teredo[1]
        if embedded is not None and not is_public_ip(embedded):
            return False
    return ip.is_global and not ip.is_multicast


def resolve_public(host, port):
    """
    Resolve `host` and return its addresses, or raise if any of them isn't public.

    Refusing when *any* address is private (rather than picking a public one) keeps a
    hostname that mixes public and internal records from being useful to an attacker.
    """
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError) as error:
        raise FetchError("That address couldn't be found") from error
    addresses = []
    for family, _, _, _, sockaddr in infos:
        ip = sockaddr[0].split("%", 1)[0]
        if not is_public_ip(ip):
            raise BlockedAddress("That address isn't allowed")
        addresses.append((family, ip))
    if not addresses:
        raise FetchError("That address couldn't be found")
    return addresses


def _connect_public(host, port, timeout):
    last_error = None
    for family, ip in resolve_public(host, port):
        sock = socket.socket(family, socket.SOCK_STREAM)
        try:
            if timeout is not None:
                sock.settimeout(timeout)
            sock.connect((ip, port))
            return sock
        except OSError as error:
            sock.close()
            last_error = error
    raise FetchError("Couldn't connect to that site") from last_error


class _SafeHTTPConnection(HTTPConnection):
    def _new_conn(self):
        return _connect_public(self._dns_host, self.port, self.timeout)


class _SafeHTTPSConnection(HTTPSConnection):
    def _new_conn(self):
        return _connect_public(self._dns_host, self.port, self.timeout)


class _SafeHTTPConnectionPool(HTTPConnectionPool):
    ConnectionCls = _SafeHTTPConnection


class _SafeHTTPSConnectionPool(HTTPSConnectionPool):
    ConnectionCls = _SafeHTTPSConnection


def _pool_manager():
    manager = urllib3.PoolManager(num_pools=10, maxsize=4, retries=False)
    manager.pool_classes_by_scheme = {
        "http": _SafeHTTPConnectionPool,
        "https": _SafeHTTPSConnectionPool,
    }
    return manager


_manager = None


def get_manager():
    global _manager
    if _manager is None:
        _manager = _pool_manager()
    return _manager


@dataclass
class FetchResult:
    url: str  # the final URL after redirects
    status: int
    content_type: str  # lowercased, without parameters
    charset: str | None
    body: bytes
    truncated: bool


def check_url(url):
    """Raise FetchError unless `url` is an http(s) URL on an allowed port."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as error:
        raise FetchError("That doesn't look like a valid link") from error
    if parts.scheme not in ALLOWED_SCHEMES or not parts.hostname:
        raise FetchError("Only http and https links are supported")
    if parts.username or parts.password:
        raise FetchError("Links with a username or password aren't supported")
    if port is not None and port not in ALLOWED_PORTS:
        raise BlockedAddress("That address isn't allowed")


def _parse_content_type(value):
    if not value:
        return "", None
    main, *params = [part.strip() for part in value.split(";")]
    charset = None
    for param in params:
        key, _, val = param.partition("=")
        if key.strip().lower() == "charset":
            charset = val.strip().strip('"').strip("'") or None
    return main.lower(), charset


def fetch(
    url,
    *,
    accept,
    allowed_types,
    max_bytes,
    truncate=False,
    timeout=TIMEOUT_SECONDS,
    max_redirects=MAX_REDIRECTS,
):
    """
    GET `url`, following at most `max_redirects` redirects, all within `timeout`
    seconds in total. No cookies are sent or kept.

    Args:
        accept: the Accept header
        allowed_types: predicate on the lowercased media type, e.g. "text/html"
        max_bytes: largest (decoded) body to read
        truncate: past max_bytes, return the first max_bytes instead of failing

    Non-2xx responses are returned (with whatever body fits) rather than raised, so
    callers can tell a 403 from a network failure. Raises FetchError otherwise.
    """
    deadline = time.monotonic() + timeout
    manager = get_manager()
    current = url

    for _ in range(max_redirects + 1):
        check_url(current)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise FetchError("The site took too long to respond")
        try:
            response = manager.request(
                "GET",
                current,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": accept,
                    "Accept-Language": "en-US,en;q=0.8",
                },
                redirect=False,
                preload_content=False,
                decode_content=True,
                timeout=urllib3.Timeout(connect=min(remaining, 3.0), read=remaining),
            )
        except (HTTPError, OSError, ValueError) as error:
            # FetchError from _connect_public isn't one of these, so it propagates as is
            raise FetchError("Couldn't reach that site") from error

        try:
            if response.status in REDIRECT_STATUSES:
                location = response.headers.get("Location")
                if not location:
                    raise FetchError("The site sent a broken redirect")
                current = urljoin(current, location.strip())
                continue

            content_type, charset = _parse_content_type(
                response.headers.get("Content-Type")
            )
            ok = 200 <= response.status < 300
            if ok and not allowed_types(content_type):
                raise FetchError("That link isn't a supported kind of page")

            body, truncated = _read_limited(response, max_bytes, deadline, truncate)
            return FetchResult(current, response.status, content_type, charset, body, truncated)
        finally:
            response.release_conn()
            response.close()

    raise FetchError("Too many redirects")


def _read_limited(response, max_bytes, deadline, truncate):
    declared = response.headers.get("Content-Length")
    if not truncate and declared and declared.isdigit() and int(declared) > max_bytes:
        raise FetchError("That file is too large")

    chunks, size = [], 0
    try:
        while True:
            if time.monotonic() > deadline:
                raise FetchError("The site took too long to respond")
            chunk = response.read(CHUNK_SIZE)
            if not chunk:
                return b"".join(chunks), False
            size += len(chunk)
            if size > max_bytes:
                if not truncate:
                    raise FetchError("That file is too large")
                chunks.append(chunk[: len(chunk) - (size - max_bytes)])
                return b"".join(chunks), True
            chunks.append(chunk)
    except FetchError:
        raise
    except (HTTPError, OSError) as error:
        raise FetchError("The connection to that site failed") from error
