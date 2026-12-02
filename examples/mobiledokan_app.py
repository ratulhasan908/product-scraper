"""Example: using the scraper from your own app to collect mobiledokan.com phones.

Run from the project root:
    python examples/mobiledokan_app.py              # 5 phones, demo
    python examples/mobiledokan_app.py 50 refresh   # 50 phones, re-scrape known ones for fresh prices

In a web app, call `collect_phones()` from a background job (Celery/RQ/cron/thread),
never inside a request handler: with polite delays each phone takes ~10-30 s.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scrape import ScrapeConfig, ScrapeSession  # noqa: E402

SITEMAP = "https://www.mobiledokan.com/sitemap/mobile.xml"  # also: laptop.xml, tablet.xml, watch.xml, camera.xml
PHONE_PATTERN = r"^https://www\.mobiledokan\.com/mobile/[a-z0-9-]+$"


def collect_phones(limit: int = 5, refresh: bool = False, out_dir: str = "data/mobiledokan",
                   on_progress=print) -> dict:
    """Discover phone URLs from the sitemap, scrape `limit` of them, return the run summary."""
    config = ScrapeConfig(
        out_root=Path(out_dir),
        max_images=1,          # one main photo per phone; raise for full galleries
        woocommerce=True,
        refresh=refresh,
        log=on_progress,       # send progress lines to your UI / logger
    )
    session = ScrapeSession(config, SITEMAP)
    urls = session.discover_sitemap(SITEMAP, PHONE_PATTERN, limit)
    return session.run(urls[:limit])


def load_phones(summary: dict) -> list[dict]:
    """Read the saved records (what your app would insert into its database)."""
    return json.loads((Path(summary["output_dir"]) / "data.json").read_text(encoding="utf-8"))


if __name__ == "__main__":
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 5
    summary = collect_phones(limit=n, refresh="refresh" in sys.argv[2:])
    print("\nResult counts:", summary["counts"])
    for phone in load_phones(summary)[-n:]:
        extra = phone.get("extra", {})
        official = (extra.get("official_price") or {}).get("amount")
        unofficial = (extra.get("unofficial_price") or {}).get("amount")
        print(f"- {phone['name']}: official {official} BDT, unofficial {unofficial} BDT, "
              f"{len(extra.get('variants', []))} variant(s), status {extra.get('market_status')}")
    sys.exit(0 if summary["failed"] == 0 else 2)
