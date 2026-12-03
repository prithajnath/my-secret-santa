"""
Link previews for wishlist items: fetch a product page and read its meta tags and
JSON-LD to get a title, image, price, site name and favicon.

`unfurl()` never raises for a bad page; a site that blocks us still gets a card with a
title guessed from the URL, so adding an item never depends on the shop cooperating.
"""

import html
import json
import re
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from urllib.parse import parse_qsl, unquote, urlencode, urljoin, urlsplit, urlunsplit

from lib import safe_http

MAX_HTML_BYTES = 1024 * 1024
MAX_PRICE_MINOR = 100_000_000

UNFURL_OK = "ok"
UNFURL_PARTIAL = "partial"
UNFURL_BLOCKED = "blocked"

# Query parameters that only track where a click came from
TRACKING_PARAMS = {"fbclid", "gclid", "dclid", "gbraid", "wbraid", "msclkid", "yclid", "mc_eid", "igshid"}
TRACKING_PREFIXES = ("utm_",)

BLOCKED_STATUSES = (401, 403, 429, 503)
BLOCKED_TITLE_RE = re.compile(
    r"robot check|access denied|just a moment|attention required|are you a robot|"
    r"captcha|verify you are (a )?human|security check|request blocked|pardon our interruption",
    re.I,
)
TITLE_SEPARATORS = (" | ", " - ", " – ", " — ", " :: ", " : ", " · ")

# ISO 4217 currencies whose minor unit isn't 1/100
CURRENCY_EXPONENTS = {
    "BIF": 0, "CLP": 0, "DJF": 0, "GNF": 0, "ISK": 0, "JPY": 0, "KMF": 0, "KRW": 0,
    "PYG": 0, "RWF": 0, "UGX": 0, "UYI": 0, "VND": 0, "VUV": 0, "XAF": 0, "XOF": 0,
    "XPF": 0, "BHD": 3, "IQD": 3, "JOD": 3, "KWD": 3, "LYD": 3, "OMR": 3, "TND": 3,
}
CURRENCY_RE = re.compile(r"^[A-Z]{3}$")


def currency_exponent(currency):
    return CURRENCY_EXPONENTS.get(currency, 2)


# --- URLs -----------------------------------------------------------------------------


def clean_url(url):
    """
    Validate a pasted link and drop tracking parameters and the fragment.

    Raises safe_http.FetchError with a user-facing message if it isn't an http(s) URL.
    """
    url = (url or "").strip()
    if "://" not in url:
        url = "https://" + url
    safe_http.check_url(url)
    parts = urlsplit(url)
    # Filter the raw pairs so the rest of the query keeps its exact encoding
    query = "&".join(
        pair
        for pair in parts.query.split("&")
        if pair and not _is_tracking_param(unquote(pair.partition("=")[0]))
    )
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path or "/", query, ""))


def _is_tracking_param(key):
    key = key.lower()
    return key in TRACKING_PARAMS or key.startswith(TRACKING_PREFIXES)


def normalize_url(url):
    """
    A key for "the same product page": cleaned, host without www., default port and
    trailing slash dropped, query parameters sorted. Used for caching and duplicates.
    """
    parts = urlsplit(clean_url(url))
    host = parts.hostname or ""
    if host.startswith("www."):
        host = host[4:]
    port = parts.port
    netloc = host if port in (None, 80, 443) else f"{host}:{port}"
    path = parts.path.rstrip("/") or "/"
    query = urlencode(sorted(parse_qsl(parts.query, keep_blank_values=True)))
    return urlunsplit(("https", netloc, path, query, ""))


def domain_of(url):
    host = urlsplit(url).hostname or ""
    return host[4:] if host.startswith("www.") else host


# --- HTML -----------------------------------------------------------------------------


class _HeadParser(HTMLParser):
    """Collects <title>, <meta>, <link> and JSON-LD from a whole document."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title = None
        self.meta = {}  # first value wins, keys lowercased
        self.icons = []  # (rel, href, sizes, type)
        self.image_src = None
        self.json_ld = []
        self.itemprops = {}
        self._in_title = False
        self._title_parts = []
        self._in_json_ld = False
        self._json_parts = []

    def handle_starttag(self, tag, attrs):
        attrs = {key.lower(): (value or "") for key, value in attrs}
        if tag == "title" and self.title is None:
            self._in_title = True
        elif tag == "meta":
            key = attrs.get("property") or attrs.get("name") or attrs.get("itemprop")
            if key and "content" in attrs:
                self.meta.setdefault(key.strip().lower(), attrs["content"])
            itemprop = attrs.get("itemprop", "").lower()
            if itemprop and "content" in attrs:
                self.itemprops.setdefault(itemprop, attrs["content"])
        elif tag == "link":
            rels = attrs.get("rel", "").lower().split()
            href = attrs.get("href")
            if not href:
                return
            if "icon" in rels or "apple-touch-icon" in rels:
                self.icons.append((rels, href, attrs.get("sizes", ""), attrs.get("type", "")))
            if "image_src" in rels and self.image_src is None:
                self.image_src = href
        elif tag == "script" and "ld+json" in attrs.get("type", "").lower():
            self._in_json_ld = True
            self._json_parts = []
        else:
            itemprop = attrs.get("itemprop", "").lower()
            if itemprop in ("price", "pricecurrency") and attrs.get("content"):
                self.itemprops.setdefault(itemprop, attrs["content"])

    def handle_endtag(self, tag):
        if tag == "title" and self._in_title:
            self._in_title = False
            self.title = "".join(self._title_parts)
        elif tag == "script" and self._in_json_ld:
            self._in_json_ld = False
            self.json_ld.append("".join(self._json_parts))

    def handle_data(self, data):
        if self._in_title:
            self._title_parts.append(data)
        elif self._in_json_ld:
            self._json_parts.append(data)


def parse_html(text):
    parser = _HeadParser()
    try:
        parser.feed(text)
        parser.close()
    except Exception:  # noqa: BLE001 - html.parser can choke on garbage; keep what we got
        pass
    if parser._in_title:
        parser.title = "".join(parser._title_parts)
    return parser


def _clean_text(value, limit=None):
    if not isinstance(value, str):
        return None
    # convert_charrefs handles most entities; meta content can still be double-encoded
    value = html.unescape(value)
    value = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", value)
    value = re.sub(r"\s+", " ", value).strip()
    if not value:
        return None
    return value[:limit] if limit else value


# --- JSON-LD --------------------------------------------------------------------------


def _types(node):
    value = node.get("@type")
    values = value if isinstance(value, list) else [value]
    return {v.split("/")[-1].lower() for v in values if isinstance(v, str)}


def _walk(node):
    if isinstance(node, list):
        for item in node:
            yield from _walk(item)
    elif isinstance(node, dict):
        yield node
        for key in ("@graph", "mainEntity", "itemListElement", "item"):
            if key in node:
                yield from _walk(node[key])


def find_products(json_ld_blocks):
    products = []
    for raw in json_ld_blocks:
        try:
            data = json.loads(raw.strip().rstrip(";"))
        except (ValueError, RecursionError):
            continue
        products.extend(node for node in _walk(data) if _types(node) & {"product", "productgroup"})
    return products


def _first_image(value):
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        for item in value:
            found = _first_image(item)
            if found:
                return found
    if isinstance(value, dict):
        return _first_image(value.get("url") or value.get("contentUrl"))
    return None


def _offer_price(offers):
    """(price, currency) from an Offer, AggregateOffer or a list of them."""
    for offer in offers if isinstance(offers, list) else [offers]:
        if not isinstance(offer, dict):
            continue
        currency = offer.get("priceCurrency")
        for key in ("price", "lowPrice", "highPrice"):
            if offer.get(key) not in (None, ""):
                return offer[key], currency
        spec = offer.get("priceSpecification")
        for spec in spec if isinstance(spec, list) else [spec]:
            if isinstance(spec, dict) and spec.get("price") not in (None, ""):
                return spec["price"], spec.get("priceCurrency") or currency
        if "offers" in offer:  # AggregateOffer.offers
            found = _offer_price(offer["offers"])
            if found[0] is not None:
                return found
    return None, None


# --- Prices ---------------------------------------------------------------------------


def parse_price(amount, currency):
    """
    Turn a price like "1,299.00" or 49.5 into (minor_units, currency), or (None, None).
    Zero and absurd prices are dropped; many shops use 0 for "see options".
    """
    currency = currency.strip().upper() if isinstance(currency, str) else None
    if currency and not CURRENCY_RE.match(currency):
        currency = None
    if isinstance(amount, bool) or amount is None:
        return None, None
    if isinstance(amount, (int, float)):
        text = repr(amount)
    else:
        text = re.sub(r"[^\d.,]", "", str(amount))
        if not text:
            return None, None
        if "," in text and "." in text:
            # Whichever separator comes last is the decimal point
            if text.rfind(",") > text.rfind("."):
                text = text.replace(".", "").replace(",", ".")
            else:
                text = text.replace(",", "")
        elif "," in text:
            whole, _, frac = text.rpartition(",")
            text = f"{whole.replace(',', '')}.{frac}" if len(frac) in (1, 2) else text.replace(",", "")
    try:
        value = Decimal(text)
    except InvalidOperation:
        return None, None
    minor = int((value * (10 ** currency_exponent(currency or "USD"))).to_integral_value())
    if not 0 < minor <= MAX_PRICE_MINOR:
        return None, None
    return minor, currency


# --- Titles ---------------------------------------------------------------------------


def strip_site_suffix(title, site_name, domain):
    """Drop " | Etsy", " - Amazon.com", "Amazon.com: " and the like."""
    if not title:
        return title
    names = {n.lower() for n in (site_name, domain, domain.split(".")[0] if domain else None) if n}
    for sep in TITLE_SEPARATORS:
        head, found, tail = title.rpartition(sep)
        if found and head and tail.strip().lower() in names:
            title = head.strip()
            break
    for name in names:
        for sep in (": ", *TITLE_SEPARATORS):
            prefix = f"{name}{sep}"
            if title.lower().startswith(prefix) and len(title) > len(prefix):
                return title[len(prefix):].strip()
    return title


_ID_SEGMENT_RE = re.compile(r"^(?=.*\d)[A-Za-z0-9]{6,}$")


def title_from_url(url):
    """
    Guess a product name from the URL path, e.g. Amazon's
    /Sony-WH-1000XM5-Headphones/dp/B09XS7JWHH -> "Sony WH 1000XM5 Headphones".
    """
    best = None
    for segment in urlsplit(url).path.split("/"):
        segment = re.sub(r"\.(html?|php|aspx?)$", "", unquote(segment), flags=re.I)
        if _ID_SEGMENT_RE.match(segment) and not re.search(r"[-_]", segment):
            continue  # an ID like B09XS7JWHH
        words = [w for w in re.split(r"[-_+\s]+", segment) if w]
        if len(words) < 2 or not any(re.search(r"[A-Za-z]{2,}", w) for w in words):
            continue
        candidate = " ".join(words)
        if best is None or len(candidate) > len(best):
            best = candidate
    return best[:120] if best else None


# --- Unfurling ------------------------------------------------------------------------


def _pick_favicon(icons, base_url):
    def score(icon):
        rels, href, sizes, mime = icon
        if "svg" in mime.lower() or href.lower().split("?")[0].endswith(".svg"):
            return -1  # the image proxy won't serve SVG
        size = max((int(n) for n in re.findall(r"(\d+)x\d+", sizes)), default=16)
        return min(size, 192) + (5 if "apple-touch-icon" in rels else 0)

    usable = [icon for icon in icons if score(icon) >= 0]
    if usable:
        return urljoin(base_url, max(usable, key=score)[1].strip())
    return urljoin(base_url, "/favicon.ico")


def _absolute(url, base):
    url = _clean_text(url)
    if not url or url.startswith("data:"):
        return None
    absolute = urljoin(base, url)
    return absolute if urlsplit(absolute).scheme in ("http", "https") else None


def empty_preview(url, status, requested_url=None):
    domain = domain_of(url)
    return {
        "title": title_from_url(requested_url or url) or title_from_url(url) or domain,
        "image_url": None,
        "price_cents": None,
        "currency": None,
        "site_name": domain,
        "favicon_url": urljoin(url, "/favicon.ico"),
        "description": None,
        "final_url": url,
        "unfurl_status": status,
    }


def extract(page_url, html_text, status=200, requested_url=None):
    """
    Build a preview from a fetched page. `page_url` is the URL after redirects;
    `requested_url` is what the user pasted, which is better for guessing a title when
    a shop bounces bots to a generic page.
    """
    doc = parse_html(html_text)
    meta = doc.meta
    domain = domain_of(page_url)
    products = find_products(doc.json_ld)
    product = products[0] if products else {}

    site_name = _clean_text(meta.get("og:site_name"), 80) or domain
    raw_title = _clean_text(meta.get("og:title") or meta.get("twitter:title"))
    has_og_title = raw_title is not None
    raw_title = raw_title or _clean_text(product.get("name")) or _clean_text(doc.title)

    image = None
    for candidate in (
        meta.get("og:image:secure_url"),
        meta.get("og:image"),
        meta.get("og:image:url"),
        meta.get("twitter:image"),
        meta.get("twitter:image:src"),
        doc.image_src,
        _first_image(product.get("image")),
    ):
        image = _absolute(candidate, page_url)
        if image:
            break

    price, currency = None, None
    if product:
        price, currency = parse_price(*_offer_price(product.get("offers")))
    if price is None:
        price, currency = parse_price(
            meta.get("product:price:amount") or meta.get("og:price:amount"),
            meta.get("product:price:currency") or meta.get("og:price:currency"),
        )
    if price is None:
        price, currency = parse_price(doc.itemprops.get("price"), doc.itemprops.get("pricecurrency"))
    if currency is None:
        price = None  # a bare number can't be shown or compared with a budget

    title = strip_site_suffix(raw_title, site_name, domain) if raw_title else None
    # A title that's just the shop's name means we got a landing page, not the product
    generic = bool(title) and title.lower() in {site_name.lower(), domain, domain.split(".")[0]}
    blocked = (
        status in BLOCKED_STATUSES
        or bool(raw_title and BLOCKED_TITLE_RE.search(raw_title))
        or (generic and not product)
    )
    if blocked:
        preview = empty_preview(page_url, UNFURL_BLOCKED, requested_url)
        preview["site_name"] = site_name
        return preview

    preview = {
        "title": (title or title_from_url(page_url) or domain)[:120],
        "image_url": image,
        "price_cents": price,
        "currency": currency if price is not None else None,
        "site_name": site_name,
        "favicon_url": _pick_favicon(doc.icons, page_url),
        "description": _clean_text(
            meta.get("og:description") or meta.get("twitter:description") or meta.get("description"),
            300,
        ),
        "final_url": page_url,
        "unfurl_status": UNFURL_OK if (has_og_title or product) and image else UNFURL_PARTIAL,
    }
    return preview


def _decode(body, charset):
    if not charset:
        match = re.search(rb"<meta[^>]+charset=[\"']?([A-Za-z0-9_\-]+)", body[:4096], re.I)
        charset = match.group(1).decode("ascii") if match else "utf-8"
    try:
        return body.decode(charset, errors="replace")
    except LookupError:
        return body.decode("utf-8", errors="replace")


def unfurl(url):
    """
    Preview a (cleaned) product URL. Raises safe_http.FetchError only for URLs we must
    not fetch at all (bad scheme, private address); every other failure becomes a
    "blocked" preview.
    """
    try:
        result = safe_http.fetch(
            url,
            accept="text/html,application/xhtml+xml;q=0.9,*/*;q=0.1",
            allowed_types=lambda t: t in ("text/html", "application/xhtml+xml"),
            max_bytes=MAX_HTML_BYTES,
            truncate=True,
        )
    except safe_http.BlockedAddress:
        raise
    except safe_http.FetchError:
        return empty_preview(url, UNFURL_BLOCKED)

    if not 200 <= result.status < 300:
        return empty_preview(result.url, UNFURL_BLOCKED, url)
    return extract(result.url, _decode(result.body, result.charset), result.status, url)
