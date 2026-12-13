import sqlite3
import time

import pytest

from quarry.crawl import Crawler, Options
from quarry.index import Reader
from quarry.query import parse
from quarry.search import Searcher


def run(path, site, seeds=("/",), refresh=False, **options):
    options = {"delay": 0, "allow_private": True, "backoff": 0.01, "deadline": 5, **options}
    with Crawler(path, Options(**options)) as c:
        for s in seeds:
            c.seed(s if "://" in s else site.url + s)
        if refresh:
            c.refresh()
        return c.run()


def indexed(path, text):
    return sorted(h.url.split("/", 3)[3] for h in
                  Searcher(Reader(path)).search(parse(text), 100))


def statuses(path):
    db = sqlite3.connect(path / "crawl.db")
    return {u.split("/", 3)[3]: s for u, s in db.execute("select url, status from pages")}


def a(*paths):
    return "word " + " ".join(f'<a href="{p}">{p}</a>' for p in paths)


def test_follows_links_within_the_host(tmp_path, site, other_site):
    other_site.pages["/"] = "word elsewhere"
    site.pages.update({"/": a("/b", "/c#x", other_site.url + "/"), "/b": a("/", "/c"),
                       "/c": a("/d") + "!", "/d": a("/e") + "?"})
    # the two servers share a host name, so tell them apart by scope
    run(tmp_path, site, max_depth=2)
    assert "d" not in statuses(tmp_path) or statuses(tmp_path)["d"] == "done"
    assert site.paths().count("/b") == site.paths().count("/c") == 1
    assert "/e" not in site.paths()
    assert site.paths()[0] == "/robots.txt"


def test_other_hosts_need_scope(tmp_path, site):
    out = site.url.replace("127.0.0.1", "localhost")
    site.pages.update({"/": a(out + "/x"), "/x": "word there"})
    run(tmp_path / "1", site)
    assert "/x" not in site.paths()
    run(tmp_path / "2", site, scope="any")
    assert "/x" in site.paths()


def test_links_to_private_addresses_are_not_followed(tmp_path, site):
    """As if the seed were public: the link to localhost must fail."""
    site.pages["/"] = "secret"
    run(tmp_path, site, allow_private=False)
    assert not site.requests
    assert indexed(tmp_path, "secret") == []


def test_robots(tmp_path, site):
    site.pages.update({
        "/robots.txt": (200, {"Content-Type": "text/plain"},
                        "User-agent: *\nDisallow: /no\nAllow: /no/but"),
        "/": a("/no", "/no/but", "/yes"), "/no": "word", "/no/but": "word 1", "/yes": "word 2"})
    run(tmp_path, site)
    assert "/no" not in site.paths()
    assert indexed(tmp_path, "word") == ["", "no/but", "yes"]
    assert statuses(tmp_path)["no"] == "blocked"


def test_robots_that_cannot_be_read_block_the_site(tmp_path, site):
    site.pages.update({"/robots.txt": (503, {}, ""), "/": "word"})
    run(tmp_path, site)
    assert site.paths() == ["/robots.txt"] * 3
    assert statuses(tmp_path)[""] == "error"


def test_crawl_delay(tmp_path, site):
    site.pages.update({"/robots.txt": "User-agent: *\nCrawl-delay: 0.3",
                       "/": a("/b", "/c"), "/b": "word b", "/c": "word c"})
    run(tmp_path, site, workers=8)
    times = [r[0] for r in site.requests]
    assert len(times) == 4 and all(y - x > 0.29 for x, y in zip(times, times[1:]))


def test_redirects(tmp_path, site):
    site.pages.update({
        "/": (301, {"Location": "/home"}, ""), "/home": a("/loop1", "/evil"),
        "/loop1": (302, {"Location": "/loop2"}, ""), "/loop2": (302, {"Location": "/loop1"}, ""),
        "/evil": (302, {"Location": "file:///etc/passwd"}, "")})
    for i in range(10):
        site.pages[f"/chain{i}"] = (302, {"Location": f"/chain{i + 1}"}, "")
    run(tmp_path, site, ["/", "/chain0"])
    assert indexed(tmp_path, "word") == ["home"]
    assert site.paths().count("/loop1") == 1
    assert "/chain5" in site.paths() and "/chain6" not in site.paths()
    assert statuses(tmp_path)["evil"] == "error"


def test_noindex_canonical_and_duplicates(tmp_path, site):
    site.pages.update({
        "/": a("/hidden", "/v?x=1", "/v?x=2", "/same1", "/same2", "/m1", "/bin", "/hdr"),
        "/hidden": '<meta name=robots content=noindex>word' + a("/deep"), "/deep": "word deep",
        "/v?x=1": '<link rel=canonical href="/v">word v', "/v?x=2": '<link rel=canonical href=/v>word v',
        "/v": "word v", "/same1": "word same", "/same2": "word same",
        "/m1": '<link rel=canonical href="/m2">word m', "/m2": '<link rel=canonical href="/m1">word m',
        "/bin": (200, {"Content-Type": "image/png"}, b"word"),
        "/hdr": (200, {"X-Robots-Tag": "noindex"}, "word")})
    run(tmp_path, site)
    got = indexed(tmp_path, "word")
    assert len([x for x in got if x.startswith("same")]) == 1
    assert len([x for x in got if x.startswith("m")]) == 1
    assert [x for x in got if x[:1] not in "sm" or not x] == ["", "deep", "v"]


def test_retry(tmp_path, site):
    left = [2]

    def flaky(h):
        left[0] -= 1
        return (503, {"Retry-After": "0"}, "") if left[0] >= 0 else "word"
    site.pages.update({"/": flaky, "/never": (500, {}, "")})
    run(tmp_path, site, ["/", "/never"])
    assert indexed(tmp_path, "word") == [""]
    assert site.paths().count("/never") == 3


def test_continues_where_it_stopped(tmp_path, site):
    site.pages["/"] = a(*(f"/{i}" for i in range(9)))
    for i in range(9):
        site.pages[f"/{i}"] = f"word {i}"
    assert run(tmp_path, site, max_pages=4) == 4
    assert len(indexed(tmp_path, "word")) == 4
    assert run(tmp_path, site, [], max_pages=100) == 6
    assert len(indexed(tmp_path, "word")) == 10
    assert len(site.paths()) == 10 + 2   # robots.txt twice


def test_refresh(tmp_path, site):
    def tagged(h):
        if h.headers.get("If-None-Match") == '"1"':
            return (304, {"Content-Length": "0"}, "")
        return (200, {"ETag": '"1"'}, "word same")
    site.pages.update({"/": a("/etag", "/gone", "/new"), "/etag": tagged,
                       "/gone": "word gone", "/new": "word before"})
    run(tmp_path, site)
    del site.pages["/gone"]
    site.pages["/new"] = "word after"
    run(tmp_path, site, refresh=True)
    assert indexed(tmp_path, "word") == ["", "etag", "new"]
    assert indexed(tmp_path, "after") == ["new"] and indexed(tmp_path, "before") == []
    assert "If-None-Match" in [r for r in site.requests if r[1] == "/etag"][-1][2]
    # the entity tag survives a 304
    run(tmp_path, site, refresh=True)
    assert "If-None-Match" in [r for r in site.requests if r[1] == "/etag"][-1][2]


def test_crash_between_the_two_commits_loses_nothing(tmp_path, site, monkeypatch):
    site.pages.update({"/": a("/b"), "/b": "word b"})
    monkeypatch.setattr("quarry.crawl.Frontier.mark", lambda *a, **k: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        run(tmp_path, site)
    monkeypatch.undo()
    run(tmp_path, site)
    assert indexed(tmp_path, "word") == ["", "b"]
    assert Reader(tmp_path).docs == 2


def test_spider_trap(tmp_path, site):
    """Every page links to a deeper one."""
    class Trap(dict):
        def get(self, path, default=None):
            return default if path == "/robots.txt" else a(path.rstrip("/") + "/x") + path
    site.pages = Trap()
    start = time.monotonic()
    assert run(tmp_path, site, max_pages=500, max_depth=20) == 21
    assert time.monotonic() - start < 20


def test_bad_seed(tmp_path):
    with Crawler(tmp_path) as c, pytest.raises(ValueError):
        c.seed("file:///etc/passwd")
