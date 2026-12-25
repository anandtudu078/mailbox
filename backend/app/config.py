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

    @property
    def SARVAM_API_KEY(self) -> str:
        """Expose the environment-style name used by service integrations."""
        return self.sarvam_api_key

    @property
    def MONGO_URI(self) -> str:
        """Return the configured MongoDB connection URI."""
        return self.mongo_uri

    @property
    def MONGO_DB_NAME(self) -> str:
        """Return the configured MongoDB database name."""
        return self.mongo_db_name

    @property
    def PRISM_URGENT_THRESHOLD(self) -> float:
        """Return the probability threshold for urgent messages."""
        return self.prism_urgent_threshold

    @property
    def PRISM_NOISE_THRESHOLD(self) -> float:
        """Return the probability threshold for promotional noise."""
        return self.prism_noise_threshold

    @property
    def PRISM_MIN_CONFIDENCE(self) -> float:
        """Return the minimum confidence required for automatic triage."""
        return self.prism_min_confidence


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