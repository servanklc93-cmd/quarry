"""The query language:

    words               pages with any of the words, the best match first
    "exact phrase"      the words next to each other, in this order
    +word               the page must have it
    -word  -"a phrase"  the page must not have it
    site:example.com    only this host and its subdomains
"""

import re
from dataclasses import dataclass, field

from .text import fold, term, tokens

MAX_QUERY = 1000   # characters
MAX_TERMS = 32

_PART = re.compile(r'([+-]?)(?:(site:)([^\s"]+)|"([^"]*)"?|([^\s"]+))', re.I)


@dataclass(eq=False)
class Clause:
    terms: list          # one term, or the terms of a phrase
    gaps: list           # position of every term relative to the first
    words: list = field(default_factory=list)   # as typed


@dataclass
class Query:
    should: list = field(default_factory=list)
    must: list = field(default_factory=list)
    exclude: list = field(default_factory=list)
    sites: list = field(default_factory=list)
    no_sites: list = field(default_factory=list)

    def scored(self):
        return self.must + self.should


def parse(text):
    q = Query()
    left = MAX_TERMS
    for sign, site, host, phrase, word in _PART.findall(text[:MAX_QUERY]):
        if site:
            host = re.sub(r"^https?://", "", host.lower()).split("/")[0].strip(".")
            if host and left:
                (q.no_sites if sign == "-" else q.sites).append(host)
                left -= 1
            continue
        toks = tokens(phrase or word)
        found = [(i, t, w) for i, w in enumerate(toks) if (t := term(w))][:left]
        if not found:
            continue
        left -= len(found)
        clause = Clause([t for _, t, _ in found], [i - found[0][0] for i, _, _ in found],
                        [fold(w) for _, _, w in found])
        # a word like wi-fi is two tokens, searched as a phrase
        into = q.exclude if sign == "-" else q.must if sign == "+" or phrase else q.should
        # typing a word twice does not make it count twice
        if not any(c.terms == clause.terms and c.gaps == clause.gaps for c in into):
            into.append(clause)
    return q
