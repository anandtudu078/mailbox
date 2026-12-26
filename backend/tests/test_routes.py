"""Route-level checks using in-memory Mongo collection substitutes."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

import pytest
from fastapi.testclient import TestClient

from backend.app import db
from backend.app.main import app
from backend.app.routes import inbox, voice
from backend.app.services.sarvam_client import SarvamConfigurationError


class _FakeCursor:
    def __init__(self, documents: list[dict[str, Any]]) -> None:
        self.documents = deepcopy(documents)

    async def to_list(self, length: int | None = None) -> list[dict[str, Any]]:
        return self.documents if length is None else self.documents[:length]


class _FakeCollection:
    def __init__(self) -> None:
        self.documents: list[dict[str, Any]] = []

    @staticmethod
    def _matches(document: dict[str, Any], query: dict[str, Any]) -> bool:
        for field, expected in query.items():
            if isinstance(expected, dict) and "$ne" in expected:
                if document.get(field) == expected["$ne"]:
                    return False
            elif document.get(field) != expected:
                return False
        return True

    async def create_index(self, *_: Any, **__: Any) -> None:
        return None

    async def find_one(self, query: dict[str, Any]) -> dict[str, Any] | None:
        return next(
            (deepcopy(document) for document in self.documents if self._matches(document, query)),
            None,
        )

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
        document.update(deepcopy(update.get("$set", {})))
        for email_id in update.get("$addToSet", {}).values():
            field = next(key for key, value in update["$addToSet"].items() if value == email_id)
            document.setdefault(field, [])
            if email_id not in document[field]:
                document[field].append(email_id)
        for field, value in update.get("$pull", {}).items():
            document[field] = [item for item in document.get(field, []) if item != value]

    async def count_documents(self, query: dict[str, Any]) -> int:
        return sum(self._matches(document, query) for document in self.documents)


@pytest.fixture
def api_client(monkeypatch: pytest.MonkeyPatch):
    emails = _FakeCollection()
    sessions = _FakeCollection()
    monkeypatch.setattr(db, "get_emails_collection", lambda: emails)
    monkeypatch.setattr(db, "get_sessions_collection", lambda: sessions)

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
        lambda _sender, subject, _body: {
            "summary": f"Summary for {subject}.",
            "action_item": None,
            "deadline": None,
        },
    )
    monkeypatch.setattr(voice.sarvam_client, "synthesize_speech_bulbul", lambda *_: b"audio")
    monkeypatch.setattr(
        voice.sarvam_client,
        "transcribe_command_saaras",
        lambda *_: "next",
    )

    with TestClient(app) as client:
        yield client, emails, sessions


def test_demo_endpoint_classifies_and_persists_all_fixture_messages(api_client) -> None:
    client, emails, _ = api_client

    response = client.post("/inbox/demo")

    assert response.status_code == 200
    payload = response.json()
    assert payload["counts"] == {"URGENT": 3, "UNCERTAIN": 1, "FYI": 4, "NOISE": 4}
    assert len(payload["queue"]) == len(emails.documents) == 12
    assert [email["bucket"] for email in payload["queue"]] == sorted(
        (email["bucket"] for email in payload["queue"]),
        key=("URGENT", "UNCERTAIN", "FYI", "NOISE").index,
    )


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
        "/inbox/ingest",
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

    dictate_response = client.get("/dictate/route-test@example.test")
    assert dictate_response.content == b"audio"
    assert dictate_response.headers["content-type"] == "audio/wav"

    command_response = client.post(
        "/voice/command",
        files={"audio": ("command.webm", b"webm audio", "audio/webm")},
        data={"session_id": "playback-session"},
    )
    assert command_response.status_code == 200
    assert command_response.json()["intent"] == "next"
    assert command_response.json()["cursor_index"] == 1
    assert emails.documents[0]["flagged"] is True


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
    client.post("/inbox/demo")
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

    def fail_synthesis(*_args: Any) -> bytes:
        raise RuntimeError("Sarvam speech service unavailable")

    monkeypatch.setattr(voice.sarvam_client, "synthesize_speech_bulbul", fail_synthesis)
    client.post("/inbox/demo")
    audio_response = client.get("/dictate/email-003")
    assert audio_response.status_code == 502

    def missing_api_key(*_args: Any) -> bytes:
        raise SarvamConfigurationError("SARVAM_API_KEY is missing")

    monkeypatch.setattr(voice.sarvam_client, "synthesize_speech_bulbul", missing_api_key)
    configuration_response = client.get("/dictate/email-003")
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