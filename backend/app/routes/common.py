"""Shared helpers for inbox and playback-session routes."""

import logging
from datetime import datetime, timezone
from typing import Any

import httpx
from fastapi.concurrency import run_in_threadpool

from .. import db
from ..models import EmailRecord, PlaybackSession
from ..services.sarvam_client import (
    SPOKEN_SUMMARY_VERSION,
    SarvamClient,
    _locale_safe_summary_fallback,
    fallback_spoken_summary,
    noise_summary_result,
    normalize_summary_language,
    normalize_voice_vibe,
    prepare_spoken_summary,
    should_skip_105b_summary,
)
from ..services.triage import bucket_priority_rank


logger = logging.getLogger(__name__)


def _now_iso() -> str:
    """Return the current UTC time as an ISO-8601 string."""
    return datetime.now(timezone.utc).isoformat()


def _provider_response_body(exc: Exception) -> str:
    """Extract a bounded provider response body without logging request headers."""
    current: BaseException | None = exc
    while current is not None:
        body = getattr(current, "body", None)
        if body is not None:
            return str(body)[:2000]

        response = getattr(current, "response", None)
        if response is not None:
            try:
                body = getattr(response, "text", None)
                if body is None:
                    json_method = getattr(response, "json", None)
                    body = json_method() if callable(json_method) else None
            except Exception:
                body = None
            if body is not None:
                return str(body)[:2000]

        current = current.__cause__
    return "<unavailable>"


async def get_or_create_session(session_id: str, user_id: str) -> PlaybackSession:
    """Fetch a playback session, creating its default state when necessary."""
    collection = db.get_sessions_collection()
    await collection.update_one(
        {"session_id": session_id, "user_id": user_id},
        {
            "$setOnInsert": {
                "session_id": session_id,
                "user_id": user_id,
                "cursor_index": 0,
                "preferred_lang": "hi-IN",
                "flagged_ids": [],
                "skipped_ids": [],
                "updated_at": _now_iso(),
                "last_briefed_at": None,
            }
        },
        upsert=True,
    )
    session = await collection.find_one({"session_id": session_id, "user_id": user_id})
    if session is None:
        raise RuntimeError(f"Playback session {session_id!r} could not be created")
    return PlaybackSession.model_validate(session)


def is_email_new_since(document: dict[str, Any], last_briefed_at: str | None) -> bool:
    """Return whether an email timestamp is newer than its session's last briefing."""
    if not last_briefed_at:
        return True

    def parse_timestamp(value: Any) -> datetime | None:
        if isinstance(value, datetime):
            parsed = value
        elif isinstance(value, str) and value.strip():
            try:
                parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            except ValueError:
                return None
        else:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    last_briefed = parse_timestamp(last_briefed_at)
    if last_briefed is None:
        return True
    received_at = parse_timestamp(document.get("received_at"))
    if received_at is None:
        received_at = parse_timestamp(document.get("created_at"))
    return received_at is not None and received_at > last_briefed


async def mark_session_briefed(session_id: str, user_id: str) -> str:
    """Persist the start time of a full or delta briefing for this session."""
    await get_or_create_session(session_id, user_id)
    timestamp = _now_iso()
    await db.get_sessions_collection().update_one(
        {"session_id": session_id, "user_id": user_id},
        {"$set": {"last_briefed_at": timestamp, "updated_at": timestamp}},
    )
    return timestamp


async def list_email_documents(session_id: str, user_id: str) -> list[dict[str, Any]]:
    """Return one session's raw emails in stable triage-priority and queue order."""
    cursor = db.get_emails_collection().find(
        {
            "session_id": session_id,
            "user_id": user_id,
            "status": {"$ne": "processing"},
            "is_archived": {"$ne": True},
        }
    )
    documents: list[dict[str, Any]] = await cursor.to_list(length=None)
    return sorted(
        documents,
        key=lambda document: (
            bucket_priority_rank(EmailRecord.model_validate(document).bucket),
            document.get("queue_rank", 0),
            document.get("id", ""),
        ),
    )


async def list_email_records(session_id: str, user_id: str) -> list[EmailRecord]:
    """Return one session's emails as models in triage-priority queue order."""
    documents = await list_email_documents(session_id, user_id)
    return [EmailRecord.model_validate(document) for document in documents]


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

    sender = str(document.get("sender") or "")
    subject = str(document.get("subject") or "")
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
            {
                "id": document.get("id"),
                "session_id": document.get("session_id"),
                "user_id": document.get("user_id"),
            },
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


async def generate_spoken_briefing(
    document: dict[str, Any],
    language: str,
    sarvam_client: SarvamClient,
    http_client: httpx.AsyncClient | None = None,
    *,
    inspect_noise: bool = False,
    voice_vibe: str = "executive",
) -> dict[str, str | None]:
    """Translate the email and cache its 105B summary by version, locale, and tone."""
    normalized_language = normalize_summary_language(language)
    normalized_vibe = normalize_voice_vibe(voice_vibe)
    cache_key = f"{SPOKEN_SUMMARY_VERSION}:{normalized_language}:{normalized_vibe}"
    if inspect_noise:
        cache_key = f"{cache_key}:inspect_noise"
    summaries_value = document.get("spoken_summaries")
    spoken_summaries = dict(summaries_value) if isinstance(summaries_value, dict) else {}
    details_value = document.get("localized_briefings")
    localized_briefings = dict(details_value) if isinstance(details_value, dict) else {}

    if (
        not inspect_noise
        and normalized_vibe == "executive"
        and normalized_language == "en-IN"
        and document.get("summary_version") == SPOKEN_SUMMARY_VERSION
    ):
        canonical_summary = prepare_spoken_summary(str(document.get("spoken_summary") or ""), normalized_vibe)
        if canonical_summary:
            details = {
                "action_item": document.get("action_item"),
                "deadline": document.get("deadline"),
            }
            return {
                "spoken_summary": canonical_summary,
                **details,
            }

    cached_summary = prepare_spoken_summary(str(spoken_summaries.get(cache_key) or ""), normalized_vibe)
    if cached_summary:
        details = localized_briefings.get(cache_key)
        details = details if isinstance(details, dict) else {}
        return {
            "spoken_summary": cached_summary,
            "action_item": details.get("action_item"),
            "deadline": details.get("deadline"),
        }

    sender = str(document.get("sender") or "")
    subject = str(document.get("subject") or "")
    body_clean = str(document.get("body_clean") or "")
    priority = str(document.get("bucket") or "FYI").upper()
    full_email_context = (
        f"Sender: {sender}\n"
        f"Subject: {subject}\n"
        "Complete email body and extracted attachment text:\n"
        f"{body_clean}"
    )
    if not inspect_noise and should_skip_105b_summary(sender, subject, body_clean, priority):
        generated = noise_summary_result(normalized_language)
    else:
        if normalized_language == "en-IN":
            translated_content = full_email_context
        else:
            try:
                if http_client is None:
                    translated_content = await run_in_threadpool(
                        sarvam_client.translate_full_content,
                        full_email_context,
                        normalized_language,
                    )
                else:
                    translated_content = await sarvam_client.translate_full_content_async(
                        full_email_context,
                        normalized_language,
                        http_client,
                    )
            except Exception as exc:
                logger.exception(
                    "Briefing step Mayura full-content translation failed "
                    "email_id=%s language=%s response_body=%s; passing source email to 105B",
                    document.get("id"),
                    normalized_language,
                    _provider_response_body(exc),
                )
                translated_content = full_email_context

        summary_sender = sender if normalized_language == "en-IN" else ""
        summary_subject = subject if normalized_language == "en-IN" else ""
        summary_priority = "FYI" if inspect_noise and priority == "NOISE" else priority
        summary_options: dict[str, Any] = {}
        if inspect_noise:
            summary_options["inspect_noise"] = True
        if normalized_vibe != "executive":
            summary_options["voice_vibe"] = normalized_vibe
        try:
            if http_client is None:
                generated = await run_in_threadpool(
                    sarvam_client.summarize_email_105b,
                    summary_sender,
                    summary_subject,
                    translated_content,
                    normalized_language,
                    summary_priority,
                    fallback_sender=sender,
                    fallback_subject=subject,
                    fallback_body_clean=body_clean,
                    **summary_options,
                )
            else:
                generated = await sarvam_client.summarize_email_105b_async(
                    summary_sender,
                    summary_subject,
                    translated_content,
                    normalized_language,
                    summary_priority,
                    http_client,
                    fallback_sender=sender,
                    fallback_subject=subject,
                    fallback_body_clean=body_clean,
                    **summary_options,
                )
        except Exception as exc:
            logger.exception(
                "Briefing step Sarvam 105B summarization failed "
                "email_id=%s language=%s response_body=%s",
                document.get("id"),
                normalized_language,
                _provider_response_body(exc),
            )
            raise
    spoken_summary = prepare_spoken_summary(
        str(generated.get("spoken_summary") or ""),
        normalized_vibe,
    )
    if not spoken_summary:
        if normalized_language == "en-IN":
            spoken_summary = fallback_spoken_summary(sender, subject)
        else:
            spoken_summary = str(
                _locale_safe_summary_fallback(sender, subject, normalized_language)["spoken_summary"]
            )
    details = {
        "spoken_summary": spoken_summary,
        "action_item": generated.get("action_item"),
        "deadline": generated.get("deadline"),
    }
    spoken_summaries[cache_key] = spoken_summary
    localized_briefings[cache_key] = {
        "action_item": details["action_item"],
        "deadline": details["deadline"],
    }
    document.update(
        {
            "spoken_summaries": spoken_summaries,
            "localized_briefings": localized_briefings,
        }
    )
    update_fields: dict[str, Any] = {
        "spoken_summaries": spoken_summaries,
        "localized_briefings": localized_briefings,
    }
    if normalized_language == "en-IN" and normalized_vibe == "executive":
        document.update(
            {
                "spoken_summary": spoken_summary,
                "summary": spoken_summary,
                "summary_version": SPOKEN_SUMMARY_VERSION,
            }
        )
        update_fields.update(
            {
                "spoken_summary": spoken_summary,
                "summary": spoken_summary,
                "summary_version": SPOKEN_SUMMARY_VERSION,
            }
        )
    try:
        await db.get_emails_collection().update_one(
            {
                "id": document.get("id"),
                "session_id": document.get("session_id"),
                "user_id": document.get("user_id"),
            },
            {"$set": update_fields},
        )
    except Exception as exc:
        logger.warning("Could not cache localized briefing (%s)", type(exc).__name__)
    return details


async def toggle_email_flag(
    email_id: str,
    session_id: str,
    user_id: str,
) -> tuple[EmailRecord, PlaybackSession] | None:
    """Toggle an email flag and keep the selected session's flag list aligned."""
    emails = db.get_emails_collection()
    email_filter = {"id": email_id, "session_id": session_id, "user_id": user_id}
    document = await emails.find_one(email_filter)
    if document is None:
        return None

    flagged = not bool(document.get("flagged", False))
    await emails.update_one(email_filter, {"$set": {"flagged": flagged}})

    await get_or_create_session(session_id, user_id)
    sessions = db.get_sessions_collection()
    session_update: dict[str, Any] = {"$set": {"updated_at": _now_iso()}}
    flag_operator = "$addToSet" if flagged else "$pull"
    session_update[flag_operator] = {"flagged_ids": email_id}
    await sessions.update_one(
        {"session_id": session_id, "user_id": user_id},
        session_update,
    )
    session_document = await sessions.find_one({"session_id": session_id, "user_id": user_id})
    if session_document is None:
        raise RuntimeError(f"Playback session {session_id!r} could not be updated")

    document["flagged"] = flagged
    return (
        EmailRecord.model_validate(document),
        PlaybackSession.model_validate(session_document),
    )