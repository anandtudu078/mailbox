"""Inbox ingestion, queue, and flagging endpoints."""

import json
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone
from email import policy
from email.header import decode_header, make_header
from email.parser import BytesParser
from email.utils import parsedate_to_datetime
from typing import Any, Literal

import resend
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from pymongo.errors import DuplicateKeyError
from svix.webhooks import Webhook, WebhookVerificationError

from .. import db
from ..auth import require_authenticated_user, session_id_from_request, user_id_from_request
from ..config import settings
from ..models import EmailRecord, PlaybackSession, TriageBucket
from ..services.sanitizer import sanitize_email_body
from ..services.sarvam_client import (
    SarvamAPIError,
    SarvamClient,
    SarvamConfigurationError,
    SPOKEN_SUMMARY_VERSION,
    fallback_spoken_summary,
    normalize_voice_vibe,
    prepare_spoken_summary,
)
from ..services.triage import assign_bucket
from .common import (
    ensure_spoken_summary,
    generate_spoken_briefing,
    get_or_create_session,
    is_email_new_since,
    list_email_documents,
    list_email_records,
    mark_session_briefed,
    toggle_email_flag,
)


logger = logging.getLogger(__name__)
router = APIRouter(dependencies=[Depends(require_authenticated_user)])
public_router = APIRouter()
sarvam_client = SarvamClient()
MAX_INBOUND_WEBHOOK_BODY_BYTES = 5 * 1024 * 1024
MAX_EMAIL_INGEST_BODY_BYTES = 5 * 1024 * 1024
MAX_PROMPT_BODY_CHARS = 20_000


class EmailIngestRequest(BaseModel):
    """Normalized email fields accepted by direct and inbound ingestion."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    id: str | None = None
    message_id: str | None = None
    email_id: str | None = None
    session_id: str | None = None
    to: str | list[str] | None = None
    from_address: str | None = Field(default=None, alias="from")
    sender: str = "Unknown sender"
    subject: str = "No subject"
    body: str | None = None
    body_clean: str | None = None
    text: str | None = None
    html: str | None = None
    attachment_text: str | list[str] | None = None
    received_at: str | None = None


class EmailTranslationRequest(BaseModel):
    """Mayura translation settings accepted by the email summary endpoint."""

    target_language_code: Literal[
        "hi-IN",
        "bn-IN",
        "ta-IN",
        "te-IN",
        "mr-IN",
        "gu-IN",
        "kn-IN",
        "ml-IN",
        "pa-IN",
        "or-IN",
        "en-IN",
    ]


class BriefingLanguageRequest(BaseModel):
    """Requested language and tone for a naturally adapted spoken briefing."""

    language: str = Field(default="en", min_length=2, max_length=12)
    voice_vibe: str = Field(default="executive", max_length=32)


class DraftReplyRequest(BaseModel):
    """User intent and language for an email-specific reply draft."""

    email_id: str = Field(min_length=1, max_length=512)
    session_id: str = Field(min_length=1, max_length=64)
    spoken_intent: str = Field(min_length=1, max_length=2000)
    language: Literal[
        "hi-IN",
        "en-IN",
        "bn-IN",
        "gu-IN",
        "kn-IN",
        "ml-IN",
        "mr-IN",
        "od-IN",
        "or-IN",
        "pa-IN",
        "ta-IN",
        "te-IN",
    ]


class UndoDraftRequest(BaseModel):
    """Owner-scoped undo request for a just-saved, unsent reply draft."""

    email_id: str = Field(min_length=1, max_length=512)
    session_id: str = Field(min_length=1, max_length=64)


async def _classify_and_summarize(
    *,
    email_id: str,
    session_id: str,
    user_id: str,
    message_id: str | None = None,
    sender: str,
    subject: str,
    raw_body: str,
    attachment_text: str | list[str] | None = None,
    received_at: str,
    queue_rank: int = 0,
) -> EmailRecord:
    """Run the shared sanitation, classification, and summary pipeline."""
    sender = sanitize_email_body(sender, max_chars=500).replace("\n", " ").strip() or "Unknown sender"
    subject = sanitize_email_body(subject, max_chars=500).replace("\n", " ").strip() or "No subject"
    complete_body = sanitize_email_body(raw_body, max_chars=MAX_PROMPT_BODY_CHARS)
    attachment_parts = (
        [attachment_text]
        if isinstance(attachment_text, str)
        else attachment_text or []
    )
    clean_attachments = [
        sanitize_email_body(part, max_chars=MAX_PROMPT_BODY_CHARS)
        for part in attachment_parts
        if isinstance(part, str) and part.strip()
    ]
    summary_input = complete_body
    if clean_attachments:
        summary_input += "\n\nPrism-extracted attachment text:\n" + "\n\n".join(clean_attachments)
    body_clean = summary_input
    probabilities = await run_in_threadpool(
        sarvam_client.classify_email_prism,
        sender,
        subject,
        summary_input,
    )
    bucket = assign_bucket(
        probabilities["p_urgent"],
        probabilities["p_noise"],
        probabilities["confidence"],
        settings,
    )
    summary_result = await run_in_threadpool(
        sarvam_client.summarize_email_105b,
        sender,
        subject,
        summary_input,
        "en",
        bucket.value,
    )
    spoken_summary = (
        prepare_spoken_summary(str(summary_result.get("spoken_summary") or ""))
        or fallback_spoken_summary(sender, subject, summary_input)
    )
    return EmailRecord(
        id=email_id,
        session_id=session_id,
        message_id=message_id,
        sender=sender,
        subject=subject,
        body_clean=body_clean,
        received_at=received_at,
        bucket=bucket,
        confidence=probabilities["confidence"],
        summary=spoken_summary,
        spoken_summary=spoken_summary,
        summary_version=SPOKEN_SUMMARY_VERSION,
        action_item=summary_result.get("action_item"),
        deadline=summary_result.get("deadline"),
        queue_rank=queue_rank,
    )


async def _store_email(record: EmailRecord, user_id: str) -> None:
    """Upsert an email using its session-scoped stable identifier."""
    document = record.model_dump(mode="json")
    document["user_id"] = user_id
    if record.message_id is None:
        document.pop("message_id", None)
    await db.get_emails_collection().replace_one(
        {"session_id": record.session_id, "user_id": user_id, "id": record.id},
        document,
        upsert=True,
    )


async def _store_spoken_summary(
    email_id: str,
    session_id: str,
    user_id: str,
    language: str,
    summary: str,
) -> None:
    """Keep generated localized summaries server-side for summary-only TTS."""
    collection = db.get_emails_collection()
    try:
        document = await collection.find_one(
            {"id": email_id, "session_id": session_id, "user_id": user_id}
        )
        summaries = document.get("spoken_summaries") if isinstance(document, dict) else None
        updated_summaries = dict(summaries) if isinstance(summaries, dict) else {}
        updated_summaries[language] = summary
        await collection.update_one(
            {"id": email_id, "session_id": session_id, "user_id": user_id},
            {"$set": {"spoken_summaries": updated_summaries}},
        )
    except Exception as exc:
        logger.warning("Could not cache localized spoken summary (%s)", type(exc).__name__)


def _header_text(value: Any) -> str:
    """Decode an RFC 2047 email header without failing on malformed text."""
    if value is None:
        return ""
    try:
        return str(make_header(decode_header(str(value))))
    except (LookupError, UnicodeError, ValueError):
        return str(value)


def _email_body(message: Any) -> str:
    """Choose a text/plain MIME part, falling back to HTML when needed."""
    plain_parts: list[str] = []
    html_parts: list[str] = []
    for part in message.walk():
        if part.is_multipart() or part.get_content_disposition() == "attachment":
            continue
        content_type = part.get_content_type()
        if content_type not in {"text/plain", "text/html"}:
            continue
        try:
            content = part.get_content()
        except (LookupError, UnicodeError, AttributeError):
            payload = part.get_payload(decode=True) or b""
            content = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
        if isinstance(content, bytes):
            content = content.decode(part.get_content_charset() or "utf-8", errors="replace")
        (plain_parts if content_type == "text/plain" else html_parts).append(str(content))
    return "\n".join(plain_parts or html_parts)


def _parse_eml(raw_bytes: bytes) -> dict[str, str | None]:
    """Extract common metadata and readable content from an RFC 5322 message."""
    message = BytesParser(policy=policy.default).parsebytes(raw_bytes)
    received_at = None
    date_header = message.get("Date")
    if date_header:
        try:
            parsed_date = parsedate_to_datetime(str(date_header))
            if parsed_date.tzinfo is None:
                parsed_date = parsed_date.replace(tzinfo=timezone.utc)
            received_at = parsed_date.isoformat()
        except (TypeError, ValueError, OverflowError):
            logger.debug("Ignoring invalid Date header in uploaded email")
    message_id = _header_text(message.get("Message-ID")).strip().strip("<>")
    return {
        "id": message_id or None,
        "message_id": message_id or None,
        "sender": _header_text(message.get("From")) or "Unknown sender",
        "subject": _header_text(message.get("Subject")) or "No subject",
        "body": _email_body(message),
        "received_at": received_at,
    }


async def _extract_ingest_data(
    request: Request,
    sender_override: str | None,
    subject_override: str | None,
) -> dict[str, Any]:
    """Accept JSON, a raw body, or an RFC 5322 `.eml` request body."""
    raw_bytes = await request.body()
    if len(raw_bytes) > MAX_EMAIL_INGEST_BODY_BYTES:
        raise HTTPException(status_code=413, detail="Email payload is too large")
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="Email content is required")

    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type == "application/json" or content_type.endswith("+json"):
        try:
            payload = EmailIngestRequest.model_validate(json.loads(raw_bytes))
        except (json.JSONDecodeError, UnicodeDecodeError, ValidationError) as exc:
            raise HTTPException(status_code=422, detail="Invalid email JSON payload") from exc
        body = next(
            (value for value in (payload.body, payload.body_clean, payload.text, payload.html) if value),
            None,
        )
        if body is None:
            raise HTTPException(status_code=422, detail="JSON email payload requires text, body, or html")
        return {
            "id": payload.id or payload.message_id or payload.email_id,
            "message_id": payload.message_id or payload.email_id,
            "session_id": payload.session_id,
            "to": payload.to,
            "sender": sender_override or payload.from_address or payload.sender,
            "subject": subject_override or payload.subject,
            "body": body,
            "attachment_text": payload.attachment_text,
            "received_at": payload.received_at,
        }

    parsed = _parse_eml(raw_bytes)
    has_email_headers = any(
        (
            parsed["id"],
            parsed["received_at"],
            parsed["sender"] != "Unknown sender",
            parsed["subject"] != "No subject",
        )
    )
    if content_type == "message/rfc822" or has_email_headers:
        parsed["sender"] = sender_override or parsed["sender"]
        parsed["subject"] = subject_override or parsed["subject"]
        parsed["message_id"] = parsed["id"]
        return parsed

    return {
        "id": None,
        "message_id": None,
        "sender": sender_override or "Unknown sender",
        "subject": subject_override or "No subject",
        "body": raw_bytes.decode("utf-8", errors="replace"),
        "received_at": None,
    }


async def _ingest_email_data(
    email_data: dict[str, Any], session_id: str, user_id: str
) -> EmailRecord:
    """Sanitize, triage, summarize, and store one email for its owner."""
    message_id = str(email_data.get("message_id") or "").strip() or None
    collection = db.get_emails_collection()
    if message_id:
        existing = await collection.find_one(
            {"session_id": session_id, "user_id": user_id, "message_id": message_id}
        )
        if existing is not None:
            return EmailRecord.model_validate(existing)

    email_id = str(email_data.get("id") or message_id or uuid.uuid4())
    bucket_guess = await _classify_and_summarize(
        email_id=email_id,
        session_id=session_id,
        user_id=user_id,
        message_id=message_id,
        sender=str(email_data.get("sender") or "Unknown sender"),
        subject=str(email_data.get("subject") or "No subject"),
        raw_body=str(email_data.get("body") or ""),
        attachment_text=email_data.get("attachment_text"),
        received_at=str(email_data.get("received_at") or datetime.now(timezone.utc).isoformat()),
    )
    queue_rank = await collection.count_documents(
        {
            "session_id": session_id,
            "user_id": user_id,
            "bucket": bucket_guess.bucket.value,
            "id": {"$ne": bucket_guess.id},
        }
    ) + 1
    record = bucket_guess.model_copy(update={"queue_rank": queue_rank})
    try:
        await _store_email(record, user_id)
    except DuplicateKeyError:
        duplicate_filter = (
            {"session_id": session_id, "user_id": user_id, "message_id": message_id}
            if message_id
            else {"session_id": session_id, "user_id": user_id, "id": email_id}
        )
        existing = await collection.find_one(duplicate_filter)
        if existing is None:
            raise
        return EmailRecord.model_validate(existing)
    return record


async def _process_webhook_email(
    email_filter: dict[str, str],
    email_data: dict[str, Any],
    resend_email_id: str | None = None,
) -> None:
    """Fetch, temporarily retain, and process an accepted webhook email."""
    emails = db.get_emails_collection()
    raw_bodies = db.get_raw_email_bodies_collection()
    session_id = email_filter["session_id"]
    user_id = email_filter["user_id"]
    email_id = email_filter["id"]
    raw_filter = {"session_id": session_id, "user_id": user_id, "email_id": email_id}
    try:
        received_at = email_data.get("received_at")
        if resend_email_id:
            if not settings.RESEND_API_KEY:
                raise RuntimeError("RESEND_API_KEY is not configured")
            received_email = await run_in_threadpool(_fetch_resend_email, resend_email_id)
            text_body = _received_email_field(received_email, "text")
            html_body = _received_email_field(received_email, "html")
            text_body = text_body if isinstance(text_body, str) and text_body.strip() else None
            html_body = html_body if isinstance(html_body, str) and html_body.strip() else None
            raw_body = text_body or html_body
            fetched_attachment_text = _received_email_field(received_email, "attachment_text")
            attachment_text = fetched_attachment_text or email_data.get("attachment_text")
            received_at = _received_email_field(received_email, "created_at") or received_at
        else:
            raw_body = email_data.get("body")
            attachment_text = email_data.get("attachment_text")
        if not isinstance(raw_body, str) or not raw_body.strip():
            raise ValueError("Inbound email body is empty")

        await raw_bodies.replace_one(
            raw_filter,
            {
                **raw_filter,
                "message_id": email_data.get("message_id"),
                "raw_html": raw_body,
                "raw_html_expires_at": datetime.now(timezone.utc) + timedelta(hours=72),
            },
            upsert=True,
        )
        record = await _classify_and_summarize(
            email_id=email_id,
            session_id=session_id,
            user_id=user_id,
            message_id=email_data.get("message_id"),
            sender=str(email_data.get("sender") or "Unknown sender"),
            subject=str(email_data.get("subject") or "No subject"),
            raw_body=raw_body,
            attachment_text=attachment_text,
            received_at=str(received_at or datetime.now(timezone.utc).isoformat()),
        )
        record = record.model_copy(
            update={
                "queue_rank": await emails.count_documents(
                    {
                        "session_id": session_id,
                        "user_id": user_id,
                        "bucket": record.bucket.value,
                        "id": {"$ne": email_id},
                        "status": {"$ne": "processing"},
                    }
                )
                + 1
            }
        )
        await emails.update_one(
            email_filter,
            {"$set": {**record.model_dump(mode="json"), "status": "processing"}},
        )
    except Exception as exc:
        logger.warning(
            "Inbound email processing failed for session %s (%s)",
            session_id,
            type(exc).__name__,
        )
        try:
            await emails.update_one(
                email_filter,
                {
                    "$set": {
                        "status": "failed",
                        "body_clean": "",
                        "bucket": TriageBucket.UNCERTAIN.value,
                        "confidence": 0.0,
                        "summary": "This email could not be processed. Please try forwarding it again.",
                        "action_item": None,
                        "deadline": None,
                    }
                },
            )
        except Exception as update_exc:
            logger.warning(
                "Could not mark webhook email failed (%s)", type(update_exc).__name__
            )
    finally:
        try:
            await raw_bodies.delete_one(raw_filter)
        except Exception as cleanup_exc:
            logger.warning(
                "Could not remove temporary raw email body (%s)",
                type(cleanup_exc).__name__,
            )


async def _precompute_default_briefing(
    email_filter: dict[str, str],
    http_client: Any | None = None,
) -> None:
    """Cache the default-language spoken summary before exposing the email as ready."""
    emails = db.get_emails_collection()
    try:
        document = await emails.find_one(email_filter)
        if document is None or document.get("status") != "processing":
            return
        try:
            briefing = await generate_spoken_briefing(
                document,
                "en-IN",
                sarvam_client,
                http_client,
            )
            spoken_summary = prepare_spoken_summary(
                str(briefing.get("spoken_summary") or "")
            )
            if spoken_summary:
                cache_key = f"{SPOKEN_SUMMARY_VERSION}:en-IN"
                await emails.update_one(
                    email_filter,
                    {
                        "$set": {
                            f"spoken_summaries.{cache_key}": spoken_summary,
                            f"localized_briefings.{cache_key}": {
                                "action_item": briefing.get("action_item"),
                                "deadline": briefing.get("deadline"),
                            },
                        }
                    },
                )
        except Exception:
            logger.exception(
                "Could not precompute default inbox briefing email_id=%s",
                email_filter.get("id"),
            )
        await emails.update_one(email_filter, {"$set": {"status": "ready"}})
    except Exception:
        logger.exception(
            "Could not complete default inbox briefing warm-up email_id=%s",
            email_filter.get("id"),
        )


async def _reserve_webhook_email(
    *,
    email_id: str,
    session_id: str,
    user_id: str,
    message_id: str | None,
    sender: str,
    subject: str,
) -> tuple[bool, EmailRecord]:
    """Atomically reserve a session/message pair before scheduling processing."""
    collection = db.get_emails_collection()
    if message_id:
        existing = await collection.find_one(
            {"session_id": session_id, "user_id": user_id, "message_id": message_id}
        )
        if existing is not None:
            logger.info("Skipping already ingested webhook message for session %s", session_id)
            return False, EmailRecord.model_validate(existing)

    placeholder = EmailRecord(
        id=email_id,
        session_id=session_id,
        message_id=message_id,
        sender=sender,
        subject=subject,
        body_clean="",
        received_at=datetime.now(timezone.utc).isoformat(),
        bucket=TriageBucket.UNCERTAIN,
        confidence=0.0,
        summary="Processing email…",
        action_item=None,
        deadline=None,
        queue_rank=0,
        status="processing",
    )
    document = placeholder.model_dump(mode="json")
    document["user_id"] = user_id
    if message_id is None:
        document.pop("message_id", None)
    try:
        await collection.insert_one(document)
    except DuplicateKeyError:
        duplicate_filter = (
            {"session_id": session_id, "user_id": user_id, "message_id": message_id}
            if message_id
            else {"session_id": session_id, "user_id": user_id, "id": email_id}
        )
        existing = await collection.find_one(duplicate_filter)
        if existing is not None:
            logger.info("Skipping concurrent duplicate webhook for session %s", session_id)
            return False, EmailRecord.model_validate(existing)
        raise
    return True, placeholder


def _session_from_recipient(to_value: str | list[str] | None) -> str | None:
    """Extract the short session slug from an inbox forwarding address."""
    recipients = [to_value] if isinstance(to_value, str) else to_value or []
    for recipient in recipients:
        match = re.search(r"inbox-([a-z0-9][a-z0-9-]{0,63})@", recipient, re.IGNORECASE)
        if match:
            return match.group(1).lower()
    return None


async def _read_inbound_webhook_body(request: Request) -> bytes:
    """Read the request body without buffering more than the webhook size limit."""
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            declared_length = int(content_length)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid Content-Length header") from exc
        if declared_length < 0:
            raise HTTPException(status_code=400, detail="Invalid Content-Length header")
        if declared_length > MAX_INBOUND_WEBHOOK_BODY_BYTES:
            raise HTTPException(status_code=413, detail="Inbound webhook payload is too large")

    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_INBOUND_WEBHOOK_BODY_BYTES:
            raise HTTPException(status_code=413, detail="Inbound webhook payload is too large")
        body.extend(chunk)
    return bytes(body)


def _verify_inbound_webhook(request: Request, raw_body: bytes) -> None:
    """Verify Resend's Svix signature, or require explicit unsigned local opt-in."""
    expected = settings.RESEND_WEBHOOK_SECRET
    if not expected:
        if settings.ALLOW_UNSIGNED_WEBHOOKS:
            logger.warning(
                "RESEND_WEBHOOK_SECRET is not configured; accepting an unsigned inbound webhook "
                "because ALLOW_UNSIGNED_WEBHOOKS=true."
            )
            return
        logger.warning(
            "RESEND_WEBHOOK_SECRET is not configured; rejecting the inbound webhook. "
            "Set ALLOW_UNSIGNED_WEBHOOKS=true only for trusted local development."
        )
        raise HTTPException(status_code=401, detail="Inbound webhook signature is not configured")

    headers = {
        header_name: request.headers.get(header_name, "")
        for header_name in ("svix-id", "svix-timestamp", "svix-signature")
    }
    if not all(headers.values()):
        logger.warning("Resend inbound webhook is missing one or more Svix signature headers.")
        raise HTTPException(status_code=401, detail="Missing Svix webhook signature headers")

    try:
        Webhook(expected).verify(raw_body, headers)
    except (WebhookVerificationError, ValueError, TypeError) as exc:
        logger.warning("Resend inbound webhook signature verification failed.")
        raise HTTPException(status_code=401, detail="Invalid inbound webhook signature") from exc


def _fetch_resend_email(email_id: str) -> Any:
    """Fetch full received-email content through the Resend Python SDK."""
    resend.api_key = settings.RESEND_API_KEY
    response = resend.Emails.Receiving.get(email_id=email_id)
    if isinstance(response, dict):
        response = response.get("data", response)
    else:
        response = getattr(response, "data", response)
    if response is None:
        raise ValueError("Resend returned no received email")
    return response


def _received_email_field(email: Any, field: str) -> Any:
    """Read an SDK response field whether it is a mapping or typed object."""
    if isinstance(email, dict):
        return email.get(field)
    return getattr(email, field, None)


@router.post("/inbox/ingest", response_model=EmailRecord)
async def ingest_email(
    request: Request,
    sender: str | None = Query(default=None),
    subject: str | None = Query(default=None),
    session_id: str | None = Query(default=None, min_length=1),
) -> EmailRecord:
    """Ingest JSON email data, plain text, or raw `.eml` content."""
    user_id = user_id_from_request(request)
    email_data = await _extract_ingest_data(request, sender, subject)
    owned_session = session_id_from_request(request)
    requested_session = session_id or str(email_data.get("session_id") or owned_session)
    if requested_session != owned_session:
        raise HTTPException(status_code=403, detail="The requested inbox is not owned by this user")
    return await _ingest_email_data(
        email_data,
        owned_session,
        user_id,
    )


@public_router.post("/webhooks/inbound")
async def inbound_email_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    session_id: str | None = Query(default=None, min_length=1),
) -> EmailRecord | dict[str, str]:
    """Accept Resend receipt events and normalized local inbound payloads."""
    raw_body = await _read_inbound_webhook_body(request)
    _verify_inbound_webhook(request, raw_body)
    try:
        payload_data = json.loads(raw_body)
        if not isinstance(payload_data, dict):
            raise ValueError("Webhook payload must be a JSON object")
        top_level_session_id = payload_data.get("session_id")
        event_type = payload_data.get("type")
        if event_type is not None and event_type != "email.received":
            return {"status": "ignored"}
        if event_type == "email.received":
            event_data = payload_data.get("data")
            if not isinstance(event_data, dict):
                raise ValueError("Resend email.received event requires data")
            payload = EmailIngestRequest.model_validate(event_data)
        else:
            normalized_data = payload_data.get("data")
            if isinstance(normalized_data, dict):
                payload_data = normalized_data
            payload = EmailIngestRequest.model_validate(payload_data)
    except (ValueError, ValidationError) as exc:
        raise HTTPException(status_code=422, detail="Invalid inbound email JSON payload") from exc

    recipient_session = _session_from_recipient(payload.to)
    resolved_session = (
        recipient_session
        or payload.session_id
        or (top_level_session_id if isinstance(top_level_session_id, str) else None)
        or session_id
    )
    if not isinstance(resolved_session, str) or not re.fullmatch(
        r"[a-z0-9][a-z0-9-]{0,63}", resolved_session, re.IGNORECASE
    ):
        raise HTTPException(
            status_code=422,
            detail="Provide a forwarding recipient or a valid session_id",
        )
    resolved_session = resolved_session.lower()
    if recipient_session and recipient_session != resolved_session:
        return {"status": "ignored", "reason": "recipient_session_mismatch"}
    alias = await db.get_user_inboxes_collection().find_one({"session_id": resolved_session})
    if not isinstance(alias, dict) or not isinstance(alias.get("user_id"), str):
        logger.info("Ignoring inbound email for an unknown forwarding alias")
        return {"status": "ignored", "reason": "unknown_recipient"}
    user_id = alias["user_id"]
    resend_email_id = (payload.email_id or "").strip() or None
    if event_type == "email.received" and resend_email_id is None:
        raise HTTPException(status_code=422, detail="Resend event is missing email_id")

    body = None if event_type == "email.received" else next(
        (value for value in (payload.text, payload.body, payload.body_clean, payload.html) if value),
        None,
    )
    if event_type != "email.received" and body is None:
        raise HTTPException(status_code=422, detail="Inbound email requires text, body, or html")

    message_id = (
        (payload.message_id or "").strip()
        or request.headers.get("svix-id", "").strip()
        or (resend_email_id or "")
        or None
    )
    email_id = str(payload.email_id or payload.id or message_id or uuid.uuid4())
    sender = payload.from_address or payload.sender
    email_data = {
        "message_id": message_id,
        "sender": sender,
        "subject": payload.subject,
        "body": body,
        "attachment_text": payload.attachment_text,
        "received_at": payload.received_at,
    }
    email_filter = {"session_id": resolved_session, "user_id": user_id, "id": email_id}
    try:
        reserved, response_record = await _reserve_webhook_email(
            email_id=email_id,
            session_id=resolved_session,
            user_id=user_id,
            message_id=message_id,
            sender=sender,
            subject=payload.subject,
        )
    except Exception as exc:
        logger.warning("Could not reserve inbound webhook email (%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Email storage is unavailable") from exc
    if not reserved:
        return response_record

    background_tasks.add_task(
        _process_webhook_email,
        email_filter,
        email_data,
        resend_email_id,
    )
    background_tasks.add_task(
        _precompute_default_briefing,
        email_filter,
        getattr(request.app.state, "sarvam_http_client", None),
    )
    return response_record


@router.delete("/inbox/clear")
async def clear_inbox(
    request: Request,
    session_id: str | None = Query(default=None, min_length=1),
) -> dict[str, int]:
    """Delete all inbox emails and retained raw bodies for one session."""
    user_id = user_id_from_request(request)
    owned_session = session_id_from_request(request)
    if session_id and session_id != owned_session:
        raise HTTPException(status_code=403, detail="The requested inbox is not owned by this user")
    try:
        owner_filter = {"session_id": owned_session, "user_id": user_id}
        result = await db.get_emails_collection().delete_many(owner_filter)
        await db.get_raw_email_bodies_collection().delete_many(owner_filter)
        await db.get_reply_drafts_collection().delete_many(owner_filter)
        await db.get_sessions_collection().update_one(
            owner_filter,
            {
                "$set": {
                    "cursor_index": 0,
                    "flagged_ids": [],
                    "skipped_ids": [],
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }
            },
        )
    except Exception as exc:
        logger.warning("Could not clear inbox for user-scoped session (%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Inbox storage is unavailable") from exc
    return {"deleted_count": int(result.deleted_count)}


@router.post("/inbox/draft-reply")
async def draft_email_reply(
    payload: DraftReplyRequest,
    request: Request,
) -> dict[str, str]:
    """Generate a grounded reply for an email in the caller's session."""
    email_id = payload.email_id.strip()
    session_id = payload.session_id.strip()
    user_id = user_id_from_request(request)
    spoken_intent = payload.spoken_intent.strip()
    if not email_id or not session_id or not spoken_intent:
        raise HTTPException(status_code=422, detail="Email, session, and reply intent are required")
    if session_id != session_id_from_request(request):
        raise HTTPException(status_code=403, detail="The requested inbox is not owned by this user")

    try:
        document = await db.get_emails_collection().find_one(
            {"id": email_id, "session_id": session_id, "user_id": user_id}
        )
    except Exception as exc:
        logger.warning("Could not load email for reply drafting (%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Email storage is unavailable") from exc
    if document is None:
        raise HTTPException(status_code=404, detail="Email not found")
    try:
        email = EmailRecord.model_validate(document)
    except ValidationError as exc:
        logger.warning("Stored email is invalid for reply drafting")
        raise HTTPException(status_code=500, detail="Stored email record is invalid") from exc

    try:
        shared_http_client = getattr(request.app.state, "sarvam_http_client", None)
        safe_sender = sanitize_email_body(email.sender, max_chars=300)
        safe_subject = sanitize_email_body(email.subject, max_chars=300)
        safe_summary = sanitize_email_body(email.summary, max_chars=1000)
        if shared_http_client is None:
            body = await run_in_threadpool(
                sarvam_client.draft_reply_105b,
                safe_sender,
                safe_subject,
                safe_summary,
                spoken_intent,
                payload.language,
            )
        else:
            body = await sarvam_client.draft_reply_105b_async(
                safe_sender,
                safe_subject,
                safe_summary,
                spoken_intent,
                payload.language,
                shared_http_client,
            )
    except SarvamConfigurationError as exc:
        raise HTTPException(status_code=503, detail="SARVAM_API_KEY is not configured") from exc
    except SarvamAPIError as exc:
        logger.warning("Sarvam 105B reply drafting failed")
        raise HTTPException(status_code=502, detail="Reply drafting service failed") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Reply intent or language is invalid") from exc
    except Exception as exc:
        logger.warning("Sarvam reply drafting failed (%s)", type(exc).__name__)
        raise HTTPException(status_code=502, detail="Reply drafting service failed") from exc

    subject = email.subject.strip()
    reply_subject = subject if subject.casefold().startswith("re:") else f"Re: {subject}"
    return {"subject": reply_subject, "body": body, "recipient": email.sender}


@router.post("/inbox/draft-reply/undo")
async def undo_saved_reply_draft(
    payload: UndoDraftRequest,
    request: Request,
) -> dict[str, bool]:
    """Remove a voice-confirmed draft during its 10-second undo window."""
    user_id = user_id_from_request(request)
    session_id = session_id_from_request(request)
    if payload.session_id != session_id:
        raise HTTPException(status_code=403, detail="The requested inbox is not owned by this user")
    collection = db.get_reply_drafts_collection()
    draft_filter = {
        "user_id": user_id,
        "session_id": session_id,
        "email_id": payload.email_id,
    }
    draft = await collection.find_one(draft_filter)
    if draft is None:
        raise HTTPException(status_code=404, detail="Saved draft not found")
    expires_at = draft.get("undo_expires_at")
    if not isinstance(expires_at, str):
        raise HTTPException(status_code=409, detail="The undo window has expired")
    try:
        undo_deadline = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
    except ValueError as exc:
        raise HTTPException(status_code=409, detail="The undo window has expired") from exc
    if undo_deadline.tzinfo is None:
        undo_deadline = undo_deadline.replace(tzinfo=timezone.utc)
    if undo_deadline <= datetime.now(timezone.utc):
        raise HTTPException(status_code=409, detail="The undo window has expired")
    await collection.delete_one(draft_filter)
    return {"undone": True}


@router.post("/inbox/{email_id}/translate")
async def translate_email_summary(
    email_id: str,
    payload: EmailTranslationRequest,
    request: Request,
    session_id: str | None = Query(default=None, min_length=1),
) -> dict[str, str | None]:
    """Translate an email's summary and optional action item with Mayura."""
    session_id = session_id or session_id_from_request(request)
    user_id = user_id_from_request(request)
    try:
        document = await db.get_emails_collection().find_one(
            {"id": email_id, "session_id": session_id, "user_id": user_id}
        )
    except Exception as exc:
        logger.warning("Could not load email for translation (%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Email storage is unavailable") from exc
    if document is None:
        raise HTTPException(status_code=404, detail="Email not found")
    try:
        email = EmailRecord.model_validate(document)
    except ValidationError as exc:
        logger.warning("Stored email is invalid for translation")
        raise HTTPException(status_code=500, detail="Stored email record is invalid") from exc

    source_summary = await ensure_spoken_summary(document, sarvam_client)
    try:
        translated_summary = await run_in_threadpool(
            sarvam_client.translate_text,
            source_summary,
            payload.target_language_code,
        )
        translated_summary = prepare_spoken_summary(translated_summary) or source_summary
        translated_action_item = None
        if email.action_item:
            translated_action_item = await run_in_threadpool(
                sarvam_client.translate_text,
                email.action_item,
                payload.target_language_code,
            )
    except SarvamConfigurationError as exc:
        raise HTTPException(status_code=503, detail="SARVAM_API_KEY is not configured") from exc
    except SarvamAPIError as exc:
        logger.warning("Sarvam Mayura translation failed")
        raise HTTPException(status_code=502, detail="Translation service failed") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Email text cannot be translated") from exc
    except Exception as exc:
        logger.warning("Sarvam Mayura translation failed (%s)", type(exc).__name__)
        raise HTTPException(status_code=502, detail="Translation service failed") from exc

    translations = document.get("translations")
    updated_translations = dict(translations) if isinstance(translations, dict) else {}
    updated_translations[payload.target_language_code] = translated_summary
    await db.get_emails_collection().update_one(
        {"id": email.id, "session_id": email.session_id, "user_id": user_id},
        {"$set": {"translations": updated_translations}},
    )

    return {
        "email_id": email.id,
        "target_language_code": payload.target_language_code,
        "summary": translated_summary,
        "action_item": translated_action_item,
    }


@router.post("/inbox/{email_id}/briefing")
async def localize_email_briefing(
    email_id: str,
    payload: BriefingLanguageRequest,
    request: Request,
    session_id: str | None = Query(default=None, min_length=1),
    language: str | None = Query(default=None, min_length=2, max_length=12),
    voice_vibe: str | None = Query(default=None, max_length=32),
) -> dict[str, str | None]:
    """Translate the complete email, then create its short localized 105B briefing."""
    session_id = session_id or session_id_from_request(request)
    user_id = user_id_from_request(request)
    try:
        document = await db.get_emails_collection().find_one(
            {"id": email_id, "session_id": session_id, "user_id": user_id}
        )
    except Exception as exc:
        logger.warning("Could not load email for briefing (%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Email storage is unavailable") from exc
    if document is None:
        raise HTTPException(status_code=404, detail="Email not found")
    try:
        email = EmailRecord.model_validate(document)
    except ValidationError as exc:
        logger.warning("Stored email is invalid for briefing")
        raise HTTPException(status_code=500, detail="Stored email record is invalid") from exc

    try:
        summary = await generate_spoken_briefing(
            document,
            language or payload.language,
            sarvam_client,
            getattr(request.app.state, "sarvam_http_client", None),
            voice_vibe=voice_vibe or payload.voice_vibe,
        )
    except SarvamConfigurationError as exc:
        raise HTTPException(status_code=503, detail="SARVAM_API_KEY is not configured") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Unsupported briefing language") from exc
    except SarvamAPIError as exc:
        logger.exception("Briefing step Sarvam 105B failed")
        raise HTTPException(status_code=502, detail="Briefing service failed") from exc
    except Exception as exc:
        logger.exception("Localized briefing preparation failed")
        raise HTTPException(status_code=502, detail="Briefing service failed") from exc

    spoken_summary = prepare_spoken_summary(str(summary.get("spoken_summary") or ""))
    if not spoken_summary:
        spoken_summary = fallback_spoken_summary(
            email.sender,
            email.subject,
            str(document.get("body_clean") or ""),
        )

    return {
        "email_id": email.id,
        "target_language_code": language or payload.language,
        "summary": spoken_summary,
        "action_item": summary.get("action_item"),
        "deadline": summary.get("deadline"),
        "voice_vibe": normalize_voice_vibe(voice_vibe or payload.voice_vibe),
    }


@router.get("/inbox/briefing")
async def get_inbox_briefing(
    request: Request,
    session_id: str | None = Query(default=None, min_length=1),
    language: str = Query(default="en-IN", min_length=2, max_length=12),
    lang: str | None = Query(default=None, min_length=2, max_length=12),
    voice_vibe: str = Query(default="executive", max_length=32),
) -> dict[str, str | int]:
    """Return a session's briefing in the requested language, including an empty fallback."""
    session_id = session_id or session_id_from_request(request)
    user_id = user_id_from_request(request)
    try:
        documents = await list_email_documents(session_id, user_id)
    except Exception as exc:
        logger.warning("Could not load inbox briefing (%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Email storage is unavailable") from exc

    ready_documents = [
        document
        for document in documents
        if EmailRecord.model_validate(document).status == "ready"
    ]
    if not ready_documents:
        summary = "Your inbox is clear. No emails are ready for a briefing yet."
    else:
        requested_language = lang or language
        try:
            localized_summaries = [
                await generate_spoken_briefing(
                    document,
                    requested_language,
                    sarvam_client,
                    getattr(request.app.state, "sarvam_http_client", None),
                    voice_vibe=voice_vibe,
                )
                for document in ready_documents[:5]
            ]
        except SarvamConfigurationError as exc:
            raise HTTPException(status_code=503, detail="SARVAM_API_KEY is not configured") from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="Unsupported briefing language") from exc
        except SarvamAPIError as exc:
            logger.exception("Inbox briefing step Sarvam 105B failed")
            raise HTTPException(status_code=502, detail="Briefing service failed") from exc
        except Exception as exc:
            logger.exception("Inbox briefing preparation failed")
            raise HTTPException(status_code=502, detail="Briefing service failed") from exc
        summary_parts = [
            str(localized.get("spoken_summary") or record.subject.strip() or "An email needs your attention.")
            for record, localized in zip(ready_documents[:5], localized_summaries, strict=True)
        ]
        count_phrase = (
            "1 email is ready for your briefing."
            if len(ready_documents) == 1
            else f"{len(ready_documents)} emails are ready for your briefing."
        )
        summary = count_phrase + " " + " ".join(
            part if part.endswith((".", "!", "?")) else f"{part}."
            for part in summary_parts
        )
        if len(ready_documents) > len(summary_parts):
            summary += f" And {len(ready_documents) - len(summary_parts)} more."

    return {
        "session_id": session_id,
        "summary": summary,
        "email_count": len(ready_documents),
    }


@router.get("/inbox/queue")
async def get_inbox_queue(
    request: Request,
    session_id: str | None = Query(default=None, min_length=1),
) -> dict[str, Any]:
    """Return emails grouped by triage bucket and this session's cursor state."""
    session_id = session_id or session_id_from_request(request)
    user_id = user_id_from_request(request)
    session: PlaybackSession = await get_or_create_session(session_id, user_id)
    documents = await list_email_documents(session_id, user_id)
    documents_by_id = {str(document.get("id") or ""): document for document in documents}
    records = await list_email_records(session_id, user_id)
    groups = {bucket.value: [] for bucket in TriageBucket}
    for record in records:
        document = documents_by_id.get(record.id, {})
        groups[record.bucket.value].append({
            **record.model_dump(mode="json"),
            "is_new": is_email_new_since(document, session.last_briefed_at),
        })

    current_email_id = None
    if 0 <= session.cursor_index < len(records):
        current_email_id = records[session.cursor_index].id
    return {
        "groups": groups,
        "session": session,
        "inbound_email_domain": settings.INBOUND_EMAIL_DOMAIN,
        "cursor": {
            "cursor_index": session.cursor_index,
            "current_email_id": current_email_id,
        },
    }


@router.post("/inbox/briefing/started")
async def start_inbox_briefing(
    request: Request,
    session_id: str | None = Query(default=None, min_length=1),
) -> dict[str, str]:
    """Record that this session has started a full or delta voice briefing."""
    session_id = session_id or session_id_from_request(request)
    user_id = user_id_from_request(request)
    return {
        "session_id": session_id,
        "last_briefed_at": await mark_session_briefed(session_id, user_id),
    }


@router.post("/session/flag/{email_id}")
async def flag_email(
    email_id: str,
    request: Request,
    session_id: str | None = Query(default=None, min_length=1),
) -> dict[str, EmailRecord | PlaybackSession]:
    """Toggle an email's flagged state for the requested playback session."""
    session_id = session_id or session_id_from_request(request)
    user_id = user_id_from_request(request)
    result = await toggle_email_flag(email_id, session_id, user_id)
    if result is None:
        raise HTTPException(status_code=404, detail="Email not found")
    email, session = result
    return {"email": email, "session": session}


@router.post("/inbox/{email_id}/archive")
async def archive_email(
    email_id: str,
    request: Request,
    session_id: str | None = Query(default=None, min_length=1),
) -> dict[str, Any]:
    """Persistently archive one email belonging to the caller's inbox."""
    owned_session = session_id_from_request(request)
    if session_id and session_id != owned_session:
        raise HTTPException(status_code=403, detail="The requested inbox is not owned by this user")
    user_id = user_id_from_request(request)
    email_filter = {"id": email_id, "session_id": owned_session, "user_id": user_id}
    archived_at = datetime.now(timezone.utc).isoformat()
    try:
        emails = db.get_emails_collection()
        if await emails.find_one(email_filter) is None:
            raise HTTPException(status_code=404, detail="Email not found")
        await emails.update_one(
            email_filter,
            {"$set": {"is_archived": True, "archived_at": archived_at}},
        )
        document = await emails.find_one(email_filter)
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning("Could not archive email (%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Email storage is unavailable") from exc
    if document is None or document.get("is_archived") is not True:
        raise HTTPException(status_code=503, detail="Email archive could not be confirmed")
    return {"email_id": email_id, "is_archived": True, "archived_at": archived_at}