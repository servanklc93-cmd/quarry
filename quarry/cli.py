import argparse
import os
import sqlite3
import sys
import time
from pathlib import Path

from . import __version__
from .codec import CorruptIndex
from .crawl import Crawler, Options
from .html import Page, decode
from .index import IndexLocked, Reader, Writer
from .query import parse
from .search import Searcher
from .server import Engine, Server
from .spell import suggest

TEXT = {".txt", ".md", ".rst"}
HTML = {".html", ".htm", ".xhtml"}


def plain(s):
    """Pages choose their own titles: without this one could send escape codes to
    the terminal."""
    return "".join(c if c.isprintable() else " " for c in s)


def existing(path):
    if not os.path.isfile(os.path.join(path, "manifest.json")):
        sys.exit(f"quarry: no index in {path}")
    return Reader(path)


def crawl(a):
    options = Options(a.max_pages, a.max_depth, a.delay, a.workers, a.scope, a.allow_private)

    def log(status, url, note):
        if not a.quiet:
            print(f"{status:9} {plain(url)}{'  ' + plain(note) if note else ''}", flush=True)

    with Crawler(a.index, options, log) as c:
        for url in a.urls:
            c.seed(url)
        if a.refresh:
            c.refresh()
        start = time.monotonic()
        n = c.run()
        print(f"{n} pages fetched in {time.monotonic() - start:.0f} s"
              + (", stopped; run quarry crawl again to go on" if c.stopped else ""))
        return 130 if c.stopped else 0


def add(a):
    n = 0
    with Writer(a.index) as w:
        for root in map(Path, a.paths):
            files = [root] if root.is_file() else sorted(root.rglob("*"))
            for path in files:
                kind = path.suffix.lower()
                if kind not in TEXT | HTML or path.is_symlink() or not path.is_file():
                    continue
                text = decode(path.read_bytes())
                url = path.resolve().as_uri()
                title = path.name
                if kind in HTML:
                    page = Page(url, text)
                    title, text = page.title or title, page.text
                w.add(url, title, text, path.stat().st_mtime)
                n += 1
        w.commit()
    print(f"{n} files indexed")


def search(a):
    reader = existing(a.index)
    text = " ".join(a.query)
    start = time.perf_counter()
    hits = Searcher(reader).search(parse(text), a.count)
    ms = (time.perf_counter() - start) * 1000
    color = sys.stdout.isatty() and "NO_COLOR" not in os.environ
    on, off = ("\033[1m", "\033[0m") if color else ("", "")
    if s := suggest(reader, text):
        print(f"Did you mean: {plain(s)}\n")
    for i, h in enumerate(hits, 1):
        print(f"{i:2}. {on}{plain(h.title)}{off}  ({h.score:.2f})\n    {plain(h.url)}")
        print("    " + "".join(f"{on}{plain(t)}{off}" if m else plain(t) for t, m in h.snippet))
    print(f"\n{len(hits)} shown, {reader.docs} pages searched in {ms:.1f} ms")


def serve(a):
    existing(a.index)
    server = Server((a.host, a.port), Engine(a.index), lambda s: print(plain(s), file=sys.stderr))
    print(f"http://{a.host}:{server.server_port}/", flush=True)
    if not server.local:
        print("anyone who can reach this machine can search the index", file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


def stats(a):
    r = existing(a.index)
    print(f"pages      {r.docs}\ndeleted    {r.max_docs - r.docs}\nsegments   {len(r.segments)}"
          f"\nwords      {sum(r.totals.values())}\ndistinct   {len(r.words()[0])}"
          f"\nsize       {r.size() / 1e6:.1f} MB")
    path = os.path.join(a.index, "crawl.db")
    if os.path.exists(path):
        db = sqlite3.connect(path)
        for status, n in db.execute("select status, count(*) from pages group by status "
                                    "order by 2 desc"):
            print(f"  {status:11}{n}")


def check(a):
    r = existing(a.index)
    r.verify()
    print(f"ok: {len(r.segments)} segments, {r.docs} pages")


def optimize(a):
    existing(a.index)
    with Writer(a.index) as w:
        w.optimize()
    stats(a)


def main(argv=None):
    p = argparse.ArgumentParser(prog="quarry", description="A web crawler and search engine.")
    p.add_argument("--version", action="version", version=__version__)
    p.add_argument("-i", "--index", default="index", help="index directory (default: ./index)")
    sub = p.add_subparsers(dest="command", required=True)

    c = sub.add_parser("crawl", help="fetch pages and index them; continues where it stopped")
    c.add_argument("urls", nargs="*", metavar="URL")
    c.add_argument("-n", "--max-pages", type=int, default=100)
    c.add_argument("-d", "--max-depth", type=int, default=5, help="links away from the start")
    c.add_argument("--delay", type=float, default=1.0,
                   help="seconds between requests to one site (robots.txt can ask for more)")
    c.add_argument("--workers", type=int, default=8, help="sites fetched from at once")
    c.add_argument("--scope", choices=["host", "domain", "any"], default="host",
                   help="which links to follow: the same host, its subdomains too, or all")
    c.add_argument("--refresh", action="store_true", help="look for changes in known pages")
    c.add_argument("--allow-private", action="store_true",
                   help="allow localhost and private networks")
    c.add_argument("-q", "--quiet", action="store_true")
    c.set_defaults(run=crawl)

    c = sub.add_parser("add", help="index local .html, .txt, .md and .rst files")
    c.add_argument("paths", nargs="+")
    c.set_defaults(run=add)

    c = sub.add_parser("search", help="search from the terminal")
    c.add_argument("query", nargs="+")
    c.add_argument("-c", "--count", type=int, default=10)
    c.set_defaults(run=search)

    c = sub.add_parser("serve", help="search page and JSON API")
    c.add_argument("--host", default="127.0.0.1")
    c.add_argument("--port", type=int, default=8310)
    c.set_defaults(run=serve)

    for name, run, text in (("stats", stats, "what is in the index"),
                            ("check", check, "read everything and verify it"),
                            ("optimize", optimize, "merge into one segment")):
        sub.add_parser(name, help=text).set_defaults(run=run)

    a = p.parse_args(argv)
    if a.command == "crawl" and (a.max_pages < 1 or a.workers < 1 or a.max_depth < 0
                                 or not 0 <= a.delay < 3600):
        p.error("numbers out of range")
    try:
        return a.run(a)
    except (CorruptIndex, IndexLocked, ValueError, OSError, sqlite3.DatabaseError) as e:
        print(f"quarry: {plain(str(e))}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
