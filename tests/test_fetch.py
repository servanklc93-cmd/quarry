import socket
import threading
import time
import tracemalloc

import pytest

from quarry import fetch as module
from quarry.fetch import FetchError, fetch, is_public


@pytest.mark.parametrize("ip", [
    "127.0.0.1", "10.1.2.3", "172.16.0.1", "192.168.1.1", "169.254.169.254", "0.0.0.0",
    "100.64.0.1", "224.0.0.1", "255.255.255.255", "198.18.0.1", "192.0.2.1", "240.0.0.1",
    "::1", "::", "fe80::1", "fe80::1%en0", "fc00::1", "ff02::1", "::ffff:127.0.0.1",
    "::ffff:10.0.0.1", "64:ff9b::7f00:1", "64:ff9b::a9fe:a9fe", "2002:7f00:1::",
    "2002:a00:1::", "2001:db8::1", "::127.0.0.1"])
def test_addresses_that_are_not_public(ip):
    assert not is_public(ip)


@pytest.mark.parametrize("ip", ["1.1.1.1", "8.8.8.8", "2606:4700:4700::1111",
                                "64:ff9b::808:808", "::ffff:8.8.8.8"])
def test_public_addresses(ip):
    assert is_public(ip)


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "2130706433", "0x7f.1", "[::1]",
                                  "0", "127.1", "[::ffff:127.0.0.1]"])
def test_private_hosts_are_refused_however_they_are_spelled(site, host):
    port = site.url.rsplit(":", 1)[1]
    with pytest.raises(FetchError):
        fetch(f"http://{host}:{port}/")
    assert not site.requests


def test_connects_to_the_address_that_was_checked(site, monkeypatch):
    """DNS rebinding: the second answer points at a private address."""
    port = int(site.url.rsplit(":", 1)[1])
    answers = [("93.184.215.14", port), ("127.0.0.1", port)]
    asked, connected = [], []

    def resolve(*a, **k):
        asked.append(a)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", answers[len(asked) - 1])]

    class Socket(socket.socket):
        def connect(self, address):
            connected.append(address)
            raise OSError("stop here")

    monkeypatch.setattr(module.socket, "getaddrinfo", resolve)
    monkeypatch.setattr(module.socket, "socket", Socket)
    with pytest.raises(FetchError):
        fetch(f"http://rebind.example:{port}/")
    assert len(asked) == 1 and connected == [("93.184.215.14", port)]


def get(site, path="/", **k):
    return fetch(site.url + path, allow_private=True, **k)


def test_plain(site):
    site.pages["/"] = "hello"
    r = get(site)
    assert (r.status, r.body, r.charset, r.content_type) == (200, b"hello", "utf-8", "text/html")
    assert "quarry" in site.requests[0][2]["User-Agent"]


def test_gzip_bomb(site, bomb):
    site.pages["/"] = (200, {"Content-Encoding": "gzip"}, bomb)
    tracemalloc.start()
    r = get(site, max_body=1000)
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    assert r.body == bytes(1000) and r.truncated
    assert peak < 5_000_000


def test_unknown_encoding(site):
    site.pages["/"] = (200, {"Content-Encoding": "br"}, b"xx")
    with pytest.raises(FetchError):
        get(site)


def test_endless_body(site):
    def endless(h):
        h.wfile.write(b"HTTP/1.0 200 OK\r\nContent-Type: text/html\r\n\r\n")
        while True:
            h.wfile.write(b"x" * 65536)
    site.pages["/"] = endless
    r = get(site, max_body=100_000)
    assert len(r.body) == 100_000 and r.truncated


@pytest.mark.parametrize("first", [b"", b"HTTP/1.0 200 OK\r\n\r\n"])
def test_slow_drip_is_cut_off(site, first):
    """One byte at a time never hits the read timeout."""
    stop = threading.Event()

    def drip(h):
        h.wfile.write(first)
        while not stop.wait(0.05):
            h.wfile.write(b"H")
            h.wfile.flush()
    site.pages["/"] = drip
    start = time.monotonic()
    with pytest.raises(FetchError, match="too long"):
        get(site, deadline=1)
    stop.set()
    assert time.monotonic() - start < 3


@pytest.mark.parametrize("answer", [
    b"", b"garbage\r\n\r\n", b"HTTP/1.1 abc\r\n\r\n", b"HTTP/1.1 200 OK\r\n" + b"A: b\r\n" * 5000,
    b"HTTP/1.1 200 OK\r\nX: " + b"a" * 100_000,
    b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nzz\r\nhi",
    b"HTTP/1.1 200 OK\r\nContent-Encoding: gzip\r\n\r\nnot gzip"])
def test_broken_answers(site, answer):
    site.pages["/"] = lambda h: h.wfile.write(answer) and None
    with pytest.raises(FetchError):
        get(site, deadline=5)


def test_header_injection_is_impossible(site):
    with pytest.raises(FetchError):
        get(site, "/", headers={"If-None-Match": 'x"\r\nX-Evil: 1'})
    assert not any("X-Evil" in r[2] for r in site.requests)
