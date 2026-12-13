"""Did you mean: the nearest word that the index knows.

The words are sorted, so neighbours share their first letters. The edit distance
table is kept per letter, and a word starts from the rows it shares with the one
before. When no row entry is within reach, every word with that prefix is skipped
with one binary search."""

from bisect import bisect_left
from os.path import commonprefix

from .query import parse
from .segment import BODY, TITLE
from .text import fold, term, words


def near(word, ordered, limit):
    """[(distance, position)] of the words within limit edits. Two swapped letters
    are one edit."""
    n = len(word)
    rows = [list(range(n + 1))]
    out = []
    last, i = "", 0
    while i < len(ordered):
        w = ordered[i]
        depth = min(len(commonprefix((last, w))), len(rows) - 1)
        del rows[depth + 1:]
        for d in range(depth, len(w)):
            c, prev = w[d], rows[-1]
            row = [prev[0] + 1]
            for j in range(1, n + 1):
                x = min(prev[j] + 1, row[-1] + 1, prev[j - 1] + (c != word[j - 1]))
                if d and j > 1 and c == word[j - 2] and w[d - 1] == word[j - 1]:
                    x = min(x, rows[-2][j - 2] + 1)
                row.append(x)
            rows.append(row)
            # a swap reaches two rows back, so both have to be out of reach
            if min(row) > limit and min(prev) > limit - 1:
                i = bisect_left(ordered, w[:d + 1] + "\U0010ffff", i + 1)
                break
        else:
            if rows[-1][n] <= limit:
                out.append((rows[-1][n], i))
            i += 1
        last = w
    return out


def suggest_word(reader, word):
    """A more likely spelling of word, or None."""
    if len(word) < 4 or not word.isalpha() or len(word) > 32:
        return None
    ordered, counts = reader.words()
    at = bisect_left(ordered, word)
    have = counts[at] if at < len(ordered) and ordered[at] == word else 0
    if have > 2 or have * 200 > reader.max_docs:
        return None
    best = None
    for dist, i in near(word, ordered, 1 if len(word) < 6 else 2):
        w, n = ordered[i], counts[i]
        # a word that exists is only corrected to one that is far more common
        if w == word or n < (have * 50 if have else 1) or n <= have:
            continue
        # people rarely get the first letter wrong
        key = (dist + (w[0] != word[0]), -n, w)
        if best is None or key < best:
            t = term(w).encode()
            if reader.df(BODY + t) or reader.df(TITLE + t):
                best = key
    return best[2] if best else None


def suggest(reader, text):
    """The query with its misspelled words replaced, or None."""
    wanted = {w for c in parse(text).scored() for w in c.words}
    out, at, changed = [], 0, False
    for a, b in words(text):
        w = fold(text[a:b])
        if w in wanted and (s := suggest_word(reader, w)):
            out += [text[at:a], s]
            at, changed = b, True
    return "".join(out) + text[at:] if changed else None
