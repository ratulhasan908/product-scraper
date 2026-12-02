"""Structured product data extraction (schema.org JSON-LD / meta tags) and price normalization.

Most e-commerce sites embed a schema.org ``Product`` object as JSON-LD for SEO.
It is far more reliable than HTML heuristics for name, brand, SKU/GTIN, price,
currency, availability, rating and images, so it is merged into every parsed
product regardless of which site parser ran.
"""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

CURRENCY_SYMBOLS: dict[str, str] = {
    "US$": "USD",
    "C$": "CAD",
    "A$": "AUD",
    "NZ$": "NZD",
    "HK$": "HKD",
    "R$": "BRL",
    "$": "USD",
    "€": "EUR",
    "£": "GBP",
    "¥": "JPY",
    "₹": "INR",
    "৳": "BDT",
    "₩": "KRW",
    "₽": "RUB",
    "₺": "TRY",
    "₫": "VND",
    "₱": "PHP",
    "₦": "NGN",
    "zł": "PLN",
    "Rs.": "INR",
    "Rs": "INR",
    "Tk": "BDT",
}

ISO_CURRENCY_RE = re.compile(
    r"\b(USD|EUR|GBP|JPY|INR|BDT|CAD|AUD|NZD|CHF|CNY|RMB|HKD|SGD|KRW|RUB|TRY|BRL|MXN|ZAR|"
    r"SEK|NOK|DKK|PLN|CZK|HUF|AED|SAR|PKR|LKR|NPR|THB|MYR|IDR|PHP|VND|NGN|EGP)\b",
    re.IGNORECASE,
)
NUMBER_RE = re.compile(r"\d[\d.,\s  ']*\d|\d")

AVAILABILITY_MAP = {
    "instock": "in_stock",
    "outofstock": "out_of_stock",
    "preorder": "preorder",
    "presale": "preorder",
    "backorder": "backorder",
    "limitedavailability": "limited",
    "onlineonly": "in_stock",
    "instoreonly": "in_store_only",
    "discontinued": "discontinued",
    "soldout": "out_of_stock",
}


def _parse_number(token: str) -> float | None:
    """Parse '1,299.99', '1.299,99', '1 299', '799' into a float."""
    s = re.sub(r"[\s  ']", "", token)
    if not s:
        return None
    last_dot, last_comma = s.rfind("."), s.rfind(",")
    if last_dot >= 0 and last_comma >= 0:
        decimal = "." if last_dot > last_comma else ","
        thousands = "," if decimal == "." else "."
        s = s.replace(thousands, "").replace(decimal, ".")
    elif last_comma >= 0:
        # "1,299" (thousands) vs "12,99" (decimal)
        parts = s.split(",")
        if len(parts) == 2 and len(parts[1]) in (1, 2):
            s = s.replace(",", ".")
        else:
            s = s.replace(",", "")
    elif last_dot >= 0:
        parts = s.split(".")
        if len(parts) > 2 or (len(parts) == 2 and len(parts[1]) == 3 and len(parts[0]) <= 3 and parts[0] != "0"):
            # "1.299.000" or "1.299" -> thousands separators
            s = s.replace(".", "")
    try:
        return float(s)
    except ValueError:
        return None


def detect_currency(text: str) -> str | None:
    m = ISO_CURRENCY_RE.search(text)
    if m:
        code = m.group(1).upper()
        return "CNY" if code == "RMB" else code
    for symbol in sorted(CURRENCY_SYMBOLS, key=len, reverse=True):
        if symbol in text:
            return CURRENCY_SYMBOLS[symbol]
    return None


def parse_price(raw: Any, currency_hint: str | None = None) -> dict[str, Any] | None:
    """Normalize a raw price into ``{"amount": float, "currency": str|None, "raw": str}``.

    Takes the first price found ("$ 799.00 / € 899.00" -> 799.0 USD).
    Returns None when no number is present.
    """
    if raw is None:
        return None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return {"amount": float(raw), "currency": currency_hint, "raw": str(raw)}
    text = " ".join(str(raw).split())
    if not text:
        return None
    first_segment = re.split(r"\s+/\s+|\|", text)[0]
    m = NUMBER_RE.search(first_segment)
    if not m:
        return None
    amount = _parse_number(m.group(0))
    if amount is None:
        return None
    currency = detect_currency(first_segment) or currency_hint
    return {"amount": amount, "currency": currency, "raw": text}


def normalize_availability(value: Any) -> str | None:
    if not value:
        return None
    key = re.sub(r"[^a-z]", "", str(value).rsplit("/", 1)[-1].lower())
    return AVAILABILITY_MAP.get(key, key or None)


# ---------------------------------------------------------------------------
# JSON-LD
# ---------------------------------------------------------------------------


def _iter_nodes(data: Any):
    """Yield every dict node in a JSON-LD document (handles @graph and nesting)."""
    stack = [data]
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(reversed(node))
        elif isinstance(node, dict):
            yield node
            for key in ("@graph", "mainEntity", "itemListElement", "item"):
                if key in node:
                    stack.append(node[key])


def _types(node: dict) -> set[str]:
    t = node.get("@type", [])
    if isinstance(t, str):
        t = [t]
    return {str(x).rsplit("/", 1)[-1].lower() for x in t if x}


def _text(value: Any) -> str:
    if isinstance(value, dict):
        value = value.get("name") or value.get("@value") or ""
    if isinstance(value, list):
        value = value[0] if value else ""
    return " ".join(str(value).split()) if value is not None else ""


def _load_json_ld_blocks(soup: BeautifulSoup) -> list[Any]:
    blocks = []
    for script in soup.find_all("script", attrs={"type": re.compile(r"ld\+json", re.I)}):
        raw = script.string or script.get_text() or ""
        raw = raw.strip()
        if not raw:
            continue
        # Strip HTML comments / CDATA wrappers some CMSes add
        raw = re.sub(r"^\s*(<!--|//\s*<!\[CDATA\[)", "", raw)
        raw = re.sub(r"(-->|//\s*\]\]>)\s*$", "", raw)
        try:
            blocks.append(json.loads(raw, strict=False))
        except (json.JSONDecodeError, ValueError):
            continue
    return blocks


def _image_urls(value: Any, base_url: str) -> list[str]:
    out: list[str] = []
    items = value if isinstance(value, list) else [value]
    for item in items:
        if isinstance(item, dict):
            item = item.get("contentUrl") or item.get("url")
        if isinstance(item, str) and item.strip():
            resolved = urljoin(base_url, item.strip())
            if resolved.startswith(("http://", "https://")) and resolved not in out:
                out.append(resolved)
    return out


def _offer_fields(offers: Any) -> dict[str, Any]:
    if isinstance(offers, list):
        offers = next((o for o in offers if isinstance(o, dict)), None)
    if not isinstance(offers, dict):
        return {}
    currency = _text(offers.get("priceCurrency")) or None
    spec = offers.get("priceSpecification")
    if isinstance(spec, list):
        spec = spec[0] if spec else None
    raw_price = offers.get("price")
    if raw_price in (None, "") and isinstance(spec, dict):
        raw_price = spec.get("price")
        currency = currency or _text(spec.get("priceCurrency")) or None
    if raw_price in (None, ""):
        raw_price = offers.get("lowPrice")
    result: dict[str, Any] = {}
    price = parse_price(raw_price, currency) if raw_price not in (None, "") else None
    if price:
        if currency:
            price["currency"] = currency.upper()
        result["price"] = price
    if offers.get("highPrice") not in (None, ""):
        high = parse_price(offers.get("highPrice"), currency)
        if high:
            result["price_high"] = high
    availability = normalize_availability(offers.get("availability"))
    if availability:
        result["availability"] = availability
    return result


def extract_json_ld_product(soup: BeautifulSoup, base_url: str) -> dict[str, Any]:
    """Return normalized fields from the first schema.org Product node, or {}."""
    for block in _load_json_ld_blocks(soup):
        for node in _iter_nodes(block):
            types = _types(node)
            if not types & {"product", "productgroup", "individualproduct", "productmodel"}:
                continue
            out: dict[str, Any] = {}
            if _text(node.get("name")):
                out["name"] = _text(node.get("name"))
            brand = node.get("brand") or node.get("manufacturer")
            if _text(brand):
                out["brand"] = _text(brand)
            if _text(node.get("sku")):
                out["sku"] = _text(node.get("sku"))
            for key in ("gtin13", "gtin", "gtin12", "gtin14", "gtin8", "isbn"):
                if _text(node.get(key)):
                    out["gtin"] = _text(node.get(key))
                    break
            if _text(node.get("mpn")):
                out["mpn"] = _text(node.get("mpn"))
            if _text(node.get("description")):
                out["description"] = _text(node.get("description"))
            if _text(node.get("category")):
                out["category"] = _text(node.get("category"))
            images = _image_urls(node.get("image"), base_url)
            if images:
                out["image_urls"] = images
            out.update(_offer_fields(node.get("offers")))
            rating = node.get("aggregateRating")
            if isinstance(rating, dict) and rating.get("ratingValue") not in (None, ""):
                try:
                    out["rating"] = {
                        "value": float(str(rating.get("ratingValue")).replace(",", ".")),
                        "count": int(
                            float(str(rating.get("reviewCount") or rating.get("ratingCount") or 0))
                        ),
                    }
                except ValueError:
                    pass
            props: dict[str, str] = {}
            for prop in node.get("additionalProperty") or []:
                if isinstance(prop, dict) and _text(prop.get("name")) and _text(prop.get("value")):
                    props[_text(prop.get("name"))] = _text(prop.get("value"))
            if props:
                out["properties"] = props
            return out
    return {}


def extract_meta_product(soup: BeautifulSoup) -> dict[str, Any]:
    """Fallback price/availability from OpenGraph product meta tags or microdata."""

    def meta(*names: str) -> str:
        for name in names:
            tag = soup.find("meta", attrs={"property": name}) or soup.find(
                "meta", attrs={"name": name}
            )
            if tag and tag.get("content"):
                return str(tag["content"]).strip()
        return ""

    out: dict[str, Any] = {}
    amount = meta("product:price:amount", "og:price:amount")
    currency = meta("product:price:currency", "og:price:currency") or None

    if not amount:
        item = soup.find(attrs={"itemprop": "price"})
        if item is not None:
            amount = str(item.get("content") or item.get_text(" ", strip=True))
            cur = soup.find(attrs={"itemprop": "priceCurrency"})
            if cur is not None:
                currency = currency or str(cur.get("content") or cur.get_text(strip=True)) or None

    if amount:
        price = parse_price(amount, currency)
        if price:
            if currency:
                price["currency"] = currency.upper()
            out["price"] = price

    availability = normalize_availability(meta("product:availability", "og:availability"))
    if not availability:
        item = soup.find(attrs={"itemprop": "availability"})
        if item is not None:
            availability = normalize_availability(item.get("href") or item.get("content"))
    if availability:
        out["availability"] = availability
    return out


def is_woocommerce_product_page(soup: BeautifulSoup) -> bool:
    body_classes = (soup.body.get("class") or []) if soup.body else []
    return "single-product" in body_classes or soup.select_one(".woocommerce-product-gallery") is not None


def extract_woocommerce_html(soup: BeautifulSoup, base_url: str) -> dict[str, Any]:
    """Fields from standard WooCommerce product-page markup (used when there is no JSON-LD Product).

    Returns {} for non-WooCommerce pages.
    """
    if not is_woocommerce_product_page(soup):
        return {}
    from parsers import _extract_specs_from_tables, make_soup  # local: avoid import cycle

    out: dict[str, Any] = {}
    price_el = soup.select_one(".summary p.price, .summary .price, p.price, .wc-block-components-product-price")
    if price_el is not None:
        amount = price_el.select_one("ins .woocommerce-Price-amount") or price_el.select_one(".woocommerce-Price-amount")
        price = parse_price((amount or price_el).get_text(" ", strip=True))
        if price:
            out["price"] = price
        regular = price_el.select_one("del .woocommerce-Price-amount")
        if regular is not None:
            out["regular_price"] = parse_price(regular.get_text(" ", strip=True))

    short = soup.select_one(".woocommerce-product-details__short-description")
    if short is not None:
        out["short_description"] = " ".join(short.get_text(" ", strip=True).split())

    specs: dict[str, dict[str, str]] = {}
    tab = soup.select_one("#tab-description, .woocommerce-Tabs-panel--description")
    if tab is not None:
        text = " ".join(tab.get_text(" ", strip=True).split())
        out["description"] = re.sub(r"^Description\s+", "", text)
        specs.update(_extract_specs_from_tables(make_soup(str(tab))))  # fragment: no page headings
    attr_table = soup.select_one("#tab-additional_information table, table.shop_attributes")
    if attr_table is not None:
        attrs = {}
        for row in attr_table.select("tr"):
            th, td = row.find("th"), row.find("td")
            if th and td and th.get_text(strip=True):
                attrs[" ".join(th.get_text(" ", strip=True).split())] = " ".join(td.get_text(" ", strip=True).split())
        if attrs:
            specs["Additional information"] = attrs
    if specs:
        out["specs"] = specs

    cats = [a.get_text(" ", strip=True) for a in soup.select(".product_meta .posted_in a, .posted_in a")]
    if cats:
        out["categories"] = cats
    sku = soup.select_one(".product_meta .sku, .sku")
    if sku is not None and sku.get_text(strip=True) not in ("", "N/A"):
        out["sku"] = sku.get_text(strip=True)
    if soup.select_one(".summary .stock.out-of-stock, p.stock.out-of-stock"):
        out["availability"] = "out_of_stock"

    images = []
    for el in soup.select(".woocommerce-product-gallery__image"):
        a = el.find("a", href=True)
        img = el.find("img")
        src = (a["href"] if a else "") or (img.get("data-large_image") if img else "") or (img.get("src") if img else "")
        if src:
            resolved = urljoin(base_url, str(src))
            if resolved.startswith(("http://", "https://")) and resolved not in images:
                images.append(resolved)
    if images:
        out["image_urls"] = images
    return out


def strip_site_name(name: str, soup: BeautifulSoup, url: str) -> str:
    """'Hot Water Bag - peacecareltd.com' -> 'Hot Water Bag' (site name from og:site_name or domain)."""
    if not name:
        return name
    candidates = set()
    tag = soup.find("meta", attrs={"property": "og:site_name"})
    if tag and tag.get("content"):
        candidates.add(str(tag["content"]).strip())
    host = urlparse(url).netloc.lower().split(":")[0]
    if host:
        candidates.update({host, host.removeprefix("www.")})
    for site in sorted(candidates, key=len, reverse=True):
        if not site:
            continue
        stripped = re.sub(rf"\s*[-|–—:·•]\s*{re.escape(site)}\s*$", "", name, flags=re.IGNORECASE)
        if stripped != name and stripped.strip():
            return stripped.strip()
    return name


PRICE_LABELS = {
    "price", "msrp", "mrp", "launch price", "regular price", "sale price", "offer price", "special price",
    "our price", "selling price", "retail price", "unit price", "price (bdt)", "price (tk)",
}


def price_from_specs(specs: dict[str, dict[str, str]]) -> dict[str, Any] | None:
    """Find a 'Price' spec row (e.g. GSMArena Misc > Price) and normalize it."""
    for fields in specs.values():
        if not isinstance(fields, dict):
            continue
        for label, value in fields.items():
            if label.strip().lower().rstrip(":") in PRICE_LABELS:
                price = parse_price(value)
                if price:
                    return price
    return None
