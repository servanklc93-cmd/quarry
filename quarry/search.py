"""BM25 ranking, and finding the best k pages without scoring all of them."""

import heapq
import math
from dataclasses import dataclass

from .codec import LENGTHS
from .segment import BODY, HOST, NO_DOC, TITLE
from .snippet import snippet

K1 = 1.2
B = 0.75
TITLE_BOOST = 2.0

# An upper bound and the score it bounds are added up in different orders, so they
# can differ in the last bits. Bounds get this much room.
SLACK = 1 + 1e-9


def idf(docs, df):
    return math.log(1 + (docs - df + 0.5) / (df + 0.5))


@dataclass
class Hit:
    url: str
    title: str
    score: float
    added: int
    snippet: list     # (text, highlighted?) pieces
    segment: int = 0
    doc: int = 0


class TermScorer:
    """One term in one field of one segment."""

    def __init__(self, postings, seg, field, weight, lengths):
        self.p = postings
        self.weight = weight
        self.norms = seg.norms[field]
        self.lengths = lengths
        self.doc = postings.doc
        # bounds use the highest tf and the shortest document, of a block or overall
        self.block_bounds = [self._bound(tf, n) for _, _, tf, n in postings.skips]
        self.bound = max(self.block_bounds)

    def _bound(self, tf, norm):
        return self.weight * tf / (tf + self.lengths[norm]) * SLACK

    def next(self):
        self.doc = self.p.next()
        return self.doc

    def seek(self, target):
        self.doc = self.p.seek(target)
        return self.doc

    def score(self):
        tf = self.p.tf()
        return self.weight * tf / (tf + self.lengths[self.norms[self.doc]])

    def block_bound(self, target):
        """(bound, last document it holds for) around target, without decoding"""
        p = self.p
        b = p.block
        if p.lasts[b] < target:
            b = bisect(p.lasts, target, b)
            if b == len(p.lasts):
                return 0.0, NO_DOC
        return self.block_bounds[b], p.lasts[b]


class PhraseScorer:
    """Terms at fixed distances from each other, in one field of one segment."""

    def __init__(self, parts, gaps, seg, field, weight, lengths):
        # the rarest term leads
        self.parts = sorted(zip(parts, gaps), key=lambda x: x[0].df)
        self.norms = seg.norms[field]
        self.weight = weight
        self.lengths = lengths
        self.bound = weight * SLACK
        self.tf = 0
        self.doc = self._settle(self.parts[0][0].doc)

    def _settle(self, doc):
        while doc != NO_DOC:
            for p, _ in self.parts:
                d = p.seek(doc)
                if d != doc:
                    doc = self.parts[0][0].seek(d) if d != NO_DOC else NO_DOC
                    break
            else:
                starts = None
                for p, gap in self.parts:
                    at = {x - gap for x in p.positions()}
                    starts = at if starts is None else starts & at
                    if not starts:
                        break
                if starts:
                    self.tf = len(starts)
                    return doc
                doc = self.parts[0][0].next()
        return NO_DOC

    def next(self):
        self.doc = self._settle(self.parts[0][0].next())
        return self.doc

    def seek(self, target):
        if self.doc < target:
            self.doc = self._settle(self.parts[0][0].seek(target))
        return self.doc

    def score(self):
        return self.weight * self.tf / (self.tf + self.lengths[self.norms[self.doc]])

    def block_bound(self, target):
        return self.bound, NO_DOC


class Union:
    """Documents in any of the scorers: a word in the title or in the body."""

    def __init__(self, scorers):
        self.scorers = scorers
        self.doc = min((s.doc for s in scorers), default=NO_DOC)

    def seek(self, target):
        self.doc = min((s.doc if s.doc >= target else s.seek(target)
                        for s in self.scorers), default=NO_DOC)
        return self.doc


def bisect(lasts, target, lo):
    hi = len(lasts)
    while lo < hi:
        mid = (lo + hi) // 2
        if lasts[mid] < target:
            lo = mid + 1
        else:
            hi = mid
    return lo


class TopK:
    def __init__(self, k):
        self.k = k
        self.heap = []
        self.threshold = 0.0   # a score must be above this to get in

    def add(self, score, seg, doc):
        if len(self.heap) < self.k:
            heapq.heappush(self.heap, (score, -seg, -doc))
        elif score > self.threshold:
            heapq.heapreplace(self.heap, (score, -seg, -doc))
        if len(self.heap) == self.k:
            self.threshold = self.heap[0][0]

    def ranked(self):
        return [(s, -seg, -doc) for s, seg, doc in sorted(self.heap, reverse=True)]


class Searcher:
    def __init__(self, reader, title_boost=TITLE_BOOST):
        self.reader = reader
        self.boost = {TITLE: title_boost, BODY: 1.0}
        self.lengths = {}
        for f in (TITLE, BODY):
            avg = reader.totals[f] / reader.max_docs if reader.totals[f] else 1.0
            self.lengths[f] = [K1 * (1 - B + B * n / avg) for n in LENGTHS]

    def search(self, query, k=10, offset=0, prune=True):
        """The hits offset..offset+k. prune=False scores every candidate; the
        result is the same, which is what the tests check."""
        ranked = self.rank(query, offset + k, prune)[offset:]
        out = []
        terms = {}
        for c in query.scored():
            for t in c.terms:
                terms[t] = max(self._term_idf(f, t) for f in (TITLE, BODY))
        for score, si, doc in ranked:
            url, title, text, added = self.reader.segments[si].doc(doc)
            out.append(Hit(url, title, score, added, snippet(text, terms), si, doc))
        return out

    def rank(self, query, k, prune=True):
        """[(score, segment, document)], best first"""
        top = TopK(k)
        if k <= 0 or not (query.must or query.should or query.sites):
            return []
        weights = {id(c): {f: self._weight(c, f) for f in (TITLE, BODY)}
                   for c in query.scored()}
        for i, seg in enumerate(self.reader.segments):
            self._search_segment(i, seg, query, weights, top, prune)
        return top.ranked()

    def _term_idf(self, field, term):
        df = self.reader.df(field + term.encode("utf-8", "surrogatepass"))
        return idf(self.reader.max_docs, df) if df else 0.0

    def _weight(self, clause, field):
        return self.boost[field] * (K1 + 1) * sum(
            self._term_idf(field, t) for t in clause.terms)

    def _scorer(self, seg, clause, field, weight):
        keys = [field + t.encode("utf-8", "surrogatepass") for t in clause.terms]
        parts = []
        for key in keys:
            p = seg.postings(key)
            if p is None:
                return None
            parts.append(p)
        if len(parts) == 1:
            return TermScorer(parts[0], seg, field, weight, self.lengths[field])
        s = PhraseScorer(parts, clause.gaps, seg, field, weight, self.lengths[field])
        return s if s.doc != NO_DOC else None

    def _clause(self, seg, clause, weights=None):
        return [s for f in (TITLE, BODY)
                if (s := self._scorer(seg, clause, f, weights[f] if weights else 1.0))]

    def _search_segment(self, si, seg, query, weights, top, prune):
        def hosts(names):
            return Union([p for h in names if (p := seg.postings(HOST + h.encode(
                "utf-8", "surrogatepass")))])

        must = [self._clause(seg, c, weights[id(c)]) for c in query.must]
        should = [s for c in query.should for s in self._clause(seg, c, weights[id(c)])]
        required = [Union(m) for m in must]
        if query.sites:
            required.append(hosts(query.sites))
        if any(u.doc == NO_DOC for u in required):
            return
        banned = [Union(self._clause(seg, c)) for c in query.exclude]
        if query.no_sites:
            banned.append(hosts(query.no_sites))
        deleted = self.reader.deleted[si]

        def rejected(doc):
            return doc in deleted or any(u.seek(doc) == doc for u in banned)

        scorers = [s for m in must for s in m] + should
        if required:
            # with +words present, plain words only add to the score; a bare site:
            # filter still needs one of them
            if should and not must:
                required.append(Union(should))
            elif query.should and not must:
                return
            self._all(si, required, scorers, rejected, top)
        elif scorers:
            (self._wand if prune else self._every)(si, scorers, rejected, top)

    @staticmethod
    def _score(scorers, doc):
        total = 0.0
        for s in scorers:
            if s.doc == doc:
                total += s.score()
        return total

    def _all(self, si, required, scorers, rejected, top):
        """Documents that every required clause matches."""
        doc = max(u.doc for u in required)
        while doc != NO_DOC:
            for u in required:
                d = u.seek(doc)
                if d != doc:
                    doc = d
                    break
            else:
                if not rejected(doc):
                    for s in scorers:
                        if s.doc < doc:
                            s.seek(doc)
                    top.add(self._score(scorers, doc), si, doc)
                doc += 1

    def _every(self, si, scorers, rejected, top):
        """The plain way: score every document with any of the terms."""
        while True:
            doc = min(s.doc for s in scorers)
            if doc == NO_DOC:
                return
            if not rejected(doc):
                top.add(self._score(scorers, doc), si, doc)
            for s in scorers:
                if s.doc == doc:
                    s.next()

    def _wand(self, si, scorers, rejected, top):
        """Block-max WAND (Ding and Suel, 2011).

        Keep the cursors sorted by document. Adding up the highest score each term
        can give, from the front, the first document where the sum passes the k-th
        best score is the next one that can matter: the cursors before it jump there.
        The same test with the bounds of single blocks then skips whole blocks."""
        order = sorted(scorers, key=lambda s: s.doc)
        while True:
            threshold = top.threshold
            full = len(top.heap) == top.k
            total = 0.0
            for pivot, s in enumerate(order):
                if s.doc == NO_DOC:
                    return
                total += s.bound
                if total > threshold or not full:
                    break
            else:
                return
            doc = s.doc
            while pivot + 1 < len(order) and order[pivot + 1].doc == doc:
                pivot += 1

            if full:
                total, until = 0.0, NO_DOC
                for s in order[:pivot + 1]:
                    bound, last = s.block_bound(doc)
                    total += bound
                    if last < until:
                        until = last
                if total <= threshold:
                    # nothing up to the end of the shortest block can make it
                    target = until + 1 if until != NO_DOC else NO_DOC
                    if pivot + 1 < len(order) and order[pivot + 1].doc < target:
                        target = order[pivot + 1].doc
                    for s in order[:pivot + 1]:
                        if s.doc < target:
                            s.seek(target)
                    order.sort(key=lambda s: s.doc)
                    continue

            if order[0].doc == doc:
                if not rejected(doc):
                    top.add(self._score(scorers, doc), si, doc)
                for s in order[:pivot + 1]:
                    s.next()
            else:
                for s in order[:pivot]:
                    if s.doc < doc:
                        s.seek(doc)
            order.sort(key=lambda s: s.doc)
