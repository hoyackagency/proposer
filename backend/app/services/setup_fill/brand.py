"""Extract public company details from downloaded markup without executing scripts or fetching links."""
import base64
import colorsys
import json
import re
from collections import Counter
from dataclasses import dataclass
from html.parser import HTMLParser
from io import BytesIO
from urllib.parse import urlsplit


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


def _clean(value):
    if not isinstance(value, str):
        return ""
    value = value.replace("\0", "").encode("utf-8", errors="ignore").decode()
    return " ".join(value.split())


def _organization(script):
    if len(script) > 128_000:
        return {}
    try:
        data = json.loads(script)
    except (ValueError, RecursionError):
        return {}
    if isinstance(data, dict) and "@graph" in data:
        data = data["@graph"]
    for item in data if isinstance(data, list) else [data]:
        if not isinstance(item, dict):
            continue
        types = item.get("@type")
        if any(kind in ("Organization", "LocalBusiness", "Corporation")
               for kind in (types if isinstance(types, list) else [types])):
            return item
    return {}


class _Site(HTMLParser):
    def __init__(self):
        super().__init__()
        self.site = self.title = self.description = self.phone = self.email = ""
        self.in_title = self.in_footer = self.in_address = self.json_ld = False
        self.hidden = None
        self.company = {}
        self.visible = []
        self.footer = []
        self.address = []
        self.links = []
        self.stylesheets = []
        self.styles = []
        self.styles_size = 0
        self.in_header = self.in_nav = False
        self.apple = self.social = self.image = self.theme = ""

    def _style(self, value):
        if value and self.styles_size < 300_000:
            text = value[:300_000 - self.styles_size]
            self.styles.append(text)
            self.styles_size += len(text)


    def handle_starttag(self, tag, attrs):
        if self.hidden:
            return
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
        elif tag == "img" and self.in_header and not self.image:
            if any("logo" in _clean(fields.get(key)).casefold() for key in ("class", "alt", "id", "src")):
                self.image = _clean(fields.get("src"))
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
            self.in_address = True
        elif tag == "meta":
            key = _clean(fields.get("property") or fields.get("name")).lower()
            if key in ("theme-color", "msapplication-tilecolor") and not self.theme:
                self.theme = _clean(fields.get("content"))
            elif key == "og:image":
                self.social = _clean(fields.get("content"))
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
            elif link.lower().startswith("mailto:") and not self.email:
                self.email = link[7:]

    def handle_endtag(self, tag):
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
            if self.in_footer:
                self.footer.append(text)
            if self.in_address:
                self.address.append(text)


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


def read_identity(html: str, url: str) -> SiteIdentity:
    site = _Site()
    site.feed(html)
    site.close()
    company = site.company
    # Never save a URL's query, fragment or path, which may contain personal tokens.
    location = urlsplit(url)
    identity = {}
    evidence = {}

    def add(key, text, limit):
        value = _clean(text)
        if value and len(value) <= limit:
            identity[key] = evidence[key] = value

    add("website", f"{location.scheme}://{location.netloc}/", 200)
    add("prepared_by", _clean(company.get("name")) or site.site or site.title, 120)
    add("legal_name", company.get("legalName"), 160)
    footer = next((line for line in site.footer if "©" in line), None)
    add("footer", footer or next((line for line in site.visible if "©" in line), None), 160)
    phone = _clean(company.get("telephone")) or site.phone
    address = _address(company.get("address")) or site.address
    lines = [line for value in address if (line := _clean(value)) and len(line) <= 160][:6]
    if phone and len(phone) <= 160 and phone not in lines:
        lines = [*lines[:5], phone]
    if lines:
        identity["address_lines"] = lines
        evidence["address_lines"] = "\n".join(lines)
    logo = company.get("logo")
    links = company.get("sameAs", [])
    logo = _clean(logo.get("url") if isinstance(logo, dict) else logo) or site.apple or site.social or site.image
    return SiteIdentity(identity, evidence, "\n".join(site.visible)[:40_000], site.description[:1000],
                        (_clean(company.get("email")) or site.email)[:320],
                        logo[:2048],
                        [_clean(x)[:2048] for x in (links[:10] if isinstance(links, list) else [links]) if _clean(x)],
                        site.links, site.stylesheets, css_colors("\n".join(site.styles), site.theme))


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


def css_colors(css, theme=""):
    """Keep only a small histogram and named brand hints from each stylesheet."""
    named = {}
    if primary := _color(theme):
        named["primary"] = primary
    for name, raw in re.findall(r"--([\w-]{1,80})\s*:\s*(#[0-9a-fA-F]{3,6})\b", css):
        color = _color(raw)
        if color:
            for role in ("accent", "highlight", "primary", "brand"):
                if role in name.lower():
                    named.setdefault("primary" if role == "brand" else role, color)
                    break
    counts = Counter(value for raw in re.findall(r"#[0-9a-fA-F]{3,6}\b", css) if (value := _color(raw)))
    return {"named": named, "counts": dict(counts.most_common(64))}


def _contrast(color, minimum):
    from app.schemas.org_settings import contrast_with_white

    hue, lightness, saturation = colorsys.rgb_to_hls(*(v / 255 for v in _rgb(color)))
    while contrast_with_white(color) < minimum and lightness > 0:
        lightness = max(0, lightness - .01)
        color = _hex(round(v * 255) for v in colorsys.hls_to_rgb(hue, lightness, saturation))
    return color


def palette(sources, logo):
    from app.schemas.org_settings import MIN_CONTRAST_WITH_WHITE

    originals, counts = {}, Counter()
    for source in sources:
        for role, color in source["named"].items():
            originals.setdefault(role, color)
        counts.update(source["counts"])
    ranked = [value for value, _ in counts.most_common()] or logo
    for role in MIN_CONTRAST_WITH_WHITE:
        available = next((color for color in ranked if color not in originals.values()), None)
        if role not in originals and available:
            originals[role] = available
    return originals, {role: _contrast(value, MIN_CONTRAST_WITH_WHITE[role]) for role, value in originals.items()}


def convert_logo(data):
    """Child only. Apply the stricter upload pixel limit, then bound both normalized images."""
    from PIL import Image

    from app.services.image_guard import LOGO_MAX_BYTES, normalize_in_child

    with Image.open(BytesIO(normalize_in_child(data))) as normalized:
        image = normalized.convert("RGBA")
    result = {}
    for key, size in (("png", 1600), ("preview", 200)):
        image.thumbnail((size, size), Image.Resampling.LANCZOS)
        buffer = BytesIO()
        image.save(buffer, format="PNG")
        if buffer.tell() >= LOGO_MAX_BYTES:
            raise ValueError
        result[key] = base64.b64encode(buffer.getvalue()).decode("ascii")
    colors = image.quantize(colors=8).convert("RGBA").getcolors()
    result["palette"] = [value for _, rgb in sorted(colors, reverse=True)
                         if rgb[3] > 128 and (value := _color(_hex(rgb[:3])))]
    return result
