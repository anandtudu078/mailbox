"""Route-level checks using in-memory Mongo collection substitutes."""

from __future__ import annotations

import asyncio
import base64
from copy import deepcopy
import hashlib
import hmac
import json
from types import SimpleNamespace
import time
from typing import Any
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from backend.app import db
from backend.app.auth import token_digest
from backend.app.main import app
from backend.app.routes import inbox, voice
from backend.app.services.sarvam_client import SarvamAPIError, SarvamConfigurationError


class _FakeCursor:
    def __init__(self, documents: list[dict[str, Any]]) -> None:
        self.documents = deepcopy(documents)

    async def to_list(self, length: int | None = None) -> list[dict[str, Any]]:
        return self.documents if length is None else self.documents[:length]


class _FakeCollection:
    def __init__(self) -> None:
        self.documents: list[dict[str, Any]] = []
        self.indexes: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    @staticmethod
    def _matches(document: dict[str, Any], query: dict[str, Any]) -> bool:
        for field, expected in query.items():
            if isinstance(expected, dict) and "$ne" in expected:
                if document.get(field) == expected["$ne"]:
                    return False
            elif document.get(field) != expected:
                return False
        return True

    async def create_index(self, *args: Any, **kwargs: Any) -> None:
        self.indexes.append((args, kwargs))
        return None

    async def drop_index(self, _name: str) -> None:
        return None

    async def update_many(self, *_args: Any) -> None:
        return None

    async def find_one(self, query: dict[str, Any]) -> dict[str, Any] | None:
        return next(
            (deepcopy(document) for document in self.documents if self._matches(document, query)),
            None,
        )

    async def insert_one(self, document: dict[str, Any]) -> None:
        self.documents.append(deepcopy(document))

    def find(self, query: dict[str, Any]) -> _FakeCursor:
        return _FakeCursor(
            [document for document in self.documents if self._matches(document, query)]
        )

    async def replace_one(
        self,
        query: dict[str, Any],
        replacement: dict[str, Any],
        upsert: bool = False,
    ) -> None:
        for index, document in enumerate(self.documents):
            if self._matches(document, query):
                self.documents[index] = deepcopy(replacement)
                return
        if upsert:
            self.documents.append(deepcopy(replacement))

    async def update_one(
        self,
        query: dict[str, Any],
        update: dict[str, Any],
        upsert: bool = False,
    ) -> None:
        document = next(
            (item for item in self.documents if self._matches(item, query)),
            None,
        )
        inserted = document is None
        if inserted:
            if not upsert:
                return
            document = {key: value for key, value in query.items() if not isinstance(value, dict)}
            self.documents.append(document)

        if inserted:
            document.update(deepcopy(update.get("$setOnInsert", {})))
        for field, value in deepcopy(update.get("$inc", {})).items():
            document[field] = document.get(field, 0) + value
        for field, value in deepcopy(update.get("$set", {})).items():
            path = field.split(".")
            target = document
            for segment in path[:-1]:
                target = target.setdefault(segment, {})
            target[path[-1]] = value
        for email_id in update.get("$addToSet", {}).values():
            field = next(key for key, value in update["$addToSet"].items() if value == email_id)
            document.setdefault(field, [])
            if email_id not in document[field]:
                document[field].append(email_id)
        for field, value in update.get("$pull", {}).items():
            document[field] = [item for item in document.get(field, []) if item != value]

    async def count_documents(self, query: dict[str, Any]) -> int:
        return sum(self._matches(document, query) for document in self.documents)

    async def delete_one(self, query: dict[str, Any]) -> None:
        self.documents = [document for document in self.documents if not self._matches(document, query)]

    async def delete_many(self, query: dict[str, Any]) -> SimpleNamespace:
        before = len(self.documents)
        self.documents = [document for document in self.documents if not self._matches(document, query)]
        return SimpleNamespace(deleted_count=before - len(self.documents))


@pytest.fixture
def api_client(monkeypatch: pytest.MonkeyPatch):
    emails = _FakeCollection()
    sessions = _FakeCollection()
    raw_email_bodies = _FakeCollection()
    reply_drafts = _FakeCollection()
    auth_tokens = _FakeCollection()
    user_inboxes = _FakeCollection()
    rate_limits = _FakeCollection()
    user_id = "test-user"
    token = "test-guest-token"
    session_id = "default"
    user_inboxes.documents.append({"session_id": session_id, "user_id": user_id})
    auth_tokens.documents.append({
        "token_hash": token_digest(token),
        "user_id": user_id,
        "session_id": session_id,
        "expires_at": datetime.now(timezone.utc) + timedelta(days=1),
    })
    monkeypatch.setattr(inbox.settings, "resend_webhook_secret", "")
    monkeypatch.setattr(inbox.settings, "allow_unsigned_webhooks", True)
    monkeypatch.setattr(db, "get_emails_collection", lambda: emails)
    monkeypatch.setattr(db, "get_sessions_collection", lambda: sessions)
    monkeypatch.setattr(db, "get_raw_email_bodies_collection", lambda: raw_email_bodies)
    monkeypatch.setattr(db, "get_reply_drafts_collection", lambda: reply_drafts)
    monkeypatch.setattr(db, "get_auth_tokens_collection", lambda: auth_tokens)
    monkeypatch.setattr(db, "get_user_inboxes_collection", lambda: user_inboxes)
    monkeypatch.setattr(db, "get_rate_limits_collection", lambda: rate_limits)

    def classify(_: str, subject: str, body: str) -> dict[str, float]:
        content = f"{subject} {body}".casefold()
        if "verification" in content:
            return {"p_urgent": 0.9, "p_noise": 0.0, "confidence": 0.4}
        if any(term in content for term in ("confirmation needed", "electricity bill", "action required")):
            return {"p_urgent": 0.9, "p_noise": 0.0, "confidence": 0.95}
        if any(term in content for term in ("sale", "discount", "offer", "coupon", "deals", "savings")):
            return {"p_urgent": 0.0, "p_noise": 0.9, "confidence": 0.95}
        return {"p_urgent": 0.0, "p_noise": 0.0, "confidence": 0.95}

    monkeypatch.setattr(inbox.sarvam_client, "classify_email_prism", classify)
    monkeypatch.setattr(
        inbox.sarvam_client,
        "summarize_email_105b",
        lambda _sender, subject, _body, _language="en", _priority="FYI", **_kwargs: {
            "summary": f"Summary for {subject}.",
            "spoken_summary": f"Summary for {subject}.",
            "action_item": None,
            "deadline": None,
        },
    )
    monkeypatch.setattr(voice.sarvam_client, "synthesize_speech_bulbul", lambda *_, **__: b"audio")
    monkeypatch.setattr(
        voice.sarvam_client,
        "transcribe_command_saaras",
        lambda *_: "next",
    )

    with TestClient(app, headers={"Authorization": f"Bearer {token}"}) as client:
        client.app.state.sarvam_http_client = None
        yield client, emails, sessions


def _svix_headers(raw_body: bytes, secret: str, message_id: str = "msg_test") -> dict[str, str]:
    timestamp = str(int(time.time()))
    secret_bytes = base64.b64decode(secret.removeprefix("whsec_"))
    signed_content = b".".join((message_id.encode(), timestamp.encode(), raw_body))
    signature = base64.b64encode(
        hmac.new(secret_bytes, signed_content, hashlib.sha256).digest()
    ).decode()
    return {
        "svix-id": message_id,
        "svix-timestamp": timestamp,
        "svix-signature": f"v1,{signature}",
        "content-type": "application/json",
    }


def ingest_test_email(
    client: TestClient,
    *,
    session_id: str = "default",
    message_id: str = "test-message",
    subject: str = "A forwarded update",
    text: str = "Please review this update.",
) -> dict[str, Any]:
    """Create an isolated route-test email through the supported ingest API."""
    response = client.post(
        "/inbox/ingest",
        json={
            "from": "sender@example.test",
            "subject": subject,
            "text": text,
            "session_id": session_id,
            "message_id": message_id,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def register_test_alias(session_id: str, user_id: str = "test-user") -> None:
    """Provision an inbound alias for webhook route tests."""
    collection = db.get_user_inboxes_collection()
    if not any(item.get("session_id") == session_id for item in collection.documents):
        collection.documents.append({"session_id": session_id, "user_id": user_id})


def test_guest_session_is_tokenized_and_preseeded(api_client) -> None:
    client, emails, _ = api_client
    response = client.post("/auth/guest", json={"session_id": "guestdemo1"})

    assert response.status_code == 200
    guest = response.json()
    assert guest["demo_inbox"] is True
    assert guest["session_id"] == "guestdemo1"
    assert len(guest["access_token"]) > 32
    assert all(email["user_id"] == guest["user_id"] for email in emails.documents)

    client.headers["Authorization"] = f"Bearer {guest['access_token']}"
    queue = client.get(f"/inbox/queue?session_id={guest['session_id']}")
    assert queue.status_code == 200
    assert sum(len(items) for items in queue.json()["groups"].values()) == 3


def test_protected_inbox_requires_token_and_rejects_another_users_alias(api_client) -> None:
    client, _, _ = api_client
    unauthenticated = TestClient(app).get("/inbox/queue")
    assert unauthenticated.status_code == 401

    db.get_user_inboxes_collection().documents.append(
        {"session_id": "someoneelse", "user_id": "different-user"}
    )
    response = client.get("/inbox/queue?session_id=someoneelse")
    assert response.status_code == 403


def test_voice_command_is_rate_limited_per_authenticated_user(api_client) -> None:
    client, _, _ = api_client
    payload = {"session_id": "default", "transcript": "stop", "language": "en-IN"}
    for _ in range(30):
        response = client.post("/voice/command", json=payload)
        assert response.status_code == 200
    limited = client.post("/voice/command", json=payload)
    assert limited.status_code == 429


def test_voice_request_id_is_returned_for_followup_turns(api_client) -> None:
    client, _, _ = api_client
    response = client.post(
        "/voice/command",
        json={"session_id": "default", "transcript": "stop", "language": "bn-IN"},
        headers={
            "X-Voice-Request-Id": "followup-turn-2",
            "X-Voice-Turn-Id": "2",
            "X-Voice-Language": "bn-IN",
            "X-Voice-Stage": "agent",
        },
    )

    assert response.status_code == 200
    assert response.headers["X-Voice-Request-Id"] == "followup-turn-2"


@pytest.mark.parametrize(
    ("transcript", "expected_action"),
    [
        ("read the full mail", "read_full"),
        ("full", "read_full"),
        ("read full", "read_full"),
        ("yes, read it", "read_full"),
        ("yes read the full email", "read_full"),
        ("yeah", "read_full"),
        ("yep", "read_full"),
        ("sure", "read_full"),
        ("okay", "read_full"),
        ("read it", "read_full"),
        ("read more", "read_full"),
        ("haan", "read_full"),
        ("ji", "read_full"),
        ("haan padho", "read_full"),
        ("poora padho", "read_full"),
        ("pura padho", "read_full"),
        ("full padho", "read_full"),
        ("पूरा पढ़ो", "read_full"),
        ("हाँ", "read_full"),
        ("read the full mail estede", "read_full"),
        ("next", "next_email"),
        ("move to the next one", "next_email"),
        ("skip", "next_email"),
        ("pause", "stop"),
        ("stop", "stop"),
        ("draft", "open_reply_composer"),
    ],
)
def test_voice_command_shortcuts_route_common_transcripts(
    transcript: str,
    expected_action: str,
) -> None:
    payload = voice.VoiceAgentCommandRequest(
        session_id="command-session",
        transcript=transcript,
        active_email_id="active-email",
        briefing_followup=True,
    )

    assert voice._fast_voice_action(payload) == expected_action


def test_voice_command_near_miss_normalization_is_limited_to_explicit_full_mail_match() -> None:
    explicit_full_mail = voice.VoiceAgentCommandRequest(
        session_id="command-session",
        transcript="read it estede",
        active_email_id="active-email",
    )
    unrelated_instead = voice.VoiceAgentCommandRequest(
        session_id="command-session",
        transcript="show me the alternative instead",
        active_email_id="active-email",
    )

    assert voice._fast_voice_action(explicit_full_mail) == "read_full"
    assert voice._fast_voice_action(unrelated_instead) is None


def test_bare_yes_only_reads_full_mail_when_checkpoint_offer_is_active() -> None:
    without_prompt = voice.VoiceAgentCommandRequest(
        session_id="command-session",
        transcript="yes",
        active_email_id="active-email",
    )
    with_prompt = voice.VoiceAgentCommandRequest(
        session_id="command-session",
        transcript="yes",
        active_email_id="active-email",
        briefing_followup=True,
    )

    assert voice._fast_voice_action(without_prompt) is None
    assert voice._fast_voice_action(with_prompt) == "read_full"


@pytest.mark.parametrize("transcript", ["yes read the full email", "yes"])
def test_voice_command_checkpoint_affirmatives_read_active_email(
    api_client,
    transcript: str,
) -> None:
    client, _, _ = api_client
    email = ingest_test_email(
        client,
        message_id=f"checkpoint-{transcript.replace(' ', '-')}",
    )

    response = client.post(
        "/voice/command",
        json={
            "session_id": "default",
            "transcript": transcript,
            "language": "en-IN",
            "active_email_id": email["id"],
            "last_prompt_type": "awaiting_command",
        },
    )

    assert response.status_code == 200, response.text
    assert response.json()["action"] == "read_full"
    assert response.json()["email_ids"] == [email["id"]]


def test_archived_email_is_persistently_excluded_from_queue(api_client) -> None:
    client, emails, _ = api_client
    email = ingest_test_email(client, message_id="archive-queue-email")
    first_queue = client.get("/inbox/queue?session_id=default")
    assert any(
        record["id"] == email["id"]
        for records in first_queue.json()["groups"].values()
        for record in records
    )

    archived = client.post(
        f"/inbox/{email['id']}/archive?session_id=default"
    )

    assert archived.status_code == 200, archived.text
    assert archived.json()["is_archived"] is True
    stored_email = next(record for record in emails.documents if record["id"] == email["id"])
    assert stored_email["is_archived"] is True
    refreshed_queue = client.get("/inbox/queue?session_id=default")
    assert refreshed_queue.status_code == 200
    assert all(
        record["id"] != email["id"]
        for records in refreshed_queue.json()["groups"].values()
        for record in records
    )


def test_demo_endpoint_is_removed_and_new_inbox_is_empty(api_client) -> None:
    client, emails, _ = api_client

    response = client.post("/inbox/demo")

    assert response.status_code == 404
    queue = client.get("/inbox/queue?session_id=default")
    assert queue.status_code == 200
    assert queue.json()["groups"] == {"URGENT": [], "UNCERTAIN": [], "FYI": [], "NOISE": []}
    assert emails.documents == []


def test_queue_new_badges_follow_session_last_briefed_timestamp(api_client) -> None:
    client, _, sessions = api_client
    stored = ingest_test_email(
        client,
        session_id="delta-queue-session",
        message_id="delta-queue-email",
    )
    client.get("/inbox/queue?session_id=delta-queue-session")
    session = next(item for item in sessions.documents if item["session_id"] == "delta-queue-session")
    session["last_briefed_at"] = "2026-01-01T00:00:00+00:00"

    queue = client.get("/inbox/queue?session_id=delta-queue-session")

    assert queue.status_code == 200
    assert queue.json()["session"]["last_briefed_at"] == "2026-01-01T00:00:00+00:00"
    assert queue.json()["groups"][stored["bucket"]][0]["is_new"] is True


def test_briefing_started_persists_last_briefed_at_and_clears_new_badges(api_client) -> None:
    client, _, sessions = api_client
    stored = ingest_test_email(
        client,
        session_id="delta-start-session",
        message_id="delta-start-email",
    )

    started = client.post("/inbox/briefing/started?session_id=delta-start-session")

    assert started.status_code == 200
    last_briefed_at = started.json()["last_briefed_at"]
    session = next(item for item in sessions.documents if item["session_id"] == "delta-start-session")
    assert session["last_briefed_at"] == last_briefed_at
    queue = client.get("/inbox/queue?session_id=delta-start-session")
    assert queue.json()["groups"][stored["bucket"]][0]["is_new"] is False


def test_voice_catch_up_routes_only_delta_and_updates_timestamp(api_client, monkeypatch: pytest.MonkeyPatch) -> None:
    client, _, sessions = api_client
    first = ingest_test_email(
        client,
        session_id="delta-command-session",
        message_id="delta-command-one",
        subject="Old notice",
        text="Routine account update.",
    )
    second = ingest_test_email(
        client,
        session_id="delta-command-session",
        message_id="delta-command-two",
        subject="Urgent approval",
        text="Please approve the invoice today.",
    )
    prior_briefing = "2026-01-01T00:00:00+00:00"
    client.get("/inbox/queue?session_id=delta-command-session")
    session = next(item for item in sessions.documents if item["session_id"] == "delta-command-session")
    session["last_briefed_at"] = prior_briefing
    captured: dict[str, Any] = {}

    def route_command(
        transcript,
        language,
        metadata,
        today_count,
        active_email_id=None,
        active_email=None,
        pending_draft=None,
        *,
        delta_emails=0,
        last_briefed_at=None,
        request_id=None,
    ):
        captured.update(
            transcript=transcript,
            delta_emails=delta_emails,
            last_briefed_at=last_briefed_at,
            new_ids=[email["id"] for email in metadata if email.get("is_new")],
        )
        return {
            "action": "play_all",
            "email_ids": [first["id"], second["id"]],
            "draft_body": None,
            "language": None,
            "spoken_reply": "Starting your briefing.",
        }

    monkeypatch.setattr(voice.sarvam_client, "route_voice_command", route_command)
    response = client.post(
        "/voice/command",
        json={
            "session_id": "delta-command-session",
            "transcript": "Catch me up, what's new?",
            "language": "en-IN",
        },
    )

    assert response.status_code == 200, response.text
    result = response.json()
    assert captured["delta_emails"] == 2
    assert captured["last_briefed_at"] == prior_briefing
    assert set(captured["new_ids"]) == {first["id"], second["id"]}
    assert result["action"] == "play_filtered"
    assert set(result["email_ids"]) == {first["id"], second["id"]}
    assert "2 new emails" in result["spoken_reply"]
    session = next(item for item in sessions.documents if item["session_id"] == "delta-command-session")
    assert session["last_briefed_at"] > prior_briefing


def test_voice_catch_up_with_no_delta_speaks_caught_up_and_follow_up_does_not_advance_timestamp(
    api_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _, sessions = api_client
    ingest_test_email(
        client,
        session_id="delta-empty-session",
        message_id="delta-empty-email",
    )
    prior_briefing = "2040-01-01T00:00:00+00:00"
    client.get("/inbox/queue?session_id=delta-empty-session")
    session = next(item for item in sessions.documents if item["session_id"] == "delta-empty-session")
    session["last_briefed_at"] = prior_briefing

    def route_command(*_args, **_kwargs):
        return {
            "action": "speak_reply",
            "email_ids": [],
            "draft_body": None,
            "language": None,
            "spoken_reply": "A generic response.",
        }

    monkeypatch.setattr(voice.sarvam_client, "route_voice_command", route_command)
    catch_up = client.post(
        "/voice/command",
        json={"session_id": "delta-empty-session", "transcript": "Any new emails?"},
    )

    assert catch_up.status_code == 200
    assert catch_up.json()["action"] == "speak_reply"
    assert catch_up.json()["spoken_reply"] == "You're all caught up—no new urgent emails since your last briefing."
    session = next(item for item in sessions.documents if item["session_id"] == "delta-empty-session")
    assert session["last_briefed_at"] == prior_briefing

    follow_up = client.post(
        "/voice/command",
        json={"session_id": "delta-empty-session", "transcript": "Who sent the last one?"},
    )
    assert follow_up.status_code == 200
    assert session["last_briefed_at"] == prior_briefing


def test_full_voice_briefing_advances_last_briefed_timestamp(api_client, monkeypatch: pytest.MonkeyPatch) -> None:
    client, _, sessions = api_client
    ingest_test_email(
        client,
        session_id="full-briefing-session",
        message_id="full-briefing-email",
    )
    client.get("/inbox/queue?session_id=full-briefing-session")
    session = next(item for item in sessions.documents if item["session_id"] == "full-briefing-session")
    session["last_briefed_at"] = "2026-01-01T00:00:00+00:00"

    monkeypatch.setattr(
        voice.sarvam_client,
        "route_voice_command",
        lambda *_args, **_kwargs: {
            "action": "play_all",
            "email_ids": [],
            "draft_body": None,
            "language": None,
            "spoken_reply": "Starting the full briefing.",
        },
    )
    response = client.post(
        "/voice/command",
        json={"session_id": "full-briefing-session", "transcript": "Read all my mail"},
    )

    assert response.status_code == 200
    assert session["last_briefed_at"] > "2026-01-01T00:00:00+00:00"


def test_ingest_eml_flag_dictate_and_voice_command(api_client) -> None:
    client, emails, sessions = api_client
    eml = (
        b"From: Service Desk <desk@example.test>\r\n"
        b"Subject: Account note\r\n"
        b"Message-ID: <route-test@example.test>\r\n"
        b"Content-Type: text/html; charset=utf-8\r\n\r\n"
        b"<p>Hello Anand</p><script>discard this</script>"
    )

    response = client.post(
        "/inbox/ingest?session_id=route-session",
        content=eml,
        headers={"content-type": "message/rfc822"},
    )
    assert response.status_code == 200
    assert response.json()["id"] == "route-test@example.test"
    assert response.json()["body_clean"] == "Hello Anand"

    flag_response = client.post("/session/flag/route-test@example.test?session_id=route-session")
    assert flag_response.status_code == 200
    assert flag_response.json()["email"]["flagged"] is True
    assert sessions.documents[0]["flagged_ids"] == ["route-test@example.test"]

    queue_response = client.get("/inbox/queue?session_id=route-session")
    assert queue_response.status_code == 200
    assert queue_response.json()["cursor"]["current_email_id"] == "route-test@example.test"
    assert queue_response.json()["groups"]["FYI"][0]["id"] == "route-test@example.test"

    dictate_response = client.get("/dictate/route-test@example.test?session_id=route-session")
    assert dictate_response.content == b"audio"
    assert dictate_response.headers["content-type"] == "audio/wav"

    command_response = client.post(
        "/voice/command",
        files={"audio": ("command.webm", b"webm audio", "audio/webm")},
        data={"session_id": "route-session"},
    )
    assert command_response.status_code == 200
    assert command_response.json()["intent"] == "next"
    assert command_response.json()["cursor_index"] == 1
    assert emails.documents[0]["flagged"] is True


def test_full_email_audio_is_explicit_session_scoped_and_translated(
    api_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _, _ = api_client
    stored = ingest_test_email(
        client,
        session_id="full-audio-session",
        message_id="full-audio-message",
        subject="Complete notice",
        text="First paragraph. Please review the complete details below.",
    )
    speech_calls: list[tuple[str, str]] = []
    translation_calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        voice.sarvam_client,
        "synthesize_speech_bulbul",
        lambda text, language, **_kwargs: speech_calls.append((text, language)) or b"summary-audio",
    )
    monkeypatch.setattr(
        voice.sarvam_client,
        "translate_full_content",
        lambda text, language: translation_calls.append((text, language)) or "अनुवादित पूरा ईमेल।",
    )
    monkeypatch.setattr(
        voice.sarvam_client,
        "synthesize_full_email_bulbul",
        lambda text, language, **_kwargs: speech_calls.append((text, language)) or b"full-audio",
    )

    summary_response = client.get(
        f"/dictate/{stored['id']}?session_id=full-audio-session&lang=en-IN"
    )
    full_response = client.get(
        f"/dictate/{stored['id']}?session_id=full-audio-session&lang=hi-IN&full=true"
    )
    wrong_session_response = client.get(
        f"/dictate/{stored['id']}?session_id=other-session&full=true"
    )

    assert summary_response.content == b"summary-audio"
    assert speech_calls[0][0] == "Summary for Complete notice."
    assert full_response.content == b"full-audio"
    assert translation_calls == [
        ("First paragraph. Please review the complete details below.", "hi-IN")
    ]
    assert speech_calls[1] == ("अनुवादित पूरा ईमेल।", "hi-IN")
    assert wrong_session_response.status_code == 404


def test_voice_command_router_returns_full_and_next_email_actions(
    api_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _, _ = api_client
    stored = ingest_test_email(
        client,
        session_id="interactive-voice-session",
        message_id="interactive-voice-email",
    )

    def route_command(transcript, *_args, **_kwargs):
        if transcript == "read it":
            return {
                "action": "read_full",
                "email_ids": [stored["id"]],
                "draft_body": None,
                "language": None,
                "spoken_reply": "",
            }
        return {
            "action": "next_email",
            "email_ids": [],
            "draft_body": None,
            "language": None,
            "spoken_reply": "",
        }

    monkeypatch.setattr(voice.sarvam_client, "route_voice_command", route_command)
    full_response = client.post(
        "/voice/command",
        json={
            "session_id": "interactive-voice-session",
            "transcript": "read it",
            "active_email_id": stored["id"],
        },
    )
    next_response = client.post(
        "/voice/command",
        json={
            "session_id": "interactive-voice-session",
            "transcript": "next email",
            "active_email_id": stored["id"],
        },
    )

    assert full_response.status_code == next_response.status_code == 200
    assert full_response.json()["action"] == "read_full"
    assert full_response.json()["email_ids"] == [stored["id"]]
    assert full_response.json()["spoken_reply"] == stored["body_clean"]
    assert next_response.json()["action"] == "next_email"
    assert next_response.json()["spoken_reply"] == ""


def test_exact_playback_voice_commands_skip_sarvam_105b(
    api_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _, _ = api_client
    stored = ingest_test_email(
        client,
        session_id="instant-voice-session",
        message_id="instant-voice-message",
        text="The complete message body for replay.",
    )

    def unexpected_llm_call(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise AssertionError("exact playback command should not call Sarvam 105B")

    monkeypatch.setattr(voice.sarvam_client, "route_voice_command", unexpected_llm_call)
    shared = {"session_id": "instant-voice-session", "active_email_id": stored["id"]}

    stop = client.post("/voice/command", json={**shared, "transcript": "hold on"})
    next_email = client.post("/voice/command", json={**shared, "transcript": "next mail"})
    read_full = client.post(
        "/voice/command",
        json={**shared, "transcript": "okay", "briefing_followup": True},
    )
    repeat = client.post("/voice/command", json={**shared, "transcript": "say that again"})

    assert [response.json()["action"] for response in (stop, next_email, read_full, repeat)] == [
        "stop",
        "next_email",
        "read_full",
        "repeat",
    ]
    assert read_full.json()["spoken_reply"] == stored["body_clean"]
    assert repeat.json()["email_ids"] == [stored["id"]]


def test_streamed_bulbul_route_returns_mp3_chunks_and_caches_audio(
    api_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, emails, _ = api_client
    stored = ingest_test_email(
        client,
        session_id="streaming-audio-session",
        message_id="streaming-audio-message",
        subject="Streaming summary",
    )
    requested: list[tuple[str, str]] = []

    class FakeAudioStream:
        async def aiter_bytes(self):
            yield b"mp3-first-"
            yield b"mp3-second"

        async def aclose(self) -> None:
            return None

    async def open_stream(
        text: str, language: str, _http_client: Any, **_kwargs: Any
    ) -> FakeAudioStream:
        requested.append((text, language))
        return FakeAudioStream()

    monkeypatch.setattr(voice.sarvam_client, "open_bulbul_stream", open_stream)
    response = client.get(
        f"/dictate/{stored['id']}",
        params={"session_id": "streaming-audio-session", "lang": "en-IN", "stream": "true"},
    )

    assert response.status_code == 200
    assert response.headers["content-type"] == "audio/mpeg"
    assert response.content == b"mp3-first-mp3-second"
    assert requested == [("Summary for Streaming summary.", "en-IN")]
    saved = next(document for document in emails.documents if document["id"] == stored["id"])
    assert any(value == base64.b64encode(response.content).decode("ascii") for value in saved["audio_cache"].values())


def test_fixed_voice_cues_use_the_streamed_bulbul_profile(
    api_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _, _ = api_client
    client.app.state.sarvam_http_client = object()
    requested: list[tuple[str, str]] = []

    class FakeAudioStream:
        async def aiter_bytes(self):
            yield b"cue-mp3"

        async def aclose(self) -> None:
            return None

    async def open_stream(
        text: str, language: str, _http_client: Any, **_kwargs: Any
    ) -> FakeAudioStream:
        requested.append((text, language))
        return FakeAudioStream()

    monkeypatch.setattr(voice.sarvam_client, "open_bulbul_stream", open_stream)
    response = client.get("/voice/cue/acknowledgement", params={"lang": "en"})
    cached_response = client.get("/voice/cue/acknowledgement", params={"lang": "en-IN"})
    hindi_response = client.get("/voice/cue/acknowledgement", params={"lang": "hi-IN"})

    assert response.status_code == 200
    assert response.headers["content-type"] == "audio/mpeg"
    assert response.headers["cache-control"] == "private, max-age=86400"
    assert response.content == b"cue-mp3"
    assert cached_response.content == b"cue-mp3"
    assert hindi_response.status_code == 200
    assert requested == [("Yes, go ahead.", "en-IN"), ("जी, बताइए।", "hi-IN")]


def test_streamed_bulbul_synthesizes_each_summary_sentence_separately(
    api_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _, _ = api_client
    stored = ingest_test_email(
        client,
        session_id="sentence-stream-session",
        message_id="sentence-stream-message",
        subject="Sentence streaming",
        text="First sentence. Second sentence!",
    )
    requested: list[str] = []

    async def generate_spoken_briefing(*_args: Any, **_kwargs: Any) -> dict[str, str]:
        return {"spoken_summary": "First sentence. Second sentence!"}

    class FakeAudioStream:
        def __init__(self, text: str) -> None:
            self.text = text

        async def aiter_bytes(self):
            yield self.text.encode("utf-8")

        async def aclose(self) -> None:
            return None

    async def open_stream(
        text: str, _language: str, _http_client: Any, **_kwargs: Any
    ) -> FakeAudioStream:
        requested.append(text)
        return FakeAudioStream(text)

    monkeypatch.setattr(voice, "generate_spoken_briefing", generate_spoken_briefing)
    monkeypatch.setattr(voice.sarvam_client, "open_bulbul_stream", open_stream)
    response = client.get(
        f"/dictate/{stored['id']}",
        params={
            "session_id": "sentence-stream-session",
            "lang": "en-IN",
            "stream": "true",
            "full": "true",
        },
    )

    assert response.status_code == 200
    assert response.content == b"First sentence.Second sentence!"
    assert requested == ["First sentence.", "Second sentence!"]


def test_ingestion_passes_full_body_and_extracted_attachment_text_to_105b(
    api_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, emails, _ = api_client
    body = "Opening note. " + ("Routine details. " * 650) + "BOTTOM_LINE: confirm by 6 PM."
    attachment = "Prism attachment extract: approval amount is ₹42,000, due Friday."
    captured: list[str] = []

    def summarize(
        _sender: str,
        _subject: str,
        full_email: str,
        _language: str = "en",
        _priority: str = "FYI",
        **_kwargs: Any,
    ) -> dict[str, str | None]:
        captured.append(full_email)
        return {
            "summary": "The update needs confirmation by 6 PM.",
            "spoken_summary": "The update needs confirmation by 6 PM.",
            "action_item": None,
            "deadline": None,
        }

    monkeypatch.setattr(inbox.sarvam_client, "summarize_email_105b", summarize)
    response = client.post(
        "/inbox/ingest",
        json={
            "from": "sender@example.test",
            "subject": "Complete message review",
            "text": body,
            "attachment_text": [attachment],
            "session_id": "complete-input",
        },
    )

    assert response.status_code == 200
    assert len(captured) == 1
    assert "BOTTOM_LINE: confirm by 6 PM." in captured[0]
    assert "Prism-extracted attachment text:" in captured[0]
    assert attachment in captured[0]


def test_inbound_webhook_extracts_session_and_deduplicates_html_email(api_client) -> None:
    client, emails, _ = api_client
    register_test_alias("ab12cd34")
    payload = {
        "to": ["inbox-ab12cd34@mail.example.test"],
        "from": "sender@example.test",
        "subject": "Forwarded update",
        "html": "<html><style>.x{display:none}</style><script>ignore()</script><p>Read this update</p></html>",
        "message_id": "provider-message-123",
    }

    first = client.post("/webhooks/inbound", json=payload)
    duplicate = client.post("/webhooks/inbound", json=payload)

    assert first.status_code == duplicate.status_code == 200
    assert first.json()["status"] == "processing"
    assert first.json()["id"] == "provider-message-123"
    assert first.json()["session_id"] == "ab12cd34"
    assert first.json()["body_clean"] == ""
    assert duplicate.json()["status"] == "ready"
    assert len(emails.documents) == 1
    assert emails.documents[0]["status"] == "ready"
    assert emails.documents[0]["body_clean"] == "Read this update"
    assert emails.documents[0]["spoken_summary"] == "Summary for Forwarded update."
    assert client.get("/inbox/queue?session_id=ab12cd34").json()["groups"]["FYI"][0]["id"] == "provider-message-123"
    assert client.get("/inbox/queue?session_id=otheruser").json()["groups"]["FYI"] == []

    other_session_payload = {**payload, "to": ["inbox-8765zzab@mail.example.test"]}
    other_session = client.post("/webhooks/inbound", json=other_session_payload)
    assert other_session.status_code == 200
    assert other_session.json() == {"status": "ignored", "reason": "unknown_recipient"}
    assert len(emails.documents) == 1
    assert client.get("/dictate/provider-message-123?session_id=otheruser").status_code == 404


def test_resend_email_received_fetches_body_and_deduplicates(
    api_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, emails, _ = api_client
    register_test_alias("resend12")
    monkeypatch.setattr(inbox.settings, "resend_api_key", "resend-test-key")
    fetches: list[str] = []

    def fetch_received_email(*, email_id: str) -> dict[str, str]:
        fetches.append(email_id)
        return {
            "text": "",
            "html": "<html><style>.hide{display:none}</style><p>Fetched body</p></html>",
            "created_at": "2026-12-26T12:00:00Z",
        }

    monkeypatch.setattr(
        inbox,
        "resend",
        SimpleNamespace(
            api_key="",
            Emails=SimpleNamespace(Receiving=SimpleNamespace(get=fetch_received_email)),
        ),
    )
    event = {
        "type": "email.received",
        "data": {
            "email_id": "resend-email-123",
            "from": "sender@example.test",
            "to": ["inbox-resend12@mail.example.test"],
            "subject": "Resend delivery",
            "message_id": "provider-message-456",
        },
    }

    first = client.post("/webhooks/inbound", json=event)
    duplicate = client.post("/webhooks/inbound", json=event)

    assert first.status_code == duplicate.status_code == 200
    assert first.json()["status"] == "processing"
    assert first.json()["id"] == "resend-email-123"
    assert first.json()["session_id"] == "resend12"
    assert first.json()["message_id"] == "provider-message-456"
    assert first.json()["body_clean"] == ""
    assert duplicate.json()["status"] == "ready"
    assert len(emails.documents) == 1
    assert emails.documents[0]["status"] == "ready"
    assert emails.documents[0]["body_clean"] == "Fetched body"
    assert emails.documents[0]["received_at"] == "2026-12-26T12:00:00Z"
    assert fetches == ["resend-email-123"]


def test_inbound_webhook_ignores_other_resend_events(api_client) -> None:
    client, emails, _ = api_client

    response = client.post("/webhooks/inbound", json={"type": "email.bounced", "data": {}})

    assert response.status_code == 200
    assert response.json() == {"status": "ignored"}
    assert emails.documents == []


def test_resend_event_accepts_explicit_top_level_session_id(
    api_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, emails, _ = api_client
    register_test_alias("local-session")
    monkeypatch.setattr(inbox.settings, "resend_api_key", "resend-test-key")
    monkeypatch.setattr(
        inbox,
        "resend",
        SimpleNamespace(
            api_key="",
            Emails=SimpleNamespace(
                Receiving=SimpleNamespace(
                    get=lambda **_: {"text": "Email for local session", "html": None}
                )
            ),
        ),
    )
    event = {
        "type": "email.received",
        "session_id": "local-session",
        "data": {
            "email_id": "resend-local-123",
            "from": "sender@example.test",
            "to": ["test@example.test"],
            "subject": "Local test",
        },
    }

    response = client.post("/webhooks/inbound", json=event)

    assert response.status_code == 200
    assert response.json()["session_id"] == "local-session"
    assert response.json()["status"] == "processing"


def test_resend_webhook_reports_missing_key_and_fetch_failures(
    api_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, emails, _ = api_client
    register_test_alias("resend12")
    monkeypatch.setattr(inbox.settings, "resend_api_key", "")
    event = {
        "type": "email.received",
        "data": {
            "email_id": "resend-email-123",
            "from": "sender@example.test",
            "to": "inbox-resend12@mail.example.test",
            "subject": "Resend delivery",
            "message_id": "provider-message-456",
        },
    }

    missing_key = client.post("/webhooks/inbound", json=event)
    assert missing_key.status_code == 200
    assert missing_key.json()["status"] == "processing"
    assert next(
        doc for doc in emails.documents if doc["id"] == "resend-email-123"
    )["status"] == "failed"

    monkeypatch.setattr(inbox.settings, "resend_api_key", "resend-test-key")
    monkeypatch.setattr(
        inbox,
        "resend",
        SimpleNamespace(
            api_key="",
            Emails=SimpleNamespace(
                Receiving=SimpleNamespace(get=lambda **_: (_ for _ in ()).throw(RuntimeError("provider unavailable")))
            ),
        ),
    )
    second_event = deepcopy(event)
    second_event["data"]["email_id"] = "resend-email-124"
    second_event["data"]["message_id"] = "provider-message-457"
    failed_fetch = client.post("/webhooks/inbound", json=second_event)
    assert failed_fetch.status_code == 200
    assert failed_fetch.json()["status"] == "processing"
    assert next(
        doc for doc in emails.documents if doc["id"] == "resend-email-124"
    )["status"] == "failed"


def test_direct_json_ingest_uses_request_session_and_unsigned_webhook_policy(
    api_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, emails, _ = api_client
    direct = client.post(
        "/inbox/ingest",
        json={
            "from": "direct@example.test",
            "subject": "Direct email",
            "text": "A plain text message.",
            "session_id": "direct-user",
            "message_id": "direct-message",
        },
    )
    assert direct.status_code == 200
    assert direct.json()["session_id"] == "direct-user"
    assert direct.json()["body_clean"] == "A plain text message."

    monkeypatch.setattr(inbox.settings, "allow_unsigned_webhooks", False)
    rejected_unsigned = client.post(
        "/webhooks/inbound?session_id=secret-user",
        json={"from": "s@example.test", "subject": "Secured", "text": "Hi", "message_id": "secure-1"},
    )
    assert rejected_unsigned.status_code == 401

    monkeypatch.setattr(inbox.settings, "allow_unsigned_webhooks", True)
    register_test_alias("secret-user")
    allowed_unsigned = client.post(
        "/webhooks/inbound?session_id=secret-user",
        json={"from": "s@example.test", "subject": "Secured", "text": "Hi", "message_id": "secure-1"},
    )
    assert allowed_unsigned.status_code == 200
    assert len(emails.documents) == 2


def test_inbound_webhook_requires_valid_svix_signature(
    api_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, emails, _ = api_client
    register_test_alias("signed12")
    secret = "whsec_dGVzdF9zZWNyZXQ="
    monkeypatch.setattr(inbox.settings, "resend_webhook_secret", secret)
    event = {
        "to": ["inbox-signed12@mail.example.test"],
        "from": "sender@example.test",
        "subject": "Signed webhook",
        "text": "Verified body.",
        "message_id": "signed-message",
    }
    raw_body = json.dumps(event, separators=(",", ":")).encode()
    signature_headers = _svix_headers(raw_body, secret)

    valid = client.post("/webhooks/inbound", content=raw_body, headers=signature_headers)
    missing_headers = client.post("/webhooks/inbound", content=raw_body)
    invalid_signature = client.post(
        "/webhooks/inbound",
        content=raw_body + b" ",
        headers=signature_headers,
    )

    assert valid.status_code == 200
    assert valid.json()["session_id"] == "signed12"
    assert valid.json()["status"] == "processing"
    assert missing_headers.status_code == 401
    assert invalid_signature.status_code == 401
    assert len(emails.documents) == 1


def test_webhook_uses_svix_id_for_deduplication_when_message_id_is_missing(
    api_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, emails, _ = api_client
    register_test_alias("svix1234")
    classify_email = inbox.sarvam_client.classify_email_prism
    classify_calls: list[str] = []

    def classify_once(sender: str, subject: str, body: str) -> dict[str, float]:
        classify_calls.append(subject)
        return classify_email(sender, subject, body)

    monkeypatch.setattr(inbox.sarvam_client, "classify_email_prism", classify_once)
    payload = {
        "to": "inbox-svix1234@mail.example.test",
        "from": "sender@example.test",
        "subject": "No provider message id",
        "text": "This body is processed only once.",
    }
    headers = {"svix-id": "svix-delivery-123"}

    first = client.post("/webhooks/inbound", json=payload, headers=headers)
    duplicate = client.post("/webhooks/inbound", json=payload, headers=headers)

    assert first.status_code == duplicate.status_code == 200
    assert first.json()["status"] == "processing"
    assert duplicate.json()["status"] == "ready"
    assert len(emails.documents) == 1
    assert emails.documents[0]["message_id"] == "svix-delivery-123"
    assert classify_calls == ["No provider message id"]
    assert db.get_raw_email_bodies_collection().documents == []


def test_clear_inbox_deletes_only_requested_session(api_client) -> None:
    client, emails, _ = api_client
    first = ingest_test_email(client, session_id="clear-me", message_id="clear-email-1")
    cached_audio = client.get(
        f"/dictate/{first['id']}",
        params={"session_id": "clear-me"},
    )
    assert cached_audio.status_code == 200
    assert emails.documents[0].get("audio_cache")
    ingest_test_email(client, session_id="keep-me", message_id="keep-email")
    raw_bodies = db.get_raw_email_bodies_collection()
    raw_bodies.documents.extend(
        [
            {"session_id": "clear-me", "user_id": "test-user", "email_id": first["id"]},
            {"session_id": "keep-me", "user_id": "test-user", "email_id": "keep-email"},
        ]
    )
    db.get_reply_drafts_collection().documents.extend(
        [
            {"session_id": "clear-me", "user_id": "test-user", "email_id": first["id"], "body": "old draft"},
            {"session_id": "keep-me", "user_id": "test-user", "email_id": "keep-email", "body": "keep draft"},
        ]
    )

    response = client.delete("/inbox/clear?session_id=clear-me")

    assert response.status_code == 200
    assert response.json() == {"deleted_count": 1}
    assert [document["session_id"] for document in emails.documents] == ["keep-me"]
    assert [document["session_id"] for document in raw_bodies.documents] == ["keep-me"]
    assert [document["session_id"] for document in db.get_reply_drafts_collection().documents] == ["keep-me"]


def test_init_indexes_configures_seventy_two_hour_raw_body_ttl(api_client, monkeypatch: pytest.MonkeyPatch) -> None:
    emails = _FakeCollection()
    sessions = _FakeCollection()
    raw_bodies = _FakeCollection()
    reply_drafts = _FakeCollection()
    monkeypatch.setattr(db, "get_emails_collection", lambda: emails)
    monkeypatch.setattr(db, "get_sessions_collection", lambda: sessions)
    monkeypatch.setattr(db, "get_raw_email_bodies_collection", lambda: raw_bodies)
    monkeypatch.setattr(db, "get_reply_drafts_collection", lambda: reply_drafts)

    asyncio.run(db.init_indexes())

    assert any(
        args == ("raw_html_expires_at",)
        and kwargs.get("expireAfterSeconds") == 0
        for args, kwargs in raw_bodies.indexes
    )


def test_inbound_webhook_rejects_payloads_over_five_megabytes(api_client) -> None:
    client, emails, _ = api_client

    response = client.post(
        "/webhooks/inbound",
        content=b" " * (5 * 1024 * 1024 + 1),
        headers={"content-type": "application/json"},
    )

    assert response.status_code == 413
    assert emails.documents == []


def test_email_translation_translates_summary_and_optional_action_item(
    api_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, emails, _ = api_client
    email_response = ingest_test_email(client, message_id="translation-test")
    email = emails.documents[0]
    email["action_item"] = "Review the invitation."
    calls: list[tuple[str, str]] = []

    def translate(text: str, language: str) -> str:
        calls.append((text, language))
        return f"{language}: {text}"

    monkeypatch.setattr(inbox.sarvam_client, "translate_text", translate)
    response = client.post(
        f"/inbox/{email_response['id']}/translate",
        json={"target_language_code": "hi-IN"},
    )

    assert response.status_code == 200
    assert response.json()["summary"] == f"hi-IN: {email['summary']}"
    assert response.json()["action_item"] == "hi-IN: Review the invitation."
    assert calls == [(email["summary"], "hi-IN"), ("Review the invitation.", "hi-IN")]
    assert email["translations"]["hi-IN"] == response.json()["summary"]


def test_localized_briefing_uses_requested_language_priority_and_session(
    api_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, emails, _ = api_client
    stored = ingest_test_email(
        client,
        session_id="briefing-session",
        message_id="localized-briefing",
        subject="Interview confirmation needed",
        text="Please confirm your interview time today.",
    )
    calls: list[tuple[str, ...]] = []

    def translate_full_content(full_email: str, language: str) -> str:
        calls.append(("translate", full_email, language))
        return f"Translated full email in {language}: {full_email}"

    def summarize(
        sender: str,
        subject: str,
        body: str,
        language: str = "en",
        priority: str = "FYI",
        **_kwargs: Any,
    ) -> dict[str, str | None]:
        calls.append(("summarize", sender, subject, body, language, priority))
        return {
            "summary": f"{language}: a friendly heads-up.",
            "spoken_summary": f"{language}: a friendly heads-up.",
            "action_item": "Confirm today",
            "deadline": "today",
        }

    monkeypatch.setattr(inbox.sarvam_client, "translate_full_content", translate_full_content)
    monkeypatch.setattr(inbox.sarvam_client, "summarize_email_105b", summarize)
    response = client.post(
        f"/inbox/{stored['id']}/briefing?session_id=briefing-session&language=hinglish&voice_vibe=warm",
        json={"language": "hinglish", "voice_vibe": "warm"},
    )

    assert response.status_code == 200
    assert response.json()["summary"] == "hinglish: a friendly heads-up."
    assert response.json()["target_language_code"] == "hinglish"
    assert response.json()["voice_vibe"] == "warm"
    assert calls[0][0] == "translate"
    assert "Sender: " + stored["sender"] in calls[0][1]
    assert "Subject: " + stored["subject"] in calls[0][1]
    assert "Please confirm your interview time today." in calls[0][1]
    assert calls[0][2] == "hinglish"
    assert calls[1] == (
        "summarize",
        "",
        "",
        f"Translated full email in hinglish: {calls[0][1]}",
        "hinglish",
        "URGENT",
    )
    assert emails.documents[0]["spoken_summaries"]["v11_voice_vibe:hinglish:warm"] == response.json()["summary"]
    assert client.post(
        f"/inbox/{stored['id']}/briefing?session_id=another-session",
        json={"language": "hi-IN"},
    ).status_code == 404


def test_inbox_briefing_returns_fallback_for_empty_session(api_client) -> None:
    client, _, _ = api_client

    response = client.get("/inbox/briefing?session_id=empty-briefing-session")

    assert response.status_code == 200
    assert response.json() == {
        "session_id": "empty-briefing-session",
        "summary": "Your inbox is clear. No emails are ready for a briefing yet.",
        "email_count": 0,
    }


def test_inbox_briefing_uses_only_ready_emails_from_requested_session(api_client) -> None:
    client, _, _ = api_client
    own_email = ingest_test_email(
        client,
        session_id="own-briefing-session",
        message_id="own-briefing-message",
        subject="Interview confirmation needed",
        text="Please confirm your interview time today.",
    )
    ingest_test_email(
        client,
        session_id="other-briefing-session",
        message_id="other-briefing-message",
        subject="Private order update",
        text="Your order has shipped.",
    )

    response = client.get("/inbox/briefing?session_id=own-briefing-session")

    assert response.status_code == 200
    assert response.json()["session_id"] == "own-briefing-session"
    assert response.json()["email_count"] == 1
    assert response.json()["summary"].startswith("1 email is ready for your briefing.")
    assert own_email["summary"] in response.json()["summary"]
    assert "Private order update" not in response.json()["summary"]


def test_inbox_briefing_get_passes_selected_language_through_translate_then_summarize(
    api_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _, _ = api_client
    stored = ingest_test_email(
        client,
        session_id="localized-get-session",
        message_id="localized-get-message",
        subject="Placement notice",
        text="Submit the form by tonight at 11:59 PM.",
    )
    calls: list[tuple[str, ...]] = []

    def translate_full_content(full_email: str, language: str) -> str:
        calls.append(("translate", full_email, language))
        return "मराठी पूर्ण ईमेल मजकूर"

    def summarize(
        sender: str,
        subject: str,
        body: str,
        language: str = "en",
        priority: str = "FYI",
        **_kwargs: Any,
    ) -> dict[str, str | None]:
        calls.append(("summarize", sender, subject, body, language, priority))
        return {
            "spoken_summary": "मराठीमध्ये थोडक्यात माहिती.",
            "action_item": "फॉर्म भरा",
            "deadline": "आज रात्री 11:59",
        }

    monkeypatch.setattr(inbox.sarvam_client, "translate_full_content", translate_full_content)
    monkeypatch.setattr(inbox.sarvam_client, "summarize_email_105b", summarize)

    response = client.get(
        "/inbox/briefing",
        params={"session_id": "localized-get-session", "language": "mr-IN"},
    )
    cached_response = client.get(
        "/inbox/briefing",
        params={"session_id": "localized-get-session", "language": "mr-IN"},
    )

    assert response.status_code == 200
    assert cached_response.status_code == 200
    assert cached_response.json()["summary"] == response.json()["summary"]
    assert "मराठीमध्ये थोडक्यात माहिती." in response.json()["summary"]
    assert "Submit the form by tonight at 11:59 PM." in calls[0][1]
    assert calls[0][2] == "mr-IN"
    assert calls[1] == (
        "summarize",
        "",
        "",
        "मराठी पूर्ण ईमेल मजकूर",
        "mr-IN",
        "FYI",
    )
    assert len(calls) == 2


def test_inbox_briefing_get_falls_back_to_105b_when_mayura_is_unavailable(
    api_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _, _ = api_client
    stored = ingest_test_email(
        client,
        session_id="mayura-outage-session",
        message_id="mayura-outage-message",
        subject="Placement form due tonight",
        text="Please submit the placement form by 11:59 PM tonight.",
    )
    calls: list[tuple[str, ...]] = []

    def translate_full_content(_content: str, _language: str) -> str:
        error = SarvamAPIError("Mayura unavailable")
        error.response = SimpleNamespace(text='{"message":"temporarily unavailable"}')
        raise error

    def summarize(
        sender: str,
        subject: str,
        body: str,
        language: str = "en",
        priority: str = "FYI",
        **_kwargs: Any,
    ) -> dict[str, str | None]:
        calls.append((sender, subject, body, language, priority))
        return {
            "spoken_summary": "प्लेसमेंट फॉर्म आज रात 11:59 तक जमा करना है।",
            "action_item": "फॉर्म जमा करें",
            "deadline": "आज रात 11:59",
        }

    monkeypatch.setattr(inbox.sarvam_client, "translate_full_content", translate_full_content)
    monkeypatch.setattr(inbox.sarvam_client, "summarize_email_105b", summarize)

    response = client.get(
        "/inbox/briefing",
        params={"session_id": "mayura-outage-session", "language": "hi-IN"},
    )

    assert response.status_code == 200
    assert "प्लेसमेंट फॉर्म आज रात 11:59 तक जमा करना है।" in response.json()["summary"]
    assert calls == [
        (
            "",
            "",
            "Sender: " + stored["sender"]
            + "\nSubject: Placement form due tonight\n"
            "Complete email body and extracted attachment text:\n"
            "Please submit the placement form by 11:59 PM tonight.",
            "hi-IN",
            "FYI",
        )
    ]


def test_draft_reply_uses_email_context_and_session_scope(
    api_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _, _ = api_client
    stored = ingest_test_email(
        client,
        session_id="draft-session",
        message_id="draft-email",
        subject="Interview follow-up",
        text="The recruiter asked for the presentation deck.",
    )
    calls: list[tuple[str, str, str, str, str]] = []

    def draft_reply(
        sender: str,
        subject: str,
        summary: str,
        spoken_intent: str,
        language: str,
    ) -> str:
        calls.append((sender, subject, summary, spoken_intent, language))
        return "Thank you. I’ll send the deck by 5 PM."

    monkeypatch.setattr(inbox.sarvam_client, "draft_reply_105b", draft_reply)
    response = client.post(
        "/inbox/draft-reply",
        json={
            "email_id": stored["id"],
            "session_id": "draft-session",
            "spoken_intent": "Tell them I'll send the deck by 5 PM.",
            "language": "en-IN",
        },
    )

    assert response.status_code == 200
    assert response.json() == {
        "subject": "Re: Interview follow-up",
        "body": "Thank you. I’ll send the deck by 5 PM.",
        "recipient": "sender@example.test",
    }
    assert calls == [
        (
            stored["sender"],
            stored["subject"],
            stored["summary"],
            "Tell them I'll send the deck by 5 PM.",
            "en-IN",
        )
    ]
    assert client.post(
        "/inbox/draft-reply",
        json={
            "email_id": stored["id"],
            "session_id": "another-session",
            "spoken_intent": "Say thanks.",
            "language": "en-IN",
        },
    ).status_code == 404


def test_draft_reply_returns_explicit_validation_and_provider_errors(
    api_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _, _ = api_client
    email_id = ingest_test_email(client, message_id="draft-errors-test")["id"]
    payload = {
        "email_id": email_id,
        "session_id": "default",
        "spoken_intent": "   ",
        "language": "en-IN",
    }
    assert client.post("/inbox/draft-reply", json=payload).status_code == 422

    payload["spoken_intent"] = "Thank them."

    def missing_key(*_args: Any) -> str:
        raise SarvamConfigurationError("SARVAM_API_KEY is missing")

    monkeypatch.setattr(inbox.sarvam_client, "draft_reply_105b", missing_key)
    assert client.post("/inbox/draft-reply", json=payload).status_code == 503

    def provider_failure(*_args: Any) -> str:
        raise RuntimeError("provider unavailable")

    monkeypatch.setattr(inbox.sarvam_client, "draft_reply_105b", provider_failure)
    assert client.post("/inbox/draft-reply", json=payload).status_code == 502


def test_translate_and_dictate_routes_return_explicit_errors_and_clean_text(
    api_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _, _ = api_client
    email_id = ingest_test_email(client, message_id="translate-errors-test")["id"]

    missing_email = client.post(
        "/inbox/missing-email/translate",
        json={"target_language_code": "hi-IN"},
    )
    assert missing_email.status_code == 404

    invalid_language = client.post(
        f"/inbox/{email_id}/translate",
        json={"target_language_code": "xx-XX"},
    )
    assert invalid_language.status_code == 422

    def fail_translation(*_args: Any) -> str:
        raise RuntimeError("Sarvam translation is unavailable")

    monkeypatch.setattr(inbox.sarvam_client, "translate_text", fail_translation)
    failed_translation = client.post(
        f"/inbox/{email_id}/translate",
        json={"target_language_code": "hi-IN"},
    )
    assert failed_translation.status_code == 502

    def missing_api_key(*_args: Any, **_kwargs: Any) -> str:
        raise SarvamConfigurationError("SARVAM_API_KEY is missing")

    monkeypatch.setattr(voice.sarvam_client, "dictate_reply", missing_api_key)
    missing_key = client.post(
        "/voice/dictate",
        files={"audio": ("reply.webm", b"voice note", "audio/webm")},
    )
    assert missing_key.status_code == 503

    def dictate_reply(
        audio_bytes: bytes,
        filename: str,
        language_code: str,
        mode: str,
        **_kwargs: Any,
    ) -> str:
        assert audio_bytes == b"voice note"
        assert filename == "reply.webm"
        assert language_code == "en-IN"
        assert mode == "codemix"
        return "Please send the updated file."

    monkeypatch.setattr(voice.sarvam_client, "dictate_reply", dictate_reply)
    dictated = client.post(
        "/voice/dictate",
        files={"audio": ("reply.webm", b"voice note", "audio/webm")},
        data={"language_code": "en-IN", "mode": "codemix"},
    )
    assert dictated.status_code == 200
    assert dictated.json() == {"text": "Please send the updated file."}

    def fail_dictation(*_args: Any) -> str:
        raise RuntimeError("Sarvam Dictate is unavailable")

    monkeypatch.setattr(voice.sarvam_client, "dictate_reply", fail_dictation)
    failed_dictation = client.post(
        "/voice/dictate",
        files={"audio": ("reply.webm", b"voice note", "audio/webm")},
    )
    assert failed_dictation.status_code == 502

    empty_audio = client.post(
        "/voice/dictate",
        files={"audio": ("empty.webm", b"", "audio/webm")},
    )
    assert empty_audio.status_code == 400


def test_bulbul_ignores_client_text_and_speaks_only_a_server_summary(
    api_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, emails, _ = api_client
    stored = ingest_test_email(client, message_id="bulbul-test", text="Private full email body.")
    email_id = stored["id"]
    calls: list[tuple[str, str]] = []
    summary_calls: list[tuple[str, str, str, str, str]] = []

    def synthesize(text: str, language: str, **_kwargs: Any) -> bytes:
        calls.append((text, language))
        return b"translated audio"

    def summarize(
        sender: str,
        subject: str,
        body: str,
        language: str = "en",
        priority: str = "FYI",
        **_kwargs: Any,
    ) -> dict[str, str | None]:
        summary_calls.append((sender, subject, body, language, priority))
        return {
            "summary": "A short localized summary.",
            "spoken_summary": "A short localized summary.",
            "action_item": None,
            "deadline": None,
        }

    monkeypatch.setattr(
        voice.sarvam_client,
        "translate_full_content",
        lambda full_email, language: f"Translated {language}: {full_email}",
    )
    monkeypatch.setattr(voice.sarvam_client, "synthesize_speech_bulbul", synthesize)
    monkeypatch.setattr(voice.sarvam_client, "summarize_email_105b", summarize)
    response = client.get(
        f"/dictate/{email_id}",
        params={"text": "RAW BODY MUST NOT BE SPOKEN", "lang": "hi-IN"},
    )

    assert response.status_code == 200
    assert response.content == b"translated audio"
    assert summary_calls == [
        (
            "",
            "",
            f"Translated hi-IN: Sender: {stored['sender']}\nSubject: {stored['subject']}\n"
            f"Complete email body and extracted attachment text:\n{stored['body_clean']}",
            "hi-IN",
            "FYI",
        )
    ]
    assert calls == [("A short localized summary.", "hi-IN")]
    assert "RAW BODY MUST NOT BE SPOKEN" not in calls[0][0]
    assert emails.documents[0]["spoken_summaries"]["v11_voice_vibe:hi-IN:executive"] == "A short localized summary."


def test_queue_position_cue_is_opt_in_for_briefing_audio(
    api_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _, _ = api_client
    stored = ingest_test_email(client, message_id="position-cue-test")
    speech_inputs: list[tuple[str, str]] = []

    async def get_summary(*_args, **_kwargs: Any) -> dict[str, str]:
        return {"spoken_summary": "Google sent an update today."}

    def synthesize(text: str, language: str, **_kwargs: Any) -> bytes:
        speech_inputs.append((text, language))
        return b"audio"

    monkeypatch.setattr(voice, "generate_spoken_briefing", get_summary)
    monkeypatch.setattr(voice.sarvam_client, "synthesize_speech_bulbul", synthesize)

    positioned = client.get(
        f"/dictate/{stored['id']}",
        params={"lang": "hi-IN", "position": "first"},
    )
    single_email = client.get(f"/dictate/{stored['id']}", params={"lang": "hi-IN"})

    assert positioned.status_code == single_email.status_code == 200
    assert speech_inputs == [
        ("सबसे पहले, Google sent an update today.", "hi-IN"),
        ("Google sent an update today.", "hi-IN"),
    ]


def test_briefing_reconciles_currency_and_passes_vibe_priority_to_tts(
    api_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _, _ = api_client
    stored = ingest_test_email(
        client,
        message_id="currency-vibe-tts-test",
        subject="Invoice approval",
        text="Please approve the ₹18,500 invoice before 5 PM.",
    )
    generation_calls: list[dict[str, Any]] = []
    synthesis_calls: list[dict[str, Any]] = []

    async def get_summary(*_args: Any, **kwargs: Any) -> dict[str, str]:
        generation_calls.append(kwargs)
        return {"spoken_summary": "Please approve the ₹185,000 invoice before 5 PM."}

    def synthesize(text: str, language: str, **kwargs: Any) -> bytes:
        synthesis_calls.append({"text": text, "language": language, **kwargs})
        return b"audio"

    monkeypatch.setattr(voice, "generate_spoken_briefing", get_summary)
    monkeypatch.setattr(voice.sarvam_client, "synthesize_speech_bulbul", synthesize)

    response = client.get(
        f"/dictate/{stored['id']}",
        params={"lang": "en-IN", "voice_vibe": "bidu", "position": "last"},
    )

    assert response.status_code == 200
    assert generation_calls[0]["voice_vibe"] == "bidu"
    assert synthesis_calls == [
        {
            "text": "And last one, Please approve the ₹18,500 invoice before 5 PM.",
            "language": "en-IN",
            "voice_vibe": "bidu",
            "priority": "FYI",
        }
    ]


def test_bulbul_generates_short_heads_up_if_stored_summary_is_empty(
    api_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, emails, _ = api_client
    stored = ingest_test_email(
        client,
        message_id="missing-summary-test",
        subject="Payment confirmation needed",
        text="Do not use this full body as spoken audio.",
    )
    emails.documents[0]["summary"] = "LEGACY RAW EMAIL TEXT MUST NEVER BE SPOKEN"
    emails.documents[0].pop("spoken_summary", None)
    emails.documents[0]["summary_version"] = "v3_summary_only"
    summary_inputs: list[str] = []
    speech_inputs: list[str] = []

    def summarize(
        _sender: str,
        _subject: str,
        body: str,
        *_args: str,
        **_kwargs: Any,
    ) -> dict[str, str | None]:
        summary_inputs.append(body)
        return {"summary": "", "spoken_summary": "", "action_item": None, "deadline": None}

    monkeypatch.setattr(voice.sarvam_client, "summarize_email_105b", summarize)
    monkeypatch.setattr(
        voice.sarvam_client,
        "synthesize_speech_bulbul",
        lambda text, _language, **_kwargs: speech_inputs.append(text) or b"audio",
    )

    response = client.get(f"/dictate/{stored['id']}")

    assert response.status_code == 200
    assert "Do not use this full body as spoken audio." in summary_inputs[0]
    assert speech_inputs == ["You've got a note from sender about Payment confirmation needed."]
    assert "Do not use this full body as spoken audio." not in speech_inputs[0]
    assert "LEGACY RAW EMAIL TEXT MUST NEVER BE SPOKEN" not in speech_inputs[0]


def test_bulbul_audio_cache_uses_summary_language_and_cache_version(
    api_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, emails, _ = api_client
    email_id = ingest_test_email(client, message_id="audio-cache-test")["id"]
    legacy_digest = hashlib.sha256()
    for value in (email_id, "hi-IN", emails.documents[0]["summary"]):
        encoded = value.encode("utf-8")
        legacy_digest.update(len(encoded).to_bytes(8, "big"))
        legacy_digest.update(encoded)
    legacy_cache_key = legacy_digest.hexdigest()
    legacy_audio = base64.b64encode(b"old formal cached audio").decode("ascii")
    emails.documents[0]["audio_cache"] = {legacy_cache_key: legacy_audio}
    calls: list[tuple[str, str]] = []

    monkeypatch.setattr(
        voice.sarvam_client,
        "translate_full_content",
        lambda full_email, language: f"Translated {language}: {full_email}",
    )
    monkeypatch.setattr(
        voice.sarvam_client,
        "summarize_email_105b",
        lambda _sender, _subject, _summary, language="en", _priority="FYI", **_kwargs: {
            "summary": f"{language}: a short localized briefing.",
            "spoken_summary": f"{language}: a short localized briefing.",
            "action_item": None,
            "deadline": None,
        },
    )

    def synthesize(text: str, language: str, **_kwargs: Any) -> bytes:
        calls.append((text, language))
        return f"{language}:{text}".encode()

    monkeypatch.setattr(voice.sarvam_client, "synthesize_speech_bulbul", synthesize)
    same_summary = {"lang": "hi-IN"}
    first = client.get(f"/dictate/{email_id}", params=same_summary)
    cached = client.get(f"/dictate/{email_id}", params=same_summary)
    another_language = client.get(f"/dictate/{email_id}", params={"lang": "en-IN"})
    translated_text = client.get(
        f"/dictate/{email_id}",
        params={"lang": "hi-IN", "text": "raw message body cannot affect the audio"},
    )
    cached_translation = client.get(
        f"/dictate/{email_id}",
        params={"lang": "hi-IN", "text": "a different raw message body"},
    )

    assert all(
        response.status_code == 200
        for response in (first, cached, another_language, translated_text, cached_translation)
    )
    assert cached.content == first.content
    assert cached_translation.content == translated_text.content
    assert len(calls) == 2
    assert len(emails.documents[0]["audio_cache"]) == 3
    assert legacy_cache_key in emails.documents[0]["audio_cache"]
    assert all(
        key.startswith("v11_voice_vibe_bulbul_v4_flash_")
        for key in emails.documents[0]["audio_cache"]
        if key != legacy_cache_key
    )


@pytest.mark.parametrize(
    ("transcript", "expected_intent", "expected_cursor"),
    [
        ("next email", "next", 1),
        ("go back", "previous", 0),
        ("repeat that", "repeat", 0),
        ("flag this", "flag", 0),
        ("skip this", "skip", 1),
        ("summarize this", "summarize", 0),
        ("stop playback", "stop", 0),
    ],
)
def test_voice_commands_map_intents_and_update_cursor(
    api_client,
    monkeypatch: pytest.MonkeyPatch,
    transcript: str,
    expected_intent: str,
    expected_cursor: int,
) -> None:
    client, _, sessions = api_client
    ingest_test_email(
        client,
        session_id="intent-session",
        message_id="intent-first",
    )
    ingest_test_email(
        client,
        session_id="intent-session",
        message_id="intent-second",
        subject="Another forwarded update",
    )
    monkeypatch.setattr(
        voice.sarvam_client,
        "transcribe_command_saaras",
        lambda *_: transcript,
    )

    response = client.post(
        "/voice/command",
        files={"audio": ("command.webm", b"webm audio", "audio/webm")},
        data={"session_id": "intent-session"},
    )

    assert response.status_code == 200
    assert response.json()["transcript"] == transcript
    assert response.json()["intent"] == expected_intent
    assert response.json()["cursor_index"] == expected_cursor
    if expected_intent == "skip":
        assert sessions.documents[0]["skipped_ids"]


def test_json_voice_agent_command_uses_only_the_requesting_session_inbox(
    api_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _, _ = api_client
    stored = ingest_test_email(
        client,
        session_id="agent-session",
        message_id="agent-owned",
        subject="Urgent invoice",
        text="Invoice approval is needed today.",
    )
    ingest_test_email(
        client,
        session_id="another-session",
        message_id="other-owned",
        subject="Private message",
    )
    captured: dict[str, Any] = {}

    def route_command(
        transcript,
        language,
        metadata,
        today_count,
        active_email_id=None,
        active_email=None,
        pending_draft=None,
        *,
        delta_emails=0,
        last_briefed_at=None,
        voice_vibe="executive",
        request_id=None,
    ):
        captured.update(
            transcript=transcript,
            language=language,
            metadata=metadata,
            today_count=today_count,
            active_email_id=active_email_id,
            active_email=active_email,
            pending_draft=pending_draft,
            delta_emails=delta_emails,
            last_briefed_at=last_briefed_at,
            voice_vibe=voice_vibe,
            new_ids=[email["id"] for email in metadata if email.get("is_new")],
        )
        return {
            "action": "play_filtered",
            "email_ids": [metadata[0]["id"]],
            "draft_body": None,
            "language": None,
            "spoken_reply": "I found one urgent invoice.",
        }

    monkeypatch.setattr(voice.sarvam_client, "route_voice_command", route_command)
    response = client.post(
        "/voice/command",
        json={
            "session_id": "agent-session",
            "transcript": "anything about an invoice?",
            "language": "en-IN",
            "voice_vibe": "bidu",
            "active_email_id": stored["id"],
        },
    )

    assert response.status_code == 200, response.text
    result = response.json()
    assert result["action"] == "play_filtered"
    assert result["transcript"] == "anything about an invoice?"
    assert result["email_ids"] == [captured["metadata"][0]["id"]]
    assert captured["language"] == "en-IN"
    assert captured["voice_vibe"] == "bidu"
    assert len(captured["metadata"]) == 1
    assert captured["metadata"][0]["subject"] == "Urgent invoice"
    assert "body" not in captured["metadata"][0]
    assert captured["active_email_id"] == captured["metadata"][0]["id"]
    assert "Invoice approval is needed today." in captured["active_email"]["body_clean"]
    assert isinstance(captured["today_count"], int)
    assert isinstance(captured["delta_emails"], int)
    assert captured["last_briefed_at"] is None


def test_dynamic_voice_speech_is_session_scoped_and_uses_bounded_bulbul_settings(
    api_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _, _ = api_client
    captured: dict[str, Any] = {}

    def synthesize(text: str, language: str, *, voice_vibe: str, priority: str) -> bytes:
        captured.update(text=text, language=language, voice_vibe=voice_vibe, priority=priority)
        return b"voice-speech-audio"

    monkeypatch.setattr(voice.sarvam_client, "synthesize_full_email_bulbul", synthesize)
    response = client.post(
        "/voice/speech",
        json={
            "session_id": "default",
            "text": "Would you like the full email?",
            "language": "en-IN",
            "voice_vibe": "warm",
            "priority": "URGENT",
        },
    )

    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "audio/wav"
    assert response.content == b"voice-speech-audio"
    assert captured["language"] == "en-IN"
    assert captured["voice_vibe"] == "warm"
    assert captured["priority"] == "URGENT"

    register_test_alias("other-session", "different-user")
    denied = client.post(
        "/voice/speech",
        json={
            "session_id": "other-session",
            "text": "Would you like the full email?",
            "language": "en-IN",
        },
    )
    assert denied.status_code == 403


def test_json_voice_agent_drafts_and_confirms_session_scoped_draft(
    api_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _, _ = api_client
    stored = ingest_test_email(
        client,
        session_id="voice-draft-session",
        message_id="voice-draft-email",
        subject="Invoice approval",
        text="Please approve the ₹18,500 invoice by 5 PM today.",
    )
    other_email = ingest_test_email(
        client,
        session_id="voice-draft-session",
        message_id="voice-draft-other-email",
        subject="Travel update",
        text="Your train booking is confirmed.",
    )
    calls: list[dict[str, Any]] = []

    def route_command(
        transcript,
        language,
        metadata,
        today_count,
        active_email_id=None,
        active_email=None,
        pending_draft=None,
        *,
        delta_emails=0,
        last_briefed_at=None,
        request_id=None,
    ):
        calls.append({
            "transcript": transcript,
            "language": language,
            "metadata": metadata,
            "today_count": today_count,
            "active_email_id": active_email_id,
            "active_email": active_email,
            "pending_draft": pending_draft,
        })
        if transcript == "draft it":
            return {
                "action": "draft_reply",
                "email_ids": [active_email_id],
                "draft_body": "Thanks, I’ll approve the invoice by 5 PM.",
                "language": None,
                "spoken_reply": "Drafting: I’ll approve the invoice by five PM. Should I save it or discard it?",
            }
        if transcript == "actually make it 6 PM":
            return {
                "action": "draft_reply",
                "email_ids": [active_email_id],
                "draft_body": "Thanks, I’ll approve the invoice by 6 PM.",
                "language": None,
                "spoken_reply": "Updated draft: I’ll approve it by six PM. Send, edit, or discard?",
            }
        return {
            "action": "confirm_send",
            "email_ids": [pending_draft["email_id"]],
            "draft_body": pending_draft["body"],
            "language": None,
            "spoken_reply": "Saved as a draft. It hasn’t been sent.",
        }

    monkeypatch.setattr(voice.sarvam_client, "route_voice_command", route_command)
    draft_response = client.post(
        "/voice/command",
        json={
            "session_id": "voice-draft-session",
            "transcript": "draft it",
            "language": "en-IN",
            "active_email_id": stored["id"],
        },
    )
    assert draft_response.status_code == 200, draft_response.text
    assert draft_response.json()["action"] == "draft_reply"
    assert draft_response.json()["email_ids"] == [stored["id"]]
    assert calls[0]["active_email"]["body_clean"] == stored["body_clean"]
    assert calls[0]["active_email"]["deadline"] == stored["deadline"]
    assert "by 5 PM today" in calls[0]["active_email"]["due_dates"]
    assert "₹18,500" in calls[0]["active_email"]["extracted_entities"]["amounts"]
    assert "No explicit rationale was stored" in calls[0]["active_email"]["priority_reason"]

    pending = {"email_id": stored["id"], "body": draft_response.json()["draft_body"]}
    edit_response = client.post(
        "/voice/command",
        json={
            "session_id": "voice-draft-session",
            "transcript": "actually make it 6 PM",
            "language": "en-IN",
            "active_email_id": other_email["id"],
            "pending_draft": pending,
        },
    )
    assert edit_response.status_code == 200, edit_response.text
    assert edit_response.json()["action"] == "draft_reply"
    assert edit_response.json()["email_ids"] == [stored["id"]]
    assert edit_response.json()["draft_body"] == "Thanks, I’ll approve the invoice by 6 PM."
    assert calls[1]["active_email_id"] == stored["id"]
    assert calls[1]["active_email"]["subject"] == stored["subject"]
    pending = {"email_id": stored["id"], "body": edit_response.json()["draft_body"]}

    confirm_response = client.post(
        "/voice/command",
        json={
            "session_id": "voice-draft-session",
            "transcript": "yes send",
            "language": "en-IN",
            "active_email_id": other_email["id"],
            "pending_draft": pending,
        },
    )
    assert confirm_response.status_code == 200, confirm_response.text
    assert confirm_response.json()["action"] == "confirm_send"
    assert "hasn't been sent" in confirm_response.json()["spoken_reply"]
    assert calls[2]["pending_draft"] == pending

    # Read the same collection that the route persisted into.
    saved = asyncio.run(db.get_reply_drafts_collection().find_one({
        "session_id": "voice-draft-session",
        "email_id": stored["id"],
    }))
    assert saved is not None
    assert saved["body"] == pending["body"]
    assert saved["status"] == "draft"
    undo_expires_at = datetime.fromisoformat(saved["undo_expires_at"])
    updated_at = datetime.fromisoformat(saved["updated_at"])
    assert 9.9 <= (undo_expires_at - updated_at).total_seconds() <= 10.1

    undo_response = client.post(
        "/inbox/draft-reply/undo",
        json={"session_id": "voice-draft-session", "email_id": stored["id"]},
    )
    assert undo_response.status_code == 200, undo_response.text
    assert undo_response.json() == {"undone": True}
    assert asyncio.run(db.get_reply_drafts_collection().find_one({
        "session_id": "voice-draft-session",
        "email_id": stored["id"],
    })) is None

    expired_draft = {
        "user_id": "test-user",
        "session_id": "voice-draft-session",
        "email_id": "expired-undo-email",
        "status": "draft",
        "undo_expires_at": (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),
    }
    db.get_reply_drafts_collection().documents.append(expired_draft)
    expired_response = client.post(
        "/inbox/draft-reply/undo",
        json={"session_id": "voice-draft-session", "email_id": expired_draft["email_id"]},
    )
    assert expired_response.status_code == 409
    assert asyncio.run(db.get_reply_drafts_collection().find_one({
        "session_id": "voice-draft-session",
        "email_id": expired_draft["email_id"],
    })) is not None


def test_json_voice_agent_draft_context_is_session_scoped(api_client) -> None:
    client, _, _ = api_client
    stored = ingest_test_email(client, session_id="voice-context-owner", message_id="owned-context")
    response = client.post(
        "/voice/command",
        json={
            "session_id": "another-voice-session",
            "transcript": "who sent this?",
            "language": "en-IN",
            "active_email_id": stored["id"],
        },
    )
    assert response.status_code == 404


def test_json_voice_agent_command_validates_required_fields(api_client) -> None:
    client, _, _ = api_client

    response = client.post("/voice/command", json={"session_id": "invalid-session"})

    assert response.status_code == 422


def test_voice_endpoints_return_explicit_errors_for_empty_audio_and_api_failures(
    api_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _, _ = api_client

    empty_response = client.post(
        "/voice/command",
        files={"audio": ("empty.webm", b"", "audio/webm")},
        data={"session_id": "empty-session"},
    )
    assert empty_response.status_code == 400

    def fail_transcription(*_args: Any) -> str:
        raise RuntimeError("Sarvam speech service unavailable")

    monkeypatch.setattr(voice.sarvam_client, "transcribe_command_saaras", fail_transcription)
    speech_response = client.post(
        "/voice/command",
        files={"audio": ("command.webm", b"webm audio", "audio/webm")},
        data={"session_id": "failure-session"},
    )
    assert speech_response.status_code == 502

    def fail_synthesis(*_args: Any, **_kwargs: Any) -> bytes:
        raise RuntimeError("Sarvam speech service unavailable")

    monkeypatch.setattr(voice.sarvam_client, "synthesize_speech_bulbul", fail_synthesis)
    email_id = ingest_test_email(client, message_id="synthesis-failure-test")["id"]
    audio_response = client.get(f"/dictate/{email_id}")
    assert audio_response.status_code == 502

    def missing_api_key(*_args: Any, **_kwargs: Any) -> bytes:
        raise SarvamConfigurationError("SARVAM_API_KEY is missing")

    monkeypatch.setattr(voice.sarvam_client, "synthesize_speech_bulbul", missing_api_key)
    configuration_response = client.get(f"/dictate/{email_id}")
    assert configuration_response.status_code == 503


def test_voice_command_returns_422_when_transcription_has_no_speech(
    api_client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _, _ = api_client
    monkeypatch.setattr(voice.sarvam_client, "transcribe_command_saaras", lambda *_: " ")

    response = client.post(
        "/voice/command",
        files={"audio": ("command.webm", b"recorded audio", "audio/webm")},
        data={"session_id": "silent-session"},
    )

    assert response.status_code == 422


def test_plain_text_ingest_accepts_body_and_query_metadata(api_client) -> None:
    client, _, _ = api_client

    response = client.post(
        "/inbox/ingest?sender=sender%40example.test&subject=Plain%20note",
        content="<p>Visible text</p><style>hidden</style>",
        headers={"content-type": "text/plain"},
    )

    assert response.status_code == 200
    assert response.json()["sender"] == "sender@example.test"
    assert response.json()["subject"] == "Plain note"
    assert response.json()["body_clean"] == "Visible text"