"""HTML to a stream of tags and text, after the rules browsers follow.

The standard library has html.parser, but in many Python releases a page made of
"<a <a <a" keeps it busy for minutes. Here every step either moves forward over what
it looked at or ends the page, so the time is linear in the size, whatever comes in.
"""

import html
import re
from html.entities import html5

# elements whose content is not markup
RAW = {"script", "style", "iframe", "noembed", "noframes", "xmp"}
RCDATA = {"title", "textarea"}       # the same, but &amp; means &
MAX_ATTRIBUTES = 200

_NAME = re.compile(r"[^\s/>]+")
_GAP = re.compile(r"[\s/]+")
_ATTR = re.compile(r"=?[^\s/>=]*")
_EQUALS = re.compile(r"\s*=\s*")
_BARE = re.compile(r"[^\s>]+")
_COMMENT_END = re.compile(r"--!?>")
_CLOSE = {t: re.compile(rf"</{t}(?=[\s/>])", re.I) for t in RAW | RCDATA}


def unescape(s):
    if "&" not in s:
        return s
    try:
        return html.unescape(s)
    except ValueError:     # &#999... with thousands of digits
        return s


_REFERENCE = re.compile(r"&(?:#[xX]?[0-9a-fA-F]+;?|[a-zA-Z][a-zA-Z0-9]*;?)")


def _unescape_value(s):
    """In attributes &copy without its semicolon only counts when no = or letter
    follows: ?a=1&copy=2 is an address with a parameter called copy."""
    def one(m):
        ref = m[0]
        if ref[1] != "#" and (ref[1:] not in html5 or
                              ref[-1] != ";" and s[m.end():m.end() + 1] == "="):
            return ref
        return unescape(ref)
    return _REFERENCE.sub(one, s) if "&" in s else s


def tokenize(s):
    """Yields ("text", str, None), ("start", name, {attribute: value}) and
    ("end", name, None)."""
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    at, n = 0, len(s)
    text = 0       # where the text that is not reported yet begins
    while True:
        lt = s.find("<", at)
        if lt < 0 or lt + 1 >= n:
            break
        c = s[lt + 1]
        closing = c == "/"
        first = s[lt + 2:lt + 3] if closing else c
        if not (first.isascii() and first.isalpha()):
            if c not in "!?/" or closing and not first:
                at = lt + 1       # a lone < is text
                continue
            if lt > text:
                yield "text", unescape(s[text:lt]), None
            at = text = _skip_comment(s, lt)
            if at < 0:
                return
            continue
        if lt > text:
            yield "text", unescape(s[text:lt]), None
        m = _NAME.match(s, lt + 1 + closing)
        name = m[0].lower()
        attrs, at = _attributes(s, m.end())
        if at < 0:
            return                # the page ends inside a tag
        text = at
        if closing:
            yield "end", name, None
            continue
        yield "start", name, attrs
        if s[at - 2] == "/" and name in ("svg", "math"):
            yield "end", name, None     # the slash means nothing on HTML elements
        if name in _CLOSE:
            m = _CLOSE[name].search(s, at)
            end = m.start() if m else n
            if end > at:
                yield "text", s[at:end] if name in RAW else unescape(s[at:end]), None
            if not m:
                return
            at = text = end
    if text < n:
        yield "text", unescape(s[text:]), None


def _skip_comment(s, lt):
    """The offset after the comment, declaration or <?thing?> at lt, or -1."""
    if s.startswith("<!--", lt):
        if s.startswith(("<!-->", "<!--->"), lt):
            return s.index(">", lt) + 1
        m = _COMMENT_END.search(s, lt + 4)
        return m.end() if m else -1
    end = s.find(">", lt)
    return end + 1 if end >= 0 else -1


def _attributes(s, at):
    """(attributes, offset after the >), the offset is -1 if there is none."""
    attrs, n = {}, len(s)
    while True:
        if m := _GAP.match(s, at):
            at = m.end()
        if at >= n:
            return attrs, -1
        if s[at] == ">":
            return attrs, at + 1
        m = _ATTR.match(s, at)
        name, at = m[0].lower(), m.end()
        value = ""
        if m := _EQUALS.match(s, at):
            at = m.end()
            if at >= n:
                return attrs, -1
            quote = s[at]
            if quote in "\"'":
                end = s.find(quote, at + 1)
                if end < 0:
                    return attrs, -1
                value, at = s[at + 1:end], end + 1
            elif m := _BARE.match(s, at):
                value, at = m[0], m.end()
        if name not in attrs and len(attrs) < MAX_ATTRIBUTES:
            attrs[name] = _unescape_value(value)
