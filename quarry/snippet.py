"""The piece of a page shown under its title, with the matched words marked."""

import re

from .text import term, words

LENGTH = 240   # characters
LEAD = 60      # of these, at most so many before the first match


def snippet(text, terms, length=LENGTH):
    """[(text, highlighted?)]. terms: {term: weight}. Picks the window with the
    rarest and most different query words in it."""
    spans = words(text)
    hits = []
    for i, (a, b) in enumerate(spans):
        t = term(text[a:b])
        if t in terms:
            hits.append((a, b, t))
    if not hits:
        cut = text[:length]
        return [(_clean(cut) + ("…" if len(text) > length else ""), False)] if cut else []

    best, best_score = 0, -1.0
    inside = {}
    lo = 0
    for hi, (_, end, t) in enumerate(hits):
        inside[t] = inside.get(t, 0) + 1
        while end - hits[lo][0] > length - LEAD and lo < hi:
            old = hits[lo][2]
            inside[old] -= 1
            if not inside[old]:
                del inside[old]
            lo += 1
        score = sum(terms[x] for x in inside) + 0.01 * (hi - lo)
        if score > best_score:
            best, best_score = lo, score

    # some words before the first match, from the start of a sentence if one is near
    first = hits[best][0]
    start = max(0, first - LEAD)
    if start:
        m = list(re.finditer(r"[.!?]\s+|\n", text[start:first]))
        if m:
            start += m[-1].end()
        else:
            space = text.find(" ", start, first)
            start = space + 1 if space >= 0 else first
    end = start + length
    if end < len(text):
        space = text.rfind(" ", start, end)
        if space > hits[best][1]:
            end = space

    out = [("…", False)] if start else []
    at = start
    for a, b, _ in hits[best:]:
        if b > end:
            break
        if a > at:
            out.append((_clean(text[at:a]), False))
        out.append((text[a:b], True))
        at = b
    out.append((_clean(text[at:end]) + ("…" if end < len(text) else ""), False))
    return [p for p in out if p[0]]


def _clean(s):
    return re.sub(r"\s+", " ", s)
