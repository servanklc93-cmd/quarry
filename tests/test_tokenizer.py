import random
import time

import pytest

from quarry.html import Page
from quarry.tokenizer import RAW, RCDATA, tokenize


def ours(s):
    out = []
    for kind, value, attrs in tokenize(s):
        if kind == "text" and out and out[-1][0] == "text":
            out[-1] = ("text", out[-1][1] + value, None)
        else:
            out.append((kind, value, attrs))
    return out


def reference(s):
    from html5lib._tokenizer import HTMLTokenizer
    from html5lib.constants import tokenTypes as T
    t = HTMLTokenizer(s)
    out = []
    for token in t:
        kind = token["type"]
        if kind in (T["Characters"], T["SpaceCharacters"]):
            if out and out[-1][0] == "text":
                out[-1] = ("text", out[-1][1] + token["data"], None)
            else:
                out.append(("text", token["data"], None))
        elif kind in (T["StartTag"], T["EmptyTag"]):
            name = token["name"]
            out.append(("start", name, dict(token["data"])))
            # normally the tree builder does this
            if name in RAW:
                t.state = t.rawtextState
            elif name in RCDATA:
                t.state = t.rcdataState
        elif kind == T["EndTag"]:
            out.append(("end", token["name"], None))
    return out


PIECES = ["<", "</", ">", "/>", "/", "=", "'", '"', " ", "\n", "a", "b", "<a", "<b ", "</a>",
          "<!--", "-->", "--!>", "--", "-", "!", "<!", "?", "<?", "<title>", "</title>",
          "</title", "<script>", "</script>", "</SCRIPT >", "href", "x=1", "&amp;", "&", "&lt",
          "&#65;", "&#x41", "é", "<p>", "A='q'", 'B="r"', "<i/>", "<textarea>", "</textarea>",
          "&copy", "&notit;", "x='&lt", "x=?a&copy"]


def test_agrees_with_html5lib():
    pytest.importorskip("html5lib")
    rng = random.Random(1)
    for _ in range(20000):
        s = "".join(rng.choices(PIECES, k=rng.randint(1, 10)))
        assert ours(s) == reference(s), s


def test_parameters_that_look_like_entities():
    p = Page("http://x/", '<a href="/?a=1&copy=2&lt=3&amp;b=4&copyx=5">')
    assert p.links == ["http://x/?a=1&copy=2&lt=3&b=4&copyx=5"]


@pytest.mark.parametrize("piece", [
    "<", "<a ", "<!--", "<![", "<p>", "&", "&#", "&#1", "</", "<a href=", "<script>", "<nav>",
    "<a b='", "<?", "<!DOCTYPE ", "x=", "<title>", '<a href="/x">', "<svg/>", "&amp;", " ",
    "a=", "/", "\n", "<a x='&", "&a", "--", "<title></title", "<script></script ", "9"])
def test_hostile_html_is_linear(piece):
    """html.parser in Python 3.12.7 needs minutes for some of these."""
    start = time.process_time()
    Page("http://x/", piece * (1_000_000 // len(piece)))
    Page("http://x/", "<a " + piece * (1_000_000 // len(piece)))
    Page("http://x/", "&#" + piece * (1_000_000 // len(piece)) + "<p>")
    assert time.process_time() - start < 10
