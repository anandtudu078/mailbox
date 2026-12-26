"""Shared helpers for inbox and playback-session routes."""

import logging
from datetime import datetime, timezone
from typing import Any

from fastapi.concurrency import run_in_threadpool

from .. import db
from ..models import EmailRecord, PlaybackSession
from ..services.sarvam_client import (
    SPOKEN_SUMMARY_VERSION,
    SarvamClient,
    fallback_spoken_summary,
    prepare_spoken_summary,
)
from ..services.triage import bucket_priority_rank


logger = logging.getLogger(__name__)


def _now_iso() -> str:
    """Return the current UTC time as an ISO-8601 string."""
    return datetime.now(timezone.utc).isoformat()


async def get_or_create_session(session_id: str) -> PlaybackSession:
    """Fetch a playback session, creating its default state when necessary."""
    collection = db.get_sessions_collection()
    await collection.update_one(
        {"session_id": session_id},
        {
            "$setOnInsert": {
                "session_id": session_id,
                "cursor_index": 0,
                "preferred_lang": "hi-IN",
                "flagged_ids": [],
                "skipped_ids": [],
                "updated_at": _now_iso(),
            }
        },
        upsert=True,
    )
    session = await collection.find_one({"session_id": session_id})
    if session is None:
        raise RuntimeError(f"Playback session {session_id!r} could not be created")
    return PlaybackSession.model_validate(session)


async def list_email_records(session_id: str) -> list[EmailRecord]:
    """Return one session's emails in stable triage-priority and queue order."""
    cursor = db.get_emails_collection().find(
        {"session_id": session_id, "status": {"$ne": "processing"}}
    )
    documents: list[dict[str, Any]] = await cursor.to_list(length=None)
    records = [EmailRecord.model_validate(document) for document in documents]
    return sorted(
        records,
        key=lambda record: (
            bucket_priority_rank(record.bucket),
            record.queue_rank,
            record.id,
        ),
    )


async def ensure_spoken_summary(
    document: dict[str, Any],
    sarvam_client: SarvamClient,
) -> str:
    """Return the versioned 105B spoken summary, migrating legacy records safely."""
    spoken_summary = ""
    if document.get("summary_version") == SPOKEN_SUMMARY_VERSION:
        spoken_summary = prepare_spoken_summary(str(document.get("spoken_summary") or ""))
    if spoken_summary:
        return spoken_summary

    sender = str(document.get("sender") or "Someone")
    subject = str(document.get("subject") or "a new message")
    body_clean = str(document.get("body_clean") or "")
    priority = str(document.get("bucket") or "FYI").upper()
    try:
        generated = await run_in_threadpool(
            sarvam_client.summarize_email_105b,
            sender,
            subject,
            body_clean,
            "en",
            priority,
        )
        spoken_summary = prepare_spoken_summary(
            str(generated.get("spoken_summary") or "")
        )
    except Exception as exc:
        logger.warning("Could not generate missing spoken summary (%s)", type(exc).__name__)

    spoken_summary = spoken_summary or fallback_spoken_summary(sender, subject)
    document.update(
        {
            "spoken_summary": spoken_summary,
            "summary": spoken_summary,
            "summary_version": SPOKEN_SUMMARY_VERSION,
            "spoken_summaries": {},
        }
    )
    try:
        await db.get_emails_collection().update_one(
            {"id": document.get("id"), "session_id": document.get("session_id")},
            {
                "$set": {
                    "spoken_summary": spoken_summary,
                    "summary": spoken_summary,
                    "summary_version": SPOKEN_SUMMARY_VERSION,
                    "spoken_summaries": {},
                }
            },
        )
    except Exception as exc:
        logger.warning("Could not persist migrated spoken summary (%s)", type(exc).__name__)
    return spoken_summary


async def toggle_email_flag(
    email_id: str,
    session_id: str,
) -> tuple[EmailRecord, PlaybackSession] | None:
    """Toggle an email flag and keep the selected session's flag list aligned."""
    emails = db.get_emails_collection()
    email_filter = {"id": email_id, "session_id": session_id}
    document = await emails.find_one(email_filter)
    if document is None:
        return None

    flagged = not bool(document.get("flagged", False))
    await emails.update_one(email_filter, {"$set": {"flagged": flagged}})

    await get_or_create_session(session_id)
    sessions = db.get_sessions_collection()
    session_update: dict[str, Any] = {"$set": {"updated_at": _now_iso()}}
    flag_operator = "$addToSet" if flagged else "$pull"
    session_update[flag_operator] = {"flagged_ids": email_id}
    await sessions.update_one(
        {"session_id": session_id},
        session_update,
    )
    session_document = await sessions.find_one({"session_id": session_id})
    if session_document is None:
        raise RuntimeError(f"Playback session {session_id!r} could not be updated")

    document["flagged"] = flagged
    return (
        EmailRecord.model_validate(document),
        PlaybackSession.model_validate(session_document),
    )