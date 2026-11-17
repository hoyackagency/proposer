"""The greeting line of a letter-style Executive Summary (owner ruling 2026-11-17): the recipient's first name and a comma
on a line of their own, a blank line, then the letter.

    James,

    Thank you for the opportunity ...

The shape is stated here once. The writer puts the line there, the master revision and the layout kit keep it, and the
print HTML and the Word file hold it on the page of the paragraph under it. This module imports nothing from the app."""

import re

# "James," as a paragraph of its own: one short line that ends with its comma.
_LINE_RE = re.compile(r"[^\s,][^,\n]{0,60},")
# A text that already opens with its greeting line: the name, the comma, a blank line.
_LEADING_RE = re.compile(r"\s*([^\s,][^,\n]{0,60}),[ \t]*\n[ \t]*\n")
# What ends a greeting written into the first line: a comma, colon, semicolon or exclamation mark, a dash, a full stop
# before a space, or the line's end.
_END = r"(?:[ \t]*[,:;!]|[ \t]*[–—]|[ \t]+-(?=\s)|\.(?=\s)|(?=[ \t]*(?:\n|$)))"
_TITLE = r"(?:Mr|Mrs|Ms|Mx|Dr|Prof)\."
# "Hi", "Hello James", "Dear Mr. Rutland", "Hi James and team": a salutation word, then up to four titles, capitalised
# names or "and team" words, then the greeting's end. Ordinary words are not part of a greeting, so "Hi James thanks so
# much" keeps its thanks.
_SALUTATION = (r"(?i:hi|hello|hey|dear|greetings|good[ \t]+(?:morning|afternoon|evening))\b"
               rf"(?:[ \t]+(?:{_TITLE}|(?!{_TITLE})[A-Z][\w'’-]*|and|team|there|all|everyone)){{0,4}}" + _END)


def is_greeting_line(paragraph: str) -> bool:
    """True for a paragraph that is only a greeting ("James,")."""
    return _LINE_RE.fullmatch(paragraph.strip()) is not None


def leading_name(text: str) -> str | None:
    """The name a text greets on its own first line ("James,\\n\\nThank you ..." gives "James"); None for any other opening."""
    match = _LEADING_RE.match(text)
    return match.group(1) if match else None


def body(text: str, first_name: str) -> str:
    """`text` without the greeting it opens with, in any of the forms a writer gives it: "James," on its own line, "James,
    thank you ...", "Hi James,", "Dear James Rutland:", "James - ...". The letter then starts with a capital. A text with no
    greeting comes back as it is, leading whitespace aside: a sentence that merely starts with the name ("James's team ...")
    is not a greeting."""
    # The name, any further capitalised names ("James Rutland"), then the greeting's end.
    named = re.escape(first_name) + r"(?![\w'’])(?:[ \t]+[A-Z][\w'’-]*){0,3}" + _END
    match = re.match(rf"\s*(?:{_SALUTATION}|{named})\s*", text)
    if match is None:
        return text.lstrip()
    rest = text[match.end():]
    return rest[:1].upper() + rest[1:]


def on_own_line(text: str, first_name: str) -> str:
    """`text` opening with "<first_name>," on a line of its own, a blank line, then its body. Running it again changes nothing."""
    return f"{first_name},\n\n{body(text, first_name)}".rstrip()
