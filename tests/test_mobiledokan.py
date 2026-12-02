"""mobiledokan.com parser (fixture = a real saved product page) and --refresh behaviour."""

import json
import re

import pytest

import scrape
from conftest import read_fixture
from parsers import get_link_pattern_for_url, parse_product
from scrape import main

URL = "https://www.mobiledokan.com/mobile/xiaomi-redmi-note-15"


@pytest.fixture(scope="module")
def product():
    return parse_product(read_fixture("mobiledokan_product.html"), URL)


def test_core_fields(product):
    assert product["name"] == "Xiaomi Redmi Note 15"
    assert product["brand"] == "Xiaomi"
    assert product["price"] == {"amount": 27999.0, "currency": "BDT", "raw": "27999.00"}
    assert product["availability"] == "in_stock"


def test_only_own_gallery_images(product):
    assert len(product["image_urls"]) == 3
    assert all("xiaomi-redmi-note-15" in u for u in product["image_urls"])


def test_specs_have_stable_categories(product):
    specs = product["specs"]
    assert specs["Cameras - Primary Camera"]["Camera Setup"] == "Dual"
    assert specs["Cameras - Selfie Camera"]["Camera Setup"] == "Single"
    assert specs["Battery"]["Capacity"] == "6000 mAh"
    assert "Price" in specs and "Benchmarks" in specs
    assert not any("Xiaomi" in category for category in specs)


def test_extra_prices_and_variants(product):
    extra = product["extra"]
    assert extra["official_price"]["amount"] == 27999.0
    assert extra["unofficial_price"]["amount"] == 26500.0
    assert extra["market_status"] == "Available"
    labels = [(v["label"], v["price"]["amount"], v["current"]) for v in extra["variants"]]
    assert labels == [("6GB+128GB", 27999.0, True), ("8GB+256GB", 32999.0, False)]


def test_link_pattern():
    pat = re.compile(get_link_pattern_for_url(URL))
    assert pat.search(URL)
    assert pat.search("https://www.mobiledokan.com/laptop/apple-macbook-air-m4")
    assert not pat.search(URL + "/specification")
    assert not pat.search(URL + "/gallery")
    assert not pat.search("https://www.mobiledokan.com/mobile-brand/xiaomi")
    assert not pat.search("https://www.mobiledokan.com/news/some-article")


def test_refresh_updates_in_place(server, tmp_path, monkeypatch):
    base, routes, _ = server
    page = read_fixture("shop_product.html")
    routes.add("/p", page)
    monkeypatch.setattr(scrape, "MIN_ALLOWED_DELAY", 0.0)
    args = ["--url", f"{base}/p", "--out", str(tmp_path / "out"), "--min-delay", "0", "--max-delay", "0",
            "--retries", "0", "--render", "never", "--allow-private-hosts", "--no-images"]
    assert main(args) == 0

    routes.add("/p", page.replace('"price": "1299.50"', '"price": "999.00"'))
    assert main(args) == 0  # without --refresh: skipped, price unchanged
    assert main(args + ["--refresh"]) == 0

    (folder,) = (tmp_path / "out").iterdir()
    products = json.loads((folder / "data.json").read_text(encoding="utf-8"))
    assert len(products) == 1
    assert products[0]["price"]["amount"] == 999.0
    assert products[0]["slug"] == "acme-rocket-blender-x2"  # same slug, no "-2"
    assert "first_scraped_at" in products[0]
