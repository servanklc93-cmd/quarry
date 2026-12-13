import random

import pytest

from quarry.stem import stem
from quarry.text import fold, term, tokens


def test_stem_matches_snowball():
    ref = pytest.importorskip("snowballstemmer").stemmer("english")
    rng = random.Random(1)
    heads = ["connect", "hop", "hope", "die", "inn", "gener", "past", "agree", "fly",
             "succ", "proc", "box", "tap", "add", "egg", "y", "sky", "say", "'tis",
             "general", "commun", "univers", "geolog", "short", "bl", "at", "iz", ""]
    tails = ["", "s", "es", "ed", "ing", "ingly", "edly", "eed", "eedly", "ies", "ied",
             "y", "ly", "li", "ness", "ful", "ational", "ization", "ousness", "ement",
             "ion", "sion", "tion", "ogist", "ogi", "al", "ll", "e", "'", "'s", "'s'",
             "ative", "icate", "er", "us", "ss", "sses"]
    words = {h + t + u for h in heads for t in tails for u in tails}
    words |= {"".join(rng.choices("aeiouybcdlst'", k=rng.randint(1, 10)))
              for _ in range(20000)}
    words.discard("")
    for w in words:
        assert stem(w) == ref.stemWord(w), w


def test_tokens():
    assert tokens("Don't panic, it's 3.14_x!") == ["Don't", "panic", "it's", "3", "14", "x"]
    assert tokens("日本語 text") == ["日", "本", "語", "text"]
    assert tokens("") == []


def test_fold():
    assert fold("ŞEKER") == fold("şeker") == "seker"
    assert fold("Straße") == "strasse"
    assert fold("Iİıi") == "iiii"
    assert fold("it’s") == "it's"
    assert fold("café") == "cafe"


def test_long_words_have_no_term():
    assert term("a" * 64)
    assert term("a" * 65) == ""
