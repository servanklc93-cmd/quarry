"""The crawler.

One thread owns everything: the queue, the robots rules, the index. Worker threads
only wait for the network, so nothing here needs a lock.

What was seen is kept in SQLite next to the index. A page counts as done only after
the index that holds it is committed. A crash in between means that some pages are
fetched again, never that they are missing.
"""

import hashlib
import heapq
import os
import queue
import sqlite3
import ssl
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

from .fetch import FetchError, Response, fetch
from .html import Page, decode
from .index import Writer
from .robots import MAX_SIZE, Robots
from .url import join, normalize, origin

HTML = ("text/html", "application/xhtml+xml")
REDIRECTS = (301, 302, 303, 307, 308)
MAX_HOPS = 5
MAX_TRIES = 3
MAX_WAIT = 120         # longest Retry-After that is honoured by waiting, seconds
COMMIT_EVERY = 200     # pages
MAX_PER_SITE = 10_000  # queued and done; a calendar can link to the year 9999

PENDING, DONE, GONE, ERROR, BLOCKED, NOINDEX, DUPLICATE, REDIRECT, CANONICAL = (
    "pending", "done", "gone", "error", "blocked", "noindex", "duplicate", "redirect",
    "canonical")


@dataclass
class Options:
    max_pages: int = 100
    max_depth: int = 5
    delay: float = 1.0
    workers: int = 8
    scope: str = "host"            # host, domain or any
    allow_private: bool = False
    deadline: float = 30.0
    backoff: float = 5.0           # wait before the first retry, seconds


class Site:
    def __init__(self):
        self.queue = deque()
        self.ready = 0.0       # no request before this time
        self.busy = False
        self.robots = None
        self.scheduled = False


class Frontier:
    """Every URL ever seen, and what became of it."""

    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.execute("""create table if not exists pages (
            url text primary key, site text not null, depth int not null,
            hops int not null default 0, status text not null default 'pending',
            etag text, modified text, hash text, note text) without rowid""")
        self.db.execute("create index if not exists by_hash on pages (hash)")
        self.db.execute("create index if not exists by_status on pages (status)")
        self.db.execute("create table if not exists seeds (host text primary key)")
        self.db.commit()

    def add(self, url, depth, hops=0):
        return self.db.execute(
            "insert or ignore into pages (url, site, depth, hops) values (?, ?, ?, ?)",
            (url, origin(url), depth, hops)).rowcount == 1

    def get(self, url):
        return self.db.execute("select status, depth, hops, etag, modified, hash "
                               "from pages where url = ?", (url,)).fetchone()

    def mark(self, url, status, note=None, etag=None, modified=None, hash=None):
        self.db.execute("update pages set status = ?, note = ?, etag = ?, modified = ?, "
                        "hash = ? where url = ?", (status, note, etag, modified, hash, url))

    def twin(self, url, hash):
        row = self.db.execute("select url from pages where hash = ? and status = 'done' "
                              "and url != ?", (hash, url)).fetchone()
        return row and row[0]

    def close(self):
        self.db.close()


class Crawler:
    def __init__(self, path, options=None, log=lambda *a: None):
        self.options = options or Options()
        self.log = log
        os.makedirs(path, exist_ok=True)
        self.writer = Writer(path)
        try:
            self.frontier = Frontier(os.path.join(path, "crawl.db"))
        except BaseException:
            self.writer.close()
            raise
        self.context = ssl.create_default_context()
        self.sites = {}
        self.per_site = {}
        self.heap = []             # (ready, site key) of sites with work
        self.results = queue.SimpleQueue()
        self.marks = {}            # url -> arguments for mark(), not yet committed
        self.hashes = {}           # hash -> url, the same
        self.tries = {}
        self.inflight = 0
        self.fetched = 0
        self.seeds = {r[0] for r in self.frontier.db.execute("select host from seeds")}
        self.stopped = False

    def close(self):
        self.frontier.close()
        self.writer.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # what to crawl

    def seed(self, url):
        n = normalize(url if "://" in url else "https://" + url)
        if not n:
            raise ValueError(f"not a web address: {url}")
        self._allow_host(n)
        self.frontier.add(n, 0)
        return n

    def _allow_host(self, url):
        host = urlsplit(url).hostname
        self.seeds.add(host)
        self.frontier.db.execute("insert or ignore into seeds values (?)", (host,))

    def refresh(self):
        """Look at every known page again, asking only for changes."""
        self.frontier.db.execute("update pages set status = 'pending' "
                                 "where status not in ('pending', 'redirect') or hops = 0")

    def in_scope(self, url):
        if self.options.scope == "any":
            return True
        host = urlsplit(url).hostname
        if self.options.scope == "domain":
            return any(host == s or host.endswith("." + s) for s in self.seeds)
        return host in self.seeds

    def _discover(self, url, depth, hops=0):
        if depth > self.options.max_depth or not self.in_scope(url):
            return
        site = origin(url)
        if self.per_site.get(site, 0) >= MAX_PER_SITE:
            return
        if self.frontier.add(url, depth, hops):
            self.per_site[site] = self.per_site.get(site, 0) + 1
            self._enqueue(url)

    def _enqueue(self, url, front=False):
        key = origin(url)
        site = self.sites.setdefault(key, Site())
        (site.queue.appendleft if front else site.queue.append)(url)
        self._schedule(key, site)

    def _schedule(self, key, site):
        if site.queue and not site.busy and not site.scheduled:
            site.scheduled = True
            heapq.heappush(self.heap, (site.ready, key))

    # the loop

    def run(self):
        """Returns the number of pages fetched."""
        db = self.frontier.db
        self.per_site = dict(db.execute("select site, count(*) from pages group by site"))
        for (url,) in db.execute("select url from pages where status = 'pending' "
                                 "order by depth, url").fetchall():
            if self.in_scope(url):
                self._enqueue(url)
        uncommitted = 0
        pool = ThreadPoolExecutor(self.options.workers, thread_name_prefix="fetch")
        try:
            while True:
                wait = self._dispatch(pool)
                if not self.inflight:
                    if wait is None:
                        break
                    time.sleep(min(wait, 1.0))
                    continue
                try:
                    job, key, url, result = self.results.get(timeout=wait)
                except queue.Empty:
                    continue
                self.inflight -= 1
                site = self.sites[key]
                site.busy = False
                site.ready = time.monotonic() + self._delay(site)
                if job == "robots":
                    self._robots(key, site, result)
                else:
                    self._page(site, url, result)
                    uncommitted += 1
                self._schedule(key, site)
                if uncommitted >= COMMIT_EVERY:
                    self.commit()
                    uncommitted = 0
        except KeyboardInterrupt:
            self.stopped = True
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
            self.commit()
        return self.fetched

    def _delay(self, site):
        return max(self.options.delay, site.robots.delay if site.robots else 0)

    def _dispatch(self, pool):
        """Start whatever may start now. Returns the seconds until the next site is
        ready, or None if there is nothing to wait for."""
        while self.heap and self.inflight < self.options.workers:
            if self.fetched + self.inflight >= self.options.max_pages:
                return None
            ready, key = self.heap[0]
            now = time.monotonic()
            site = self.sites[key]
            if ready < site.ready:
                heapq.heapreplace(self.heap, (site.ready, key))
                continue
            if ready > now:
                return ready - now
            heapq.heappop(self.heap)
            site.scheduled = False
            if site.robots is None:
                self._start(pool, site, "robots", key, key + "/robots.txt", self._get_robots)
                continue
            while site.queue:
                url = site.queue.popleft()
                if site.robots.allows(url):
                    self._start(pool, site, "page", key, url, self._get_page,
                                self._conditions(url))
                    break
                self._mark(url, BLOCKED, "robots.txt")
                self.writer.delete(url)
        return None

    def _start(self, pool, site, job, key, url, work, *args):
        site.busy = True
        self.inflight += 1

        def run():
            try:
                result = work(url, *args)
            except FetchError as e:
                result = e
            except Exception as e:  # a bug must not leave the loop waiting forever
                result = FetchError(f"{type(e).__name__}: {e}")
            self.results.put((job, key, url, result))
        pool.submit(run)

    def _conditions(self, url):
        row = self.frontier.get(url)
        out = {}
        # only for pages that are in the index, or a 304 would leave nothing
        if row and row[5] and self.writer.has(url):
            if row[3]:
                out["If-None-Match"] = row[3]
            if row[4]:
                out["If-Modified-Since"] = row[4]
        return out

    # in the worker threads

    def _get_page(self, url, headers):
        return fetch(url, headers, self.options.allow_private, context=self.context,
                     deadline=self.options.deadline,
                     wanted=lambda r: r.content_type in (*HTML, "text/plain", ""))

    def _get_robots(self, url):
        for _ in range(MAX_HOPS + 1):
            r = fetch(url, None, self.options.allow_private, context=self.context,
                      max_body=MAX_SIZE, deadline=self.options.deadline)
            if r.status not in REDIRECTS:
                return r
            url = join(url, r.headers.get("location", ""))
            if not url:
                break
        return Response(404)

    # results

    def _robots(self, key, site, r):
        if isinstance(r, FetchError) or r.status >= 500 or r.status == 429:
            tries = self.tries[key] = self.tries.get(key, 0) + 1
            if tries < MAX_TRIES and (not isinstance(r, FetchError) or r.retry):
                site.ready = time.monotonic() + self._backoff(tries, r)
                return
            # the rules are unknown, so RFC 9309 wants the site left alone
            why = str(r) if isinstance(r, FetchError) else f"robots.txt: HTTP {r.status}"
            self.log("error", key, why)
            for url in site.queue:
                self._mark(url, ERROR, why)
            site.queue.clear()
            return
        text = r.body.decode("utf-8", "replace") if r.status == 200 else ""
        site.robots = Robots(text)
        site.ready = time.monotonic() + self._delay(site)

    def _backoff(self, tries, r):
        wait = self.options.backoff * 4 ** (tries - 1)
        if isinstance(r, Response) and (after := r.headers.get("retry-after")):
            try:
                wait = max(wait, float(after) if after.strip().isdigit() else
                           parsedate_to_datetime(after).timestamp() - time.time())
            except (ValueError, TypeError, OverflowError):
                pass
        return min(wait, MAX_WAIT)

    def _mark(self, url, status, note=None, **more):
        self.marks[url] = (status, note, more)

    def _page(self, site, url, r):
        if isinstance(r, FetchError) or r.status >= 500 or r.status == 429:
            why = str(r) if isinstance(r, FetchError) else f"HTTP {r.status}"
            tries = self.tries[url] = self.tries.get(url, 0) + 1
            if tries < MAX_TRIES and (not isinstance(r, FetchError) or r.retry):
                site.ready = time.monotonic() + self._backoff(tries, r)
                self._enqueue(url, front=True)
                return
            # a site that is down keeps its old pages in the index
            self.fetched += 1
            self._mark(url, ERROR, why)
            self.log("error", url, why)
            return
        self.fetched += 1
        self.tries.pop(url, None)
        status, depth, hops, etag, modified, old_hash = self.frontier.get(url)
        if r.status == 304:
            self._mark(url, DONE, None, etag=etag, modified=modified, hash=old_hash)
            self.log("same", url, "")
            return
        status, note, more = self._handle(url, depth, hops, r)
        if status != DONE:
            self.writer.delete(url)
        self._mark(url, status, note, **more)
        self.log(status, url, note or "")

    def _handle(self, url, depth, hops, r):
        """What to do with an answer: (status, note, more columns)"""
        if r.status in REDIRECTS:
            target = join(url, r.headers.get("location", ""))
            if not target:
                return ERROR, "redirect to nowhere", {}
            if depth == 0 and urlsplit(url).hostname in self.seeds:
                self._allow_host(target)    # example.com -> www.example.com
            if hops < MAX_HOPS:
                self._discover(target, depth, hops + 1)
            return REDIRECT, target, {}
        if r.status != 200:
            return GONE if r.status in (404, 410) else ERROR, f"HTTP {r.status}", {}
        kind = r.content_type
        if kind not in (*HTML, "text/plain", ""):
            return NOINDEX, f"type {kind[:60]}", {}
        text = decode(r.body, r.charset)
        header = r.headers.get("x-robots-tag", "")
        if kind == "text/plain":
            noindex = "noindex" in header.lower()
            title, body = url.rstrip("/").rsplit("/", 1)[-1], text
        else:
            page = Page(url, text)
            page.directives(header)
            if not page.nofollow:
                for link in page.links:
                    self._discover(link, depth + 1)
            c = page.canonical
            if c and c != url and origin(c) == origin(url) and not page.nofollow:
                known = self.marks.get(c, (None,))[0] or (self.frontier.get(c) or (None,))[0]
                # follow the page's word on its real address, unless that leads
                # nowhere or back here
                if known in (None, PENDING, DONE):
                    self._discover(c, depth, hops + 1)
                    if self.frontier.get(c):
                        return CANONICAL, c, {}
            noindex, title, body = page.noindex, page.title, page.text
        if noindex:
            return NOINDEX, "noindex", {}
        if not body.strip():
            return NOINDEX, "no text", {}
        digest = hashlib.sha256(f"{title}\0{body}".encode("utf-8", "replace")).hexdigest()
        twin = self.hashes.get(digest) or self.frontier.twin(url, digest)
        if twin and twin != url and self.writer.has(twin):
            return DUPLICATE, twin, {"hash": digest}
        self.writer.add(url, title or url, body)
        self.hashes[digest] = url
        return DONE, None, {"hash": digest, "etag": r.headers.get("etag"),
                            "modified": r.headers.get("last-modified")}

    def commit(self):
        """The index first, then the notes about it."""
        self.writer.commit()
        for url, (status, note, more) in self.marks.items():
            self.frontier.mark(url, status, note, **more)
        self.frontier.db.commit()
        self.marks.clear()
        self.hashes.clear()
