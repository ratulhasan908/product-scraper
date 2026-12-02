"""Audit findings: SSRF guard, damaged data.json, robots.txt handling, image validation."""

import json

import pytest
import requests

import netguard
from netguard import GuardedSession, UnsafeURLError, check_url_safe
from storage import DataFileError, load_existing_products, persist_products, product_to_woocommerce_row
from scrape import PoliteHttpClient, sniff_image_type
from conftest import JPEG_BYTES, PNG_BYTES

# --- SSRF -------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/",
        "http://localhost:8080/x",
        "http://10.0.0.5/",
        "http://192.168.1.1/admin",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://0.0.0.0/",
        "ftp://example.com/file",
        "file:///etc/passwd",
        "http:///nohost",
    ],
)
def test_unsafe_urls_blocked(url):
    with pytest.raises(UnsafeURLError):
        check_url_safe(url)


def test_public_ip_allowed_and_private_opt_in():
    check_url_safe("https://8.8.8.8/")
    check_url_safe("http://127.0.0.1/", allow_private=True)


def test_guarded_session_checks_every_redirect_hop(server, monkeypatch):
    base, routes, hits = server
    routes.add("/start", "", status=302, headers={"Location": "/secret"})
    routes.add("/secret", "top secret")

    real = netguard.check_url_safe

    def fake_check(url, allow_private=False):
        if "/secret" in url:
            raise UnsafeURLError("blocked for test")
        return real(url, allow_private=True)

    monkeypatch.setattr(netguard, "check_url_safe", fake_check)
    with pytest.raises(UnsafeURLError):
        GuardedSession().get(f"{base}/start", timeout=5)
    assert "/secret" not in hits


# --- data.json safety -------------------------------------------------------


@pytest.mark.parametrize("content", ["{broken", "", '{"not": "a list"}', "[1, 2]"])
def test_damaged_data_json_raises(tmp_path, content):
    path = tmp_path / "data.json"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(DataFileError):
        load_existing_products(path)


def test_persist_keeps_backup(tmp_path):
    persist_products(tmp_path, [{"url": "u1", "slug": "a"}])
    persist_products(tmp_path, [{"url": "u1", "slug": "a"}, {"url": "u2", "slug": "b"}])
    assert len(json.loads((tmp_path / "data.json.bak").read_text(encoding="utf-8"))) == 1
    assert len(load_existing_products(tmp_path / "data.json")) == 2
    assert (tmp_path / "data.csv").exists()


def test_woocommerce_row_escapes_commas():
    row = product_to_woocommerce_row(
        {
            "name": "Phone",
            "slug": "phone",
            "brand": "Acme",
            "price": {"amount": 10.5, "currency": "USD"},
            "availability": "out_of_stock",
            "specs": {"Body": {"Bands": "1, 2, 3"}},
            "source_image_urls": ["https://a.example/1.jpg", "https://a.example/x,y.jpg"],
        }
    )
    assert row["Published"] == -1
    assert row["In stock?"] == 0
    assert row["Regular price"] == 10.5
    assert row["Attribute 1 name"] == "Brand"
    assert row["Attribute 2 name"] == "Body - Bands"
    assert row["Attribute 2 value(s)"] == "1\\, 2\\, 3"
    assert row["Images"] == "https://a.example/1.jpg, https://a.example/x\\,y.jpg"


# --- robots.txt -------------------------------------------------------------


def _client(fast_config, tmp_path, **overrides):
    for k, v in overrides.items():
        setattr(fast_config, k, v)
    return PoliteHttpClient(fast_config, tmp_path / "errors.log")


def test_robots_specific_rules(server, fast_config, tmp_path):
    base, routes, _ = server
    routes.add("/robots.txt", "User-agent: *\nDisallow: /private\nCrawl-delay: 0.01\n", content_type="text/plain")
    client = _client(fast_config, tmp_path)
    assert client.is_allowed_by_robots(f"{base}/public/item")
    assert not client.is_allowed_by_robots(f"{base}/private/item")


def test_robots_specific_group_not_overblocked(server, fast_config, tmp_path):
    """A '*' disallow must not block us when a group naming our UA token allows it."""
    base, routes, _ = server
    routes.add("/robots.txt", "User-agent: *\nDisallow: /\n\nUser-agent: ProductBot\nAllow: /\n", content_type="text/plain")
    client = _client(fast_config, tmp_path, user_agents=["ProductBot/1.0"])
    client._current_ua = "ProductBot/1.0"
    assert client.is_allowed_by_robots(f"{base}/anything")


def test_robots_404_allows(server, fast_config, tmp_path):
    base, _, _ = server  # no robots route -> 404
    assert _client(fast_config, tmp_path).is_allowed_by_robots(f"{base}/x")


@pytest.mark.parametrize("status", [500, 503, 429])
def test_robots_server_error_fails_closed(server, fast_config, tmp_path, status):
    base, routes, _ = server
    routes.add("/robots.txt", "oops", status=status, content_type="text/plain")
    assert not _client(fast_config, tmp_path).is_allowed_by_robots(f"{base}/x")
    assert _client(fast_config, tmp_path, robots_unreachable="allow").is_allowed_by_robots(f"{base}/x")


def test_robots_unreachable_fails_closed(fast_config, tmp_path):
    client = _client(fast_config, tmp_path)
    client.session.get = lambda *a, **k: (_ for _ in ()).throw(requests.ConnectionError("down"))
    assert not client.is_allowed_by_robots("http://127.0.0.1:9/x")


# --- images -----------------------------------------------------------------


def test_sniff_image_type():
    assert sniff_image_type(JPEG_BYTES) == ".jpg"
    assert sniff_image_type(PNG_BYTES) == ".png"
    assert sniff_image_type(b"GIF89a....") == ".gif"
    assert sniff_image_type(b"RIFF\x00\x00\x00\x00WEBPVP8 ") == ".webp"
    assert sniff_image_type(b"\x00\x00\x00\x1cftypavif") == ".avif"
    assert sniff_image_type(b"<!doctype html>") is None


def test_robots_timeout_is_retried(fast_config, tmp_path):
    """A single network glitch on robots.txt must not mark the whole site as off-limits."""
    client = _client(fast_config, tmp_path, max_retries=2)
    calls = {"n": 0}

    class Ok:
        status_code = 200
        text = "User-agent: *\nDisallow: /private\n"

    def flaky(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise requests.ConnectTimeout("timed out")
        return Ok()

    client.session.get = flaky
    client._backoff = lambda attempt: 0
    assert client.is_allowed_by_robots("http://127.0.0.1:9/x")
    assert calls["n"] == 2 and client.robots_problem("http://127.0.0.1:9/x") == ""


def test_robots_unreachable_reason_is_reported(fast_config, tmp_path):
    client = _client(fast_config, tmp_path, max_retries=1)
    client.session.get = lambda *a, **k: (_ for _ in ()).throw(requests.ConnectTimeout("timed out"))
    client._backoff = lambda attempt: 0
    assert not client.is_allowed_by_robots("http://127.0.0.1:9/x")
    assert "timed out" in client.robots_problem("http://127.0.0.1:9/x")
