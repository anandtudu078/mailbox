"""Application settings loaded from the backend environment file."""

import os
from pathlib import Path

from dotenv import load_dotenv
from pydantic import BaseModel


ENV_FILE = Path(__file__).resolve().parents[1] / ".env"
load_dotenv(ENV_FILE)


class Settings(BaseModel):
    """Typed configuration for backend integrations and triage thresholds."""

    sarvam_api_key: str = ""
    mongo_uri: str = ""
    mongo_db_name: str = "mailbox"
    prism_urgent_threshold: float = 0.65
    prism_noise_threshold: float = 0.70
    prism_min_confidence: float = 0.55


def load_settings() -> Settings:
    """Build settings from environment variables, falling back to defaults."""
    return Settings(
        sarvam_api_key=os.getenv("SARVAM_API_KEY", ""),
        mongo_uri=os.getenv("MONGO_URI", ""),
        mongo_db_name=os.getenv("MONGO_DB_NAME", "mailbox"),
        prism_urgent_threshold=os.getenv("PRISM_URGENT_THRESHOLD", "0.65"),
        prism_noise_threshold=os.getenv("PRISM_NOISE_THRESHOLD", "0.70"),
        prism_min_confidence=os.getenv("PRISM_MIN_CONFIDENCE", "0.55"),
    )


settings = load_settings()