"""Product data service: scheduled scraping worker + SQLite + REST API."""

import sys
from pathlib import Path

# The scraper modules (scrape.py, parsers.py, ...) live in the project root.
_ROOT = str(Path(__file__).resolve().parents[1])
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
