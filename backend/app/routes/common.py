"""Shared helpers for inbox and playback-session routes."""

from datetime import datetime, timezone
from typing import Any

from .. import db
from ..models import EmailRecord, PlaybackSession
from ..services.triage import bucket_priority_rank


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