"""
Centralized MongoDB connection singleton.

Usage:
    from utils.db import get_db, init_db

    # Call once at startup:
    await init_db(mongo_url)

    # Then anywhere:
    db = get_db()
    doc = await db.admins.find_one({"user_id": 123})
"""

import logging

from pymongo import AsyncMongoClient
from pymongo.asynchronous.database import AsyncDatabase

log = logging.getLogger(__name__)

_client: AsyncMongoClient | None = None
_db: AsyncDatabase | None = None


async def init_db(mongo_url: str, db_name: str = "MangaDb"):
    """Initialize the global MongoDB connection."""
    global _client, _db
    _client = AsyncMongoClient(mongo_url)
    _db = _client[db_name]
    # Verify connection
    await _client.admin.command("ping")
    log.info("MongoDB connected: %s", db_name)


def get_db() -> AsyncDatabase:
    """Return the MangaDb database instance. Must call init_db() first."""
    if _db is None:
        raise RuntimeError("Database not initialized. Call init_db() first.")
    return _db


def get_client() -> AsyncMongoClient:
    """Return the raw async Mongo client."""
    if _client is None:
        raise RuntimeError("Database not initialized. Call init_db() first.")
    return _client
