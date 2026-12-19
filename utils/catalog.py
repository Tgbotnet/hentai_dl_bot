"""
Series Catalog system.

Maintains a browsable catalog in the main channel. Each series gets one
message with a poster, tag info, episode count, and an inline "Get Episodes"
button. When a new episode is downloaded, the catalog entry is created or
updated.

MongoDB collection: MangaDb.catalog
"""

import contextlib
import hashlib
import logging
import os
import re
from datetime import datetime, UTC

from wzgram import Client
from wzgram.types import InlineKeyboardButton, InlineKeyboardMarkup

from utils.db import get_db
from utils.logger import get_main_channel
from utils.poster import download_poster

log = logging.getLogger(__name__)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _extract_series_slug(episode_slug: str) -> str:
    """
    Strip trailing episode number from a slug.
    "ane-yome-quartet-2" -> "ane-yome-quartet"
    "some-title"         -> "some-title"
    """
    if "~" in episode_slug:
        return episode_slug.rsplit("~", 1)[0]
    parts = episode_slug.rsplit("-", 1)
    if len(parts) == 2 and parts[1].isdigit():
        return parts[0]
    return episode_slug


def _slug_to_display_name(slug: str) -> str:
    return slug.replace("-", " ").title()


def _build_caption(series_name: str, tags: list[str], episode_count: int) -> str:
    tags_str = ", ".join(tags[:6]) if tags else "—"
    return (
        f"📺 **{series_name}**\n"
        f"🏷 {tags_str}\n"
        f"📂 Episodes: {episode_count}"
    )


def catalog_key(series_slug: str) -> str:
    """
    Compact, stable key for a series, safe as Telegram callback data.

    Telegram caps callback_data at 64 bytes, so a full slug does not fit for
    long titles. Hashing keeps the button valid for every title and stays
    stable across restarts because it only depends on the series slug.
    """
    return hashlib.md5(series_slug.encode("utf-8")).hexdigest()[:12]


def catalog_keyboard(series_slug: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📁 Get Episodes", callback_data=f"cat_{catalog_key(series_slug)}")]
    ])


async def _resolve_poster_url(slug: str, provided_url: str) -> str:
    """
    Return the best available poster URL.
    Falls back to API fetch if nothing was provided.
    """
    if provided_url:
        return provided_url

    try:
        from api.hanime_api import HanimeAPI
        api = HanimeAPI()
        info = api.details(slug)
        # cover_url = tall portrait art (268x394) = series poster for channel
        # poster_url = wide screenshot (1280x720) = episode thumbnail only
        url = (
            info.get("cover_url")
            or info.get("poster_url")
            or info.get("cover")
            or ""
        )
        if url:
            log.info("Resolved poster URL from API for %s: %s", slug, url[:80])
        return url
    except Exception as e:
        log.warning("Could not resolve poster URL for %s: %s", slug, e)
        return ""


# ── Main entry point ──────────────────────────────────────────────────────────

async def update_catalog(
    client: Client,
    slug: str,
    file_id: str,
    file_size: int,
    series_name: str,
    poster_url: str,
    tags: list[str],
) -> dict | None:
    """
    Update the series catalog after a successful episode download.

    - Extracts the series slug from the episode slug.
    - Upserts the episode into the catalog collection.
    - Creates or updates the catalog message in the main channel.

    Returns the catalog document, or None on failure.
    """
    db = get_db()
    series_slug = _extract_series_slug(slug)
    display_name = series_name or _slug_to_display_name(series_slug)

    # Resolve poster URL if not provided
    poster_url = await _resolve_poster_url(slug, poster_url)
    log.info("update_catalog: series=%s poster=%s", series_slug, poster_url[:80] if poster_url else "NONE")

    # Upsert episode into catalog doc
    episode_data = {
        "file_id":   file_id,
        "name":      _slug_to_display_name(slug),
        "file_size": file_size,
    }

    update_fields: dict = {
        f"episodes.{slug}": episode_data,
        "catalog_id":       catalog_key(series_slug),
        "series_name":      display_name,
        "tags":             tags,
        "updated_at":       datetime.now(UTC),
    }
    # Only overwrite stored poster_url if we have a non-empty one
    if poster_url:
        update_fields["poster_url"] = poster_url

    await db.catalog.update_one(
        {"series": series_slug},
        {
            "$set": update_fields,
            "$setOnInsert": {"series": series_slug},
        },
        upsert=True,
    )

    catalog_doc = await db.catalog.find_one({"series": series_slug})
    if not catalog_doc:
        log.error("Catalog doc missing after upsert for series=%s", series_slug)
        return None

    # Use stored poster_url if current call didn't provide one
    if not poster_url:
        poster_url = catalog_doc.get("poster_url", "")

    episode_count    = len(catalog_doc.get("episodes", {}))
    caption          = _build_caption(display_name, tags, episode_count)
    keyboard         = catalog_keyboard(series_slug)

    main_channel = await get_main_channel()
    if not main_channel:
        log.warning("No main channel set — skipping catalog update for %s", series_slug)
        return catalog_doc

    channel_message_id = catalog_doc.get("channel_message_id")

    # ── Try to update existing message ───────────────────────────────────────
    if channel_message_id:
        try:
            await client.edit_message_caption(
                chat_id=main_channel,
                message_id=channel_message_id,
                caption=caption,
                reply_markup=keyboard,
            )
            log.info("Updated catalog message %d for series=%s (ep=%d)",
                     channel_message_id, series_slug, episode_count)
            return catalog_doc
        except Exception as e:
            log.warning(
                "Could not edit catalog message %d for %s (%s) — will create new one",
                channel_message_id, series_slug, e,
            )
            # Clear stale message ID so we create a fresh one
            channel_message_id = None
            await db.catalog.update_one(
                {"series": series_slug},
                {"$unset": {"channel_message_id": "", "channel_id": ""}},
            )

    # ── Create new catalog message ────────────────────────────────────────────
    poster_path = None
    try:
        if poster_url:
            poster_path = await download_poster(poster_url, for_thumbnail=False)

        msg = None

        if poster_path:
            try:
                msg = await client.send_photo(
                    chat_id=main_channel,
                    photo=poster_path,
                    caption=caption,
                    reply_markup=keyboard,
                )
                log.info("Created catalog poster message for %s", series_slug)
            except Exception as e:
                log.warning("send_photo failed for %s: %s — trying text fallback", series_slug, e)

        if not msg:
            # Text-only fallback (no poster or photo send failed)
            msg = await client.send_message(
                chat_id=main_channel,
                text=caption,
                reply_markup=keyboard,
            )
            log.info("Created catalog text message for %s (no poster)", series_slug)

        # Persist the new message ID
        await db.catalog.update_one(
            {"series": series_slug},
            {"$set": {
                "channel_message_id": msg.id,
                "channel_id":         main_channel,
            }},
        )
        log.info("Saved catalog message_id=%d for series=%s", msg.id, series_slug)

    except Exception:
        log.exception("Failed to create catalog message for series=%s", series_slug)
    finally:
        if poster_path and os.path.exists(poster_path):
            with contextlib.suppress(OSError):
                os.unlink(poster_path)

    return catalog_doc


# ── Episode retrieval ─────────────────────────────────────────────────────────

async def resolve_catalog_entry(key: str) -> dict | None:
    """
    Find the series document behind a catalog button key.

    Accepts the compact key, a full series slug (posted by older builds) or a
    series slug that those builds clipped to fit the old 64-character budget.
    Returns the catalog document or None.
    """
    if not key:
        return None

    db = get_db()

    doc = await db.catalog.find_one({"catalog_id": key})
    if doc:
        return doc

    doc = await db.catalog.find_one({"series": key})
    if doc:
        return doc

    # Cards posted before compact keys carry a clipped slug, i.e. a prefix of
    # the series slug. Recovering it lets those messages keep working.
    if len(key) < 8:
        return None

    matches = []
    async for candidate in db.catalog.find({"series": {"$regex": f"^{re.escape(key)}"}}):
        matches.append(candidate)
        if len(matches) >= 10:
            break

    if not matches:
        return None

    best = max(matches, key=lambda d: len(d.get("episodes", {})))
    log.warning(
        "Legacy catalog key %r matched %d series — using %s",
        key, len(matches), best.get("series"),
    )
    return best
