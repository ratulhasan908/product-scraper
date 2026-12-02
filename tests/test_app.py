"""Data service: DB import/price history, REST API, jobs. No network."""

import json
import os
import tempfile
import time

# Keep the module-level `app` in app.api from creating files in the project folder.
os.environ.setdefault("APP_DATA_DIR", tempfile.mkdtemp(prefix="scraper-app-test-"))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import db  # noqa: E402
from app.api import create_app  # noqa: E402


def make_record(url, name, price, official=None, scraped_at="2026-12-01T10:00:00Z", brand="Xiaomi"):
    return {
        "url": url, "scraped_at": scraped_at, "name": name, "brand": brand,
        "slug": name.lower().replace(" ", "-"),
        "price": {"amount": price, "currency": "BDT", "raw": str(price)} if price is not None else None,
        "availability": "in_stock",
        "rating": {"value": 4.0, "count": 2},
        "specs": {"Battery": {"Capacity": "6000 mAh"}},
        "extra": {
            "official_price": {"amount": official or price, "currency": "BDT"},
            "market_status": "Available",
            "variants": [{"label": "6GB+128GB", "url": url, "current": True}],
        },
        "images": [f"images/{name.lower().replace(' ', '-')}-1.webp"],
        "source_image_urls": ["https://cdn.example/x.webp"],
    }


def write_folder(root, records, name="mobiledokan.com_20261202_000000"):
    folder = root / name
    (folder / "images").mkdir(parents=True, exist_ok=True)
    (folder / "data.json").write_text(json.dumps(records), encoding="utf-8")
    for r in records:
        for img in r["images"]:
            (folder / img).write_bytes(b"RIFF\x00\x00\x00\x00WEBPVP8 ")
    (folder / "raw_html").mkdir(exist_ok=True)
    (folder / "raw_html" / "secret.html").write_text("<html>raw</html>", encoding="utf-8")
    return folder


@pytest.fixture
def env(tmp_path):
    scrapes = tmp_path / "scrapes"
    folder = write_folder(scrapes, [
        make_record("https://m.example/mobile/redmi-note-15", "Redmi Note 15", 27999),
        make_record("https://m.example/mobile/galaxy-a36", "Galaxy A36", 35999, brand="Samsung"),
        make_record("https://m.example/mobile/no-price", "Mystery Phone", None, brand="Samsung"),
    ])
    conn = db.connect(tmp_path / "products.db")
    db.import_output_folder(conn, folder, "mobiledokan")
    return tmp_path, scrapes, folder, conn


# --- database ----------------------------------------------------------------


def test_import_is_idempotent_and_tracks_price_changes(env):
    tmp_path, scrapes, folder, conn = env
    assert conn.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 3
    assert conn.execute("SELECT COUNT(*) FROM price_history").fetchone()[0] == 2  # no-price phone: none

    db.import_output_folder(conn, folder, "mobiledokan")  # same data again
    assert conn.execute("SELECT COUNT(*) FROM price_history").fetchone()[0] == 2

    write_folder(scrapes, [make_record("https://m.example/mobile/redmi-note-15", "Redmi Note 15", 25999,
                                       scraped_at="2026-12-05T10:00:00Z")])
    stats = db.import_output_folder(conn, folder, "mobiledokan")
    assert stats == {"imported": 1, "price_changes": 1}
    row = conn.execute("SELECT price, first_seen_at, last_scraped_at FROM products WHERE slug='redmi-note-15'").fetchone()
    assert row["price"] == 25999
    assert row["first_seen_at"] == "2026-12-01T10:00:00Z" and row["last_scraped_at"] == "2026-12-05T10:00:00Z"


def test_older_scrape_does_not_overwrite_newer(env):
    _, _, _, conn = env
    row = db.record_to_row(make_record("https://m.example/mobile/redmi-note-15", "Redmi Note 15", 1,
                                       scraped_at="2020-01-01T00:00:00Z"), "mobiledokan", "f")
    _, changed = db.upsert_product(conn, row)
    assert not changed
    assert conn.execute("SELECT price FROM products WHERE slug='redmi-note-15'").fetchone()[0] == 27999


def test_staleness_order(env):
    _, _, _, conn = env
    conn.execute("UPDATE products SET last_scraped_at='2026-01-01T00:00:00Z' WHERE slug='galaxy-a36'")
    assert db.product_urls_by_staleness(conn, "mobiledokan", 1) == ["https://m.example/mobile/galaxy-a36"]


# --- API -----------------------------------------------------------------------


@pytest.fixture
def client(env):
    tmp_path, scrapes, _, _ = env
    calls = []

    def fake_runner(site, new, refresh, job_id, db_path, scrapes_dir, log):
        log("fake job ran")
        calls.append((site, new, refresh))
        c = db.connect(db_path)
        db.update_job(c, job_id, status="done", finished_at=db.utc_now(), counts={"saved": 0}, message="ok")
        c.close()

    app = create_app(tmp_path / "products.db", scrapes, api_key="s3cret", job_runner=fake_runner)
    tc = TestClient(app)
    tc.calls = calls
    return tc


def test_list_filter_sort_paginate(client):
    r = client.get("/api/products").json()
    assert r["total"] == 3 and len(r["items"]) == 3

    r = client.get("/api/products", params={"brand": "samsung", "sort": "price"}).json()
    assert [i["name"] for i in r["items"]] == ["Galaxy A36", "Mystery Phone"]  # null price last

    r = client.get("/api/products", params={"min_price": 30000}).json()
    assert [i["name"] for i in r["items"]] == ["Galaxy A36"]

    r = client.get("/api/products", params={"q": "note", "page_size": 1}).json()
    assert r["total"] == 1 and r["items"][0]["slug"] == "redmi-note-15"

    r = client.get("/api/products", params={"q": "%"}).json()
    assert r["total"] == 0  # LIKE wildcards are escaped

    assert client.get("/api/products", params={"sort": "drop table"}).status_code == 422


def test_detail_history_brands_media(client):
    d = client.get("/api/products/redmi-note-15").json()
    assert d["specs"]["Battery"]["Capacity"] == "6000 mAh"
    assert d["variants"][0]["label"] == "6GB+128GB"
    assert d["official_price"] == 27999
    assert d["image"].endswith("/media/mobiledokan.com_20261202_000000/images/redmi-note-15-1.webp")
    assert client.get(f"/api/products/{d['id']}").json()["slug"] == "redmi-note-15"
    assert client.get("/api/products/nope").status_code == 404

    h = client.get("/api/products/redmi-note-15/price-history").json()
    assert [p["price"] for p in h["history"]] == [27999]

    assert client.get("/api/brands").json() == [{"brand": "Samsung", "products": 2}, {"brand": "Xiaomi", "products": 1}]

    img = client.get(d["image"].split("testserver")[-1])
    assert img.status_code == 200 and img.content.startswith(b"RIFF")
    assert img.headers["content-type"] == "image/webp"


@pytest.mark.parametrize("path", [
    "/media/mobiledokan.com_20261202_000000/raw_html/secret.html",
    "/media/mobiledokan.com_20261202_000000/data.json",
    "/media/../products.db",
    "/media/mobiledokan.com_20261202_000000/images/..%2F..%2Fproducts.db",
])
def test_media_only_serves_images(client, path):
    assert client.get(path).status_code == 404


def test_jobs_require_key_and_run(client):
    assert client.post("/api/jobs", json={"new": 5}).status_code == 401
    assert client.post("/api/jobs", json={"new": 5}, headers={"X-API-Key": "wrong"}).status_code == 401
    assert client.post("/api/jobs", json={"site": "nope"}, headers={"X-API-Key": "s3cret"}).status_code == 422
    assert client.post("/api/jobs", json={"new": 5000}, headers={"X-API-Key": "s3cret"}).status_code == 422

    r = client.post("/api/jobs", json={"new": 5, "refresh": 2}, headers={"X-API-Key": "s3cret"})
    assert r.status_code == 202
    job_id = r.json()["job_id"]
    for _ in range(50):
        job = client.get(f"/api/jobs/{job_id}").json()
        if job["status"] == "done":
            break
        time.sleep(0.05)
    assert job["status"] == "done" and job["log"] == ["fake job ran"]
    assert client.calls == [("mobiledokan", 5, 2)]
    assert client.get("/api/jobs").json()[0]["id"] == job_id


def test_second_job_conflicts_while_running(client, env):
    _, _, _, conn = env
    db.create_job(conn, "mobiledokan", {})  # a queued job already exists
    r = client.post("/api/jobs", json={}, headers={"X-API-Key": "s3cret"})
    assert r.status_code == 409


def test_health(client):
    assert client.get("/api/health").json() == {"ok": True, "products": 3, "job_running": False}
