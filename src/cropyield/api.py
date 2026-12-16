"""Read-only API over data/serving/site.json, and the built website.

Run: uvicorn cropyield.api:app --app-dir src
"""

from __future__ import annotations

import json
import os
import time
from collections import deque
from functools import lru_cache
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

ROOT = Path(__file__).resolve().parents[2]


HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "strict-origin-when-cross-origin",
}


class RateLimiter:
    """At most `limit` requests per visitor in a sliding minute; in memory, one process."""

    def __init__(self, limit: int, window: float = 60.0, max_clients: int = 10_000):
        self.limit, self.window, self.max_clients = limit, window, max_clients
        self.hits: dict[str, deque] = {}

    def allow(self, client: str, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        if len(self.hits) >= self.max_clients and client not in self.hits:
            self.hits.clear()  # crude, but memory stays bounded
        q = self.hits.setdefault(client, deque())
        while q and now - q[0] >= self.window:
            q.popleft()
        if len(q) >= self.limit:
            return False
        q.append(now)
        return True


def visitor(request: Request) -> str:
    """Behind the host's proxies the forwarded hop changes, so its own header comes first."""
    own = request.headers.get("cf-connecting-ip")
    if own:
        return own.strip()
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[-1].strip()
    return request.client.host if request.client else "unknown"


@lru_cache(maxsize=1)
def store(path: str) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def create_app(
    data: Path | None = None, web: Path = ROOT / "web" / "dist", limit: int = 120
) -> FastAPI:
    source = str(data or os.environ.get("CROPYIELD_STORE", ROOT / "data" / "serving" / "site.json"))
    app = FastAPI(title="Maize yield forecasts", version="0.1.0")

    limiter = RateLimiter(limit)

    @app.middleware("http")
    async def guard(request: Request, call_next):
        if request.url.path.startswith("/api/") and not limiter.allow(visitor(request)):
            return JSONResponse(
                {"detail": "Too many requests. Try again in a minute."},
                status_code=429,
                headers={"Retry-After": "60"},
            )
        response = await call_next(request)
        response.headers.update(HEADERS)
        return response

    @app.get("/api/health")
    def health() -> dict:
        return {"status": "ok", "year": store(source)["summary"]["year"]}

    @app.get("/api/forecasts")
    def forecasts() -> dict:
        """Every region's forecast with its map outline; details are per region."""
        d = store(source)
        brief = ["id", "country", "name", "path", "forecast", "low", "high", "mean5"]
        return {
            "summary": d["summary"],
            "size": d["size"],
            "regions": [{k: r[k] for k in brief} for r in d["regions"]],
        }

    @app.get("/api/regions/{region}")
    def one(region: str) -> dict:
        for r in store(source)["regions"]:
            if r["id"] == region.upper():
                return {k: v for k, v in r.items() if k != "path"}
        raise HTTPException(404, "No forecast for this region.")

    if web.is_dir():
        app.mount("/", StaticFiles(directory=web, html=True))
    return app


app = create_app()
