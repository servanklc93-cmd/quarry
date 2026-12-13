"""Text to terms. The same steps run on documents and on queries."""

import re
import unicodedata
from functools import lru_cache

from .stem import stem

MAX_TERM = 64  # characters; longer "words" are base64 and the like

# Chinese, Japanese and Thai do not put spaces between words: every character is
# its own token, and a phrase search puts them back together.
_CJK = "฀-๿぀-ヿ㐀-䶿一-鿿豈-﫿"
_WORD = re.compile(rf"[{_CJK}]|(?:(?![_{_CJK}])[\ẁ-ͯ])+"
                   rf"(?:['’](?:(?![_{_CJK}])[\ẁ-ͯ])+)*")


@lru_cache(maxsize=200_000)
def fold(word):
    """Case and accents removed: Şeker, ŞEKER and seker are one word."""
    if word.isascii():
        return word.lower()
    word = word.replace("’", "'").replace("ı", "i")
    word = unicodedata.normalize("NFKD", word.casefold())
    return "".join(c for c in word if not unicodedata.combining(c))


@lru_cache(maxsize=200_000)
def term(word):
    """The term a word is indexed under, or "" for a word that is not indexed."""
    word = fold(word)
    if len(word) > MAX_TERM:
        return ""
    return stem(word) if word.isascii() else word


def words(text):
    """(start, end) of every word in text."""
    return [m.span() for m in _WORD.finditer(text)]


def tokens(text):
    return _WORD.findall(text)
