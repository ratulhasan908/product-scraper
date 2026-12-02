"""Service settings (environment variables) and the list of supported sites."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]

# Where everything lives. DB: <DATA_DIR>/products.db, scraper output: <DATA_DIR>/scrapes/
DATA_DIR = Path(os.environ.get("APP_DATA_DIR", PROJECT_ROOT / "data"))
DB_PATH = Path(os.environ.get("APP_DB_PATH", DATA_DIR / "products.db"))
SCRAPES_DIR = DATA_DIR / "scrapes"

# If set, POST /api/jobs requires header "X-API-Key: <value>". Reads stay public.
API_KEY = os.environ.get("APP_API_KEY", "")

# Comma-separated origins allowed to call the API from a browser (your frontend), "*" for any.
CORS_ORIGINS = [o.strip() for o in os.environ.get("APP_CORS_ORIGINS", "*").split(",") if o.strip()]


@dataclass(frozen=True)
class Site:
    key: str
    sitemap: str
    link_pattern: str
    max_images: int = 1


SITES: dict[str, Site] = {
    "mobiledokan": Site(
        key="mobiledokan",
        sitemap="https://www.mobiledokan.com/sitemap/mobile.xml",
        link_pattern=r"^https://www\.mobiledokan\.com/mobile/[a-z0-9-]+$",
    ),
    # Add more sources here, e.g. laptops from the same site:
    # "mobiledokan-laptops": Site("mobiledokan-laptops",
    #     "https://www.mobiledokan.com/sitemap/laptop.xml",
    #     r"^https://www\.mobiledokan\.com/laptop/[a-z0-9-]+$"),
}
