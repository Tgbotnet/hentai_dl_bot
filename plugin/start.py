"""
/start welcome flow and the shared UI pages.

Commands:
    /start — welcome card, persistent search keyboard, quick panel
    /help  — full command guide

Callback queries:
    ui:panel — quick-access panel
    ui:stats — live server status
    ui:guide — command guide
    ui:close — dismiss the card
"""

import contextlib
import logging
from datetime import UTC, datetime
from pathlib import Path

from pymongo import ReturnDocument

from wzgram import Client
from wzgram.types import CallbackQuery, Message

from plugin.vps import build_report
from utils import ui
from utils.auth import is_admin
from utils.autodelete import schedule_chat_wipe, track_message
from utils.db import get_db
from utils.fsub import check_force_sub, send_force_sub_message
from utils.keyboard import (
    get_guide_inline_keyboard,
    get_main_reply_keyboard,
    get_panel_inline_keyboard,
    get_stats_inline_keyboard,
)

log = logging.getLogger(__name__)

# Path to welcome images
WELCOME_DIR = Path(__file__).parent.parent / "assets" / "welcome"

WELCOME_TEXT = ui.card(
    "✨ HENTAI DL BOT",
    "Search, stream and download your favorite titles straight into Telegram.",
    ui.mono(
        ui.row("Search", "type any title", 8),
        ui.row("Source", "Hentai.tv · HentaiDB", 8),
        ui.row("Quality", "1080p · 4K", 8),
    ),
    "💬 **Type a hentai name to search** — or tap a search-mode button on the keyboard below.",
    footer="⚡ hentai.tv · hentaidb.xyz · hentaicity.com · oppai.stream · FFmpeg\n👨‍💻 Created by Mr. Aman",
)

PANEL_TEXT = ui.card(
    "🎛️ QUICK PANEL",
    "Pick a destination below. Your search keyboard stays at the bottom of the chat.",
    footer="⚡ Powered by hentai.tv, hentaidb.xyz, hentaicity.com & oppai.stream",
)

OWNER_SETUP_TEXT = ui.card(
    "👑 OWNER SETUP COMPLETE",
    "You are now the **super admin** of this bot.",
    "🛡 **Admins**",
    ui.mono(
        ui.row("/addadmin", "add an admin", 12),
        ui.row("/removeadmin", "remove an admin", 12),
        ui.row("/admins", "list every admin", 12),
        ui.row("/oppai_login", "link Oppai.stream", 12),
    ),
    "👥 **Access control**",
    ui.mono(
        ui.row("/pending", "review requests", 12),
        ui.row("/approve", "approve a user", 12),
        ui.row("/reject", "reject a user", 12),
        ui.row("/adduser", "add a user directly", 12),
        ui.row("/removeuser", "remove a user", 12),
        ui.row("/users", "list approved users", 12),
    ),
    "📢 **Channels**",
    ui.mono(
        ui.row("/setlog", "set the log channel", 12),
        ui.row("/setchannel", "set the archive channel", 12),
    ),
    footer="📖 Send /help any time for the full guide",
)

USER_GUIDE_ROWS = (
    ("/start", "welcome & panel"),
    ("/help", "this guide"),
    ("/request", "request access"),
    ("/archive", "browse one series"),
    ("/series", "list archived series"),
    ("/vps_stats", "server health"),
)

ADMIN_GUIDE_ROWS = (
    ("/approve", "approve a user"),
    ("/reject", "reject a user"),
    ("/revoke", "revoke access"),
    ("/adduser", "add a user directly"),
    ("/removeuser", "remove a user"),
    ("/users", "list approved users"),
    ("/pending", "review requests"),
    ("/addadmin", "add an admin"),
    ("/removeadmin", "remove an admin"),
    ("/admins", "list every admin"),
    ("/broadcast", "message all users"),
    ("/clearcache", "clear the download cache"),
    ("/delete", "delete files & records"),
    ("/setlog", "set the log channel"),
    ("/setchannel", "set the archive channel"),
    ("/oppai_login", "link Oppai.stream"),
    ("/oppai_logout", "unlink Oppai.stream"),
    ("/oppai_status", "check Oppai session"),
)


def guide_text(is_admin_user: bool) -> str:
    """Full command reference, admin section included only for admins."""
    blocks = [
        "🔍 **Searching**",
        "Send any title as a message to search. The keyboard below switches between "
        "**Hentai.tv** (default), **HentaiDB**, **HentaiCity** (1080p), "
        "**Oppai.stream** (4K) and **all sources**.",
        "👤 **Commands**",
        ui.mono(*(ui.row(cmd, desc, 12) for cmd, desc in USER_GUIDE_ROWS)),
    ]
    if is_admin_user:
        blocks.extend([
            "🛡 **Admin commands**",
            ui.mono(*(ui.row(cmd, desc, 12) for cmd, desc in ADMIN_GUIDE_ROWS)),
        ])
    return ui.card(
        "📖 COMMAND GUIDE",
        *blocks,
        footer="⚡ hentai.tv · hentaidb.xyz · hentaicity.com · oppai.stream · FFmpeg",
    )


def _get_sorted_welcome_images() -> list[str]:
    """Get all welcome images sorted numerically."""
    if not WELCOME_DIR.exists():
        return []
    images = list(WELCOME_DIR.glob("*.jpg")) + list(WELCOME_DIR.glob("*.png"))
    if not images:
        return []
    # Sort numerically by filename (1.jpg, 2.jpg, ..., 22.jpg)
    images.sort(key=lambda p: int(p.stem) if p.stem.isdigit() else p.stem)
    return [str(img) for img in images]


async def _get_next_welcome_image() -> str | None:
    """Get the next welcome image in sequence using a global counter in DB."""
    images = _get_sorted_welcome_images()
    if not images:
        return None

    db = get_db()
    # Atomically increment and get the counter
    result = await db.bot_state.find_one_and_update(
        {"_id": "welcome_image_counter"},
        {"$inc": {"count": 1}},
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
    index = (result["count"] - 1) % len(images)
    return images[index]


async def _send_panel(client: Client, chat_id: int) -> Message | None:
    """Send the quick-access panel under the welcome card."""
    try:
        panel = await client.send_message(
            chat_id,
            PANEL_TEXT,
            reply_markup=get_panel_inline_keyboard(),
        )
    except Exception:
        log.warning("Failed to send quick panel to chat %s", chat_id)
        return None
    await track_message(chat_id, panel.id)
    return panel


async def _send_welcome(client: Client, chat_id: int, text: str) -> Message | None:
    """Send welcome message with the next image in sequence and Custom Reply Keyboard."""
    img = await _get_next_welcome_image()
    msg = None
    reply_kb = get_main_reply_keyboard()
    if img:
        try:
            msg = await client.send_photo(
                chat_id=chat_id,
                photo=img,
                caption=text,
                reply_markup=reply_kb,
            )
        except Exception:
            log.warning("Failed to send welcome image")

    if not msg:
        msg = await client.send_message(chat_id=chat_id, text=text, reply_markup=reply_kb)

    if msg:
        await track_message(chat_id, msg.id)

    await _send_panel(client, chat_id)
    return msg


async def _render_page(client: Client, callback_query: CallbackQuery, text: str, keyboard):
    """Redraw a panel page, editing in place when the message is text."""
    message = callback_query.message
    chat_id = message.chat.id

    # Photo captions can't hold a long card, so replace the message instead.
    if not getattr(message, "text", None):
        with contextlib.suppress(Exception):
            await message.delete()
        sent = await client.send_message(chat_id, text, reply_markup=keyboard)
        await track_message(chat_id, sent.id)
        return

    try:
        await client.edit_message_text(
            chat_id=chat_id,
            message_id=message.id,
            text=text,
            reply_markup=keyboard,
        )
    except Exception:
        log.warning("Could not edit panel message, sending a fresh one")
        sent = await client.send_message(chat_id, text, reply_markup=keyboard)
        await track_message(chat_id, sent.id)


async def checksub_callback(client, callback_query):
    """Handle 'I've Joined' button — re-check membership."""
    user_id = callback_query.from_user.id
    passed, channel_id = await check_force_sub(client, user_id)
    if passed:
        await callback_query.answer("✅ Verified! You can now use the bot.", show_alert=True)
        with contextlib.suppress(Exception):
            await callback_query.message.delete()
    else:
        await callback_query.answer("❌ You haven't joined yet! Please join the channel first.", show_alert=True)


async def ui_callback(client: Client, callback_query: CallbackQuery):
    """Handle the quick panel and its pages."""
    data = callback_query.data or ""

    if data == "ui:close":
        await callback_query.answer("👋 Closed")
        with contextlib.suppress(Exception):
            await callback_query.message.delete()
        return

    if data == "ui:stats":
        await callback_query.answer("📊 Sampling server…")
        await _render_page(
            client,
            callback_query,
            await build_report(),
            get_stats_inline_keyboard(with_back=True),
        )
        return

    if data == "ui:guide":
        await callback_query.answer("📖 Command guide")
        admin = await is_admin(callback_query.from_user.id)
        await _render_page(
            client,
            callback_query,
            guide_text(admin),
            get_guide_inline_keyboard(),
        )
        return

    # ui:panel
    await callback_query.answer("🎛️ Panel")
    await _render_page(client, callback_query, PANEL_TEXT, get_panel_inline_keyboard())


async def help_command(client: Client, message: Message):
    """/help — full command guide with shortcuts."""
    admin = await is_admin(message.from_user.id)
    sent = await message.reply_text(guide_text(admin), reply_markup=get_guide_inline_keyboard())
    await track_message(message.chat.id, sent.id)
    return sent


async def start_command(client: Client, message: Message):
    user = message.from_user
    db = get_db()
    chat_id = message.chat.id

    # Schedule full chat wipe after 10 minutes
    await schedule_chat_wipe(chat_id)

    # Force-sub check FIRST
    passed, channel_id = await check_force_sub(client, user.id)
    if not passed and channel_id:
        await send_force_sub_message(client, message.chat.id, channel_id)
        return

    # Check if any admins exist
    admin_count = await db.admins.count_documents({})
    if admin_count == 0:
        # First user becomes owner
        await db.admins.insert_one({
            "user_id": user.id,
            "role": "owner",
            "added_at": datetime.now(UTC),
        })

        await db.approved_users.update_one(
            {"user_id": user.id},
            {"$set": {
                "user_id": user.id,
                "username": user.username or "",
                "approved_by": user.id,
                "approved_at": datetime.now(UTC),
            }},
            upsert=True,
        )

        log.info("Owner set up: user_id=%s username=%s", user.id, user.username)
        await _send_welcome(client, message.chat.id, OWNER_SETUP_TEXT)
        return

    # Regular /start
    await _send_welcome(client, message.chat.id, WELCOME_TEXT)
