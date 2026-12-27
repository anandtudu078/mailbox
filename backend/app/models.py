"""Pydantic models for triaged email and playback state."""

from enum import Enum

from pydantic import BaseModel


class TriageBucket(str, Enum):
    """Classification buckets used by the email triage flow."""

    URGENT = "URGENT"
    UNCERTAIN = "UNCERTAIN"
    FYI = "FYI"
    NOISE = "NOISE"


class EmailRecord(BaseModel):
    """A cleaned email and its triage result."""

    id: str
    session_id: str = "default"
    message_id: str | None = None
    sender: str
    subject: str
    body_clean: str
    received_at: str
    bucket: TriageBucket
    confidence: float
    summary: str
    spoken_summary: str | None = None
    summary_version: str | None = None
    action_item: str | None
    deadline: str | None
    queue_rank: int
    flagged: bool = False
    status: str = "ready"


class PlaybackSession(BaseModel):
    """User-specific position and preferences for an email playback queue."""

    session_id: str
    cursor_index: int = 0
    preferred_lang: str = "hi-IN"
    flagged_ids: list[str]
    skipped_ids: list[str]
    updated_at: str
    last_briefed_at: str | None = None