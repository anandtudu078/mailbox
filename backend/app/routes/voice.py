"""Speech playback and voice-command endpoints."""

import base64
import binascii
import hashlib
import logging
import re
from datetime import datetime, timezone
from typing import Any, Literal

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.concurrency import run_in_threadpool

from .. import db
from ..models import EmailRecord, PlaybackSession
from ..services.sarvam_client import (
    SarvamAPIError,
    SarvamClient,
    SarvamConfigurationError,
    SPOKEN_SUMMARY_VERSION,
    add_briefing_transition,
    normalize_spoken_text,
    normalize_summary_language,
    prepare_spoken_summary,
)
from .common import (
    _provider_response_body,
    generate_spoken_briefing,
    get_or_create_session,
    list_email_records,
    toggle_email_flag,
)


logger = logging.getLogger(__name__)
router = APIRouter()
sarvam_client = SarvamClient()
_AUDIO_CACHE_VERSION = f"{SPOKEN_SUMMARY_VERSION}_bulbul_v4_flash"
_MAX_AUDIO_BYTES = 10 * 1024 * 1024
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


def _audio_cache_key(email_id: str, language: str, speech_text: str) -> str:
    """Version the summary voice so old cached clips cannot shadow new briefings."""
    digest = hashlib.sha256()
    for value in (email_id, language, speech_text):
        encoded = value.encode("utf-8")
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
    return f"{_AUDIO_CACHE_VERSION}_{digest.hexdigest()}"


def _audio_response(email_id: str, audio: bytes) -> Response:
    """Return WAV bytes using the established playback response shape."""
    safe_id = re.sub(r"[^A-Za-z0-9_-]", "_", email_id)
    return Response(
        content=audio,
        media_type="audio/wav",
        headers={
            "Content-Disposition": f'inline; filename="email-{safe_id}.wav"',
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
    await collection.update_one({"session_id": session_id}, update)
    document = await collection.find_one({"session_id": session_id})
    if document is None:
        raise RuntimeError(f"Playback session {session_id!r} could not be updated")
    return PlaybackSession.model_validate(document)


@router.get("/dictate/{email_id}")
async def dictate_email(
    email_id: str,
    request: Request,
    lang: str = Query(default="en", min_length=2),
    session_id: str = Query(default="default", min_length=1),
    position: Literal["first", "middle", "last"] | None = Query(default=None),
) -> Response:
    """Synthesize only a versioned Sarvam 105B spoken summary."""
    document = await db.get_emails_collection().find_one(
        {"id": email_id, "session_id": session_id}
    )
    if document is None:
        raise HTTPException(status_code=404, detail="Email not found")

    try:
        normalized_language = normalize_summary_language(lang)
        briefing = await generate_spoken_briefing(
            document,
            normalized_language,
            sarvam_client,
            getattr(request.app.state, "sarvam_http_client", None),
        )
    except SarvamConfigurationError as exc:
        raise HTTPException(status_code=503, detail="SARVAM_API_KEY is not configured") from exc
    except SarvamAPIError as exc:
        logger.exception(
            "Briefing step Sarvam 105B failed email_id=%s language=%s response_body=%s",
            email_id,
            lang,
            _provider_response_body(exc),
        )
        raise HTTPException(status_code=502, detail="Briefing service failed") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Unsupported speech language") from exc
    except Exception as exc:
        logger.exception(
            "Email briefing preparation failed email_id=%s language=%s response_body=%s",
            email_id,
            lang,
            _provider_response_body(exc),
        )
        raise HTTPException(status_code=502, detail="Briefing service failed") from exc

    spoken_summary = normalize_spoken_text(
        prepare_spoken_summary(str(briefing.get("spoken_summary") or ""))
    )
    if position is not None:
        spoken_summary = add_briefing_transition(spoken_summary, position, normalized_language)
    if not spoken_summary or len(spoken_summary) > 250:
        logger.error("Refusing invalid Bulbul input from spoken_summary (chars=%d)", len(spoken_summary))
        raise HTTPException(status_code=500, detail="Could not prepare a safe spoken summary")
    logger.info("Bulbul input verified: source=spoken_summary chars=%d", len(spoken_summary))
    assert 0 < len(spoken_summary) <= 250

    cache_key = _audio_cache_key(email_id, normalized_language, spoken_summary)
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
            return _audio_response(email_id, cached_audio)

    logger.info("audio_cache_miss")
    try:
        audio = await run_in_threadpool(
            sarvam_client.synthesize_speech_bulbul,
            spoken_summary,
            normalized_language,
        )
    except SarvamConfigurationError as exc:
        raise HTTPException(status_code=503, detail="SARVAM_API_KEY is not configured") from exc
    except SarvamAPIError as exc:
        logger.exception(
            "Briefing step Bulbul synthesis failed email_id=%s language=%s response_body=%s",
            email_id,
            normalized_language,
            _provider_response_body(exc),
        )
        raise HTTPException(status_code=502, detail="Speech synthesis service failed") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Email has no text to synthesize") from exc
    except Exception as exc:
        logger.exception(
            "Briefing step Bulbul synthesis failed email_id=%s language=%s response_body=%s",
            email_id,
            normalized_language,
            _provider_response_body(exc),
        )
        raise HTTPException(status_code=502, detail="Speech synthesis service failed") from exc
    if not audio:
        raise HTTPException(status_code=502, detail="Speech synthesis returned empty audio")
    try:
        await db.get_emails_collection().update_one(
            {"id": email_id, "session_id": session_id},
            {"$set": {f"audio_cache.{cache_key}": base64.b64encode(audio).decode("ascii")}},
        )
    except Exception as exc:
        logger.warning("Could not save audio cache (%s)", type(exc).__name__)
    return _audio_response(email_id, audio)


@router.post("/voice/dictate")
async def dictate_reply(
    audio: UploadFile = File(...),
    language_code: Literal["en-IN", "hi-IN"] = Form(default="hi-IN"),
    mode: Literal["codemix"] = Form(default="codemix"),
    session_id: str = Form(default="default", min_length=1),
) -> dict[str, str]:
    """Clean an uploaded reply recording into punctuated text using Dictate."""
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
    try:
        cleaned_text = await run_in_threadpool(
            sarvam_client.dictate_reply,
            audio_bytes,
            filename,
            language_code,
            mode,
        )
    except SarvamConfigurationError as exc:
        raise HTTPException(status_code=503, detail="SARVAM_API_KEY is not configured") from exc
    except SarvamAPIError as exc:
        logger.warning("Sarvam Dictate request failed")
        raise HTTPException(status_code=502, detail="Dictation service failed") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="No reply text could be recognized in the audio") from exc
    except Exception as exc:
        logger.warning("Sarvam Dictate request failed (%s)", type(exc).__name__)
        raise HTTPException(status_code=502, detail="Dictation service failed") from exc
    if not cleaned_text.strip():
        raise HTTPException(status_code=422, detail="No reply text could be recognized in the audio")

    return {"text": cleaned_text.strip()}


@router.post("/voice/command")
async def voice_command(
    audio: UploadFile = File(...),
    session_id: str = Form(..., min_length=1),
) -> dict[str, Any]:
    """Transcribe an uploaded audio command and update its playback session."""
    content_type = (audio.content_type or "").split(";", 1)[0].strip().lower()
    extension = (audio.filename or "").rsplit(".", 1)[-1].lower()
    is_audio_file = content_type.startswith("audio/") or (
        content_type == "application/octet-stream"
        and f".{extension}" in _AUDIO_FILE_EXTENSIONS
    )
    if not is_audio_file:
        raise HTTPException(status_code=415, detail="Upload a supported audio file")
    audio_bytes = await audio.read(_MAX_AUDIO_BYTES + 1)
    await audio.close()
    if not audio_bytes:
        raise HTTPException(status_code=400, detail="Audio content is empty")
    if len(audio_bytes) > _MAX_AUDIO_BYTES:
        raise HTTPException(status_code=413, detail="Audio upload exceeds the 10 MB limit")

    filename = audio.filename or "command.webm"
    try:
        transcript = await run_in_threadpool(
            sarvam_client.transcribe_command_saaras,
            audio_bytes,
            filename,
        )
    except SarvamConfigurationError as exc:
        raise HTTPException(status_code=503, detail="SARVAM_API_KEY is not configured") from exc
    except SarvamAPIError as exc:
        logger.warning("Sarvam Saaras transcription failed")
        raise HTTPException(status_code=502, detail="Speech transcription service failed") from exc
    except Exception as exc:
        logger.warning("Sarvam Saaras transcription failed (%s)", type(exc).__name__)
        raise HTTPException(status_code=502, detail="Speech transcription service failed") from exc
    transcript = transcript.strip()
    if not transcript:
        raise HTTPException(status_code=422, detail="No speech could be recognized in the audio")

    intent = _parse_intent(transcript)
    session = await get_or_create_session(session_id)
    records = await list_email_records(session_id)
    cursor_index = min(max(session.cursor_index, 0), len(records))
    current = _current_email(records, cursor_index)

    if intent == "next":
        cursor_index = min(cursor_index + 1, len(records))
        session = await _save_cursor(session_id, cursor_index)
        current = _current_email(records, cursor_index)
        reply = f"Next email: {current.subject}. {_spoken_details(current)}" if current else "There are no more emails in your queue."
    elif intent == "previous":
        cursor_index = max(cursor_index - 1, 0)
        session = await _save_cursor(session_id, cursor_index)
        current = _current_email(records, cursor_index)
        reply = f"Previous email: {current.subject}. {_spoken_details(current)}" if current else "There are no emails in your queue."
    elif intent == "repeat":
        reply = f"Repeating: {current.subject}. {_spoken_details(current)}" if current else "There is no current email to repeat."
    elif intent == "skip":
        skipped_id = current.id if current else None
        cursor_index = min(cursor_index + 1, len(records)) if current else cursor_index
        session = await _save_cursor(session_id, cursor_index, skipped_id)
        current = _current_email(records, cursor_index)
        reply = f"Skipped. Next email: {current.subject}." if current else "Skipped. There are no more emails in your queue."
    elif intent == "flag":
        if current is None:
            reply = "There is no current email to flag."
        else:
            toggle_result = await toggle_email_flag(current.id, session_id)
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
        session = await _save_cursor(session_id, cursor_index)

    return {
        "transcript": transcript,
        "intent": intent,
        "cursor_index": session.cursor_index,
        "current_email_id": current.id if current else None,
        "spoken_reply": reply,
        "session": session,
    }