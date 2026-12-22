"""FastAPI application exposing the Piped-compatible resolver endpoints."""

from __future__ import annotations

import asyncio
import json
import re
import time

from cachetools import TTLCache
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response

from . import __version__
from .config import Config
from .extractor import (
    ExtractionError,
    extract_search,
    extract_streams,
    is_valid_video_id,
    extract_playlist,
)
from .relay import RelayError, fetch_and_rewrite

config = Config.from_env()

app = FastAPI(title="piped-resolver", version=__version__)
app.add_middleware(
    CORSMiddleware,
    allow_origins=list(config.allowed_origins),
    # HEAD: hls.js/native players probe segments with HEAD before GET.
    allow_methods=["GET", "HEAD"],
    allow_headers=["*"],
)


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
    """Emit Piped-compatible ``error`` and ``message`` fields on errors."""
    msg = str(exc.detail)
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": msg, "message": msg, "detail": exc.detail},
    )

# Per-process result cache. Keyed by video id; entries expire before the
# googlevideo URLs they contain do (see Config.cache_ttl).
_streams_cache: TTLCache[str, dict] = TTLCache(
    maxsize=config.cache_maxsize, ttl=config.cache_ttl
)
_playlists_cache: TTLCache[tuple[str, int], dict] = TTLCache(
    maxsize=config.cache_maxsize, ttl=config.cache_ttl
)
_PLAYLIST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{2,128}$")


async def require_api_key(x_api_key: str | None = Header(default=None)) -> None:
    """Gate every non-health endpoint when API_KEY is configured."""
    if config.api_key and x_api_key != config.api_key:
        raise HTTPException(status_code=401, detail="invalid or missing API key")


@app.get("/healthcheck")
async def healthcheck() -> dict[str, object]:
    return {"ok": True, "version": __version__, "ts": int(time.time())}


@app.get("/streams/{video_id}", dependencies=[Depends(require_api_key)])
async def streams(video_id: str) -> dict:
    if not is_valid_video_id(video_id):
        raise HTTPException(status_code=422, detail="invalid YouTube video id")

    cached = _streams_cache.get(video_id)
    if cached is not None:
        return cached

    try:
        data = await asyncio.to_thread(extract_streams, config, video_id)
    except ExtractionError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 — surface extractor faults as 502
        raise HTTPException(status_code=502, detail=f"extraction failed: {exc}") from exc

    # Don't cache an incomplete result (some adaptive streams failed range
    # probing); let the next request retry so playback isn't degraded for the
    # whole TTL.
    partial = data.pop("_partial", False)
    if not partial:
        _streams_cache[video_id] = data
    return data


@app.get("/search", dependencies=[Depends(require_api_key)])
async def search(
    q: str = Query(min_length=1),
    filter: str = Query(default="videos"),  # noqa: A002 — Piped wire name
) -> dict:
    try:
        return await asyncio.to_thread(extract_search, config, q)
    except Exception as exc:  # noqa: BLE001 — surface extractor faults as 502
        raise HTTPException(status_code=502, detail=f"search failed: {exc}") from exc


@app.api_route("/relay", methods=["GET", "HEAD"], dependencies=[Depends(require_api_key)])
async def relay(request: Request, url: str = Query(min_length=1)) -> Response:
    """Fetch/rewrite an HLS playlist or stream a segment for livestreams."""
    relay_base = f"{config.resolver_public_url}/relay"
    try:
        status, content_type, body = await asyncio.to_thread(
            fetch_and_rewrite, url, relay_base, request.headers.get("range"), request.method
        )
    except RelayError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return Response(content=body, media_type=content_type, status_code=status)

async def _fetch_playlist_page(playlist_id: str, offset: int) -> dict:
    if not _PLAYLIST_ID_RE.match(playlist_id):
        raise HTTPException(status_code=422, detail="invalid YouTube playlist id")
    cache_key = (playlist_id, offset)
    cached = _playlists_cache.get(cache_key)
    if cached is not None:
        return cached
    try:
        data = await asyncio.to_thread(extract_playlist, config, playlist_id, offset)
    except ExtractionError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 — surface extractor faults as 502
        raise HTTPException(status_code=502, detail=f"playlist failed: {exc}") from exc
    _playlists_cache[cache_key] = data
    return data


@app.get("/playlists/{playlist_id}", dependencies=[Depends(require_api_key)])
async def get_playlist(playlist_id: str) -> dict:
    return await _fetch_playlist_page(playlist_id, offset=0)


@app.get("/nextpage/playlists/{playlist_id}", dependencies=[Depends(require_api_key)])
async def get_playlist_nextpage(
    playlist_id: str, nextpage: str = Query(min_length=1)
) -> dict:
    try:
        payload = json.loads(nextpage)
        offset = payload["offset"]
        if not isinstance(offset, int) or offset < 0:
            raise ValueError("invalid offset")
    except (ValueError, KeyError, TypeError) as exc:
        raise HTTPException(status_code=422, detail="invalid nextpage token") from exc
    data = await _fetch_playlist_page(playlist_id, offset=offset)
    return {
        "relatedStreams": data["relatedStreams"],
        "nextpage": data["nextpage"],
    }