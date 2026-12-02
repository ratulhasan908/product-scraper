"""WooCommerce Store API source: exact product data for WordPress/WooCommerce shops.

Most WooCommerce shops expose a public, read-only product feed at
``/wp-json/wc/store/v1/products`` (used by WooCommerce's own block themes).
Reading it is faster, more complete and more accurate than parsing HTML:
real prices (regular/sale, currency), categories, tags, stock, full-size
images, description HTML, attributes -- and no non-product pages.

Functions take a ``fetch_json(url) -> (data, headers) | None`` callable so the
polite, robots-aware client from scrape.py does the networking.
"""

from __future__ import annotations

import html
import re
from typing import Any, Callable
from urllib.parse import urlencode, urlparse

from parsers import _extract_specs_from_tables, make_slug, make_soup, normalize_text

STORE_PATH = "/wp-json/wc/store/v1/products"
FetchJson = Callable[[str], "tuple[Any, dict] | None"]


def site_root(url: str) -> str:
    p = urlparse(url)
    return f"{p.scheme}://{p.netloc}"


def detect_store_api(fetch_json: FetchJson, url: str) -> bool:
    """True if the site answers the Store API with a JSON product list."""
    got = fetch_json(f"{site_root(url)}{STORE_PATH}?per_page=1")
    return bool(got) and isinstance(got[0], list)


def _slug_from_path(url: str, marker: str) -> str | None:
    m = re.search(rf"/{marker}/([^/?#]+)/?", urlparse(url).path)
    return m.group(1) if m else None


def category_id_for_url(fetch_json: FetchJson, url: str) -> int | None:
    """Map /product-category/<slug>/ to its Store API category id."""
    slug = _slug_from_path(url, "product-category")
    if not slug:
        return None
    page = 1
    while True:
        got = fetch_json(f"{site_root(url)}{STORE_PATH}/categories?per_page=100&page={page}")
        if not got or not isinstance(got[0], list) or not got[0]:
            return None
        for cat in got[0]:
            if cat.get("slug") == slug:
                return int(cat["id"])
        if page >= int(got[1].get("X-WP-TotalPages", page) or page):
            return None
        page += 1


def fetch_products(
    fetch_json: FetchJson,
    url: str,
    category_id: int | None = None,
    slug: str | None = None,
    log: Callable[[str], None] = print,
) -> list[dict[str, Any]]:
    """All products from the Store API (100 per request), optionally one category or slug."""
    root = site_root(url)
    products: list[dict[str, Any]] = []
    page, total_pages = 1, 1
    while page <= total_pages:
        params: dict[str, Any] = {"per_page": 100, "page": page}
        if category_id is not None:
            params["category"] = category_id
        if slug:
            params["slug"] = slug
        got = fetch_json(f"{root}{STORE_PATH}?{urlencode(params)}")
        if not got or not isinstance(got[0], list):
            break
        data, headers = got
        products.extend(p for p in data if isinstance(p, dict))
        total_pages = int(headers.get("X-WP-TotalPages") or 1)
        total = headers.get("X-WP-Total", "?")
        log(f"[WOO] product feed page {page}/{total_pages}: {len(products)} of {total} product(s)")
        if not data:
            break
        page += 1
    return products


def _money(raw: Any, minor_unit: int) -> float | None:
    if raw in (None, ""):
        return None
    try:
        return int(str(raw)) / (10 ** minor_unit)
    except ValueError:
        try:
            return float(str(raw))
        except ValueError:
            return None


def _text(html_fragment: str) -> str:
    if not html_fragment:
        return ""
    return normalize_text(make_soup(html_fragment).get_text(" ", strip=True))


def product_to_parsed(p: dict[str, Any]) -> dict[str, Any]:
    """Convert a Store API product into the scraper's parsed-product shape."""
    prices = p.get("prices") or {}
    minor = int(prices.get("currency_minor_unit") or 0)
    currency = prices.get("currency_code") or None

    def money(value: Any) -> dict[str, Any] | None:
        amount = _money(value, minor)
        if amount is None:
            return None
        return {"amount": amount, "currency": currency, "raw": f"{prices.get('currency_prefix', '')}{amount:.{minor}f}".strip()}

    price_range = prices.get("price_range") or {}
    price = money(prices.get("price")) or money(price_range.get("min_amount"))
    price_high = money(price_range.get("max_amount")) if price_range else None

    name = normalize_text(html.unescape(p.get("name") or ""))
    description_html = p.get("description") or ""
    short_html = p.get("short_description") or ""

    # Specs: tables inside the description + WooCommerce attributes + shipping data
    specs = _extract_specs_from_tables(make_soup(description_html)) if "<table" in description_html else {}
    attrs = {}
    for attr in p.get("attributes") or []:
        terms = ", ".join(normalize_text(html.unescape(t.get("name", ""))) for t in attr.get("terms") or [])
        if attr.get("name") and terms:
            attrs[normalize_text(html.unescape(attr["name"]))] = terms
    if attrs:
        specs["Attributes"] = attrs
    shipping = {}
    if p.get("weight"):
        shipping["Weight"] = str(p["weight"])
    dims = p.get("dimensions") or {}
    if any(dims.get(k) for k in ("length", "width", "height")):
        shipping["Dimensions (L x W x H)"] = " x ".join(str(dims.get(k) or "-") for k in ("length", "width", "height"))
    if shipping:
        specs["Shipping"] = shipping

    brands = [normalize_text(html.unescape(b.get("name", ""))) for b in p.get("brands") or [] if b.get("name")]
    brand = brands[0] if brands else attrs.get("Brand", "")
    categories = [normalize_text(html.unescape(c.get("name", ""))) for c in p.get("categories") or []]
    tags = [normalize_text(html.unescape(t.get("name", ""))) for t in p.get("tags") or []]

    if p.get("is_in_stock") is False:
        availability = "out_of_stock"
    elif p.get("is_on_backorder"):
        availability = "backorder"
    else:
        availability = "in_stock"

    rating = None
    if int(p.get("review_count") or 0) > 0:
        rating = {"value": float(p.get("average_rating") or 0), "count": int(p["review_count"])}

    extra: dict[str, Any] = {
        "source": "woocommerce_store_api",
        "woo_id": p.get("id"),
        "type": p.get("type"),
        "regular_price": money(prices.get("regular_price")),
        "sale_price": money(prices.get("sale_price")) if p.get("on_sale") else None,
        "on_sale": bool(p.get("on_sale")),
        "categories": categories,
        "tags": tags,
        "short_description": _text(short_html),
        "short_description_html": short_html,
        "description_html": description_html,
    }
    if p.get("variations"):
        extra["variations"] = [
            {"id": v.get("id"), "attributes": {a.get("name"): a.get("value") for a in v.get("attributes") or []}}
            for v in p["variations"]
        ]

    images = [img["src"] for img in p.get("images") or [] if img.get("src")]
    return {
        "name": name,
        "brand": brand,
        "slug": p.get("slug") or make_slug(name),
        "sku": p.get("sku") or None,
        "category": " > ".join(categories[:1]) or None,
        "description": _text(description_html) or None,
        "price": price,
        "price_high": price_high,
        "availability": availability,
        "rating": rating,
        "specs": specs,
        "image_urls": images,
        "extra": extra,
    }
