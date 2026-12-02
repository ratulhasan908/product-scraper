"""Web UI: whole-site / category / single-page scrapes, stop, downloads. Local server only."""

import json
import time
import zipfile
import io

import pytest
from fastapi.testclient import TestClient

import app.webui as webui
from conftest import PNG_BYTES, read_fixture
from discovery import is_non_product_sitemap


@pytest.fixture
def site(server):
    base, routes, hits = server
    product = read_fixture("shop_product.html")
    routes.add("/robots.txt", f"User-agent: *\nDisallow:\nSitemap: {base}/sitemap.xml\n", content_type="text/plain")
    routes.add("/sitemap.xml",
               f'<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
               f'<sitemap><loc>{base}/product-sitemap.xml</loc></sitemap>'
               f'<sitemap><loc>{base}/post-sitemap.xml</loc></sitemap></sitemapindex>',
               content_type="application/xml")
    routes.add("/product-sitemap.xml",
               '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">' +
               "".join(f"<url><loc>{base}{p}</loc></url>" for p in
                       ["/", "/shop/blender", "/shop/mixer", "/shop/plain-page", "/cart"]) + "</urlset>",
               content_type="application/xml")
    routes.add("/post-sitemap.xml", "<urlset/>", content_type="application/xml")
    routes.add("/shop/blender", product)
    routes.add("/shop/mixer", product.replace("Rocket Blender X2", "Turbo Mixer 9").replace("ACM-X2", "ACM-M9"))
    routes.add("/shop/plain-page", "<html><body><h1>Shipping info</h1><p>We ship fast.</p></body></html>")
    routes.add("/category", '<a href="/products/a">A</a><a href="/about">x</a><a rel="next" href="/category?p=2">next</a>')
    routes.add("/category?p=2", '<a href="/products/b">B</a>')
    routes.add("/products/a", product)
    routes.add("/products/b", product.replace("Rocket Blender X2", "Bravo"))
    routes.add("/img/blender-main.png", PNG_BYTES, content_type="image/png")
    return base, routes, hits


@pytest.fixture
def client(tmp_path, monkeypatch):
    # Local test server: no delays, private hosts allowed
    monkeypatch.setitem(webui.SPEEDS, "fast", (0.0, 0.0))
    import scrape

    real = scrape.ScrapeConfig

    def patched(**kw):
        kw.update(allow_private_hosts=True, max_retries=0, timeout=5)
        return real(**kw)

    monkeypatch.setattr(scrape, "ScrapeConfig", patched)
    tc = TestClient(webui.create_webui(tmp_path / "scrapes"))
    return tc


def wait_finished(client, timeout=30):
    end = time.time() + timeout
    while time.time() < end:
        job = client.get("/api/status").json()
        if job and job["status"] in ("done", "stopped", "failed"):
            return job
        time.sleep(0.1)
    raise AssertionError("job did not finish")


def test_index_page(client):
    r = client.get("/")
    assert r.status_code == 200 and "Scrape now" in r.text
    assert client.get("/docs").status_code == 404  # no developer docs page in the simple UI


def test_whole_site_scrape_and_downloads(client, site):
    base, _, hits = site
    r = client.post("/api/scrape", json={"url": base + "/", "scope": "site", "speed": "fast", "images": True})
    assert r.status_code == 200
    job = wait_finished(client)
    assert job["status"] == "done", job
    # homepage and /cart filtered out; plain page fetched but not saved as a product
    assert job["found"] == 3 and job["saved"] == 2 and job["not_product"] == 1 and job["failed"] == 0
    assert "/post-sitemap.xml" not in hits  # non-product sitemap never fetched

    folder = job["output_folder"]
    data = client.get(f"/download/{folder}/json")
    assert data.status_code == 200 and "attachment" in data.headers["content-disposition"]
    names = sorted(p["name"] for p in data.json())
    assert names == ["Acme Rocket Blender X2", "Acme Turbo Mixer 9"]

    assert client.get(f"/download/{folder}/csv").status_code == 200
    woo = client.get(f"/download/{folder}/woocommerce")
    assert woo.status_code == 200 and "Regular price" in woo.text
    z = zipfile.ZipFile(io.BytesIO(client.get(f"/download/{folder}/images").content))
    assert any(n.endswith(".png") for n in z.namelist())

    results = client.get("/api/results").json()
    assert results[0]["folder"] == folder and results[0]["products"] == 2

    # Second run on the same site resumes: nothing new to fetch
    client.post("/api/scrape", json={"url": base + "/", "scope": "site", "speed": "fast"})
    job = wait_finished(client)
    assert job["already_had"] == 2 and job["saved"] == 0


def test_category_and_single_page(client, site):
    base, _, _ = site
    client.post("/api/scrape", json={"url": base + "/category", "scope": "category", "speed": "fast"})
    job = wait_finished(client)
    assert job["status"] == "done" and job["found"] == 2 and job["saved"] == 2

    client.post("/api/scrape", json={"url": base + "/shop/mixer", "scope": "page", "speed": "fast"})
    job = wait_finished(client)
    assert job["status"] == "done" and job["found"] == 1 and job["saved"] == 1


def test_contains_filter_and_no_results_message(client, site):
    base, _, _ = site
    client.post("/api/scrape", json={"url": base + "/", "scope": "site", "speed": "fast", "contains": "nothing-matches"})
    job = wait_finished(client)
    assert job["status"] == "failed" and "No product pages found" in job["error"]


def test_stop(client, site, monkeypatch):
    base, _, _ = site
    monkeypatch.setitem(webui.SPEEDS, "fast", (0.5, 0.5))
    client.post("/api/scrape", json={"url": base + "/", "scope": "site", "speed": "fast"})
    assert client.post("/api/scrape", json={"url": base + "/", "speed": "fast"}).status_code == 409
    time.sleep(0.2)
    assert client.post("/api/stop").status_code == 200
    job = wait_finished(client)
    assert job["status"] == "stopped"
    assert client.post("/api/stop").status_code == 409


@pytest.mark.parametrize("body", [
    {"url": "not a url"}, {"url": "ftp://example.com/x"}, {"url": "https://example.com", "scope": "everything"},
    {"url": "https://example.com", "speed": "warp"},
])
def test_bad_requests(client, body):
    assert client.post("/api/scrape", json=body).status_code == 422


@pytest.mark.parametrize("path", ["/download/../json", "/download/..%2F..%2Fsecret/json", "/download/nope/json",
                                  "/download/nope/exe"])
def test_download_rejects_bad_paths(client, path):
    assert client.get(path).status_code == 404


@pytest.mark.parametrize("name, skip", [
    ("product-sitemap.xml", False), ("sitemap_products_1.xml?from=1", False),
    ("wp-sitemap-posts-product-1.xml", False), ("mobile.xml", False), ("laptop.xml", False),
    ("post-sitemap.xml", True), ("page-sitemap.xml", True), ("product_cat-sitemap.xml", True),
    ("news.xml", True), ("mobile_brand.xml", True), ("sitemap_collections_1.xml", True),
])
def test_sitemap_name_filter(name, skip):
    assert is_non_product_sitemap("https://x.example/" + name) is skip
