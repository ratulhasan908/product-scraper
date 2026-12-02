"""REST API over the product database. Your app (any language) talks to this.

Start:
    uvicorn app.api:app --host 127.0.0.1 --port 8000
Docs (interactive):  http://127.0.0.1:8000/docs

Endpoints:
    GET  /api/health
    GET  /api/products?q=&brand=&min_price=&max_price=&status=&sort=&page=&page_size=
    GET  /api/products/{id-or-slug}                 full record incl. specs and variants
    GET  /api/products/{id-or-slug}/price-history
    GET  /api/brands
    POST /api/jobs   {"site": "mobiledokan", "new": 20, "refresh": 20}   start a scrape (X-API-Key if APP_API_KEY set)
    GET  /api/jobs, /api/jobs/{id}                  job status, counts and recent log lines
    GET  /media/{folder}/images/{file}              downloaded product images
"""

from __future__ import annotations

import hmac
import json
import re
import threading
from collections import deque
from pathlib import Path
from typing import Any, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from app import db, worker
from app.settings import API_KEY, CORS_ORIGINS, DB_PATH, SCRAPES_DIR, SITES

SORTS = {
    "newest": "first_seen_at DESC, id DESC",
    "updated": "last_scraped_at DESC",
    "price": "price IS NULL, price ASC",
    "-price": "price IS NULL, price DESC",
    "name": "name COLLATE NOCASE ASC",
    "rating": "rating IS NULL, rating DESC",
}
SAFE_NAME = re.compile(r"^[A-Za-z0-9._-]+$")
IMAGE_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".gif": "image/gif",
               ".webp": "image/webp", ".avif": "image/avif"}


class JobRequest(BaseModel):
    site: str = "mobiledokan"
    new: int = Field(20, ge=0, le=1000, description="Max never-seen products to scrape")
    refresh: int = Field(20, ge=0, le=1000, description="Max existing products to re-scrape (oldest first)")


def create_app(db_path: Path = DB_PATH, scrapes_dir: Path = SCRAPES_DIR, api_key: str = API_KEY,
               job_runner=None) -> FastAPI:
    """App factory (tests pass a temp DB and a fake job runner)."""
    app = FastAPI(title="Product Data API", version="1.0")
    app.add_middleware(CORSMiddleware, allow_origins=CORS_ORIGINS, allow_methods=["GET", "POST"],
                       allow_headers=["*"])
    conn = db.connect(db_path)
    db.fail_orphaned_jobs(conn)
    conn_lock = threading.Lock()  # sqlite3 connection shared by request threads
    job_logs: dict[int, deque] = {}
    runner = job_runner or worker.run_job

    def query(sql: str, params: tuple | list = ()) -> list[Any]:
        with conn_lock:
            return conn.execute(sql, params).fetchall()

    def media_url(request: Request, image_path: str | None) -> str | None:
        return str(request.url_for("media", path=image_path)) if image_path else None

    def summary(row, request: Request) -> dict[str, Any]:
        return {
            "id": row["id"], "slug": row["slug"], "site": row["site"], "name": row["name"],
            "brand": row["brand"], "price": row["price"], "currency": row["currency"],
            "official_price": row["official_price"], "unofficial_price": row["unofficial_price"],
            "availability": row["availability"], "market_status": row["market_status"],
            "release_date": row["release_date"], "rating": row["rating"], "rating_count": row["rating_count"],
            "image": media_url(request, row["image_path"]) or row["image_url"],
            "source_url": row["url"], "last_scraped_at": row["last_scraped_at"],
        }

    def get_product_row(key: str):
        rows = query("SELECT * FROM products WHERE id = ?", (int(key),)) if key.isdigit() else \
            query("SELECT * FROM products WHERE slug = ? ORDER BY id LIMIT 1", (key,))
        if not rows:
            raise HTTPException(404, "Product not found")
        return rows[0]

    def require_key(x_api_key: Optional[str] = Header(default=None)) -> None:
        if api_key and not (x_api_key and hmac.compare_digest(x_api_key, api_key)):
            raise HTTPException(401, "Missing or invalid X-API-Key")

    # -- read endpoints -----------------------------------------------------

    @app.get("/api/health")
    def health():
        (count,) = query("SELECT COUNT(*) FROM products")[0]
        return {"ok": True, "products": count, "job_running": worker.is_running()}

    @app.get("/api/products")
    def list_products(
        request: Request,
        q: Optional[str] = Query(None, max_length=100, description="Search in name"),
        brand: Optional[str] = None,
        site: Optional[str] = None,
        min_price: Optional[float] = Query(None, ge=0),
        max_price: Optional[float] = Query(None, ge=0),
        status: Optional[str] = Query(None, description="market_status, e.g. Available, Upcoming"),
        sort: str = Query("newest", description=f"One of: {', '.join(SORTS)}"),
        page: int = Query(1, ge=1),
        page_size: int = Query(24, ge=1, le=100),
    ):
        if sort not in SORTS:
            raise HTTPException(422, f"sort must be one of {list(SORTS)}")
        where, params = [], []
        if q:
            escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            where.append("name LIKE ? ESCAPE '\\'")
            params.append(f"%{escaped}%")
        for column, value in (("brand", brand), ("site", site), ("market_status", status)):
            if value:
                where.append(f"{column} = ? COLLATE NOCASE")
                params.append(value)
        if min_price is not None:
            where.append("price >= ?"); params.append(min_price)
        if max_price is not None:
            where.append("price <= ?"); params.append(max_price)
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        (total,) = query(f"SELECT COUNT(*) FROM products {clause}", params)[0]
        rows = query(
            f"SELECT * FROM products {clause} ORDER BY {SORTS[sort]} LIMIT ? OFFSET ?",
            [*params, page_size, (page - 1) * page_size],
        )
        return {"total": total, "page": page, "page_size": page_size,
                "items": [summary(r, request) for r in rows]}

    @app.get("/api/products/{key}")
    def product_detail(key: str, request: Request):
        row = get_product_row(key)
        data = summary(row, request)
        extra = json.loads(row["extra_json"] or "{}")
        data.update(
            description=row["description"], category=row["category"], first_seen_at=row["first_seen_at"],
            specs=json.loads(row["specs_json"] or "{}"),
            variants=extra.get("variants", []),
            extra=extra,
        )
        return data

    @app.get("/api/products/{key}/price-history")
    def price_history(key: str):
        row = get_product_row(key)
        rows = query(
            "SELECT recorded_at, price, official_price, unofficial_price FROM price_history "
            "WHERE product_id = ? ORDER BY recorded_at", (row["id"],),
        )
        return {"product_id": row["id"], "currency": row["currency"], "history": [dict(r) for r in rows]}

    @app.get("/api/brands")
    def brands():
        rows = query("SELECT brand, COUNT(*) AS products FROM products WHERE brand != '' "
                     "GROUP BY brand ORDER BY products DESC, brand")
        return [dict(r) for r in rows]

    @app.get("/media/{path:path}", name="media")
    def media(path: str):
        parts = path.split("/")
        # Only <folder>/images/<file>; never raw_html, data.json, or anything outside scrapes_dir
        if len(parts) != 3 or parts[1] != "images" or not all(SAFE_NAME.match(p) and p not in (".", "..") for p in parts):
            raise HTTPException(404, "Not found")
        file_path = scrapes_dir / parts[0] / "images" / parts[2]
        if not file_path.is_file():
            raise HTTPException(404, "Not found")
        # Explicit types: Windows' registry often lacks .webp/.avif, which would yield octet-stream
        media_type = IMAGE_TYPES.get(file_path.suffix.lower(), "application/octet-stream")
        return FileResponse(file_path, media_type=media_type, headers={"Cache-Control": "public, max-age=86400"})

    # -- jobs -----------------------------------------------------------------

    @app.post("/api/jobs", status_code=202, dependencies=[Depends(require_key)])
    def start_job(req: JobRequest):
        if req.site not in SITES:
            raise HTTPException(422, f"Unknown site; available: {sorted(SITES)}")
        with conn_lock:
            if worker.is_running() or db.running_job(conn) is not None:
                raise HTTPException(409, "A scrape job is already running")
            job_id = db.create_job(conn, req.site, req.model_dump() if hasattr(req, "model_dump") else req.dict())
        lines: deque = deque(maxlen=200)
        job_logs[job_id] = lines

        def target():
            try:
                runner(req.site, new=req.new, refresh=req.refresh, job_id=job_id,
                       db_path=db_path, scrapes_dir=scrapes_dir, log=lines.append)
            except Exception as exc:  # noqa: BLE001
                with conn_lock:
                    db.update_job(conn, job_id, status="failed", finished_at=db.utc_now(), message=repr(exc))

        threading.Thread(target=target, name=f"scrape-job-{job_id}", daemon=True).start()
        return {"job_id": job_id, "status": "queued", "status_url": f"/api/jobs/{job_id}"}

    @app.get("/api/jobs")
    def list_jobs(limit: int = Query(20, ge=1, le=100)):
        return [db.job_to_dict(r) for r in query("SELECT * FROM jobs ORDER BY id DESC LIMIT ?", (limit,))]

    @app.get("/api/jobs/{job_id}")
    def job_detail(job_id: int):
        rows = query("SELECT * FROM jobs WHERE id = ?", (job_id,))
        if not rows:
            raise HTTPException(404, "Job not found")
        data = db.job_to_dict(rows[0])
        data["log"] = list(job_logs.get(job_id, []))[-50:]
        return data

    return app


app = create_app()
