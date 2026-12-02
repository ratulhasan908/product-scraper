"""SQLite storage for the product data service.

Tables:
  products       one row per product URL (latest values + full specs/extra as JSON)
  price_history  one row each time a product's price/official/unofficial price changes
  jobs           scrape job log (queued/running/done/failed + counts)

SQLite needs no server. To move to Postgres later, keep these function
signatures and swap the SQL/driver.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS products (
    id               INTEGER PRIMARY KEY,
    url              TEXT NOT NULL UNIQUE,
    site             TEXT NOT NULL,
    slug             TEXT NOT NULL,
    name             TEXT,
    brand            TEXT,
    category         TEXT,
    description      TEXT,
    price            REAL,
    currency         TEXT,
    official_price   REAL,
    unofficial_price REAL,
    availability     TEXT,
    market_status    TEXT,
    release_date     TEXT,
    rating           REAL,
    rating_count     INTEGER,
    image_path       TEXT,     -- local image, relative to the scrapes dir
    image_url        TEXT,     -- original remote image URL
    specs_json       TEXT NOT NULL DEFAULT '{}',
    extra_json       TEXT NOT NULL DEFAULT '{}',
    first_seen_at    TEXT NOT NULL,
    last_scraped_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_products_site_slug ON products(site, slug);
CREATE INDEX IF NOT EXISTS ix_products_brand ON products(brand);
CREATE INDEX IF NOT EXISTS ix_products_price ON products(price);
CREATE INDEX IF NOT EXISTS ix_products_scraped ON products(site, last_scraped_at);

CREATE TABLE IF NOT EXISTS price_history (
    id               INTEGER PRIMARY KEY,
    product_id       INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
    recorded_at      TEXT NOT NULL,
    price            REAL,
    official_price   REAL,
    unofficial_price REAL
);
CREATE INDEX IF NOT EXISTS ix_price_history_product ON price_history(product_id, recorded_at);

CREATE TABLE IF NOT EXISTS jobs (
    id           INTEGER PRIMARY KEY,
    site         TEXT NOT NULL,
    status       TEXT NOT NULL,          -- queued | running | done | failed
    params_json  TEXT NOT NULL DEFAULT '{}',
    created_at   TEXT NOT NULL,
    started_at   TEXT,
    finished_at  TEXT,
    counts_json  TEXT NOT NULL DEFAULT '{}',
    message      TEXT NOT NULL DEFAULT ''
);
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def connect(db_path: Path | str) -> sqlite3.Connection:
    """Open (and create/migrate) the database. Safe to call from several threads/processes."""
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")      # readers don't block the scraper writing
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(SCHEMA)
    return conn


# ---------------------------------------------------------------------------
# Products
# ---------------------------------------------------------------------------


def _amount(value: Any) -> float | None:
    if isinstance(value, dict):
        value = value.get("amount")
    try:
        return float(value) if value is not None and value != "" else None
    except (TypeError, ValueError):
        return None


def record_to_row(record: dict[str, Any], site: str, folder_name: str) -> dict[str, Any]:
    """Map a scraper data.json record to a products row."""
    extra = record.get("extra") or {}
    price = record.get("price") or {}
    rating = record.get("rating") or {}
    images = record.get("images") or []
    sources = record.get("source_image_urls") or []
    return {
        "url": record["url"],
        "site": site,
        "slug": record.get("slug") or "",
        "name": record.get("name") or "",
        "brand": record.get("brand") or "",
        "category": record.get("category"),
        "description": record.get("description"),
        "price": _amount(price),
        "currency": price.get("currency") if isinstance(price, dict) else None,
        "official_price": _amount(extra.get("official_price")),
        "unofficial_price": _amount(extra.get("unofficial_price")),
        "availability": record.get("availability"),
        "market_status": extra.get("market_status"),
        "release_date": extra.get("release_date"),
        "rating": rating.get("value") if isinstance(rating, dict) else None,
        "rating_count": rating.get("count") if isinstance(rating, dict) else None,
        "image_path": f"{folder_name}/{images[0]}" if images else None,
        "image_url": sources[0] if sources else None,
        "specs_json": json.dumps(record.get("specs") or {}, ensure_ascii=False),
        "extra_json": json.dumps(extra, ensure_ascii=False),
        "scraped_at": record.get("scraped_at") or utc_now(),
    }


PRICE_FIELDS = ("price", "official_price", "unofficial_price")


def upsert_product(conn: sqlite3.Connection, row: dict[str, Any]) -> tuple[int, bool]:
    """Insert or update a product by URL; log price history on change.

    Returns (product_id, price_changed). Re-importing the same scrape is a no-op
    for history (only *changes* are recorded).
    """
    scraped_at = row.pop("scraped_at")
    existing = conn.execute(
        "SELECT id, price, official_price, unofficial_price, last_scraped_at FROM products WHERE url = ?",
        (row["url"],),
    ).fetchone()

    columns = [c for c in row if c != "url"]
    if existing is None:
        cur = conn.execute(
            f"INSERT INTO products (url, {', '.join(columns)}, first_seen_at, last_scraped_at) "
            f"VALUES (?, {', '.join('?' for _ in columns)}, ?, ?)",
            [row["url"], *[row[c] for c in columns], scraped_at, scraped_at],
        )
        product_id = int(cur.lastrowid)
        changed = any(row[f] is not None for f in PRICE_FIELDS)
    else:
        product_id = int(existing["id"])
        if existing["last_scraped_at"] and scraped_at < existing["last_scraped_at"]:
            return product_id, False  # older data than what we have; ignore
        conn.execute(
            f"UPDATE products SET {', '.join(f'{c} = ?' for c in columns)}, last_scraped_at = ? WHERE id = ?",
            [*[row[c] for c in columns], scraped_at, product_id],
        )
        changed = any(existing[f] != row[f] for f in PRICE_FIELDS)

    if changed:
        conn.execute(
            "INSERT INTO price_history (product_id, recorded_at, price, official_price, unofficial_price) "
            "VALUES (?, ?, ?, ?, ?)",
            (product_id, scraped_at, row["price"], row["official_price"], row["unofficial_price"]),
        )
    return product_id, changed


def import_output_folder(conn: sqlite3.Connection, folder: Path, site: str) -> dict[str, int]:
    """Load a scraper output folder's data.json into the database (idempotent)."""
    from storage import load_existing_products  # raises DataFileError on damaged files

    records = load_existing_products(folder / "data.json")
    stats = {"imported": 0, "price_changes": 0}
    with conn:
        for record in records:
            if not record.get("url"):
                continue
            _, changed = upsert_product(conn, record_to_row(record, site, folder.name))
            stats["imported"] += 1
            stats["price_changes"] += int(changed)
    return stats


def product_urls_by_staleness(conn: sqlite3.Connection, site: str, limit: int) -> list[str]:
    rows = conn.execute(
        "SELECT url FROM products WHERE site = ? ORDER BY last_scraped_at ASC LIMIT ?", (site, limit)
    ).fetchall()
    return [r["url"] for r in rows]


def known_urls(conn: sqlite3.Connection, site: str) -> set[str]:
    return {r["url"] for r in conn.execute("SELECT url FROM products WHERE site = ?", (site,))}


# ---------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------


def create_job(conn: sqlite3.Connection, site: str, params: dict[str, Any]) -> int:
    with conn:
        cur = conn.execute(
            "INSERT INTO jobs (site, status, params_json, created_at) VALUES (?, 'queued', ?, ?)",
            (site, json.dumps(params), utc_now()),
        )
    return int(cur.lastrowid)


def update_job(conn: sqlite3.Connection, job_id: int, **fields: Any) -> None:
    if "counts" in fields:
        fields["counts_json"] = json.dumps(fields.pop("counts"))
    with conn:
        conn.execute(
            f"UPDATE jobs SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?",
            [*fields.values(), job_id],
        )


def running_job(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM jobs WHERE status IN ('queued', 'running') ORDER BY id DESC LIMIT 1"
    ).fetchone()


def fail_orphaned_jobs(conn: sqlite3.Connection) -> None:
    """Jobs left 'running' by a crashed/stopped process can never finish; mark them failed."""
    with conn:
        conn.execute(
            "UPDATE jobs SET status = 'failed', finished_at = ?, message = 'Interrupted (process stopped)' "
            "WHERE status IN ('queued', 'running')",
            (utc_now(),),
        )


def job_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["params"] = json.loads(d.pop("params_json") or "{}")
    d["counts"] = json.loads(d.pop("counts_json") or "{}")
    return d
