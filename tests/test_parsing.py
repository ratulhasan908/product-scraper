import pytest

from conftest import read_fixture
from discovery import find_next_page, parse_sitemap
from parsers import get_link_pattern_for_url, make_soup, parse_product
from structured import extract_meta_product, parse_price


@pytest.mark.parametrize(
    "raw, amount, currency",
    [
        ("$1,299.99", 1299.99, "USD"),
        ("1.299,99 €", 1299.99, "EUR"),
        ("12,99 €", 12.99, "EUR"),
        ("About 190 EUR", 190.0, "EUR"),
        ("৳ 45,000", 45000.0, "BDT"),
        ("Rs. 79,999", 79999.0, "INR"),
        ("£ 1 163.02", 1163.02, "GBP"),
        ("$ 426.59 / € 484.00 / £ 441.32", 426.59, "USD"),
        ("C$ 99", 99.0, "CAD"),
        (799, 799.0, None),
        ("0.99", 0.99, None),
    ],
)
def test_parse_price(raw, amount, currency):
    price = parse_price(raw)
    assert price["amount"] == pytest.approx(amount)
    assert price["currency"] == currency


@pytest.mark.parametrize("raw", [None, "", "Free", "Call for price"])
def test_parse_price_none(raw):
    assert parse_price(raw) is None


def test_generic_product_with_json_ld():
    url = "https://shop.example.com/p/blender-x2"
    p = parse_product(read_fixture("shop_product.html"), url)
    assert p["name"] == "Acme Rocket Blender X2"
    assert p["brand"] == "Acme"
    assert p["sku"] == "ACM-X2"
    assert p["gtin"] == "0123456789012"
    assert p["price"] == {"amount": 1299.5, "currency": "USD", "raw": "1299.50"}
    assert p["availability"] == "in_stock"
    assert p["rating"] == {"value": 4.6, "count": 87}
    assert p["category"] == "Kitchen > Blenders"
    assert p["specs"]["Technical details"]["Power"] == "1200 W"
    assert p["specs"]["Properties"]["Color"] == "Red"
    assert p["image_urls"][0] == "https://shop.example.com/img/blender-main.png"


def test_gsmarena_parser_and_price_from_specs():
    url = "https://www.gsmarena.com/google_pixel_10_5g-13979.php"
    p = parse_product(read_fixture("gsmarena_like.html"), url)
    assert p["name"] == "Google Pixel 10"
    assert p["brand"] == "Google"
    assert p["specs"]["Network"]["Technology"] == "GSM / LTE / 5G | mmWave"
    assert p["price"]["amount"] == pytest.approx(426.59)
    assert p["price"]["currency"] == "USD"
    assert p["image_urls"] == ["https://fdn2.gsmarena.com/vv/bigpic/google-pixel-10-.jpg"]


def test_dl_specs_and_og_price_meta():
    html = """<html><head>
      <meta property="product:price:amount" content="49.90">
      <meta property="product:price:currency" content="EUR">
      <meta property="product:availability" content="out of stock">
    </head><body><h1>Widget</h1><h2>Specs</h2>
      <dl><dt>Weight</dt><dd>200 g</dd><dt>Color</dt><dd>Blue</dd></dl></body></html>"""
    p = parse_product(html, "https://x.example/widget")
    assert p["specs"] == {"Specs": {"Weight": "200 g", "Color": "Blue"}}
    assert p["price"]["amount"] == 49.9 and p["price"]["currency"] == "EUR"
    assert p["availability"] == "out_of_stock"


def test_microdata_price():
    html = '<div itemscope><span itemprop="price" content="19.95"></span><meta itemprop="priceCurrency" content="GBP"><link itemprop="availability" href="https://schema.org/PreOrder"></div>'
    meta = extract_meta_product(make_soup(html))
    assert meta["price"]["amount"] == 19.95 and meta["price"]["currency"] == "GBP"
    assert meta["availability"] == "preorder"


def test_broken_json_ld_is_ignored():
    html = '<html><head><script type="application/ld+json">{not json</script></head><body><h1>Thing</h1></body></html>'
    p = parse_product(html, "https://x.example/thing")
    assert p["name"] == "Thing" and p["price"] is None


@pytest.mark.parametrize(
    "html, expected",
    [
        ('<link rel="next" href="/c?page=2">', "https://s.example/c?page=2"),
        ('<a class="prevnextbutton" title="Next page" href="p2.php">&gt;</a>', "https://s.example/p2.php"),
        ('<a href="/c/3" aria-label="Next">3</a>', "https://s.example/c/3"),
        ('<a href="/c/4">Next »</a>', "https://s.example/c/4"),
        ('<a href="/c/0" title="Previous page">Prev</a>', None),
    ],
)
def test_find_next_page(html, expected):
    assert find_next_page(make_soup(html), "https://s.example/c") == expected


def test_gsmarena_link_pattern():
    import re

    pat = re.compile(get_link_pattern_for_url("https://www.gsmarena.com/samsung-phones-9.php"))
    assert pat.search("https://www.gsmarena.com/google_pixel_10_5g-13979.php")
    assert not pat.search("https://www.gsmarena.com/samsung-phones-9.php")
    assert not pat.search("https://www.gsmarena.com/google_pixel_10-review-2860.php")
    assert get_link_pattern_for_url("https://unknown.example/") is None


def test_parse_sitemap_index_and_urlset():
    index = b"""<?xml version="1.0"?><sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
      <sitemap><loc>https://s.example/sm-1.xml</loc></sitemap></sitemapindex>"""
    pages, children = parse_sitemap(index)
    assert pages == [] and children == ["https://s.example/sm-1.xml"]

    import gzip

    urlset = gzip.compress(b"""<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
      <url><loc> https://s.example/p/1 </loc></url><url><loc>https://s.example/p/2</loc></url></urlset>""")
    pages, children = parse_sitemap(urlset)
    assert pages == ["https://s.example/p/1", "https://s.example/p/2"] and children == []
