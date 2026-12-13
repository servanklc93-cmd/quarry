"""Quarry against Tantivy (the Rust search library modelled on Lucene): the same
documents, the same queries. Every score must agree, with and without pruning.

    python bench/compare.py [documents] [queries]
"""

import random
import sys
import tempfile
import time
from collections import Counter

import tantivy
from corpus import man_pages

from quarry.index import Reader, Writer
from quarry.query import parse
from quarry.search import Searcher
from quarry.text import term, tokens

TIGHT = 2e-5  # tantivy scores in 32-bit floats


def prepared(text):
    """Our terms, separated by spaces: Tantivy then only has to rank."""
    return " ".join(term(w) or "§" for w in tokens(text))


def main(limit, count):
    docs = [(u, t, x[:400_000]) for u, t, x in man_pages(limit)]
    df = Counter(w for _, _, x in docs for w in set(tokens(x)) if w.isalpha() and len(w) > 1)
    print(f"{len(docs)} documents, {sum(len(x) for _, _, x in docs) / 1e6:.1f} MB")

    path = tempfile.mkdtemp()
    start = time.perf_counter()
    with Writer(path) as w:
        for d in docs:
            w.add(*d)
        w.optimize()
    print(f"quarry indexed in {time.perf_counter() - start:.1f} s")
    reader = Reader(path)
    print(f"index {reader.size() / 1e6:.1f} MB")
    ours = Searcher(reader)

    b = tantivy.SchemaBuilder()
    b.add_text_field("title", tokenizer_name="whitespace")
    b.add_text_field("body", tokenizer_name="whitespace")
    b.add_integer_field("n", stored=True)
    index = tantivy.Index(b.build())
    tw = index.writer(num_threads=1)
    for i, (_, t, x) in enumerate(docs):
        tw.add_document(tantivy.Document(title=prepared(t), body=prepared(x), n=i))
    tw.commit()
    tw.wait_merging_threads()
    index.reload()
    theirs = index.searcher()
    print("tantivy segments:", theirs.num_segments)

    rng = random.Random(7)
    common = [w for w, n in df.most_common(400)]
    rest = sorted(df)
    bad, worst, times = 0, 0.0, Counter()
    kinds = Counter()
    for q in range(count):
        words = [rng.choice(common if rng.random() < .5 else rest)
                 for _ in range(rng.randint(1, 5))]
        kind = ("words", "words", "phrase", "must", "not")[q % 5]
        if kind == "phrase":
            toks = tokens(rng.choice(docs)[2])
            at = rng.randrange(max(1, len(toks) - 4))
            words = toks[at:at + rng.randint(2, 4)]
            if len(words) < 2 or not all(map(term, words)):
                continue
            mine = '"' + " ".join(words) + '"'
        elif kind == "must":
            mine = "+" + " ".join(words)
        elif kind == "not":
            words = words[:2] + [rng.choice(common)]
            mine = " ".join(words[:-1]) + " -" + words[-1]
        else:
            mine = " ".join(words)
        kinds[kind] += 1
        terms = [f'"{term(w)}"' for w in words]
        other = {"phrase": '"' + " ".join(map(term, words)) + '"',
                 "must": "+" + " ".join(terms),
                 "not": " ".join(terms[:-1]) + " -" + terms[-1]}.get(kind, " ".join(terms))

        parsed = parse(mine)
        t = time.perf_counter()
        a = ours.rank(parsed, 10)
        times["pruned"] += time.perf_counter() - t
        t = time.perf_counter()
        full = ours.rank(parsed, 10, prune=False)
        times["full"] += time.perf_counter() - t
        assert a == full, (mine, a, full)

        tq = index.parse_query(other, ["title", "body"], field_boosts={"title": 2.0, "body": 1.0})
        t = time.perf_counter()
        found = theirs.search(tq, 10).hits
        times["tantivy"] += time.perf_counter() - t
        # equal scores may come in another order, so compare the scores by rank
        errors = [abs(x[0] - y[0]) / y[0] for x, y in zip(a, found)]
        worst = max(worst, *errors, 0)
        if len(a) != len(found) or any(e > TIGHT for e in errors):
            bad += 1
            if bad < 6:
                print("DIFF", mine, "|", other, [x[0] for x in a][:3], [y[0] for y in found][:3])
    n = sum(kinds.values())
    print(f"{n} queries {dict(kinds)}: {bad} differ, largest relative error {worst:.1e}")
    for k, v in times.items():
        print(f"  {k:8} {v / n * 1000:8.3f} ms per query")
    return bad


if __name__ == "__main__":
    a = [int(x) for x in sys.argv[1:]] + [0, 0]
    sys.exit(bool(main(a[0] or None, a[1] or 2000)))
