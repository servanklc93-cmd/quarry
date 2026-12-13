"""robots.txt, as in RFC 9309."""

import re

MAX_SIZE = 512_000
MAX_DELAY = 60


class Robots:
    def __init__(self, text, agent="quarry"):
        self.rules = []      # (pattern, allowed?)
        self.delay = 0.0
        mine, other = None, None
        group, open_group = None, False   # groups that the next rules belong to
        for line in text[:MAX_SIZE].lstrip("﻿").splitlines():
            key, colon, value = line.partition("#")[0].partition(":")
            if not colon:
                continue
            key, value = key.strip().lower(), value.strip()
            if key == "user-agent":
                if not open_group:
                    group = []
                open_group = True
                name = re.match(r"[\w-]*", value)[0].lower()
                if name == agent:
                    mine = [] if mine is None else mine
                    group.append(mine)
                elif value.startswith("*"):
                    other = [] if other is None else other
                    group.append(other)
            elif key in ("allow", "disallow", "crawl-delay"):
                open_group = False
                for g in group or ():
                    g.append((key, value))
        for key, value in (mine if mine is not None else other) or ():
            if key == "crawl-delay":
                try:
                    delay = float(value)
                except ValueError:
                    continue
                if delay > 0:    # also false for nan
                    self.delay = min(delay, MAX_DELAY)
            elif value:
                self.rules.append((_canonical(value), key == "allow"))
        # the longest rule wins, and allow wins a tie
        self.rules.sort(key=lambda r: (-len(r[0]), not r[1]))

    def allows(self, url):
        path = _canonical(re.sub(r"^https?://[^/?#]*", "", url) or "/")
        for pattern, allowed in self.rules:
            if matches(pattern, path):
                return allowed
        return True


def _canonical(path):
    """%7E and ~ are the same, and so are é and %C3%A9."""
    path = "".join(c if c.isascii() else "".join(f"%{b:02X}" for b in
                                                 c.encode("utf-8", "replace")) for c in path)

    def unescape(m):
        c = chr(int(m[1], 16))
        return c if c.isascii() and (c.isalnum() or c in "-._~") else m[0].upper()
    return re.sub("%([0-9a-fA-F]{2})", unescape, path)


def matches(pattern, path):
    """* is any run of characters, $ at the end is the end of the path. Taking the
    first place each piece fits is enough, so there is no backtracking to exploit."""
    end = pattern.endswith("$")
    pieces = pattern[:-1].split("*") if end else pattern.split("*")
    if not path.startswith(pieces[0]):
        return False
    at = len(pieces[0])
    if len(pieces) == 1:
        return not end or at == len(path)
    for piece in pieces[1:-1]:
        at = path.find(piece, at)
        if at < 0:
            return False
        at += len(piece)
    last = pieces[-1]
    if end:
        return len(path) - len(last) >= at and path.endswith(last)
    return path.find(last, at) >= 0
