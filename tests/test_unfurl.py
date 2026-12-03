import http.server
import threading

import pytest

from lib import safe_http, unfurl


# --- URLs -----------------------------------------------------------------------------


def test_clean_url_strips_tracking_and_fragment():
    assert (
        unfurl.clean_url("https://Shop.Example.com/p/1?utm_source=x&color=red&fbclid=abc&gclid=1#reviews")
        == "https://shop.example.com/p/1?color=red"
    )


def test_clean_url_adds_scheme_and_keeps_query_encoding():
    assert unfurl.clean_url("example.com/a?q=a%20b&UTM_Medium=y") == "https://example.com/a?q=a%20b"


@pytest.mark.parametrize(
    "url",
    ["ftp://example.com/x", "javascript:alert(1)", "https://user:pw@example.com/", "http://example.com:8080/"],
)
def test_clean_url_rejects(url):
    with pytest.raises(safe_http.FetchError):
        unfurl.clean_url(url)


def test_normalize_url_matches_equivalent_links():
    a = unfurl.normalize_url("http://www.example.com/item/?b=2&a=1&utm_campaign=z")
    b = unfurl.normalize_url("https://example.com/item?a=1&b=2")
    assert a == b == "https://example.com/item?a=1&b=2"


# --- Prices ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "amount,currency,expected",
    [
        ("49.99", "USD", (4999, "USD")),
        (49.5, "usd", (4950, "USD")),
        ("1,299.00", "USD", (129900, "USD")),
        ("1.299,95", "EUR", (129995, "EUR")),
        ("12,50", "EUR", (1250, "EUR")),
        ("1,299", "USD", (129900, "USD")),
        ("4500", "JPY", (4500, "JPY")),
        ("$25", None, (2500, None)),
        ("0.00", "USD", (None, None)),
        ("free", "USD", (None, None)),
        (None, "USD", (None, None)),
        (True, "USD", (None, None)),
        ("10", "dollars", (1000, None)),
    ],
)
def test_parse_price(amount, currency, expected):
    assert unfurl.parse_price(amount, currency) == expected


# --- Titles ---------------------------------------------------------------------------


def test_title_from_amazon_path():
    assert (
        unfurl.title_from_url("https://www.amazon.com/Sony-WH-1000XM5-Headphones/dp/B09XS7JWHH")
        == "Sony WH 1000XM5 Headphones"
    )


def test_title_from_url_without_words():
    assert unfurl.title_from_url("https://example.com/p/12345") is None


@pytest.mark.parametrize(
    "title,site,domain,expected",
    [
        ("Knitted Scarf | Etsy", "Etsy", "etsy.com", "Knitted Scarf"),
        ("Echo Dot - Amazon.com", None, "amazon.com", "Echo Dot"),
        ("Amazon.com: Echo Dot : Electronics", "Amazon.com", "amazon.com", "Echo Dot : Electronics"),
        ("Rock - Paper - Scissors", "Toys", "toys.com", "Rock - Paper - Scissors"),
        ("GitHub · Build software", "GitHub", "github.com", "Build software"),
    ],
)
def test_strip_site_suffix(title, site, domain, expected):
    assert unfurl.strip_site_suffix(title, site, domain) == expected


# --- Extraction -----------------------------------------------------------------------

PRODUCT_PAGE = """<!doctype html><html><head>
<meta charset="utf-8">
<title>Fallback title</title>
<meta property="og:title" content="Cozy Socks &amp; Mittens | Knit Shop">
<meta property="og:site_name" content="Knit Shop">
<meta property="og:image" content="/img/socks.jpg">
<meta name="description" content="Warm socks">
<link rel="icon" href="/favicon-32.png" sizes="32x32">
<link rel="icon" href="/icon.svg" type="image/svg+xml">
</head><body>
<h1>Socks</h1>
<script type="application/ld+json">
{"@context":"https://schema.org","@graph":[
  {"@type":"BreadcrumbList"},
  {"@type":"Product","name":"Cozy Socks",
   "offers":[{"@type":"AggregateOffer","lowPrice":"19.50","priceCurrency":"GBP"}]}
]}
</script>
</body></html>"""


def test_extract_product_page():
    preview = unfurl.extract("https://knit.example/p/socks", PRODUCT_PAGE)

    assert preview == {
        "title": "Cozy Socks & Mittens",
        "image_url": "https://knit.example/img/socks.jpg",
        "price_cents": 1950,
        "currency": "GBP",
        "site_name": "Knit Shop",
        "favicon_url": "https://knit.example/favicon-32.png",
        "description": "Warm socks",
        "final_url": "https://knit.example/p/socks",
        "unfurl_status": "ok",
    }


def test_extract_meta_price_and_json_ld_image():
    page = """<html><head><title>Lamp</title>
    <meta property="product:price:amount" content="1,234.00">
    <meta property="product:price:currency" content="USD">
    <script type="application/ld+json">[{"@type":["Product"],"image":[{"url":"https://cdn.example/lamp.png"}]}]</script>
    </head></html>"""
    preview = unfurl.extract("https://lamps.example/lamp", page)

    assert preview["title"] == "Lamp"
    assert preview["image_url"] == "https://cdn.example/lamp.png"
    assert (preview["price_cents"], preview["currency"]) == (123400, "USD")
    assert preview["favicon_url"] == "https://lamps.example/favicon.ico"
    assert preview["unfurl_status"] == "ok"


def test_extract_itemprop_price_and_partial():
    page = '<html><head><title>Mug</title></head><body><span itemprop="price" content="8.00"></span><meta itemprop="priceCurrency" content="CAD"></body></html>'
    preview = unfurl.extract("https://mugs.example/mug", page)

    assert (preview["price_cents"], preview["currency"]) == (800, "CAD")
    assert preview["unfurl_status"] == "partial"


def test_extract_detects_captcha_page():
    page = "<html><head><title>Robot Check</title></head></html>"
    preview = unfurl.extract("https://www.amazon.com/Sony-WH-1000XM5-Headphones/dp/B09XS7JWHH", page)

    assert preview["unfurl_status"] == "blocked"
    assert preview["title"] == "Sony WH 1000XM5 Headphones"
    assert preview["site_name"] == "amazon.com"
    assert preview["favicon_url"] == "https://www.amazon.com/favicon.ico"


def test_extract_ignores_broken_json_ld():
    page = '<html><head><meta property="og:title" content="Thing"><script type="application/ld+json">{oops</script></head></html>'
    preview = unfurl.extract("https://x.example/thing", page)

    assert preview["title"] == "Thing"
    assert preview["unfurl_status"] == "partial"


# --- SSRF guard -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "ip",
    [
        "127.0.0.1", "10.1.2.3", "172.16.0.1", "192.168.1.1", "169.254.169.254", "100.64.0.1",
        "0.0.0.0", "224.0.0.1", "::1", "fe80::1", "fc00::1", "::ffff:127.0.0.1",
        "::ffff:169.254.169.254", "64:ff9b::a9fe:a9fe", "2002:7f00:1::1",
    ],
)
def test_private_addresses_are_not_public(ip):
    assert not safe_http.is_public_ip(ip)


@pytest.mark.parametrize("ip", ["93.184.216.34", "8.8.8.8", "2606:4700:4700::1111"])
def test_public_addresses(ip):
    assert safe_http.is_public_ip(ip)


def test_fetch_refuses_loopback():
    with pytest.raises(safe_http.BlockedAddress):
        safe_http.fetch(
            "http://localhost/", accept="*/*", allowed_types=lambda t: True, max_bytes=100
        )


def test_unfurl_refuses_metadata_address():
    with pytest.raises(safe_http.BlockedAddress):
        unfurl.unfurl("http://169.254.169.254/latest/meta-data/")


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "http://169.254.169.254/latest/meta-data/")
            self.end_headers()
        elif self.path == "/big":
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<title>Big</title>" + b"x" * 300_000)
        else:
            self.send_response(200)
            self.send_header("Content-Type", "image/svg+xml")
            self.end_headers()
            self.wfile.write(b"<svg/>")

    def log_message(self, *args):
        pass


@pytest.fixture
def local_server(monkeypatch):
    """A server on 127.0.0.1 that the fetcher is told to treat as public, for one test."""
    server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    real = safe_http.is_public_ip
    monkeypatch.setattr(safe_http, "is_public_ip", lambda ip: ip == "127.0.0.1" or real(ip))
    monkeypatch.setattr(safe_http, "ALLOWED_PORTS", (80, 443, server.server_port))
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


def test_redirect_to_private_address_is_blocked(local_server):
    with pytest.raises(safe_http.BlockedAddress):
        safe_http.fetch(
            f"{local_server}/redirect", accept="*/*", allowed_types=lambda t: True, max_bytes=1000
        )


def test_body_limit(local_server):
    with pytest.raises(safe_http.FetchError):
        safe_http.fetch(
            f"{local_server}/big", accept="*/*", allowed_types=lambda t: True, max_bytes=1000
        )
    result = safe_http.fetch(
        f"{local_server}/big", accept="*/*", allowed_types=lambda t: True, max_bytes=1000, truncate=True
    )
    assert len(result.body) == 1000 and result.truncated


def test_disallowed_content_type(local_server):
    with pytest.raises(safe_http.FetchError):
        safe_http.fetch(
            f"{local_server}/img.svg",
            accept="image/*",
            allowed_types=lambda t: t.startswith("image/") and "svg" not in t,
            max_bytes=1000,
        )


def test_generic_landing_page_counts_as_blocked():
    # Amazon bounces bots to a page titled just "Amazon"
    page = '<html><head><meta property="og:title" content="Amazon"><meta property="og:image" content="https://m.media-amazon.com/x.jpg"></head></html>'
    preview = unfurl.extract(
        "https://www.amazon.com/clp/B09XS7JWHH",
        page,
        requested_url="https://www.amazon.com/Sony-WH-1000XM5-Headphones/dp/B09XS7JWHH",
    )

    assert preview["unfurl_status"] == "blocked"
    assert preview["title"] == "Sony WH 1000XM5 Headphones"
