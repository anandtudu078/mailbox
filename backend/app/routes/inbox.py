"""Inbox ingestion, queue, and flagging endpoints."""

import json
import logging
import uuid
from datetime import datetime, timezone
from email import policy
from email.header import decode_header, make_header
from email.parser import BytesParser
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, ValidationError

from .. import db
from ..config import settings
from ..models import EmailRecord, PlaybackSession, TriageBucket
from ..services.sanitizer import sanitize_email_body
from ..services.sarvam_client import (
    SarvamAPIError,
    SarvamClient,
    SarvamConfigurationError,
)
from ..services.triage import assign_bucket, bucket_priority_rank
from .common import get_or_create_session, list_email_records, toggle_email_flag


logger = logging.getLogger(__name__)
router = APIRouter()
sarvam_client = SarvamClient()
_DEMO_EMAILS_PATH = Path(__file__).resolve().parents[2] / "data" / "demo_emails.json"


class EmailIngestRequest(BaseModel):
    """Optional JSON shape accepted by the raw-email ingestion endpoint."""

    model_config = ConfigDict(extra="ignore")

    id: str | None = None
    sender: str = "Unknown sender"
    subject: str = "No subject"
    body: str | None = None
    body_clean: str | None = None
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


async def _classify_and_summarize(
    *,
    email_id: str,
    sender: str,
    subject: str,
    raw_body: str,
    received_at: str,
    queue_rank: int = 0,
) -> EmailRecord:
    """Run the shared sanitation, classification, and summary pipeline."""
    body_clean = sanitize_email_body(raw_body)
    probabilities = await run_in_threadpool(
        sarvam_client.classify_email_prism,
        sender,
        subject,
        body_clean,
    )
    bucket = assign_bucket(
        probabilities["p_urgent"],
        probabilities["p_noise"],
        probabilities["confidence"],
        settings,
    )
    summary = await run_in_threadpool(
        sarvam_client.summarize_email_105b,
        sender,
        subject,
        body_clean,
    )
    return EmailRecord(
        id=email_id,
        sender=sender,
        subject=subject,
        body_clean=body_clean,
        received_at=received_at,
        bucket=bucket,
        confidence=probabilities["confidence"],
        summary=summary.get("summary") or subject or "No summary is available.",
        action_item=summary.get("action_item"),
        deadline=summary.get("deadline"),
        queue_rank=queue_rank,
    )


async def _store_email(record: EmailRecord) -> None:
    """Upsert an email record by its stable public identifier."""
    await db.get_emails_collection().replace_one(
        {"id": record.id},
        record.model_dump(mode="json"),
        upsert=True,
    )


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
        "sender": _header_text(message.get("From")) or "Unknown sender",
        "subject": _header_text(message.get("Subject")) or "No subject",
        "body": _email_body(message),
        "received_at": received_at,
    }


async def _extract_ingest_data(
    request: Request,
    sender_override: str | None,
    subject_override: str | None,
) -> dict[str, str | None]:
    """Accept JSON, a raw body, or an RFC 5322 `.eml` request body."""
    raw_bytes = await request.body()
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="Email content is required")

    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type == "application/json" or content_type.endswith("+json"):
        try:
            payload = EmailIngestRequest.model_validate(json.loads(raw_bytes))
        except (json.JSONDecodeError, UnicodeDecodeError, ValidationError) as exc:
            raise HTTPException(status_code=422, detail="Invalid email JSON payload") from exc
        body = payload.body if payload.body is not None else payload.body_clean
        if body is None:
            raise HTTPException(status_code=422, detail="JSON email payload requires body or body_clean")
        return {
            "id": payload.id,
            "sender": sender_override or payload.sender,
            "subject": subject_override or payload.subject,
            "body": body,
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
        return parsed

    return {
        "id": None,
        "sender": sender_override or "Unknown sender",
        "subject": subject_override or "No subject",
        "body": raw_bytes.decode("utf-8", errors="replace"),
        "received_at": None,
    }


@router.post("/inbox/demo")
async def load_demo_inbox() -> dict[str, Any]:
    """Classify, summarize, and persist the bundled demo messages."""
    try:
        raw_emails = json.loads(_DEMO_EMAILS_PATH.read_text(encoding="utf-8"))
        if not isinstance(raw_emails, list):
            raise ValueError("Demo email data must be a JSON list")
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        logger.exception("Could not load demo email fixture")
        raise HTTPException(status_code=500, detail="Demo email fixture is unavailable") from exc

    records: list[EmailRecord] = []
    for item in raw_emails:
        if not isinstance(item, dict):
            continue
        record = await _classify_and_summarize(
            email_id=str(item.get("id") or uuid.uuid4()),
            sender=str(item.get("sender") or "Unknown sender"),
            subject=str(item.get("subject") or "No subject"),
            raw_body=str(item.get("body_clean") or item.get("body") or ""),
            received_at=str(item.get("received_at") or datetime.now(timezone.utc).isoformat()),
        )
        records.append(record)

    # Rank within each bucket; the response and queue endpoint order buckets explicitly.
    bucket_positions = {bucket: 0 for bucket in TriageBucket}
    ranked_records: list[EmailRecord] = []
    for record in sorted(records, key=lambda email: bucket_priority_rank(email.bucket)):
        bucket_positions[record.bucket] += 1
        ranked = record.model_copy(update={"queue_rank": bucket_positions[record.bucket]})
        await _store_email(ranked)
        ranked_records.append(ranked)

    counts = {bucket.value: 0 for bucket in TriageBucket}
    for record in ranked_records:
        counts[record.bucket.value] += 1
    return {"counts": counts, "queue": ranked_records}


@router.post("/inbox/ingest", response_model=EmailRecord)
async def ingest_email(
    request: Request,
    sender: str | None = Query(default=None),
    subject: str | None = Query(default=None),
) -> EmailRecord:
    """Ingest JSON email data, plain text, or raw `.eml` content."""
    email_data = await _extract_ingest_data(request, sender, subject)
    email_id = str(email_data.get("id") or uuid.uuid4())
    received_at = str(email_data.get("received_at") or datetime.now(timezone.utc).isoformat())
    bucket_guess = await _classify_and_summarize(
        email_id=email_id,
        sender=str(email_data.get("sender") or "Unknown sender"),
        subject=str(email_data.get("subject") or "No subject"),
        raw_body=str(email_data.get("body") or ""),
        received_at=received_at,
    )
    collection = db.get_emails_collection()
    queue_rank = await collection.count_documents(
        {"bucket": bucket_guess.bucket.value, "id": {"$ne": bucket_guess.id}}
    ) + 1
    record = bucket_guess.model_copy(update={"queue_rank": queue_rank})
    await _store_email(record)
    return record


@router.post("/inbox/{email_id}/translate")
async def translate_email_summary(
    email_id: str,
    payload: EmailTranslationRequest,
) -> dict[str, str | None]:
    """Translate an email's summary and optional action item with Mayura."""
    try:
        document = await db.get_emails_collection().find_one({"id": email_id})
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

    try:
        translated_summary = await run_in_threadpool(
            sarvam_client.translate_text,
            email.summary,
            payload.target_language_code,
        )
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

    return {
        "email_id": email.id,
        "target_language_code": payload.target_language_code,
        "summary": translated_summary,
        "action_item": translated_action_item,
    }


@router.get("/inbox/queue")
async def get_inbox_queue(
    session_id: str = Query(default="default", min_length=1),
) -> dict[str, Any]:
    """Return emails grouped by triage bucket and this session's cursor state."""
    session: PlaybackSession = await get_or_create_session(session_id)
    records = await list_email_records()
    groups = {bucket.value: [] for bucket in TriageBucket}
    for record in records:
        groups[record.bucket.value].append(record)

    current_email_id = None
    if 0 <= session.cursor_index < len(records):
        current_email_id = records[session.cursor_index].id
    return {
        "groups": groups,
        "session": session,
        "cursor": {
            "cursor_index": session.cursor_index,
            "current_email_id": current_email_id,
        },
    }


@router.post("/session/flag/{email_id}")
async def flag_email(
    email_id: str,
    session_id: str = Query(default="default", min_length=1),
) -> dict[str, EmailRecord | PlaybackSession]:
    """Toggle an email's flagged state for the requested playback session."""
    result = await toggle_email_flag(email_id, session_id)
    if result is None:
        raise HTTPException(status_code=404, detail="Email not found")
    email, session = result
    return {"email": email, "session": session}