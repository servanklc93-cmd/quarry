import gzip
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest


class Site:
    """A web site in memory. pages[path] is a string of HTML, a (status, headers,
    body) tuple or a function that gets the request handler."""

    def __init__(self):
        self.pages = {}
        self.requests = []     # (time, path, headers)
        site = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                site.requests.append((time.monotonic(), self.path, dict(self.headers)))
                page = site.pages.get(self.path, (404, {}, "not here"))
                if callable(page):
                    page = page(self)
                    if page is None:
                        return
                if isinstance(page, str):
                    page = (200, {}, page)
                status, headers, body = page
                body = body.encode() if isinstance(body, str) else body
                self.send_response(status)
                headers = {"Content-Type": "text/html; charset=utf-8",
                           "Content-Length": str(len(body)), **headers}
                for k, v in headers.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.server.handle_error = lambda *a: None
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def paths(self):
        return [r[1] for r in self.requests]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def site():
    s = Site()
    yield s
    s.close()


@pytest.fixture
def other_site():
    s = Site()
    yield s
    s.close()


@pytest.fixture
def bomb():
    """300 MB of zeros in 300 KB"""
    return gzip.compress(bytes(300_000_000), 6)
