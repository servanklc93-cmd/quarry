"""A segment: one immutable file that holds a complete inverted index.

    magic
    postings     for every term: a skip table, then blocks of up to 128 documents
    dictionary   the terms in order, front-coded in groups of 32
    group index  the first term of every group, so a lookup reads one group
    lengths      one byte per document for the title and one for the body
    documents    url, title and text of every document, compressed
    offsets      where each document record starts
    meta         JSON: the positions of the sections above, counts and checksums
    trailer      position, length and CRC of meta, magic

Terms carry a one-byte field prefix, see FIELDS.
"""

import json
import mmap
import os
import struct
import zlib
from array import array
from bisect import bisect_left, bisect_right
from itertools import accumulate

from .codec import BLOCK, CorruptIndex, get_varint, pack, put_varint, unpack

MAGIC = b"QUARRY1\n"
TRAILER = struct.Struct("<QII8s")
SKIP = struct.Struct("<IIIB")  # last document, block offset, highest tf, shortest length
GROUP = 32
NO_DOC = 0xFFFFFFFF

TITLE, BODY = b"t", b"b"    # scored fields, with positions
WORD = b"w"                 # words as written, for spelling; document counts only
HOST, URL = b"h", b"u"      # filters


class SegmentWriter:
    """Writes terms (in order), then documents, then the footer."""

    def __init__(self, path):
        self.path = path
        self.f = open(path, "wb")
        self.crc = 0
        self.pos = 0
        self.groups = []
        self.dictionary = bytearray()
        self.count = 0
        self.last = b""
        self.norms = {}
        self.write(MAGIC)

    def write(self, data):
        self.f.write(data)
        self.crc = zlib.crc32(data, self.crc)
        self.pos += len(data)

    def add_term(self, term, df, docs=None, tfs=None, positions=None, norms=None):
        """positions holds those of all documents one after another, tfs[i] for
        docs[i]. Without docs only the document count is kept."""
        if self.count % GROUP == 0:
            self.groups.append((term, len(self.dictionary)))
            shared = 0
        else:
            shared = len(os.path.commonprefix((self.last, term)))
        d = self.dictionary
        put_varint(d, shared)
        put_varint(d, len(term) - shared)
        d += term[shared:]
        put_varint(d, df)
        put_varint(d, self.pos if docs else 0)
        self.last = term
        self.count += 1
        if docs:
            self._postings(docs, tfs, positions, norms)

    def _postings(self, docs, tfs, positions, norms):
        skips, body = bytearray(), bytearray()
        prev, at = -1, 0
        for i in range(0, len(docs), BLOCK):
            bd, bt = docs[i:i + BLOCK], tfs[i:i + BLOCK]
            gaps = []
            for d in bd:
                gaps.append(d - prev - 1)
                prev = d
            skips += SKIP.pack(prev, len(body), max(bt),
                               min(norms[d] for d in bd) if norms else 0)
            cd, pd = pack(gaps)
            ct, pt = pack([t - 1 for t in bt])
            cp, pp = 0, b""
            if positions is not None:
                deltas = []
                for t in bt:
                    p = 0
                    for x in positions[at:at + t]:
                        deltas.append(x - p)
                        p = x
                    at += t
                cp, pp = pack(deltas)
            body.append(cd | ct << 2 | cp << 4)
            body += pd
            body += pt
            body += pp
        self.write(skips)
        self.write(body)

    def finish(self, docs, norms, totals):
        """docs: an iterable of compressed document records."""
        meta = {"terms": self.count, "totals": totals}
        meta["dictionary"] = self.pos
        self.write(self.dictionary)
        index = bytearray()
        for term, off in self.groups:
            put_varint(index, len(term))
            index += term
            put_varint(index, off)
        meta["groups"] = [self.pos, len(self.groups)]
        self.write(index)
        meta["norms"] = self.pos
        self.write(bytes(norms[TITLE]))
        self.write(bytes(norms[BODY]))
        meta["records"] = self.pos
        offsets = bytearray(struct.pack("<Q", self.pos))
        n = 0
        for rec in docs:
            self.write(rec)
            offsets += struct.pack("<Q", self.pos)
            n += 1
        meta["docs"] = n
        meta["offsets"] = self.pos
        self.write(offsets)
        meta["crc"] = self.crc
        data = json.dumps(meta, separators=(",", ":")).encode()
        self.f.write(data)
        self.f.write(TRAILER.pack(self.pos, len(data), zlib.crc32(data), MAGIC))
        self.f.flush()
        os.fsync(self.f.fileno())
        self.f.close()

    def abort(self):
        self.f.close()
        if os.path.exists(self.path):
            os.unlink(self.path)


def encode_doc(url, title, text, added):
    return zlib.compress(json.dumps([url, title, text, added], ensure_ascii=False)
                         .encode("utf-8", "surrogatepass"), 6)


class Segment:
    def __init__(self, path):
        self.path = path
        try:
            with open(path, "rb") as f:
                self.buf = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
        except ValueError:
            raise CorruptIndex(f"{path}: empty file") from None
        try:
            self._open()
        except (struct.error, IndexError, KeyError, TypeError, ValueError,
                zlib.error, CorruptIndex) as e:
            raise CorruptIndex(f"{path}: {e}") from None

    def _open(self):
        buf = self.buf
        if len(buf) < len(MAGIC) + TRAILER.size or buf[:8] != MAGIC:
            raise CorruptIndex("not a quarry segment")
        pos, size, crc, magic = TRAILER.unpack(buf[-TRAILER.size:])
        data = buf[pos:pos + size]
        if magic != MAGIC or pos + size + TRAILER.size != len(buf) or zlib.crc32(data) != crc:
            raise CorruptIndex("truncated or damaged footer")
        self.meta = m = json.loads(data)
        self.docs = m["docs"]
        self.totals = {TITLE: m["totals"][0], BODY: m["totals"][1]}
        self.group_terms, self.group_offsets = [], []
        at, count = m["groups"]
        for _ in range(count):
            n, at = get_varint(buf, at)
            self.group_terms.append(buf[at:at + n])
            off, at = get_varint(buf, at + n)
            self.group_offsets.append(off)
        at = m["norms"]
        self.norms = {TITLE: buf[at:at + self.docs],
                      BODY: buf[at + self.docs:at + 2 * self.docs]}

    def _group(self, g):
        """The entries of one dictionary group: (term, df, postings offset)"""
        buf = self.buf
        at = self.meta["dictionary"] + self.group_offsets[g]
        term = b""
        for _ in range(min(GROUP, self.meta["terms"] - g * GROUP)):
            shared, at = get_varint(buf, at)
            n, at = get_varint(buf, at)
            term = term[:shared] + buf[at:at + n]
            df, at = get_varint(buf, at + n)
            off, at = get_varint(buf, at)
            yield term, df, off

    def lookup(self, term):
        """(df, postings offset), or None"""
        g = bisect_right(self.group_terms, term) - 1
        if g < 0:
            return None
        for t, df, off in self._group(g):
            if t == term:
                return df, off
            if t > term:
                break
        return None

    def terms(self, prefix=b""):
        g = max(bisect_left(self.group_terms, prefix) - 1, 0)
        for g in range(g, len(self.group_terms)):
            for entry in self._group(g):
                if entry[0] >= prefix:
                    if not entry[0].startswith(prefix):
                        return
                    yield entry

    def postings(self, term):
        found = self.lookup(term)
        return Postings(self, *found) if found and found[1] else None

    def record(self, doc):
        at = self.meta["offsets"] + 8 * doc
        start, end = struct.unpack("<QQ", self.buf[at:at + 16])
        return self.buf[start:end]

    def doc(self, doc):
        try:
            return json.loads(zlib.decompress(self.record(doc)).decode("utf-8", "surrogatepass"))
        except (zlib.error, ValueError, struct.error) as e:
            raise CorruptIndex(f"{self.path}: document {doc}: {e}") from None

    def verify(self):
        """Read everything. Raises CorruptIndex on the first problem."""
        pos = TRAILER.unpack(self.buf[-TRAILER.size:])[0]
        crc = 0
        for at in range(0, pos, 1 << 20):
            crc = zlib.crc32(self.buf[at:min(at + (1 << 20), pos)], crc)
        if crc != self.meta["crc"]:
            raise CorruptIndex(f"{self.path}: checksum mismatch")
        last = None
        for term, df, off in self.terms():
            if last is not None and term <= last:
                raise CorruptIndex(f"{self.path}: dictionary out of order at {term!r}")
            last = term
            if off:
                docs, _, _ = Postings(self, df, off).read_all()
                if len(docs) != df or docs[-1] >= self.docs:
                    raise CorruptIndex(f"{self.path}: bad postings for {term!r}")
        for d in range(self.docs):
            self.doc(d)

    def close(self):
        self.buf.close()


class Postings:
    """A cursor over the documents of one term."""

    __slots__ = ("buf", "df", "start", "skips", "lasts", "block", "docs", "tfs",
                 "i", "doc", "_rest", "_starts", "_positions")

    def __init__(self, seg, df, off):
        self.buf = seg.buf
        self.df = df
        n = (df + BLOCK - 1) // BLOCK
        self.start = off + n * SKIP.size
        self.skips = list(SKIP.iter_unpack(self.buf[off:self.start]))
        self.lasts = [s[0] for s in self.skips]
        self._load(0)

    def _load(self, b):
        self.block = b
        buf = self.buf
        at = self.start + self.skips[b][1]
        codes = buf[at]
        count = min(BLOCK, self.df - b * BLOCK)
        gaps, at = unpack(buf, at + 1, codes & 3, count)
        # gaps are stored minus one, so the running sum needs the index added back
        base = self.lasts[b - 1] + 1 if b else 0
        self.docs = [base + i + s for i, s in enumerate(accumulate(gaps))]
        self.tfs, at = unpack(buf, at, codes >> 2 & 3, count)  # minus one
        self._rest = at, codes >> 4 & 3
        self._positions = None
        self.i = 0
        self.doc = self.docs[0]

    def tf(self):
        return self.tfs[self.i] + 1

    def next(self):
        i = self.i = self.i + 1
        if i < len(self.docs):
            self.doc = self.docs[i]
        elif self.block + 1 < len(self.skips):
            self._load(self.block + 1)
        else:
            self.doc = NO_DOC
        return self.doc

    def seek(self, target):
        """Move to the first document >= target."""
        if self.doc >= target:
            return self.doc
        if self.lasts[self.block] < target:
            b = bisect_left(self.lasts, target, self.block + 1)
            if b == len(self.lasts):
                self.doc = NO_DOC
                self.i = len(self.docs)
                self.block = b - 1
                return NO_DOC
            self._load(b)
            if self.doc >= target:
                return self.doc
        self.i = bisect_left(self.docs, target, self.i)
        self.doc = self.docs[self.i]
        return self.doc

    def positions(self):
        """Word positions in the current document."""
        if self._positions is None:
            self._starts = list(accumulate((t + 1 for t in self.tfs), initial=0))
            at, code = self._rest
            self._positions, _ = unpack(self.buf, at, code, self._starts[-1])
        a, b = self._starts[self.i], self._starts[self.i + 1]
        return list(accumulate(self._positions[a:b]))

    def read_all(self, positions=False):
        """(docs, tfs, positions one after another)"""
        docs, tfs, pos = array("I"), array("I"), array("I")
        for b in range(len(self.skips)):
            if b != self.block or self.i:
                self._load(b)
            docs.extend(self.docs)
            tfs.extend(t + 1 for t in self.tfs)
            if positions:
                for self.i in range(len(self.docs)):
                    pos.extend(self.positions())
        return docs, tfs, pos
