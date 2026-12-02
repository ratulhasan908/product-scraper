"""End-to-end runs against a local HTTP server: exit codes, summaries, images, discovery."""

import json

import pytest

import scrape
from conftest import JPEG_BYTES, PNG_BYTES, read_fixture
from scrape import ScrapeSession, main


@pytest.fixture
def shop(server):
    base, routes, hits = server
    routes.add("/robots.txt", "User-agent: *\nDisallow: /blocked\n", content_type="text/plain")
    routes.add("/product-1", read_fixture("shop_product.html"))
    routes.add("/product-2", read_fixture("shop_product.html").replace("Rocket Blender X2", "Turbo Mixer 9"))
    routes.add("/blocked/product-3", read_fixture("shop_product.html"))
    routes.add("/img/blender-main.png", PNG_BYTES, content_type="image/png")
    # Served as an "image" URL but is actually an HTML error page
    routes.add("/img/fake.jpg", "<html>login required</html>", content_type="text/html")
    routes.add("/img/big.jpg", JPEG_BYTES + b"\x00" * 4096, content_type="image/jpeg")
    routes.add("/listing", '<a href="/product-1">A</a><a href="/about">About</a><a rel="next" href="/listing?p=2">Next</a>')
    routes.add("/listing?p=2", '<a href="/product-2#reviews">B</a><a href="/product-1">A again</a>')
    routes.add(
        "/sitemap.xml",
        '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><sitemap><loc>%s/sm-products.xml</loc></sitemap></sitemapindex>' % base,
        content_type="application/xml",
    )
    routes.add(
        "/sm-products.xml",
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url><loc>%s/product-1</loc></url><url><loc>%s/about</loc></url></urlset>' % (base, base),
        content_type="application/xml",
    )
    return base, routes, hits


def _cli(base_args, tmp_path, monkeypatch):
    monkeypatch.setattr(scrape, "MIN_ALLOWED_DELAY", 0.0)
    return main(
        base_args
        + ["--out", str(tmp_path / "out"), "--min-delay", "0", "--max-delay", "0", "--retries", "0",
           "--render", "never", "--allow-private-hosts", "--woocommerce"]
    )


def _summary(tmp_path):
    (folder,) = [p for p in (tmp_path / "out").iterdir() if p.is_dir()]
    return folder, json.loads((folder / "run_summary.json").read_text(encoding="utf-8"))


def test_success_exit_zero_and_outputs(shop, tmp_path, monkeypatch):
    base, _, _ = shop
    assert _cli(["--url", f"{base}/product-1"], tmp_path, monkeypatch) == 0
    folder, summary = _summary(tmp_path)
    assert summary["counts"] == {"saved": 1} and summary["failed"] == 0

    (product,) = json.loads((folder / "data.json").read_text(encoding="utf-8"))
    assert product["name"] == "Acme Rocket Blender X2"
    assert product["price"]["amount"] == 1299.5
    # PNG saved with sniffed extension; the HTML "fake.jpg" was rejected
    assert product["images"] == ["images/acme-rocket-blender-x2-1.png"]
    assert len(product["source_image_urls"]) == 2
    assert not list((folder / "images").glob("*-2.*"))
    assert "not an image" in (folder / "errors.log").read_text(encoding="utf-8")
    assert (folder / "woocommerce.csv").exists()

    # Re-run: incremental skip, still exit 0
    assert _cli(["--url", f"{base}/product-1"], tmp_path, monkeypatch) == 0
    _, summary = _summary(tmp_path)
    assert summary["counts"] == {"skipped_existing": 1}


def test_failures_give_exit_two(shop, tmp_path, monkeypatch):
    base, _, _ = shop
    code = _cli(
        ["--url", f"{base}/product-1", "--url", f"{base}/missing", "--url", f"{base}/blocked/product-3"],
        tmp_path,
        monkeypatch,
    )
    assert code == 2
    _, summary = _summary(tmp_path)
    assert summary["counts"] == {"saved": 1, "fetch_failed": 1, "skipped_robots": 1}
    assert summary["failed"] == 2
    statuses = {r["url"].rsplit("/", 1)[-1]: r["status"] for r in summary["results"]}
    assert statuses == {"product-1": "saved", "missing": "fetch_failed", "product-3": "skipped_robots"}


def test_private_host_blocked_by_default(shop, tmp_path, monkeypatch):
    base, _, hits = shop
    monkeypatch.setattr(scrape, "MIN_ALLOWED_DELAY", 0.0)
    code = main(["--url", f"{base}/product-1", "--out", str(tmp_path / "out"), "--min-delay", "0", "--max-delay", "0"])
    assert code == 2
    _, summary = _summary(tmp_path)
    assert summary["results"][0]["status"] == "unsafe_url"
    assert hits == []  # no request ever reached the server


def test_damaged_data_json_is_not_overwritten(shop, tmp_path, monkeypatch):
    base, _, hits = shop
    out = tmp_path / "out"
    out.mkdir()
    (out / "data.json").write_text("[{broken json", encoding="utf-8")
    assert _cli(["--url", f"{base}/product-1"], tmp_path, monkeypatch) == 1
    assert (out / "data.json").read_text(encoding="utf-8") == "[{broken json"
    assert hits == []


def test_image_size_limit(shop, fast_config, tmp_path):
    base, routes, _ = shop
    page = read_fixture("shop_product.html").replace("/img/blender-main.png", "/img/big.jpg")
    routes.add("/product-big", page)
    fast_config.max_image_bytes = 1024
    summary = ScrapeSession(fast_config, f"{base}/product-big").run([f"{base}/product-big"])
    result = summary["results"][0]
    assert result["status"] == "saved" and result["images_saved"] == 0 and result["image_failures"] == 2


def test_crawl_listing_with_pagination(shop, fast_config):
    base, _, _ = shop
    session = ScrapeSession(fast_config, f"{base}/listing")
    urls = session.discover_listing(f"{base}/listing", r"/product-\d+$", max_pages=5)
    assert urls == [f"{base}/product-1", f"{base}/product-2"]


def test_crawl_cli(shop, tmp_path, monkeypatch):
    base, _, _ = shop
    code = _cli(["--crawl", f"{base}/listing", "--link-pattern", r"/product-\d+$", "--no-images"], tmp_path, monkeypatch)
    assert code == 0
    _, summary = _summary(tmp_path)
    assert summary["counts"] == {"saved": 2}


def test_sitemap_discovery(shop, fast_config):
    base, _, _ = shop
    session = ScrapeSession(fast_config, f"{base}/sitemap.xml")
    assert session.discover_sitemap(f"{base}/sitemap.xml", r"/product-", None) == [f"{base}/product-1"]


def test_reparse(shop, tmp_path, monkeypatch):
    base, _, _ = shop
    assert _cli(["--url", f"{base}/product-1", "--no-images"], tmp_path, monkeypatch) == 0
    folder, _ = _summary(tmp_path)
    assert main(["--reparse", str(folder)]) == 0
    (product,) = json.loads((folder / "data.json").read_text(encoding="utf-8"))
    assert product["name"] == "Acme Rocket Blender X2" and "reparsed_at" in product


def test_js_shell_detection():
    assert scrape.looks_like_js_shell('<html><body><div id="root"></div><script src="app.js"></script></body></html>')
    assert not scrape.looks_like_js_shell(read_fixture("shop_product.html"))
