import http.client
import json
import re
import threading

import pytest

from quarry.cli import main
from quarry.index import Reader, Writer
from quarry.server import Engine, Server
from quarry.snippet import snippet
from quarry.spell import near, suggest

EVIL = '<script>alert(1)</script>"\'><img src=x onerror=alert(1)>'


@pytest.fixture
def index(tmp_path):
    with Writer(tmp_path) as w:
        w.add("http://a.example/1", "The asynchronous loop", "An asynchronous event loop runs tasks.")
        w.add("http://a.example/2", EVIL, f"dangerous {EVIL} words")
        w.add("javascript:alert(1)", "dangerous link", "dangerous")
        w.add("http://a.example/%E2%80%AEgnp", "override", "dangerous override \x1b[31m")
        for i in range(25):
            w.add(f"http://b.example/{i}", f"page {i}", "filler text about a connection")
        w.commit()
    return tmp_path


@pytest.fixture
def get(index):
    server = Server(("127.0.0.1", 0), Engine(index))
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def get(path, host=None, method="GET"):
        c = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
        c.request(method, path, headers={"Host": host} if host else {})
        r = c.getresponse()
        return r.status, r.read().decode(), r.headers
    get.server = server
    yield get
    server.shutdown()
    server.server_close()


def test_search_page(get):
    status, body, _ = get("/search?q=event+loop")
    assert status == 200 and 'href="http://a.example/1"' in body
    assert "<mark>event</mark> <mark>loop</mark>" in body
    assert "29 pages" in get("/")[1]


def test_nothing_from_a_page_or_query_becomes_markup(get):
    for path in ("/search?q=dangerous", "/search?q=%3Cscript%3Ealert(1)%3C/script%3E",
                 '/search?q="%20onfocus=alert(1)%20x="',
                 "/search?q=%22%3E%3Cimg%20src=x%20onerror=alert(1)%3E+dangeruos"):
        _, body, headers = get(path)
        tags = set(re.findall(r"<([a-z0-9]+)", body))
        assert not tags & {"script", "img"}, path
        assert not re.search(r"<[^>]*\son\w+\s*=", re.sub(r'"[^"]*"', '""', body))
        assert "javascript:" not in re.sub(r"<cite>.*?</cite>", "", body)
        assert "default-src 'none'" in headers["Content-Security-Policy"]
    assert "‮" not in get("/search?q=override")[1]


def test_paging(get):
    _, one, _ = get("/search?q=connections")
    assert "page=2" in one and "Previous" not in one
    _, three, _ = get("/search?q=connections&page=3")
    assert three.count("<article>") == 5 and "Next" not in three
    for page in ("0", "-1", "x", "9" * 50, "%C2%B2"):
        assert get(f"/search?q=filler&page={page}")[0] == 200


def test_api(get):
    r = json.loads(get("/api/search?q=asyncronous")[1])
    assert r["hits"] == [] and r["suggestion"] == "asynchronous"
    r = json.loads(get("/api/search?q=asynchronous")[1])
    assert r["hits"][0]["url"] == "http://a.example/1" and not r["more"]


def test_dns_rebinding(get):
    assert get("/", "evil.example")[0] == 403
    assert get("/", "evil.example:80")[0] == 403
    assert get("/", "localhost:1")[0] == get("/", "[::1]")[0] == 200


def test_odd_requests(get):
    assert get("/nope")[0] == 404 and get("/../../etc/passwd")[0] == 404
    assert get("/search?" + "&".join(f"a{i}=1" for i in range(50)))[0] == 400
    assert get("/search?q=" + "loop+" * 5000)[0] == 200
    assert get("/search?q=%00%ff%ed%a0%80")[0] == 200
    assert get("/", method="HEAD")[:2] == (200, "")
    assert get("/", method="POST")[0] == 501


def test_new_commits_show_up(get, index):
    assert json.loads(get("/api/search?q=newcomer")[1])["hits"] == []
    with Writer(index) as w:
        w.add("http://a.example/3", "newcomer", "x")
        w.commit()
    assert json.loads(get("/api/search?q=newcomer")[1])["hits"]


def test_errors_do_not_leak(get):
    get.server.engine.search = lambda *a: 1 / 0
    status, body, _ = get("/search?q=x")
    assert status == 500 and "division" not in body


def distance(a, b):
    d = [[i + j if not i or not j else 0 for j in range(len(b) + 1)] for i in range(len(a) + 1)]
    for i in range(1, len(a) + 1):
        for j in range(1, len(b) + 1):
            d[i][j] = min(d[i - 1][j] + 1, d[i][j - 1] + 1, d[i - 1][j - 1] + (a[i - 1] != b[j - 1]))
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                d[i][j] = min(d[i][j], d[i - 2][j - 2] + 1)
    return d[-1][-1]


def test_near_agrees_with_the_textbook():
    import random
    rng = random.Random(8)
    words = sorted({"".join(rng.choices("abcd", k=rng.randint(1, 7))) for _ in range(1500)})
    for _ in range(150):
        w = "".join(rng.choices("abcde", k=rng.randint(1, 7)))
        for limit in (1, 2):
            assert near(w, words, limit) == [(d, i) for i, x in enumerate(words)
                                             if (d := distance(w, x)) <= limit]


def test_suggest(index):
    r = Reader(index)
    assert suggest(r, '"asynchronuos loop" -xqzt') == '"asynchronous loop" -xqzt'
    assert suggest(r, "asynchronous loop") is None
    assert suggest(r, "zzzzzzzz") is None


def test_snippet():
    text = "Start. " + "filler words here. " * 50 + "The rare thing is common here. " + "tail " * 100
    pieces = snippet(text, {"rare": 5.0, "common": 1.0, "filler": .1})
    joined = "".join(t for t, _ in pieces)
    assert ("rare", True) in pieces and ("common", True) in pieces
    assert len(joined) < 300 and joined.startswith("…") and joined.endswith("…")
    # words counted for a window are inside what is shown
    text = "x " * 60 + "event" + " y" * 85 + " event loop" + " z" * 200
    assert ("loop", True) in snippet(text, {"event": 1.0, "loop": 1.0})
    assert snippet("short", {}) == [("short", False)]
    assert snippet("", {"a": 1}) == []


def test_cli(tmp_path, capsys):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "a.html").write_text("<title>Tea\x1b[31m</title><p>green tea leaves")
    (tmp_path / "docs" / "b.txt").write_text("black coffee")
    (tmp_path / "docs" / "c.png").write_bytes(b"tea")
    (tmp_path / "docs" / "d.txt").symlink_to("/etc/hosts")
    i = ["-i", str(tmp_path / "ix")]
    assert not main([*i, "add", str(tmp_path / "docs")])
    assert "2 files" in capsys.readouterr().out
    assert not main([*i, "search", "tea"])
    out = capsys.readouterr().out
    assert "a.html" in out and "\x1b" not in out and "b.txt" not in out
    assert not main([*i, "check"]) and not main([*i, "optimize"]) and not main([*i, "stats"])
    with pytest.raises(SystemExit):
        main(["-i", str(tmp_path / "none"), "search", "x"])
    next((tmp_path / "ix").glob("*.qry")).write_bytes(b"junk")
    assert main([*i, "check"]) == 1
