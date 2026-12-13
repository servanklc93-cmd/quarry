import random
import string
import time

import pytest

from quarry.html import Page, decode
from quarry.robots import Robots, matches
from quarry.url import join, normalize


@pytest.mark.parametrize("raw, clean", [
    ("HTTP://Example.COM:80/a/./b/../c?x=1#top", "http://example.com/a/c?x=1"),
    ("https://example.com", "https://example.com/"),
    ("https://example.com:443/%7euser/%e2%82%ac", "https://example.com/~user/%E2%82%AC"),
    ("https://example.com/ü b?q=ş", "https://example.com/%C3%BC%20b?q=%C5%9F"),
    ("https://müller.de/", "https://xn--mller-kva.de/"),
    ("http://example.com./../../x", "http://example.com/x"),
    ("http://example.com/?utm_source=a&id=3&fbclid=z", "http://example.com/?id=3"),
    ("http://[::1]:8080/x", "http://[::1]:8080/x"),
    ("http://example.com/100%", "http://example.com/100%25"),
    ("javascript:alert(1)", None), ("file:///etc/passwd", None), ("ftp://example.com/", None),
    ("http://user:pw@example.com/", None), ("http:///x", None), ("http://", None),
    ("http://exa mple.com/", None), ("http://example.com:99999/", None), ("http://[::1", None),
    ("http://example.com/\r\nHost: evil", "http://example.com/Host:%20evil"),
    ("http://a..b/", None), ("http://" + "a" * 70 + ".com/", None),
    ("http://example.com/" + "a" * 3000, None),
])
def test_normalize(raw, clean):
    assert normalize(raw) == clean
    if clean:
        assert normalize(clean) == clean


def test_normalize_survives_anything():
    rng = random.Random(4)
    chars = string.printable + "İß€\ud800‮\0%%%..//::@@[]??##"
    for _ in range(30000):
        s = rng.choice(["http://", "https://a", "//", "", "http://x/"]) + \
            "".join(rng.choices(chars, k=rng.randint(0, 25)))
        u = normalize(s)
        join("http://example.com/a/b", s)
        if u:
            assert u.isascii() and u.isprintable() and " " not in u
            assert normalize(u) == u, s


def test_page():
    p = Page("http://example.com/dir/page", """
      <html><head><title> A &amp; B
      </title><base href="/base/"><link rel=canonical href="/real"></head>
      <body><nav><a href="menu">Menu words</a></nav>
      <h1>Head<b>line</b></h1><p>One<br>two <a href='x?a=1&amp;b=2#f'>link</a>
      <a rel=nofollow href=no>n</a><a href="javascript:x()">j</a><a href="mailto:a@b">m</a>
      <script>var hidden = "<p>hidden</p>"</script><style>p{}</style>
      <img src=x alt="a picture"><td>cell</td><td>next</td></body></html>""")
    assert p.title == "A & B"
    assert p.canonical == "http://example.com/real"
    assert p.links == ["http://example.com/base/menu", "http://example.com/base/x?a=1&b=2"]
    assert p.text.startswith("Headline\nOne\ntwo link")
    assert "a picture" in p.text and "cell\nnext" in p.text
    assert "hidden" not in p.text and "Menu" not in p.text


def test_menus_marked_by_role():
    p = Page("http://x/", '<div role=navigation><div>menu</div> <a href=/a>more</a></div><h2>T¶</h2>')
    assert p.text == "T" and p.links == ["http://x/a"]


def test_unclosed_and_misnested_tags():
    assert Page("http://x/", "<p>a<nav>b</div>c</nav>d").text == "a\nd"
    assert Page("http://x/", "<svg/>a</script>b").text == "a\nb"
    assert Page("http://x/", "<title>t").title == "t"
    assert Page("http://x/", "<h1>only a heading</h1>").title == "only a heading"
    assert Page("http://x/", "a<![weird[ b").text.startswith("a")


@pytest.mark.parametrize("html, noindex, nofollow", [
    ('<meta name="robots" content="noindex">', True, False),
    ('<META NAME=ROBOTS CONTENT="NoFollow, NOINDEX">', True, True),
    ('<meta name=robots content=none>', True, True),
    ('<meta name=robots content="index,follow">', False, False),
    ('<meta name=googlebot content=noindex>', False, False),
])
def test_robots_meta(html, noindex, nofollow):
    p = Page("http://x/", html)
    assert (p.noindex, p.nofollow) == (noindex, nofollow)


def test_decode():
    assert decode("ş".encode("iso-8859-9"), "iso-8859-9") == "ş"
    assert decode("<meta charset=windows-1254>ş".encode("cp1254")).endswith("ş")
    assert decode("ş".encode()) == "ş"
    assert decode(b"\xff\xfeh\0i\0") == "hi"
    assert decode(b"caf\xe9 \x93x\x94") == "café “x”"
    assert decode(b"\x93", "latin-1") == "“"
    # codecs that exist in Python and not on the web
    for name in ("punycode", "unicode_escape", "idna", "hex", "rot13", "zip", "nonsense",
                 "utf-7", "a\0b", "raw_unicode_escape"):
        assert decode(b"ab\\x41", name) == "ab\\x41"


def allowed(text, path):
    return Robots(text).allows("http://example.com" + path)


def test_robots_groups():
    text = """
        User-agent: other
        Disallow: /
        User-agent: Quarry/2.0
        User-agent: third
        Disallow: /private   # comment
        Crawl-delay: 2.5
        User-agent: *
        Disallow: /everyone
        User-agent: quarry
        Disallow: /more"""
    assert allowed(text, "/") and allowed(text, "/everyone")
    assert not allowed(text, "/private/x") and not allowed(text, "/more")
    assert Robots(text).delay == 2.5
    assert allowed("", "/x") and allowed("Disallow: /", "/x") and allowed("<html>no</html>", "/")
    assert Robots("User-agent: *\nCrawl-delay: nan").delay == 0
    assert Robots("User-agent: *\nCrawl-delay: 1e99").delay == 60


@pytest.mark.parametrize("pattern, path, hit", [
    ("/a", "/abc", True), ("/a$", "/abc", False), ("/a$", "/a", True), ("/*.gif$", "/x.gif", True),
    ("/*.gif$", "/x.gif?y", False), ("/a*b*c", "/axxbyyc", True), ("/a*b*c", "/acb", False),
    ("*", "/", True), ("/ab*b$", "/ab", False), ("/a*a$", "/aa", True), ("/a*", "/a", True),
    ("/a$b", "/a$b", True), ("$", "/", False), ("/**x", "/x", True)])
def test_robots_patterns(pattern, path, hit):
    assert matches(pattern, path) == hit


def test_robots_patterns_do_not_backtrack():
    start = time.perf_counter()
    assert not matches("*a" * 5000 + "b", "/" + "a" * 2000)
    assert time.perf_counter() - start < 1


def test_robots_agrees_with_protego():
    protego = pytest.importorskip("protego")
    rng = random.Random(6)

    def path():
        return "/" + "".join(rng.choices(["a", "b", "/", "ab", "%41", "?", "=", "~", "%7E"],
                                         k=rng.randint(0, 5)))
    seen = set()
    for _ in range(4000):
        lines = []
        for _ in range(rng.randint(1, 3)):
            lines.append("User-agent: " + rng.choice(["*", "quarry", "other"]))
            for _ in range(rng.randint(1, 4)):
                rule = path()
                # protego ranks "/*" as "/", where the RFC counts every character
                if rng.random() < .4 and len(rule) > 2:
                    rule = rule[:2] + "*" + rule[2:]
                if rng.random() < .2:
                    rule += "$"
                lines.append(rng.choice(["Allow: ", "Disallow: "]) + rule)
        text = "\n".join(lines)
        ours, theirs = Robots(text), protego.Protego.parse(text)
        for _ in range(5):
            url = "http://example.com" + path()
            got = ours.allows(url)
            assert got == theirs.can_fetch(url, "quarry"), (text, url)
            seen.add(got)
    assert seen == {True, False}
