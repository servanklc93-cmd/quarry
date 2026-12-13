"""HTML to title, text and links."""

import codecs
import re

from .tokenizer import tokenize
from .url import join

SKIP = {"script", "style", "template", "svg", "math", "iframe", "object", "select",
        "textarea", "button", "noscript"}
# menus repeat on every page of a site and would match every query
BOILERPLATE = {"nav", "footer", "aside"}
INLINE = {"a", "abbr", "b", "bdi", "bdo", "cite", "code", "data", "del", "dfn", "em",
          "font", "i", "ins", "kbd", "mark", "q", "s", "samp", "small", "span", "strong",
          "sub", "sup", "time", "tt", "u", "var", "wbr"}
MAX_LINKS = 2000

# Python codecs that are no web encodings; some take quadratic time to decode
_BAD_CODECS = {"idna", "punycode", "unicode-escape", "raw-unicode-escape", "utf-7",
               "undefined"}
_META_CHARSET = re.compile(rb"<meta[^>]{0,200}?charset\s*=\s*[\"']?\s*([\w.:-]{1,40})", re.I)


def decode(data, charset=None):
    """Bytes to text: byte order mark, then the HTTP header, then <meta>, then UTF-8,
    then Windows-1252, which can decode anything."""
    for bom, name in ((codecs.BOM_UTF8, "utf-8"), (codecs.BOM_UTF16_LE, "utf-16-le"),
                      (codecs.BOM_UTF16_BE, "utf-16-be")):
        if data.startswith(bom):
            return data[len(bom):].decode(name, "replace")
    if not charset and (m := _META_CHARSET.search(data[:4096])):
        charset = m[1].decode("ascii")
        if charset.lower().startswith("utf-16"):
            charset = "utf-8"   # it was readable as ASCII, so it is not UTF-16
    if charset:
        try:
            name = codecs.lookup(charset.strip("\"' ")).name.replace("_", "-")
            if name not in _BAD_CODECS:
                if name in ("iso8859-1", "ascii"):
                    name = "cp1252"  # what browsers do
                return data.decode(name, "replace")
        except (LookupError, ValueError):
            pass
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("cp1252", "replace")


class Page:
    def __init__(self, url, html):
        self.url = self.base = url
        self.title = ""
        self.links = []
        self.canonical = None
        self.noindex = self.nofollow = False
        self._text, self._title, self._h1 = [], [], []
        self._skip = []      # open elements whose text is dropped
        self._in_title = self._in_h1 = False
        self._hrefs, self._seen = set(), set()   # links as written, and resolved
        for kind, value, attrs in tokenize(html):
            if kind == "text":
                self._data(value)
            elif kind == "start":
                self._start(value, attrs)
            else:
                self._end(value)
        self.text = _tidy("".join(self._text))
        self.title = (_line(self._title) or _line(self._h1))[:300]

    def _link(self, href):
        if href in self._hrefs or len(self.links) >= MAX_LINKS:
            return
        self._hrefs.add(href)
        url = join(self.base, href)
        if url and url not in self._seen:
            self._seen.add(url)
            self.links.append(url)

    def _start(self, tag, attrs):
        if (tag in SKIP or tag in BOILERPLATE
                or tag in ("div", "ul") and attrs.get("role") in ("navigation", "search")
                # count the <div>s inside, to know which </div> ends it
                or self._skip and tag == self._skip[-1]):
            if len(self._skip) < 100:
                self._skip.append(tag)
        elif tag not in INLINE:
            self._text.append("\n")
        if tag == "title":
            self._in_title = not self._title and not self._skip
        elif tag == "h1":
            self._in_h1 = not self._h1
        elif tag in ("a", "area", "link", "meta", "base", "img"):
            self._attributes(tag, attrs)

    def _attributes(self, tag, a):
        rel = a.get("rel", "").lower().split()
        if tag in ("a", "area"):
            # links in menus count, text in menus does not
            if "href" in a and "nofollow" not in rel:
                self._link(a["href"])
        elif tag == "link":
            if "canonical" in rel and "href" in a and not self.canonical:
                self.canonical = join(self.base, a["href"])
        elif tag == "base":
            if "href" in a and self.base == self.url:
                self.base = join(self.url, a["href"]) or self.url
        elif tag == "meta":
            if a.get("name", "").lower() in ("robots", "quarry"):
                self.directives(a.get("content", ""))
        elif a.get("alt") and not self._skip:
            self._text.append(f" {a['alt']} ")

    def directives(self, value):
        """From <meta name=robots> or the X-Robots-Tag header."""
        words = {w.strip() for w in value.lower().split(",")}
        self.noindex |= bool(words & {"noindex", "none"})
        self.nofollow |= bool(words & {"nofollow", "none"})

    def _end(self, tag):
        if tag in self._skip:
            while self._skip.pop() != tag:
                pass
        elif tag not in INLINE:
            self._text.append("\n")
        if tag == "title":
            self._in_title = False
        elif tag == "h1":
            self._in_h1 = False

    def _data(self, data):
        if self._in_title:
            self._title.append(data)
        elif not self._skip:
            self._text.append(data)
            if self._in_h1:
                self._h1.append(data)


def _line(parts):
    return " ".join("".join(parts).split())


def _tidy(text):
    # documentation sites put a ¶ to link to next to every heading
    lines = (" ".join(line.split()) for line in text.replace("\u00b6", "").split("\n"))
    return "\n".join(line for line in lines if line)
