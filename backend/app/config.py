"""Application settings loaded from the backend environment file."""

import logging
import os
from pathlib import Path

from dotenv import load_dotenv
from pydantic import BaseModel


ENV_FILE = Path(__file__).resolve().parents[1] / ".env"
logger = logging.getLogger(__name__)
load_dotenv(dotenv_path=ENV_FILE)


def normalize_api_key(value: str | None) -> str:
    """Trim whitespace and optional matching quotes around an API key."""
    api_key = (value or "").strip()
    if len(api_key) >= 2 and api_key[0] == api_key[-1] and api_key[0] in {"'", '"'}:
        api_key = api_key[1:-1].strip()
    return api_key


class Settings(BaseModel):
    """Typed configuration for backend integrations and triage thresholds."""

    app_env: str = "production"
    sarvam_api_key: str = ""
    resend_api_key: str = ""
    mongo_uri: str = ""
    mongo_db_name: str = "mailbox"
    prism_urgent_threshold: float = 0.65
    prism_noise_threshold: float = 0.70
    prism_min_confidence: float = 0.55
    inbound_email_domain: str = "yiacaliesi.resend.app"
    resend_webhook_secret: str = ""
    allow_unsigned_webhooks: bool = False

    @property
    def SARVAM_API_KEY(self) -> str:
        """Expose the environment-style name used by service integrations."""
        return self.sarvam_api_key

    @property
    def RESEND_API_KEY(self) -> str:
        """Return the optional Resend API key used to retrieve inbound content."""
        return self.resend_api_key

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

    @property
    def INBOUND_EMAIL_DOMAIN(self) -> str:
        """Return the domain used for per-session inbound forwarding addresses."""
        return self.inbound_email_domain

    @property
    def RESEND_WEBHOOK_SECRET(self) -> str:
        """Return the optional Svix signing secret for Resend webhooks."""
        return self.resend_webhook_secret

    @property
    def ALLOW_UNSIGNED_WEBHOOKS(self) -> bool:
        """Return whether unsigned inbound webhooks are allowed for local development."""
        return self.allow_unsigned_webhooks

    @property
    def DIAGNOSTICS_ENABLED(self) -> bool:
        """Expose provider diagnostic codes only in development and staging."""
        return self.app_env.strip().lower() in {"dev", "development", "staging"}


def load_settings() -> Settings:
    """Build settings from environment variables, falling back to defaults."""
    api_key = normalize_api_key(os.getenv("SARVAM_API_KEY"))
    if api_key:
        logger.info("SARVAM_API_KEY loaded: present and non-empty (value hidden)")
    else:
        logger.warning(
            "SARVAM_API_KEY is missing or blank after trimming; check backend/.env (value hidden)"
        )

    return Settings(
        app_env=os.getenv("APP_ENV", "production"),
        sarvam_api_key=api_key,
        resend_api_key=normalize_api_key(os.getenv("RESEND_API_KEY")),
        mongo_uri=os.getenv("MONGO_URI", ""),
        mongo_db_name=os.getenv("MONGO_DB_NAME", "mailbox"),
        prism_urgent_threshold=os.getenv("PRISM_URGENT_THRESHOLD", "0.65"),
        prism_noise_threshold=os.getenv("PRISM_NOISE_THRESHOLD", "0.70"),
        prism_min_confidence=os.getenv("PRISM_MIN_CONFIDENCE", "0.55"),
        inbound_email_domain=os.getenv("INBOUND_EMAIL_DOMAIN", "yiacaliesi.resend.app").strip().lower(),
        resend_webhook_secret=normalize_api_key(os.getenv("RESEND_WEBHOOK_SECRET")),
        allow_unsigned_webhooks=os.getenv("ALLOW_UNSIGNED_WEBHOOKS", "").strip().lower()
        in {"1", "true", "yes", "on"},
    )


settings = load_settings()