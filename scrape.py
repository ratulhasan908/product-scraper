"""CLI product page scraper: URL(s) -> structured JSON, flattened CSV, images, raw HTML.

Usage examples:
    python scrape.py --url "https://www.gsmarena.com/google_pixel_10_5g-13979.php"
    python scrape.py --urls-file example_urls.txt --max 3 --out ./output
    python scrape.py --crawl "https://www.gsmarena.com/samsung-phones-9.php" --max-pages 2 --max 10
    python scrape.py --sitemap "https://example.com/sitemap.xml" --link-pattern "/product/" --max 50
    python scrape.py --reparse ./output/gsmarena.com_20261202_172712 --woocommerce

Exit codes:
    0  every URL was scraped (or already present)
    1  fatal setup error (bad arguments, unreadable URL file, damaged data.json)
    2  finished, but at least one URL failed / was blocked / nothing was discovered
    130 interrupted with Ctrl+C (progress so far is saved)

Programmatic use (e.g. from an app):
    from scrape import ScrapeConfig, run_scrape
    summary = run_scrape(["https://..."], ScrapeConfig(out_root=Path("out")))
"""

from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import os
from pathlib import Path
import random
import re
import sys
import time
from typing import Any, Callable
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

import requests

from discovery import discover_from_listing, discover_from_sitemap, discover_whole_site
from netguard import GuardedSession, UnsafeURLError, check_url_safe, is_url_safe
from parsers import (
    MAX_IMAGES_PER_PRODUCT,
    get_link_pattern_for_url,
    make_soup,
    normalize_domain,
    parse_product,
    slug_from_url,
)
from storage import (
    DataFileError,
    load_existing_products,
    persist_products,
    write_json,
)

# ---------------------------------------------------------------------------
# Defaults (override with CLI flags or SCRAPER_* environment variables)
# ---------------------------------------------------------------------------

# Rotating pool of realistic desktop browser User-Agent strings.
USER_AGENTS: list[str] = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:132.0) Gecko/20100101 Firefox/132.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14.7; rv:132.0) Gecko/20100101 Firefox/132.0",
    "Mozilla/5.0 (X11; Ubuntu; Linux x86_64; rv:131.0) Gecko/20100101 Firefox/131.0",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
]

DEFAULT_MIN_DELAY = 5.0
DEFAULT_MAX_DELAY = 10.0
DEFAULT_MAX_RETRIES = 3
DEFAULT_TIMEOUT = 20.0
DEFAULT_MAX_IMAGE_MB = 15.0
# Floor for --min-delay from the CLI, to keep the scraper polite.
MIN_ALLOWED_DELAY = 1.0

HTML_ACCEPT = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
IMAGE_ACCEPT = "image/avif,image/webp,image/apng,image/*,*/*;q=0.8"

# data.json is rewritten at most this often during a run (and always at the end).
PERSIST_EVERY_SECONDS = 2.0

# URL statuses that count as success for the exit code.
# not_product: page had no product data and require_product_data was set (e.g. a blog page in a whole-site scrape)
OK_STATUSES = {"saved", "skipped_existing", "not_product"}


@dataclass
class ScrapeConfig:
    out_root: Path = Path("./output")
    min_delay: float = DEFAULT_MIN_DELAY
    max_delay: float = DEFAULT_MAX_DELAY
    max_retries: int = DEFAULT_MAX_RETRIES
    timeout: float = DEFAULT_TIMEOUT
    proxy_url: str | None = None
    user_agents: list[str] = field(default_factory=lambda: list(USER_AGENTS))
    render: str = "auto"  # auto | always | never
    headed: bool = False
    download_images: bool = True
    max_images: int = MAX_IMAGES_PER_PRODUCT
    max_image_bytes: int = int(DEFAULT_MAX_IMAGE_MB * 1024 * 1024)
    allow_private_hosts: bool = False
    robots_unreachable: str = "skip"  # skip | allow
    woocommerce: bool = False
    refresh: bool = False  # re-scrape URLs already in data.json (e.g. to update prices)
    # Skip (don't save) pages with no product data: no specs, price or SKU. For whole-site scrapes.
    require_product_data: bool = False
    log: Callable[[str], None] = print
    # Hooks for UIs: stop requests and per-URL progress (index, total, result)
    should_stop: Callable[[], bool] | None = None
    on_result: Callable[[int, int, "UrlResult"], None] | None = None


class RobotsUnavailable(Exception):
    """robots.txt could not be loaded (network error / 5xx / 429), so the site is skipped."""


class StopRequested(Exception):
    """Raised during discovery when ScrapeConfig.should_stop() becomes true."""


class FetchError(Exception):
    """A URL could not be fetched. ``kind`` is unsafe_url | http_error | network_error."""

    def __init__(self, message: str, kind: str = "network_error", status: int | None = None):
        super().__init__(message)
        self.kind = kind
        self.status = status


def utc_now_iso() -> str:
    """Return current UTC timestamp formatted as ISO-8601 with trailing 'Z'."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log_error(errors_log_path: Path, level: str, url: str, message: str) -> None:
    """Append a timestamped log line to errors.log."""
    line = f"[{utc_now_iso()}] [{level.upper()}] {url} | {message}\n"
    with errors_log_path.open("a", encoding="utf-8") as fh:
        fh.write(line)


# ---------------------------------------------------------------------------
# HTTP client
# ---------------------------------------------------------------------------


class PoliteHttpClient:
    """HTTP client with polite delays, UA rotation, retries, robots.txt and SSRF guard."""

    def __init__(self, config: ScrapeConfig, errors_log_path: Path) -> None:
        self.config = config
        self.errors_log_path = errors_log_path
        self.session = GuardedSession(allow_private=config.allow_private_hosts)
        if config.proxy_url:
            self.session.proxies.update({"http": config.proxy_url, "https": config.proxy_url})

        self._last_request_ts: float | None = None
        self._current_ua: str = random.choice(config.user_agents)
        # origin -> RobotFileParser, or True (allow all) / False (disallow all)
        self._robots_cache: dict[str, RobotFileParser | bool] = {}
        self._crawl_delay: dict[str, float] = {}
        self._robots_errors: dict[str, str] = {}

    # -- helpers -----------------------------------------------------------

    def _log(self, level: str, url: str, message: str) -> None:
        log_error(self.errors_log_path, level, url, message)

    @staticmethod
    def _origin(url: str) -> str:
        parsed = urlparse(url)
        return f"{parsed.scheme}://{parsed.netloc}"

    def _pick_different_ua(self) -> str:
        alternatives = [ua for ua in self.config.user_agents if ua != self._current_ua]
        self._current_ua = random.choice(alternatives or self.config.user_agents)
        return self._current_ua

    def _build_headers(self, accept: str) -> dict[str, str]:
        return {
            "User-Agent": self._current_ua,
            "Accept": accept,
            "Accept-Language": "en-US,en;q=0.9",
            "Accept-Encoding": "gzip, deflate",
            "Connection": "keep-alive",
        }

    def _backoff(self, attempt: int) -> float:
        return max(self.config.min_delay, 5.0 * (2**attempt)) + random.uniform(0.5, 2.0)

    def wait_polite_delay(self, url: str | None = None) -> None:
        """Space requests by a random delay, raised to the site's robots.txt Crawl-delay."""
        low = self.config.min_delay
        if url:
            low = max(low, self._crawl_delay.get(self._origin(url), 0.0))
        high = max(self.config.max_delay, low)
        target_delay = random.uniform(low, high)
        if self._last_request_ts is not None:
            remaining = target_delay - (time.monotonic() - self._last_request_ts)
            if remaining > 0:
                time.sleep(remaining)
        self._last_request_ts = time.monotonic()

    # -- robots.txt (RFC 9309) --------------------------------------------

    def robots_problem(self, url: str) -> str:
        """Why a site is being skipped because of robots.txt ('' if robots.txt loaded fine)."""
        return self._robots_errors.get(self._origin(url), "")

    def _robots_unreachable(self, robots_url: str, reason: str) -> bool:
        allow = self.config.robots_unreachable == "allow"
        if not allow:
            self._robots_errors[self._origin(robots_url)] = reason
        action = "proceeding (--robots-unreachable allow)" if allow else "skipping this site"
        self._log("WARN", robots_url, f"robots.txt unreachable ({reason}); {action}")
        return allow

    def _get_robots(self, url: str) -> RobotFileParser | bool:
        origin = self._origin(url)
        if origin in self._robots_cache:
            return self._robots_cache[origin]

        robots_url = urljoin(origin, "/robots.txt")
        result: RobotFileParser | bool
        resp = None
        error = ""
        # Retry temporary problems (timeouts, 5xx, 429) before treating the site as off-limits
        for attempt in range(self.config.max_retries + 1):
            try:
                self.wait_polite_delay()
                resp = self.session.get(
                    robots_url,
                    headers=self._build_headers("text/plain,*/*;q=0.8"),
                    timeout=self.config.timeout,
                )
            except UnsafeURLError as exc:
                error, resp = f"unsafe redirect: {exc}", None
                break
            except requests.RequestException as exc:
                error, resp = str(exc), None
            else:
                if not (resp.status_code == 429 or resp.status_code >= 500):
                    break
                error = f"HTTP {resp.status_code}"
            if attempt < self.config.max_retries:
                backoff = self._backoff(attempt)
                self._log("RETRY", robots_url, f"{error}; retry {attempt + 1}/{self.config.max_retries} after {backoff:.1f}s")
                time.sleep(backoff)

        if resp is None or resp.status_code == 429 or resp.status_code >= 500:
            result = self._robots_unreachable(robots_url, error)
        else:
            status = resp.status_code
            if 200 <= status < 300:
                rp = RobotFileParser()
                rp.set_url(robots_url)
                rp.parse(resp.text.splitlines())
                delay = rp.crawl_delay(self._current_ua)
                if delay:
                    try:
                        self._crawl_delay[origin] = float(delay)
                        self.config.log(f"[INFO] {origin} robots.txt Crawl-delay: {delay}s")
                    except (TypeError, ValueError):
                        pass
                result = rp
            elif 400 <= status < 500 and status != 429:
                # RFC 9309 2.3.1.3: robots.txt "unavailable" -> no restrictions.
                result = True
            else:  # pragma: no cover - 1xx/3xx leftovers
                result = self._robots_unreachable(robots_url, f"HTTP {status}")

        self._robots_cache[origin] = result
        return result

    def is_allowed_by_robots(self, url: str) -> bool:
        """Return whether robots.txt permits fetching this URL.

        RobotFileParser.can_fetch already falls back to the ``*`` group when no
        group names our user agent, so only one check is needed.
        """
        robots = self._get_robots(url)
        if isinstance(robots, bool):
            return robots
        return robots.can_fetch(self._current_ua, url)

    # -- fetching -----------------------------------------------------------

    def get_with_retries(
        self,
        url: str,
        accept: str = HTML_ACCEPT,
        referer: str | None = None,
        stream: bool = False,
    ) -> requests.Response:
        """GET with polite delay, UA rotation on 403/429 and exponential backoff.

        Raises FetchError when the URL is unsafe or still fails after retries.
        """
        try:
            check_url_safe(url, self.config.allow_private_hosts)
        except UnsafeURLError as exc:
            self._log("ERROR", url, f"Blocked unsafe URL: {exc}")
            raise FetchError(str(exc), kind="unsafe_url") from exc

        retries = self.config.max_retries
        for attempt in range(retries + 1):
            self.wait_polite_delay(url)
            headers = self._build_headers(accept)
            if referer:
                headers["Referer"] = referer

            try:
                resp = self.session.get(
                    url, headers=headers, timeout=self.config.timeout, stream=stream
                )
            except UnsafeURLError as exc:
                self._log("ERROR", url, f"Blocked unsafe redirect: {exc}")
                raise FetchError(f"Unsafe redirect: {exc}", kind="unsafe_url") from exc
            except requests.RequestException as exc:
                if attempt < retries:
                    backoff = self._backoff(attempt)
                    self._log("RETRY", url, f"Network error ({exc}); retry {attempt + 1}/{retries} after {backoff:.1f}s")
                    time.sleep(backoff)
                    continue
                self._log("ERROR", url, f"Network error after {retries} retries: {exc}")
                raise FetchError(f"Network error: {exc}", kind="network_error") from exc

            status = resp.status_code
            retryable = status in (403, 429) or 500 <= status < 600
            if retryable:
                resp.close()
                if attempt < retries:
                    backoff = self._backoff(attempt)
                    note = ""
                    if status in (403, 429):
                        note = f"; switched UA to '{self._pick_different_ua()[:40]}...'"
                    retry_after = resp.headers.get("Retry-After", "")
                    if retry_after.isdigit():
                        backoff = max(backoff, min(float(retry_after), 300.0))
                    self._log("RETRY", url, f"HTTP {status}{note}; retry {attempt + 1}/{retries} after {backoff:.1f}s")
                    time.sleep(backoff)
                    continue
                self._log("ERROR", url, f"HTTP {status} persisted after {retries} retries")
                raise FetchError(f"HTTP {status}", kind="http_error", status=status)

            if status >= 400:
                resp.close()
                self._log("ERROR", url, f"HTTP {status} (non-retryable client error)")
                raise FetchError(f"HTTP {status}", kind="http_error", status=status)

            return resp

        raise FetchError("Retries exhausted", kind="network_error")  # pragma: no cover

    def fetch_html_playwright(self, url: str) -> tuple[str, str]:
        """Render a URL in Chromium. Returns (html, final_url). Every request is SSRF-checked."""
        from playwright.sync_api import sync_playwright

        allow_private = self.config.allow_private_hosts
        check_url_safe(url, allow_private)
        safe_cache: dict[str, bool] = {}

        def guard(route) -> None:
            req = route.request
            if req.resource_type in ("image", "media", "font"):
                return route.abort()
            parsed = urlparse(req.url)
            if parsed.scheme in ("data", "blob", "about"):
                return route.continue_()
            key = f"{parsed.scheme}://{parsed.netloc}"
            if key not in safe_cache:
                safe_cache[key] = is_url_safe(req.url, allow_private)
            return route.continue_() if safe_cache[key] else route.abort()

        self.wait_polite_delay(url)
        launch_kwargs: dict[str, Any] = {"headless": not self.config.headed}
        if self.config.proxy_url:
            launch_kwargs["proxy"] = {"server": self.config.proxy_url}

        with sync_playwright() as p:
            browser = p.chromium.launch(**launch_kwargs)
            try:
                context = browser.new_context(user_agent=self._current_ua, locale="en-US")
                page = context.new_page()
                page.route("**/*", guard)
                page.goto(url, wait_until="domcontentloaded", timeout=30_000)
                try:
                    page.wait_for_load_state("networkidle", timeout=8_000)
                except Exception:
                    pass  # long-polling pages never go idle; use what we have
                final_url = page.url
                # Redirects are not always routed; validate where we ended up.
                check_url_safe(final_url, allow_private)
                return page.content(), final_url
            finally:
                browser.close()


# ---------------------------------------------------------------------------
# Output folder
# ---------------------------------------------------------------------------


def resolve_target_folder(out_root: Path, first_url: str) -> Path:
    """Resolve or create the {domain}_{YYYYMMDD_HHMMSS} folder under out_root.

    - If ``out_root`` itself contains ``data.json``, use it directly.
    - Else reuse the most recent ``{domain}_*`` subfolder that has ``data.json``
      (incremental mode: already-scraped URLs are skipped).
    - Otherwise create a fresh ``{domain}_{YYYYMMDD_HHMMSS}`` folder.
    """
    if (out_root / "data.json").exists():
        target = out_root
    else:
        domain = normalize_domain(first_url) or "unknown"
        safe_domain = re.sub(r"[^a-zA-Z0-9.-]+", "_", domain)
        existing_runs = sorted(
            (p for p in out_root.glob(f"{safe_domain}_*") if p.is_dir() and (p / "data.json").exists()),
            key=lambda p: p.name,
            reverse=True,
        )
        if existing_runs:
            target = existing_runs[0]
        else:
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            target = out_root / f"{safe_domain}_{timestamp}"

    (target / "images").mkdir(parents=True, exist_ok=True)
    (target / "raw_html").mkdir(parents=True, exist_ok=True)
    return target


# ---------------------------------------------------------------------------
# Images
# ---------------------------------------------------------------------------


def sniff_image_type(head: bytes) -> str | None:
    """Return a file extension from image magic bytes, or None if not a known image."""
    if head.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp"
    if head[4:8] == b"ftyp" and head[8:12] in (b"avif", b"avis"):
        return ".avif"
    return None


class ImageRejected(Exception):
    pass


def _save_image_response(resp: requests.Response, dest_stem: Path, max_bytes: int) -> Path:
    """Stream an image response to disk, enforcing type and size. Returns the final path."""
    with resp:
        ctype = (resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype and not (ctype.startswith("image/") or ctype in ("application/octet-stream", "binary/octet-stream")):
            raise ImageRejected(f"Content-Type {ctype!r} is not an image")
        length = resp.headers.get("Content-Length", "")
        if length.isdigit() and int(length) > max_bytes:
            raise ImageRejected(f"Content-Length {int(length)} exceeds limit {max_bytes}")

        tmp = dest_stem.with_suffix(".part")
        total = 0
        head = b""
        try:
            with tmp.open("wb") as fh:
                for chunk in resp.iter_content(chunk_size=64 * 1024):
                    if not chunk:
                        continue
                    if len(head) < 16:
                        head += chunk[: 16 - len(head)]
                    total += len(chunk)
                    if total > max_bytes:
                        raise ImageRejected(f"Download exceeded limit {max_bytes} bytes")
                    fh.write(chunk)
            ext = sniff_image_type(head)
            if ext is None:
                raise ImageRejected("Response body is not a recognised image (JPEG/PNG/GIF/WebP/AVIF)")
            final = dest_stem.with_suffix(ext)
            os.replace(tmp, final)
            return final
        finally:
            if tmp.exists():
                tmp.unlink()


def download_product_images(
    client: PoliteHttpClient,
    image_urls: list[str],
    slug: str,
    page_url: str,
    target_dir: Path,
    errors_log_path: Path,
) -> tuple[list[str], int]:
    """Download up to config.max_images images to images/{slug}-{n}.{ext}.

    Returns (saved relative paths, number of failures).
    """
    cfg = client.config
    saved: list[str] = []
    failures = 0
    for idx, img_url in enumerate(image_urls[: cfg.max_images], start=1):
        try:
            resp = client.get_with_retries(img_url, accept=IMAGE_ACCEPT, referer=page_url, stream=True)
            final = _save_image_response(resp, target_dir / "images" / f"{slug}-{idx}", cfg.max_image_bytes)
        except (FetchError, ImageRejected, requests.RequestException, OSError) as exc:
            failures += 1
            log_error(errors_log_path, "WARN", img_url, f"Image #{idx} for {slug} not saved: {exc}")
            continue
        saved.append(f"images/{final.name}")
    return saved, failures


# ---------------------------------------------------------------------------
# URL handling
# ---------------------------------------------------------------------------


def load_urls(url: list[str] | str | None, urls_file: str | None, max_count: int | None) -> list[str]:
    """Collect URLs from --url (repeatable) or --urls-file, de-duplicated, applying --max."""
    urls: list[str] = []
    if url:
        urls.extend(u.strip() for u in ([url] if isinstance(url, str) else url) if u.strip())
    elif urls_file:
        file_path = Path(urls_file)
        if not file_path.exists():
            raise FileNotFoundError(f"URLs file not found: {file_path}")
        for line in file_path.read_text(encoding="utf-8-sig").splitlines():
            stripped = line.strip()
            if stripped and not stripped.startswith("#"):
                urls.append(stripped)

    urls = list(dict.fromkeys(urls))
    if max_count is not None:
        if max_count < 0:
            raise ValueError("--max must be non-negative")
        urls = urls[:max_count]
    return urls


def unique_slug(base_slug: str, used_slugs: set[str]) -> str:
    """Ensure slug uniqueness within the output folder."""
    if base_slug not in used_slugs:
        used_slugs.add(base_slug)
        return base_slug
    counter = 2
    while f"{base_slug}-{counter}" in used_slugs:
        counter += 1
    candidate = f"{base_slug}-{counter}"
    used_slugs.add(candidate)
    return candidate


def looks_like_js_shell(html: str) -> bool:
    """Heuristic: page has scripts but almost no visible text (SPA shell awaiting hydration)."""
    soup = make_soup(html)
    scripts = soup.find_all("script")
    for tag in soup(["script", "style", "noscript", "template"]):
        tag.decompose()
    body = soup.body or soup
    visible = len(body.get_text(" ", strip=True))
    return bool(scripts) and visible < 400


def _has_product_data(parsed: dict) -> bool:
    return bool(parsed.get("specs") or parsed.get("price") or parsed.get("sku"))


def _spec_count(parsed: dict | None) -> int:
    if not parsed:
        return 0
    return sum(len(v) for v in (parsed.get("specs") or {}).values() if isinstance(v, dict))


@dataclass
class UrlResult:
    url: str
    status: str  # saved | skipped_existing | not_product | skipped_robots | unsafe_url | fetch_failed | parse_failed | error
    message: str = ""
    slug: str = ""
    name: str = ""
    spec_count: int = 0
    images_saved: int = 0
    image_failures: int = 0
    rendered: bool = False
    product: dict[str, Any] | None = field(default=None, repr=False)

    def to_summary(self) -> dict[str, Any]:
        d = asdict(self)
        d.pop("product", None)
        return d


# ---------------------------------------------------------------------------
# Scrape session
# ---------------------------------------------------------------------------


class ScrapeSession:
    """One output folder + HTTP client. Use ``run(urls)``; discovery helpers feed it URLs."""

    def __init__(self, config: ScrapeConfig, seed_url: str) -> None:
        self.config = config
        self.log = config.log
        config.out_root.mkdir(parents=True, exist_ok=True)
        self.target_dir = resolve_target_folder(config.out_root, seed_url)
        self.errors_log_path = self.target_dir / "errors.log"
        self.errors_log_path.touch(exist_ok=True)
        # Raises DataFileError on a damaged data.json -- never overwrite it.
        self.products = load_existing_products(self.target_dir / "data.json")
        self.scraped_urls = {p["url"] for p in self.products if "url" in p}
        self.used_slugs = {p["slug"] for p in self.products if "slug" in p}
        self.client = PoliteHttpClient(config, self.errors_log_path)

    # -- discovery ---------------------------------------------------------

    def _fetch_for_discovery(self, url: str, binary: bool = False) -> str | bytes | None:
        if self.config.should_stop and self.config.should_stop():
            raise StopRequested()
        if not is_url_safe(url, self.config.allow_private_hosts):
            self.log(f"[SKIP] Unsafe discovery URL: {url}")
            log_error(self.errors_log_path, "ERROR", url, "Unsafe discovery URL blocked")
            return None
        if not self.client.is_allowed_by_robots(url):
            problem = self.client.robots_problem(url)
            if problem:
                raise RobotsUnavailable(
                    f"Could not load the site's robots.txt ({problem[:150]}). The site may be down or "
                    "blocking automated visitors. Please try again in a few minutes."
                )
            self.log(f"[SKIP] robots.txt disallows {url}")
            log_error(self.errors_log_path, "WARN", url, "Discovery page disallowed by robots.txt")
            return None
        try:
            resp = self.client.get_with_retries(url, accept=HTML_ACCEPT if not binary else "application/xml,text/xml,*/*;q=0.8")
        except FetchError as exc:
            self.log(f"[ERROR] Discovery fetch failed for {url}: {exc}")
            return None
        return resp.content if binary else resp.text

    def discover_listing(self, start_url: str, link_pattern: str, max_pages: int) -> list[str]:
        return discover_from_listing(self._fetch_for_discovery, start_url, link_pattern, max_pages, log=self.log)

    def discover_sitemap(self, sitemap_url: str, link_pattern: str | None, limit: int | None) -> list[str]:
        return discover_from_sitemap(
            lambda u: self._fetch_for_discovery(u, binary=True), sitemap_url, link_pattern, limit, log=self.log
        )

    def fetch_json(self, url: str) -> tuple[Any, dict] | None:
        """GET a JSON URL politely (robots, SSRF guard, delays). Returns (data, headers) or None."""
        if self.config.should_stop and self.config.should_stop():
            raise StopRequested()
        if not is_url_safe(url, self.config.allow_private_hosts) or not self.client.is_allowed_by_robots(url):
            return None
        try:
            resp = self.client.get_with_retries(url, accept="application/json")
        except FetchError:
            return None
        if "json" not in (resp.headers.get("Content-Type") or "").lower():
            return None
        try:
            return resp.json(), dict(resp.headers)
        except ValueError:
            return None

    def scrape_woocommerce(self, url: str, scope: str = "site", contains: str = "") -> dict[str, Any] | None:
        """Scrape via the WooCommerce Store API if the site has one; else return None.

        scope: "site" (all products), "category" (a /product-category/<slug>/ URL),
        or "page" (a /product/<slug>/ URL). Returns the run summary.
        """
        import json as _json

        import woocommerce as woo

        if not woo.detect_store_api(self.fetch_json, url):
            return None
        self.log("[WOO] WooCommerce store detected: reading its product feed (exact data, no page parsing)")
        category_id = slug = None
        if scope == "category":
            category_id = woo.category_id_for_url(self.fetch_json, url)
            if category_id is None:
                return None  # not a /product-category/ URL; caller falls back to HTML
        elif scope == "page":
            slug = woo._slug_from_path(url, "product")
            if not slug:
                return None
        raw_products = woo.fetch_products(self.fetch_json, url, category_id=category_id, slug=slug, log=self.log)
        by_url: dict[str, dict] = {}
        for p in raw_products:
            link = p.get("permalink") or f"{woo.site_root(url)}/?p={p.get('id')}"
            if not contains or contains.lower() in link.lower():
                by_url[link] = p
        self.log(f"[DISCOVER] {len(by_url)} product URL(s) found")
        self.woo_found = len(by_url)

        def process(product_url: str) -> UrlResult:
            raw = by_url[product_url]
            parsed = woo.product_to_parsed(raw)
            return self.save_parsed(product_url, parsed, _json.dumps(raw, ensure_ascii=False, indent=1),
                                    product_url, raw_ext=".json")

        return self.run(list(by_url), processor=process)

    def discover_site(self, site_url: str, link_pattern: str | None) -> list[str]:
        """Every product URL of the site, found through its sitemaps (robots.txt / defaults)."""
        return discover_whole_site(
            lambda u: self._fetch_for_discovery(u, binary=True), site_url, link_pattern, log=self.log
        )

    # -- per-URL -----------------------------------------------------------

    def _render(self, url: str) -> tuple[str, str] | None:
        try:
            return self.client.fetch_html_playwright(url)
        except ImportError:
            log_error(self.errors_log_path, "WARN", url, "Playwright not installed; JS rendering skipped")
        except UnsafeURLError as exc:
            log_error(self.errors_log_path, "ERROR", url, f"Playwright navigation blocked: {exc}")
        except Exception as exc:  # browser crashes, timeouts...
            log_error(self.errors_log_path, "WARN", url, f"Playwright render failed ({exc}); using static HTML")
        return None

    def process_url(self, url: str) -> UrlResult:
        """Fetch, parse, save raw_html + images. Never raises for ordinary failures."""
        cfg = self.config
        errlog = self.errors_log_path

        try:
            check_url_safe(url, cfg.allow_private_hosts)
        except UnsafeURLError as exc:
            log_error(errlog, "ERROR", url, f"Blocked unsafe URL: {exc}")
            return UrlResult(url, "unsafe_url", str(exc))

        if not self.client.is_allowed_by_robots(url):
            problem = self.client.robots_problem(url)
            msg = (f"robots.txt could not be loaded ({problem[:150]}); skipping" if problem
                   else "Disallowed by robots.txt; skipping")
            log_error(errlog, "WARN", url, msg)
            return UrlResult(url, "skipped_robots", msg)

        try:
            resp = self.client.get_with_retries(url)
        except FetchError as exc:
            status = "unsafe_url" if exc.kind == "unsafe_url" else "fetch_failed"
            return UrlResult(url, status, str(exc))

        ctype = (resp.headers.get("Content-Type") or "").lower()
        if ctype and "html" not in ctype and "xml" not in ctype:
            msg = f"Not an HTML page (Content-Type {ctype.split(';')[0]})"
            log_error(errlog, "ERROR", url, msg)
            return UrlResult(url, "fetch_failed", msg)

        html, base_url = resp.text, resp.url or url
        parsed: dict | None = None
        parse_exc: Exception | None = None
        try:
            parsed = parse_product(html, base_url)
        except Exception as exc:  # noqa: BLE001 - parser bugs must not kill the batch
            parse_exc = exc

        needs_render = cfg.render == "always" or (
            cfg.render == "auto"
            and (parsed is None or not _has_product_data(parsed) or looks_like_js_shell(html))
        )
        rendered = False
        if needs_render:
            self.log(f"[INFO] Rendering with Playwright: {url}")
            out = self._render(url)
            if out is not None:
                r_html, r_url = out
                try:
                    r_parsed = parse_product(r_html, r_url)
                    if cfg.render == "always" or parsed is None or _spec_count(r_parsed) >= _spec_count(parsed):
                        html, base_url, parsed, parse_exc, rendered = r_html, r_url, r_parsed, None, True
                except Exception as exc:  # noqa: BLE001
                    if parsed is None:
                        html, parse_exc = r_html, exc

        if parsed is None:
            slug = unique_slug(slug_from_url(url), self.used_slugs)
            (self.target_dir / "raw_html" / f"{slug}.html").write_text(html, encoding="utf-8")
            msg = f"Parse failed (raw HTML saved as raw_html/{slug}.html): {parse_exc}"
            log_error(errlog, "ERROR", url, msg)
            return UrlResult(url, "parse_failed", msg, slug=slug)

        if cfg.require_product_data and not _has_product_data(parsed):
            return UrlResult(url, "not_product", "No product data (no specs, price or SKU); not saved")

        return self.save_parsed(url, parsed, html, base_url, rendered)

    def save_parsed(
        self, url: str, parsed: dict, raw: str, base_url: str, rendered: bool = False, raw_ext: str = ".html"
    ) -> UrlResult:
        """Store raw source + images for an already-parsed product and build its record."""
        cfg = self.config
        errlog = self.errors_log_path
        slug = unique_slug(parsed.get("slug") or slug_from_url(url), self.used_slugs)
        (self.target_dir / "raw_html" / f"{slug}{raw_ext}").write_text(raw, encoding="utf-8")

        specs = parsed.get("specs") or {}
        if not specs:
            log_error(errlog, "WARN", url, "No spec table/dl/grid detected; saving product with empty specs {}")

        source_images = list(parsed.get("image_urls") or [])[: cfg.max_images]
        saved_images: list[str] = []
        image_failures = 0
        if cfg.download_images and source_images:
            saved_images, image_failures = download_product_images(
                self.client, source_images, slug, base_url, self.target_dir, errlog
            )

        product = build_product_record(url, parsed, slug, saved_images, source_images, rendered)
        if base_url != url:
            product["final_url"] = base_url
        return UrlResult(
            url,
            "saved",
            slug=slug,
            name=product["name"],
            spec_count=_spec_count(parsed),
            images_saved=len(saved_images),
            image_failures=image_failures,
            rendered=rendered,
            product=product,
        )

    # -- batch ---------------------------------------------------------------

    def _notify(self, idx: int, total: int, result: UrlResult) -> None:
        if self.config.on_result:
            try:
                self.config.on_result(idx, total, result)
            except Exception:  # noqa: BLE001 - a UI callback must never break scraping
                pass

    def run(self, urls: list[str], processor: Callable[[str], UrlResult] | None = None) -> dict[str, Any]:
        """Scrape ``urls`` (with ``processor(url)``, default process_url); write run_summary.json.

        data.json/csv are saved at most every PERSIST_EVERY_SECONDS and always at the end,
        so huge catalogs don't rewrite a large file after every single product.
        """
        processor = processor or self.process_url
        started = utc_now_iso()
        results: list[UrlResult] = []
        interrupted = False
        last_persist = 0.0
        dirty = False
        self.log(f"[INFO] Output folder: {self.target_dir}")
        if self.scraped_urls:
            self.log(f"[INFO] Loaded {len(self.scraped_urls)} already-scraped URL(s) from data.json")

        try:
            for idx, url in enumerate(urls, start=1):
                if self.config.should_stop and self.config.should_stop():
                    interrupted = True
                    self.log(f"[STOPPED] Stop requested. {len(self.products)} product(s) preserved in {self.target_dir}.")
                    break
                existing_idx: int | None = None
                if url in self.scraped_urls:
                    if not self.config.refresh:
                        self.log(f"[SKIP] ({idx}/{len(urls)}) Already scraped: {url}")
                        results.append(UrlResult(url, "skipped_existing"))
                        self._notify(idx, len(urls), results[-1])
                        continue
                    existing_idx = next(i for i, p in enumerate(self.products) if p.get("url") == url)
                    # Free the old slug so the refreshed record keeps the same file names
                    self.used_slugs.discard(self.products[existing_idx].get("slug", ""))
                self.log(f"[FETCH] ({idx}/{len(urls)}) {url}{' (refresh)' if existing_idx is not None else ''}")
                try:
                    result = processor(url)
                except Exception as exc:  # noqa: BLE001 - keep the batch going
                    log_error(self.errors_log_path, "ERROR", url, f"Unhandled error: {exc!r}")
                    result = UrlResult(url, "error", repr(exc))
                results.append(result)
                self._notify(idx, len(urls), result)

                if existing_idx is not None and result.status != "saved":
                    # Refresh failed: keep the old record and its slug
                    self.used_slugs.add(self.products[existing_idx].get("slug", ""))

                if result.status == "saved" and result.product is not None:
                    if existing_idx is not None:
                        old = self.products[existing_idx]
                        result.product["first_scraped_at"] = old.get("first_scraped_at") or old.get("scraped_at")
                        self.products[existing_idx] = result.product
                    else:
                        self.products.append(result.product)
                    self.scraped_urls.add(url)
                    dirty = True
                    if time.monotonic() - last_persist >= PERSIST_EVERY_SECONDS:
                        persist_products(self.target_dir, self.products, woocommerce=self.config.woocommerce)
                        last_persist, dirty = time.monotonic(), False
                    self.log(
                        f"[SAVED] {result.name or result.slug} ({result.spec_count} spec(s), "
                        f"{result.images_saved} image(s){', JS-rendered' if result.rendered else ''})"
                    )
                elif result.status == "not_product":
                    self.log(f"[SKIP] Not a product page: {url}")
                else:
                    self.log(f"[FAILED] {url}: {result.status} - {result.message}")
        except KeyboardInterrupt:
            interrupted = True
            self.log(f"\n[INTERRUPTED] Ctrl+C received. {len(self.products)} product(s) preserved in {self.target_dir}.")
        finally:
            if dirty:
                persist_products(self.target_dir, self.products, woocommerce=self.config.woocommerce)

        counts = Counter(r.status for r in results)
        summary = {
            "started_at": started,
            "finished_at": utc_now_iso(),
            "output_dir": str(self.target_dir),
            "interrupted": interrupted,
            "urls_requested": len(urls),
            "counts": dict(counts),
            "failed": sum(n for s, n in counts.items() if s not in OK_STATUSES),
            "total_in_data_json": len(self.products),
            "results": [r.to_summary() for r in results],
        }
        write_json(self.target_dir / "run_summary.json", summary)
        return summary


def build_product_record(
    url: str,
    parsed: dict,
    slug: str,
    saved_images: list[str],
    source_images: list[str],
    rendered: bool,
) -> dict[str, Any]:
    return {
        "url": url,
        "scraped_at": utc_now_iso(),
        "name": parsed.get("name") or "",
        "brand": parsed.get("brand") or "",
        "slug": slug,
        "sku": parsed.get("sku"),
        "gtin": parsed.get("gtin"),
        "mpn": parsed.get("mpn"),
        "category": parsed.get("category"),
        "description": parsed.get("description"),
        "price": parsed.get("price"),
        "price_high": parsed.get("price_high"),
        "availability": parsed.get("availability"),
        "rating": parsed.get("rating"),
        "specs": parsed.get("specs") or {},
        # Site-specific fields (e.g. mobiledokan official/unofficial price, variants)
        "extra": parsed.get("extra") or {},
        "images": saved_images,
        "source_image_urls": source_images,
        "rendered_with_js": rendered,
    }


def run_scrape(urls: list[str], config: ScrapeConfig | None = None) -> dict[str, Any]:
    """Convenience API: scrape a list of URLs and return the run summary dict."""
    config = config or ScrapeConfig()
    if not urls:
        raise ValueError("No URLs given")
    return ScrapeSession(config, urls[0]).run(urls)


def reparse_folder(folder: Path, woocommerce: bool = False, log: Callable[[str], None] = print) -> int:
    """Re-run the parsers over saved raw_html/ (no network) and rewrite data files.

    Returns the number of products updated. Useful after improving a parser.
    """
    products = load_existing_products(folder / "data.json")
    updated = 0
    for product in products:
        slug = product.get("slug", "")
        raw_path = folder / "raw_html" / f"{slug}.html"
        if not slug or not raw_path.exists():
            log(f"[SKIP] No raw HTML for {product.get('url')}")
            continue
        base_url = product.get("final_url") or product.get("url", "")
        parsed = parse_product(raw_path.read_text(encoding="utf-8"), base_url)
        fresh = build_product_record(
            product.get("url", ""),
            parsed,
            slug,
            product.get("images", []),
            list(parsed.get("image_urls") or []) or product.get("source_image_urls", []),
            product.get("rendered_with_js", False),
        )
        fresh["scraped_at"] = product.get("scraped_at", fresh["scraped_at"])
        fresh["reparsed_at"] = utc_now_iso()
        if "final_url" in product:
            fresh["final_url"] = product["final_url"]
        product.clear()
        product.update(fresh)
        updated += 1
        log(f"[REPARSED] {product['name'] or slug} ({_spec_count(parsed)} spec(s))")
    persist_products(folder, products, woocommerce=woocommerce)
    return updated


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ[name])
    except (KeyError, ValueError):
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ[name])
    except (KeyError, ValueError):
        return default


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Scrape product specification pages into a structured local folder.",
        epilog="Exit codes: 0 success, 1 fatal error, 2 some URLs failed, 130 interrupted.",
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--url", action="append", help="Product page URL (repeatable)")
    source.add_argument("--urls-file", help="Text file with one product URL per line")
    source.add_argument("--crawl", metavar="LISTING_URL", help="Category/search page to discover product links from (follows pagination)")
    source.add_argument("--sitemap", metavar="SITEMAP_URL", help="XML sitemap (or sitemap index) to discover product URLs from")
    source.add_argument("--reparse", metavar="OUTPUT_DIR", help="Re-parse saved raw_html in an existing output folder (no network)")

    disc = parser.add_argument_group("discovery")
    disc.add_argument("--link-pattern", help="Regex product URLs must match (--crawl/--sitemap). Defaults to a built-in pattern for known sites")
    disc.add_argument("--max-pages", type=int, default=5, help="Max listing pages to follow with --crawl (default 5)")

    parser.add_argument("--max", type=int, default=None, help="Maximum number of product URLs to process")
    parser.add_argument("--out", default=os.environ.get("SCRAPER_OUT", "./output"), help="Output root directory (default ./output, env SCRAPER_OUT)")
    parser.add_argument("--woocommerce", action="store_true", help="Also write woocommerce.csv (WooCommerce product importer format)")
    parser.add_argument("--refresh", action="store_true", help="Re-scrape URLs already in data.json and update them in place (e.g. prices)")

    net = parser.add_argument_group("network")
    net.add_argument("--min-delay", type=float, default=_env_float("SCRAPER_MIN_DELAY", DEFAULT_MIN_DELAY), help=f"Min seconds between requests (default {DEFAULT_MIN_DELAY}, floor {MIN_ALLOWED_DELAY}, env SCRAPER_MIN_DELAY)")
    net.add_argument("--max-delay", type=float, default=_env_float("SCRAPER_MAX_DELAY", DEFAULT_MAX_DELAY), help=f"Max seconds between requests (default {DEFAULT_MAX_DELAY}, env SCRAPER_MAX_DELAY)")
    net.add_argument("--retries", type=int, default=_env_int("SCRAPER_MAX_RETRIES", DEFAULT_MAX_RETRIES), help="Retries for network errors / 403 / 429 / 5xx (env SCRAPER_MAX_RETRIES)")
    net.add_argument("--timeout", type=float, default=_env_float("SCRAPER_TIMEOUT", DEFAULT_TIMEOUT), help="Per-request timeout in seconds (env SCRAPER_TIMEOUT)")
    net.add_argument("--proxy", default=os.environ.get("SCRAPER_PROXY"), help="Proxy URL, e.g. http://user:pass@host:port (env SCRAPER_PROXY)")
    net.add_argument("--user-agent", default=os.environ.get("SCRAPER_USER_AGENT"), help="Use this single User-Agent instead of the rotating pool (env SCRAPER_USER_AGENT)")
    net.add_argument("--robots-unreachable", choices=("skip", "allow"), default="skip", help="When robots.txt returns 5xx/429 or can't be fetched: skip the site (default, RFC 9309) or allow")
    net.add_argument("--allow-private-hosts", action="store_true", help="Allow URLs resolving to private/loopback/link-local addresses (intranet/testing only)")

    render = parser.add_argument_group("rendering & images")
    render.add_argument("--render", choices=("auto", "always", "never"), default="auto", help="Playwright JS rendering: auto (when static HTML has no product data or looks like a JS shell), always, never")
    render.add_argument("--headed", action="store_true", help="Show the Playwright browser window (debugging)")
    render.add_argument("--no-images", action="store_true", help="Do not download images (source URLs are still recorded)")
    render.add_argument("--max-images", type=int, default=MAX_IMAGES_PER_PRODUCT, help=f"Max images per product (default {MAX_IMAGES_PER_PRODUCT})")
    render.add_argument("--max-image-mb", type=float, default=DEFAULT_MAX_IMAGE_MB, help=f"Max size per image in MB (default {DEFAULT_MAX_IMAGE_MB})")
    return parser.parse_args(argv)


def build_config(args: argparse.Namespace) -> ScrapeConfig:
    if args.min_delay < MIN_ALLOWED_DELAY:
        raise ValueError(f"--min-delay must be at least {MIN_ALLOWED_DELAY}s")
    if args.max_delay < args.min_delay:
        raise ValueError("--max-delay must be >= --min-delay")
    if args.retries < 0 or args.timeout <= 0 or args.max_images < 0 or args.max_image_mb <= 0:
        raise ValueError("--retries/--max-images must be >= 0; --timeout/--max-image-mb must be > 0")
    if args.max_pages < 1:
        raise ValueError("--max-pages must be >= 1")
    if args.link_pattern:
        re.compile(args.link_pattern)
    return ScrapeConfig(
        out_root=Path(args.out),
        min_delay=args.min_delay,
        max_delay=args.max_delay,
        max_retries=args.retries,
        timeout=args.timeout,
        proxy_url=args.proxy or None,
        user_agents=[args.user_agent] if args.user_agent else list(USER_AGENTS),
        render=args.render,
        headed=args.headed,
        download_images=not args.no_images,
        max_images=args.max_images,
        max_image_bytes=int(args.max_image_mb * 1024 * 1024),
        allow_private_hosts=args.allow_private_hosts,
        robots_unreachable=args.robots_unreachable,
        woocommerce=args.woocommerce,
        refresh=args.refresh,
    )


def _make_console_safe() -> None:
    """Never crash on product names the console encoding (e.g. Windows cp1252) can't print."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")  # type: ignore[attr-defined]
        except (AttributeError, ValueError):
            pass


def main(argv: list[str] | None = None) -> int:
    _make_console_safe()
    args = parse_args(argv)
    try:
        config = build_config(args)
    except (ValueError, re.error) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1

    if args.reparse:
        folder = Path(args.reparse)
        try:
            count = reparse_folder(folder, woocommerce=config.woocommerce)
        except (DataFileError, OSError) as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            return 1
        print(f"[DONE] Re-parsed {count} product(s) in {folder}")
        return 0

    seed = args.crawl or args.sitemap
    try:
        urls = [] if seed else load_urls(args.url, args.urls_file, args.max)
    except (OSError, ValueError) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1
    if not seed and not urls:
        print("[INFO] No URLs to process.")
        return 0

    try:
        session = ScrapeSession(config, seed or urls[0])
    except DataFileError as exc:
        print(
            f"[ERROR] {exc}\n        Refusing to continue so existing data is not overwritten. "
            "Fix the file, restore data.json.bak, or move it aside / use a different --out.",
            file=sys.stderr,
        )
        return 1

    if seed:
        pattern = args.link_pattern or get_link_pattern_for_url(seed)
        if args.crawl and not pattern:
            print("[ERROR] --crawl needs --link-pattern for this site (no built-in pattern).", file=sys.stderr)
            return 1
        try:
            if args.crawl:
                urls = session.discover_listing(args.crawl, pattern, args.max_pages)
            else:
                urls = session.discover_sitemap(args.sitemap, pattern, args.max)
        except KeyboardInterrupt:
            print("\n[INTERRUPTED] during discovery.")
            return 130
        if args.max is not None:
            urls = urls[: max(args.max, 0)]
        print(f"[DISCOVER] {len(urls)} product URL(s) to process")
        if not urls:
            print("[ERROR] No product URLs discovered.", file=sys.stderr)
            return 2

    summary = session.run(urls)
    counts = ", ".join(f"{k}: {v}" for k, v in sorted(summary["counts"].items())) or "none"
    print(
        f"[DONE] {counts} | total in data.json: {summary['total_in_data_json']} -> {summary['output_dir']}\n"
        f"       Run summary: {Path(summary['output_dir']) / 'run_summary.json'}"
    )
    if summary["interrupted"]:
        return 130
    if summary["failed"]:
        print(f"[WARN] {summary['failed']} URL(s) did not succeed; see run_summary.json / errors.log", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
