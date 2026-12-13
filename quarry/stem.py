"""The Porter2 ("English") stemmer: connect, connected and connection all
become "connect", so a search for one finds the others.

https://snowballstem.org/algorithms/english/stemmer.html
"""

import re
from functools import lru_cache

VOWELS = "aeiouy"
DOUBLES = ("bb", "dd", "ff", "gg", "mm", "nn", "pp", "rr", "tt")
LI_ENDINGS = "cdeghkmnrt"

EXCEPTIONS = {
    "skis": "ski", "skies": "sky", "idly": "idl", "gently": "gentl", "ugly": "ugli",
    "early": "earli", "only": "onli", "singly": "singl",
    "sky": "sky", "news": "news", "howe": "howe", "atlas": "atlas", "cosmos": "cosmos",
    "bias": "bias", "andes": "andes",
}

STEP2 = [
    ("ization", "ize"), ("ational", "ate"), ("fulness", "ful"), ("ousness", "ous"),
    ("iveness", "ive"), ("tional", "tion"), ("biliti", "ble"), ("lessli", "less"),
    ("entli", "ent"), ("ation", "ate"), ("alism", "al"), ("aliti", "al"),
    ("ousli", "ous"), ("iviti", "ive"), ("fulli", "ful"), ("ogist", "og"),
    ("enci", "ence"), ("anci", "ance"), ("abli", "able"), ("izer", "ize"),
    ("ator", "ate"), ("alli", "al"), ("bli", "ble"), ("ogi", "og"), ("li", ""),
]
STEP3 = [
    ("ational", "ate"), ("tional", "tion"), ("alize", "al"), ("icate", "ic"),
    ("iciti", "ic"), ("ative", ""), ("ical", "ic"), ("ness", ""), ("ful", ""),
]
STEP4 = ["ement", "ance", "ence", "able", "ible", "ment", "ant", "ent", "ism",
         "ate", "iti", "ous", "ive", "ize", "ion", "al", "er", "ic"]

_region = re.compile(r"[aeiouy][^aeiouy]")
_r1_prefix = re.compile(r"gener|commun|arsen|past|univers|later|emerg|organ|inter")


def _regions(w):
    """Start of R1 and R2: the parts of the word that suffixes may be cut from."""
    m = _r1_prefix.match(w) or _region.search(w)
    if not m:
        return len(w), len(w)
    r1 = m.end()
    m = _region.search(w, r1)
    return r1, m.end() if m else len(w)


def _short_syllable(w):
    """Does w end in a short syllable ("rap", "trap", "ow", but not "uproot")?"""
    if len(w) == 2:
        return w[0] in VOWELS and w[1] not in VOWELS
    if w == "past":
        return True
    return (len(w) > 2 and w[-1] not in VOWELS and w[-1] not in "wxY"
            and w[-2] in VOWELS and w[-3] not in VOWELS)


def _has_vowel(w):
    return any(c in VOWELS for c in w)


@lru_cache(maxsize=200_000)
def stem(w):
    if len(w) <= 2:
        return w
    if w in EXCEPTIONS:
        return EXCEPTIONS[w]
    if w[0] == "'":
        w = w[1:]

    # a y that acts as a consonant is written Y
    if "y" in w:
        w = re.sub(r"(^|[aeiouy])y", r"\1Y", w)
    r1, r2 = _regions(w)

    # 0: possessives
    for s in ("'s'", "'s", "'"):
        if w.endswith(s):
            w = w[:-len(s)]
            break

    # 1a: plurals
    if w.endswith("sses"):
        w = w[:-2]
    elif w.endswith(("ied", "ies")):
        w = w[:-2] if len(w) > 4 else w[:-1]
    elif w.endswith("s") and not w.endswith(("us", "ss")) and _has_vowel(w[:-2]):
        w = w[:-1]

    # 1b: -ed, -ing
    if w.endswith(("eed", "eedly")):
        s = 3 if w.endswith("eed") else 5
        if len(w) - s >= r1 and w[:-s] not in ("proc", "exc", "succ"):
            w = w[:-s] + "ee"
    else:
        for s in ("ingly", "edly", "ing", "ed"):
            if not w.endswith(s):
                continue
            head = w[:-len(s)]
            if s == "ing":
                if len(head) == 2 and head[1] in "yY" and head[0] not in VOWELS:
                    w = head[0] + "ie"  # dying -> die
                    break
                if head in ("inn", "out", "cann", "herr", "earr", "even"):
                    break
            if not _has_vowel(head):
                break
            w = head
            if w.endswith(("at", "bl", "iz")):
                w += "e"
            elif w.endswith(DOUBLES):
                if not (len(w) == 3 and w[0] in "aeo"):
                    w = w[:-1]
            elif r1 >= len(w) and _short_syllable(w):
                w += "e"
            break

    # 1c: -y
    if len(w) > 2 and w[-1] in "yY" and w[-2] not in VOWELS:
        w = w[:-1] + "i"

    # 2
    for s, rep in STEP2:
        if w.endswith(s):
            at = len(w) - len(s)
            if at >= r1:
                if s == "ogi" and w[at - 1:at] != "l":
                    pass
                elif s == "li" and (at == 0 or w[at - 1] not in LI_ENDINGS):
                    pass
                else:
                    w = w[:at] + rep
            break

    # 3
    for s, rep in STEP3:
        if w.endswith(s):
            at = len(w) - len(s)
            if at >= (r2 if s == "ative" else r1):
                w = w[:at] + rep
            break

    # 4
    for s in STEP4:
        if w.endswith(s):
            at = len(w) - len(s)
            if at >= r2 and (s != "ion" or w[at - 1:at] in ("s", "t")):
                w = w[:at]
            break

    # 5
    if w.endswith("e"):
        if len(w) - 1 >= r2 or (len(w) - 1 >= r1 and not _short_syllable(w[:-1])):
            w = w[:-1]
    elif w.endswith("ll") and len(w) - 1 >= r2:
        w = w[:-1]

    return w.replace("Y", "y")
