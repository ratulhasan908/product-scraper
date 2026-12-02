"""WooCommerce: Store API conversion, HTML fallback, web UI flow, WooCommerce CSV."""

import copy
import json
import time

import pytest
from fastapi.testclient import TestClient

import app.webui as webui
from conftest import FIXTURES, read_fixture
from parsers import parse_product
from storage import product_to_woocommerce_row
from woocommerce import product_to_parsed

STORE = json.loads((FIXTURES / "woo_store_api.json").read_text(encoding="utf-8"))


def test_store_api_conversion():
    oxygen = product_to_parsed(STORE[0])
    assert oxygen["name"] == "Oxygen Mask With Tubing – Adult & Child Sizes"  # HTML entities decoded
    assert oxygen["price"]["amount"] == 100.0 and oxygen["price"]["currency"] == "BDT"  # minor units
    assert oxygen["availability"] == "in_stock"
    assert oxygen["image_urls"][0].endswith(".webp") and "-300x300" not in oxygen["image_urls"][0]  # full size
    assert oxygen["extra"]["categories"] and oxygen["category"] == oxygen["extra"]["categories"][0]
    assert oxygen["extra"]["description_html"].startswith("<")
    assert oxygen["brand"] == ""  # no fake brand

    gloves = product_to_parsed(STORE[1])
    assert gloves["specs"]["General"]["Made In"] == "Malaysia"  # spec table inside description
    assert gloves["price"]["amount"] == 500.0


def test_store_api_sale_and_variable():
    p = copy.deepcopy(STORE[1])
    p.update(on_sale=True, type="variable", is_in_stock=False,
             variations=[{"id": 9, "attributes": [{"name": "Size", "value": "L"}]}],
             attributes=[{"name": "Brand", "terms": [{"name": "PCL Care"}]}])
    p["prices"].update(price="45000", regular_price="50000", sale_price="45000")
    parsed = product_to_parsed(p)
    assert parsed["price"]["amount"] == 450.0
    assert parsed["extra"]["regular_price"]["amount"] == 500.0 and parsed["extra"]["sale_price"]["amount"] == 450.0
    assert parsed["availability"] == "out_of_stock"
    assert parsed["brand"] == "PCL Care"
    assert parsed["extra"]["variations"] == [{"id": 9, "attributes": {"Size": "L"}}]

    row = product_to_woocommerce_row({**parsed, "url": "https://s/p", "source_image_urls": parsed["image_urls"]})
    assert row["Regular price"] == 500.0 and row["Sale price"] == 450.0 and row["In stock?"] == 0
    assert row["Description"].startswith("<") and row["Meta: _source_url"] == "https://s/p"


def test_woocommerce_html_fallback():
    url = "https://peacecareltd.com/product/hot-cold-gel-pack-microwaveable-reusable-medium-230mm-x-130mm/"
    p = parse_product(read_fixture("woo_product.html"), url)
    assert p["name"] == "Hot & Cold Gel Pack Microwaveable & Reusable – Medium (230mm x 130mm)"  # no " - site"
    assert p["brand"] == ""
    assert p["price"] == {"amount": 390.0, "currency": "BDT", "raw": "৳ 390.00"}
    assert p["image_urls"] == ["https://peacecareltd.com/wp-content/uploads/2026/09/Hot___Cold_Gel.webp"]
    assert p["specs"]["General"]["Size"] == "Medium (230mm x 130mm)"
    assert p["description"].startswith("Key Features")
    assert p["extra"]["short_description"].startswith("The PCL Care Hot & Cold Gel Pack")


def test_gsmarena_still_guesses_brand():
    p = parse_product(read_fixture("gsmarena_like.html"), "https://www.gsmarena.com/google_pixel_10_5g-13979.php")
    assert p["brand"] == "Google"


@pytest.fixture
def woo_site(server):
    base, routes, hits = server
    products = copy.deepcopy(STORE)
    for p in products:
        p["permalink"] = p["permalink"].replace("https://peacecareltd.com", base)
        p["images"] = []
    routes.add("/robots.txt", "User-agent: *\nDisallow:\n", content_type="text/plain")
    routes.add("/wp-json/wc/store/v1/products?per_page=1", json.dumps(products[:1]),
               content_type="application/json", headers={"X-WP-Total": "2", "X-WP-TotalPages": "2"})
    routes.add("/wp-json/wc/store/v1/products?per_page=100&page=1", json.dumps(products),
               content_type="application/json", headers={"X-WP-Total": "2", "X-WP-TotalPages": "1"})
    slug = products[1]["slug"]
    routes.add(f"/wp-json/wc/store/v1/products?per_page=100&page=1&slug={slug}", json.dumps(products[1:]),
               content_type="application/json", headers={"X-WP-Total": "1", "X-WP-TotalPages": "1"})
    return base, routes, hits, products


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setitem(webui.SPEEDS, "fast", (0.0, 0.0))
    import scrape

    real = scrape.ScrapeConfig
    monkeypatch.setattr(scrape, "ScrapeConfig", lambda **kw: real(**{**kw, "allow_private_hosts": True,
                                                                     "max_retries": 0, "timeout": 5}))
    return TestClient(webui.create_webui(tmp_path / "scrapes"))


def _wait(client):
    for _ in range(300):
        job = client.get("/api/status").json()
        if job["status"] in ("done", "stopped", "failed"):
            return job
        time.sleep(0.05)
    raise AssertionError("timeout")


def test_webui_uses_store_api_for_whole_site(client, woo_site):
    base, _, hits, products = woo_site
    client.post("/api/scrape", json={"url": base + "/", "scope": "site", "speed": "fast"})
    job = _wait(client)
    assert job["status"] == "done" and job["found"] == 2 and job["saved"] == 2, job
    assert not any(h.startswith("/product/") for h in hits)  # no HTML pages fetched at all
    data = client.get(f"/download/{job['output_folder']}/json").json()
    assert {d["name"] for d in data} == {"Oxygen Mask With Tubing – Adult & Child Sizes", "PCL Care Examination Gloves"}
    assert all(d["extra"]["source"] == "woocommerce_store_api" for d in data)
    woo_csv = client.get(f"/download/{job['output_folder']}/woocommerce").text
    assert "Sale price" in woo_csv and "Meta: _source_url" in woo_csv


def test_webui_single_woo_product(client, woo_site):
    base, _, _, products = woo_site
    client.post("/api/scrape", json={"url": products[1]["permalink"], "scope": "page", "speed": "fast"})
    job = _wait(client)
    assert job["status"] == "done" and job["found"] == 1 and job["saved"] == 1
