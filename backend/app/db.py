"""MongoDB client and collection helpers for the backend."""

from motor.motor_asyncio import (
    AsyncIOMotorClient,
    AsyncIOMotorCollection,
    AsyncIOMotorDatabase,
)

from .config import settings


# Keep local imports usable before a Mongo URI has been added to backend/.env.
_mongo_uri = settings.MONGO_URI or "mongodb://localhost:27017"
client = AsyncIOMotorClient(_mongo_uri)


def get_db() -> AsyncIOMotorDatabase:
    """Return the configured application database."""
    return client[settings.MONGO_DB_NAME]


def get_emails_collection() -> AsyncIOMotorCollection:
    """Return the collection containing email records."""
    return get_db()["emails"]


def get_sessions_collection() -> AsyncIOMotorCollection:
    """Return the collection containing playback sessions."""
    return get_db()["playback_sessions"]


def get_raw_email_bodies_collection() -> AsyncIOMotorCollection:
    """Return the short-lived collection containing bodies during ingestion."""
    return get_db()["raw_email_bodies"]


def get_reply_drafts_collection() -> AsyncIOMotorCollection:
    """Return the session-scoped collection containing saved reply drafts."""
    return get_db()["reply_drafts"]


def get_auth_tokens_collection() -> AsyncIOMotorCollection:
    """Return short-lived opaque bearer-token records."""
    return get_db()["auth_tokens"]


def get_user_inboxes_collection() -> AsyncIOMotorCollection:
    """Return the ownership map for private inbound aliases."""
    return get_db()["user_inboxes"]


def get_rate_limits_collection() -> AsyncIOMotorCollection:
    """Return shared fixed-window rate-limit counters."""
    return get_db()["rate_limits"]


async def init_indexes() -> None:
    """Migrate legacy email ownership and create per-session indexes."""
    emails = get_emails_collection()
    await get_raw_email_bodies_collection().create_index(
        "raw_html_expires_at",
        expireAfterSeconds=0,
        name="raw_html_expires_at_ttl",
    )
    # Older installs used a globally unique id; it prevents separate sessions
    # from storing the same stable demo or provider message identifier.
    try:
        await emails.drop_index("id_1")
    except Exception as exc:
        if getattr(exc, "code", None) != 27:
            raise

    await emails.update_many(
        {"session_id": {"$exists": False}},
        {"$set": {"session_id": "default"}},
    )
    await emails.create_index(
        [("session_id", 1), ("id", 1)],
        unique=True,
        name="session_id_id_unique",
    )
    await emails.create_index(
        [("session_id", 1), ("message_id", 1)],
        unique=True,
        partialFilterExpression={"message_id": {"$type": "string"}},
        name="session_id_message_id_unique",
    )
    await emails.create_index([("session_id", 1), ("bucket", 1), ("queue_rank", 1)])
    await get_sessions_collection().create_index("session_id", unique=True)
    await get_reply_drafts_collection().create_index(
        [("session_id", 1), ("email_id", 1)],
        unique=True,
        name="session_id_email_id_reply_draft_unique",
    )
    await get_emails_collection().create_index(
        [("user_id", 1), ("session_id", 1), ("bucket", 1), ("queue_rank", 1)],
        name="user_session_priority_queue",
    )
    await get_sessions_collection().create_index(
        [("user_id", 1), ("session_id", 1)],
        unique=True,
        name="user_session_owner_unique",
    )
    await get_auth_tokens_collection().create_index(
        "token_hash", unique=True, name="auth_token_hash_unique"
    )
    await get_auth_tokens_collection().create_index(
        "expires_at", expireAfterSeconds=0, name="auth_token_expiry_ttl"
    )
    await get_user_inboxes_collection().create_index(
        "session_id", unique=True, name="inbound_alias_session_unique"
    )
    await get_rate_limits_collection().create_index(
        [("user_id", 1), ("endpoint", 1), ("window_start", 1)],
        unique=True,
        name="user_rate_limit_window_unique",
    )
    await get_rate_limits_collection().create_index(
        "expires_at", expireAfterSeconds=0, name="rate_limit_expiry_ttl"
    )