"""The index: a directory of segments and a manifest that says which are live.

A commit writes a new segment, then swaps the manifest with one rename, so a crash
leaves either the old index or the new one. Documents are never changed in place: a
new version of a page marks the old one deleted, and a merge drops it for good.
"""

import contextlib
import fcntl
import heapq
import json
import os
import re
import threading
import time
from array import array
from collections import Counter

from .codec import CorruptIndex, length_to_byte
from .segment import (BODY, HOST, TITLE, URL, WORD, Postings, Segment, SegmentWriter,
                      encode_doc)
from .text import fold, term, tokens

MANIFEST = "manifest.json"
MAX_TEXT = 400_000       # characters of a page that are indexed and stored
FLUSH = 2_000_000        # word occurrences held in memory before a segment is written
MERGE = 8                # this many segments of similar size become one

_SEGMENT_NAME = re.compile(r"seg-\d{6,12}\.qry")


class IndexLocked(Exception):
    pass


def host_suffixes(url):
    """docs.python.org is found by site:docs.python.org, site:python.org, site:org"""
    m = re.match(r"https?://(\[[^\]]+\]|[^/:?#]+)", url)
    if not m:
        return []
    host = m[1]
    if host[0] == "[" or host.replace(".", "").isdigit():
        return [host]
    parts = host.split(".")
    return [".".join(parts[i:]) for i in range(len(parts))]


def _read_manifest(path):
    try:
        with open(os.path.join(path, MANIFEST), encoding="utf-8") as f:
            m = json.load(f)
    except FileNotFoundError:
        return {"version": 1, "next": 1, "segments": []}
    except ValueError as e:
        raise CorruptIndex(f"{path}: damaged manifest: {e}") from None
    try:
        if m["version"] != 1:
            raise CorruptIndex(f"{path}: index version {m['version']} is not supported")
        for s in m["segments"]:
            # names are joined to the directory: allow nothing but our own
            if not _SEGMENT_NAME.fullmatch(s["name"]) or not all(
                    type(d) is int for d in s["deleted"]):
                raise CorruptIndex(f"{path}: damaged manifest")
        int(m["next"])
    except (KeyError, TypeError, ValueError):
        raise CorruptIndex(f"{path}: damaged manifest") from None
    return m


def _fsync_dir(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class Reader:
    """A view of the index as of one commit."""

    def __init__(self, path):
        self.path = path
        for attempt in range(5):
            manifest = _read_manifest(path)
            try:
                self.segments = [Segment(os.path.join(path, s["name"]))
                                 for s in manifest["segments"]]
                break
            except FileNotFoundError as e:
                # a merge can remove a segment between the two reads
                if attempt == 4:
                    raise CorruptIndex(f"missing segment: {e.filename}") from None
                time.sleep(0.05)
        self.deleted = [frozenset(s["deleted"]) for s in manifest["segments"]]
        self.max_docs = sum(s.docs for s in self.segments)
        self.docs = self.max_docs - sum(map(len, self.deleted))
        self.totals = {f: sum(s.totals[f] for s in self.segments) for f in (TITLE, BODY)}
        self._words = None
        self._lock = threading.Lock()

    def df(self, key):
        return sum(e[0] for s in self.segments if (e := s.lookup(key)))

    def words(self):
        """(sorted words, document counts): the spelling dictionary. Kept in memory
        after the first use."""
        with self._lock:
            if self._words is None:
                counts = Counter()
                for s in self.segments:
                    for t, df, _ in s.terms(WORD):
                        counts[t[1:].decode("utf-8", "replace")] += df
                ordered = sorted(counts)
                self._words = ordered, [counts[w] for w in ordered]
            return self._words

    def find(self, url):
        """(segment number, document) of a live page, or None"""
        key = URL + url.encode("utf-8", "surrogatepass")
        for i, s in enumerate(self.segments):
            p = s.postings(key)
            if p:
                for d in p.read_all()[0]:
                    if d not in self.deleted[i]:
                        return i, d
        return None

    def verify(self):
        for s in self.segments:
            s.verify()

    def size(self):
        return sum(len(s.buf) for s in self.segments)

    def close(self):
        for s in self.segments:
            s.close()


class Writer:
    """Adds and deletes documents. One at a time per index, enforced with a lock."""

    def __init__(self, path, flush=FLUSH, merge=MERGE):
        self.path = path
        self.flush_at = flush
        self.merge_at = merge
        os.makedirs(path, exist_ok=True)
        self._lock = open(os.path.join(path, "lock"), "w")
        try:
            fcntl.flock(self._lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self._lock.close()
            raise IndexLocked(f"{path} is being written by another process") from None
        try:
            self.manifest = _read_manifest(path)
            self.segments = [Segment(os.path.join(path, s["name"]))
                             for s in self.manifest["segments"]]
        except BaseException:
            self._lock.close()
            raise
        self.files = {s["name"] for s in self.manifest["segments"]}   # on disk
        self._sweep()
        self._reset()

    def _sweep(self):
        """Remove files a crash left behind."""
        for name in os.listdir(self.path):
            if name == MANIFEST + ".tmp" or (_SEGMENT_NAME.fullmatch(name)
                                             and name not in self.files):
                os.unlink(os.path.join(self.path, name))

    def _reset(self):
        self.records = []
        self.urls = {}
        self.norms = {TITLE: bytearray(), BODY: bytearray()}
        self.totals = {TITLE: 0, BODY: 0}
        self.postings = {}   # key -> (docs, tfs, positions)
        self.word_df = Counter()
        self.held = 0

    def add(self, url, title, text, added=None):
        """Index a page, in place of any earlier version of the same url."""
        if url in self.urls:
            self._flush()
        self.delete(url)
        doc = len(self.records)
        title, text = title[:1000], text[:MAX_TEXT]
        self.records.append(encode_doc(url, title, text, int(added or time.time())))
        self.urls[url] = doc
        seen = set()
        for field, content in ((TITLE, title), (BODY, text)):
            toks = tokens(content)
            where = {}
            for i, w in enumerate(toks):
                t = term(w)
                if t:
                    where.setdefault(t, []).append(i)
            for t, at in where.items():
                self._post(field + t.encode("utf-8", "surrogatepass"), doc, len(at), at)
            self.norms[field].append(length_to_byte(len(toks)))
            self.totals[field] += len(toks)
            self.held += len(toks)
            seen.update(toks)
        self.word_df.update({f for w in seen if len(f := fold(w)) <= 32 and f.isalpha()})
        for h in host_suffixes(url):
            self._post(HOST + h.encode(), doc, 1, None)
        self._post(URL + url.encode("utf-8", "surrogatepass"), doc, 1, None)
        if self.held >= self.flush_at:
            self._flush()

    def _post(self, key, doc, tf, positions):
        p = self.postings.get(key)
        if p is None:
            p = self.postings[key] = (array("I"), array("I"),
                                      None if positions is None else array("I"))
        p[0].append(doc)
        p[1].append(tf)
        if positions is not None:
            p[2].extend(positions)

    def _stored(self, url):
        """(manifest entry, document) of the live copies in written segments"""
        key = URL + url.encode("utf-8", "surrogatepass")
        for seg, entry in zip(self.segments, self.manifest["segments"]):
            p = seg.postings(key)
            if p:
                for d in p.read_all()[0]:
                    if d not in entry["deleted"]:
                        yield entry, d

    def has(self, url):
        return url in self.urls or any(True for _ in self._stored(url))

    def delete(self, url):
        """Returns whether the page was in the index."""
        if url in self.urls:
            self._flush()
        found = list(self._stored(url))
        for entry, d in found:
            entry["deleted"].append(d)
        return bool(found)

    def _new_segment(self, build):
        name = f"seg-{self.manifest['next']:06d}.qry"
        self.manifest["next"] += 1
        w = SegmentWriter(os.path.join(self.path, name))
        try:
            build(w)
        except BaseException:
            w.abort()
            raise
        self.files.add(name)
        return name, Segment(w.path)

    def _flush(self):
        """Write what is held in memory as a segment. It goes live with commit()."""
        if not self.records:
            return

        def build(w):
            keys = {k: None for k in self.postings}
            keys.update((WORD + t.encode("utf-8", "surrogatepass"), n)
                        for t, n in self.word_df.items())
            for k in sorted(keys):
                if keys[k] is not None:
                    w.add_term(k, keys[k])
                else:
                    docs, tfs, pos = self.postings[k]
                    w.add_term(k, len(docs), docs, tfs, pos, self.norms.get(k[:1]))
            w.finish(self.records, self.norms, [self.totals[TITLE], self.totals[BODY]])

        name, seg = self._new_segment(build)
        self.segments.append(seg)
        self.manifest["segments"].append({"name": name, "deleted": []})
        self._reset()

    def commit(self):
        """Make everything so far durable and visible to new readers."""
        self._flush()
        self._merge_similar()
        self._publish()

    def _publish(self):
        tmp = os.path.join(self.path, MANIFEST + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.manifest, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, os.path.join(self.path, MANIFEST))
        _fsync_dir(self.path)
        live = {s["name"] for s in self.manifest["segments"]}
        for name in self.files - live:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(os.path.join(self.path, name))
        self.files = live

    def _merge_similar(self):
        while True:
            tiers = {}
            for i, seg in enumerate(self.segments):
                alive = seg.docs - len(self.manifest["segments"][i]["deleted"])
                tier = 0
                while alive >= 100 * self.merge_at ** tier:
                    tier += 1
                tiers.setdefault(tier, []).append(i)
            full = [t for _, t in sorted(tiers.items()) if len(t) >= self.merge_at]
            if not full:
                return
            self._merge(full[0])

    def optimize(self):
        """Merge everything into one segment, without deleted documents."""
        self._flush()
        entries = self.manifest["segments"]
        if len(entries) > 1 or any(e["deleted"] for e in entries):
            self._merge(range(len(entries)))
        self._publish()

    def _merge(self, which):
        which = list(which)
        segs = [self.segments[i] for i in which]
        dead = [set(self.manifest["segments"][i]["deleted"]) for i in which]
        maps, n = [], 0
        for seg, gone in zip(segs, dead):
            m = []
            for d in range(seg.docs):
                m.append(-1 if d in gone else n)
                n += d not in gone
            maps.append(m)
        norms = {f: bytearray(b for seg, m in zip(segs, maps)
                              for b, new in zip(seg.norms[f], m) if new >= 0)
                 for f in (TITLE, BODY)}

        def stream(i, seg):
            for t, df, off in seg.terms():
                yield t, i, df, off

        def build(w):
            totals = Counter()
            key, parts = None, []
            for t, i, df, off in heapq.merge(*(stream(i, s) for i, s in enumerate(segs))):
                if t != key:
                    self._merge_term(w, key, parts, segs, maps, norms, totals)
                    key, parts = t, []
                parts.append((i, df, off))
            self._merge_term(w, key, parts, segs, maps, norms, totals)
            records = (seg.record(d) for seg, m in zip(segs, maps)
                       for d in range(seg.docs) if m[d] >= 0)
            # without deletions the exact totals are known; otherwise they are
            # counted from the postings (words too long to index are left out)
            if not any(dead):
                for f in (TITLE, BODY):
                    totals[f] = sum(s.totals[f] for s in segs)
            w.finish(records, norms, [totals[TITLE], totals[BODY]])

        if n:
            name, seg = self._new_segment(build)
            merged = [(seg, {"name": name, "deleted": []})]
        else:
            merged = []
        chosen = set(which)
        rest = [(s, e) for i, (s, e) in enumerate(
            zip(self.segments, self.manifest["segments"])) if i not in chosen]
        for s in segs:
            s.close()
        rest[which[0]:which[0]] = merged
        self.segments = [s for s, _ in rest]
        self.manifest["segments"] = [e for _, e in rest]

    @staticmethod
    def _merge_term(w, key, parts, segs, maps, norms, totals):
        if key is None:
            return
        if not parts[0][2]:
            w.add_term(key, sum(df for _, df, _ in parts))
            return
        scored = key[:1] in (TITLE, BODY)
        docs, tfs, pos = array("I"), array("I"), array("I") if scored else None
        for i, df, off in parts:
            d, t, p = Postings(segs[i], df, off).read_all(scored)
            at = 0
            for doc, tf in zip(d, t):
                new = maps[i][doc]
                if new >= 0:
                    docs.append(new)
                    tfs.append(tf)
                    if scored:
                        pos.extend(p[at:at + tf])
                at += tf
        if docs:
            totals[key[:1]] += sum(tfs)
            w.add_term(key, len(docs), docs, tfs, pos, norms.get(key[:1]))

    def close(self):
        """Anything not committed is dropped."""
        for s in self.segments:
            s.close()
        self._lock.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
