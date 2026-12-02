"""Safe persistence of scraped products: data.json, data.csv, woocommerce.csv, run summaries.

Safety guarantees:
- An unreadable/corrupt ``data.json`` raises ``DataFileError`` instead of being
  treated as empty, so a later save can never silently overwrite it.
- Every save first copies the previous good ``data.json`` to ``data.json.bak``.
- All files are written atomically (temp file + ``os.replace``).
"""

from __future__ import annotations

import csv
import json
import os
import shutil
from pathlib import Path
from typing import Any

BASE_CSV_COLUMNS = [
    "url",
    "scraped_at",
    "name",
    "brand",
    "slug",
    "sku",
    "gtin",
    "price",
    "currency",
    "availability",
    "rating",
    "rating_count",
    "images",
]


class DataFileError(RuntimeError):
    """Raised when an existing data.json cannot be safely loaded."""


def load_existing_products(data_json_path: Path) -> list[dict[str, Any]]:
    """Load existing product records; raise DataFileError if the file is damaged."""
    if not data_json_path.exists():
        return []
    try:
        raw = data_json_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise DataFileError(f"Cannot read {data_json_path}: {exc}") from exc
    if not raw.strip():
        raise DataFileError(f"{data_json_path} is empty (expected a JSON list)")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise DataFileError(f"{data_json_path} is not valid JSON: {exc}") from exc
    if not isinstance(data, list):
        raise DataFileError(
            f"{data_json_path} must contain a JSON list, found {type(data).__name__}"
        )
    bad = [i for i, p in enumerate(data) if not isinstance(p, dict)]
    if bad:
        raise DataFileError(f"{data_json_path} has non-object entries at index {bad[:5]}")
    return data


def atomic_write_text(path: Path, content: str) -> None:
    """Write text atomically via temp file + os.replace to protect against Ctrl+C."""
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(content, encoding="utf-8")
    os.replace(tmp_path, path)


def _atomic_write_csv(rows: list[dict[str, Any]], path: Path, first_columns: list[str] | None = None) -> None:
    """Write rows (dicts with possibly different keys) as CSV; columns are the ordered union.

    UTF-8 with BOM so Excel opens non-ASCII text correctly.
    """
    columns: dict[str, None] = dict.fromkeys(c for c in (first_columns or []) if any(c in r for r in rows))
    for row in rows:
        columns.update(dict.fromkeys(row))
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(columns), restval="")
        writer.writeheader()
        for row in rows:
            writer.writerow({k: ("" if v is None else v) for k, v in row.items()})
    os.replace(tmp, path)


def flatten_product_for_csv(product: dict[str, Any]) -> dict[str, Any]:
    """Flatten a product dict into a single CSV row dictionary."""
    price = product.get("price") or {}
    rating = product.get("rating") or {}
    row: dict[str, Any] = {
        "url": product.get("url", ""),
        "scraped_at": product.get("scraped_at", ""),
        "name": product.get("name", ""),
        "brand": product.get("brand", ""),
        "slug": product.get("slug", ""),
        "sku": product.get("sku", ""),
        "gtin": product.get("gtin", ""),
        "price": price.get("amount", "") if isinstance(price, dict) else "",
        "currency": (price.get("currency") or "") if isinstance(price, dict) else "",
        "availability": product.get("availability") or "",
        "rating": rating.get("value", "") if isinstance(rating, dict) else "",
        "rating_count": rating.get("count", "") if isinstance(rating, dict) else "",
        "images": " | ".join(product.get("images", [])),
    }
    extra = product.get("extra") or {}
    if isinstance(extra, dict):
        for key, value in extra.items():
            if isinstance(value, dict) and "amount" in value:
                row[f"extra.{key}"] = value["amount"]  # normalized price
            elif isinstance(value, list):
                row[f"extra.{key}"] = json.dumps(value, ensure_ascii=False)
            else:
                row[f"extra.{key}"] = value
    specs = product.get("specs") or {}
    if isinstance(specs, dict):
        for category, fields in specs.items():
            if not isinstance(fields, dict):
                continue
            for field_name, value in fields.items():
                row[f"specs.{category}.{field_name}"] = value
    return row


# ---------------------------------------------------------------------------
# WooCommerce product CSV (Products > Import in WP admin)
# ---------------------------------------------------------------------------


def _wc_escape(value: Any) -> str:
    """WooCommerce splits list cells on commas; literal commas must be '\\,'."""
    return str(value).replace("\\", "\\\\").replace(",", "\\,")


def _amount(value: Any) -> Any:
    return value.get("amount", "") if isinstance(value, dict) else ""


def product_to_woocommerce_row(product: dict[str, Any]) -> dict[str, Any]:
    """One row of WooCommerce's product CSV importer (WP Admin > Products > Import)."""
    extra = product.get("extra") or {}
    availability = product.get("availability")
    source_images = product.get("source_image_urls") or []

    regular = _amount(extra.get("regular_price")) or _amount(product.get("price"))
    sale = _amount(extra.get("sale_price")) if extra.get("on_sale") or extra.get("sale_price") else ""
    if sale != "" and regular != "" and float(sale) >= float(regular):
        sale = ""  # not actually discounted

    categories = extra.get("categories") or ([product["category"]] if product.get("category") else [])
    tags = list(extra.get("tags") or [])
    if product.get("brand") and product["brand"] not in tags:
        tags.append(product["brand"])

    row: dict[str, Any] = {
        "Type": "simple",
        "SKU": product.get("sku") or product.get("slug", ""),
        "Name": product.get("name") or product.get("slug", ""),
        # -1 = draft: imported products are reviewed before going live
        "Published": -1,
        "Visibility in catalog": "visible",
        # HTML keeps the original formatting (lists, bold, spec tables) when available
        "Short description": extra.get("short_description_html") or extra.get("short_description") or "",
        "Description": extra.get("description_html") or product.get("description") or "",
        "In stock?": 0 if availability in ("out_of_stock", "discontinued") else 1,
        "Regular price": regular,
        "Sale price": sale,
        "Categories": ", ".join(_wc_escape(c) for c in categories),
        "Tags": ", ".join(_wc_escape(t) for t in tags),
        # WooCommerce downloads remote image URLs itself; local file paths are not importable
        "Images": ", ".join(_wc_escape(u) for u in source_images),
        "GTIN, UPC, EAN, or ISBN": product.get("gtin") or "",
        # Saved as a custom field so you can trace each product back to its source page
        "Meta: _source_url": product.get("url", ""),
    }

    attrs: list[tuple[str, str]] = []
    if product.get("brand"):
        attrs.append(("Brand", product["brand"]))
    specs = product.get("specs") or {}
    for category, fields in specs.items():
        if not isinstance(fields, dict):
            continue
        for label, value in fields.items():
            name = label if category in ("General", "Properties") else f"{category} - {label}"
            attrs.append((name[:200], value))

    for i, (name, value) in enumerate(attrs, start=1):
        row[f"Attribute {i} name"] = name
        row[f"Attribute {i} value(s)"] = _wc_escape(value)
        row[f"Attribute {i} visible"] = 1
        row[f"Attribute {i} global"] = 0
    return row


def write_woocommerce_csv(target_dir: Path, products: list[dict[str, Any]]) -> Path:
    path = target_dir / "woocommerce.csv"
    _atomic_write_csv([product_to_woocommerce_row(p) for p in products], path)
    return path


# ---------------------------------------------------------------------------


def persist_products(
    target_dir: Path, products: list[dict[str, Any]], woocommerce: bool = False
) -> None:
    """Persist data.json (with .bak of the previous version), data.csv, optional woocommerce.csv."""
    data_json_path = target_dir / "data.json"
    if data_json_path.exists():
        shutil.copy2(data_json_path, target_dir / "data.json.bak")
    atomic_write_text(data_json_path, json.dumps(products, indent=2, ensure_ascii=False))

    _atomic_write_csv(
        [flatten_product_for_csv(p) for p in products], target_dir / "data.csv", BASE_CSV_COLUMNS
    )
    if woocommerce:
        write_woocommerce_csv(target_dir, products)


def write_json(path: Path, payload: Any) -> None:
    atomic_write_text(path, json.dumps(payload, indent=2, ensure_ascii=False))
