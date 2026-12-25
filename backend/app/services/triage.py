"""Pure triage decision helpers."""

from typing import Protocol

from ..models import TriageBucket


class _TriageSettings(Protocol):
    PRISM_MIN_CONFIDENCE: float
    PRISM_URGENT_THRESHOLD: float
    PRISM_NOISE_THRESHOLD: float


def assign_bucket(
    p_urgent: float,
    p_noise: float,
    confidence: float,
    settings: _TriageSettings,
) -> TriageBucket:
    """Map model probabilities to a triage bucket using confidence gating."""
    if confidence < settings.PRISM_MIN_CONFIDENCE:
        return TriageBucket.UNCERTAIN
    if p_urgent >= settings.PRISM_URGENT_THRESHOLD:
        return TriageBucket.URGENT
    if p_noise >= settings.PRISM_NOISE_THRESHOLD:
        return TriageBucket.NOISE
    return TriageBucket.FYI


def bucket_priority_rank(bucket: TriageBucket) -> int:
    """Return the stable playback ordering rank for a triage bucket."""
    return {
        TriageBucket.URGENT: 1,
        TriageBucket.UNCERTAIN: 2,
        TriageBucket.FYI: 3,
        TriageBucket.NOISE: 4,
    }[bucket]