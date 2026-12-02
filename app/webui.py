"""Simple local web UI: paste a URL, press "Scrape now", download the products as JSON.

Start (opens your browser):
    python -m app.webui            or double-click start_ui.bat
Then use http://127.0.0.1:8000

Runs on your computer only (bound to 127.0.0.1). One scrape runs at a time.
Results go to data/scrapes/<site>_<date>/; scraping the same site again resumes
where it stopped (already-downloaded products are skipped).
"""

from __future__ import annotations

import re
import threading
import time
import zipfile
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field

from app.settings import SCRAPES_DIR

STATIC_DIR = Path(__file__).parent / "static"
SAFE_FOLDER = re.compile(r"^[A-Za-z0-9._-]+$")

# Product-looking links for category pages on sites without a built-in pattern
GENERIC_PRODUCT_LINK = r"/(products?|p|item|items|dp|shop|mobile|phone|laptop)/[^/?#]+/?$"

SPEEDS = {  # (min, max) seconds between requests; robots.txt Crawl-delay still applies
    "polite": (5.0, 10.0),
    "normal": (2.0, 4.0),
    "fast": (1.0, 2.0),
}


class ScrapeRequest(BaseModel):
    url: str = Field(..., min_length=8, max_length=2000)
    scope: str = "site"    # site | page | category
    speed: str = "normal"  # polite | normal | fast
    images: bool = False
    javascript: bool = False
    refresh: bool = False
    contains: str = Field("", max_length=200)


@dataclass
class UiJob:
    id: int
    url: str
    scope: str
    status: str = "starting"  # starting | discovering | scraping | done | stopped | failed
    found: int = 0
    processed: int = 0
    saved: int = 0
    already_had: int = 0
    not_product: int = 0
    failed: int = 0
    current_url: str = ""
    output_folder: str = ""
    error: str = ""
    started_at: float = field(default_factory=time.time)
    finished_at: Optional[float] = None
    _fetch_started: Optional[float] = None
    _fetched: int = 0
    log: deque = field(default_factory=lambda: deque(maxlen=300))
    stop_event: threading.Event = field(default_factory=threading.Event)

    def add_log(self, line: str) -> None:
        stamp = datetime.now().strftime("%H:%M:%S")
        for part in str(line).strip("\n").splitlines():
            if part.strip():
                self.log.append(f"{stamp} {part.strip()}")
        m = re.search(r"\[FETCH\] \(\d+/\d+\) (\S+)", line)
        if m:
            self.current_url = m.group(1)

    def on_result(self, idx: int, total: int, result: Any) -> None:
        if self.status == "discovering":
            self.status = "scraping"
        self.processed = idx
        self.found = total
        if result.status == "saved":
            self.saved += 1
        elif result.status == "skipped_existing":
            self.already_had += 1
            return  # instant, don't count toward speed
        elif result.status == "not_product":
            self.not_product += 1
        else:
            self.failed += 1
        if self._fetch_started is None:
            self._fetch_started = time.time()
        self._fetched += 1

    def eta_seconds(self) -> Optional[float]:
        if self.status != "scraping" or self._fetched < 2 or self._fetch_started is None:
            return None
        per_url = (time.time() - self._fetch_started) / self._fetched
        return per_url * max(self.found - self.processed, 0)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "url": self.url, "scope": self.scope, "status": self.status,
            "found": self.found, "processed": self.processed, "saved": self.saved,
            "already_had": self.already_had, "not_product": self.not_product, "failed": self.failed,
            "current_url": self.current_url, "output_folder": self.output_folder, "error": self.error,
            "elapsed_seconds": round((self.finished_at or time.time()) - self.started_at),
            "eta_seconds": None if self.eta_seconds() is None else round(self.eta_seconds()),
            "log": list(self.log)[-80:],
        }


def _run(job: UiJob, req: ScrapeRequest, scrapes_dir: Path) -> None:
    from parsers import get_link_pattern_for_url
    from scrape import RobotsUnavailable, ScrapeConfig, ScrapeSession, StopRequested

    low, high = SPEEDS[req.speed]
    try:
        config = ScrapeConfig(
            out_root=scrapes_dir,
            min_delay=low,
            max_delay=high,
            render="auto" if req.javascript else "never",
            download_images=req.images,
            max_images=10,
            refresh=req.refresh,
            woocommerce=False,
            require_product_data=req.scope != "page",
            log=job.add_log,
            should_stop=job.stop_event.is_set,
            on_result=job.on_result,
        )
        session = ScrapeSession(config, req.url)
        job.output_folder = session.target_dir.name
        pattern = get_link_pattern_for_url(req.url)

        job.status = "discovering"
        is_sitemap = urlparse(req.url).path.lower().endswith((".xml", ".xml.gz"))
        if not is_sitemap:
            # WooCommerce shops: read the store's product feed (exact data) instead of pages
            summary = session.scrape_woocommerce(req.url, req.scope, req.contains)
            if summary is not None:
                job.found = getattr(session, "woo_found", job.found)
                if not job.found:
                    job.status, job.error = "failed", "The shop's product feed returned no matching products."
                else:
                    job.status = "stopped" if summary["interrupted"] else "done"
                return
        if req.scope == "page":
            urls = [req.url]
        elif req.scope == "category":
            urls = session.discover_listing(req.url, pattern or GENERIC_PRODUCT_LINK, max_pages=100_000)
        elif urlparse(req.url).path.lower().endswith((".xml", ".xml.gz")):
            urls = session.discover_sitemap(req.url, pattern, None)
        else:
            urls = session.discover_site(req.url, pattern)

        if req.contains:
            urls = [u for u in urls if req.contains.lower() in u.lower()]
        job.found = len(urls)
        job.add_log(f"[DISCOVER] {len(urls)} product URL(s) found")
        if not urls:
            job.status = "failed"
            job.error = ("No product pages found. Try 'This category page' with a category URL, "
                         "'Only this page' with a product URL, or clear the 'URL contains' filter.")
            return

        job.status = "scraping"
        summary = session.run(urls)
        job.status = "stopped" if summary["interrupted"] else "done"
    except StopRequested:
        job.status = "stopped"
    except RobotsUnavailable as exc:
        job.status = "failed"
        job.error = str(exc)
        job.add_log(f"[ERROR] {exc}")
    except Exception as exc:  # noqa: BLE001 - show any error in the UI
        job.status = "failed"
        job.error = f"{type(exc).__name__}: {exc}"
        job.add_log(f"[ERROR] {job.error}")
    finally:
        job.finished_at = time.time()
        job.current_url = ""


def _folder_or_404(scrapes_dir: Path, folder: str) -> Path:
    path = scrapes_dir / folder
    if not SAFE_FOLDER.match(folder) or folder in (".", "..") or not (path / "data.json").is_file():
        raise HTTPException(404, "No results in that folder yet")
    return path


def create_webui(scrapes_dir: Path = SCRAPES_DIR) -> FastAPI:
    app = FastAPI(title="Product Scraper", docs_url=None, redoc_url=None, openapi_url=None)
    state: dict[str, Any] = {"job": None, "next_id": 1}
    lock = threading.Lock()

    @app.get("/", response_class=HTMLResponse)
    def index():
        return (STATIC_DIR / "index.html").read_text(encoding="utf-8")

    @app.post("/api/scrape")
    def start(req: ScrapeRequest):
        url = req.url.strip()
        if not re.match(r"^https?://[^/\s]+", url):
            raise HTTPException(422, "Please paste a full URL starting with http:// or https://")
        req.url = url
        if req.scope not in ("site", "page", "category"):
            raise HTTPException(422, "scope must be site, page or category")
        if req.speed not in SPEEDS:
            raise HTTPException(422, f"speed must be one of {list(SPEEDS)}")
        with lock:
            job = state["job"]
            if job is not None and job.finished_at is None:
                raise HTTPException(409, "A scrape is already running. Stop it first.")
            job = UiJob(id=state["next_id"], url=url, scope=req.scope)
            state["next_id"] += 1
            state["job"] = job
        threading.Thread(target=_run, args=(job, req, scrapes_dir), daemon=True, name=f"ui-scrape-{job.id}").start()
        return job.to_dict()

    @app.get("/api/status")
    def status():
        job = state["job"]
        return job.to_dict() if job else None

    @app.post("/api/stop")
    def stop():
        job = state["job"]
        if job is None or job.finished_at is not None:
            raise HTTPException(409, "Nothing is running")
        job.stop_event.set()
        job.add_log("[STOP] Stopping after the current page... (everything downloaded so far is kept)")
        return {"ok": True}

    @app.get("/api/results")
    def results():
        """Previous result folders, newest first."""
        out = []
        if scrapes_dir.is_dir():
            for folder in sorted(scrapes_dir.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
                data = folder / "data.json"
                if not data.is_file():
                    continue
                text = data.read_text(encoding="utf-8", errors="replace")
                out.append({
                    "folder": folder.name,
                    "products": text.count('"scraped_at"'),  # fast count without parsing huge files
                    "size_mb": round(data.stat().st_size / 1_048_576, 2),
                    "updated": datetime.fromtimestamp(data.stat().st_mtime, timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
                    "has_images": any((folder / "images").glob("*")) if (folder / "images").is_dir() else False,
                })
        return out

    @app.get("/download/{folder}/{kind}")
    def download(folder: str, kind: str):
        from storage import load_existing_products, write_woocommerce_csv

        path = _folder_or_404(scrapes_dir, folder)
        if kind == "json":
            return FileResponse(path / "data.json", media_type="application/json",
                                filename=f"{folder}-products.json")
        if kind == "csv":
            return FileResponse(path / "data.csv", media_type="text/csv", filename=f"{folder}-products.csv")
        if kind == "woocommerce":
            out = write_woocommerce_csv(path, load_existing_products(path / "data.json"))
            return FileResponse(out, media_type="text/csv", filename=f"{folder}-woocommerce.csv")
        if kind == "images":
            images = sorted((path / "images").glob("*"))
            if not images:
                raise HTTPException(404, "This scrape has no downloaded images (turn on 'Download images')")
            zip_path = path / "images.zip"
            with zipfile.ZipFile(zip_path.with_suffix(".zip.tmp"), "w", zipfile.ZIP_STORED) as zf:
                for img in images:
                    zf.write(img, f"images/{img.name}")
            zip_path.with_suffix(".zip.tmp").replace(zip_path)
            return FileResponse(zip_path, media_type="application/zip", filename=f"{folder}-images.zip")
        raise HTTPException(404, "Unknown download type")

    return app


app = create_webui()


def main() -> None:
    import webbrowser

    import uvicorn

    host, port = "127.0.0.1", 8000
    url = f"http://{host}:{port}"
    print(f"\n  Product Scraper is running: {url}\n  (keep this window open; press Ctrl+C to quit)\n")
    threading.Timer(1.5, lambda: webbrowser.open(url)).start()
    uvicorn.run(app, host=host, port=port, log_level="warning")


if __name__ == "__main__":
    main()
