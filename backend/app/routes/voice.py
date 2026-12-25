"""Speech playback and voice-command endpoints."""

import re
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, File, Form, HTTPException, Query, Response, UploadFile
from fastapi.concurrency import run_in_threadpool

from .. import db
from ..models import EmailRecord, PlaybackSession
from ..services.sarvam_client import SarvamClient
from .common import get_or_create_session, list_email_records, toggle_email_flag


router = APIRouter()
sarvam_client = SarvamClient()


def _parse_intent(transcript: str) -> str:
    """Map a short spoken command or question to a supported voice intent."""
    text = transcript.casefold().strip()
    if re.search(r"\b(skip|pass)\b", text):
        return "skip"
    if re.search(r"\b(flag|mark important|save this)\b", text):
        return "flag"
    if re.search(r"\b(explain|elaborate|tell me more)\b", text):
        return "explain"
    if re.search(r"\b(next|continue|move on)\b", text):
        return "next"
    if re.search(r"\b(qa|answer|what|when|who|where|why|how|question|query)\b", text):
        return "qa"
    return "unknown"


def _spoken_details(email: EmailRecord) -> str:
    """Format the available email summary and optional follow-up details."""
    details = [email.summary]
    if email.action_item:
        details.append(f"Action item: {email.action_item}")
    if email.deadline:
        details.append(f"Deadline: {email.deadline}")
    return " ".join(details)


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
    lang: str = Query(default="hi-IN", min_length=2),
) -> Response:
    """Synthesize an email summary and return it as an MPEG audio response."""
    document = await db.get_emails_collection().find_one({"id": email_id})
    if document is None:
        raise HTTPException(status_code=404, detail="Email not found")
    email = EmailRecord.model_validate(document)
    audio = await run_in_threadpool(sarvam_client.synthesize_speech_bulbul, email.summary, lang)
    safe_id = re.sub(r"[^A-Za-z0-9_-]", "_", email.id)
    return Response(
        content=audio,
        media_type="audio/mpeg",
        headers={
            "Content-Disposition": f'inline; filename="email-{safe_id}.mp3"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post("/voice/command")
async def voice_command(
    audio: UploadFile = File(...),
    session_id: str = Form(..., min_length=1),
) -> dict[str, Any]:
    """Transcribe a WebM command and update the selected playback session."""
    if (audio.content_type or "").split(";", 1)[0].strip().lower() != "audio/webm":
        raise HTTPException(status_code=415, detail="Voice commands must be uploaded as audio/webm")
    audio_bytes = await audio.read()
    if not audio_bytes:
        raise HTTPException(status_code=400, detail="Audio content is empty")

    filename = audio.filename or "command.webm"
    transcript = await run_in_threadpool(
        sarvam_client.transcribe_command_saaras,
        audio_bytes,
        filename,
    )
    intent = _parse_intent(transcript)
    session = await get_or_create_session(session_id)
    records = await list_email_records()
    cursor_index = min(max(session.cursor_index, 0), len(records))
    current = _current_email(records, cursor_index)

    if intent == "next":
        cursor_index = min(cursor_index + 1, len(records))
        session = await _save_cursor(session_id, cursor_index)
        current = _current_email(records, cursor_index)
        reply = f"Next email: {current.subject}. {_spoken_details(current)}" if current else "There are no more emails in your queue."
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
    elif intent == "explain" and current is not None:
        reply = f"{current.subject}. {_spoken_details(current)}"
        session = await _save_cursor(session_id, cursor_index)
    elif intent == "qa" and current is not None:
        reply = f"Based on the email, {current.summary}"
        session = await _save_cursor(session_id, cursor_index)
    else:
        if intent == "unknown":
            reply = "I couldn't understand that command. Try next, skip, flag, explain, or ask a question."
        elif intent == "explain":
            reply = "There is no current email to explain."
        else:
            reply = "There is no current email to answer questions about."
        session = await _save_cursor(session_id, cursor_index)

    return {
        "transcript": transcript,
        "intent": intent,
        "cursor_index": session.cursor_index,
        "current_email_id": current.id if current else None,
        "spoken_reply": reply,
        "session": session,
    }