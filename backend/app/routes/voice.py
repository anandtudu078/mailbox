"""Speech playback and voice-command endpoints."""

import asyncio
import base64
import binascii
import hashlib
import json
import logging
import re
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Any, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field, ValidationError
from starlette.responses import StreamingResponse

from .. import db
from ..auth import require_authenticated_user, session_id_from_request, user_id_from_request
from ..config import settings
from ..models import EmailRecord, PlaybackSession
from ..services.sanitizer import sanitize_email_body
from ..services.sarvam_client import (
    SarvamAPIError,
    SarvamClient,
    SarvamConfigurationError,
    SPOKEN_SUMMARY_VERSION,
    _summary_matches_language,
    _voice_action_fallback,
    add_briefing_transition,
    normalize_full_email_text,
    normalize_spoken_text,
    normalize_summary_language,
    normalize_voice_vibe,
    prepare_spoken_summary,
    reconcile_spoken_currency_amounts,
    _split_text_into_bulbul_sentences,
    _provider_status_code,
    _voice_diagnostic_code,
)
from .common import (
    _provider_response_body,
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
sarvam_client = SarvamClient()
_AUDIO_CACHE_VERSION = f"{SPOKEN_SUMMARY_VERSION}_bulbul_v4_flash_sentence_stream"
_MAX_AUDIO_BYTES = 10 * 1024 * 1024
_MIN_STT_CONFIDENCE = 0.35
_AUDIO_FILE_EXTENSIONS = {
    ".aac",
    ".aiff",
    ".amr",
    ".flac",
    ".m4a",
    ".mp3",
    ".mp4",
    ".ogg",
    ".opus",
    ".wav",
    ".webm",
    ".wma",
}
_MAX_COMMAND_JSON_BYTES = 64 * 1024
_INBOX_TIMEZONE = ZoneInfo("Asia/Kolkata")
_VOICE_CUES = {
    "acknowledgement": {"en-IN": "Yes, go ahead.", "hi-IN": "जी, बताइए।"},
    "full-mail-prompt": {"en-IN": "Would you like the full email?", "hi-IN": "क्या आप पूरा ईमेल सुनना चाहेंगे?"},
    "next-mail-prompt": {"en-IN": "Moving to the next email.", "hi-IN": "अब अगला ईमेल सुनते हैं।"},
    "paused": {"en-IN": "Paused.", "hi-IN": "रोक दिया।"},
    "skip-noise": {"en-IN": "Skipping a promotional email.", "hi-IN": "प्रचार वाला ईमेल छोड़ रहा हूँ।"},
}
_VOICE_CUE_AUDIO_CACHE: dict[tuple[str, str, str, str, str], bytes] = {}


def _voice_request_id(request: Request) -> str:
    return str(getattr(request.state, "voice_request_id", "not-set"))


def _diagnostic_status(diagnostic_code: str | None) -> int | None:
    return {
        "SARVAM_RATE_LIMITED": 429,
        "SARVAM_UNAVAILABLE": 503,
        "SARVAM_TIMEOUT": 504,
        "SARVAM_NOT_CONFIGURED": 503,
        "SARVAM_INVALID_JSON": 502,
    }.get(diagnostic_code or "")


def _unpack_transcription_result(result: Any) -> tuple[str, float | None]:
    if isinstance(result, tuple) and len(result) == 2:
        text, confidence = result
        return str(text or ""), confidence if isinstance(confidence, (int, float)) else None
    return str(result or ""), None


async def _localize_voice_reply(
    text: str,
    language: str,
    http_client: Any,
    fallback: str,
) -> str:
    """Keep deterministic route replies in the selected narration language."""
    if language == "en-IN":
        return text
    if http_client is None:
        return fallback
    try:
        translated = await sarvam_client.translate_text_async(text, language, http_client)
    except Exception:
        logger.exception("Voice reply translation failed language=%s", language)
        return fallback
    clean_text = normalize_spoken_text(translated)
    if not clean_text or not _summary_matches_language(clean_text, language):
        return fallback
    return clean_text


class PendingVoiceDraft(BaseModel):
    """Unconfirmed reply draft carried across voice-command turns."""

    email_id: str = Field(min_length=1, max_length=512)
    body: str = Field(min_length=1, max_length=10000)


class VoiceAgentCommandRequest(BaseModel):
    """Browser-recognized transcript routed through the Sarvam voice agent."""

    session_id: str = Field(min_length=1, max_length=64)
    transcript: str = Field(min_length=1, max_length=2000)
    language: str = Field(default="en-IN", min_length=2, max_length=12)
    voice_vibe: str = Field(default="executive", max_length=32)
    active_email_id: str | None = Field(default=None, max_length=512)
    pending_draft: PendingVoiceDraft | None = None
    briefing_followup: bool = False
    last_prompt_type: Literal["awaiting_command"] | None = None


class VoiceSpeechRequest(BaseModel):
    """Session-scoped dynamic speech rendered with the canonical Bulbul voice."""

    session_id: str = Field(min_length=1, max_length=64)
    text: str = Field(min_length=1, max_length=2500)
    language: str = Field(default="en-IN", min_length=2, max_length=12)
    voice_vibe: str = Field(default="executive", max_length=32)
    priority: str = Field(default="FYI", max_length=32)


def _parse_intent(transcript: str) -> str:
    """Map a short spoken command to one of the supported playback intents."""
    text = " ".join(transcript.casefold().split())
    patterns = (
        ("previous", r"\b(previous|prev|back|go back|earlier)\b"),
        ("repeat", r"\b(repeat|again|replay)\b"),
        ("summarize", r"\b(summarize|summary|sum up|recap)\b"),
        ("stop", r"\b(stop|pause|end playback)\b"),
        ("skip", r"\b(skip|pass)\b"),
        ("flag", r"\b(flag|mark important|save this)\b"),
        ("next", r"\b(next|continue|move on)\b"),
    )
    for intent, pattern in patterns:
        if re.search(pattern, text):
            return intent
    return "unknown"


def _spoken_details(email: EmailRecord) -> str:
    """Return the stored short summary for legacy audio-command responses."""
    summary = normalize_spoken_text(prepare_spoken_summary(email.summary))
    return summary or f"An update from {email.sender}."


def _fast_voice_action(payload: VoiceAgentCommandRequest) -> str | None:
    """Resolve only unambiguous exact playback commands without an LLM call."""
    normalized = " ".join(
        re.sub(
            r"[^\w\s\u0900-\u097f]",
            " ",
            unicodedata.normalize("NFKC", payload.transcript).casefold(),
        ).split()
    )
    normalized = re.sub(r"\bestede\b", "instead", normalized)
    if normalized in {"stop", "pause", "hold on", "end playback", "रुको", "रुकें", "रोकें", "बंद करो"}:
        return "stop"
    if normalized in {
        "next",
        "skip",
        "next mail",
        "next email",
        "next one",
        "move to the next one",
        "move to next one",
        "move to the next email",
        "move to next email",
        "go to the next one",
        "go next",
        "move on",
        "continue",
        "अगला",
        "अगली",
        "अगला ईमेल",
        "अगली ईमेल",
        "आगे",
        "आगे बढ़ो",
    }:
        return "next_email"
    if payload.pending_draft is not None:
        return None
    if normalized in {"draft", "draft reply", "reply", "compose reply"}:
        return "open_reply_composer"
    if (
        payload.active_email_id
        and (payload.briefing_followup or payload.last_prompt_type == "awaiting_command")
        and normalized in {"yes", "yeah", "yep", "sure", "okay", "ok", "haan", "ha", "ji", "हाँ"}
    ):
        return "read_full"
    if normalized in {"repeat", "say that again", "again", "replay", "दोबारा", "फिर से", "फिर से सुनाओ"}:
        return "repeat"
    explicit_full_mail_request = normalized in {
        "full",
        "full email",
        "read full",
        "read the full mail",
        "read full mail",
        "read the full email",
        "read full email",
        "read the whole mail",
        "read whole mail",
        "read the entire mail",
        "read entire mail",
        "read the full mail instead",
        "read full mail instead",
        "read it instead",
        "yes read it instead",
        "yes read it",
        "read it",
        "read more",
        "yes read the full email",
        "yes read full email",
        "yeah read the full email",
        "yep read the full email",
        "sure read the full email",
        "okay read it",
        "ok read it",
        "please read it",
        "haan padho",
        "poora padho",
        "pura padho",
        "full padho",
        "पूरा पढ़ो",
        "पूरा",
        "पूरा ईमेल",
        "पूरा मेल",
        "पूरा ईमेल पढ़ो",
        "पूरा मेल पढ़ो",
    }
    if explicit_full_mail_request:
        return "read_full"
    return None


def _audio_cache_key(email_id: str, language: str, speech_text: str) -> str:
    """Version the summary voice so old cached clips cannot shadow new briefings."""
    digest = hashlib.sha256()
    for value in (email_id, language, speech_text):
        encoded = value.encode("utf-8")
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
    return f"{_AUDIO_CACHE_VERSION}_{digest.hexdigest()}"


def _audio_response(email_id: str, audio: bytes, media_type: str = "audio/wav") -> Response:
    """Return synthesized audio with a safe inline filename and content type."""
    safe_id = re.sub(r"[^A-Za-z0-9_-]", "_", email_id)
    return Response(
        content=audio,
        media_type=media_type,
        headers={
            "Content-Disposition": f'inline; filename="email-{safe_id}.{"mp3" if media_type == "audio/mpeg" else "wav"}"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


def _current_email(records: list[EmailRecord], cursor_index: int) -> EmailRecord | None:
    if 0 <= cursor_index < len(records):
        return records[cursor_index]
    return None


async def _save_cursor(
    session_id: str,
    user_id: str,
    cursor_index: int,
    skipped_email_id: str | None = None,
) -> PlaybackSession:
    """Persist updated playback position and optional skipped-email state."""
    update: dict[str, Any] = {
        "$set": {
            "cursor_index": cursor_index,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
    }
    if skipped_email_id:
        update["$addToSet"] = {"skipped_ids": skipped_email_id}
    collection = db.get_sessions_collection()
    owner_filter = {"session_id": session_id, "user_id": user_id}
    await collection.update_one(owner_filter, update)
    document = await collection.find_one(owner_filter)
    if document is None:
        raise RuntimeError(f"Playback session {session_id!r} could not be updated")
    return PlaybackSession.model_validate(document)


def _voice_agent_email_metadata(document: dict[str, Any]) -> dict[str, Any]:
    """Keep the command router context limited to concise inbox metadata."""
    return {
        "id": str(document.get("id") or ""),
        "sender": sanitize_email_body(str(document.get("sender") or "Unknown sender"), max_chars=300),
        "subject": sanitize_email_body(str(document.get("subject") or "No subject"), max_chars=300),
        "priority": str(document.get("bucket") or "FYI"),
        "is_read": bool(document.get("is_read", False)),
        "created_at": str(document.get("created_at") or document.get("received_at") or ""),
        "summary": sanitize_email_body(
            str(document.get("spoken_summary") or document.get("summary") or ""),
            max_chars=500,
        ),
    }


def _voice_agent_active_email_context(document: dict[str, Any]) -> dict[str, Any]:
    """Build full, session-scoped context for active-email follow-up questions."""
    body = sanitize_email_body(str(document.get("body_clean") or ""), max_chars=6000)
    amounts = list(dict.fromkeys(re.findall(
        r"(?:₹|\bINR\b|\bRs\.?\s*|\$|\bUSD\b)\s*[\d,]+(?:\.\d{1,2})?",
        body,
        flags=re.IGNORECASE,
    )))
    due_phrases = list(dict.fromkeys(re.findall(
        r"\b(?:due|deadline|by|before|until|submit(?:ted)? by)\s+[^\n.;]{1,80}",
        body,
        flags=re.IGNORECASE,
    )))
    email_addresses = list(dict.fromkeys(re.findall(
        r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b",
        body,
        flags=re.IGNORECASE,
    )))
    stored_entities = document.get("extracted_entities")
    extracted_entities = stored_entities if isinstance(stored_entities, (dict, list)) else {
        "amounts": amounts,
        "email_addresses": email_addresses,
    }
    stored_due_dates = document.get("due_dates")
    due_dates = list(dict.fromkeys(
        ([str(document.get("deadline"))] if document.get("deadline") else [])
        + (stored_due_dates if isinstance(stored_due_dates, list) else [])
        + due_phrases
    ))
    priority = str(document.get("bucket") or "FYI")
    confidence = float(document.get("confidence") or 0.0)
    priority_reason = document.get("priority_reason") or (
        f"No explicit rationale was stored; the Prism bucket is {priority} "
        f"with {confidence:.0%} confidence. Ground any explanation in the email content."
    )
    return {
        "id": str(document.get("id") or ""),
        "sender": sanitize_email_body(str(document.get("sender") or "Unknown sender"), max_chars=300),
        "subject": sanitize_email_body(str(document.get("subject") or "No subject"), max_chars=300),
        "body_clean": body,
        "priority": priority,
        "confidence": confidence,
        "action_item": document.get("action_item"),
        "deadline": document.get("deadline"),
        "extracted_entities": extracted_entities,
        "due_dates": due_dates,
        "priority_reason": priority_reason,
        "received_at": str(document.get("received_at") or document.get("created_at") or ""),
    }


def _received_today_in_india(metadata: list[dict[str, Any]]) -> int:
    """Count records received on today's India-local date."""
    today = datetime.now(_INBOX_TIMEZONE).date()
    count = 0
    for email in metadata:
        value = email.get("created_at")
        if not isinstance(value, str) or not value:
            continue
        try:
            received_at = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            continue
        if received_at.tzinfo is None:
            received_at = received_at.replace(tzinfo=timezone.utc)
        if received_at.astimezone(_INBOX_TIMEZONE).date() == today:
            count += 1
    return count


async def _route_voice_agent_command(
    payload: VoiceAgentCommandRequest,
    request: Request,
) -> dict[str, Any]:
    """Route a browser transcript using only the caller's session inbox."""
    session_id = payload.session_id.strip()
    user_id = user_id_from_request(request)
    transcript = payload.transcript.strip()
    if not session_id or not transcript:
        raise HTTPException(status_code=422, detail="Provide a non-empty session_id and transcript")
    try:
        normalized_language = normalize_summary_language(payload.language)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Unsupported voice language") from exc
    if session_id != session_id_from_request(request):
        raise HTTPException(status_code=403, detail="The requested inbox is not owned by this user")
    fast_action = _fast_voice_action(payload)
    if fast_action == "stop":
        return {
            "action": "stop",
            "email_ids": [],
            "draft_body": None,
            "language": None,
            "spoken_reply": "",
            "transcript": transcript,
            "session_id": session_id,
        }
    session = await get_or_create_session(session_id, user_id)
    documents = await list_email_documents(session_id, user_id)
    new_documents = [
        document
        for document in documents
        if is_email_new_since(document, session.last_briefed_at)
    ]
    delta_documents = [
        document
        for document in new_documents
        if document.get("status", "ready") == "ready"
    ]
    metadata = [
        {
            **_voice_agent_email_metadata(document),
            "is_new": is_email_new_since(document, session.last_briefed_at),
        }
        for document in documents
    ]
    email_collection = db.get_emails_collection()
    pending_draft = None
    pending_document = None
    if payload.pending_draft is not None:
        pending_email_id = payload.pending_draft.email_id.strip()
        pending_body = payload.pending_draft.body.strip()
        if not pending_email_id or not pending_body:
            raise HTTPException(status_code=422, detail="Pending draft email and body are required")
        pending_document = await email_collection.find_one({
            "session_id": session_id,
            "user_id": user_id,
            "id": pending_email_id,
        })
        if pending_document is None:
            raise HTTPException(status_code=404, detail="Pending draft email not found")
        pending_draft = {"email_id": pending_email_id, "body": pending_body}
    # While a draft is awaiting confirmation, route follow-ups against its
    # owning email even if the UI's active selection changed in the meantime.
    active_email_id = (
        pending_draft["email_id"]
        if pending_draft
        else (payload.active_email_id.strip() if payload.active_email_id else None)
    )
    active_document = None
    if active_email_id:
        active_document = pending_document or await email_collection.find_one({
            "session_id": session_id,
            "user_id": user_id,
            "id": active_email_id,
        })
        if active_document is None:
            raise HTTPException(status_code=404, detail="Active email not found")
    active_context = _voice_agent_active_email_context(active_document) if active_document else None
    shared_http_client = getattr(request.app.state, "sarvam_http_client", None)
    normalized_vibe = normalize_voice_vibe(payload.voice_vibe)
    vibe_options = {"voice_vibe": normalized_vibe} if normalized_vibe != "executive" else {}
    prompt_options = (
        {"last_prompt_type": payload.last_prompt_type}
        if payload.last_prompt_type is not None
        else {}
    )
    if fast_action:
        routed = {
            "action": fast_action,
            "email_ids": [active_email_id]
            if fast_action in {"read_full", "repeat", "open_reply_composer"} and active_email_id
            else [],
            "draft_body": None,
            "language": None,
            "spoken_reply": "",
        }
    else:
        llm_started = time.perf_counter()
        if shared_http_client is None:
            routed = await run_in_threadpool(
                sarvam_client.route_voice_command,
                transcript,
                normalized_language,
                metadata,
                _received_today_in_india(metadata),
                active_email_id,
                active_context,
                pending_draft,
                delta_emails=len(delta_documents),
                last_briefed_at=session.last_briefed_at,
                request_id=_voice_request_id(request),
                **prompt_options,
                **vibe_options,
            )
        else:
            routed = await sarvam_client.route_voice_command_async(
                transcript,
                normalized_language,
                metadata,
                _received_today_in_india(metadata),
                shared_http_client,
                active_email_id,
                active_context,
                pending_draft,
                delta_emails=len(delta_documents),
                last_briefed_at=session.last_briefed_at,
                request_id=_voice_request_id(request),
                **prompt_options,
                **vibe_options,
            )
        diagnostic_code = routed.get("diagnostic_code")
        upstream_status_code = routed.get("_upstream_status_code")
        upstream_error_body = routed.get("_upstream_error_body")
        logger.log(
            logging.WARNING if diagnostic_code else logging.INFO,
            "voice upstream request_id=%s turn_id=%s stage=agent locale=%s upstream_status=%s elapsed_ms=%d diagnostic_code=%s response_body=%s",
            _voice_request_id(request),
            request.headers.get("x-voice-turn-id", "unknown")[:64],
            normalized_language,
            upstream_status_code or _diagnostic_status(diagnostic_code) or (200 if not diagnostic_code else "unknown"),
            int((time.perf_counter() - llm_started) * 1000),
            diagnostic_code or "none",
            str(upstream_error_body)[:1000] if upstream_error_body else "<none>",
        )
        if not settings.DIAGNOSTICS_ENABLED:
            routed.pop("diagnostic_code", None)
        routed.pop("_upstream_status_code", None)
        routed.pop("_upstream_error_body", None)
    is_delta_request = _is_delta_briefing_request(transcript)
    if is_delta_request and not delta_documents:
        english_reply = "You're all caught up—no new urgent emails since your last briefing."
        routed = {
            "action": "speak_reply",
            "email_ids": [],
            "draft_body": None,
            "language": None,
            "spoken_reply": english_reply,
        }
    elif is_delta_request:
        count = len(delta_documents)
        if session.last_briefed_at:
            spoken_reply = (
                f"{count} new email since your last check-in."
                if count == 1
                else f"{count} new emails since your last check-in."
            )
        else:
            spoken_reply = (
                "1 email is ready for your first briefing."
                if count == 1
                else f"{count} emails are ready for your first briefing."
            )
        urgent_count = sum(
            str(document.get("bucket") or "").upper() == "URGENT"
            for document in delta_documents
        )
        if urgent_count:
            spoken_reply += (
                " One needs your attention."
                if urgent_count == 1
                else f" {urgent_count} need your attention."
            )
        if session.last_briefed_at:
            hindi_reply = f"पिछले अपडेट के बाद {count} नए ईमेल आए हैं।"
        else:
            hindi_reply = f"पहली ब्रीफिंग के लिए {count} ईमेल तैयार हैं।"
        if urgent_count:
            hindi_reply += " इनमें से एक ज़रूरी है।" if urgent_count == 1 else f" इनमें से {urgent_count} ज़रूरी हैं।"
        routed = {
            "action": "play_filtered",
            "email_ids": [str(document.get("id") or "") for document in delta_documents],
            "draft_body": None,
            "language": None,
            "spoken_reply": spoken_reply,
        }
    action = routed.get("action")
    if action == "read_full":
        if active_document is None or not active_email_id:
            routed = {
                "action": "speak_reply",
                "email_ids": [],
                "draft_body": None,
                "language": None,
                "spoken_reply": "There isn't an active email to read in full.",
            }
        else:
            routed["email_ids"] = [active_email_id]
            routed["spoken_reply"] = str(active_document.get("body_clean") or "")
    elif action == "repeat":
        if active_document is None or not active_email_id:
            routed = {
                "action": "speak_reply",
                "email_ids": [],
                "draft_body": None,
                "language": None,
                "spoken_reply": "There isn't an active email to repeat.",
            }
        else:
            routed["email_ids"] = [active_email_id]
            routed["spoken_reply"] = ""
    elif action == "next_email":
        if active_document is None:
            routed = {
                "action": "speak_reply",
                "email_ids": [],
                "draft_body": None,
                "language": None,
                "spoken_reply": "There isn't an active email to move on from.",
            }
        else:
            routed["email_ids"] = []
            routed["spoken_reply"] = ""
    elif action == "draft_reply":
        draft_body = routed.get("draft_body")
        draft_email_id = pending_draft["email_id"] if pending_draft else active_email_id
        if not draft_email_id or active_document is None or not isinstance(draft_body, str) or not draft_body.strip():
            routed = {
                "action": "speak_reply",
                "email_ids": [],
                "draft_body": None,
                "language": None,
                "spoken_reply": "Select an active email before asking me to draft a reply.",
            }
        else:
            routed["email_ids"] = [draft_email_id]
            routed["draft_body"] = draft_body.strip()[:10000]
            original_subject = str(active_document.get("subject") or "No subject").strip()
            reply_subject = (
                original_subject
                if original_subject.casefold().startswith("re:")
                else f"Re: {original_subject}"
            )
            recipient = str(active_document.get("sender") or "the original sender").strip()
            spoken_reply = (
                f"Reply to {recipient}, subject {reply_subject}. "
                f"{routed['draft_body']} Say send to save this draft, or discard."
            )
            routed["spoken_reply"] = spoken_reply
    elif action == "confirm_send":
        if pending_draft is None or pending_document is None:
            routed = {
                "action": "speak_reply",
                "email_ids": [],
                "draft_body": None,
                "language": None,
                "spoken_reply": "There isn't a reply waiting for confirmation.",
            }
        else:
            now = datetime.now(timezone.utc).isoformat()
            subject = str(pending_document.get("subject") or "No subject").strip()
            reply_subject = subject if subject.casefold().startswith("re:") else f"Re: {subject}"
            saved_draft = {
                "session_id": session_id,
                "user_id": user_id,
                "email_id": pending_draft["email_id"],
                "sender": str(pending_document.get("sender") or "Unknown sender"),
                "subject": reply_subject,
                "body": pending_draft["body"],
                "status": "draft",
                "updated_at": now,
                "undo_expires_at": (datetime.now(timezone.utc) + timedelta(seconds=10)).isoformat(),
            }
            try:
                await db.get_reply_drafts_collection().replace_one(
                    {
                        "session_id": session_id,
                        "user_id": user_id,
                        "email_id": pending_draft["email_id"],
                    },
                    saved_draft,
                    upsert=True,
                )
            except Exception as exc:
                logger.exception("Could not save confirmed voice draft (%s)", type(exc).__name__)
                raise HTTPException(status_code=503, detail="Reply draft storage is unavailable") from exc
            routed["email_ids"] = [pending_draft["email_id"]]
            routed["draft_body"] = pending_draft["body"]
            routed["undo_expires_at"] = saved_draft["undo_expires_at"]
            routed["spoken_reply"] = "Saved as a draft. It hasn't been sent. You can undo it within 10 seconds."
    elif action == "discard_draft":
        if pending_draft is None:
            routed = {
                "action": "speak_reply",
                "email_ids": [],
                "draft_body": None,
                "language": None,
                "spoken_reply": "There isn't a reply waiting to be discarded.",
            }
        else:
            routed["email_ids"] = [pending_draft["email_id"]]
            routed["draft_body"] = None
            routed["spoken_reply"] = routed.get("spoken_reply") or "Okay, I discarded that reply draft."
    else:
        routed["draft_body"] = None
    if (
        normalized_language != "en-IN"
        and routed.get("spoken_reply")
        and routed.get("action") != "read_full"
        and not _summary_matches_language(str(routed["spoken_reply"]), normalized_language)
    ):
        localized_fallback = _voice_action_fallback(str(routed.get("action") or "unavailable"), normalized_language)
        if is_delta_request and normalized_language == "hi-IN":
            if not delta_documents:
                localized_fallback = "आपके पिछले अपडेट के बाद कोई नया ज़रूरी ईमेल नहीं आया है।"
            elif session.last_briefed_at:
                localized_fallback = f"पिछले अपडेट के बाद {len(delta_documents)} नए ईमेल आए हैं।"
            else:
                localized_fallback = f"पहली ब्रीफिंग के लिए {len(delta_documents)} ईमेल तैयार हैं।"
        if is_delta_request and delta_documents:
            urgent_count = sum(
                str(document.get("bucket") or "").upper() == "URGENT"
                for document in delta_documents
            )
            if urgent_count:
                localized_fallback += " इनमें से एक ज़रूरी है।" if urgent_count == 1 else f" इनमें से {urgent_count} ज़रूरी हैं।"
        routed["spoken_reply"] = await _localize_voice_reply(
            str(routed["spoken_reply"]),
            normalized_language,
            shared_http_client,
            localized_fallback,
        )
    if routed.get("action") == "speak_reply" and active_document is not None:
        source_text = " ".join(
            str(active_document.get(field) or "")
            for field in ("body_clean", "summary", "subject")
        )
        routed["spoken_reply"] = reconcile_spoken_currency_amounts(
            str(routed.get("spoken_reply") or ""),
            source_text,
        )
    if routed.get("action") == "play_all" or (
        is_delta_request and routed.get("action") == "play_filtered"
    ):
        routed["last_briefed_at"] = await mark_session_briefed(session_id, user_id)
    return {
        **routed,
        "transcript": transcript,
        "session_id": session_id,
    }


def _is_delta_briefing_request(transcript: str) -> bool:
    """Recognize common explicit requests to hear only mail since the last briefing."""
    normalized = transcript.casefold().replace("’", "'").replace("'", "")
    normalized = " ".join(re.sub(r"[^\w\s]", " ", normalized).split())
    phrases = (
        "catch me up",
        "catch up",
        "whats new",
        "what is new",
        "any new email",
        "new emails",
        "anything new",
        "what did i miss",
        "since my last briefing",
        "since the last briefing",
        "since my last check in",
        "delta briefing",
    )
    return any(phrase in normalized for phrase in phrases)


@router.get("/dictate/{email_id}")
async def dictate_email(
    email_id: str,
    request: Request,
    lang: str = Query(default="en", min_length=2),
    voice_vibe: str = Query(default="executive", max_length=32),
    session_id: str | None = Query(default=None, min_length=1),
    position: Literal["first", "middle", "last"] | None = Query(default=None),
    full: bool = Query(default=False),
    stream: bool = Query(default=False),
    inspect_noise: bool = Query(default=False),
) -> Response:
    """Synthesize a versioned summary, or full body after an explicit voice request."""
    session_id = session_id or session_id_from_request(request)
    user_id = user_id_from_request(request)
    document = await db.get_emails_collection().find_one(
        {"id": email_id, "session_id": session_id, "user_id": user_id}
    )
    if document is None:
        raise HTTPException(status_code=404, detail="Email not found")

    try:
        normalized_language = normalize_summary_language(lang)
        normalized_vibe = normalize_voice_vibe(voice_vibe)
        priority = str(document.get("bucket") or "FYI").strip().upper()
        if full:
            speech_text = normalize_full_email_text(str(document.get("body_clean") or ""))
            if not speech_text:
                raise ValueError("Email body is empty")
            if normalized_language != "en-IN":
                shared_http_client = getattr(request.app.state, "sarvam_http_client", None)
                if shared_http_client is None:
                    speech_text = await run_in_threadpool(
                        sarvam_client.translate_full_content,
                        speech_text,
                        normalized_language,
                    )
                else:
                    speech_text = await sarvam_client.translate_full_content_async(
                        speech_text,
                        normalized_language,
                        shared_http_client,
                    )
                speech_text = normalize_full_email_text(speech_text)
                if not speech_text:
                    raise ValueError("Translated email body is empty")
            logger.info("Bulbul input verified: source=explicit_full_body chars=%d", len(speech_text))
        else:
            briefing = await generate_spoken_briefing(
                document,
                normalized_language,
                sarvam_client,
                getattr(request.app.state, "sarvam_http_client", None),
                inspect_noise=inspect_noise and str(document.get("bucket") or "").upper() == "NOISE",
                voice_vibe=normalized_vibe,
            )
            speech_text = normalize_spoken_text(
                prepare_spoken_summary(
                    str(briefing.get("spoken_summary") or ""), normalized_vibe
                )
            )
            source_context = "\n".join(
                str(value)
                for value in (
                    document.get("sender"),
                    document.get("subject"),
                    document.get("body_clean"),
                    document.get("attachment_text"),
                )
                if value
            )
            extracted_entities = document.get("extracted_entities")
            if isinstance(extracted_entities, dict):
                source_context += "\n" + "\n".join(
                    str(value) for value in extracted_entities.get("amounts", [])
                ) if isinstance(extracted_entities.get("amounts"), list) else ""
            speech_text = reconcile_spoken_currency_amounts(speech_text, source_context)
            if position is not None:
                speech_text = add_briefing_transition(
                    speech_text, position, normalized_language, normalized_vibe
                )
            if not speech_text or len(speech_text) > 250:
                logger.error("Refusing invalid Bulbul input from spoken_summary (chars=%d)", len(speech_text))
                raise HTTPException(status_code=500, detail="Could not prepare a safe spoken summary")
            logger.info("Bulbul input verified: source=spoken_summary chars=%d", len(speech_text))
            assert 0 < len(speech_text) <= 250
    except SarvamConfigurationError as exc:
        raise HTTPException(status_code=503, detail="SARVAM_API_KEY is not configured") from exc
    except SarvamAPIError as exc:
        logger.exception(
            "Briefing preparation failed email_id=%s language=%s response_body=%s",
            email_id,
            lang,
            _provider_response_body(exc),
        )
        raise HTTPException(status_code=502, detail="Briefing service failed") from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail="Email has no text to synthesize" if full else "Unsupported speech language",
        ) from exc
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception(
            "Email briefing preparation failed email_id=%s language=%s response_body=%s",
            email_id,
            lang,
            _provider_response_body(exc),
        )
        raise HTTPException(status_code=502, detail="Briefing service failed") from exc

    audio_format = "mp3_stream" if stream else "wav"
    cache_email_id = (
        f"{email_id}:full:{audio_format}:vibe:{normalized_vibe}:priority:{priority}"
        if full
        else f"{email_id}:{audio_format}:vibe:{normalized_vibe}:priority:{priority}"
    )
    cache_key = _audio_cache_key(cache_email_id, normalized_language, speech_text)
    audio_cache = document.get("audio_cache")
    cached_audio_base64 = (
        audio_cache.get(cache_key) if isinstance(audio_cache, dict) else None
    )
    if isinstance(cached_audio_base64, str):
        try:
            cached_audio = base64.b64decode(cached_audio_base64, validate=True)
        except (binascii.Error, ValueError):
            cached_audio = b""
        if cached_audio:
            logger.info("audio_cache_hit")
            logger.info(
                "voice upstream request_id=%s turn_id=%s stage=tts locale=%s provider=cache upstream_status=200 elapsed_ms=0",
                _voice_request_id(request),
                request.headers.get("x-voice-turn-id", "unknown")[:64],
                normalized_language,
            )
            return _audio_response(email_id, cached_audio, "audio/mpeg" if stream else "audio/wav")

    logger.info("audio_cache_miss")
    http_client = getattr(request.app.state, "sarvam_http_client", None)
    if stream:
        stream_chunks = _split_text_into_bulbul_sentences(speech_text, max_chars=250)
        if not stream_chunks:
            raise HTTPException(status_code=422, detail="Email has no text to synthesize")
        try:
            tts_started = time.perf_counter()
            first_response = await sarvam_client.open_bulbul_stream(
                stream_chunks[0],
                normalized_language,
                http_client,
                voice_vibe=normalized_vibe,
                priority=priority,
            )
            logger.info(
                "voice upstream request_id=%s turn_id=%s stage=tts locale=%s provider=bulbul upstream_status=200 elapsed_ms=%d first_chunk_ready=true",
                _voice_request_id(request),
                request.headers.get("x-voice-turn-id", "unknown")[:64],
                normalized_language,
                int((time.perf_counter() - tts_started) * 1000),
            )
        except SarvamConfigurationError as exc:
            request.state.voice_diagnostic_code = "SARVAM_NOT_CONFIGURED"
            raise HTTPException(status_code=503, detail="SARVAM_API_KEY is not configured") from exc
        except SarvamAPIError as exc:
            diagnostic_code = _voice_diagnostic_code(exc)
            request.state.voice_diagnostic_code = diagnostic_code
            logger.warning(
                "voice upstream request_id=%s turn_id=%s stage=tts locale=%s provider=bulbul upstream_status=%s elapsed_ms=%d diagnostic_code=%s response_body=%s",
                _voice_request_id(request),
                request.headers.get("x-voice-turn-id", "unknown")[:64],
                normalized_language,
                _provider_status_code(exc) or "unknown",
                int((time.perf_counter() - tts_started) * 1000),
                diagnostic_code,
                _provider_response_body(exc),
            )
            raise HTTPException(status_code=502, detail="Speech synthesis service failed") from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="Email has no text to synthesize") from exc

        async def audio_stream():
            audio_buffer = bytearray()
            prefetched_audio: asyncio.Task[bytes] | None = None

            async def collect_sentence_audio(sentence: str) -> bytes:
                response = await sarvam_client.open_bulbul_stream(
                    sentence,
                    normalized_language,
                    http_client,
                    voice_vibe=normalized_vibe,
                    priority=priority,
                )
                try:
                    return b"".join([chunk async for chunk in response.aiter_bytes() if chunk])
                finally:
                    await response.aclose()

            try:
                for index, sentence in enumerate(stream_chunks):
                    if index == 0:
                        if len(stream_chunks) > 1:
                            prefetched_audio = asyncio.create_task(
                                collect_sentence_audio(stream_chunks[index + 1])
                            )
                        async for audio_chunk in first_response.aiter_bytes():
                            if audio_chunk:
                                audio_buffer.extend(audio_chunk)
                                yield audio_chunk
                        await first_response.aclose()
                        continue

                    if prefetched_audio is None:
                        raise RuntimeError("Bulbul sentence prefetch was not started")
                    sentence_audio = await prefetched_audio
                    prefetched_audio = None
                    if index + 1 < len(stream_chunks):
                        prefetched_audio = asyncio.create_task(
                            collect_sentence_audio(stream_chunks[index + 1])
                        )
                    for offset in range(0, len(sentence_audio), 16_384):
                        audio_chunk = sentence_audio[offset:offset + 16_384]
                        audio_buffer.extend(audio_chunk)
                        yield audio_chunk

                if audio_buffer:
                    try:
                        await db.get_emails_collection().update_one(
                            {"id": email_id, "session_id": session_id, "user_id": user_id},
                            {"$set": {f"audio_cache.{cache_key}": base64.b64encode(audio_buffer).decode("ascii")}},
                        )
                    except Exception as exc:
                        logger.warning("Could not save streamed audio cache (%s)", type(exc).__name__)
            except Exception as stream_error:
                diagnostic_code = _voice_diagnostic_code(stream_error)
                request.state.voice_diagnostic_code = diagnostic_code
                logger.exception(
                    "voice upstream request_id=%s turn_id=%s stage=tts locale=%s provider=bulbul upstream_status=%s elapsed_ms=%d diagnostic_code=%s response_body=%s stream_interrupted=true",
                    _voice_request_id(request),
                    request.headers.get("x-voice-turn-id", "unknown")[:64],
                    normalized_language,
                    _provider_status_code(stream_error) or "unknown",
                    int((time.perf_counter() - tts_started) * 1000),
                    diagnostic_code,
                    _provider_response_body(stream_error),
                )
                raise
            finally:
                await first_response.aclose()
                if prefetched_audio is not None:
                    if not prefetched_audio.done():
                        prefetched_audio.cancel()
                    await asyncio.gather(prefetched_audio, return_exceptions=True)
                logger.info(
                    "voice upstream request_id=%s turn_id=%s stage=tts locale=%s provider=bulbul upstream_status=200 elapsed_ms=%d streamed=true",
                    _voice_request_id(request),
                    request.headers.get("x-voice-turn-id", "unknown")[:64],
                    normalized_language,
                    int((time.perf_counter() - tts_started) * 1000),
                )

        safe_id = re.sub(r"[^A-Za-z0-9_-]", "_", email_id)
        return StreamingResponse(
            audio_stream(),
            media_type="audio/mpeg",
            headers={
                "Content-Disposition": f'inline; filename="email-{safe_id}.mp3"',
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    tts_started = time.perf_counter()
    try:
        synthesize = (
            sarvam_client.synthesize_full_email_bulbul_async
            if full
            else sarvam_client.synthesize_speech_bulbul_async
        )
        if http_client is None:
            sync_synthesize = (
                sarvam_client.synthesize_full_email_bulbul
                if full
                else sarvam_client.synthesize_speech_bulbul
            )
            audio = await run_in_threadpool(
                sync_synthesize,
                speech_text,
                normalized_language,
                voice_vibe=normalized_vibe,
                priority=priority,
            )
        else:
            audio = await synthesize(
                speech_text,
                normalized_language,
                http_client,
                voice_vibe=normalized_vibe,
                priority=priority,
            )
    except SarvamConfigurationError as exc:
        request.state.voice_diagnostic_code = "SARVAM_NOT_CONFIGURED"
        raise HTTPException(status_code=503, detail="SARVAM_API_KEY is not configured") from exc
    except SarvamAPIError as exc:
        diagnostic_code = _voice_diagnostic_code(exc)
        request.state.voice_diagnostic_code = diagnostic_code
        logger.warning(
            "voice upstream request_id=%s turn_id=%s stage=tts locale=%s provider=bulbul upstream_status=%s elapsed_ms=%d diagnostic_code=%s response_body=%s",
            _voice_request_id(request),
            request.headers.get("x-voice-turn-id", "unknown")[:64],
            normalized_language,
            _provider_status_code(exc) or "unknown",
            int((time.perf_counter() - tts_started) * 1000),
            diagnostic_code,
            _provider_response_body(exc),
        )
        raise HTTPException(status_code=502, detail="Speech synthesis service failed") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Email has no text to synthesize") from exc
    except Exception as exc:
        diagnostic_code = _voice_diagnostic_code(exc)
        request.state.voice_diagnostic_code = diagnostic_code
        logger.exception(
            "voice upstream request_id=%s turn_id=%s stage=tts locale=%s provider=bulbul elapsed_ms=%d diagnostic_code=%s response_body=%s",
            _voice_request_id(request),
            request.headers.get("x-voice-turn-id", "unknown")[:64],
            normalized_language,
            int((time.perf_counter() - tts_started) * 1000),
            diagnostic_code,
            _provider_response_body(exc),
        )
        raise HTTPException(status_code=502, detail="Speech synthesis service failed") from exc
    if not audio:
        raise HTTPException(status_code=502, detail="Speech synthesis returned empty audio")
    logger.info(
        "voice upstream request_id=%s turn_id=%s stage=tts locale=%s provider=bulbul upstream_status=200 elapsed_ms=%d cache=miss",
        _voice_request_id(request),
        request.headers.get("x-voice-turn-id", "unknown")[:64],
        normalized_language,
        int((time.perf_counter() - tts_started) * 1000),
    )
    try:
        await db.get_emails_collection().update_one(
            {"id": email_id, "session_id": session_id, "user_id": user_id},
            {"$set": {f"audio_cache.{cache_key}": base64.b64encode(audio).decode("ascii")}},
        )
    except Exception as exc:
        logger.warning("Could not save audio cache (%s)", type(exc).__name__)
    return _audio_response(email_id, audio)


@router.get("/voice/cue/{cue_id}")
async def stream_voice_cue(
    cue_id: str,
    request: Request,
    lang: str = Query(default="en-IN", min_length=2),
    voice_vibe: str = Query(default="executive", max_length=32),
    priority: str = Query(default="FYI", max_length=32),
) -> Response:
    """Stream a fixed UI cue with the same Bulbul profile and MP3 codec as replies."""
    cue_texts = _VOICE_CUES.get(cue_id)
    if cue_texts is None:
        raise HTTPException(status_code=404, detail="Voice cue not found")
    try:
        normalized_language = normalize_summary_language(lang)
        normalized_vibe = normalize_voice_vibe(voice_vibe)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Unsupported speech language") from exc
    normalized_priority = priority.strip().upper()
    if normalized_priority == "CHECK_MANUALLY":
        normalized_priority = "UNCERTAIN"
    if normalized_priority not in {"URGENT", "UNCERTAIN", "FYI", "NOISE"}:
        raise HTTPException(status_code=422, detail="Unsupported speech priority")

    cue_text = cue_texts.get(normalized_language)
    http_client = getattr(request.app.state, "sarvam_http_client", None)
    if cue_text is None:
        if http_client is None:
            raise HTTPException(status_code=503, detail="Speech service is not ready")
        try:
            cue_text = await sarvam_client.translate_text_async(
                cue_texts["en-IN"], normalized_language, http_client
            )
        except SarvamConfigurationError as exc:
            raise HTTPException(status_code=503, detail="SARVAM_API_KEY is not configured") from exc
        except SarvamAPIError as exc:
            logger.exception("Voice cue translation failed cue_id=%s language=%s", cue_id, normalized_language)
            raise HTTPException(status_code=502, detail="Speech cue translation failed") from exc
        cue_text = normalize_spoken_text(cue_text)
        if not cue_text or not _summary_matches_language(cue_text, normalized_language):
            raise HTTPException(status_code=502, detail="Speech cue translation was empty or in the wrong language")

    cache_key = (SPOKEN_SUMMARY_VERSION, cue_id, normalized_language, normalized_vibe, normalized_priority)
    cached_audio = _VOICE_CUE_AUDIO_CACHE.get(cache_key)
    if cached_audio:
        logger.info(
            "audio_cache_hit cue_id=%s language=%s voice_vibe=%s priority=%s",
            cue_id,
            normalized_language,
            normalized_vibe,
            normalized_priority,
        )
        return Response(
            content=cached_audio,
            media_type="audio/mpeg",
            headers={
                "Cache-Control": "private, max-age=86400",
                "Content-Disposition": f'inline; filename="cue-{cue_id}.mp3"',
                "X-Content-Type-Options": "nosniff",
            },
        )

    if http_client is None:
        raise HTTPException(status_code=503, detail="Speech service is not ready")
    try:
        provider_response = await sarvam_client.open_bulbul_stream(
            normalize_spoken_text(cue_text),
            normalized_language,
            http_client,
            voice_vibe=normalized_vibe,
            priority=normalized_priority,
        )
    except SarvamConfigurationError as exc:
        raise HTTPException(status_code=503, detail="SARVAM_API_KEY is not configured") from exc
    except SarvamAPIError as exc:
        logger.exception(
            "Bulbul fixed cue stream failed request_id=%s cue_id=%s language=%s voice_vibe=%s priority=%s upstream_status=%s response_body=%s",
            _voice_request_id(request),
            cue_id,
            normalized_language,
            normalized_vibe,
            normalized_priority,
            _provider_status_code(exc) or "unknown",
            _provider_response_body(exc),
        )
        raise HTTPException(status_code=502, detail="Speech synthesis service failed") from exc

    async def cue_audio_stream():
        audio_buffer = bytearray()
        try:
            async for chunk in provider_response.aiter_bytes():
                if chunk:
                    audio_buffer.extend(chunk)
                    yield chunk
            if audio_buffer:
                if len(_VOICE_CUE_AUDIO_CACHE) >= 32:
                    _VOICE_CUE_AUDIO_CACHE.pop(next(iter(_VOICE_CUE_AUDIO_CACHE)))
                _VOICE_CUE_AUDIO_CACHE[cache_key] = bytes(audio_buffer)
        finally:
            await provider_response.aclose()

    return StreamingResponse(
        cue_audio_stream(),
        media_type="audio/mpeg",
        headers={
            "Cache-Control": "private, max-age=86400",
            "Content-Disposition": f'inline; filename="cue-{cue_id}.mp3"',
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post("/voice/speech")
async def synthesize_voice_speech(payload: VoiceSpeechRequest, request: Request) -> Response:
    """Render dynamic assistant prompts with the same locale-locked Bulbul speaker."""
    if payload.session_id != session_id_from_request(request):
        raise HTTPException(status_code=403, detail="The requested inbox is not owned by this user")
    try:
        language = normalize_summary_language(payload.language)
        voice_vibe = normalize_voice_vibe(payload.voice_vibe)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Unsupported speech language or voice vibe") from exc
    priority = payload.priority.strip().upper()
    if priority == "CHECK_MANUALLY":
        priority = "UNCERTAIN"
    if priority not in {"URGENT", "UNCERTAIN", "FYI", "NOISE"}:
        raise HTTPException(status_code=422, detail="Unsupported speech priority")
    speech_text = normalize_full_email_text(payload.text)
    if not speech_text:
        raise HTTPException(status_code=422, detail="Speech text cannot be empty")

    started_at = time.perf_counter()
    http_client = getattr(request.app.state, "sarvam_http_client", None)
    try:
        if http_client is None:
            audio = await run_in_threadpool(
                sarvam_client.synthesize_full_email_bulbul,
                speech_text,
                language,
                voice_vibe=voice_vibe,
                priority=priority,
            )
        else:
            audio = await sarvam_client.synthesize_full_email_bulbul_async(
                speech_text,
                language,
                http_client,
                voice_vibe=voice_vibe,
                priority=priority,
            )
    except SarvamConfigurationError as exc:
        request.state.voice_diagnostic_code = "SARVAM_NOT_CONFIGURED"
        raise HTTPException(status_code=503, detail="SARVAM_API_KEY is not configured") from exc
    except SarvamAPIError as exc:
        diagnostic_code = _voice_diagnostic_code(exc)
        request.state.voice_diagnostic_code = diagnostic_code
        logger.warning(
            "voice upstream request_id=%s turn_id=%s stage=tts locale=%s provider=bulbul upstream_status=%s elapsed_ms=%d diagnostic_code=%s response_body=%s",
            _voice_request_id(request),
            request.headers.get("x-voice-turn-id", "unknown")[:64],
            language,
            _provider_status_code(exc) or "unknown",
            int((time.perf_counter() - started_at) * 1000),
            diagnostic_code,
            _provider_response_body(exc),
        )
        raise HTTPException(
            status_code=_diagnostic_status(diagnostic_code) or 502,
            detail="Speech synthesis service failed",
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Speech text cannot be synthesized") from exc

    logger.info(
        "voice upstream request_id=%s turn_id=%s stage=tts locale=%s provider=bulbul upstream_status=200 elapsed_ms=%d",
        _voice_request_id(request),
        request.headers.get("x-voice-turn-id", "unknown")[:64],
        language,
        int((time.perf_counter() - started_at) * 1000),
    )
    return _audio_response("voice-reply", audio)


@router.post("/voice/dictate")
async def dictate_reply(
    request: Request,
    audio: UploadFile = File(...),
    language_code: str = Form(default="hi-IN"),
    mode: Literal["codemix"] = Form(default="codemix"),
    session_id: str | None = Form(default=None, min_length=1),
) -> dict[str, str]:
    """Recognize speech in the selected locale, using Dictate where supported."""
    user_id = user_id_from_request(request)
    session_id = session_id or session_id_from_request(request)
    if session_id != session_id_from_request(request):
        raise HTTPException(status_code=403, detail="The requested inbox is not owned by this user")
    try:
        normalized_language = normalize_summary_language(language_code)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Unsupported speech language") from exc
    stt_language = "hi-IN" if normalized_language == "hinglish" else normalized_language
    stt_provider = "dictate" if stt_language in {"en-IN", "hi-IN"} else "saaras"
    content_type = (audio.content_type or "").split(";", 1)[0].strip().lower()
    extension = (audio.filename or "").rsplit(".", 1)[-1].lower()
    is_audio_file = content_type.startswith("audio/") or (
        content_type == "application/octet-stream"
        and f".{extension}" in _AUDIO_FILE_EXTENSIONS
    )
    if not is_audio_file:
        raise HTTPException(status_code=415, detail="Upload a supported audio file")

    try:
        audio_bytes = await audio.read(_MAX_AUDIO_BYTES + 1)
    except Exception as exc:
        logger.warning("Could not read Dictate upload (%s)", type(exc).__name__)
        raise HTTPException(status_code=400, detail="Could not read uploaded audio") from exc
    finally:
        await audio.close()
    if not audio_bytes:
        raise HTTPException(status_code=400, detail="Audio content is empty")
    if len(audio_bytes) > _MAX_AUDIO_BYTES:
        raise HTTPException(status_code=413, detail="Audio upload exceeds the 10 MB limit")

    filename = audio.filename or "reply.webm"
    stt_started = time.perf_counter()
    try:
        shared_http_client = getattr(request.app.state, "sarvam_http_client", None)
        if shared_http_client is None:
            if stt_provider == "dictate":
                stt_result = await run_in_threadpool(
                    sarvam_client.dictate_reply,
                    audio_bytes,
                    filename,
                    stt_language,
                    mode,
                    include_confidence=True,
                )
            else:
                stt_result = await run_in_threadpool(
                    sarvam_client.transcribe_command_saaras,
                    audio_bytes,
                    filename,
                    stt_language,
                    include_confidence=True,
                )
        else:
            if stt_provider == "dictate":
                stt_result = await sarvam_client.dictate_reply_async(
                    audio_bytes,
                    filename,
                    stt_language,
                    mode,
                    shared_http_client,
                    content_type,
                    include_confidence=True,
                )
            else:
                stt_result = await sarvam_client.transcribe_command_saaras_async(
                    audio_bytes,
                    filename,
                    shared_http_client,
                    content_type,
                    stt_language,
                    include_confidence=True,
                )
        cleaned_text, stt_confidence = _unpack_transcription_result(stt_result)
    except SarvamConfigurationError as exc:
        request.state.voice_diagnostic_code = "SARVAM_NOT_CONFIGURED"
        logger.info(
            "voice upstream request_id=%s turn_id=%s stage=stt locale=%s provider=%s failed=true diagnostic_code=SARVAM_NOT_CONFIGURED",
            _voice_request_id(request),
            request.headers.get("x-voice-turn-id", "unknown")[:64],
            normalized_language,
            stt_provider,
        )
        raise HTTPException(status_code=503, detail="SARVAM_API_KEY is not configured") from exc
    except SarvamAPIError as exc:
        diagnostic_code = _voice_diagnostic_code(exc)
        request.state.voice_diagnostic_code = diagnostic_code
        logger.warning(
            "voice upstream request_id=%s turn_id=%s stage=stt locale=%s provider=%s upstream_status=%s elapsed_ms=%d diagnostic_code=%s",
            _voice_request_id(request),
            request.headers.get("x-voice-turn-id", "unknown")[:64],
            normalized_language,
            stt_provider,
            _provider_status_code(exc) or "unknown",
            int((time.perf_counter() - stt_started) * 1000),
            diagnostic_code,
        )
        raise HTTPException(status_code=502, detail="Speech recognition service failed") from exc
    except ValueError as exc:
        logger.info(
            "voice timing user_id=%s stt_ms=%d provider=dictate empty=true",
            user_id,
            int((time.perf_counter() - stt_started) * 1000),
        )
        raise HTTPException(status_code=422, detail="No reply text could be recognized in the audio") from exc
    except Exception as exc:
        diagnostic_code = _voice_diagnostic_code(exc)
        request.state.voice_diagnostic_code = diagnostic_code
        logger.exception(
            "voice upstream request_id=%s turn_id=%s stage=stt locale=%s provider=%s failed=true elapsed_ms=%d diagnostic_code=%s",
            _voice_request_id(request),
            request.headers.get("x-voice-turn-id", "unknown")[:64],
            normalized_language,
            stt_provider,
            int((time.perf_counter() - stt_started) * 1000),
            diagnostic_code,
        )
        raise HTTPException(status_code=502, detail="Speech recognition service failed") from exc
    if stt_confidence is not None and stt_confidence < _MIN_STT_CONFIDENCE:
        logger.info(
            "voice upstream request_id=%s turn_id=%s stage=stt locale=%s provider=%s upstream_status=422 elapsed_ms=%d low_confidence=true confidence=%.3f",
            _voice_request_id(request),
            request.headers.get("x-voice-turn-id", "unknown")[:64],
            normalized_language,
            stt_provider,
            int((time.perf_counter() - stt_started) * 1000),
            stt_confidence,
        )
        raise HTTPException(status_code=422, detail="Speech recognition confidence is too low")
    if not cleaned_text.strip():
        logger.info(
            "voice timing user_id=%s stt_ms=%d provider=dictate empty=true",
            user_id,
            int((time.perf_counter() - stt_started) * 1000),
        )
        raise HTTPException(status_code=422, detail="No reply text could be recognized in the audio")

    logger.info(
        "voice upstream request_id=%s turn_id=%s stage=stt locale=%s provider=%s upstream_status=200 elapsed_ms=%d",
        _voice_request_id(request),
        request.headers.get("x-voice-turn-id", "unknown")[:64],
        normalized_language,
        stt_provider,
        int((time.perf_counter() - stt_started) * 1000),
    )
    return {"text": cleaned_text.strip()}


@router.post("/voice/command")
async def voice_command(request: Request) -> dict[str, Any]:
    """Route a browser transcript or retain the legacy Saaras audio command flow."""
    user_id = user_id_from_request(request)
    content_type_header = request.headers.get("content-type", "")
    content_type = content_type_header.split(";", 1)[0].strip().lower()
    if content_type == "application/json":
        content_length = request.headers.get("content-length")
        if content_length and content_length.isdigit() and int(content_length) > _MAX_COMMAND_JSON_BYTES:
            raise HTTPException(status_code=413, detail="Command payload exceeds the 64 KB limit")
        raw_body = await request.body()
        if len(raw_body) > _MAX_COMMAND_JSON_BYTES:
            raise HTTPException(status_code=413, detail="Command payload exceeds the 64 KB limit")
        try:
            payload = VoiceAgentCommandRequest.model_validate(json.loads(raw_body))
        except (json.JSONDecodeError, ValidationError) as exc:
            raise HTTPException(status_code=422, detail="Provide session_id, transcript, and language") from exc
        logger.info(
            "voice timing user_id=%s stt_ms=0 provider=browser_transcript",
            user_id,
        )
        return await _route_voice_agent_command(payload, request)

    if content_type != "multipart/form-data":
        raise HTTPException(status_code=415, detail="Send a JSON transcript or multipart audio upload")
    try:
        form = await request.form()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Could not read the voice command upload") from exc
    audio = form.get("audio")
    session_id = str(form.get("session_id") or "").strip()
    raw_language = str(form.get("language_code") or request.headers.get("x-voice-language") or "hi-IN")
    if not session_id or len(session_id) > 64:
        raise HTTPException(status_code=422, detail="A valid session_id is required")
    if session_id != session_id_from_request(request):
        raise HTTPException(status_code=403, detail="The requested inbox is not owned by this user")
    try:
        command_language = normalize_summary_language(raw_language)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Unsupported speech language") from exc
    stt_language = "hi-IN" if command_language == "hinglish" else command_language
    if audio is None or not callable(getattr(audio, "read", None)):
        raise HTTPException(status_code=422, detail="An audio file is required")

    content_type = (audio.content_type or "").split(";", 1)[0].strip().lower()
    extension = (audio.filename or "").rsplit(".", 1)[-1].lower()
    is_audio_file = content_type.startswith("audio/") or (
        content_type == "application/octet-stream"
        and f".{extension}" in _AUDIO_FILE_EXTENSIONS
    )
    if not is_audio_file:
        await audio.close()
        raise HTTPException(status_code=415, detail="Upload a supported audio file")
    try:
        audio_bytes = await audio.read(_MAX_AUDIO_BYTES + 1)
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Could not read uploaded audio") from exc
    finally:
        await audio.close()
    if not audio_bytes:
        raise HTTPException(status_code=400, detail="Audio content is empty")
    if len(audio_bytes) > _MAX_AUDIO_BYTES:
        raise HTTPException(status_code=413, detail="Audio upload exceeds the 10 MB limit")

    filename = audio.filename or "command.webm"
    stt_started = time.perf_counter()
    try:
        shared_http_client = getattr(request.app.state, "sarvam_http_client", None)
        if shared_http_client is None:
            transcript = await run_in_threadpool(
                sarvam_client.transcribe_command_saaras,
                audio_bytes,
                filename,
                stt_language,
            )
        else:
            transcript = await sarvam_client.transcribe_command_saaras_async(
                audio_bytes,
                filename,
                shared_http_client,
                content_type,
                stt_language,
            )
    except SarvamConfigurationError as exc:
        logger.info(
            "voice timing user_id=%s stt_ms=%d provider=saaras failed=true",
            user_id,
            int((time.perf_counter() - stt_started) * 1000),
        )
        raise HTTPException(status_code=503, detail="SARVAM_API_KEY is not configured") from exc
    except SarvamAPIError as exc:
        logger.warning("Sarvam Saaras transcription failed")
        logger.info(
            "voice timing user_id=%s stt_ms=%d provider=saaras failed=true",
            user_id,
            int((time.perf_counter() - stt_started) * 1000),
        )
        raise HTTPException(status_code=502, detail="Speech transcription service failed") from exc
    except Exception as exc:
        logger.warning("Sarvam Saaras transcription failed (%s)", type(exc).__name__)
        logger.info(
            "voice timing user_id=%s stt_ms=%d provider=saaras failed=true",
            user_id,
            int((time.perf_counter() - stt_started) * 1000),
        )
        raise HTTPException(status_code=502, detail="Speech transcription service failed") from exc
    transcript = transcript.strip()
    if not transcript:
        logger.info(
            "voice timing user_id=%s stt_ms=%d provider=saaras empty=true",
            user_id,
            int((time.perf_counter() - stt_started) * 1000),
        )
        raise HTTPException(status_code=422, detail="No speech could be recognized in the audio")
    logger.info(
        "voice timing user_id=%s stt_ms=%d provider=saaras",
        user_id,
        int((time.perf_counter() - stt_started) * 1000),
    )

    intent = _parse_intent(transcript)
    session = await get_or_create_session(session_id, user_id)
    records = await list_email_records(session_id, user_id)
    cursor_index = min(max(session.cursor_index, 0), len(records))
    current = _current_email(records, cursor_index)

    if intent == "next":
        cursor_index = min(cursor_index + 1, len(records))
        session = await _save_cursor(session_id, user_id, cursor_index)
        current = _current_email(records, cursor_index)
        reply = f"Next email: {current.subject}. {_spoken_details(current)}" if current else "There are no more emails in your queue."
    elif intent == "previous":
        cursor_index = max(cursor_index - 1, 0)
        session = await _save_cursor(session_id, user_id, cursor_index)
        current = _current_email(records, cursor_index)
        reply = f"Previous email: {current.subject}. {_spoken_details(current)}" if current else "There are no emails in your queue."
    elif intent == "repeat":
        reply = f"Repeating: {current.subject}. {_spoken_details(current)}" if current else "There is no current email to repeat."
    elif intent == "skip":
        skipped_id = current.id if current else None
        cursor_index = min(cursor_index + 1, len(records)) if current else cursor_index
        session = await _save_cursor(session_id, user_id, cursor_index, skipped_id)
        current = _current_email(records, cursor_index)
        reply = f"Skipped. Next email: {current.subject}." if current else "Skipped. There are no more emails in your queue."
    elif intent == "flag":
        if current is None:
            reply = "There is no current email to flag."
        else:
            toggle_result = await toggle_email_flag(current.id, session_id, user_id)
            if toggle_result is None:
                reply = "The current email could not be found."
            else:
                flagged_email, session = toggle_result
                state = "Flagged" if flagged_email.flagged else "Removed the flag from"
                reply = f"{state}: {flagged_email.subject}."
    elif intent == "summarize" and current is not None:
        reply = _spoken_details(current)
    elif intent == "stop":
        reply = "Playback stopped. Your place in the queue is saved."
    else:
        if intent == "unknown":
            reply = "I couldn't understand that command. Try next, previous, repeat, flag, skip, summarize, or stop."
        elif intent == "summarize":
            reply = "There is no current email to summarize."
        else:
            reply = "There is no current email for that command."
        session = await _save_cursor(session_id, user_id, cursor_index)

    return {
        "transcript": transcript,
        "intent": intent,
        "cursor_index": session.cursor_index,
        "current_email_id": current.id if current else None,
        "spoken_reply": reply,
        "session": session,
    }