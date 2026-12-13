"""The search page and a small JSON API."""

import html
import ipaddress
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlsplit

from .index import MANIFEST, Reader
from .query import MAX_QUERY, parse
from .search import Searcher
from .spell import suggest

PER_PAGE = 10
MAX_PAGE = 50
MAX_THREADS = 64
LOCAL = {"localhost", "127.0.0.1", "[::1]"}

CSS = """
:root{--bg:#faf9f6;--fg:#1d1c1a;--dim:#6c6a64;--line:#dedbd3;--link:#1f4e8c;--mark:#ffe9a8;--field:#fff}
@media(prefers-color-scheme:dark){:root{--bg:#191a1b;--fg:#e9e7e2;--dim:#9b9890;--line:#37383a;--link:#8fb8f0;--mark:#5c4a12;--field:#222325}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:16px/1.55 system-ui,sans-serif}
main,header{max-width:44rem;margin:0 auto;padding:0 1rem}
header{padding-top:1.5rem}
body.home header{padding-top:22vh}
h1{font:600 1.5rem/1 Georgia,serif;margin:0 0 .9rem}
h1 a{color:inherit;text-decoration:none}
body.home h1{font-size:2.8rem;margin-bottom:1.4rem}
form{display:flex;gap:.5rem}
input{flex:1;min-width:0;font:inherit;padding:.6rem .8rem;color:inherit;background:var(--field);border:1px solid var(--line);border-radius:6px}
button{font:inherit;padding:.6rem 1.1rem;border:0;border-radius:6px;background:var(--fg);color:var(--bg);cursor:pointer}
input:focus-visible,button:focus-visible,a:focus-visible{outline:2px solid var(--link);outline-offset:2px}
.info{color:var(--dim);font-size:.875rem;margin:1rem 0}
.help code{white-space:nowrap}
article{margin:1.6rem 0}
article h2{font-size:1.15rem;font-weight:600;line-height:1.35;margin:0;overflow-wrap:anywhere}
article cite{display:block;font-style:normal;font-size:.85rem;color:var(--dim);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
article p{margin:.25rem 0 0;overflow-wrap:anywhere}
a{color:var(--link)}
h2 a{text-decoration:none}h2 a:hover{text-decoration:underline}
mark{background:var(--mark);color:inherit;border-radius:2px;padding:0 .1em}
nav{display:flex;justify-content:space-between;margin:2rem 0 3rem}
"""


class Engine:
    """Searches the newest commit; picks up a new one without a restart."""

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.stamp = self.searcher = None
        self.current()

    def current(self):
        try:
            st = os.stat(os.path.join(self.path, MANIFEST))
            stamp = st.st_mtime_ns, st.st_ino
        except FileNotFoundError:
            stamp = None
        with self.lock:
            if self.searcher is None or stamp != self.stamp:
                # requests that still use the old reader keep it alive
                self.searcher = Searcher(Reader(self.path))
                self.stamp = stamp
            return self.searcher

    def search(self, text, page=1, size=PER_PAGE):
        s = self.current()
        start = time.perf_counter()
        hits = s.search(parse(text), size + 1, (page - 1) * size)
        return {"query": text, "page": page, "hits": hits[:size], "more": len(hits) > size,
                "suggestion": suggest(s.reader, text) if page == 1 else None,
                "ms": (time.perf_counter() - start) * 1000, "docs": s.reader.docs}


def _marked(pieces):
    return "".join(f"<mark>{html.escape(t)}</mark>" if hit else html.escape(t)
                   for t, hit in pieces)


def _link(url):
    """Only ever links to the web: an index could hold a javascript: address."""
    return html.escape(url) if url.startswith(("http://", "https://")) else "#"


def _shown(url):
    """A readable address. Anything that could reorder or hide text stays encoded."""
    nice = unquote(url.split("://", 1)[-1], errors="strict") if "%" in url else \
        url.split("://", 1)[-1]
    return nice if nice.isprintable() else url


def render(result=None, docs=0):
    q = html.escape(result["query"]) if result else ""
    out = [f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{q + " - " if q else ""}quarry</title><link rel="stylesheet" href="/style.css"></head>
<body class="{"results" if result else "home"}"><header><h1><a href="/">quarry</a></h1>
<form action="/search" role="search"><input type="search" name="q" value="{q}" maxlength="{MAX_QUERY}"
 aria-label="Search"{"" if result else " autofocus"}><button>Search</button></form></header><main>"""]
    if not result:
        out.append(f"""<p class="info help">{docs:,} pages. <code>"exact phrase"</code>,
<code>+required</code>, <code>-without</code>, <code>site:example.com</code></p>""")
    else:
        if result["suggestion"]:
            s = result["suggestion"]
            out.append(f'<p>Did you mean <a href="/search?q={quote(s, safe="")}">'
                       f'{html.escape(s)}</a>?</p>')
        if not result["hits"]:
            out.append("<p>No pages match.</p>" if result["page"] == 1 else
                       "<p>No more pages.</p>")
        else:
            out.append(f'<p class="info">Page {result["page"]}, {result["ms"]:.0f} ms, '
                       f'{result["docs"]:,} pages searched</p>')
        for h in result["hits"]:
            try:
                shown = _shown(h.url)
            except UnicodeDecodeError:
                shown = h.url
            out.append(f'<article><cite>{html.escape(shown)}</cite><h2><a href="{_link(h.url)}" '
                       f'rel="noopener noreferrer">{html.escape(h.title)}</a></h2>'
                       f'<p>{_marked(h.snippet)}</p></article>')
        base = f'/search?q={quote(result["query"], safe="")}&amp;page='
        page = result["page"]
        out.append("<nav><span>")
        if page > 1:
            out.append(f'<a href="{base}{page - 1}">Previous</a>')
        out.append("</span><span>")
        if result["more"] and page < MAX_PAGE:
            out.append(f'<a href="{base}{page + 1}">Next</a>')
        out.append("</span></nav>")
    out.append("</main></body></html>")
    return "".join(out)


class Handler(BaseHTTPRequestHandler):
    server_version = "quarry"
    sys_version = ""
    timeout = 10

    def do_GET(self):
        if not self._host_ok():
            return self._send(403, "text/plain", "Unknown host name\n")
        url = urlsplit(self.path)
        try:
            args = parse_qs(url.query, max_num_fields=10)
        except ValueError:
            return self._send(400, "text/plain", "Bad query\n")
        q = args.get("q", [""])[0][:MAX_QUERY].strip()
        page = args.get("page", ["1"])[0]
        page = min(max(int(page), 1), MAX_PAGE) if page.isascii() and page.isdigit() \
            and len(page) < 6 else 1
        try:
            if url.path == "/style.css":
                return self._send(200, "text/css", CSS)
            if url.path == "/" or url.path == "/search" and not q:
                docs = self.server.engine.current().reader.docs
                return self._send(200, "text/html", render(docs=docs))
            if url.path == "/search":
                return self._send(200, "text/html", render(self.server.engine.search(q, page)))
            if url.path == "/api/search":
                r = self.server.engine.search(q, page)
                r["ms"] = round(r["ms"], 2)
                r["hits"] = [{"url": h.url, "title": h.title, "score": round(h.score, 4),
                              "snippet": "".join(t for t, _ in h.snippet)} for h in r["hits"]]
                return self._send(200, "application/json", json.dumps(r) + "\n")
        except Exception as e:
            self.log_error("%s", f"{type(e).__name__}: {e}")
            return self._send(500, "text/plain", "Something went wrong\n")
        self._send(404, "text/plain", "Not found\n")

    do_HEAD = do_GET

    def _host_ok(self):
        """A website could point its own name at 127.0.0.1 and read a private index
        through the visitor's browser. Its name would be in the Host header."""
        if not self.server.local:
            return True
        host = self.headers.get("Host", "")
        name = host.rsplit(":", 1)[0] if not host.endswith("]") else host
        return name.lower() in LOCAL

    def _send(self, status, kind, text):
        data = text.encode("utf-8", "replace")
        self.send_response(status)
        self.send_header("Content-Type", f"{kind}; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'self'; "
                         "form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "max-age=3600" if kind == "text/css" else "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def log_message(self, *args):
        pass   # searches are nobody's business

    def log_error(self, format, *args):
        self.server.log(format % args)


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, engine, log=lambda s: None):
        self.engine = engine
        self.log = log
        try:
            self.local = ipaddress.ip_address(address[0]).is_loopback
        except ValueError:
            self.local = address[0] == "localhost"
        self.slots = threading.BoundedSemaphore(MAX_THREADS)
        super().__init__(address, Handler)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            return self.shutdown_request(request)   # full; better than no memory left
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def handle_error(self, request, client_address):
        pass   # clients hang up all the time
