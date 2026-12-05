"""
Consistent look and feel for every bot message.

Everything here renders with Telegram's classic Markdown parse mode (the
default in wzgram), so callers never pass ``parse_mode``:

    **heading**   -> bold heading
    `value`       -> inline code
    ``` ... ```   -> monospaced block, so columns line up

Usage:

    from utils import ui

    text = ui.card(
        "🎬 EPISODE PICKER",
        ui.row_block(...),
        footer="🕒 Updated just now",
    )
"""

from __future__ import annotations

# Width of the horizontal rule that frames every card.
RULE = "━" * 24

_BYTE_UNITS = ("B", "KB", "MB", "GB", "TB", "PB")


def heading(title: str, subtitle: str | None = None) -> str:
    """Bold heading, optionally with a lighter line underneath."""
    text = f"**{title}**"
    if subtitle:
        text += f"\n{subtitle}"
    return text


def card(title: str, *blocks: str | None, footer: str | None = None) -> str:
    """Assemble a framed card: title, rule, blocks, optional footer."""
    text = f"**{title}**\n{RULE}"
    body = "\n\n".join(block for block in blocks if block)
    if body:
        text += f"\n\n{body}"
    if footer:
        text += f"\n{RULE}\n{footer}"
    return text


def mono(*lines: str | None) -> str:
    """Wrap lines in a monospaced block so padded columns line up."""
    body = "\n".join(line.rstrip() for line in lines if line is not None)
    return f"```\n{body}\n```"


def row(label: str, value: str, width: int = 7) -> str:
    """One padded ``label   value`` line for use inside :func:`mono`."""
    return f"{label:<{width}}{value}"


def meter(percent: float | None, width: int = 10) -> str:
    """Usage bar, e.g. ``████░░░░░░``; an empty bar when unknown."""
    if percent is None:
        return "░" * width
    ratio = min(max(percent, 0.0), 100.0) / 100.0
    filled = int(round(ratio * width))
    return "█" * filled + "░" * (width - filled)


def percent(value: float | None, digits: int = 0) -> str:
    """``38%`` (or ``n/a`` when the value is unknown)."""
    if value is None:
        return "n/a"
    return f"{value:.{digits}f}%"


def human_bytes(num: float | None, precision: int = 1) -> str:
    """``6.1 GB`` — binary units, one decimal by default."""
    if num is None:
        return "n/a"
    value = float(num)
    for unit in _BYTE_UNITS:
        if abs(value) < 1024 or unit == _BYTE_UNITS[-1]:
            digits = 0 if unit == "B" else precision
            return f"{value:.{digits}f} {unit}"
        value /= 1024
    return f"{value:.{precision}f} PB"


def human_rate(bytes_per_second: float | None) -> str:
    """``1.2 MB/s``."""
    if bytes_per_second is None:
        return "n/a"
    return f"{human_bytes(bytes_per_second)}/s"


def human_duration(seconds: float | None) -> str:
    """``12d 04h 31m`` — two units, enough detail to eyeball uptime."""
    if seconds is None:
        return "n/a"
    remaining = max(int(seconds), 0)
    days, remaining = divmod(remaining, 86400)
    hours, remaining = divmod(remaining, 3600)
    minutes, secs = divmod(remaining, 60)
    if days:
        return f"{days}d {hours:02d}h {minutes:02d}m"
    if hours:
        return f"{hours}h {minutes:02d}m"
    if minutes:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"
