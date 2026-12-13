import json
import os
import random
import shutil

import pytest

from quarry.codec import LENGTHS, CorruptIndex, length_to_byte, pack, unpack
from quarry.index import IndexLocked, Reader, Writer, host_suffixes
from quarry.query import parse
from quarry.search import Searcher
from quarry.segment import NO_DOC
from quarry.text import term, tokens

VOCAB = [f"w{i}" for i in range(60)]


def corpus(rng, n):
    out = []
    for i in range(n):
        size = rng.choice([0, 3, 20, 200])
        # Zipf-like: early words are common
        words = [VOCAB[min(int(rng.expovariate(.12)), 59)] for _ in range(size)]
        out.append((f"http://h{i % 3}.example/{i}", " ".join(rng.sample(VOCAB, 2)),
                    " ".join(words)))
    return out


def results(path, text, k=1000, prune=True):
    r = Reader(path)
    s = Searcher(r)
    return {h.url: round(h.score, 9) for h in s.search(parse(text), k, prune=prune)}


def test_pack():
    rng = random.Random(3)
    for top in (0, 1, 255, 256, 65535, 65536, 2**32 - 1):
        v = [rng.randint(0, top) for _ in range(50)] + [top]
        code, data = pack(v)
        assert list(unpack(b"xx" + data, 2, code, 51)[0]) == v
    with pytest.raises(CorruptIndex):
        unpack(b"abc", 0, 2, 2)


def test_lengths_round_down():
    assert LENGTHS[:41] == list(range(41))
    assert all(a < b for a, b in zip(LENGTHS, LENGTHS[1:]))
    for n in [*range(5000), 10**5, 10**6, 2**31 - 1]:
        b = length_to_byte(n)
        assert LENGTHS[b] <= n < (LENGTHS + [2**40])[b + 1]


def test_cursor_seek_agrees_with_a_list(tmp_path):
    rng = random.Random(5)
    with Writer(tmp_path) as w:
        have = []
        for i in range(1500):
            hit = rng.random() < .5 or i in (0, 1499)
            w.add(f"http://x/{i}", "", "a " * rng.randint(1, 3) + "needle" * hit)
            if hit:
                have.append(i)
        w.commit()
    seg = Reader(tmp_path).segments[0]
    for _ in range(200):
        p = seg.postings(b"bneedl")
        at = p.doc
        assert at == 0
        while at != NO_DOC:
            if rng.random() < .3:
                target, at = at + 1, p.next()
            else:
                target = at + rng.choice([0, 1, 2, 130, 400])
                at = p.seek(target)
            assert at == next((d for d in have if d >= target), NO_DOC)


def brute_force(docs, text):
    """Which documents match, by the definition of the query language."""
    q = parse(text)

    def has(doc, clause):
        for content in doc[1:]:
            toks = [term(t) for t in tokens(content)]
            for i in range(len(toks)):
                if all(i + g < len(toks) and toks[i + g] == t
                       for t, g in zip(clause.terms, clause.gaps)):
                    return True
        return False

    out = set()
    for d in docs:
        if (all(has(d, c) for c in q.must) and not any(has(d, c) for c in q.exclude)
                and (q.must or any(has(d, c) for c in q.should) or q.sites and not q.should)
                and (not q.sites or any(h in host_suffixes(d[0]) for h in q.sites))
                and not any(h in host_suffixes(d[0]) for h in q.no_sites)):
            out.add(d[0])
    return out


QUERIES = ["w0", "w1 w40", "w0 w1 w2 w3", '"w0 w1"', '"w1 w0 w2"', "+w3 w0", "w2 -w0",
           'w5 -"w0 w1"', "w0 site:h1.example", "site:h2.example", "w3 -site:h0.example",
           "+w1 +w2 +w9", "nothing", "w0 nothing", '"w0 nothing"', "+nothing w0", "w7-w0",
           "site:example w50", "-w0", "site:h1.example nothing", "site:nowhere w0", "w59 w58"]


@pytest.mark.parametrize("seed", range(4))
def test_search_with_updates_deletes_and_merges(tmp_path, seed):
    rng = random.Random(seed)
    docs = {}
    with Writer(tmp_path, flush=rng.choice([300, 3000, 10**6]), merge=3) as w:
        for _ in range(6):
            for d in corpus(rng, 250):
                if rng.random() < .5:
                    w.add(*d)
                    docs[d[0]] = d
            for url in rng.sample(sorted(docs), 20):
                assert w.delete(url) and not w.delete(url)
                del docs[url]
            w.commit()
            live = {s.path for s in w.segments}
            assert {str(tmp_path / f) for f in os.listdir(tmp_path) if f.endswith("qry")} == live
        Reader(tmp_path).verify()
        for q in QUERIES:
            got = results(tmp_path, q)
            assert set(got) == brute_force(docs.values(), q), q
            assert got == results(tmp_path, q, prune=False)

        # after a full merge nothing is left of the old versions: the index gives the
        # same scores as one that was built from the final documents
        w.optimize()
        order = [Reader(tmp_path).segments[0].doc(i)[0] for i in range(len(docs))]
    with Writer(tmp_path / "fresh") as w:
        for url in order:
            w.add(*docs[url])
        w.commit()
    Reader(tmp_path).verify()
    for q in QUERIES:
        assert results(tmp_path, q) == results(tmp_path / "fresh", q), q


def test_pruning_finds_the_same_top_k(tmp_path):
    rng = random.Random(11)
    with Writer(tmp_path, flush=40_000, merge=50) as w:
        for d in corpus(rng, 3000):
            w.add(*d)
        w.commit()
        for i in range(0, 3000, 7):
            w.delete(f"http://h{i % 3}.example/{i}")
        w.commit()
    r = Reader(tmp_path)
    assert len(r.segments) > 1
    s = Searcher(r)
    for _ in range(300):
        q = parse(" ".join(rng.sample(VOCAB, rng.randint(1, 5))))
        k = rng.choice([1, 3, 10])
        assert s.rank(q, k) == s.rank(q, k, prune=False)


def test_pages_of_results_do_not_overlap(tmp_path):
    with Writer(tmp_path) as w:
        for i in range(35):
            w.add(f"http://x/{i}", "same", "same text")
        w.commit()
    s = Searcher(Reader(tmp_path))
    seen = [h.url for at in range(0, 40, 10) for h in s.search(parse("text"), 10, at)]
    assert len(seen) == len(set(seen)) == 35


def test_scores_match_tantivy(tmp_path):
    tantivy = pytest.importorskip("tantivy")
    rng = random.Random(2)
    b = tantivy.SchemaBuilder()
    b.add_text_field("title", tokenizer_name="whitespace")
    b.add_text_field("body", tokenizer_name="whitespace")
    index = tantivy.Index(b.build())
    tw = index.writer(num_threads=1)
    with Writer(tmp_path) as w:
        for url, title, body in corpus(rng, 800):
            w.add(url, title, body)
            tw.add_document(tantivy.Document(title=title, body=body))
        w.commit()
    tw.commit()
    index.reload()
    s = Searcher(Reader(tmp_path))
    for q in ["w0", "w0 w1 w33", '"w0 w1"', '"w2 w0 w1"', "+w3 w0", "w2 w5 -w1", "w59",
              "w0 w0 w1"]:
        ours = [x[0] for x in s.rank(parse(q), 20)]
        tq = index.parse_query(q, ["title", "body"], field_boosts={"title": 2.0, "body": 1.0})
        theirs = [x[0] for x in index.searcher().search(tq, 20).hits]
        assert ours and ours == pytest.approx(theirs, rel=1e-5), q


def test_uncommitted_work_is_invisible_and_swept(tmp_path):
    with Writer(tmp_path) as w:
        w.add("http://a/", "", "one")
        w.commit()
        w.add("http://a/", "", "two")
        w.add("http://b/", "", "two")
        w._flush()
        assert results(tmp_path, "one") and not results(tmp_path, "two")
    assert len(list(tmp_path.glob("*.qry"))) == 2
    with Writer(tmp_path):
        assert len(list(tmp_path.glob("*.qry"))) == 1
    assert results(tmp_path, "one")


def test_crash_at_any_step_leaves_old_or_new(tmp_path, monkeypatch):
    """Fail at the n-th durable operation, for every n."""
    class Crash(BaseException):
        pass

    for n in range(1, 40):
        path = tmp_path / str(n)
        with Writer(path, merge=2) as w:
            w.add("http://a/", "", "old")
            w.commit()
        left = [n]

        def counted(f):
            def g(*a, **k):
                left[0] -= 1
                if left[0] == 0:
                    raise Crash
                return f(*a, **k)
            return g

        crashed = False
        with monkeypatch.context() as m:
            for name in ("fsync", "replace", "unlink", "open"):
                m.setattr(os, name, counted(getattr(os, name)))
            try:
                with Writer(path, merge=2) as w:
                    w.add("http://a/", "", "new")
                    w.add("http://b/", "", "new")
                    w.commit()
            except Crash:
                crashed = True
        state = set(results(path, "old")), set(results(path, "new"))
        assert state in (({"http://a/"}, set()), (set(), {"http://a/", "http://b/"}))
        Reader(path).verify()
        with Writer(path) as w:     # and the index is still usable
            w.add("http://c/", "", "new")
            w.commit()
        assert "http://c/" in results(path, "new")
        if not crashed:
            assert n > 4
            return
    pytest.fail("never got through")


def test_only_one_writer(tmp_path):
    with Writer(tmp_path):
        with pytest.raises(IndexLocked):
            Writer(tmp_path)
    Writer(tmp_path).close()


def test_damage_is_reported(tmp_path):
    """Flip bytes anywhere: verify() notices, and searching gives an answer or
    CorruptIndex, never another error and never a hang."""
    rng = random.Random(9)
    src = tmp_path / "src"
    with Writer(src) as w:
        for d in corpus(rng, 300):
            w.add(*d)
        w.commit()
    name = next(src.glob("*.qry")).name
    good = (src / name).read_bytes()
    bad = tmp_path / "bad"
    for i in range(400):
        shutil.rmtree(bad, ignore_errors=True)
        shutil.copytree(src, bad)
        data = bytearray(good)
        if i % 4 == 0:
            data = data[:rng.randrange(len(data))]
        else:
            data[rng.randrange(len(data))] ^= 1 << rng.randrange(8)
        (bad / name).write_bytes(data)
        with pytest.raises(CorruptIndex):
            Reader(bad).verify()
        for q in ("w0 w1 w2", '"w0 w1"', "+w2 site:h1.example"):
            try:
                results(bad, q, 10)
            except CorruptIndex:
                pass


@pytest.mark.parametrize("manifest", [
    "", "[]", "{}", '{"version": 2, "next": 1, "segments": []}',
    '{"version": 1, "next": 1, "segments": [{"name": "../../etc/passwd", "deleted": []}]}',
    '{"version": 1, "next": 1, "segments": [{"name": "seg-000001.qry", "deleted": ["x"]}]}',
    '{"version": 1, "next": 1, "segments": 5}'])
def test_bad_manifest(tmp_path, manifest):
    (tmp_path / "manifest.json").write_text(manifest)
    with pytest.raises(CorruptIndex):
        Reader(tmp_path)


def test_manifest_cannot_name_files_outside_the_index(tmp_path):
    with Writer(tmp_path / "a") as w:
        w.add("http://a/", "", "private")
        w.commit()
    name = next((tmp_path / "a").glob("*.qry")).name
    (tmp_path / "b").mkdir()
    (tmp_path / "b" / "manifest.json").write_text(json.dumps(
        {"version": 1, "next": 2, "segments": [{"name": f"../a/{name}", "deleted": []}]}))
    with pytest.raises(CorruptIndex):
        Reader(tmp_path / "b")


def test_reader_keeps_its_view_during_a_merge(tmp_path):
    with Writer(tmp_path) as w:
        w.add("http://a/", "", "first")
        w.commit()
        r = Reader(tmp_path)
        w.add("http://b/", "", "second")
        w.commit()
        w.optimize()
        assert [h.url for h in Searcher(r).search(parse("first second"))] == ["http://a/"]
    assert len(json.loads((tmp_path / "manifest.json").read_text())["segments"]) == 1


def test_text_that_is_not_valid_unicode(tmp_path):
    with Writer(tmp_path) as w:
        w.add("http://a/", "t\ud800", "x\udfff \ud83d good")
        w.commit()
    assert results(tmp_path, "good")
    assert Searcher(Reader(tmp_path)).search(parse("\ud800 good"))
