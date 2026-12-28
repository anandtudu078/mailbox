"""FastAPI application entry point."""

import logging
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
)


@app.get("/health")
async def health() -> dict[str, str]:
    """Expose a lightweight process health check."""
    return {"status": "ok"}


app.include_router(inbox.router)
app.include_router(inbox.public_router)
app.include_router(voice.router)
app.include_router(auth.router)