"""Custom Reply Keyboard and user search source preferences."""

import logging
from wzgram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)
from utils.db import get_db

log = logging.getLogger(__name__)

# Default search source: 'htv' | 'hdb' | 'hcity' | 'oppai' | 'both'
DEFAULT_SOURCE = "htv"

BUTTON_HENTAI_TV = "🌐 Hentai.tv (Default)"
BUTTON_HENTAI_DB = "🗄️ HentaiDB"
BUTTON_HENTAICITY = "🏙️ HentaiCity"
BUTTON_OPPAI_STREAM = "✨ Oppai.stream (4K)"
BUTTON_BOTH_SOURCES = "🔍 Search All Sources"
BUTTON_SERIES_ARCHIVE = "📂 Series Archive"


def get_main_reply_keyboard() -> ReplyKeyboardMarkup:
    """Return persistent Custom Reply Keyboard for search mode selection."""
    return ReplyKeyboardMarkup(
        [
            [
                KeyboardButton(BUTTON_HENTAI_TV),
                KeyboardButton(BUTTON_HENTAI_DB),
            ],
            [
                KeyboardButton(BUTTON_HENTAICITY),
                KeyboardButton(BUTTON_OPPAI_STREAM),
            ],
            [
                KeyboardButton(BUTTON_BOTH_SOURCES),
                KeyboardButton(BUTTON_SERIES_ARCHIVE),
            ],
        ],
        resize_keyboard=True,
        is_persistent=True,
    )


def get_panel_inline_keyboard() -> InlineKeyboardMarkup:
    """Quick-access panel shown under the welcome card."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("📊 Server Stats", callback_data="ui:stats"),
                InlineKeyboardButton("📖 Command Guide", callback_data="ui:guide"),
            ],
            [InlineKeyboardButton("✖️ Close", callback_data="ui:close")],
        ]
    )


def get_stats_inline_keyboard(with_back: bool = False) -> InlineKeyboardMarkup:
    """Refresh control for the server status card."""
    rows = [[InlineKeyboardButton("🔄 Refresh", callback_data="vps:refresh")]]
    if with_back:
        rows.append([InlineKeyboardButton("« Panel", callback_data="ui:panel")])
    return InlineKeyboardMarkup(rows)


def get_guide_inline_keyboard() -> InlineKeyboardMarkup:
    """Shortcuts under the command guide."""
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("📊 Server Stats", callback_data="ui:stats")],
            [InlineKeyboardButton("« Panel", callback_data="ui:panel")],
        ]
    )


async def get_user_search_source(user_id: int) -> str:
    """Get the active search source preference for a user ('both', 'htv', 'hdb', 'hcity', 'oppai')."""
    try:
        db = get_db()
        doc = await db.user_preferences.find_one({"user_id": user_id})
        if doc and doc.get("search_source"):
            src = doc["search_source"]
            if src in ("htv", "hdb", "hcity", "oppai", "both"):
                return src
    except Exception as e:
        log.warning("Failed to get search source for user %s: %s", user_id, e)
    return DEFAULT_SOURCE


async def set_user_search_source(user_id: int, source: str) -> None:
    """Set the active search source preference for a user ('both', 'htv', 'hdb', 'hcity', 'oppai')."""
    try:
        db = get_db()
        await db.user_preferences.update_one(
            {"user_id": user_id},
            {"$set": {"user_id": user_id, "search_source": source}},
            upsert=True,
        )
    except Exception as e:
        log.warning("Failed to save search source for user %s: %s", user_id, e)
