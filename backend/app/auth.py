"""Opaque guest-token authentication and owner-scoped API guardrails."""

import hashlib
import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import HTTPException, Request
from pymongo.errors import DuplicateKeyError

from . import db


logger = logging.getLogger(__name__)
AUTH_TOKEN_TTL = timedelta(days=30)
_RATE_LIMITS = {
    "guest_bootstrap": (10, timedelta(minutes=1)),
    "voice_command": (30, timedelta(minutes=1)),
    "voice_dictate": (20, timedelta(minutes=1)),
    "tts_stream": (60, timedelta(minutes=1)),
}


def _token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


async def authenticate_request(request: Request) -> dict[str, str]:
    """Resolve an opaque bearer token to its authenticated user identity."""
    authorization = request.headers.get("authorization", "")
    scheme, _, token = authorization.partition(" ")
    if scheme.casefold() != "bearer" or not token.strip():
        raise HTTPException(status_code=401, detail="A valid guest session token is required")

    record = await db.get_auth_tokens_collection().find_one(
        {"token_hash": _token_digest(token.strip())}
    )
    expires_at = record.get("expires_at") if isinstance(record, dict) else None
    if isinstance(expires_at, datetime) and expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if (
        record is None
        or not isinstance(record.get("user_id"), str)
        or not isinstance(record.get("session_id"), str)
        or not isinstance(expires_at, datetime)
        or expires_at <= datetime.now(timezone.utc)
    ):
        raise HTTPException(status_code=401, detail="Guest session token is invalid or expired")
    return {"user_id": record["user_id"], "session_id": record["session_id"]}


async def _session_id_from_request(request: Request, identity: dict[str, str]) -> str:
    """Read an explicitly supplied session id, defaulting only to token identity."""
    session_id = request.query_params.get("session_id")
    if not session_id:
        content_type = request.headers.get("content-type", "").split(";", 1)[0].lower()
        if content_type == "application/json" or content_type.endswith("+json"):
            try:
                payload = await request.json()
            except Exception:
                payload = None
            if isinstance(payload, dict):
                value = payload.get("session_id")
                session_id = value if isinstance(value, str) else None
        elif content_type == "multipart/form-data":
            try:
                form = await request.form()
                value = form.get("session_id")
                session_id = value if isinstance(value, str) else None
            except Exception:
                session_id = None
    session_id = (session_id or identity["session_id"]).strip()
    if not session_id or len(session_id) > 64:
        raise HTTPException(status_code=422, detail="A valid session_id is required")
    return session_id


async def ensure_session_owner(user_id: str, session_id: str) -> dict[str, Any]:
    """Claim a new inbox alias or reject an alias owned by another user."""
    collection = db.get_user_inboxes_collection()
    try:
        await collection.update_one(
            {"session_id": session_id, "user_id": user_id},
            {
                "$setOnInsert": {
                    "session_id": session_id,
                    "user_id": user_id,
                    "created_at": datetime.now(timezone.utc),
                }
            },
            upsert=True,
        )
    except DuplicateKeyError as exc:
        raise HTTPException(status_code=403, detail="This inbox belongs to another user") from exc

    owner = await collection.find_one({"session_id": session_id})
    if owner is None or owner.get("user_id") != user_id:
        raise HTTPException(status_code=403, detail="This inbox belongs to another user")
    return owner


async def _apply_rate_limit(user_id: str, endpoint: str) -> None:
    """Enforce a Mongo-backed per-user fixed-window limit across API workers."""
    policy = _RATE_LIMITS.get(endpoint)
    if policy is None:
        return
    limit, window = policy
    now = datetime.now(timezone.utc)
    window_seconds = int(window.total_seconds())
    window_start = datetime.fromtimestamp(
        int(now.timestamp()) // window_seconds * window_seconds,
        tz=timezone.utc,
    )
    key = {"user_id": user_id, "endpoint": endpoint, "window_start": window_start}
    collection = db.get_rate_limits_collection()
    try:
        await collection.update_one(
            key,
            {
                "$inc": {"count": 1},
                "$setOnInsert": {"expires_at": window_start + window * 2},
            },
            upsert=True,
        )
        counter = await collection.find_one(key)
    except DuplicateKeyError:
        # Another worker created this fixed-window counter between lookup and upsert.
        try:
            await collection.update_one(key, {"$inc": {"count": 1}})
            counter = await collection.find_one(key)
        except Exception as exc:
            logger.exception("Per-user rate-limit retry failed endpoint=%s", endpoint)
            raise HTTPException(status_code=503, detail="Rate-limit service is unavailable") from exc
    except Exception as exc:
        logger.exception("Per-user rate-limit storage failed endpoint=%s", endpoint)
        raise HTTPException(status_code=503, detail="Rate-limit service is unavailable") from exc
    if counter is None:
        raise HTTPException(status_code=503, detail="Rate-limit service is unavailable")
    if int(counter.get("count", 0)) > limit:
        retry_after = max(1, int((window_start + window - now).total_seconds()))
        raise HTTPException(
            status_code=429,
            detail="Too many requests; please try again shortly",
            headers={"Retry-After": str(retry_after)},
        )


async def require_authenticated_user(request: Request) -> None:
    """Authenticate protected routers, bind requested alias ownership, and limit voice APIs."""
    identity = await authenticate_request(request)
    path = request.url.path
    content_type = request.headers.get("content-type", "").split(";", 1)[0].lower()
    body_limit = 5 * 1024 * 1024
    if path == "/voice/command" and content_type in {"application/json", "application/problem+json"}:
        body_limit = 64 * 1024
    elif path in {"/voice/command", "/voice/dictate"} and content_type == "multipart/form-data":
        body_limit = 11 * 1024 * 1024
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            declared_length = int(content_length)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid Content-Length header") from exc
        if declared_length < 0:
            raise HTTPException(status_code=400, detail="Invalid Content-Length header")
        if declared_length > body_limit:
            raise HTTPException(status_code=413, detail="Request payload is too large")
    session_id = await _session_id_from_request(request, identity)
    await ensure_session_owner(identity["user_id"], session_id)
    request.state.user_id = identity["user_id"]
    request.state.session_id = session_id

    endpoint = (
        "voice_command" if path == "/voice/command"
        else "voice_dictate" if path == "/voice/dictate"
        else "tts_stream" if path.startswith("/dictate/")
        else ""
    )
    await _apply_rate_limit(identity["user_id"], endpoint)


def user_id_from_request(request: Request) -> str:
    """Return the identity installed by the protected-router dependency."""
    user_id = getattr(request.state, "user_id", None)
    if not isinstance(user_id, str) or not user_id:
        raise HTTPException(status_code=401, detail="A valid guest session token is required")
    return user_id


def session_id_from_request(request: Request) -> str:
    """Return the owner-verified inbox alias installed by the dependency."""
    session_id = getattr(request.state, "session_id", None)
    if not isinstance(session_id, str) or not session_id:
        raise HTTPException(status_code=401, detail="A valid guest inbox session is required")
    return session_id


def new_session_token() -> str:
    """Generate a high-entropy opaque bearer token (only its digest is stored)."""
    return secrets.token_urlsafe(32)


def token_digest(token: str) -> str:
    """Expose the one-way digest helper to token issuance and revocation routes."""
    return _token_digest(token)