"""Product URL discovery: category/listing page crawling with pagination, and XML sitemaps.

Both functions take a ``fetch(url) -> str | None`` callable (the polite,
robots-aware, SSRF-guarded client in scrape.py provides it), so this module
does no networking of its own and is easy to test.
"""

from __future__ import annotations

import gzip
import re
import xml.etree.ElementTree as ET
from typing import Callable
from urllib.parse import urldefrag, urljoin

from parsers import make_soup, normalize_domain

Fetch = Callable[[str], "str | bytes | None"]

NEXT_TEXT_RE = re.compile(r"^\s*(next(\s+page)?|›|»|>|→|older)\s*[›»>→]?\s*$", re.IGNORECASE)


def _same_site(url: str, base: str) -> bool:
    a, b = normalize_domain(url), normalize_domain(base)
    return bool(a) and (a == b or a.endswith("." + b) or b.endswith("." + a))


def find_next_page(soup, page_url: str) -> str | None:
    """Locate a pagination 'next' link via rel=next, aria-label/title, class, or link text."""
    for tag in soup.find_all(["link", "a"], rel=True, href=True):
        rels = tag.get("rel") or []
        rels = rels if isinstance(rels, list) else str(rels).split()
        if "next" in [r.lower() for r in rels]:
            return urljoin(page_url, str(tag["href"]))

    for a in soup.find_all("a", href=True):
        href = str(a["href"]).strip()
        if not href or href.startswith(("#", "javascript:")):
            continue
        label = " ".join(
            str(a.get(attr) or "") for attr in ("aria-label", "title")
        ).lower()
        classes = " ".join(a.get("class") or []).lower()
        text = a.get_text(" ", strip=True)
        if (
            "next" in label
            or re.search(r"(^|[\s_-])next([\s_-]|$)", classes)
            or (text and NEXT_TEXT_RE.match(text))
        ):
            return urljoin(page_url, href)
    return None


def discover_from_listing(
    fetch: Fetch,
    start_url: str,
    link_pattern: str,
    max_pages: int = 5,
    log: Callable[[str], None] = print,
) -> list[str]:
    """Collect product URLs matching ``link_pattern`` from a listing page and its next pages."""
    pattern = re.compile(link_pattern)
    found: list[str] = []
    seen_found: set[str] = set()
    visited: set[str] = set()
    page_url: str | None = start_url

    for page_no in range(1, max_pages + 1):
        if not page_url or page_url in visited:
            break
        visited.add(page_url)
        log(f"[DISCOVER] listing page {page_no}/{max_pages}: {page_url}")
        html = fetch(page_url)
        if html is None:
            break
        if isinstance(html, bytes):
            html = html.decode("utf-8", errors="replace")
        soup = make_soup(html)

        before = len(found)
        for a in soup.find_all("a", href=True):
            url = urldefrag(urljoin(page_url, str(a["href"]).strip()))[0]
            if not url.startswith(("http://", "https://")) or not _same_site(url, start_url):
                continue
            if pattern.search(url) and url not in seen_found:
                seen_found.add(url)
                found.append(url)
        log(f"[DISCOVER] +{len(found) - before} product link(s) (total {len(found)})")

        nxt = find_next_page(soup, page_url)
        if not nxt or not _same_site(nxt, start_url):
            break
        page_url = nxt
    return found


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def parse_sitemap(content: str | bytes) -> tuple[list[str], list[str]]:
    """Return (page_urls, child_sitemap_urls) from sitemap XML (gzip accepted)."""
    if isinstance(content, str):
        content = content.encode("utf-8")
    if content[:2] == b"\x1f\x8b":
        content = gzip.decompress(content)
    root = ET.fromstring(content)
    pages: list[str] = []
    children: list[str] = []
    kind = _local(root.tag)
    for entry in root:
        loc = next((c.text for c in entry if _local(c.tag) == "loc" and c.text), None)
        if not loc:
            continue
        (children if kind == "sitemapindex" else pages).append(loc.strip())
    return pages, children


# Child sitemaps that never list products (WordPress/Yoast/Shopify/custom naming).
NON_PRODUCT_SITEMAP_RE = re.compile(
    r"(news|blog|post|article|review|compar|author|tag|categor|brand|static|pages?[-_.]|topten|"
    r"showroom|service|benchmark|video|faq|event|press|career|job|store-?locat|location|collection)",
    re.IGNORECASE,
)
PRODUCT_TAXONOMY_RE = re.compile(r"product[_-]?(cat|tag|brand|categor)", re.IGNORECASE)


def is_non_product_sitemap(url: str, skip_re: "re.Pattern[str]" = NON_PRODUCT_SITEMAP_RE) -> bool:
    """True for child sitemaps that list no product pages.

    'product' in the name wins (e.g. WordPress 'wp-sitemap-posts-product-1.xml'),
    except product taxonomies such as WooCommerce 'product_cat-sitemap.xml'.
    """
    name = url.rsplit("/", 1)[-1]
    if PRODUCT_TAXONOMY_RE.search(name):
        return True
    if re.search(r"product", name, re.IGNORECASE):
        return False
    return bool(skip_re.search(name))


# Page URLs that are clearly not product pages.
NON_PRODUCT_PATH_RE = re.compile(
    r"/(blog|news|tag|tags|category|categories|author|page|pages|cart|checkout|account|login|"
    r"register|contact|about|privacy|terms|faq|search|wishlist|compare|reviews?|feed|wp-content|wp-json|"
    r"elementor-hf|elementor_library|woolentor-template|product-category|product-tag)(/|$)",
    re.IGNORECASE,
)
# Shop/catalog index pages (listings, not products)
LISTING_ROOT_RE = re.compile(r"^/(shop|store|products?|catalog|collections?)/?$", re.IGNORECASE)


def find_sitemaps(fetch: Fetch, site_url: str) -> list[str]:
    """Sitemap URLs from robots.txt 'Sitemap:' lines, else common default locations."""
    parsed_root = re.match(r"^(https?://[^/]+)", site_url)
    if not parsed_root:
        return []
    root = parsed_root.group(1)
    robots = fetch(f"{root}/robots.txt")
    if isinstance(robots, bytes):
        robots = robots.decode("utf-8", errors="replace")
    found = []
    for line in (robots or "").splitlines():
        if line.strip().lower().startswith("sitemap:"):
            url = line.split(":", 1)[1].strip()
            if url and url not in found:
                found.append(url)
    if found:
        return found
    for candidate in ("/sitemap.xml", "/sitemap_index.xml", "/wp-sitemap.xml", "/product-sitemap.xml"):
        content = fetch(root + candidate)
        if content:
            try:
                parse_sitemap(content)
                return [root + candidate]
            except (ET.ParseError, OSError, EOFError):
                continue
    return []


def discover_whole_site(
    fetch: Fetch,
    site_url: str,
    link_pattern: str | None = None,
    log: Callable[[str], None] = print,
) -> list[str]:
    """All product-looking URLs of a site, via its sitemaps.

    With ``link_pattern`` only matching URLs are kept. Without one, obvious
    non-product sitemaps/paths are skipped; remaining pages are checked for
    product data while scraping (ScrapeConfig.require_product_data).
    """
    sitemaps = find_sitemaps(fetch, site_url)
    if not sitemaps:
        log("[DISCOVER] No sitemap found for this site")
        return []
    urls: list[str] = []
    seen: set[str] = set()
    for sm in sitemaps:
        for url in discover_from_sitemap(
            fetch, sm, link_pattern, None, max_sitemaps=2000, log=log,
            skip_child=NON_PRODUCT_SITEMAP_RE,
        ):
            if url in seen:
                continue
            url_path = re.sub(r"^https?://[^/]+", "", url).split("?", 1)[0]
            if not link_pattern and (NON_PRODUCT_PATH_RE.search(url_path) or LISTING_ROOT_RE.match(url_path)):
                continue
            path = re.sub(r"^https?://[^/]+", "", url).strip("/")
            if not link_pattern and not path:
                continue  # the homepage
            seen.add(url)
            urls.append(url)
    return urls


def discover_from_sitemap(
    fetch: Fetch,
    sitemap_url: str,
    link_pattern: str | None = None,
    limit: int | None = None,
    max_sitemaps: int = 50,
    log: Callable[[str], None] = print,
    skip_child: "re.Pattern[str] | None" = None,
) -> list[str]:
    """Walk a sitemap (or sitemap index) and return page URLs matching ``link_pattern``.

    ``skip_child``: child sitemaps whose URL matches are not fetched.
    """
    pattern = re.compile(link_pattern) if link_pattern else None
    queue = [sitemap_url]
    seen_maps: set[str] = set()
    found: list[str] = []
    seen: set[str] = set()

    while queue and len(seen_maps) < max_sitemaps:
        url = queue.pop(0)
        if url in seen_maps or not _same_site(url, sitemap_url):
            continue
        seen_maps.add(url)
        log(f"[DISCOVER] sitemap: {url}")
        content = fetch(url)
        if content is None:
            continue
        try:
            pages, children = parse_sitemap(content)
        except (ET.ParseError, OSError, EOFError) as exc:
            log(f"[WARN] Could not parse sitemap {url}: {exc}")
            continue
        for child in children:
            if skip_child is not None and is_non_product_sitemap(child, skip_child):
                log(f"[DISCOVER] skipping non-product sitemap: {child}")
                continue
            queue.append(child)
        for page in pages:
            if page in seen or not _same_site(page, sitemap_url):
                continue
            if pattern and not pattern.search(page):
                continue
            seen.add(page)
            found.append(page)
            if limit is not None and len(found) >= limit:
                return found
    return found
