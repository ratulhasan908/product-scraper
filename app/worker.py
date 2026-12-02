"""Scrape worker: discover new products + refresh the stalest ones, then load them into SQLite.

Run once (e.g. from Windows Task Scheduler / cron):
    python -m app.worker --site mobiledokan --new 50 --refresh 50

Run forever, one batch every 6 hours:
    python -m app.worker --site mobiledokan --new 50 --refresh 50 --every-hours 6

Import an existing scraper output folder without scraping:
    python -m app.worker --site mobiledokan --import-folder data/scrapes/mobiledokan.com_20261202_195249
"""

from __future__ import annotations

import argparse
import sys
import threading
import time
from pathlib import Path
from typing import Callable

from app import db
from app.settings import DB_PATH, SCRAPES_DIR, SITES

_job_lock = threading.Lock()  # one scrape at a time per process


class JobAlreadyRunning(RuntimeError):
    pass


def run_job(
    site_key: str,
    new: int = 20,
    refresh: int = 20,
    job_id: int | None = None,
    db_path: Path = DB_PATH,
    scrapes_dir: Path = SCRAPES_DIR,
    log: Callable[[str], None] = print,
    config_overrides: dict | None = None,
) -> dict:
    """Run one batch: up to `new` unseen products + `refresh` least-recently-scraped ones.

    Returns the finished job as a dict. Raises JobAlreadyRunning if another job is active
    in this process.
    """
    from scrape import ScrapeConfig, ScrapeSession  # local import keeps API startup fast

    site = SITES[site_key]
    if not _job_lock.acquire(blocking=False):
        raise JobAlreadyRunning("A scrape job is already running")
    conn = db.connect(db_path)
    try:
        if job_id is None:
            job_id = db.create_job(conn, site_key, {"new": new, "refresh": refresh})
        db.update_job(conn, job_id, status="running", started_at=db.utc_now())
        counts: dict = {}
        try:
            config = ScrapeConfig(
                out_root=scrapes_dir,
                max_images=site.max_images,
                refresh=True,  # stale URLs are re-scraped; new ones aren't in data.json anyway
                log=log,
                **(config_overrides or {}),
            )
            session = ScrapeSession(config, site.sitemap)

            known = db.known_urls(conn, site_key)
            new_urls: list[str] = []
            if new > 0:
                discovered = session.discover_sitemap(site.sitemap, site.link_pattern, None)
                new_urls = [u for u in discovered if u not in known][:new]
            stale_urls = db.product_urls_by_staleness(conn, site_key, refresh) if refresh > 0 else []
            urls = list(dict.fromkeys(new_urls + stale_urls))
            log(f"[JOB {job_id}] {len(new_urls)} new + {len(stale_urls)} refresh = {len(urls)} URL(s)")

            counts.update(new_urls=len(new_urls), refresh_urls=len(stale_urls))
            interrupted = False
            if urls:
                summary = session.run(urls)  # saves progress after every product
                counts.update(summary["counts"])
                counts["failed"] = summary["failed"]
                interrupted = summary["interrupted"]
            # Import even after an interruption so already-scraped products are not lost
            stats = db.import_output_folder(conn, session.target_dir, site_key)
            counts["price_changes"] = stats["price_changes"]
            counts["products_in_db"] = len(db.known_urls(conn, site_key))

            status = "failed" if interrupted else "done"
            message = ("Interrupted; " if interrupted else "") + (
                f"{counts.get('saved', 0)} saved, {counts.get('failed', 0)} failed"
            )
        except Exception as exc:  # noqa: BLE001 - record any failure on the job
            status, message = "failed", f"{type(exc).__name__}: {exc}"
            log(f"[JOB {job_id}] FAILED: {message}")
        db.update_job(conn, job_id, status=status, finished_at=db.utc_now(), counts=counts, message=message)
        return db.job_to_dict(conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone())
    finally:
        conn.close()
        _job_lock.release()


def is_running() -> bool:
    return _job_lock.locked()


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")  # type: ignore[attr-defined]
        except (AttributeError, ValueError):
            pass

    p = argparse.ArgumentParser(description="Scrape products into the app database.")
    p.add_argument("--site", choices=sorted(SITES), default="mobiledokan")
    p.add_argument("--new", type=int, default=20, help="Max new (never-scraped) products per batch")
    p.add_argument("--refresh", type=int, default=20, help="Max existing products to re-scrape per batch (oldest first)")
    p.add_argument("--every-hours", type=float, default=0, help="Repeat forever with this interval (0 = run once)")
    p.add_argument("--import-folder", help="Only import an existing scraper output folder, no scraping")
    args = p.parse_args(argv)

    if args.import_folder:
        conn = db.connect(DB_PATH)
        stats = db.import_output_folder(conn, Path(args.import_folder), args.site)
        print(f"[IMPORT] {stats} -> {DB_PATH}")
        return 0

    conn = db.connect(DB_PATH)
    db.fail_orphaned_jobs(conn)  # a previous run that was killed mid-job
    conn.close()

    while True:
        job = run_job(args.site, new=args.new, refresh=args.refresh)
        print(f"[JOB {job['id']}] {job['status']}: {job['message']} {job['counts']}")
        if not args.every_hours:
            return 0 if job["status"] == "done" and not job["counts"].get("failed") else 2
        print(f"[WAIT] next batch in {args.every_hours} h (Ctrl+C to stop)")
        try:
            time.sleep(args.every_hours * 3600)
        except KeyboardInterrupt:
            return 130


if __name__ == "__main__":
    raise SystemExit(main())
