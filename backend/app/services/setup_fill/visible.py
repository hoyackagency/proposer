"""Take out characters that nobody sees, such as a zero-width space inside a word or a price.

What is checked must be what is saved. Texts go through here when they are taken in, and every value before it is
checked. The comparing functions use it too, for names and texts that were saved elsewhere."""
import re
import unicodedata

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
