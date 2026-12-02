"""Product page HTML parsers (generic detector + site-specific overrides).

This module is intentionally decoupled from HTTP/CLI logic in ``scrape.py`` so
new site overrides can be added by defining a parser function and registering
its domain in ``SITE_PARSERS``.
"""

from __future__ import annotations

import re
from typing import Callable
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup, Tag

from structured import (
    extract_json_ld_product,
    extract_meta_product,
    extract_woocommerce_html,
    parse_price,
    price_from_specs,
    strip_site_name,
)

# Common suffixes stripped from product titles / <title> tags
SITE_TITLE_SUFFIX_RE = re.compile(
    r"\s*(?:-|\||::|—|–)\s*(?:"
    r"GSMArena\.com|"
    r"Full phone specifications|"
    r"Specs\s*&\s*Price.*|"
    r"Specifications.*|"
    r"Reviews?.*"
    r")\s*$",
    re.IGNORECASE,
)

# Image URL/filename patterns to skip when falling back to page-wide <img> scan
IGNORED_IMAGE_HINTS = (
    "logo",
    "icon",
    "favicon",
    "sprite",
    "avatar",
    "badge",
    "banner",
    "ads/",
    "/ad/",
    "doubleclick",
    "pixel",
    "spacer",
    "tracking",
    ".svg",
)

# Container selectors commonly used for main product galleries
GALLERY_SELECTORS = (
    ".specs-photo-main",
    "#pictures-list",
    ".product-gallery",
    ".product-images",
    ".gallery",
    "[class*='gallery']",
    "[id*='gallery']",
    "[class*='product-image']",
    "[class*='slider']",
    "[class*='carousel']",
)

MAX_IMAGES_PER_PRODUCT = 10


def normalize_text(text: str | None) -> str:
    """Collapse non-breaking/thin spaces and redundant whitespace into single spaces."""
    if not text:
        return ""
    cleaned = text.replace("\xa0", " ").replace("\u2009", " ").replace("\u200b", "")
    return " ".join(cleaned.split()).strip()


def make_slug(text: str, fallback: str = "product") -> str:
    """Convert text to a lowercase URL/filename-safe slug, max 80 chars."""
    raw = normalize_text(text).lower()
    slug = re.sub(r"[^a-z0-9]+", "-", raw)
    slug = re.sub(r"-{2,}", "-", slug).strip("-")
    if len(slug) > 80:
        slug = slug[:80].rstrip("-")
    return slug or fallback


def slug_from_url(url: str) -> str:
    """Derive a safe fallback slug from a URL path when product name is missing."""
    path = urlparse(url).path.strip("/")
    last_segment = path.split("/")[-1] if path else urlparse(url).netloc
    last_segment = re.sub(r"\.[a-z0-9]{2,5}$", "", last_segment, flags=re.IGNORECASE)
    return make_slug(last_segment, fallback="product")


def normalize_domain(url_or_host: str) -> str:
    """Extract normalized lowercase domain without leading 'www.' or port."""
    parsed = urlparse(url_or_host) if "://" in url_or_host else None
    host = (parsed.netloc if parsed else url_or_host).lower()
    host = host.split(":", 1)[0]
    if host.startswith("www."):
        host = host[4:]
    return host


def make_soup(html: str) -> BeautifulSoup:
    """Parse HTML using lxml, falling back to html.parser if needed."""
    try:
        return BeautifulSoup(html, "lxml")
    except Exception:
        return BeautifulSoup(html, "html.parser")


def has_spec_content(html: str) -> bool:
    """Return True if parsed HTML contains at least one <table> or <dl> element."""
    if not html or not html.strip():
        return False
    soup = make_soup(html)
    return soup.find("table") is not None or soup.find("dl") is not None


def extract_name(soup: BeautifulSoup) -> str:
    """Extract product name via <h1> -> og:title -> <title>, stripping site suffixes."""
    candidates: list[str] = []

    h1 = soup.find("h1")
    if h1:
        candidates.append(normalize_text(h1.get_text(" ", strip=True)))

    og_title = soup.find("meta", attrs={"property": "og:title"})
    if og_title and og_title.get("content"):
        candidates.append(normalize_text(str(og_title["content"])))

    if soup.title:
        candidates.append(normalize_text(soup.title.get_text(" ", strip=True)))

    for raw_name in candidates:
        if not raw_name:
            continue
        cleaned = raw_name
        # Strip chained suffixes such as "Phone - Full phone specifications - GSMArena.com"
        for _ in range(3):
            updated = SITE_TITLE_SUFFIX_RE.sub("", cleaned).strip()
            if updated == cleaned:
                break
            cleaned = updated
        if cleaned:
            return cleaned

    return ""


def extract_brand(soup: BeautifulSoup, product_name: str, url: str, guess_from_name: bool = False) -> str:
    """Infer brand from brand meta tags, brand links, or (opt-in) the product name's first word.

    The first-word guess is only reliable on sites whose names start with the brand
    (e.g. "Google Pixel 10"); elsewhere it produces junk like "Hot" or "Arm-Type".
    """
    for attrs in (
        {"property": "og:brand"},
        {"property": "product:brand"},
        {"name": "brand"},
    ):
        meta = soup.find("meta", attrs=attrs)
        if meta and meta.get("content"):
            brand = normalize_text(str(meta["content"]))
            if brand:
                return brand

    if guess_from_name and product_name:
        first_token = product_name.split()[0].strip(",:;|-")
        if first_token and re.search(r"[a-zA-Z]", first_token):
            return first_token

    # Fallback: discover a brand link (e.g. /brand/, /makers/, *-phones-*.php, breadcrumbs)
    domain = normalize_domain(url)
    for link in soup.find_all("a", href=True):
        href = str(link["href"]).lower()
        link_domain = normalize_domain(urljoin(url, href))
        if link_domain and domain and link_domain != domain:
            continue
        if any(hint in href for hint in ("brand", "maker", "-phones-")):
            text = normalize_text(link.get_text(" ", strip=True))
            if text and 1 < len(text) <= 30:
                return text

    return ""


def _parse_srcset(srcset_value: str) -> str:
    """Pick the highest-resolution (or last/first valid) URL from a srcset string."""
    best_url = ""
    best_score = -1.0
    for part in srcset_value.split(","):
        tokens = part.strip().split()
        if not tokens:
            continue
        candidate_url = tokens[0]
        score = 1.0
        if len(tokens) > 1:
            descriptor = tokens[1].lower()
            match = re.match(r"^(\d+(?:\.\d+)?)[wx]$", descriptor)
            if match:
                score = float(match.group(1))
        if score >= best_score:
            best_score = score
            best_url = candidate_url
    return best_url


def _resolve_img_url(img: Tag, base_url: str) -> str:
    """Resolve lazy-load attributes (data-src, data-srcset, srcset) before src."""
    for attr in ("data-src", "data-lazy-src", "data-original"):
        val = img.get(attr)
        if val and isinstance(val, str) and val.strip():
            resolved = urljoin(base_url, val.strip())
            if not resolved.startswith("data:"):
                return resolved

    for attr in ("data-srcset", "srcset"):
        val = img.get(attr)
        if val and isinstance(val, str) and val.strip():
            chosen = _parse_srcset(val)
            if chosen:
                resolved = urljoin(base_url, chosen)
                if not resolved.startswith("data:"):
                    return resolved

    src = img.get("src")
    if src and isinstance(src, str) and src.strip():
        resolved = urljoin(base_url, src.strip())
        if not resolved.startswith("data:"):
            return resolved

    return ""


def _is_likely_ui_asset(img: Tag, img_url: str) -> bool:
    """Filter out obvious icons, avatars, tracking pixels, and SVGs."""
    lower_url = img_url.lower()
    if any(hint in lower_url for hint in IGNORED_IMAGE_HINTS):
        return True
    width = img.get("width")
    height = img.get("height")
    for dim in (width, height):
        if dim and str(dim).isdigit() and int(str(dim)) <= 24:
            return True
    return False


def extract_images(
    soup: BeautifulSoup,
    base_url: str,
    gallery_selectors: tuple[str, ...] = GALLERY_SELECTORS,
    limit: int = MAX_IMAGES_PER_PRODUCT,
) -> list[str]:
    """Collect up to ``limit`` unique product image URLs from gallery or fallback scan."""
    collected: list[str] = []
    seen: set[str] = set()

    def _add_from_tags(tags: list[Tag], filter_ui: bool) -> None:
        for img in tags:
            if len(collected) >= limit:
                return
            img_url = _resolve_img_url(img, base_url)
            if not img_url or not img_url.startswith(("http://", "https://")):
                continue
            if filter_ui and _is_likely_ui_asset(img, img_url):
                continue
            if img_url not in seen:
                seen.add(img_url)
                collected.append(img_url)

    # 1. Try explicit gallery containers first
    gallery_imgs: list[Tag] = []
    for selector in gallery_selectors:
        for container in soup.select(selector):
            gallery_imgs.extend(container.find_all("img"))
    if gallery_imgs:
        _add_from_tags(gallery_imgs, filter_ui=False)

    # 2. Check OpenGraph image if gallery yielded nothing
    if not collected:
        og_image = soup.find("meta", attrs={"property": "og:image"})
        if og_image and og_image.get("content"):
            og_url = urljoin(base_url, str(og_image["content"]).strip())
            if og_url.startswith(("http://", "https://")):
                seen.add(og_url)
                collected.append(og_url)

    # 3. Fallback to all <img> tags on the page (filtering UI icons/trackers)
    if not collected:
        _add_from_tags(soup.find_all("img"), filter_ui=True)

    return collected[:limit]


def _add_spec_entry(
    specs: dict[str, dict[str, str]],
    category: str,
    label: str,
    value: str,
    last_label_by_cat: dict[str, str],
) -> None:
    """Insert or append a normalized spec label/value pair under a category."""
    cat = normalize_text(category) or "General"
    lbl = normalize_text(label).rstrip(":")
    val = normalize_text(value)
    if not val:
        return

    bucket = specs.setdefault(cat, {})
    if not lbl:
        prev_label = last_label_by_cat.get(cat)
        if prev_label and prev_label in bucket:
            bucket[prev_label] = f"{bucket[prev_label]} | {val}"
        return

    if lbl in bucket and bucket[lbl] != val:
        bucket[lbl] = f"{bucket[lbl]} | {val}"
    else:
        bucket[lbl] = val
    last_label_by_cat[cat] = lbl


def _nearest_heading_before(tag: Tag) -> str:
    """Find the nearest preceding <h2> or <h3> heading text before a tag."""
    heading = tag.find_previous(["h2", "h3"])
    if heading:
        return normalize_text(heading.get_text(" ", strip=True))
    return ""


def _extract_specs_from_tables(soup: BeautifulSoup) -> dict[str, dict[str, str]]:
    """Generic detector for <table> elements where most rows have 2 label/value cells."""
    specs: dict[str, dict[str, str]] = {}
    last_label_by_cat: dict[str, str] = {}

    for table in soup.find_all("table"):
        # Skip nested tables inside an already-considered layout wrapper
        if table.find_parent("table") is not None:
            continue

        rows = table.find_all("tr")
        if not rows:
            continue

        two_cell_rows = 0
        data_rows = 0
        for row in rows:
            cells = row.find_all(["td", "th"], recursive=False)
            if not cells:
                cells = row.find_all(["td", "th"])
            if len(cells) == 1 and cells[0].name == "th":
                continue
            if len(cells) >= 2:
                data_rows += 1
                if len(cells) == 2 or (len(cells) == 3 and cells[0].name == "th"):
                    two_cell_rows += 1

        if two_cell_rows == 0 or (data_rows > 0 and (two_cell_rows / data_rows) < 0.5):
            continue

        current_cat = _nearest_heading_before(table) or "General"
        for row in rows:
            cells = row.find_all(["td", "th"], recursive=False)
            if not cells:
                cells = row.find_all(["td", "th"])
            if not cells:
                continue

            # Single header cell or spanning <th> acts as section header
            if len(cells) == 1 and cells[0].name == "th":
                hdr = normalize_text(cells[0].get_text(" ", strip=True))
                if hdr:
                    current_cat = hdr
                continue

            if len(cells) == 2:
                # Sometimes a table puts section header in <th> alongside an empty cell
                if cells[0].name == "th" and not normalize_text(cells[1].get_text(" ", strip=True)):
                    hdr = normalize_text(cells[0].get_text(" ", strip=True))
                    if hdr:
                        current_cat = hdr
                    continue
                label = cells[0].get_text(" ", strip=True)
                value = cells[1].get_text(" ", strip=True)
                _add_spec_entry(specs, current_cat, label, value, last_label_by_cat)
            elif len(cells) >= 3:
                # Handle GSMArena-like tables where first cell is a section <th> with rowspan
                if cells[0].name == "th":
                    hdr = normalize_text(cells[0].get_text(" ", strip=True))
                    if hdr:
                        current_cat = hdr
                    _add_spec_entry(
                        specs,
                        current_cat,
                        cells[1].get_text(" ", strip=True),
                        cells[2].get_text(" ", strip=True),
                        last_label_by_cat,
                    )

    return specs


def _extract_specs_from_dls(soup: BeautifulSoup) -> dict[str, dict[str, str]]:
    """Fallback detector for <dl> lists with <dt>/<dd> pairs."""
    specs: dict[str, dict[str, str]] = {}
    last_label_by_cat: dict[str, str] = {}

    for dl in soup.find_all("dl"):
        cat = _nearest_heading_before(dl) or "General"
        current_label = ""
        for child in dl.find_all(["dt", "dd"]):
            if child.name == "dt":
                current_label = normalize_text(child.get_text(" ", strip=True))
            elif child.name == "dd" and current_label:
                _add_spec_entry(
                    specs,
                    cat,
                    current_label,
                    child.get_text(" ", strip=True),
                    last_label_by_cat,
                )

    return specs


def _extract_specs_from_grids(soup: BeautifulSoup) -> dict[str, dict[str, str]]:
    """Fallback detector for two-column div/grid layouts with label-like left cells."""
    specs: dict[str, dict[str, str]] = {}
    last_label_by_cat: dict[str, str] = {}

    for container in soup.find_all(["div", "section", "ul"]):
        children = [c for c in container.find_all(recursive=False) if isinstance(c, Tag)]
        if len(children) < 3:
            continue

        pairs: list[tuple[str, str]] = []
        # Pattern A: each child row contains 2 sub-elements (label + value)
        for row in children:
            sub = [s for s in row.find_all(recursive=False) if isinstance(s, Tag)]
            if len(sub) == 2:
                left = normalize_text(sub[0].get_text(" ", strip=True))
                right = normalize_text(sub[1].get_text(" ", strip=True))
                if left and right and len(left) <= 45:
                    pairs.append((left, right))

        # Pattern B: flat 2-column CSS grid where children alternate label, value
        if not pairs and len(children) >= 6 and len(children) % 2 == 0:
            alt_pairs = [
                (
                    normalize_text(children[i].get_text(" ", strip=True)),
                    normalize_text(children[i + 1].get_text(" ", strip=True)),
                )
                for i in range(0, len(children), 2)
            ]
            if all(l and r and len(l) <= 45 for l, r in alt_pairs):
                avg_left = sum(len(l) for l, _ in alt_pairs) / len(alt_pairs)
                avg_right = sum(len(r) for _, r in alt_pairs) / len(alt_pairs)
                if avg_left <= avg_right:
                    pairs = alt_pairs

        if len(pairs) >= 3:
            avg_l = sum(len(l) for l, _ in pairs) / len(pairs)
            avg_r = sum(len(r) for _, r in pairs) / len(pairs)
            if avg_l <= avg_r + 10:
                cat = _nearest_heading_before(container) or "General"
                for left, right in pairs:
                    _add_spec_entry(specs, cat, left, right, last_label_by_cat)
                if specs:
                    return specs

    return specs


def parse_generic(soup: BeautifulSoup, url: str) -> dict:
    """Parse product details and specs generically from any product specification page."""
    name = extract_name(soup)
    brand = extract_brand(soup, name, url)
    slug = make_slug(name, fallback=slug_from_url(url))

    specs = _extract_specs_from_tables(soup)
    if not specs:
        specs = _extract_specs_from_dls(soup)
    if not specs:
        specs = _extract_specs_from_grids(soup)

    image_urls = extract_images(soup, url)

    return {
        "name": name,
        "brand": brand,
        "slug": slug,
        "specs": specs,
        "image_urls": image_urls,
    }


def parse_gsmarena(soup: BeautifulSoup, url: str) -> dict:
    """Site-specific parser override for gsmarena.com phone specification pages."""
    name = extract_name(soup)
    brand = extract_brand(soup, name, url, guess_from_name=True)
    slug = make_slug(name, fallback=slug_from_url(url))

    specs: dict[str, dict[str, str]] = {}
    last_label_by_cat: dict[str, str] = {}

    spec_tables = soup.select("#specs-list table") or soup.find_all("table")
    for table in spec_tables:
        th = table.find("th")
        category = normalize_text(th.get_text(" ", strip=True)) if th else "General"
        for row in table.find_all("tr"):
            ttl = row.find("td", class_="ttl")
            nfo = row.find("td", class_="nfo")
            if not nfo:
                continue
            label = ttl.get_text(" ", strip=True) if ttl else ""
            value = nfo.get_text(" ", strip=True)
            _add_spec_entry(specs, category, label, value, last_label_by_cat)

    # Fall back to generic table/dl/grid detection if GSMArena layout changed
    if not specs:
        return parse_generic(soup, url)

    image_urls = extract_images(
        soup,
        url,
        gallery_selectors=(".specs-photo-main", "#pictures-list"),
    )

    return {
        "name": name,
        "brand": brand,
        "slug": slug,
        "specs": specs,
        "image_urls": image_urls,
    }


def _mobiledokan_section_name(heading: str, product_name: str) -> str:
    """'Xiaomi Redmi Note 15 Price in Bangladesh 2026 & Release Date' -> 'Price'.

    Keeps CSV columns identical across products (no product name in categories).
    """
    text = normalize_text(heading)
    if product_name:
        text = re.sub(re.escape(product_name), "", text, flags=re.IGNORECASE)
    text = normalize_text(text)
    lower = text.lower()
    if "price in bangladesh" in lower or lower.startswith("price"):
        return "Price"
    if lower.endswith("benchmarks"):
        return "Benchmarks"
    return text or "General"


def parse_mobiledokan(soup: BeautifulSoup, url: str) -> dict:
    """Site-specific parser for mobiledokan.com product pages (/mobile/, /laptop/, /tablet/, ...).

    - Specs from #product-specs, with camera sub-groups kept apart
      ("Cameras - Primary Camera" vs "Cameras - Selfie Camera").
    - Price/benchmark tables get stable category names ("Price", "Benchmarks").
    - Only the product's own gallery (.mySwiper1) is used for images, not related-product sliders.
    - extra: official/unofficial BDT prices, market status, and storage/RAM variants (each a separate URL).
    """
    name = extract_name(soup)
    brand = extract_brand(soup, name, url)
    slug = make_slug(name, fallback=slug_from_url(url))

    specs: dict[str, dict[str, str]] = {}
    last_label_by_cat: dict[str, str] = {}

    def add_table_rows(table: Tag, category: str) -> None:
        for row in table.find_all("tr"):
            label_td = row.find("td", class_="td1")
            value_td = row.find("td", class_="td2")
            if value_td is None:
                continue
            label = label_td.get_text(" ", strip=True) if label_td else ""
            _add_spec_entry(specs, category, label, value_td.get_text(" ", strip=True), last_label_by_cat)

    # Each spec group is a div.row: an <h3> category, then optional "subgroup" labels and tables.
    spec_root = soup.select_one("#product-specs")
    seen_groups: set[int] = set()
    for heading in spec_root.find_all("h3") if spec_root else []:
        group = heading.find_parent("div", class_="row")
        if group is None or id(group) in seen_groups:
            continue
        seen_groups.add(id(group))
        category = normalize_text(heading.get_text(" ", strip=True))
        subgroup = ""
        for el in group.find_all(["div", "table"]):
            if el.name == "div" and "subgroup" in (el.get("class") or []):
                subgroup = normalize_text(el.get_text(" ", strip=True))
            elif el.name == "table" and el.find_parent("table") is None:
                add_table_rows(el, f"{category} - {subgroup}" if subgroup else category)

    # Price / benchmark / score tables that directly follow an <h2> outside the spec block
    for h2 in soup.find_all("h2"):
        if spec_root is not None and h2.find_parent(id="product-specs"):
            continue
        title = h2.get_text(" ", strip=True)
        if not re.search(r"price in bangladesh|benchmarks|scores", title, re.IGNORECASE):
            continue
        table = h2.find_next("table")
        if table is None or table.find_previous("h2") is not h2:
            continue  # the next table belongs to a later section
        add_table_rows(table, _mobiledokan_section_name(title, name))

    if not specs:
        return parse_generic(soup, url)

    extra: dict = {}
    price_rows = specs.get("Price", {})
    for label, key in (("Official Price", "official_price"), ("Unofficial Price", "unofficial_price")):
        if price_rows.get(label):
            parsed_price = parse_price(price_rows[label], "BDT")
            if parsed_price:
                parsed_price["currency"] = "BDT"
                extra[key] = parsed_price
    if price_rows.get("Market Status"):
        extra["market_status"] = price_rows["Market Status"]
    if price_rows.get("Release Date"):
        extra["release_date"] = price_rows["Release Date"]

    variants = []
    for a in soup.select(".price-variant-container a[href]"):
        label = normalize_text(a.find("span").get_text(" ", strip=True)) if a.find("span") else ""
        label = re.sub(r"\s+GB$", "", label) if re.search(r"GB\s+GB$", label) else label
        price_tag = a.find("small")
        variants.append(
            {
                "label": label,
                "price": parse_price(price_tag.get_text(" ", strip=True), "BDT") if price_tag else None,
                "url": urljoin(url, str(a["href"])),
                "current": "price-active" in (a.get("class") or []),
            }
        )
    if variants:
        extra["variants"] = variants

    image_urls = extract_images(soup, url, gallery_selectors=(".mySwiper1",))

    return {
        "name": name,
        "brand": brand,
        "slug": slug,
        "specs": specs,
        "image_urls": image_urls,
        "extra": extra,
    }


# Registry mapping normalized domain names to site-specific parser functions.
# To add a new override, define `parse_<site>(soup, url) -> dict` and add it here.
SITE_PARSERS: dict[str, Callable[[BeautifulSoup, str], dict]] = {
    "gsmarena.com": parse_gsmarena,
    "mobiledokan.com": parse_mobiledokan,
}

# Default product-page link patterns used by --crawl / --sitemap discovery when
# no --link-pattern is given. Regexes are matched against absolute URLs.
SITE_LINK_PATTERNS: dict[str, str] = {
    # Product pages look like /google_pixel_10_5g-13979.php (one hyphen before the id);
    # listing pages (samsung-phones-9.php) and reviews (x-review-123.php) do not match.
    "gsmarena.com": r"^https?://(?:www\.|m\.)?gsmarena\.com/[a-z0-9_]+-\d+\.php$",
    # /mobile/<slug>, /laptop/<slug>, ... but not /mobile/<slug>/specification or /gallery
    "mobiledokan.com": r"^https?://(?:www\.)?mobiledokan\.com/(?:mobile|laptop|tablet|camera|watch)/[a-z0-9-]+/?$",
}


def _lookup_by_domain(registry: dict, url: str):
    domain = normalize_domain(url)
    for registered_domain, value in registry.items():
        if domain == registered_domain or domain.endswith(f".{registered_domain}"):
            return value
    return None


def get_parser_for_url(url: str) -> Callable[[BeautifulSoup, str], dict]:
    """Select matching site override from SITE_PARSERS or default to parse_generic."""
    return _lookup_by_domain(SITE_PARSERS, url) or parse_generic


def get_link_pattern_for_url(url: str) -> str | None:
    """Return the registered product-link regex for a site, if any."""
    return _lookup_by_domain(SITE_LINK_PATTERNS, url)


def enrich_with_structured_data(result: dict, soup: BeautifulSoup, url: str) -> dict:
    """Merge schema.org JSON-LD / meta-tag product data into a parser result.

    Adds normalized fields (sku, gtin, mpn, description, category, price,
    availability, rating). JSON-LD name/brand fill gaps; JSON-LD brand replaces
    the weak "first word of the name" heuristic. JSON-LD images are preferred.
    """
    ld = extract_json_ld_product(soup, url)
    meta = extract_meta_product(soup)
    woo = extract_woocommerce_html(soup, url)

    cleaned = strip_site_name(result.get("name") or "", soup, url)
    if cleaned != result.get("name"):
        result["name"] = cleaned
        result["slug"] = make_slug(cleaned, fallback=slug_from_url(url))

    if woo:
        # Standard WooCommerce markup is more precise than generic table/heading heuristics
        if woo.get("specs"):
            result["specs"] = woo["specs"]
        if woo.get("image_urls"):
            result["image_urls"] = woo["image_urls"][:MAX_IMAGES_PER_PRODUCT]
        for key, value in (("description", woo.get("description")), ("sku", woo.get("sku")),
                           ("category", (woo.get("categories") or [None])[0])):
            if value and not result.get(key):
                result[key] = value
        extra = result.setdefault("extra", {})
        for key in ("short_description", "regular_price", "categories"):
            if woo.get(key):
                extra[key] = woo[key]

    if ld.get("name") and not result.get("name"):
        result["name"] = ld["name"]
        result["slug"] = make_slug(ld["name"], fallback=slug_from_url(url))
    if ld.get("brand"):
        result["brand"] = ld["brand"]

    for key in ("sku", "gtin", "mpn", "description", "category", "rating", "price_high"):
        if ld.get(key) is not None:
            result[key] = ld[key]

    specs = result.get("specs") or {}
    price = ld.get("price") or woo.get("price") or meta.get("price") or price_from_specs(specs)
    result["price"] = price
    result["availability"] = (
        ld.get("availability") or woo.get("availability") or meta.get("availability")
        or ("in_stock" if woo.get("price") else None)
    )

    if ld.get("properties"):
        bucket = specs.setdefault("Properties", {})
        for k, v in ld["properties"].items():
            bucket.setdefault(k, v)
        result["specs"] = specs

    if ld.get("image_urls"):
        merged: list[str] = []
        for img in ld["image_urls"] + list(result.get("image_urls") or []):
            if img not in merged:
                merged.append(img)
        result["image_urls"] = merged[:MAX_IMAGES_PER_PRODUCT]

    return result


def parse_product(html: str, url: str) -> dict:
    """Parse HTML into a normalized product dictionary for the given URL.

    Always returns keys: name, brand, slug, specs, image_urls, price, availability
    (plus sku/gtin/mpn/description/category/rating when structured data has them).
    """
    soup = make_soup(html)
    parser_fn = get_parser_for_url(url)
    result = parser_fn(soup, url)
    return enrich_with_structured_data(result, soup, url)
