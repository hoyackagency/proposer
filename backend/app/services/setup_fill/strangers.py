"""The names in a text that are not known to be ours, seen by their capitals. By code only.

A file is read as ours without a question only when nobody else is named in it: a client's request or a supplier's quote
carries our name too, and only the other name in it says who wrote it. Rough on purpose. A place, a brand or a heading
can look like a name, and then a person is asked once about the file. Worked out while the text is there (batch._about)."""
import re

from app.services.setup_fill import diff, heading, people, price_lines, screen

_MOST = 20  # names kept. One is enough to ask.
_ACRONYM = 4  # letters
_BESIDE = 60  # characters looked at before and after a name
_OURS = "\0"  # stands where a known name stood
_SMALL = frozenset((  # words that open a sentence or join words, and are never a part of a name
    "a an the this that these those we i you he she it they our my your his her its their us who what when where why how which and or but "
    "if so as at by for from in into of off on onto out over per to up with within without about after all also any are be been before "
    "both can could did do does each every few had has have here is may more most no not now only once one other please should since some "
    "such than then there three two under until very was were while will would yes ask call choose contact find get let meet need read "
    "send see visit write").split())
_CALENDAR = frozenset(("monday tuesday wednesday thursday friday saturday sunday january february march april may june july august september "
                       "october november december spring summer autumn fall winter english spanish french german").split())
_ORDINARY = _SMALL | _CALENDAR | heading.BEFORE | people._TITLES | (people._FIRM - diff._LEGAL)
_LEGAL = diff._LEGAL - {"co", "company", "sa", "ag", "lp", "nv"} | {"gmbh"}
_LEADS = frozenset(("from", "by", "at", "with", "for", "to", "between"))  # one capital word after these can be a name
_SHORTENED = frozenset(("dr", "mr", "mrs", "ms", "st"))
_EDGE = "\"'()[]{}<>*_,;:.!?#=~+-"
_STREET = re.compile(r"\d{1,6}[A-Za-z]?(?: [A-Z][\w'.-]*){1,4}(?:,|$)")
_CLEAR = frozenset(("inc", "llc", "llp", "ltd", "gmbh", "corp", "corporation", "pty"))  # The other forms are words too: a limited edition.
_CALLED_LEGAL = re.compile(r"\b(?:legal(?:ly)?\b[^\n:;,.]{0,20}\bname|registered (?:name|as)|incorporated as)\s*(?:\bis\b|[:=\u2013\u2014-])?\s*[\"'\u201c\u2018]?$", re.IGNORECASE)
_MAIL = re.compile(r"@([\w-]+(?:\.[\w-]+)+)")


def _pattern(names):
    """Known names, as they may be written on one line, with a legal form after them."""
    forms = [r"[^\w\n]{1,3}".join(map(re.escape, core)) for name in names if (core := diff._known_by(name, False))]
    legal = "|".join(sorted(diff._LEGAL, key=len, reverse=True))
    return re.compile(rf"(?<!\w)(?:{'|'.join(sorted(set(forms), key=len, reverse=True))})(?:,? (?:{legal})\b\.?)?(?!\w)", re.IGNORECASE) if forms else None


def _address(line, before):
    """The line without a street address and what follows it, and whether it held one. The town may stand on the next line,
    but a line with a street of its own is somebody else's address: "Larkfield Tills, 4 Mill Lane" under ours."""
    for match in re.finditer(r"(?:^|, |\| )(?=\d)", line):
        if _STREET.match(line, match.end()) and not (before and (not match.start() or re.match(r"\d{5}", line[match.end():]))):
            return line[:match.start()], True
    if before and (re.search(r"\d", line) or " " not in line):
        return "", False
    return line, False


def _runs(line):
    """[(words written in capitals side by side, the word before them)]"""
    run, before = [], ""
    for token in [*line.split(), "."]:
        word = token.strip(_EDGE)
        word = re.sub(r"'s?$", "", word)
        if word[:1].isupper():
            run.append(word)
            if token[-1] not in ".!?:,;)|" or token[-1] == "." and (len(word) == 1 or word.casefold() in _SHORTENED):
                continue
        elif token == "&" and run:
            continue
        if run:
            yield run, before
        run = []
        before = _OURS if token == _OURS else word.casefold()


def _short(word):
    """KPMG, but also USB: a name only where one stands."""
    return word.isupper() and len(word) <= _ACRONYM


def _is_name(run, before, lower, alone):
    """Two capital words side by side, a firm's legal form, or one word where a name stands."""
    legal, stands = any(word.replace(".", "").casefold() in _LEGAL for word in run), before in _LEADS or alone
    words = [word for word in run if word.replace(".", "").casefold() not in diff._LEGAL]
    while words and words[0].casefold() in _SMALL:
        del words[0]
    while words and words[-1].casefold() in _SMALL:
        words.pop()

    def own(word):  # a word that is no ordinary one
        plain = word.casefold()
        return ((stands or not _short(word)) and len(word) > 1 and plain not in _ORDINARY
                and (len(words) > 1 and before in _LEADS or not {plain, plain.rstrip("s"), plain + "s"} & lower))

    if not any(map(own, words)):
        return False
    if len(words) > 1 or legal and before != _OURS:
        return True
    return stands


def names(text, known, services=(), own_domain=lambda domain: False) -> list[str]:
    """The names of persons and firms in a text that are not `known`: our own, and our street. A service the reader found
    is a known one too, but not where a sender stands, in the first and last lines: a stranger's name was taken for one."""
    lines = people.bare_lines(text)
    ours, offered = _pattern(known), _pattern(services)
    lower = {word for line in lines for word in re.findall(r"[^\W\d_]+", line) if word.islower()}
    filled = [at for at, line in enumerate(lines) if line]
    first, last = {*filled[:heading.TOP]}, {*filled[-3:]}
    result, street = {}, False
    for at in filled:
        line = lines[at]
        for domain in _MAIL.findall(line) if "@" in line else ():
            if not own_domain(domain):
                result[domain] = None
        line = " ".join(word for word in line.split() if "@" not in word and "://" not in word)
        line = ours.sub(f" {_OURS} ", line) if ours else line
        if offered and (at not in first | last or price_lines.has_amount(line)):
            line = offered.sub(" . ", line)
        line, street = _address(line, street)
        words = line.split()
        for run, before in _runs(line):
            if _is_name(run, before, lower, at in last and words == run or at in first and words[:1] == run and _short(run[0])):
                result[" ".join(run)] = None
        if len(result) >= _MOST:
            break
    return list(result)[:_MOST]


def legal_name(name, text):
    """The legal name that a text gives a business: its name with a legal form, "Acme LLC" for Acme, or the name itself
    right after "legal name:" or "registered as". The name has to be all of it: not Northern Acme LLC, nor an Acme Limited
    Edition. None when the text gives only the trading name."""
    if not (core := diff._known_by(name, False)):
        return None
    called, words = False, r"[^\w\n]{1,3}".join(map(re.escape, core))
    for line in text.splitlines():
        for match in re.finditer(rf"(?<!\w){words}(?!\w)(,? ([^\W\d_]+(?:\.[^\W\d_]+)*)(?!\w))?", line, re.IGNORECASE):
            before, form = line[max(0, match.start() - _BESIDE):match.start()], (match[2] or "").replace(".", "")
            last = (before.split() or [""])[-1]
            if last == "&" or last[:1].isupper() and last[-1].isalnum() and last.casefold() not in _ORDINARY:
                continue  # the name began before it
            if (form == "gmbh" or form[:1].isupper() and form.casefold() in _LEGAL or form.isupper() and form.casefold() in diff._LEGAL - {"co", "company"}
                    ) and _ends(line, match.end(), form.casefold() in _CLEAR):
                written = " ".join(match[0].split())
                return name if diff.company_words(name) == diff.company_words(written) else written
            called |= (_CALLED_LEGAL.search(before) is not None and not re.search(r"\bnot\b|n['\u2019]t\b", before)
                       and _ends(line, match.end(2) - len(match[2]) if match[2] else match.end(), True))
    return name if called else None


def _ends(line, at, clear):
    """Whether a name ends there. After a form that is a word too, a sentence has to go on as one."""
    after = line[at:at + _BESIDE].lstrip()
    return not after[:1].isalnum() and after[:1] != "&" or bool(re.match(r"[a-z]" if clear else r"(?:is|was|has|will)\b", after))


def signed(text, people_known, street, own_domain) -> bool:
    """Whether a text holds something that is ours beside our name: our mail domain, our saved address, or the owner's or
    the saved signer's name."""
    if any(own_domain(domain) for domain in _mail_domains(text)):
        return True
    if any(diff.names_client(name, text) for name in people_known if "@" not in name):
        return True
    words, line = diff.address_words([text]), diff.address_words(street[:1])
    return len(line) > 1 and any(words[at:at + len(line)] == line for at in range(len(words)))


def _mail_domains(text):
    return {domain for word in text.split() if "@" in word for domain in _MAIL.findall(word)
            if domain.casefold().rstrip(".") not in screen.MAIL_HOSTS}
