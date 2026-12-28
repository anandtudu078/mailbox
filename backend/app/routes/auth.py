"""Anonymous guest-session bootstrap for public inbox visitors."""

import logging
import re
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from pymongo.errors import DuplicateKeyError

from .. import db
from ..auth import (
    AUTH_TOKEN_TTL,
    _apply_rate_limit,
    authenticate_request,
    new_session_token,
    token_digest,
)
from ..services.sarvam_client import SPOKEN_SUMMARY_VERSION


logger = logging.getLogger(__name__)
router = APIRouter()


class GuestSessionRequest(BaseModel):
    """Optional browser-generated candidate alias; collisions are never reused."""

    session_id: str | None = Field(default=None, min_length=8, max_length=64)


GUEST_DEMO_EMAILS: tuple[dict[str, Any], ...] = (
    {
        "sender": "Asha Mehta <asha@northstar.example>",
        "subject": "Please confirm today's interview slot",
        "body_clean": "The hiring panel can meet today at 2:00 PM. Please confirm by noon.",
        "bucket": "URGENT",
        "confidence": 0.96,
        "summary": "Asha from Northstar needs you to confirm today's 2 PM interview by noon.",
        "action_item": "Confirm the interview slot",
        "deadline": "Today at noon",
    },
    {
        "sender": "Bengaluru Electricity Board <billing@bescom.example>",
        "subject": "Your electricity bill is due soon",
        "body_clean": "Your monthly electricity bill is due in two days. Pay through the official portal.",
        "bucket": "FYI",
        "confidence": 0.93,
        "summary": "The electricity board says your monthly bill is due in two days.",
        "action_item": "Pay the electricity bill",
        "deadline": "In two days",
    },
    {
        "sender": "CityCart Updates <receipts@citycart.example>",
        "subject": "Your order has shipped",
        "body_clean": "Your household order has shipped and should arrive tomorrow.",
        "bucket": "NOISE",
        "confidence": 0.98,
        "summary": "This promotional or low-priority update can be skipped.",
        "action_item": None,
        "deadline": None,
    },
)


def _new_alias() -> str:
    alphabet = "abcdefghijklmnopqrstuvwxyz0123456789"
    return "".join(secrets.choice(alphabet) for _ in range(8))


async def _seed_guest_inbox(user_id: str, session_id: str) -> None:
    """Create a small clearly labeled sample inbox for each new public guest."""
    collection = db.get_emails_collection()
    now = datetime.now(timezone.utc)
    for index, sample in enumerate(GUEST_DEMO_EMAILS, start=1):
        document = {
            "id": f"guest-{session_id}-{index}",
            "session_id": session_id,
            "user_id": user_id,
            "message_id": None,
            **sample,
            "received_at": (now - timedelta(minutes=index * 7)).isoformat(),
            "spoken_summary": sample["summary"],
            "summary_version": SPOKEN_SUMMARY_VERSION,
            "queue_rank": index,
            "flagged": False,
            "status": "ready",
            "is_demo": True,
        }
        await collection.replace_one(
            {"user_id": user_id, "session_id": session_id, "id": document["id"]},
            document,
            upsert=True,
        )

    await db.get_sessions_collection().update_one(
        {"user_id": user_id, "session_id": session_id},
        {
            "$setOnInsert": {
                "user_id": user_id,
                "session_id": session_id,
                "cursor_index": 0,
                "preferred_lang": "hi-IN",
                "flagged_ids": [],
                "skipped_ids": [],
                "updated_at": now.isoformat(),
                "last_briefed_at": None,
            }
        },
        upsert=True,
    )


@router.post("/auth/guest")
async def create_guest_session(
    payload: GuestSessionRequest,
    request: Request,
) -> dict[str, Any]:
    """Issue a revocable opaque token and pre-seed an isolated guest inbox."""
    client_host = request.client.host if request.client else "unknown"
    await _apply_rate_limit(f"ip:{client_host}", "guest_bootstrap")
    requested = (payload.session_id or "").strip().lower()
    if requested and not re.fullmatch(r"[a-z0-9][a-z0-9-]{7,63}", requested):
        raise HTTPException(status_code=422, detail="Invalid inbox session id")

    user_id = str(uuid.uuid4())
    session_id = requested or _new_alias()
    owners = db.get_user_inboxes_collection()
    for _attempt in range(5):
        already_owned = await owners.find_one({"session_id": session_id})
        legacy_session = await db.get_sessions_collection().find_one({"session_id": session_id})
        legacy_emails = db.get_emails_collection().find({"session_id": session_id})
        if already_owned is None and legacy_session is None and not await legacy_emails.to_list(length=1):
            break
        session_id = _new_alias()
    else:
        raise HTTPException(status_code=503, detail="Could not reserve a private inbox alias")

    inbox_mapping = {
        "session_id": session_id,
        "user_id": user_id,
        "created_at": datetime.now(timezone.utc),
        "is_guest": True,
        "demo_seeded": True,
    }
    try:
        await owners.insert_one(inbox_mapping)
    except DuplicateKeyError as exc:
        logger.info("Guest alias collision; issuing a fresh alias")
        raise HTTPException(status_code=409, detail="Could not reserve a private inbox alias") from exc

    token = new_session_token()
    expires_at = datetime.now(timezone.utc) + AUTH_TOKEN_TTL
    await db.get_auth_tokens_collection().insert_one(
        {
            "token_hash": token_digest(token),
            "user_id": user_id,
            "session_id": session_id,
            "expires_at": expires_at,
            "created_at": datetime.now(timezone.utc),
        }
    )
    try:
        await _seed_guest_inbox(user_id, session_id)
    except Exception as exc:
        logger.exception("Could not seed guest demo inbox")
        await db.get_auth_tokens_collection().delete_one({"token_hash": token_digest(token)})
        await owners.delete_one({"session_id": session_id, "user_id": user_id})
        raise HTTPException(status_code=503, detail="Guest inbox setup is unavailable") from exc

    return {
        "access_token": token,
        "token_type": "bearer",
        "expires_at": expires_at.isoformat(),
        "user_id": user_id,
        "session_id": session_id,
        "is_guest": True,
        "demo_inbox": True,
    }


@router.get("/auth/session")
async def get_guest_session(request: Request) -> dict[str, str | bool]:
    """Validate a saved browser token without exposing its digest."""
    identity = await authenticate_request(request)
    owner = await db.get_user_inboxes_collection().find_one(
        {"session_id": identity["session_id"], "user_id": identity["user_id"]}
    )
    if owner is None:
        raise HTTPException(status_code=401, detail="Guest inbox session is no longer available")
    return {
        "user_id": identity["user_id"],
        "session_id": identity["session_id"],
        "is_guest": True,
    }