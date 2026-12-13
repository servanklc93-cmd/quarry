"""One spelling per page: http://EX.com:80/a/../b#c and http://ex.com/b are the same."""

import re
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

MAX_URL = 2000
PORTS = {"http": 80, "https": 443}
_TRACKING = re.compile(r"(?:utm_\w+|fbclid|gclid|mc_[ce]id|msclkid)(?:=|$)", re.I)
_SAFE = "%!$&'()*+,;=:@/~-._"


def normalize(url):
    """The canonical form, or None for anything that is not a plain web address."""
    if len(url) > MAX_URL:
        return None
    try:
        p = urlsplit(url.strip())
        scheme, host, port = p.scheme.lower(), p.hostname, p.port
        if scheme not in PORTS or not host or p.username is not None or p.password is not None:
            return None
        if ":" in host:
            if not re.fullmatch(r"[0-9a-f:.]+", host):
                return None
            host = f"[{host}]"
        else:
            host = host.rstrip(".").encode("idna").decode("ascii").lower()
            if not re.fullmatch(r"[a-z0-9_-]+(?:\.[a-z0-9_-]+)*", host):
                return None
    except (ValueError, UnicodeError):
        return None
    if port and port != PORTS[scheme]:
        host += f":{port}"
    path = quote(_dots(p.path) or "/", safe=_SAFE, errors="replace")
    query = quote(p.query, safe=_SAFE + "?", errors="replace")
    if query:
        query = "&".join(x for x in query.split("&") if not _TRACKING.match(x))
    path, query = (re.sub("%([0-9a-fA-F]{2})", _escape, re.sub("%(?![0-9a-fA-F]{2})", "%25", s))
                   for s in (path, query))
    out = urlunsplit((scheme, host, path, query, ""))
    return out if len(out) <= MAX_URL else None


def _escape(m):
    c = chr(int(m[1], 16))
    return c if c.isascii() and (c.isalnum() or c in "-._~") else m[0].upper()


def _dots(path):
    if "/." not in path:
        return path
    out = []
    parts = path.split("/")
    for part in parts:
        if part == "..":
            if len(out) > 1:
                out.pop()
        elif part != ".":
            out.append(part)
    if parts[-1] in (".", ".."):
        out.append("")
    return "/".join(out)


def join(base, href):
    href = href.strip()
    if len(href) > MAX_URL:
        return None
    try:
        return normalize(urljoin(base, href))
    except ValueError:
        return None


def origin(url):
    p = urlsplit(url)
    return f"{p.scheme}://{p.netloc}"
