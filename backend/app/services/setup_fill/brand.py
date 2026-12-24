"""Extract public company details from downloaded markup without executing scripts or fetching links."""
import base64
import colorsys
import json
import re
from collections import Counter
from dataclasses import dataclass, field
from html.parser import HTMLParser
from io import BytesIO
from urllib.parse import urljoin, urlsplit


@dataclass
class SiteIdentity:
    identity: dict
    evidence: dict[str, str]
    text: str
    description: str
    email: str
    logo: str
    same_as: list[str]
    links: list[str]
    stylesheets: list[str]
    colors: dict
    # Where each identity value was read, the likeliest logos in order, and the phone, which is never proposed.
    sources: dict[str, str] = field(default_factory=dict)
    logos: list[dict] = field(default_factory=list)
    phone: str = ""


def _clean(value):
    if not isinstance(value, str):
        return ""
    value = value.replace("\0", "").encode("utf-8", errors="ignore").decode()
    return " ".join(value.split())


def _plain(text):
    """Letters and digits only, to compare what two parts of a page say."""
    return re.sub(r"[\W_]+", "", text).casefold()


def same_company(one, other):
    """Whether two names are one company's, as "Brightline" and "Brightline Studio LLC" are."""
    one, other = (set(re.findall(r"\w+", _clean(name).casefold())) for name in (one, other))
    return bool(one and other) and (one <= other or other <= one)


# schema.org types that are a business. It has hundreds more (Dentist, Plumber), so any other item that names itself
# and gives an address or a phone number also counts, unless its type is one of a person, a place, a page, a listing
# or something for sale, or a more specific kind of one (SingleFamilyResidence, MusicEvent, BlogPosting). A logo or
# social links are not enough: a brand, a book and a blog post have those too. Only a company has a legal name.
_BUSINESS = frozenset(("Organization", "Corporation", "LocalBusiness", "ProfessionalService", "LegalService",
                       "FinancialService", "MedicalBusiness", "Store", "Restaurant", "NGO", "EducationalOrganization",
                       "GovernmentOrganization"))
_NOT_BUSINESS = re.compile(r"^(?:Person|Place|House|Room|Suite|City|Country|State)$|Residence|Apartment|Accommodation"
                           r"|(?:WebSite|WebPage|Product|Event|Attraction|Listing|Posting|Article|Book|Application"
                           r"|Brand|Service|ContactPoint|Offer)$")


def _kinds(item):
    types = item.get("@type")
    return {re.split("[/#:]", kind)[-1] for kind in (types if isinstance(types, list) else [types])
            if isinstance(kind, str)}


def _organization(script):
    if len(script) > 128_000:
        return {}
    try:
        data = json.loads(script)
    except (ValueError, RecursionError):
        return {}
    if isinstance(data, dict) and "@graph" in data:
        data = data["@graph"]
    items = [item for item in (data if isinstance(data, list) else [data]) if isinstance(item, dict)]
    for item in items:
        if _kinds(item) & _BUSINESS:
            return item
    for item in items:
        kinds = _kinds(item)
        if (_clean(item.get("name")) and not any(_NOT_BUSINESS.search(kind) for kind in kinds)
                and (item.get("legalName") or kinds and (item.get("address") or item.get("telephone")))):
            return item
    return {}


def _largest(srcset):
    """The address of the largest picture a srcset lists. It is split by hand and only its start is read: a page
    chooses this text, and a pattern that retries from every comma would let it hold the reader for seconds."""
    best = (0.0, "")
    for entry in re.sub(r"(?<=\d[wx]),(?=\S)", ", ", _clean(srcset)[:2000]).split(", "):
        link, _, size = entry.strip().rpartition(" ")
        if (link and size[-1:] in ("w", "x") and size[:-1].replace(".", "", 1).isdecimal()
                and not link.lower().startswith("data:")):
            best = max(best, (float(size[:-1]), link))
    return best[1]


def _image(fields):
    """A lazy-loaded image keeps its real address outside src, where a placeholder sits: an empty data: image or a
    blank file. So the lazy attributes are read first."""
    for key in ("data-src", "data-lazy-src", "data-original", "data-srcset", "src", "srcset"):
        link = _largest(fields.get(key)) if key.endswith("srcset") else _clean(fields.get(key))
        if link and not link.lower().startswith("data:"):
            return link
    return ""


def _joined(base, link):
    """One spelling for a link, so the same image is not listed twice. A malformed link stays as written."""
    try:
        return urljoin(base, link)
    except ValueError:
        return link


# What tells two versions of one logo apart in the names a site styles them by: logo-light and logo-dark.
_VERSION = re.compile(r"[-_]|light|dark|white|black|sticky|mobile|desktop|inverse|retina|default")
# Elements that sit inside a line of text. Any other tag ends the line.
_INLINE = frozenset(("a", "abbr", "b", "bdi", "bdo", "cite", "data", "em", "font", "i", "img", "mark", "script", "small",
                     "span", "strong", "sub", "sup", "svg", "time", "u", "wbr"))


class _Site(HTMLParser):
    def __init__(self):
        super().__init__()
        self.site = self.title = self.description = self.phone = self.email = self.phone_text = ""
        self.in_title = self.in_footer = self.in_address = self.json_ld = False
        self.hidden = None
        self.dialled = None
        self.company = {}
        self.visible = []
        self.rights = []
        self.rights_from = [0, 0]
        self.unnamed = False
        self.addresses = []
        self.new_line = True
        self.links = []
        self.stylesheets = []
        self.styles = []
        self.styles_size = 0
        self.in_header = self.in_nav = False
        self.apple = self.social = self.theme = self.tile = ""
        self.images = []
        self.pictures = 0
        self.first = (set(), "")
        self.social_size = {}

    def _style(self, value):
        if value and self.styles_size < 300_000:
            text = value[:300_000 - self.styles_size]
            self.styles.append(text)
            self.styles_size += len(text)


    def handle_starttag(self, tag, attrs):
        if self.hidden:
            return
        self.new_line = self.new_line or tag not in _INLINE
        self.unnamed = self.unnamed and tag in _INLINE and tag != "a"
        fields = dict(attrs)
        self._style(fields.get("style"))
        if tag in ("style", "script", "noscript", "template", "svg"):
            self.hidden = tag
            self.json_ld = tag == "script" and _clean(fields.get("type")).lower() == "application/ld+json"
        elif tag == "title":
            self.in_title = True
        elif tag == "header":
            self.in_header = True
        elif tag == "nav":
            self.in_nav = True
        elif tag == "img" and self.in_header and len(self.images) < 4 and self.pictures < 20:
            self.pictures += 1
            link = _image(fields)
            styled, alt, name = (_clean(fields.get(key)).casefold() for key in ("class", "alt", "id"))
            if (link and len(link) <= 2048 and link not in self.images
                    and any("logo" in text for text in (styled, alt, name, link.casefold()))):
                # The first is the site's logo. A later one is listed only as another version of it, such as the
                # dark one for a sticky header: it is styled as the same logo or described in the same words. A
                # strip of client logos in the same header is neither.
                marks = ({_VERSION.sub("", word) for word in styled.split() if "logo" in word}, alt)
                if not self.images:
                    self.first = marks
                if not self.images or marks[0] & self.first[0] or (alt and alt == self.first[1]):
                    self.images.append(link)
        elif tag == "link":
            rel = _clean(fields.get("rel")).lower().split()
            href = _clean(fields.get("href"))
            if "apple-touch-icon" in rel and not self.apple:
                self.apple = href
            if "stylesheet" in rel and href and len(href) <= 2048 and len(self.stylesheets) < 20:
                self.stylesheets.append(href)
        elif tag == "footer":
            self.in_footer = True
        elif tag == "address":
            # Each element is read on its own, so that two offices are seen as two.
            self.in_address = len(self.addresses) < 64
            if self.in_address:
                self.addresses.append([])
        elif tag == "meta":
            key = _clean(fields.get("property") or fields.get("name")).lower()
            if key == "theme-color" and not self.theme:
                self.theme = _clean(fields.get("content"))
            elif key == "msapplication-tilecolor" and not self.tile:
                self.tile = _clean(fields.get("content"))
            elif key == "og:image" and not self.social:
                self.social = _clean(fields.get("content"))
            elif key in ("og:image:width", "og:image:height"):
                self.social_size.setdefault(key[9:], _clean(fields.get("content")))
            elif key == "og:site_name":
                self.site = _clean(fields.get("content"))
            elif key == "description":
                self.description = _clean(fields.get("content"))
        elif tag == "a":
            link = _clean(fields.get("href")).partition("?")[0]
            if len(link) <= 2048 and len(self.links) < 50 and re.search(
                    r"/(?:about(?:-us|-me)?|contact(?:-us)?|services|work|team|case-studies)/?$", "/" + link.lower()):
                self.links.append(link)
            if link.lower().startswith("tel:") and not self.phone:
                self.phone = link[4:]
                self.dialled = []
            elif link.lower().startswith("mailto:") and not self.email:
                self.email = link[7:]

    def handle_endtag(self, tag):
        self.new_line = self.new_line or not self.hidden and tag not in _INLINE
        self.unnamed = self.unnamed and (bool(self.hidden) or tag in _INLINE and tag != "a")
        if tag == self.hidden:
            self.hidden = None
            self.json_ld = False
        elif tag == "title":
            self.in_title = False
        elif tag == "header":
            self.in_header = False
        elif tag == "nav":
            self.in_nav = False
        elif tag == "footer":
            self.in_footer = False
        elif tag == "address":
            self.in_address = False
        elif tag == "a" and self.dialled is not None:
            # A site shows "(555) 010-0123" where its link holds "5550100123".
            self.phone_text = " ".join(self.dialled)
            self.dialled = None

    def handle_data(self, data):
        if self.json_ld and not self.company:
            self.company = _organization(data)
        if self.hidden == "style":
            self._style(data)
        if self.hidden or self.in_nav or not (text := _clean(data)):
            return
        if self.in_title:
            self.title = text
        else:
            self.visible.append(text)
            if self.dialled is not None and len(self.dialled) < 4:
                self.dialled.append(text)
            if self.unnamed or "©" in text and self.rights_from[self.in_footer] < 16:
                # A copyright line whose year or owner sits in an element of its own, as in "© <span>2026</span>
                # Brightline", is read on until it names its owner. It is not read across a link, which is as often
                # the first of the privacy and terms links as it is the owner, nor into the next block.
                if self.unnamed:
                    self.rights[-1][1] = f"{self.rights[-1][1]} {text}"[:400]
                else:
                    self.rights.append([self.in_footer, text[:400]])
                    self.rights_from[self.in_footer] += 1
                self.unnamed = len(self.rights[-1][1]) < 400 and not _owner(self.rights[-1][1])
            if self.in_address:
                # "Salem", ",", "OR" and "97301", each in its own element, are one line of the address.
                lines = self.addresses[-1]
                if lines and not self.new_line:
                    lines[-1] = f"{lines[-1]} {text}"[:400]
                elif len(lines) < 24:
                    lines.append(text)
                self.new_line = False


def _address(value):
    if isinstance(value, str):
        return value.splitlines()
    if not isinstance(value, dict):
        return []
    country = value.get("addressCountry")
    if isinstance(country, dict):
        country = country.get("name")
    city = " ".join(_clean(value.get(k)) for k in ("addressLocality", "addressRegion", "postalCode"))
    return [value.get("streetAddress"), city, country]


def phone_like(text):
    """A phone number, however it is spaced or labelled. A ZIP code is not one."""
    text = _clean(text)
    if len(text) > 60 or re.fullmatch(r"\d{5}(?:-\d{4})?", text):
        return False
    number = re.fullmatch(r"(?:(?:tel|telephone|phone|fax|mobile|cell|call(?: us)?)\b[\s:.]*)?([\d\s+().\-/]+?)"
                          r"(?:\s*(?:ext\.?|extension|x|#)\s*\d{1,6})?", text, re.IGNORECASE)
    return bool(number) and 8 <= sum(char.isdigit() for char in number[1]) <= 15


def _phone_in(line):
    """A phone number anywhere in a line, as in "Office: 503-555-0188" or "512 967 3270 (office)". Two plain numbers
    side by side are not one: a ZIP code with its four more digits, a range of suites, a suite beside a street number."""
    if phone_like(line):
        return True
    for run in re.findall(r"(?<![\w.])[+(]?\d[\d\s().\-/]{5,}\d(?!\w)", line):
        if 8 <= sum(char.isdigit() for char in run) <= 15 and not re.fullmatch(r"\d+[\s-]+\d+", run):
            return True
    return False


_STATES = frozenset("AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY "
                    "NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY PR GU VI AS MP".split())
_CITY = re.compile(r"[A-Za-z][A-Za-z .'-]{1,60}?,? ([A-Z]{2}) \d{5}(?:-\d{4})?")
_STREET = re.compile(r"\d+[A-Za-z]?(?:-\d+)? [^\W_]")


def _street(line):
    """A line that starts with a street number and is nothing else: not a year before a copyright sign, a label, an
    email, a phone number or the city line itself."""
    return (len(line) <= 160 and bool(_STREET.match(line)) and not line.endswith(":") and "@" not in line
            and "©" not in line and not _phone_in(line) and not _CITY.fullmatch(line))


def _visible_address(visible):
    """A guess, so it must be the only reading: one US city line on the page, under a line that starts with a street
    number. Two offices, or a city with no street above it, give no address."""
    cities, found = set(), []
    for above, line in zip(["", *visible], visible):
        above, line = above.rstrip(" ,"), line.rstrip(" ,")
        city = _CITY.fullmatch(line)
        if not city or city[1] not in _STATES:
            continue
        cities.add(_plain(line))
        if _street(above):
            found.append([above, line])
    if len(cities) == 1 and len({_plain(street) for street, _ in found}) == 1:
        return found[0]
    return []


def _marked_address(blocks, said):
    """What the page's <address> elements give, and whether it reads as one street address. The element holds any
    contact detail, an author's name included, so a label left dangling, an email and a phone number are left out, and
    nothing after the city line is kept. Lines without a number are not an address, and two different blocks are two
    offices: neither is proposed. Only a street line over a city line is the site's own statement. Any other block is
    a guess."""
    found = {}
    for block in blocks:
        lines, city = [], None
        for text in block:
            line = re.sub(r"\s+([,.;])", r"\1", _clean(text)).rstrip(" ,")
            plain = _plain(line)
            if (not line or len(line) > 160 or line.endswith(":") or "@" in line or _phone_in(line)
                    or any(plain == number or len(number) > 6 and number in plain for number in said)):
                continue
            lines.append(line)
            city = _CITY.fullmatch(line)
            if city and city[1] in _STATES:
                break
        # An address has a line that starts with a number or holds a postal code. A byline with a date has neither.
        if not any(re.match(r"\d", line) or re.search(r"\b\d{5}\b", line) for line in lines):
            continue
        street = next((at for at, line in enumerate(lines[:-1]) if _street(line)), None)
        stated = bool(city) and city[1] in _STATES and street is not None and len(lines) - street <= 6
        lines = lines[street:] if stated else lines[:6]
        found.setdefault(_plain("".join(lines)), (lines, stated))
    return next(iter(found.values())) if len(found) == 1 else ([], False)


# Where an agency's credit starts: "Site designed by", "Website by", "Powered by". A company can be called Austin
# Website Design Co, so the word "by" is what makes it a credit.
_CREDIT = re.compile(r"\b(?:(?:web\s?site|site|web)\s+)?(?:(?:proudly|lovingly|beautifully|expertly)\s+)?"
                     r"(?:design(?:ed)?\s*(?:&|and)\s*)?(?:design(?:ed)?|develop(?:ed|ment)?|power(?:ed)?|built|made"
                     r"|created|crafted|handcrafted|hosted|maintained)\s+by\b|\b(?:web\s?site|site|theme)\s+by\b",
                     re.IGNORECASE)
_RIGHTS = re.compile(r"©|\(c\)|\bcopyright\b|\ball rights reserved\b|\b(?:19|20)\d\d\b", re.IGNORECASE)


def _owner(text):
    """Whether a copyright line names anyone: more than the sign, the year and "All rights reserved"."""
    return bool(_plain(_RIGHTS.sub(" ", text)))


def _footer(line):
    """The site's own words from a copyright line: no agency credit, no separator left dangling by a link, and
    nothing at all when the line names nobody. A credit is cut from where it starts, so the owner's words before it in
    the same sentence stay."""
    marks = Counter(re.findall("[|·•]", line)).most_common(1)
    parts = [part.strip() for part in re.split("[|·•]", _clean(line))]
    kept, owner = [], False
    for at, part in enumerate(parts):
        credit = _CREDIT.search(part)
        # "Built By Design LLC", straight after the year and with its rights reserved, is the owner and not a credit.
        if credit and (owner or _owner(part[:credit.start()]) or "rights reserved" not in " ".join(
                (part[credit.end():], *parts[at + 1:])).casefold()):
            part = part[:credit.start()].strip(" –—-/,:;")
        if part:
            kept.append(part)
            owner = owner or _owner(part)
    return (f" {marks[0][0]} " if marks else " ").join(kept).strip(" |·•–—-/,:;") if owner else ""


_PAGES = frozenset(("home", "homepage", "welcome", "about", "aboutus", "contact", "contactus", "services", "blog"))


def _site_name(title, host):
    """The company's part of a page title such as "Print for schools | Brightline": the part that matches the
    site's address, else the shortest part that is not the name of a page."""
    parts = [part.strip() for part in re.split(r" \| | - | – | — | · |: ", title) if _plain(part)]
    labels = {_plain(label) for label in host.split(".")[:-1]} - {"www", "shop", "store", "blog", "app", "co", ""}
    for part in parts:
        if _plain(part) in labels:
            return part
    return min([part for part in parts if _plain(part) not in _PAGES] or parts, key=len, default="")


def _logos(logo, site, base):
    """Likeliest first: the logo the site names, the images in its header, a sharing image that looks like a wordmark,
    and last its small square icon."""
    width, height = (int(size) if size.isdecimal() and len(size) < 7 else 0
                     for size in (site.social_size.get(side, "") for side in ("width", "height")))
    found = [(_clean(logo.get("url") if isinstance(logo, dict) else logo), "structured")]
    found += [(link, "header") for link in site.images]
    if "logo" in site.social.partition("?")[0].rsplit("/", 1)[-1].casefold() or width >= 2.5 * height > 0:
        found.append((site.social, "social"))
    found.append((site.apple, "icon"))
    logos, seen = [], set()
    for link, source in found:
        # A header image that is also the sharing image is listed once, as the header image it is.
        if link and len(link) <= 2048 and (address := _joined(base, link)) not in seen:
            seen.add(address)
            logos.append({"url": link, "source": source})
    return logos


def read_identity(html: str, url: str) -> SiteIdentity:
    site = _Site()
    site.feed(html)
    site.close()
    company = site.company
    # Never save a URL's query, fragment or path, which may contain personal tokens.
    location = urlsplit(url)
    identity = {}
    evidence = {}
    sources = {}

    def add(key, text, limit, source, seen=None):
        value = _clean(text)
        if value and len(value) <= limit:
            identity[key] = value
            evidence[key] = seen or value
            sources[key] = source

    add("website", f"{location.scheme}://{location.netloc}/", 200, "url")
    if name := _clean(company.get("name")):
        add("prepared_by", name, 120, "structured")
    elif site.site:
        add("prepared_by", site.site, 120, "site_name")
    else:
        add("prepared_by", _site_name(site.title, location.hostname or ""), 120, "title", site.title[:300])
    add("legal_name", company.get("legalName"), 160, "structured")
    # The copyright line is the footer element's. Only a page without one is searched for another such line, which
    # may then be a photographer's or a quoted customer's.
    rights = [line for inside, line in site.rights if inside] or [line for _, line in site.rights]
    add("footer", next((footer for line in rights if (footer := _footer(line))), None), 160, "copyright")
    listed = _clean(company.get("telephone"))
    said = {_plain(text) for text in (listed, site.phone, site.phone_text)} - {""}
    # A phone number is never a line of the address, however the site marks it up.
    stated = [line for value in _address(company.get("address")) if (line := _clean(value)) and len(line) <= 160
              and not phone_like(line) and _plain(line) not in said][:6]
    marked, plain = _marked_address(site.addresses, said)
    for source, lines in (("structured", stated), ("address_element", marked if plain else []),
                          ("text", _visible_address(site.visible)), ("text", marked)):
        if lines:
            identity["address_lines"] = lines
            evidence["address_lines"] = "\n".join(lines)
            sources["address_lines"] = source
            break
    phone = listed or (site.phone_text if phone_like(site.phone_text) else site.phone)
    logos = _logos(company.get("logo"), site, url)
    links = company.get("sameAs", [])
    return SiteIdentity(identity, evidence, "\n".join(site.visible)[:40_000], site.description[:1000],
                        (_clean(company.get("email")) or site.email)[:320],
                        logos[0]["url"] if logos else "",
                        [_clean(x)[:2048] for x in (links[:10] if isinstance(links, list) else [links]) if _clean(x)],
                        site.links, site.stylesheets, css_colors("\n".join(site.styles), site.theme, site.tile),
                        sources, logos, phone[:40])


def _hex(rgb):
    return "#" + "".join(f"{v:02X}" for v in rgb)


def _rgb(value):
    return tuple(bytes.fromhex(value[1:]))


def _color(text):
    if not re.fullmatch("#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})", text):
        return None
    value = text.upper() if len(text) == 7 else "#" + "".join(c * 2 for c in text[1:]).upper()
    rgb = _rgb(value)
    return value if max(rgb) - min(rgb) > 16 else None


# WordPress defines these on every site, whatever its brand.
_WORDPRESS = re.compile(
    r"(?<![\w-])--(?:wp-admin-[\w-]*|wp-block-synced-color[\w-]*|wp--preset--color--(?:pale-pink|vivid-red"
    r"|luminous-vivid-orange|luminous-vivid-amber|light-green-cyan|vivid-green-cyan|pale-cyan-blue|vivid-cyan-blue"
    r"|vivid-purple|cyan-bluish-gray))\s*:[^;{}\n]*")
_DEFINITION = re.compile(r"(?<![\w-])(--[\w-]{1,80})\s*:\s*([^;{}\n]{1,200})")
_USE = re.compile(r"var\(\s*(--[\w-]{1,80})")
# A component library names roles for its own defaults: Bootstrap's --bs-primary is the same blue on every site that
# bundles it, whatever file or inline block it sits in.
_LIBRARY = ("--bs-", "--mdc-", "--mat-", "--md-", "--ion-", "--el-", "--ant-", "--wc-", "--fa-", "--swiper-", "--tw-",
            "--chakra-", "--mantine-", "--mui-", "--pico-", "--bulma-", "--sl-")
# Not the role itself: a step of its shade scale (--primary-50), the color of text placed on it (--on-primary), or
# what it turns into when pointed at (--primary-hover, a theme's --highlight-alt).
_NOT_ROLE = re.compile(r"-on-(?:accent|highlight|primary|brand)|(?:accent|highlight|primary|brand)[-_]?(?:\d|hover|active"
                       r"|focus|alt|dark|light|text|foreground|contrast|rgb|hsl|alpha|muted|subtle|tint|shade)")


def _uses(css):
    """The CSS without its var(...) expressions, and how often each variable is used. A fallback inside one is never
    counted: it is the theme's default, which shows only on a site that sets no color of its own."""
    used, kept, position = Counter(), [], 0
    for use in _USE.finditer(css):
        if use.start() < position:
            continue
        depth, end = 1, use.end()
        while depth and end < min(len(css), use.end() + 400):
            depth += (css[end] == "(") - (css[end] == ")")
            end += 1
        used[use[1]] += 1
        kept.append(css[position:use.start()])
        position = end
    kept.append(css[position:])
    return " ".join(kept), used


def css_colors(css, theme="", tile=""):
    """Keep only small tables from each stylesheet: brand hints by role, literal colors, and the variables it defines
    and uses. palette() resolves the variables, because a stylesheet often uses ones that only the page defines.
    The two colors a page gives to browsers are kept apart: they are single colors, and one is often a default."""
    css = _WORDPRESS.sub(" ", css)
    named, defined = [], {}
    for name, text in _DEFINITION.findall(css):
        color = re.match(r"#[0-9a-fA-F]+\b", text)
        other = _USE.match(text)
        value = _color(color[0]) if color else other[1] if other else None
        if not value:
            continue
        if len(defined) < 256:
            defined.setdefault(name, value)
        lowered = name.lower()
        role = next((role for role in ("accent", "highlight", "primary", "brand") if role in lowered), None)
        if role and len(named) < 32 and not lowered.startswith(_LIBRARY) and not _NOT_ROLE.search(lowered):
            named.append(["primary" if role == "brand" else role, value])
    literal, used = _uses(css)
    counts = Counter(value for raw in re.findall(r"#[0-9a-fA-F]{3,6}\b", literal) if (value := _color(raw)))
    return {"named": named, "counts": dict(counts.most_common(64)), "defined": defined,
            "used": dict(used.most_common(256)), "theme": _color(theme), "tile": _color(tile)}


def _contrast(color, minimum):
    from app.schemas.org_settings import contrast_with_white

    hue, lightness, saturation = colorsys.rgb_to_hls(*(v / 255 for v in _rgb(color)))
    while contrast_with_white(color) < minimum and lightness > 0:
        lightness = max(0, lightness - .01)
        color = _hex(round(v * 255) for v in colorsys.hls_to_rgb(hue, lightness, saturation))
    return color


def palette(sources, logo):
    """A color for each role, the same colors darkened to carry white text, and how each was chosen: the browser
    "theme" color the page states, "named" by the site for that role, most used in its styles ("frequency"), taken
    from the logo ("logo"), or, when nothing else is known, the "tile" color the page gives to browsers. That one is
    last because the tool that makes a site's icons fills it in with its own default."""
    from app.schemas.org_settings import MIN_CONTRAST_WITH_WHITE

    defined = {}
    for source in sources:
        for name, value in source.get("defined", {}).items():
            defined.setdefault(name, value)

    def resolve(value):
        for _ in range(8):
            if not value or value.startswith("#"):
                return value
            value = defined.get(value)
        return None

    chosen, how, counts = {}, {}, Counter()
    for source in sources:
        if "primary" not in chosen and (color := source.get("theme")):
            chosen["primary"], how["primary"] = color, "theme"
        for role, value in source["named"]:
            if role not in chosen and (color := resolve(value)):
                chosen[role], how[role] = color, "named"
        counts.update(source["counts"])
        for name, count in source.get("used", {}).items():
            if color := resolve(name):
                counts[color] += count
    ranked, guess = [value for value, _ in counts.most_common()], "frequency"
    if not ranked:
        ranked, guess = logo, "logo"
    for role in MIN_CONTRAST_WITH_WHITE:
        available = next((color for color in ranked if color not in chosen.values()), None)
        if role not in chosen and available:
            chosen[role], how[role] = available, guess
    if "primary" not in chosen and (tile := next((color for source in sources if (color := source.get("tile"))), None)):
        chosen["primary"], how["primary"] = tile, "tile"
    originals = {role: chosen[role] for role in MIN_CONTRAST_WITH_WHITE if role in chosen}
    return originals, {role: _contrast(value, MIN_CONTRAST_WITH_WHITE[role]) for role, value in originals.items()}, how


def _lost_on_white(image):
    """How much of a logo disappears on a white page: the share of its opaque pixels that are near white and reach
    the transparent background, directly or through other such pixels. White lettering inside a solid badge is not
    reached, and an image with no transparency loses nothing. Nor does one whose darker part never touches the
    transparent background: the white around it is then a card or an outline that the picture brings along. On a
    small preview a thin outline is a pixel wide and broken in places, so near white that lies within two pixels of
    the darker part is not counted either: what goes missing there is an edge, and the shape it surrounds stays."""
    from PIL import Image, ImageFilter

    width = image.width
    clear = [value <= 128 for value in image.getchannel("A").tobytes()]
    pale = [value > 216 for value in image.convert("L").tobytes()]
    ink = Image.frombytes("L", image.size, bytes(255 * (not hidden and not light) for hidden, light in zip(clear, pale)))
    edge = ink.filter(ImageFilter.MaxFilter(5)).tobytes()
    seen = bytearray(clear)
    queue = [index for index, value in enumerate(clear) if value]
    lost, exposed = 0, False
    while queue:
        index = queue.pop()
        column = index % width
        for near in (index - width, index + width, index - 1 if column else -1, index + 1 if column + 1 < width else -1):
            if not 0 <= near < len(seen) or seen[near]:
                continue
            if pale[near]:
                seen[near] = 1
                lost += not edge[near]
                queue.append(near)
            elif clear[index]:
                exposed = True
    opaque = len(clear) - sum(clear)
    dark = sum(not hidden and not light for hidden, light in zip(clear, pale))
    return round(lost / opaque, 3) if opaque and (exposed or dark * 100 <= opaque) else 0.0


def convert_logo(data):
    """Child only. Apply the stricter upload pixel limit, then bound both normalized images."""
    from PIL import Image

    from app.services.image_guard import LOGO_MAX_BYTES, normalize_in_child

    with Image.open(BytesIO(normalize_in_child(data))) as normalized:
        image = normalized.convert("RGBA")
    result = {}
    for key, size in (("png", 1600), ("preview", 200)):
        image.thumbnail((size, size), Image.Resampling.LANCZOS)
        if key == "png":
            result["width"], result["height"] = image.size
        buffer = BytesIO()
        image.save(buffer, format="PNG")
        if buffer.tell() >= LOGO_MAX_BYTES:
            raise ValueError
        result[key] = base64.b64encode(buffer.getvalue()).decode("ascii")
    colors = image.quantize(colors=8).convert("RGBA").getcolors()
    result["palette"] = list(dict.fromkeys(value for _, rgb in sorted(colors, reverse=True)
                                           if rgb[3] > 128 and (value := _color(_hex(rgb[:3])))))
    result["near_white"] = _lost_on_white(image)
    return result
