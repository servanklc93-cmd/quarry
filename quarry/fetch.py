"""One HTTP request, made on the assumption that the server is hostile."""

import http.client
import ipaddress
import socket
import ssl
import threading
import time
import zlib
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from . import __version__

USER_AGENT = f"quarry/{__version__} (+https://github.com/servanklc93-cmd/quarry)"
MAX_BODY = 2_000_000    # bytes, after decompression
TIMEOUT = 10            # seconds for one read
DEADLINE = 30           # seconds for everything


class FetchError(Exception):
    """The page cannot be had. retry says whether trying later makes sense."""

    def __init__(self, message, retry=False):
        super().__init__(message)
        self.retry = retry


@dataclass
class Response:
    status: int
    headers: dict = field(default_factory=dict)   # lower-case names
    body: bytes = b""
    truncated: bool = False

    @property
    def content_type(self):
        return self.headers.get("content-type", "").split(";")[0].strip().lower()

    @property
    def charset(self):
        for part in self.headers.get("content-type", "").split(";")[1:]:
            k, _, v = part.partition("=")
            if k.strip().lower() == "charset":
                return v.strip()
        return None


_NAT64 = ipaddress.ip_network("64:ff9b::/96")


def is_public(address):
    """Only addresses on the open internet. A page could otherwise link to
    http://169.254.169.254/ or to a router and have the answer indexed."""
    ip = ipaddress.ip_address(address.partition("%")[0])
    if ip.version == 6:
        # IPv6 forms that carry an IPv4 address: judge that one
        inner = ip.ipv4_mapped or ip.sixtofour or (ip.teredo and ip.teredo[1])
        if ip in _NAT64:
            inner = ipaddress.ip_address(int(ip) & 0xFFFFFFFF)
        if inner:
            return is_public(str(inner))
    return (ip.is_global and not ip.is_multicast and not ip.is_reserved
            and not ip.is_unspecified)


def _connect(host, port, allow_private, deadline):
    """Connects to the very address that was checked, so a DNS answer that changes
    in between gains nothing."""
    try:
        found = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as e:
        raise FetchError(f"cannot resolve {host}: {e}", retry=True) from None
    allowed = [x for x in found if allow_private or is_public(x[4][0])]
    if not allowed:
        raise FetchError(f"{host} is not a public address")
    error = None
    for family, kind, proto, _, address in allowed[:4]:
        s = socket.socket(family, kind, proto)
        try:
            s.settimeout(min(TIMEOUT, max(0.1, deadline - time.monotonic())))
            s.connect(address)
            return s
        except OSError as e:
            s.close()
            error = e
    raise FetchError(f"cannot connect to {host}: {error}", retry=True)


def fetch(url, headers=None, allow_private=False, max_body=MAX_BODY, deadline=DEADLINE,
          context=None, wanted=None):
    """GET url. Redirects are returned, not followed. wanted(response) can decline
    the body after seeing the headers."""
    p = urlsplit(url)
    if p.scheme not in ("http", "https"):
        raise FetchError("not a web address")
    secure = p.scheme == "https"
    port = p.port or (443 if secure else 80)
    end = time.monotonic() + deadline
    sock = _connect(p.hostname, port, allow_private, end)
    # A timeout only limits one read. A server that sends a byte every few seconds
    # is cut off by this timer. The method of the base class shuts the connection
    # without touching TLS state that the other thread is using.
    expired = threading.Event()

    def cut():
        expired.set()
        try:
            socket.socket.shutdown(sock, socket.SHUT_RDWR)
        except OSError:
            pass

    timer = threading.Timer(max(0.1, end - time.monotonic()), cut)
    timer.daemon = True
    timer.start()
    try:
        sock.settimeout(TIMEOUT)
        if secure:
            context = context or ssl.create_default_context()
            sock = context.wrap_socket(sock, server_hostname=p.hostname)
            # the timer may have fired while the handshake held the socket
            if expired.is_set():
                raise FetchError("took too long", retry=True)
        conn = http.client.HTTPConnection(p.hostname, port)
        conn.sock = sock
        target = (p.path or "/") + ("?" + p.query if p.query else "")
        conn.putrequest("GET", target, skip_host=True, skip_accept_encoding=True)
        conn.putheader("Host", p.netloc)
        conn.putheader("User-Agent", USER_AGENT)
        conn.putheader("Accept", "text/html,application/xhtml+xml,text/plain;q=0.8,*/*;q=0.1")
        conn.putheader("Accept-Encoding", "gzip")
        conn.putheader("Connection", "close")
        for k, v in (headers or {}).items():
            conn.putheader(k, v)
        conn.endheaders()
        r = conn.getresponse()
        out = Response(r.status)
        for k, v in r.getheaders():
            k = k.lower()
            # repeated headers count together, but the first of these decides
            if k in out.headers and k not in ("content-type", "location", "etag"):
                out.headers[k] += ", " + v
            else:
                out.headers.setdefault(k, v)
        if r.status == 200 and (wanted is None or wanted(out)):
            _read_body(r, out, max_body)
        if expired.is_set():
            raise FetchError("took too long", retry=True)
        return out
    except ssl.SSLCertVerificationError as e:
        raise FetchError(f"bad certificate: {e.verify_message}") from None
    except (OSError, http.client.HTTPException, ValueError, zlib.error) as e:
        if expired.is_set():
            raise FetchError("took too long", retry=True) from None
        raise FetchError(f"{type(e).__name__}: {e}", retry=True) from None
    finally:
        timer.cancel()
        sock.close()


def _read_body(r, out, limit):
    encoding = out.headers.get("content-encoding", "").strip().lower()
    if encoding in ("", "identity"):
        unzip = None
    elif encoding in ("gzip", "x-gzip"):
        unzip = zlib.decompressobj(31)
    else:
        raise FetchError(f"unknown encoding {encoding[:40]!r}")
    body = bytearray()
    while len(body) <= limit and (chunk := r.read1(65536)):
        # never unpack more than is still wanted: 10 MB of gzip can hold 10 GB
        body += unzip.decompress(chunk, limit + 1 - len(body)) if unzip else chunk
        if unzip and unzip.eof:
            break
    out.truncated = len(body) > limit
    out.body = bytes(body[:limit])
