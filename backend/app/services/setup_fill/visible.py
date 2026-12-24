"""Take out characters that nobody sees, such as a zero-width space inside a word or a price.

What is checked must be what is saved. Texts go through here when they are taken in, and every value before it is
checked. The comparing functions use it too, for names and texts that were saved elsewhere."""
import re
import unicodedata
from functools import lru_cache

# Drawn as nothing, though Unicode does not count them as format characters. U+2800 is a braille letter without dots.
_FILLERS = re.compile("[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180d\u180f\u2800\u3164\ufe00-\ufe0f\uffa0\U000e0100-\U000e01ef]")


def visible(value):
    """The same value without unseen characters, in every text inside a list or dictionary too."""
    if isinstance(value, str):
        if value.isascii() and value.isprintable():
            return value
        return "".join(c for c in _FILLERS.sub("", value)
                       if unicodedata.category(c) != "Cf" and (c.isspace() or unicodedata.category(c) != "Cc"))
    if isinstance(value, list):
        return [visible(item) for item in value]
    if isinstance(value, dict):
        return {visible(key): visible(item) for key, item in value.items()}
    return value


# U+0261 and U+1D00 are letters of their own to Unicode, and a g and an a to a reader. Their names say which.
_ALIKE = re.compile(r"(?:[A-Z]+ )*LATIN (?:SMALL |CAPITAL )?LETTER (?:SMALL CAPITAL )?(?:[A-Z]+ )*?([A-Z]|ALPHA|IOTA|UPSILON)(?: WITH .+)?")
_SIGNS = {"\u2044": "/", "\u2215": "/", "\u29f8": "/", "\u066a": "%"}


@lru_cache(maxsize=4096)
def _letter(char):
    found = _ALIKE.fullmatch(unicodedata.name(char, ""))
    letter = found[1][0] if found else _SIGNS.get(char, char)
    return letter.lower() if found and not char.isupper() else letter


def plain(text):
    """A copy with plain letters: without accents, and with an ASCII letter for each one that only looks like it. For
    checking only, beside the text itself. It is never saved or shown."""
    if text.isascii():
        return text
    bare = "".join(c for c in unicodedata.normalize("NFKD", visible(text)) if unicodedata.category(c)[0] != "M")
    return bare if bare.isascii() else "".join(map(_letter, bare))
