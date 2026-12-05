"""
Server health report.

Commands:
    /vps_stats — uptime, CPU, memory, storage and live network speed

Callback queries:
    vps:refresh — re-sample and redraw the report in place
"""

from __future__ import annotations

import contextlib
import logging

from wzgram import Client
from wzgram.types import CallbackQuery, Message

from utils import system, ui
from utils.auth import approved_only
from utils.autodelete import track_message
from utils.keyboard import get_stats_inline_keyboard

log = logging.getLogger(__name__)

# Sampling window: long enough for a stable CPU/network reading, short enough
# that the report still feels instant.
SAMPLE_WINDOW = 1.0


def _ratio(used: int | None, total: int | None) -> float | None:
    if not used or not total:
        return None
    return used / total * 100.0


def render_report(snapshot: system.Snapshot) -> str:
    """Format one :class:`system.Snapshot` as the framed status card."""
    cpu_title = f"🧠 **CPU** · {snapshot.cpu_logical} cores"
    if snapshot.cpu_physical and snapshot.cpu_physical != snapshot.cpu_logical:
        cpu_title += f" ({snapshot.cpu_physical} physical)"
    load = snapshot.load_avg
    cpu_block = ui.mono(
        ui.row("Usage", f"{ui.meter(snapshot.cpu_percent)}  {ui.percent(snapshot.cpu_percent)}"),
        ui.row("Load", " / ".join(f"{value:.2f}" for value in load) if load else "n/a"),
    )

    mem_percent = _ratio(snapshot.mem_used, snapshot.mem_total)
    memory_block = ui.mono(
        ui.row("Usage", f"{ui.meter(mem_percent)}  {ui.percent(mem_percent)}"),
        ui.row("Used", f"{ui.human_bytes(snapshot.mem_used)} / {ui.human_bytes(snapshot.mem_total)}"),
        ui.row("Free", ui.human_bytes(snapshot.mem_free)),
    )

    disk_percent = _ratio(snapshot.disk_used, snapshot.disk_total)
    disk_block = ui.mono(
        ui.row("Usage", f"{ui.meter(disk_percent)}  {ui.percent(disk_percent)}"),
        ui.row("Used", f"{ui.human_bytes(snapshot.disk_used)} / {ui.human_bytes(snapshot.disk_total)}"),
        ui.row("Free", ui.human_bytes(snapshot.disk_free)),
    )

    interfaces = ", ".join(snapshot.net_interfaces[:3]) or "n/a"
    network_block = ui.mono(
        ui.row("Up", f"{ui.human_rate(snapshot.net_up_bps):<11}  {ui.human_bytes(snapshot.net_sent_total)} sent"),
        ui.row("Down", f"{ui.human_rate(snapshot.net_down_bps):<11}  {ui.human_bytes(snapshot.net_recv_total)} recv"),
    )

    uptime_block = ui.mono(
        ui.row("Host", ui.human_duration(snapshot.host_uptime)),
        ui.row("Bot", ui.human_duration(snapshot.bot_uptime)),
    )

    footer = f"🔄 Sampled {snapshot.sampled_at:%H:%M:%S} UTC · {snapshot.window:.1f}s window"

    return ui.card(
        "🖥️ VPS STATUS",
        ui.heading("⏱️ Uptime"),
        uptime_block,
        cpu_title,
        cpu_block,
        "💾 **Memory**",
        memory_block,
        "💽 **Storage** · `/`",
        disk_block,
        f"🌐 **Network** · {interfaces}",
        network_block,
        footer=footer,
    )


async def build_report() -> str:
    try:
        snapshot = await system.collect(SAMPLE_WINDOW)
    except Exception:
        log.exception("Failed to collect system metrics")
        return ui.card(
            "🖥️ VPS STATUS",
            "⚠️ Server metrics are unavailable on this host.",
            footer="🔄 Try again in a moment",
        )
    return render_report(snapshot)


@approved_only
async def vps_stats_command(client: Client, message: Message):
    """Show live resource usage for the host running the bot."""
    text = await build_report()
    sent = await message.reply_text(text, reply_markup=get_stats_inline_keyboard())
    await track_message(message.chat.id, sent.id)


@approved_only
async def vps_refresh_callback(client: Client, callback_query: CallbackQuery):
    """Re-sample the host and redraw the report in place."""
    await callback_query.answer("🔄 Refreshing…")
    text = await build_report()
    chat_id = callback_query.message.chat.id

    # A photo caption can't be replaced with text, and long cards don't fit in
    # a media caption anyway — redraw with a fresh message instead.
    if getattr(callback_query.message, "photo", None):
        with contextlib.suppress(Exception):
            await callback_query.message.delete()
        sent = await client.send_message(chat_id, text, reply_markup=get_stats_inline_keyboard())
        await track_message(chat_id, sent.id)
        return

    try:
        await client.edit_message_text(
            chat_id=callback_query.message.chat.id,
            message_id=callback_query.message.id,
            text=text,
            reply_markup=get_stats_inline_keyboard(),
        )
    except Exception:
        log.warning("Could not edit status message, sending a fresh one")
        sent = await client.send_message(
            callback_query.message.chat.id,
            text,
            reply_markup=get_stats_inline_keyboard(),
        )
        await track_message(chat_id, sent.id)
