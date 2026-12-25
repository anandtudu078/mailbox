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


async def init_indexes() -> None:
    """Create the unique identifiers and queue ordering index."""
    await get_emails_collection().create_index("id", unique=True)
    await get_emails_collection().create_index("queue_rank")
    await get_sessions_collection().create_index("session_id", unique=True)