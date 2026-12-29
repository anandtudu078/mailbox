"""FastAPI application entry point."""

import logging
import re
import time
import uuid
from contextlib import asynccontextmanager
from collections.abc import AsyncIterator

import httpx
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .config import settings
from .db import init_indexes
from .routes import auth, inbox, voice


logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Initialize shared network resources and database indexes, then serve."""
    if not settings.MONGO_URI:
        logger.info("MONGO_URI is empty; skipping MongoDB index initialization")
    else:
        try:
            await init_indexes()
        except Exception:
            logger.exception("MongoDB index initialization failed; continuing startup")
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(30.0, connect=5.0),
        limits=httpx.Limits(
            max_connections=40,
            max_keepalive_connections=20,
            keepalive_expiry=30.0,
        ),
    ) as sarvam_http_client:
        app.state.sarvam_http_client = sarvam_http_client
        yield


app = FastAPI(title="Mailbox API", version="0.1.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://mailbox-rho.vercel.app",
        "http://localhost:3000",
        "http://127.0.0.1:3000",
    ],
    allow_origin_regex=r"https://.*\.vercel\.app",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Voice-Request-Id", "X-Voice-Diagnostic-Code"],
)


@app.middleware("http")
async def log_voice_request(request, call_next):
    """Correlate voice HTTP status and latency without logging transcripts or audio."""
    path = request.url.path
    if not (path.startswith("/voice/") or path.startswith("/dictate/")):
        return await call_next(request)

    supplied_id = request.headers.get("x-voice-request-id", "").strip()
    request_id = supplied_id if re.fullmatch(r"[A-Za-z0-9._:-]{1,80}", supplied_id) else uuid.uuid4().hex
    turn_id = request.headers.get("x-voice-turn-id", "unknown")[:64]
    language = request.headers.get("x-voice-language", "unknown")[:16]
    stage = request.headers.get("x-voice-stage", "unknown")[:24]
    request.state.voice_request_id = request_id
    started = time.perf_counter()
    status_code = 500
    try:
        response = await call_next(request)
        status_code = response.status_code
        response.headers["X-Voice-Request-Id"] = request_id
        diagnostic_code = getattr(request.state, "voice_diagnostic_code", None)
        if diagnostic_code and settings.DIAGNOSTICS_ENABLED:
            response.headers["X-Voice-Diagnostic-Code"] = diagnostic_code
        return response
    finally:
        route = request.scope.get("route")
        endpoint = getattr(route, "path", path)
        logger.info(
            "voice request request_id=%s turn_id=%s stage=%s endpoint=%s method=%s status=%d elapsed_ms=%d locale=%s",
            request_id,
            turn_id,
            stage,
            endpoint,
            request.method,
            status_code,
            int((time.perf_counter() - started) * 1000),
            language,
        )


@app.get("/health")
async def health() -> dict[str, str]:
    """Expose a lightweight process health check."""
    return {"status": "ok"}


app.include_router(inbox.router)
app.include_router(inbox.public_router)
app.include_router(voice.router)
app.include_router(auth.router)