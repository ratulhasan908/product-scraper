# URL → Local Product Data Folder Scraper

A Python CLI (and importable library) that turns product pages into a structured local folder: `data.json`, a flattened `data.csv`, an optional WooCommerce import CSV, downloaded `images/`, `raw_html/` snapshots, a per-run `run_summary.json`, and `errors.log`.

Features:

- **Input options:** single URLs, URL files, category/listing pages (follows pagination), or XML sitemaps.
- **Parsing:** generic spec detection (tables, `<dl>`, two-column grids), a GSMArena override, and schema.org JSON-LD / meta-tag extraction for price, currency, SKU, GTIN, stock status, rating, description and category.
- **Politeness:** follows robots.txt (RFC 9309, honours `Crawl-delay`), waits a random delay between requests, retries with backoff, and rotates the User-Agent.
- **Safety:** blocks requests to private hosts (SSRF), validates image files, never overwrites a damaged `data.json`, keeps a `data.json.bak`, and writes all files atomically.
- **Reliability:** reports a result for every URL, uses meaningful exit codes, resumes incrementally, and can re-parse saved HTML offline.

## Easiest way: the web page

1. Double-click **`start_ui.bat`**, or run `python -m app.webui`. Your browser opens http://127.0.0.1:8000.
2. Paste a website link, choose **Whole website**, **This category page** or **Only this page**, and press **Scrape now**.
3. Watch the progress. **Download JSON** works at any time, even before the scrape finishes. CSV, WooCommerce CSV and an images ZIP are also available.

How it works:

- **Whole website** finds every product through the site's sitemaps (via robots.txt), skips non-product sitemaps such as news and reviews, and leaves out pages without product data. There is no limit.
- **WooCommerce shops** are detected automatically. The scraper reads the shop's public product feed (`/wp-json/wc/store/v1/products`, 100 products per request) instead of the pages. You get exact prices (regular and sale), categories, tags, stock, full-size images, and descriptions with their formatting, with no non-product pages. If a shop has the feed switched off, the scraper falls back to reading the product pages.
- **Resuming:** press **Stop** whenever you like. Pressing **Scrape now** on the same site later continues where it stopped; tick "Re-download products I already have" to refresh prices instead.
- **Where results go:** `data/scrapes/<site>_<date>/`. The page only runs on your own computer (127.0.0.1).
- **Time:** about 2–4 seconds per product at Normal speed. All of mobiledokan.com (about 6,850 products) takes roughly 5 hours. Keep the window open, and stop and resume whenever you want.

## Installation

```bash
python -m venv .venv
# Windows (PowerShell)
.\.venv\Scripts\Activate.ps1
# macOS / Linux
source .venv/bin/activate

pip install -r requirements.txt
playwright install chromium      # only needed for JavaScript-rendered sites
```

## Usage

```bash
# One or more product pages
python scrape.py --url "https://www.gsmarena.com/google_pixel_10_5g-13979.php"
python scrape.py --url URL1 --url URL2

# A file of URLs (one per line, '#' comments allowed)
python scrape.py --urls-file example_urls.txt --max 3 --out ./output

# Discover products from a category/listing page, following "next page" links
python scrape.py --crawl "https://www.gsmarena.com/google-phones-107.php" --max-pages 3 --max 20

# Discover products from a sitemap (sitemap indexes and .xml.gz supported)
python scrape.py --sitemap "https://shop.example.com/sitemap.xml" --link-pattern "/products/" --max 50

# Also produce a WooCommerce import file
python scrape.py --urls-file example_urls.txt --woocommerce

# Re-parse saved raw_html after improving a parser (no network)
python scrape.py --reparse ./output/gsmarena.com_20261202_172712 --woocommerce
```

`--crawl` and `--sitemap` keep product links that match `--link-pattern` (a regex). Sites listed in `SITE_LINK_PATTERNS` in `parsers.py` have a built-in pattern; GSMArena already does.

Re-running against the same `--out` directory resumes in **incremental mode**: URLs already in `data.json` are skipped.

### Exit codes

| Code | Meaning |
|------|---------|
| `0` | Every URL was scraped or was already present |
| `1` | Fatal setup error: bad arguments, missing URL file, or a damaged `data.json` |
| `2` | Run finished, but at least one URL failed, was blocked by robots.txt or the safety guard, or discovery found nothing |
| `130` | Interrupted with Ctrl+C. Everything saved so far is kept |

`run_summary.json` records each URL with a `status`: `saved`, `skipped_existing`, `skipped_robots`, `unsafe_url`, `fetch_failed`, `parse_failed` or `error`. It also records a message, spec count, images saved and failed, and whether the page was JavaScript-rendered.

## Configuration

Every setting is a CLI flag, and the main ones can also be set with environment variables:

| Flag | Env var | Default | Notes |
|------|---------|---------|-------|
| `--min-delay` / `--max-delay` | `SCRAPER_MIN_DELAY` / `SCRAPER_MAX_DELAY` | 5 / 10 s | Random delay between requests. Minimum 1 s. Raised automatically to the site's robots.txt `Crawl-delay` |
| `--retries` | `SCRAPER_MAX_RETRIES` | 3 | Retries for network errors, 403, 429 and 5xx (backoff, honours `Retry-After`) |
| `--timeout` | `SCRAPER_TIMEOUT` | 20 s | Per-request timeout |
| `--proxy` | `SCRAPER_PROXY` | none | e.g. `http://user:pass@host:port` |
| `--user-agent` | `SCRAPER_USER_AGENT` | rotating pool | Use one fixed UA (e.g. an identifiable bot name) |
| `--out` | `SCRAPER_OUT` | `./output` | Output root |
| `--render auto\|always\|never` | | `auto` | Playwright rendering. `auto` renders when the static HTML has no product data or looks like an empty JS app shell |
| `--headed` | | off | Show the browser window (debugging) |
| `--no-images`, `--max-images`, `--max-image-mb` | | on, 10, 15 MB | Image download controls |
| `--robots-unreachable skip\|allow` | | `skip` | What to do when robots.txt returns 5xx or 429, or can't be fetched |
| `--allow-private-hosts` | | off | Allow localhost/LAN/intranet targets (testing only) |

## Use from Python (e.g. inside an app)

```python
from pathlib import Path
from scrape import ScrapeConfig, ScrapeSession, run_scrape

summary = run_scrape(
    ["https://www.gsmarena.com/google_pixel_10_5g-13979.php"],
    ScrapeConfig(out_root=Path("data"), woocommerce=True, log=my_logger),
)
print(summary["counts"], summary["output_dir"])

# Discovery + scrape with one session
session = ScrapeSession(ScrapeConfig(out_root=Path("data")), "https://www.gsmarena.com/google-phones-107.php")
urls = session.discover_listing("https://www.gsmarena.com/google-phones-107.php", r"[a-z0-9_]+-\d+\.php$", max_pages=2)
summary = session.run(urls[:10])
```

`ScrapeConfig.log` takes any `callable(str)`, so you can stream progress to a web UI or job queue. `parse_product(html, url)` from `parsers.py` can also be used on its own.

## Site: mobiledokan.com

There is a built-in parser for this site, plus a link pattern for `/mobile/`, `/laptop/`, `/tablet/`, `/camera/` and `/watch/` pages. It adds an `extra` object to each record with the official and unofficial BDT prices, market status, release date, and storage/RAM variants (each variant is its own URL and record).

```bash
python scrape.py --sitemap "https://www.mobiledokan.com/sitemap/mobile.xml" --max 20 --max-images 1 --woocommerce
python scrape.py --crawl "https://www.mobiledokan.com/mobile-brand/xiaomi" --max-pages 2 --max 20
python scrape.py --sitemap "https://www.mobiledokan.com/sitemap/mobile.xml" --max 20 --refresh   # update prices
python examples/mobiledokan_app.py 5            # example of calling it from app code
```

Use the category sitemap (`mobile.xml`, `laptop.xml`, …) rather than `/sitemap.xml`, which also lists news, reviews and other non-product pages.

## App data service (worker + database + REST API)

Use this when your app consumes the data. Your app never scrapes; it only reads fast JSON from the API.

```text
 mobiledokan.com ──► worker (scheduled, polite) ──► SQLite data/products.db ──► REST API ──► your app
                     new phones + stalest refresh     products, price_history, jobs     JSON + images
```

**Setup (once):**

```bash
python -m venv .venv
source .venv/Scripts/activate        # Git Bash.  PowerShell: .\.venv\Scripts\Activate.ps1
pip install -r requirements.txt -r requirements-app.txt -r requirements-dev.txt
```

**1. Fill the database.** Each run scrapes up to `--new` never-seen phones and re-scrapes the `--refresh` oldest ones:

```bash
python -m app.worker --site mobiledokan --new 50 --refresh 50                   # one batch
python -m app.worker --site mobiledokan --new 50 --refresh 50 --every-hours 6   # keep running
```

On Windows you can schedule the one-batch command with Task Scheduler instead of `--every-hours`. A batch of 100 phones takes about 25 minutes at the default delays.

**2. Start the API:**

```bash
APP_API_KEY=change-me uvicorn app.api:app --host 127.0.0.1 --port 8000
```

Open http://127.0.0.1:8000/docs to try every endpoint in the browser.

| Endpoint | Purpose |
|---|---|
| `GET /api/products?q=redmi&brand=Xiaomi&min_price=10000&max_price=30000&status=Available&sort=price&page=1&page_size=24` | Search, filter, sort and paginate. Sorts: `newest`, `updated`, `price`, `-price`, `name`, `rating` |
| `GET /api/products/{id or slug}` | Full product: specs, variants, official/unofficial price, description |
| `GET /api/products/{id or slug}/price-history` | Price changes over time (a row is added only when a price changes) |
| `GET /api/brands` | Brands with product counts |
| `POST /api/jobs` `{"site":"mobiledokan","new":20,"refresh":20}` | Start a scrape in the background. Needs the `X-API-Key` header when `APP_API_KEY` is set. Returns 409 if a job is already running |
| `GET /api/jobs`, `GET /api/jobs/{id}` | Job status, counts and recent log lines |
| `GET /media/{folder}/images/{file}` | Product images (only images; raw HTML and data files are never served) |
| `GET /api/health` | Product count and whether a job is running |

Calling it from a frontend:

```js
const res = await fetch("http://127.0.0.1:8000/api/products?brand=Samsung&sort=price");
const { total, items } = await res.json();   // items[i].name, .price, .official_price, .image ...
```

**Settings (environment variables):**

| Variable | Default | Purpose |
|---|---|---|
| `APP_DATA_DIR` | `./data` | Holds `products.db` and `scrapes/` |
| `APP_DB_PATH` | `$APP_DATA_DIR/products.db` | Database file |
| `APP_API_KEY` | empty | When set, required to start jobs. Reads are always public |
| `APP_CORS_ORIGINS` | `*` | Comma-separated frontend origins allowed to call the API from a browser |

To add another source (for example laptops), add a `Site` to `SITES` in `app/settings.py` and run the worker with `--site <key>`.

If you already have scraper output, load it with `python -m app.worker --import-folder <output folder>`.

For production, put the API behind a reverse proxy (nginx or Caddy) with HTTPS, set `APP_API_KEY`, restrict `APP_CORS_ORIGINS` to your app's domain, and run the worker as a scheduled task or service. SQLite handles one writer (the worker) and many readers (the API) well. Move to Postgres only if you need several servers.

## Product record (`data.json`)

```json
{
  "url": "...", "scraped_at": "2026-12-02T11:48:52Z",
  "name": "Google Pixel 10", "brand": "Google", "slug": "google-pixel-10",
  "sku": null, "gtin": null, "mpn": null, "category": null, "description": null,
  "price": {"amount": 426.59, "currency": "USD", "raw": "$ 426.59 / € 484.00 / ..."},
  "price_high": null, "availability": "in_stock", "rating": {"value": 4.6, "count": 87},
  "specs": {"Network": {"Technology": "GSM / HSPA / LTE / 5G"}},
  "images": ["images/google-pixel-10-1.jpg"],
  "source_image_urls": ["https://fdn2.gsmarena.com/vv/bigpic/google-pixel-10-.jpg"],
  "rendered_with_js": false
}
```

Prices are normalized from JSON-LD offers, `product:price` meta, microdata, or a "Price" spec row. Different number formats (`1,299.99`, `1.299,99`, `79,999`) and common currency symbols and codes (USD, EUR, GBP, INR, BDT and others) are handled.

## WooCommerce export

`--woocommerce` writes `woocommerce.csv` for **WP Admin → Products → Import**:

- Products are imported as **drafts** (`Published = -1`) so you can review them first.
- `SKU` falls back to the slug when the page has no SKU. `Regular price` comes from the normalized price. `In stock?` comes from `availability`.
- `Images` uses the original image URLs, which WooCommerce downloads itself.
- The brand and every spec become product attributes, named `Category - Label`. Commas in values are escaped as `\,`, which is the format WooCommerce expects.

## Adding a site-specific parser

```python
def parse_example(soup: BeautifulSoup, url: str) -> dict:
    name = extract_name(soup)
    specs = {"General": {"Model": name}}
    return {"name": name, "brand": extract_brand(soup, name, url), "slug": make_slug(name),
            "specs": specs, "image_urls": extract_images(soup, url)}

SITE_PARSERS["example.com"] = parse_example
SITE_LINK_PATTERNS["example.com"] = r"^https://example\.com/products/[^/]+$"   # for --crawl/--sitemap
```

JSON-LD and meta-tag data (price, SKU, etc.) is merged into every parser's output automatically.

## Output folder

```text
output/
└── gsmarena.com_20261202_172500/
    ├── data.json            # List of product records
    ├── data.json.bak        # Previous version, refreshed on every save
    ├── data.csv             # One row per product (specs.<Category>.<Field> columns)
    ├── woocommerce.csv      # With --woocommerce
    ├── run_summary.json     # Per-URL results of the latest run
    ├── images/              # {slug}-{n}.{jpg|png|webp|gif|avif}, extension from the file's real type
    ├── raw_html/            # {slug}.html snapshots (re-parse with --reparse)
    └── errors.log           # Timestamped warnings, retries and failures
```

## Safety behaviour

- **Damaged `data.json`:** the run stops with exit code 1 and leaves the file untouched. Fix it, restore `data.json.bak`, or use another `--out`.
- **robots.txt (RFC 9309):** a 4xx response means no restrictions. A 5xx or 429 response, or no response at all, means the site is skipped (override with `--robots-unreachable allow`). Rules are matched against the User-Agent actually sent, falling back to the `*` group.
- **SSRF guard:** every request is checked, including each redirect hop, image downloads, sitemaps and Playwright sub-requests. URLs are blocked unless they are `http`/`https` and resolve only to public IP addresses.
- **Images:** downloads are streamed with a size limit. Anything that isn't really a JPEG, PNG, GIF, WebP or AVIF file is rejected, even with a 200 status.

## Tests

```bash
pip install -r requirements-dev.txt
python -m pytest -q
```

The tests run fully offline against a local HTTP server. CI (`.github/workflows/ci.yml`) runs them on Ubuntu and Windows with Python 3.10–3.12.

## Known limitations

- **Aggressive anti-bot protection:** sites behind strict WAF or Cloudflare challenges or CAPTCHAs may still return 403/429 after retries. They are recorded as `fetch_failed`.
- **Terms of service:** robots.txt is respected, but always check that scraping a site is allowed by its terms.
- **Variants:** product variants (sizes, colours) are not split into separate records. `price_high` records the top of a price range when the site provides one.
- **Unusual layouts:** custom grids without label/value pairs and without JSON-LD may produce empty `specs`. The raw HTML is kept, so you can add a site parser and use `--reparse`.
- **DNS rebinding:** the SSRF guard checks DNS just before each request. A server that deliberately changes its DNS answers between the check and the connection is out of scope. Run the scraper in a network-isolated container if it will process untrusted URLs as a public service.
