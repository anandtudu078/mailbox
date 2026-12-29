"""Tests for pure email sanitization/triage logic and Sarvam fallbacks."""

import asyncio
import base64
import json
from io import BytesIO
import logging
from types import SimpleNamespace
from typing import Any
import wave

import httpx
import pytest

from backend.app import db
from backend.app.config import load_settings
from backend.app.models import TriageBucket
from backend.app.routes.common import generate_spoken_briefing, is_email_new_since
from backend.app.services.sanitizer import sanitize_email_body
from backend.app.services.sarvam_client import (
    SarvamAPIError,
    SarvamClient,
    SarvamConfigurationError,
    add_briefing_transition,
    normalize_full_email_text,
    normalize_spoken_text,
    normalize_vibe_spoken_text,
    normalize_voice_vibe,
    reconcile_spoken_currency_amounts,
    noise_summary_result,
    _summary_messages,
    _split_full_email_for_bulbul,
    _split_text_into_bulbul_sentences,
    _voice_agent_system_prompt,
    _bulbul_prosody,
    _transcription_confidence,
    _bulbul_profile,
    _parse_voice_agent_response,
    _valid_voice_agent_response,
)
from backend.app.services.triage import assign_bucket, bucket_priority_rank


def test_sanitize_removes_html_scripts_styles_and_tracking_attributes() -> None:
    body = (
        "<p>Hello&nbsp;Anand</p><script>steal()</script>"
        "<style>.hidden{display:none}</style><img width='1' height='1' src='tracker'>"
        "<p> Your bill is due tomorrow. </p>"
    )

    assert sanitize_email_body(body) == "Hello Anand Your bill is due tomorrow."


def test_sanitize_normalizes_whitespace_and_respects_character_limit() -> None:
    assert sanitize_email_body("<b>one</b>   <i>two</i>", max_chars=6) == "one tw"
    assert sanitize_email_body("visible text", max_chars=0) == ""


@pytest.mark.parametrize(
    ("p_urgent", "p_noise", "confidence", "expected"),
    [
        (1.0, 0.0, 0.54, TriageBucket.UNCERTAIN),
        (0.65, 0.9, 0.55, TriageBucket.URGENT),
        (0.1, 0.70, 0.55, TriageBucket.NOISE),
        (0.2, 0.3, 0.8, TriageBucket.FYI),
    ],
)
def test_assign_bucket_uses_confidence_gate_and_thresholds(
    p_urgent: float,
    p_noise: float,
    confidence: float,
    expected: TriageBucket,
) -> None:
    thresholds = SimpleNamespace(
        PRISM_MIN_CONFIDENCE=0.55,
        PRISM_URGENT_THRESHOLD=0.65,
        PRISM_NOISE_THRESHOLD=0.70,
    )

    assert assign_bucket(p_urgent, p_noise, confidence, thresholds) is expected


def test_bucket_priority_rank() -> None:
    assert [bucket_priority_rank(bucket) for bucket in TriageBucket] == [1, 2, 3, 4]


@pytest.mark.parametrize(
    ("voice_vibe", "expected"),
    [
        ("executive", "executive"),
        (" warm ", "warm"),
        ("BIDU", "bidu"),
        ("hinglish", "hinglish"),
        ("unsupported-local-tone", "executive"),
        ("", "executive"),
    ],
)
def test_voice_vibe_normalization_has_safe_default(voice_vibe: str, expected: str) -> None:
    assert normalize_voice_vibe(voice_vibe) == expected


def test_voice_vibe_profiles_shape_summary_and_voice_agent_prompts() -> None:
    executive = _summary_messages("Recruiter", "Interview", "Confirm by 2 PM", "en-IN", "URGENT", "executive")
    bidu = _summary_messages("Recruiter", "Interview", "Confirm by 2 PM", "en-IN", "URGENT", "bidu")
    hinglish = _summary_messages("Recruiter", "Interview", "Confirm by 2 PM", "en-IN", "URGENT", "hinglish")

    assert "crisp, neutral, and direct" in executive[1][0]["content"]
    assert "casual buddy energy" in bidu[1][0]["content"]
    assert "standard spelling" in bidu[1][0]["content"]
    assert "natural English-Hindi mix" in hinglish[1][0]["content"]
    assert "casual buddy energy" in _voice_agent_system_prompt("bidu")
    assert "crisp, neutral" in _voice_agent_system_prompt("not-supported")


def test_vibe_tts_normalization_cleans_shorthand_without_erasing_buddy_tone() -> None:
    assert normalize_vibe_spoken_text("Plz send it tmrw, thx yaaar!", "bidu") == (
        "Please send it tomorrow, thanks yaar!"
    )
    assert normalize_vibe_spoken_text("Plz send it tmrw", "executive") == "Plz send it tmrw"


def test_currency_reconciliation_preserves_the_exact_email_amount() -> None:
    source = "Please approve the ₹18,500 invoice before 5 PM."

    assert reconcile_spoken_currency_amounts(
        "Please approve the ₹185,000 invoice before 5 PM.", source
    ) == "Please approve the ₹18,500 invoice before 5 PM."
    assert reconcile_spoken_currency_amounts(
        "Approve 185,000 rupees by 5 PM.", source
    ) == "Approve ₹18,500 by 5 PM."
    assert reconcile_spoken_currency_amounts(
        "Approve ₹18,500 by 5 PM.", source
    ) == "Approve ₹18,500 by 5 PM."


@pytest.mark.parametrize(
    ("spoken", "source", "expected"),
    [
        (
            "The total is ₹0.00.",
            "The invoice total is ₹18,500.75.",
            "The total is ₹18,500.75.",
        ),
        (
            "Please pay 123,456 rupees.",
            "Please pay ₹1,23,456.78.",
            "Please pay ₹1,23,456.78.",
        ),
        (
            "The payment is 0 rupees.",
            "The amount was not included.",
            "The payment is the stated amount.",
        ),
        (
            "The payment is 0 rupees.",
            None,
            "The payment is the stated amount.",
        ),
        (
            "कुल 0 रुपये देय हैं।",
            None,
            "कुल बताई गई राशि देय हैं।",
        ),
    ],
)
def test_currency_reconciliation_keeps_exact_values_and_never_invents_zero(
    spoken: str,
    source: str | None,
    expected: str,
) -> None:
    assert reconcile_spoken_currency_amounts(spoken, source) == expected


@pytest.mark.parametrize(
    "content",
    [
        '```json\n{"action":"next_email","email_ids":[],"draft_body":null,"language":null,"spoken_reply":"",}\n```',
        'Result: {"action":"next_email","email_ids":[],"draft_body":null,"language":null,"spoken_reply":""} Done.',
    ],
)
def test_voice_agent_parser_repairs_fences_embedded_blocks_and_trailing_commas(content: str) -> None:
    parsed = _parse_voice_agent_response(content)

    assert parsed == {
        "action": "next_email",
        "email_ids": [],
        "draft_body": None,
        "language": None,
        "spoken_reply": "",
    }
    assert _valid_voice_agent_response(parsed)


def test_voice_agent_parser_normalizes_action_case_and_punctuation() -> None:
    parsed = _parse_voice_agent_response(
        '```json\n{"action":"READ-FULL!","email_ids":[],"draft_body":null,"language":null,"spoken_reply":""}\n```'
    )

    assert parsed is not None
    assert parsed["action"] == "read_full"
    assert _valid_voice_agent_response(parsed)


def test_voice_agent_invalid_json_logs_request_id_and_truncated_raw_output(caplog: pytest.LogCaptureFixture) -> None:
    raw_output = "not-json " + "|".join(f"field-{index:04d}" for index in range(300))
    completion = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=raw_output))],
    )
    sarvam = SarvamClient(api_key="test-key")

    with caplog.at_level(logging.WARNING):
        result = sarvam.route_voice_command(
            "next",
            "en-IN",
            [],
            0,
            request_id="voice-turn-42",
            _completion_response=completion,
        )

    assert result["diagnostic_code"] == "SARVAM_INVALID_JSON"
    assert len(result["_upstream_error_body"]) == 1000
    assert "voice-turn-42" in caplog.text
    assert raw_output[:1000] in caplog.text
    assert "field-0299" not in caplog.text


@pytest.mark.parametrize(
    ("transcript", "language", "expected_action", "expected_email_ids"),
    [
        ("next", "en-IN", "next_email", []),
        ("read full", "en-IN", "read_full", ["active-email"]),
        ("yes read the full email", "en-IN", "read_full", ["active-email"]),
        ("repeat", "en-IN", "repeat", ["active-email"]),
        ("अगला", "hi-IN", "next_email", []),
    ],
)
def test_voice_agent_invalid_json_recovers_clear_commands(
    transcript: str,
    language: str,
    expected_action: str,
    expected_email_ids: list[str],
) -> None:
    completion = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="not JSON"))],
    )

    result = SarvamClient(api_key="test-key").route_voice_command(
        transcript,
        language,
        [],
        0,
        active_email_id="active-email",
        active_email={
            "id": "active-email",
            "body_clean": "The complete email body.",
            "confidence": 0.9,
        },
        _completion_response=completion,
    )

    assert result["action"] == expected_action
    assert result["email_ids"] == expected_email_ids
    assert result["recovered"] is True
    assert result["diagnostic_code"] == "SARVAM_INVALID_JSON"


def test_voice_agent_invalid_json_maps_yes_to_full_only_at_checkpoint() -> None:
    completion = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="not JSON"))],
    )
    sarvam = SarvamClient(api_key="test-key")
    active_email = {"id": "active-email", "body_clean": "The complete email body.", "confidence": 0.9}

    checkpoint_result = sarvam.route_voice_command(
        "yes",
        "en-IN",
        [],
        0,
        active_email_id="active-email",
        active_email=active_email,
        last_prompt_type="awaiting_command",
        _completion_response=completion,
    )
    unrelated_yes_result = sarvam.route_voice_command(
        "yes",
        "en-IN",
        [],
        0,
        active_email_id="active-email",
        active_email=active_email,
        _completion_response=completion,
    )

    assert checkpoint_result["action"] == "read_full"
    assert checkpoint_result["email_ids"] == ["active-email"]
    assert unrelated_yes_result["action"] == "speak_reply"


def test_voice_agent_invalid_json_returns_active_language_retry_for_ambiguous_command() -> None:
    completion = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="not JSON"))],
    )

    result = SarvamClient(api_key="test-key").route_voice_command(
        "नमस्ते",
        "hi-IN",
        [],
        0,
        _completion_response=completion,
    )

    assert result["action"] == "speak_reply"
    assert result["spoken_reply"] == "मैं समझ नहीं पाया। कृपया इसे दूसरे तरीके से कहें।"
    assert "उपलब्ध नहीं" not in result["spoken_reply"]
    assert result["recovered"] is True


def test_bulbul_uses_one_canonical_speaker_for_each_locked_locale() -> None:
    english_speaker = _bulbul_profile("en-IN")[2]
    hindi_speaker = _bulbul_profile("hi-IN")[2]

    assert english_speaker == hindi_speaker == _bulbul_profile("hinglish")[2]


def test_briefing_transition_varies_by_voice_vibe() -> None:
    summary = "The recruiter needs confirmation by 2 PM."

    assert add_briefing_transition(summary, "first", "en-IN", "warm") == (
        "A quick heads-up, The recruiter needs confirmation by 2 PM."
    )
    assert add_briefing_transition(summary, "last", "en-IN", "bidu") == (
        "And last one, The recruiter needs confirmation by 2 PM."
    )
    assert add_briefing_transition(summary, "first", "hi-IN", "hinglish") == (
        "Sabse pehle, The recruiter needs confirmation by 2 PM."
    )


def test_bulbul_prosody_combines_vibe_and_triage_priority() -> None:
    assert _bulbul_prosody("executive", "FYI") == {"pace": 1.0, "pitch": 0.0, "loudness": 1.0}
    urgent = _bulbul_prosody("warm", "URGENT")
    uncertain = _bulbul_prosody("warm", "UNCERTAIN")

    assert urgent["pace"] > 1.0
    assert urgent["loudness"] > 1.0
    assert uncertain["pace"] < 1.0
    assert urgent["pitch"] > 0.0
    assert uncertain["pitch"] < 0.0
    assert uncertain["loudness"] < 1.0
    assert _bulbul_prosody("warm", "CHECK_MANUALLY") == uncertain
    for vibe in ("executive", "warm", "bidu", "hinglish"):
        for priority in ("URGENT", "CHECK_MANUALLY", "FYI", "NOISE"):
            prosody = _bulbul_prosody(vibe, priority)
            assert 0.5 <= prosody["pace"] <= 2.0
            assert -0.5 <= prosody["pitch"] <= 0.5
            assert 0.1 <= prosody["loudness"] <= 2.5


def test_email_new_since_uses_received_at_then_created_at() -> None:
    last_briefed_at = "2026-01-01T00:00:00+00:00"

    assert is_email_new_since(
        {"received_at": "2026-01-02T00:00:00+00:00"},
        last_briefed_at,
    )
    assert not is_email_new_since(
        {"received_at": "2026-01-01T00:00:00+00:00"},
        last_briefed_at,
    )
    assert is_email_new_since(
        {"received_at": "invalid", "created_at": "2026-01-02T00:00:00+00:00"},
        last_briefed_at,
    )
    assert is_email_new_since({"received_at": "missing"}, None)


@pytest.mark.parametrize(
    ("position", "language", "expected"),
    [
        ("first", "en-IN", "First up, Google sent an update today."),
        ("middle", "en-IN", "Next, Google sent an update today."),
        ("last", "en-IN", "And lastly, Google sent an update today."),
        ("first", "hi-IN", "सबसे पहले, Google sent an update today."),
        ("middle", "hi-IN", "अगला मेल, Google sent an update today."),
        ("last", "hi-IN", "और आख़िरी में, Google sent an update today."),
    ],
)
def test_briefing_transition_is_localized_and_normalized(
    position: str,
    language: str,
    expected: str,
) -> None:
    assert add_briefing_transition('  "Google -- sent an update... today."  ', position, language) == expected


def test_streaming_tts_splits_sentences_and_respects_bulbul_limit() -> None:
    sentences = _split_text_into_bulbul_sentences(
        "First sentence. " + ("A very long sentence " * 20) + ". Ends here!"
    )

    assert sentences[0] == "First sentence."
    assert sentences[-1] == "Ends here!"
    assert all(len(sentence) <= 250 for sentence in sentences)


def test_spoken_text_normalizer_removes_headers_urls_emails_ids_and_markdown() -> None:
    text = (
        "Subject: **Payment update**. Please approve ₹18500 by 14:00. "
        "Reference ID: INV-AB123456. "
        "maya@example.com https://example.test/track/abc123"
    )

    assert normalize_spoken_text(text) == "Payment update. Please approve ₹18,500 by 2 PM."


def test_spoken_text_normalizer_preserves_dates_and_normalizes_indian_times_and_otp() -> None:
    text = "Meeting on 2026-12-29 at 2:30 p.m.; OTP 482911. Amount: 185000."

    assert normalize_spoken_text(text) == "Meeting on 2026-12-29 at 2:30 PM. Amount: 1,85,000."


def test_settings_load_resend_key_and_inbound_domain(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RESEND_API_KEY", "  'resend-test-key'  ")
    monkeypatch.setenv("INBOUND_EMAIL_DOMAIN", "Mail.Example.Test")
    monkeypatch.setenv("RESEND_WEBHOOK_SECRET", " 'whsec-test-secret' ")
    monkeypatch.setenv("ALLOW_UNSIGNED_WEBHOOKS", "true")

    settings = load_settings()

    assert settings.RESEND_API_KEY == "resend-test-key"
    assert settings.INBOUND_EMAIL_DOMAIN == "mail.example.test"
    assert settings.RESEND_WEBHOOK_SECRET == "whsec-test-secret"
    assert settings.ALLOW_UNSIGNED_WEBHOOKS is True


def test_missing_sarvam_key_returns_safe_fallbacks() -> None:
    sarvam = SarvamClient(api_key="")

    assert sarvam.classify_email_prism("sender", "subject", "body") == {
        "p_urgent": 0.0,
        "p_noise": 0.0,
        "confidence": 0.0,
    }
    assert sarvam.summarize_email_105b("sender", "subject", "First sentence. Second sentence.") == {
        "summary": "You've got a note from sender about subject: First sentence.",
        "spoken_summary": "You've got a note from sender about subject: First sentence.",
        "action_item": None,
        "deadline": None,
    }
    assert sarvam.summarize_email_105b("Updates", "विषय", "पूरा ईमेल", "hi-IN")["spoken_summary"] == (
        "Updates की ओर से ईमेल आया है।"
    )
    with pytest.raises(SarvamConfigurationError):
        sarvam.synthesize_speech_bulbul("hello")
    with pytest.raises(SarvamConfigurationError):
        sarvam.transcribe_command_saaras(b"audio", "sample.wav")
    with pytest.raises(SarvamConfigurationError):
        sarvam.translate_text("Hello", "hi-IN")
    with pytest.raises(SarvamConfigurationError):
        sarvam.dictate_reply(b"audio", "reply.wav")
    with pytest.raises(SarvamConfigurationError):
        sarvam.draft_reply_105b("sender", "subject", "summary", "send a reply", "en-IN")


def test_voice_agent_routes_natural_language_using_compact_inbox_metadata() -> None:
    response_content = json.dumps(
        {
            "action": "play_filtered",
            "email_ids": ["urgent-1", "not-in-inbox"],
            "language": None,
            "spoken_reply": "I found one urgent email.",
        }
    )

    class FakeChat:
        @staticmethod
        def completions(**kwargs):
            assert kwargs["model"] == "sarvam-105b"
            assert kwargs["max_tokens"] == 250
            prompt = json.loads(kwargs["messages"][1]["content"])
            assert prompt["transcript"] == "only urgent ones"
            assert prompt["inbox_count"] == 1
            assert prompt["inbox_count_received_today_india"] == 1
            assert prompt["delta_emails"] == 1
            assert prompt["last_briefed_at"] == "2026-01-01T00:00:00+00:00"
            assert prompt["emails"][0]["id"] == "urgent-1"
            assert set(prompt["emails"][0]) == {"id", "sender", "subject", "priority", "is_new"}
            assert prompt["emails"][0]["is_new"] is True
            assert "body" not in prompt["emails"][0]
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=f"```json\n{response_content}\n```"))]
            )

    sarvam = SarvamClient(api_key="test-key", client=SimpleNamespace(chat=FakeChat()))
    result = sarvam.route_voice_command(
        "only urgent ones",
        "en-IN",
        [{"id": "urgent-1", "priority": "URGENT", "summary": "Bill due today.", "is_new": True}],
        today_count=1,
        delta_emails=1,
        last_briefed_at="2026-01-01T00:00:00+00:00",
    )

    assert result == {
        "action": "play_filtered",
        "email_ids": ["urgent-1"],
        "draft_body": None,
        "language": None,
        "spoken_reply": "I found one urgent email.",
    }


@pytest.mark.parametrize("action", ["read_full", "next_email"])
def test_voice_agent_accepts_conversational_triage_actions(action: str) -> None:
    response_content = json.dumps({
        "action": action,
        "email_ids": [],
        "draft_body": None,
        "language": None,
        "spoken_reply": "",
    })

    class FakeChat:
        @staticmethod
        def completions(**kwargs):
            assert "read_full" in kwargs["messages"][0]["content"]
            assert "next_email" in kwargs["messages"][0]["content"]
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=response_content))]
            )

    result = SarvamClient(
        api_key="test-key",
        client=SimpleNamespace(chat=FakeChat()),
    ).route_voice_command(
        "yes, read the full mail" if action == "read_full" else "no, next email",
        "en-IN",
        [{"id": "active-email", "priority": "URGENT"}],
        today_count=1,
        active_email_id="active-email",
        active_email={
            "id": "active-email",
            "body_clean": "Complete message body.",
            "confidence": 0.9,
        },
    )

    assert result["action"] == action
    assert result["email_ids"] == (["active-email"] if action == "read_full" else [])
    assert result["spoken_reply"] == ""


def test_full_email_audio_chunks_keep_sentence_boundaries_and_content() -> None:
    body = normalize_full_email_text("First complete sentence. " + "Second word " * 24 + "ends here. Final note!")
    chunks = _split_full_email_for_bulbul(body, max_chars=64)

    assert len(chunks) > 1
    assert all(len(chunk) <= 64 for chunk in chunks)
    assert " ".join(chunks) == body
    assert chunks[0].endswith(".")


def test_full_email_bulbul_audio_joins_chunk_wav_frames() -> None:
    speech_texts: list[str] = []

    def make_wav(text: str) -> bytes:
        output = BytesIO()
        with wave.open(output, "wb") as audio:
            audio.setnchannels(1)
            audio.setsampwidth(2)
            audio.setframerate(16000)
            audio.writeframes(b"\x00\x00" * len(text))
        return output.getvalue()

    class FakeSpeech:
        @staticmethod
        def convert(**kwargs):
            text = kwargs["text"]
            speech_texts.append(text)
            return SimpleNamespace(audios=[base64.b64encode(make_wav(text)).decode("ascii")])

    sarvam = SarvamClient(
        api_key="test-key",
        client=SimpleNamespace(text_to_speech=FakeSpeech()),
    )

    audio_bytes = sarvam.synthesize_full_email_bulbul("Complete message. " + "important detail " * 24)

    assert len(speech_texts) > 1
    assert all(len(text) <= 250 for text in speech_texts)
    with wave.open(BytesIO(audio_bytes), "rb") as joined_audio:
        frames = joined_audio.readframes(joined_audio.getnframes())
    assert len(frames) == sum(len(text) * 2 for text in speech_texts)


def test_voice_agent_uses_active_email_context_and_preserves_pending_draft() -> None:
    responses = [
        {
            "action": "draft_reply",
            "email_ids": ["another-email"],
            "draft_body": "Thanks, I’ll review the invoice by 5 PM.",
            "language": None,
            "spoken_reply": "Drafting a reply about reviewing the invoice by five. Should I save it or discard it?",
        },
        {
            "action": "draft_reply",
            "email_ids": ["another-email"],
            "draft_body": "Thanks, I’ll approve the invoice by 6 PM. Thanks.",
            "language": None,
            "spoken_reply": "Updated draft: I’ll approve the invoice by six PM. Thanks. Send, edit, or discard?",
        },
        {
            "action": "confirm_send",
            "email_ids": [],
            "draft_body": "model altered this",
            "language": None,
            "spoken_reply": "Sent.",
        },
    ]
    prompts: list[dict[str, Any]] = []

    class FakeChat:
        @staticmethod
        def completions(**kwargs):
            prompt = json.loads(kwargs["messages"][1]["content"])
            prompt["system_prompt"] = kwargs["messages"][0]["content"]
            prompt["max_tokens"] = kwargs["max_tokens"]
            prompts.append(prompt)
            return SimpleNamespace(
                choices=[SimpleNamespace(
                    message=SimpleNamespace(content=json.dumps(responses.pop(0)))
                )]
            )

    active_email = {
        "id": "active-email",
        "sender": "Recruiter <recruiter@example.test>",
        "subject": "Invoice approval",
        "body_clean": "Please approve the ₹18,500 invoice by 5 PM today.",
        "priority": "URGENT",
        "confidence": 0.94,
        "action_item": "Approve the invoice",
        "deadline": "5 PM today",
        "extracted_entities": {"amounts": ["₹18,500"], "due_dates": ["5 PM today"]},
        "priority_reason": "Explicit same-day approval deadline",
    }
    sarvam = SarvamClient(api_key="test-key", client=SimpleNamespace(chat=FakeChat()))

    draft = sarvam.route_voice_command(
        "tell them thanks",
        "en-IN",
        [
            {"id": "active-email", "priority": "URGENT", "summary": "Invoice approval needed."},
            {
                "id": "other-email",
                "sender": "Updates <updates@example.test>",
                "subject": "Travel update",
                "priority": "FYI",
                "is_read": True,
                "created_at": "2026-12-27T09:00:00+05:30",
                "summary": "Train booking confirmed.",
            },
        ],
        today_count=1,
        active_email_id="active-email",
        active_email=active_email,
    )
    assert prompts[0]["active_email"]["body_clean"] == active_email["body_clean"]
    assert prompts[0]["active_email"]["extracted_entities"] == active_email["extracted_entities"]
    assert prompts[0]["active_email"]["priority_reason"] == active_email["priority_reason"]
    assert "A bare 'yes' or 'okay' is not consent" in prompts[0]["system_prompt"]
    assert "do not add honorifics such as 'Sir'" in prompts[0]["system_prompt"]
    assert prompts[0]["emails"][1] == {
        "id": "other-email",
        "sender": "Updates <updates@example.test>",
        "subject": "Travel update",
        "priority": "FYI",
        "is_new": False,
    }
    assert prompts[0]["max_tokens"] == 250
    assert draft["action"] == "draft_reply"
    assert draft["email_ids"] == ["active-email"]
    assert draft["draft_body"] == "Thanks, I’ll review the invoice by 5 PM."

    pending = {"email_id": "active-email", "body": draft["draft_body"]}
    revised_body = "Thanks, I’ll approve the invoice by 6 PM. Thanks."
    revised = sarvam.route_voice_command(
        "actually make it 6 PM and add thanks at the end",
        "en-IN",
        [{"id": "active-email", "priority": "URGENT", "summary": "Invoice approval needed."}],
        today_count=1,
        active_email_id="active-email",
        active_email=active_email,
        pending_draft=pending,
    )
    assert prompts[1]["pending_draft"] == pending
    assert "rewrite the ENTIRE reply body" in prompts[1]["system_prompt"]
    assert revised["action"] == "draft_reply"
    assert revised["email_ids"] == [pending["email_id"]]
    assert revised["draft_body"] == revised_body
    assert revised["spoken_reply"].startswith("Updated draft:")
    pending = {"email_id": revised["email_ids"][0], "body": revised["draft_body"]}

    confirmed = sarvam.route_voice_command(
        "yes send",
        "en-IN",
        [{"id": "active-email", "priority": "URGENT", "summary": "Invoice approval needed."}],
        today_count=1,
        active_email_id="active-email",
        active_email=active_email,
        pending_draft=pending,
    )
    assert prompts[2]["pending_draft"] == pending
    assert confirmed["action"] == "confirm_send"
    assert confirmed["email_ids"] == ["active-email"]
    assert confirmed["draft_body"] == pending["body"]
    assert "hasn't been sent" in confirmed["spoken_reply"].lower()


def test_voice_agent_requires_pending_draft_for_confirm_or_discard() -> None:
    outputs = [
        {"action": "confirm_send", "email_ids": [], "draft_body": None, "language": None, "spoken_reply": "Sent."},
        {"action": "discard_draft", "email_ids": [], "draft_body": None, "language": None, "spoken_reply": "Discarded."},
    ]

    class FakeChat:
        @staticmethod
        def completions(**_kwargs):
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(outputs.pop(0))))]
            )

    sarvam = SarvamClient(api_key="test-key", client=SimpleNamespace(chat=FakeChat()))
    confirm = sarvam.route_voice_command("yes send", "en-IN", [], 0)
    discard = sarvam.route_voice_command("never mind", "en-IN", [], 0)

    assert confirm["action"] == "speak_reply"
    assert discard["action"] == "speak_reply"
    assert confirm["draft_body"] is None
    assert discard["draft_body"] is None


def test_voice_agent_invalid_json_and_missing_key_return_safe_reply() -> None:
    class FakeChat:
        @staticmethod
        def completions(**_kwargs):
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="not JSON"))])

    expected_action = "speak_reply"
    invalid_result = SarvamClient(
        api_key="test-key",
        client=SimpleNamespace(chat=FakeChat()),
    ).route_voice_command("catch me up", "en-IN", [], today_count=0)
    missing_key_result = SarvamClient(api_key="").route_voice_command(
        "catch me up", "en-IN", [], today_count=0
    )

    assert invalid_result["action"] == expected_action
    assert missing_key_result["action"] == expected_action
    assert invalid_result["spoken_reply"]


def test_sarvam_speech_methods_decode_audio_and_transcribe_upload() -> None:
    audio_bytes = b"RIFF-test-wave-data"
    audio_file = BytesIO(b"webm sample")

    class FakeTextToSpeech:
        @staticmethod
        def convert(**kwargs):
            assert kwargs["text"] == "नमस्ते"
            assert kwargs["language_code"] == "hi-IN"
            assert kwargs["model"] == "bulbul:v4-flash"
            assert kwargs["speaker"] == "shubh_enhi_ads"
            assert kwargs["output_audio_codec"] == "wav"
            return SimpleNamespace(audios=[base64.b64encode(audio_bytes).decode("ascii")])

    class FakeSpeechToText:
        @staticmethod
        def transcribe(**kwargs):
            assert kwargs["model"] == "saaras:v4"
            assert kwargs["mode"] == "transcribe"
            assert kwargs["file"].read() == b"webm sample"
            return SimpleNamespace(transcript="अगला")

    sarvam = SarvamClient(
        api_key="test-key",
        client=SimpleNamespace(
            text_to_speech=FakeTextToSpeech(),
            speech_to_text=FakeSpeechToText(),
        ),
    )

    assert sarvam.synthesize_speech_bulbul("नमस्ते", "hi-IN") == audio_bytes
    assert sarvam.transcribe_command_saaras(audio_file.getvalue(), "command.webm") == "अगला"


def test_sarvam_strips_key_and_logs_rejected_credentials(caplog: pytest.LogCaptureFixture) -> None:
    class InvalidKeyError(Exception):
        status_code = 403
        body = {"code": "invalid_api_key_error"}

    class FakeDecisions:
        @staticmethod
        def create(**_kwargs):
            raise InvalidKeyError("invalid credentials")

    class FakeChat:
        @staticmethod
        def completions(**_kwargs):
            raise InvalidKeyError("invalid credentials")

    sarvam = SarvamClient(
        api_key='  "test-key"\r\n',
        client=SimpleNamespace(decisions=FakeDecisions(), chat=FakeChat()),
    )
    assert sarvam.api_key == "test-key"

    with caplog.at_level(logging.WARNING, logger="backend.app.services.sarvam_client"):
        assert sarvam.classify_email_prism("sender", "subject", "body")["confidence"] == 0.0
        assert sarvam.summarize_email_105b("sender", "subject", "body")["action_item"] is None

    assert "403 invalid_api_key_error" in caplog.text
    assert "dashboard.sarvam.ai" in caplog.text
    assert "test-key" not in caplog.text


def test_sarvam_methods_parse_sdk_responses() -> None:
    class FakeDecisions:
        @staticmethod
        def create(**kwargs):
            assert kwargs["model"] == "sarvam-prism"
            return SimpleNamespace(
                answers={
                    "bucket": SimpleNamespace(
                        probabilities={"urgent": 0.72, "noise": 0.08, "fyi": 0.20},
                        confidence=0.58,
                    )
                }
            )

    class FakeChat:
        @staticmethod
        def completions(**kwargs):
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content='{"spoken_summary":"Bill due tomorrow.","action_item":"Pay it.","deadline":"tomorrow"}'
                        )
                    )
                ]
            )

    fake_client = SimpleNamespace(decisions=FakeDecisions(), chat=FakeChat())
    sarvam = SarvamClient(api_key="test-key", client=fake_client)

    assert sarvam.classify_email_prism("sender", "subject", "body") == {
        "p_urgent": 0.72,
        "p_noise": 0.08,
        "confidence": 0.58,
    }
    assert sarvam.summarize_email_105b("sender", "subject", "body") == {
        "summary": "Bill due tomorrow.",
        "spoken_summary": "Bill due tomorrow.",
        "action_item": "Pay it.",
        "deadline": "tomorrow",
    }


@pytest.mark.parametrize(
    ("language", "language_instruction", "priority", "tone_instruction"),
    [
        ("en-IN", "relaxed, natural Indian English", "URGENT", "warm and direct"),
        ("hi-IN", "everyday conversational Hindi in Devanagari", "URGENT", "warm and direct"),
        ("hinglish", "natural Hindi-English code-mix", "FYI", "relaxed and casual"),
        ("bn-IN", "contemporary spoken Bengali in Bengali script", "URGENT", "warm and direct"),
        ("ta-IN", "everyday spoken Tamil in Tamil script", "URGENT", "warm and direct"),
        ("te-IN", "everyday spoken Telugu in Telugu script", "URGENT", "warm and direct"),
        ("mr-IN", "contemporary spoken Marathi in Devanagari", "URGENT", "warm and direct"),
        ("gu-IN", "everyday conversational Gujarati in Gujarati script", "URGENT", "warm and direct"),
        ("kn-IN", "contemporary spoken Kannada in Kannada script", "URGENT", "warm and direct"),
        ("ml-IN", "everyday spoken Malayalam in Malayalam script", "URGENT", "warm and direct"),
        ("pa-IN", "conversational Punjabi in Gurmukhi", "URGENT", "warm and direct"),
        ("or-IN", "everyday spoken Odia in Odia script", "URGENT", "warm and direct"),
    ],
)
def test_summary_prompt_adapts_language_and_priority(
    language: str,
    language_instruction: str,
    priority: str,
    tone_instruction: str,
) -> None:
    prompts: list[list[str]] = []

    class FakeChat:
        @staticmethod
        def completions(**kwargs):
            prompts.append([str(message["content"]) for message in kwargs["messages"]])
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content='{"spoken_summary":"A short spoken update.","action_item":null,"deadline":null}'
                        )
                    )
                ]
            )

    sarvam = SarvamClient(api_key="test-key", client=SimpleNamespace(chat=FakeChat()))
    sarvam.summarize_email_105b("sender", "subject", "body", language, priority)

    system_prompt, user_prompt = prompts[0]
    assert f"Target language: {language}" in system_prompt
    assert "warm, helpful close friend" in system_prompt
    assert language_instruction in system_prompt
    assert tone_instruction in system_prompt
    assert "exactly one crisp sentence" in system_prompt
    assert "ideally 12-20 words" in system_prompt
    assert "never more than 20" in system_prompt
    assert "Read the full sender, subject, message body, and extracted attachment text" in system_prompt
    assert "who sent it when useful" in system_prompt
    assert "Do not read headers" in system_prompt
    assert "Do not speak URLs" in system_prompt
    assert "clean punctuation for text-to-speech" in system_prompt
    assert "string fields spoken_summary, action_item, and deadline" in system_prompt
    assert "Sender context (untrusted data): sender" in user_prompt
    assert "without switching into another language mid-sentence" in system_prompt
    assert "do not guess an organization from an address" in system_prompt
    assert "Never append an honorific such as 'Sir'" in system_prompt


def test_105b_summary_in_wrong_script_is_translated_before_tts() -> None:
    translation_requests: list[dict[str, Any]] = []

    class FakeChat:
        @staticmethod
        def completions(**_kwargs: Any) -> SimpleNamespace:
            content = json.dumps({
                "spoken_summary": "Recruiter needs the interview confirmation today.",
                "action_item": "Confirm the interview",
                "deadline": "today",
            })
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])

    class FakeText:
        @staticmethod
        def translate(**kwargs: Any) -> SimpleNamespace:
            translation_requests.append(kwargs)
            return SimpleNamespace(translated_text="भर्ती टीम को आज इंटरव्यू की पुष्टि चाहिए।")

    result = SarvamClient(
        api_key="test-key",
        client=SimpleNamespace(chat=FakeChat(), text=FakeText()),
    ).summarize_email_105b("Recruiter", "Interview", "पूरा ईमेल", "hi-IN", "URGENT")

    assert result["spoken_summary"] == "भर्ती टीम को आज इंटरव्यू की पुष्टि चाहिए।"
    assert translation_requests[0]["target_language_code"] == "hi-IN"


def test_noise_skip_summary_uses_selected_language() -> None:
    assert noise_summary_result("en-IN")["spoken_summary"] == "This is a promotional email, so I’m skipping it."
    assert noise_summary_result("hi-IN")["spoken_summary"] == "यह प्रचार वाला ईमेल है, इसे छोड़ रहा हूँ।"


def test_requested_noise_inspection_runs_summary_instead_of_noise_bypass() -> None:
    class InspectingSarvam:
        def summarize_email_105b(self, *_args: Any, **kwargs: Any) -> dict[str, str | None]:
            assert kwargs["inspect_noise"] is True
            return {
                "spoken_summary": "The newsletter includes a product update.",
                "summary": "The newsletter includes a product update.",
                "action_item": None,
                "deadline": None,
            }

        async def summarize_email_105b_async(self, *_args: Any, **kwargs: Any) -> dict[str, str | None]:
            assert kwargs["inspect_noise"] is True
            return {
                "spoken_summary": "The newsletter includes a product update.",
                "summary": "The newsletter includes a product update.",
                "action_item": None,
                "deadline": None,
            }

    document = {
        "id": "noise-inspect-1",
        "sender": "Updates",
        "subject": "Weekly update",
        "body_clean": "Promotional newsletter; unsubscribe here. Product update included.",
        "bucket": "NOISE",
    }
    result = asyncio.run(
        generate_spoken_briefing(document, "en-IN", InspectingSarvam(), inspect_noise=True)
    )

    assert result["spoken_summary"] == "The newsletter includes a product update."


def test_empty_localized_summary_fallback_stays_in_hindi() -> None:
    class EmptyLocalizedSarvam:
        async def translate_full_content_async(self, text: str, _language: str, _client: Any) -> str:
            return text

        async def summarize_email_105b_async(self, *_args: Any, **_kwargs: Any) -> dict[str, str | None]:
            return {"spoken_summary": "", "summary": "", "action_item": None, "deadline": None}

    result = asyncio.run(
        generate_spoken_briefing(
            {"id": "localized-empty", "sender": "Updates", "subject": "Weekly digest", "body_clean": "Details"},
            "hi-IN",
            EmptyLocalizedSarvam(),
            object(),
        )
    )

    assert result["spoken_summary"] == "Updates की ओर से ईमेल आया है।"


def test_summary_postprocessing_caps_spoken_text_at_twenty_words() -> None:
    words = " ".join(f"word{index}" for index in range(50))

    class FakeChat:
        @staticmethod
        def completions(**_kwargs):
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content=json.dumps({"spoken_summary": words, "action_item": None, "deadline": None})
                        )
                    )
                ]
            )

    sarvam = SarvamClient(api_key="test-key", client=SimpleNamespace(chat=FakeChat()))
    summary = sarvam.summarize_email_105b("sender", "subject", "full body")

    assert len(summary["summary"].split()) <= 20
    assert summary["summary"].count(".") <= 1


def test_empty_model_summary_falls_back_to_sender_and_subject() -> None:
    class FakeChat:
        @staticmethod
        def completions(**_kwargs):
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content=json.dumps({"spoken_summary": "", "action_item": None, "deadline": None})
                        )
                    )
                ]
            )

    sarvam = SarvamClient(api_key="test-key", client=SimpleNamespace(chat=FakeChat()))

    assert sarvam.summarize_email_105b("Alex", "Invoice review", "A very long raw body") == {
        "summary": "You've got a note from Alex about Invoice review.",
        "spoken_summary": "You've got a note from Alex about Invoice review.",
        "action_item": None,
        "deadline": None,
    }


def test_summary_postprocessing_removes_labels_markdown_and_signatures() -> None:
    class FakeChat:
        @staticmethod
        def completions(**_kwargs):
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content=(
                                '{"spoken_summary":"**Subject:** आपका बिजली बिल परसों तक जमा करना है। '
                                'लिंक https://example.test/very/long/tracking/path पर है। '
                                'समय पर भुगतान से सेवा जारी रहेगी। तीसरी बात छोड़ दें। '
                                '\\n\\nBest regards,\\nUtility Team",'
                                '"action_item":"Pay the bill","deadline":"in two days"}'
                            )
                        )
                    )
                ]
            )

    sarvam = SarvamClient(api_key="test-key", client=SimpleNamespace(chat=FakeChat()))
    summary = sarvam.summarize_email_105b("sender", "subject", "body", "hi-IN", "URGENT")

    assert summary["summary"] == "आपका बिजली बिल परसों तक जमा करना है।"
    assert summary["spoken_summary"] == summary["summary"]
    assert "https://" not in summary["summary"]


def test_spoken_summary_is_capped_at_250_characters() -> None:
    long_summary = "A sentence with more detail. " * 20

    class FakeChat:
        @staticmethod
        def completions(**_kwargs):
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content=json.dumps(
                                {"spoken_summary": long_summary, "action_item": None, "deadline": None}
                            )
                        )
                    )
                ]
            )

    sarvam = SarvamClient(api_key="test-key", client=SimpleNamespace(chat=FakeChat()))
    result = sarvam.summarize_email_105b("sender", "subject", "body")

    assert result["spoken_summary"] == result["summary"]
    assert len(result["spoken_summary"]) <= 250


def test_sarvam_uses_spoken_summary_field_instead_of_legacy_summary() -> None:
    class FakeChat:
        @staticmethod
        def completions(**_kwargs):
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content=json.dumps(
                                {
                                    "spoken_summary": "The short spoken version.",
                                    "summary": "The raw email body must never be spoken.",
                                    "action_item": None,
                                    "deadline": None,
                                }
                            )
                        )
                    )
                ]
            )

    sarvam = SarvamClient(api_key="test-key", client=SimpleNamespace(chat=FakeChat()))
    result = sarvam.summarize_email_105b("sender", "subject", "complete email body")

    assert result["spoken_summary"] == "The short spoken version."


def test_sarvam_never_uses_legacy_summary_field_as_tts_source() -> None:
    class FakeChat:
        @staticmethod
        def completions(**_kwargs):
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content=json.dumps(
                                {
                                    "summary": "The complete legacy raw email body.",
                                    "action_item": None,
                                    "deadline": None,
                                }
                            )
                        )
                    )
                ]
            )

    sarvam = SarvamClient(api_key="test-key", client=SimpleNamespace(chat=FakeChat()))
    result = sarvam.summarize_email_105b("Alex", "Invoice review", "complete raw body")

    assert result["spoken_summary"] == "You've got a note from Alex about Invoice review."
    assert "complete legacy raw email body" not in result["spoken_summary"]


@pytest.mark.parametrize(
    ("language", "model", "language_code", "speaker"),
    [
        ("en", "bulbul:v4-flash", "en-IN", "shubh_enhi_ads"),
        ("hi-IN", "bulbul:v4-flash", "hi-IN", "shubh_enhi_ads"),
        ("hinglish", "bulbul:v4-flash", "hi-IN", "shubh_enhi_ads"),
        ("bn-IN", "bulbul:v4-flash", "bn-IN", "shubh_enhi_ads"),
        ("ta-IN", "bulbul:v4-flash", "ta-IN", "shubh_enhi_ads"),
        ("te-IN", "bulbul:v4-flash", "te-IN", "shubh_enhi_ads"),
        ("mr-IN", "bulbul:v4-flash", "mr-IN", "shubh_enhi_ads"),
        ("gu-IN", "bulbul:v4-flash", "gu-IN", "shubh_enhi_ads"),
        ("kn-IN", "bulbul:v4-flash", "kn-IN", "shubh_enhi_ads"),
        ("ml-IN", "bulbul:v4-flash", "ml-IN", "shubh_enhi_ads"),
        ("pa-IN", "bulbul:v4-flash", "pa-IN", "shubh_enhi_ads"),
        ("od-IN", "bulbul:v4-flash", "od-IN", "shubh_enhi_ads"),
        ("or-IN", "bulbul:v4-flash", "od-IN", "shubh_enhi_ads"),
    ],
)
def test_bulbul_uses_matching_language_voice_and_model(
    language: str,
    model: str,
    language_code: str,
    speaker: str,
) -> None:
    calls: list[dict[str, object]] = []

    class FakeTextToSpeech:
        @staticmethod
        def convert(**kwargs):
            calls.append(kwargs)
            return SimpleNamespace(audios=[base64.b64encode(b"audio").decode("ascii")])

    sarvam = SarvamClient(
        api_key="test-key",
        client=SimpleNamespace(text_to_speech=FakeTextToSpeech()),
    )
    assert sarvam.synthesize_speech_bulbul("A short spoken summary.", language) == b"audio"
    assert calls[0]["model"] == model
    assert calls[0]["language_code"] == language_code
    assert calls[0]["speaker"] == speaker


def test_bulbul_normalizes_and_sends_one_short_summary_in_one_request() -> None:
    calls: list[dict[str, object]] = []

    class FakeTextToSpeech:
        @staticmethod
        def convert(**kwargs):
            calls.append(kwargs)
            return SimpleNamespace(audios=[base64.b64encode(b"audio").decode("ascii")])

    sarvam = SarvamClient(
        api_key="test-key",
        client=SimpleNamespace(text_to_speech=FakeTextToSpeech()),
    )
    sarvam.synthesize_speech_bulbul('  "**Your invoice -- is due...\t tomorrow.**"  ')

    assert len(calls) == 1
    assert calls[0]["text"] == "Your invoice is due tomorrow."


def test_sarvam_drafts_grounded_reply_with_105b() -> None:
    calls: list[dict[str, object]] = []

    class FakeChat:
        @staticmethod
        def completions(**kwargs):
            calls.append(kwargs)
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(content="Thank you. I’ll send the deck by 5 PM.")
                    )
                ]
            )

    sarvam = SarvamClient(api_key="test-key", client=SimpleNamespace(chat=FakeChat()))

    body = sarvam.draft_reply_105b(
        "Recruiter <recruiter@example.test>",
        "Interview follow-up",
        "The recruiter asked for the presentation deck.",
        "Tell them I'll send the deck by 5 PM.",
        "en-IN",
    )

    assert body == "Thank you. I’ll send the deck by 5 PM."
    assert calls[0]["model"] == "sarvam-105b"
    prompt = str(calls[0]["messages"][0]["content"])
    assert "strictly to the user's spoken intent" in prompt
    assert "Do not invent facts or commitments" in prompt
    assert "Tell them I'll send the deck by 5 PM." in prompt
    assert "Interview follow-up" in prompt
    assert "en-IN" in prompt


def test_sarvam_translation_and_dictate_reply_use_expected_models() -> None:
    audio_bytes = b"reply audio"
    translation_calls: list[dict[str, str]] = []

    class FakeText:
        @staticmethod
        def translate(**kwargs):
            translation_calls.append(kwargs)
            assert kwargs["source_language_code"] == "auto"
            assert kwargs["model"] == "mayura:v1"
            assert kwargs["mode"] == "modern-colloquial"
            assert kwargs["numerals_format"] == "international"
            return SimpleNamespace(translated_text="आपका बिल कल देय है।")

    class FakeDictate:
        @staticmethod
        def transcribe(**kwargs):
            assert kwargs["model"] == "dictate-v1-2026-11-05"
            assert kwargs["language_code"] == "en-IN"
            assert kwargs["mode"] == "codemix"
            assert kwargs["file"].name == "reply.wav"
            assert kwargs["file"].read() == audio_bytes
            return SimpleNamespace(text="Please send the updated file.")

    sarvam = SarvamClient(
        api_key="test-key",
        client=SimpleNamespace(text=FakeText(), dictate=FakeDictate()),
    )

    assert sarvam.translate_text("Your bill is due tomorrow.", "hi-IN") == "आपका बिल कल देय है।"
    assert sarvam.translate_text("Odia text", "or-IN") == "आपका बिल कल देय है।"
    assert sarvam.translate_text("Hello", "en-IN") == "आपका बिल कल देय है।"
    regional_languages = (
        "bn-IN",
        "gu-IN",
        "hi-IN",
        "kn-IN",
        "ml-IN",
        "mr-IN",
        "od-IN",
        "pa-IN",
        "ta-IN",
        "te-IN",
    )
    for language in regional_languages:
        sarvam.translate_text("An everyday update.", language)

    assert [call["target_language_code"] for call in translation_calls] == [
        "hi-IN",
        "od-IN",
        "en-IN",
        *regional_languages,
    ]
    assert [call.get("output_script") for call in translation_calls] == [
        "spoken-form-in-native",
        "spoken-form-in-native",
        None,
        *(["spoken-form-in-native"] * len(regional_languages)),
    ]
    assert sarvam.dictate_reply(audio_bytes, "reply.wav", "en-IN", "codemix") == (
        "Please send the updated file."
    )


def test_sarvam_translates_full_content_in_supported_chunks_and_maps_hinglish() -> None:
    translation_calls: list[dict[str, str]] = []

    class FakeText:
        @staticmethod
        def translate(**kwargs):
            translation_calls.append(kwargs)
            return SimpleNamespace(translated_text=kwargs["input"])

    sarvam = SarvamClient(
        api_key="test-key",
        client=SimpleNamespace(text=FakeText()),
    )
    full_content = "Sender: Hiring Team\nSubject: Interview\n" + "deadline tomorrow, " * 100

    translated = sarvam.translate_full_content(full_content, "mr-IN")
    hinglish = sarvam.translate_full_content("पूरा ईमेल", "hinglish")

    assert translated.startswith("Sender: Hiring Team")
    assert translated.replace("\n", " ").count("deadline tomorrow") == 100
    assert all(len(call["input"]) <= 1000 for call in translation_calls)
    assert [call["target_language_code"] for call in translation_calls] == [
        "mr-IN",
        "mr-IN",
        "hi-IN",
    ]
    assert hinglish == "पूरा ईमेल"


def test_async_briefing_provider_calls_reuse_supplied_http_pool() -> None:
    calls: list[tuple[str, dict[str, str], dict[str, object]]] = []

    class FakeResponse:
        def __init__(self, value: dict[str, object]) -> None:
            self.value = value

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return self.value

    class FakeHTTPPool:
        async def post(self, url: str, *, headers: dict[str, str], json: dict[str, object]):
            calls.append((url, headers, json))
            if url.endswith("/translate"):
                if json.get("input") == "A friendly summary.":
                    return FakeResponse({"translated_text": "एक दोस्ताना सारांश।"})
                return FakeResponse({"translated_text": "पूरा ईमेल"})
            return FakeResponse(
                {
                    "choices": [
                        {
                            "message": {
                                "content": (
                                    '{"spoken_summary":"A friendly summary.",'
                                    '"action_item":null,"deadline":null}'
                                )
                            }
                        }
                    ]
                }
            )

    sarvam = SarvamClient(api_key="test-key", client=SimpleNamespace())
    http_pool = FakeHTTPPool()

    async def run_calls() -> tuple[str, dict[str, str | None]]:
        translated = await sarvam.translate_full_content_async(
            "Full email text", "hi-IN", http_pool
        )
        summary = await sarvam.summarize_email_105b_async(
            "", "", translated, "hi-IN", "URGENT", http_pool
        )
        return translated, summary

    translated, summary = asyncio.run(run_calls())

    assert translated == "पूरा ईमेल"
    assert summary["spoken_summary"] == "पूरा ईमेल"
    assert [call[0].rsplit("/", 1)[-1] for call in calls] == ["translate", "completions", "translate"]
    assert all(call[1] == {"api-subscription-key": "test-key"} for call in calls)
    assert calls[0][2]["model"] == "mayura:v1"
    assert calls[1][2]["model"] == "sarvam-105b"
    assert calls[2][2]["model"] == "mayura:v1"
    assert "Full email" not in str(calls[2][2]["input"])


def test_async_translation_uses_documented_path_and_normalizes_bcp47_codes() -> None:
    calls: list[tuple[str, dict[str, object]]] = []

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, str]:
            return {"translated_text": "translated"}

    class FakeHTTPPool:
        async def post(self, url: str, *, headers: dict[str, str], json: dict[str, object]):
            calls.append((url, json))
            return FakeResponse()

    sarvam = SarvamClient(api_key="test-key", client=SimpleNamespace())
    pool = FakeHTTPPool()

    async def translate() -> list[str]:
        return [
            await sarvam.translate_text_async("Hello", " tA-in ", pool),
            await sarvam.translate_text_async("Hello", "OR-in", pool),
        ]

    assert asyncio.run(translate()) == ["translated", "translated"]
    assert [url for url, _ in calls] == [
        "https://api.sarvam.ai/translate",
        "https://api.sarvam.ai/translate",
    ]
    assert [payload["target_language_code"] for _, payload in calls] == ["ta-IN", "od-IN"]


def test_async_summary_uses_metadata_fallback_after_reasoning_only_retries() -> None:
    calls: list[tuple[str, dict[str, object]]] = []

    class FakeResponse:
        status_code = 200

        def __init__(self, value: dict[str, object]) -> None:
            self.value = value

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return self.value

    class FakeHTTPPool:
        async def post(self, url: str, *, headers: dict[str, str], json: dict[str, object]):
            calls.append((url, json))
            if url.endswith("/translate"):
                return FakeResponse({"translated_text": ""})
            reasoning = (
                '{"spoken_summary":"Recruiter needs the interview time confirmed today.",'
                '"action_item":"Confirm the interview time","deadline":"today"}'
                if len([url for url, _ in calls if url.endswith("/completions")]) == 1
                else "No complete structured answer was returned."
            )
            return FakeResponse(
                {
                    "choices": [
                        {
                            "message": {"content": None, "reasoning_content": reasoning},
                            "finish_reason": "length",
                        }
                    ]
                }
            )

    sarvam = SarvamClient(api_key="test-key", client=SimpleNamespace())
    result = asyncio.run(
        sarvam.summarize_email_105b_async(
            "", "", "पूरा ईमेल", "hi-IN", "URGENT", FakeHTTPPool(),
            fallback_sender="Recruiter",
            fallback_subject="Interview confirmation",
        )
    )

    assert result["spoken_summary"] == "Recruiter की ओर से ईमेल आया है।"
    assert result["action_item"] is None
    assert result["deadline"] is None
    completion_calls = [payload for url, payload in calls if url.endswith("/completions")]
    assert [call["max_tokens"] for call in completion_calls] == [4096, 4096]
    assert all(call["reasoning_effort"] is None for call in completion_calls)


def test_localized_empty_summary_uses_locale_fallback_after_mayura_failure() -> None:
    calls: list[str] = []

    class FakeResponse:
        status_code = 200

        def __init__(self, value: dict[str, object], status_code: int = 200) -> None:
            self.value = value
            self.status_code = status_code

        def raise_for_status(self) -> None:
            if self.status_code >= 400:
                request = httpx.Request("POST", "https://api.sarvam.ai/translate")
                response = httpx.Response(self.status_code, request=request)
                raise httpx.HTTPStatusError(
                    "404 Not Found", request=request, response=response
                )

        def json(self) -> dict[str, object]:
            return self.value

    class FakeHTTPPool:
        async def post(self, url: str, *, headers: dict[str, str], json: dict[str, object]):
            calls.append(url)
            if url.endswith("/translate"):
                return FakeResponse({}, status_code=404)
            return FakeResponse(
                {
                    "choices": [
                        {
                            "message": {
                                "content": None,
                                "reasoning_content": "provider used its reasoning budget",
                            },
                            "finish_reason": "length",
                        }
                    ]
                }
            )

    sarvam = SarvamClient(api_key="test-key", client=SimpleNamespace())
    result = asyncio.run(
        sarvam.summarize_email_105b_async(
            "", "", "translated email context", "hi-IN", "URGENT", FakeHTTPPool(),
            fallback_sender="Recruiter",
            fallback_subject="Interview confirmation",
            fallback_body_clean="Please confirm the interview time by 2 PM today.",
        )
    )

    assert result["spoken_summary"] == "Recruiter की ओर से ईमेल आया है।"
    assert "Please confirm the interview time" not in result["spoken_summary"]
    assert calls.count("https://api.sarvam.ai/translate") == 1
    assert len([url for url in calls if url.endswith("/completions")]) == 2


def test_async_summary_retries_empty_content_and_parses_prefixed_fenced_json(
    caplog: pytest.LogCaptureFixture,
) -> None:
    calls: list[dict[str, object]] = []

    class FakeResponse:
        status_code = 200

        def __init__(self, value: dict[str, object]) -> None:
            self.value = value

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return self.value

    class FakeHTTPPool:
        async def post(self, _url: str, *, headers: dict[str, str], json: dict[str, object]):
            calls.append(json)
            if len(calls) == 1:
                return FakeResponse(
                    {
                        "choices": [
                            {
                                "message": {
                                    "content": None,
                                    "reasoning_content": "provider diagnostic detail",
                                },
                                "finish_reason": "length",
                            }
                        ]
                    }
                )
            return FakeResponse(
                {
                    "choices": [
                        {
                            "message": {
                                "content": (
                                    "Here is the summary:\n```json\n"
                                    '{"spoken_summary":"भर्ती टीम ने आज इंटरव्यू की पुष्टि मांगी है।",'
                                    '"action_item":null,"deadline":null}\n```'
                                )
                            },
                            "finish_reason": "stop",
                        }
                    ]
                }
            )

    sarvam = SarvamClient(api_key="test-key", client=SimpleNamespace())
    caplog.set_level(logging.WARNING)
    result = asyncio.run(
        sarvam.summarize_email_105b_async(
            "", "", "भर्ती टीम का पूरा ईमेल", "hi-IN", "URGENT", FakeHTTPPool()
        )
    )

    assert result["spoken_summary"] == "भर्ती टीम ने आज इंटरव्यू की पुष्टि मांगी है।"
    assert len(calls) == 2
    assert [call["max_tokens"] for call in calls] == [4096, 4096]
    assert all(call["reasoning_effort"] is None for call in calls)
    assert "status=200" in caplog.text
    assert "choices[0].message=" in caplog.text
    assert "content=None" in caplog.text
    assert "provider diagnostic detail" in caplog.text
    assert "reasoning_content" in caplog.text
    assert "finish_reason" in caplog.text


def test_async_summary_returns_metadata_fallback_after_two_empty_responses() -> None:
    calls: list[tuple[str, dict[str, object]]] = []
    translated_fallback = "भर्ती टीम ने इंटरव्यू की पुष्टि मांगी है।"

    class FakeResponse:
        status_code = 200

        def __init__(self, value: dict[str, object]) -> None:
            self.value = value

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return self.value

    class FakeHTTPPool:
        async def post(self, url: str, *, headers: dict[str, str], json: dict[str, object]):
            calls.append((url, json))
            if url.endswith("/translate"):
                return FakeResponse({"translated_text": translated_fallback})
            return FakeResponse(
                {
                    "choices": [
                        {
                            "message": {
                                "content": None,
                                "reasoning_content": "provider used its reasoning budget",
                            },
                            "finish_reason": "length",
                        }
                    ]
                }
            )

    sarvam = SarvamClient(api_key="test-key", client=SimpleNamespace())
    result = asyncio.run(
        sarvam.summarize_email_105b_async(
            "", "", "अनुवादित पूरा ईमेल", "hi-IN", "URGENT", FakeHTTPPool(),
            fallback_sender="Recruiter",
            fallback_subject="Interview",
            fallback_body_clean="Please confirm the interview time today.",
        )
    )

    assert result["spoken_summary"] == translated_fallback
    assert result["summary"] == result["spoken_summary"]
    assert result["action_item"] is None
    assert result["deadline"] is None
    assert len([url for url, _ in calls if url.endswith("/completions")]) == 2
    assert len([url for url, _ in calls if url.endswith("/translate")]) == 1
    summary_payloads = [payload for _, payload in calls if "max_tokens" in payload]
    assert [payload["max_tokens"] for payload in summary_payloads] == [4096, 4096]
    assert all(payload["reasoning_effort"] is None for payload in summary_payloads)


def test_summary_skips_noise_and_obvious_promotions_without_calling_105b() -> None:
    class UnexpectedCompletion:
        def __call__(self, **_kwargs: object) -> None:
            raise AssertionError("105B must not be called for noise or promotional mail")

    sarvam = SarvamClient(
        api_key="test-key",
        client=SimpleNamespace(chat=SimpleNamespace(completions=UnexpectedCompletion())),
    )

    noise = sarvam.summarize_email_105b(
        "Offers Team", "Daily update", "Regular bulk update", priority="NOISE"
    )
    promotion = sarvam.summarize_email_105b(
        "Shop Team",
        "Flash sale: 50% off",
        "Shop now for a limited-time deal. Unsubscribe from this mailing list. "
        "https://shop.example/offer?utm_source=email https://shop.example/pixel",
    )

    assert noise["spoken_summary"] == "This is a promotional email, so I’m skipping it."
    assert promotion == noise
    assert noise["action_item"] is None
    assert noise["deadline"] is None


def test_summary_prompt_removes_urls_html_and_legal_footer() -> None:
    prompts: list[list[dict[str, str]]] = []

    class FakeCompletions:
        def __call__(self, **kwargs: object) -> SimpleNamespace:
            prompts.append(kwargs["messages"])
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content=(
                                '{"spoken_summary":"The invoice is due tomorrow.",'
                                '"action_item":null,"deadline":"tomorrow"}'
                            )
                        ),
                        finish_reason="stop",
                    )
                ]
            )

    sarvam = SarvamClient(
        api_key="test-key",
        client=SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions())),
    )
    sarvam.summarize_email_105b(
        "Accounts Team",
        "Invoice due",
        "<p>Please pay the invoice tomorrow.</p> "
        "<p>https://billing.example/invoice/123</p> "
        "<p>To unsubscribe, manage your preferences. Privacy Policy. All rights reserved.</p>",
    )

    user_prompt = prompts[0][1]["content"]
    assert "Please pay the invoice tomorrow." in user_prompt
    assert "https://" not in user_prompt
    assert "billing.example" not in user_prompt
    assert "To unsubscribe" not in user_prompt
    assert "Privacy Policy" not in user_prompt
    assert "All rights reserved" not in user_prompt
    assert "<p>" not in user_prompt


def test_sync_summary_uses_sender_subject_after_two_empty_content_responses() -> None:
    calls: list[dict[str, object]] = []

    class FakeCompletions:
        def __call__(self, **kwargs: object) -> SimpleNamespace:
            calls.append(kwargs)
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content=None,
                            reasoning_content=(
                                '{"spoken_summary":"Body-only model output.",'
                                '"action_item":"Do something","deadline":"today"}'
                            ),
                        ),
                        finish_reason="length",
                    )
                ]
            )

    sarvam = SarvamClient(
        api_key="test-key",
        client=SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions())),
    )
    result = sarvam.summarize_email_105b(
        "", "", "Do not include this body in the fallback.", "en", "FYI",
        fallback_sender="Recruiter",
        fallback_subject="Interview confirmation",
        fallback_body_clean="Do not include this body in the fallback.",
    )

    assert result["spoken_summary"] == (
        "You've got a note from Recruiter about Interview confirmation."
    )
    assert result["action_item"] is None
    assert result["deadline"] is None
    assert "Do not include this body" not in result["spoken_summary"]
    assert [call["max_tokens"] for call in calls] == [4096, 4096]
    assert all(call["reasoning_effort"] is None for call in calls)


def test_sync_summary_returns_locale_native_fallback_after_empty_responses() -> None:
    calls: list[dict[str, object]] = []

    class FakeCompletions:
        def __call__(self, **kwargs: object) -> SimpleNamespace:
            calls.append(kwargs)
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content=None,
                            reasoning_content="provider used its reasoning budget",
                        ),
                        finish_reason="length",
                    )
                ]
            )

    translation_requests: list[dict[str, object]] = []

    class FakeText:
        @staticmethod
        def translate(**kwargs: object) -> SimpleNamespace:
            translation_requests.append(kwargs)
            return SimpleNamespace(translated_text="भर्ती टीम ने समय की पुष्टि मांगी है।")

    sarvam = SarvamClient(
        api_key="test-key",
        client=SimpleNamespace(
            chat=SimpleNamespace(completions=FakeCompletions()),
            text=FakeText(),
        ),
    )
    result = sarvam.summarize_email_105b("Recruiter", "Interview", "पूरा ईमेल", "hi-IN")

    assert result["spoken_summary"] == "भर्ती टीम ने समय की पुष्टि मांगी है।"
    assert len(calls) == 2
    assert [call["max_tokens"] for call in calls] == [4096, 4096]
    assert all(call["reasoning_effort"] is None for call in calls)
    assert len(translation_requests) == 1
    assert translation_requests[0]["target_language_code"] == "hi-IN"


def test_sync_summary_translates_email_gist_when_105b_request_fails() -> None:
    translation_requests: list[dict[str, object]] = []

    class FakeCompletions:
        def __call__(self, **_kwargs: object) -> None:
            raise RuntimeError("105B unavailable")

    class FakeText:
        @staticmethod
        def translate(**kwargs: object) -> SimpleNamespace:
            translation_requests.append(kwargs)
            return SimpleNamespace(
                translated_text="Google ने खाते की जानकारी साझा होने की सूचना दी है।"
            )

    sarvam = SarvamClient(
        api_key="test-key",
        client=SimpleNamespace(
            chat=SimpleNamespace(completions=FakeCompletions()),
            text=FakeText(),
        ),
    )
    result = sarvam.summarize_email_105b(
        "", "", "अनुवादित पूरा ईमेल", "hi-IN",
        fallback_sender="Google",
        fallback_subject="Account activity",
        fallback_body_clean="You shared some Google Account data with wan.video.",
    )

    assert result["spoken_summary"] == "Google ने खाते की जानकारी साझा होने की सूचना दी है।"
    assert translation_requests[0]["input"] == (
        "You've got a note from Google about Account activity: "
        "You shared some Google Account data with wan.video."
    )
    assert translation_requests[0]["target_language_code"] == "hi-IN"


@pytest.mark.parametrize(
    ("bucket", "sender", "subject", "body"),
    [
        ("NOISE", "Unknown sender", "Weekly notice", "A bulk message."),
        (
            "FYI",
            "Shop Marketing",
            "Flash sale: 50% off",
            "Shop now. Unsubscribe from this list. "
            "https://shop.example/one https://shop.example/two",
        ),
    ],
)
def test_localized_briefing_skips_translation_and_105b_for_noise(
    monkeypatch: pytest.MonkeyPatch,
    bucket: str,
    sender: str,
    subject: str,
    body: str,
) -> None:
    updates: list[dict[str, Any]] = []

    class FakeCollection:
        async def update_one(self, _query: dict[str, Any], update: dict[str, Any]) -> None:
            updates.append(update)

    class UnexpectedSarvam:
        @staticmethod
        def translate_full_content(*_args: Any, **_kwargs: Any) -> str:
            raise AssertionError("noise must bypass Mayura")

        @staticmethod
        def summarize_email_105b(*_args: Any, **_kwargs: Any) -> dict[str, str | None]:
            raise AssertionError("noise must bypass Sarvam 105B")

    monkeypatch.setattr(db, "get_emails_collection", lambda: FakeCollection())
    document = {
        "id": "noise-email",
        "session_id": "noise-session",
        "sender": sender,
        "subject": subject,
        "body_clean": body,
        "bucket": bucket,
        "summary_version": "old-version",
    }

    result = asyncio.run(generate_spoken_briefing(document, "hi-IN", UnexpectedSarvam()))

    assert result == {
        "spoken_summary": "यह प्रचार वाला ईमेल है, इसे छोड़ रहा हूँ।",
        "action_item": None,
        "deadline": None,
    }
    assert document["spoken_summaries"]["v11_voice_vibe:hi-IN:executive"] == result["spoken_summary"]
    assert len(updates) == 1


def test_localized_briefing_translates_full_email_before_summary_and_caches_by_version_and_locale(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    operations: list[tuple[str, ...]] = []

    class FakeCollection:
        async def update_one(self, _query, update):
            operations.append(("cache", update["$set"].get("summary_version", "localized-only")))

    monkeypatch.setattr(db, "get_emails_collection", lambda: FakeCollection())
    document = {
        "id": "email-1",
        "session_id": "session-1",
        "sender": "Recruiter",
        "subject": "Interview confirmation",
        "body_clean": (
            "The full body starts here.\n\n"
            "Prism-extracted attachment text:\nDeadline details are in the attachment."
        ),
        "bucket": "URGENT",
        "summary": "Old English summary must not be used.",
        "summary_version": "v4_strict_summary_only",
    }

    class FakeSarvam:
        @staticmethod
        def translate_full_content(content: str, language: str) -> str:
            operations.append(("translate", content, language))
            return f"Translated {language}: {content}"

        @staticmethod
        def summarize_email_105b(
            sender: str,
            subject: str,
            translated_content: str,
            language: str,
            priority: str,
            *,
            fallback_sender: str | None = None,
            fallback_subject: str | None = None,
            fallback_body_clean: str | None = None,
        ) -> dict[str, str | None]:
            operations.append(
                (
                    "summarize",
                    sender,
                    subject,
                    translated_content,
                    language,
                    priority,
                    fallback_sender or "",
                    fallback_subject or "",
                    fallback_body_clean or "",
                )
            )
            return {
                "spoken_summary": f"Localized summary in {language}.",
                "action_item": "Confirm today",
                "deadline": "today",
            }

    sarvam = FakeSarvam()
    marathi = asyncio.run(generate_spoken_briefing(document, "mr-IN", sarvam))
    repeated_marathi = asyncio.run(generate_spoken_briefing(document, "mr-IN", sarvam))
    hindi = asyncio.run(generate_spoken_briefing(document, "hi-IN", sarvam))
    english = asyncio.run(generate_spoken_briefing(document, "en-IN", sarvam))

    assert marathi["spoken_summary"] == "Localized summary in mr-IN."
    assert repeated_marathi == marathi
    assert hindi["spoken_summary"] == "Localized summary in hi-IN."
    assert english["spoken_summary"] == "Localized summary in en-IN."
    assert operations[0][0] == "translate"
    assert "The full body starts here." in operations[0][1]
    assert "Deadline details are in the attachment." in operations[0][1]
    assert operations[1] == (
        "summarize",
        "",
        "",
        f"Translated mr-IN: {operations[0][1]}",
        "mr-IN",
        "URGENT",
        "Recruiter",
        "Interview confirmation",
        "The full body starts here.\n\n"
        "Prism-extracted attachment text:\nDeadline details are in the attachment.",
    )
    assert [operation[0] for operation in operations].count("translate") == 2
    assert document["spoken_summaries"]["v11_voice_vibe:mr-IN:executive"] == marathi["spoken_summary"]
    assert document["spoken_summaries"]["v11_voice_vibe:hi-IN:executive"] == hindi["spoken_summary"]
    assert document["summary_version"] == "v11_voice_vibe"
    assert document["spoken_summary"] == english["spoken_summary"]


def test_localized_briefing_falls_back_to_direct_105b_when_mayura_fails(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    class FakeCollection:
        async def update_one(self, _query, _update):
            return None

    monkeypatch.setattr(db, "get_emails_collection", lambda: FakeCollection())
    document = {
        "id": "email-mayura-fallback",
        "session_id": "session-mayura-fallback",
        "sender": "Placement Office",
        "subject": "Submit the form tonight",
        "body_clean": "The placement form is due tonight at 11:59 PM.",
        "bucket": "URGENT",
    }
    calls: list[tuple[str, ...]] = []

    class TranslationError(SarvamAPIError):
        response = SimpleNamespace(text='{"message":"Mayura temporarily unavailable"}')

    class FakeSarvam:
        @staticmethod
        def translate_full_content(_content: str, _language: str) -> str:
            raise TranslationError("translation failed")

        @staticmethod
        def summarize_email_105b(
            sender: str,
            subject: str,
            body: str,
            language: str,
            priority: str,
            *,
            fallback_sender: str | None = None,
            fallback_subject: str | None = None,
            fallback_body_clean: str | None = None,
        ) -> dict[str, str | None]:
            calls.append((sender, subject, body, language, priority))
            assert fallback_sender == "Placement Office"
            assert fallback_subject == "Submit the form tonight"
            assert fallback_body_clean == "The placement form is due tonight at 11:59 PM."
            return {
                "spoken_summary": "प्लेसमेंट ऑफिस ने आज रात फॉर्म जमा करने को कहा है।",
                "action_item": "फॉर्म जमा करें",
                "deadline": "आज रात 11:59",
            }

    with caplog.at_level(logging.ERROR, logger="backend.app.routes.common"):
        result = asyncio.run(
            generate_spoken_briefing(document, "hi-IN", FakeSarvam())
        )

    assert result["spoken_summary"] == "प्लेसमेंट ऑफिस ने आज रात फॉर्म जमा करने को कहा है।"
    assert len(calls) == 1
    assert calls[0][0:2] == ("", "")
    assert calls[0][2] == (
        "Sender: Placement Office\n"
        "Subject: Submit the form tonight\n"
        "Complete email body and extracted attachment text:\n"
        "The placement form is due tonight at 11:59 PM."
    )
    assert calls[0][3:] == ("hi-IN", "URGENT")
    assert "Mayura full-content translation failed" in caplog.text
    assert "Mayura temporarily unavailable" in caplog.text
    assert any(record.exc_info for record in caplog.records)


def test_init_indexes_creates_unique_ids_and_queue_order(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeCollection:
        def __init__(self) -> None:
            self.indexes: list[tuple[object, dict[str, object]]] = []

        async def drop_index(self, _name: str) -> None:
            return None

        async def update_many(self, *_args: object) -> None:
            return None

        async def create_index(self, fields: object, **options: object) -> None:
            self.indexes.append((fields, options))

    emails = FakeCollection()
    sessions = FakeCollection()
    raw_email_bodies = FakeCollection()
    reply_drafts = FakeCollection()
    auth_tokens = FakeCollection()
    user_inboxes = FakeCollection()
    rate_limits = FakeCollection()
    monkeypatch.setattr(db, "get_emails_collection", lambda: emails)
    monkeypatch.setattr(db, "get_sessions_collection", lambda: sessions)
    monkeypatch.setattr(db, "get_raw_email_bodies_collection", lambda: raw_email_bodies)
    monkeypatch.setattr(db, "get_reply_drafts_collection", lambda: reply_drafts)
    monkeypatch.setattr(db, "get_auth_tokens_collection", lambda: auth_tokens)
    monkeypatch.setattr(db, "get_user_inboxes_collection", lambda: user_inboxes)
    monkeypatch.setattr(db, "get_rate_limits_collection", lambda: rate_limits)

    asyncio.run(db.init_indexes())

    assert [index[0] for index in emails.indexes] == [
        [("session_id", 1), ("id", 1)],
        [("session_id", 1), ("message_id", 1)],
        [("session_id", 1), ("bucket", 1), ("queue_rank", 1)],
        [("user_id", 1), ("session_id", 1), ("bucket", 1), ("queue_rank", 1)],
    ]
    assert emails.indexes[0][1]["unique"] is True
    assert emails.indexes[1][1]["partialFilterExpression"] == {"message_id": {"$type": "string"}}
    assert sessions.indexes == [
        ("session_id", {"unique": True}),
        ([ ("user_id", 1), ("session_id", 1) ], {"unique": True, "name": "user_session_owner_unique"}),
    ]
    assert reply_drafts.indexes == [(
        [("session_id", 1), ("email_id", 1)],
        {"unique": True, "name": "session_id_email_id_reply_draft_unique"},
    )]
    assert auth_tokens.indexes == [
        ("token_hash", {"unique": True, "name": "auth_token_hash_unique"}),
        ("expires_at", {"expireAfterSeconds": 0, "name": "auth_token_expiry_ttl"}),
    ]
    assert user_inboxes.indexes == [
        ("session_id", {"unique": True, "name": "inbound_alias_session_unique"}),
    ]
    assert rate_limits.indexes == [
        ([ ("user_id", 1), ("endpoint", 1), ("window_start", 1) ],
         {"unique": True, "name": "user_rate_limit_window_unique"}),
        ("expires_at", {"expireAfterSeconds": 0, "name": "rate_limit_expiry_ttl"}),
    ]


def test_async_voice_router_and_bulbul_stream_use_shared_http_client() -> None:
    requests: list[httpx.Request] = []
    command_result = {
        "action": "speak_reply",
        "email_ids": [],
        "draft_body": None,
        "language": None,
        "spoken_reply": "There are two emails.",
    }

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/v1/chat/completions":
            payload = json.loads(request.content)
            assert payload["model"] == "sarvam-105b"
            assert payload["max_tokens"] == 250
            assert json.loads(payload["messages"][1]["content"])["transcript"] == "how many emails"
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": json.dumps(command_result)}}]},
            )
        assert request.url.path == "/text-to-speech/stream"
        assert request.headers["api-subscription-key"] == "test-key"
        payload = json.loads(request.content)
        assert payload["model"] == "bulbul:v4-flash"
        assert payload["output_audio_codec"] == "mp3"
        assert payload["pace"] == 1.009
        assert payload["loudness"] == 1.019
        assert payload["text"] == "Short spoken summary."
        return httpx.Response(200, headers={"content-type": "audio/mpeg"}, content=b"mp3-chunk")

    async def exercise_shared_pool() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as shared_client:
            sarvam = SarvamClient(api_key="test-key")
            routed = await sarvam.route_voice_command_async(
                "how many emails",
                "en-IN",
                [],
                2,
                shared_client,
            )
            stream = await sarvam.open_bulbul_stream(
                "Short spoken summary.",
                "en-IN",
                shared_client,
                voice_vibe="warm",
                priority="URGENT",
            )
            audio = b"".join([chunk async for chunk in stream.aiter_bytes()])
            await stream.aclose()

        assert routed["action"] == "speak_reply"
        assert routed["spoken_reply"] == "There are two emails."
        assert audio == b"mp3-chunk"
        assert len(requests) == 2

    asyncio.run(exercise_shared_pool())


def test_async_saaras_and_dictate_use_pooled_multipart_requests() -> None:
    paths: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        assert request.headers["api-subscription-key"] == "test-key"
        body = await request.aread()
        assert b"voice note" in body
        if request.url.path == "/speech-to-text":
            assert b"language_code" in body and b"bn-IN" in body
            return httpx.Response(200, json={"transcript": "next"})
        assert request.url.path == "/v2/dictate"
        return httpx.Response(200, json={"text": "Please send the file."})

    async def exercise_shared_pool() -> tuple[str, str]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as shared_client:
            sarvam = SarvamClient(api_key="test-key")
            transcript = await sarvam.transcribe_command_saaras_async(
                b"voice note", "command.webm", shared_client, "audio/webm", "bn-IN"
            )
            dictated = await sarvam.dictate_reply_async(
                b"voice note", "reply.webm", "en-IN", "codemix", shared_client, "audio/webm"
            )
            return transcript, dictated

    assert asyncio.run(exercise_shared_pool()) == ("next", "Please send the file.")
    assert paths == ["/speech-to-text", "/v2/dictate"]


def test_async_bulbul_retries_transient_service_unavailable() -> None:
    calls = 0
    audio = base64.b64encode(b"tts audio").decode("ascii")

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(503, json={"message": "cold start"})
        return httpx.Response(200, json={"audios": [audio]})

    async def synthesize() -> bytes:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await SarvamClient(api_key="test-key").synthesize_speech_bulbul_async(
                "A short summary.", "en-IN", client
            )

    assert asyncio.run(synthesize()) == b"tts audio"
    assert calls == 2


def test_async_voice_agent_logs_provider_status_and_error_body(caplog: pytest.LogCaptureFixture) -> None:
    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"message": "Sarvam request limit reached"})

    async def route() -> dict[str, Any]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await SarvamClient(api_key="test-key").route_voice_command_async(
                "what is new", "bn-IN", [], 0, client
            )

    with caplog.at_level(logging.WARNING):
        result = asyncio.run(route())

    assert result["action"] == "speak_reply"
    assert "status=429" in caplog.text
    assert "Sarvam request limit reached" in caplog.text
    assert result.get("diagnostic_code") == "SARVAM_RATE_LIMITED"


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"confidence": 0.2}, 0.2),
        ({"confidence": 85}, 0.85),
        ({"confidence": "not-a-score"}, None),
        ({"confidence": 1.2}, 0.012),
        ({"confidence": 101}, None),
        ({}, None),
    ],
)
def test_stt_confidence_is_normalized_and_rejects_invalid_values(
    payload: dict[str, Any],
    expected: float | None,
) -> None:
    assert _transcription_confidence(payload) == expected


def test_spoken_summary_cache_separates_voice_vibe_presets(monkeypatch: pytest.MonkeyPatch) -> None:
    stored_updates: list[dict[str, Any]] = []
    summary_vibes: list[str] = []

    class FakeCollection:
        async def update_one(self, _query: dict[str, Any], update: dict[str, Any]) -> None:
            stored_updates.append(update)

    class FakeSarvam:
        @staticmethod
        def translate_full_content(text: str, language: str) -> str:
            return text

        @staticmethod
        def summarize_email_105b(
            _sender: str,
            _subject: str,
            _body: str,
            _language: str,
            _priority: str,
            *,
            voice_vibe: str = "executive",
            **_kwargs: Any,
        ) -> dict[str, str | None]:
            summary_vibes.append(voice_vibe)
            return {"spoken_summary": f"{voice_vibe} summary.", "action_item": None, "deadline": None}

    monkeypatch.setattr(db, "get_emails_collection", lambda: FakeCollection())
    document = {
        "id": "vibe-cache-email",
        "session_id": "vibe-cache-session",
        "sender": "Recruiter",
        "subject": "Interview time",
        "body_clean": "Please confirm by 2 PM today.",
        "bucket": "URGENT",
        "summary_version": "v10_language_grounded",
    }

    warm = asyncio.run(generate_spoken_briefing(document, "en-IN", FakeSarvam(), voice_vibe="warm"))
    bidu = asyncio.run(generate_spoken_briefing(document, "en-IN", FakeSarvam(), voice_vibe="bidu"))
    repeated_warm = asyncio.run(generate_spoken_briefing(document, "en-IN", FakeSarvam(), voice_vibe="warm"))

    assert warm["spoken_summary"] == "warm summary."
    assert bidu["spoken_summary"] == "bidu summary."
    assert repeated_warm == warm
    assert summary_vibes == ["warm", "bidu"]
    assert document["spoken_summaries"]["v11_voice_vibe:en-IN:warm"] == "warm summary."
    assert document["spoken_summaries"]["v11_voice_vibe:en-IN:bidu"] == "bidu summary."
    assert document["summary_version"] == "v10_language_grounded"
    assert len(stored_updates) == 2