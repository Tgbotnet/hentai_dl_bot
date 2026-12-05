"""
Server metrics for ``/vps_stats``.

Standard library only, Linux ``/proc`` first with graceful fallbacks, so the
report works in the Docker image (python:3.13-slim) and on a bare VPS without
pulling in an extra dependency.

CPU load and network throughput are both derived from two samples taken
``window`` seconds apart, which is why collection is asynchronous.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

# Fallback reference point when /proc is unavailable (non-Linux hosts).
_STARTED_AT = time.monotonic()

# Bridges and tunnels inflate the numbers and aren't the VPS uplink.
_VIRTUAL_INTERFACES = ("lo", "docker", "veth", "br-", "virbr", "dummy", "tunl0", "sit0")

DEFAULT_WINDOW = 1.0


@dataclass(frozen=True)
class Snapshot:
    """Everything the status report needs, with ``None`` for unreadable values."""

    host_uptime: float | None
    bot_uptime: float | None
    cpu_percent: float | None
    cpu_logical: int
    cpu_physical: int | None
    load_avg: tuple[float, float, float] | None
    mem_total: int | None
    mem_used: int | None
    mem_free: int | None
    disk_total: int | None
    disk_used: int | None
    disk_free: int | None
    net_up_bps: float | None
    net_down_bps: float | None
    net_sent_total: int | None
    net_recv_total: int | None
    net_interfaces: tuple[str, ...]
    sampled_at: datetime
    window: float


@dataclass(frozen=True)
class _CpuSample:
    total: float
    idle: float


@dataclass(frozen=True)
class _NetSample:
    sent: int
    received: int
    interfaces: tuple[str, ...]


def _read_text(path: str) -> str | None:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _clock_ticks() -> float:
    with contextlib.suppress(AttributeError, OSError, ValueError):
        return float(os.sysconf("SC_CLK_TCK"))
    return 100.0


def _cpu_sample() -> _CpuSample | None:
    raw = _read_text("/proc/stat")
    if not raw:
        return None
    for line in raw.splitlines():
        if line.startswith("cpu "):
            try:
                values = [float(value) for value in line.split()[1:]]
            except ValueError:
                return None
            if len(values) < 4:
                return None
            # idle + iowait, so the meter tracks real idleness.
            idle = values[3] + (values[4] if len(values) > 4 else 0.0)
            return _CpuSample(total=sum(values), idle=idle)
    return None


def _physical_cores(raw: str | None) -> int | None:
    """Count distinct (physical id, core id) pairs from /proc/cpuinfo."""
    if not raw:
        return None
    cores: set[tuple[str, str]] = set()
    physical_id: str | None = None
    for line in raw.splitlines():
        key, _, value = line.partition(":")
        key = key.strip()
        if key == "physical id":
            physical_id = value.strip()
        elif key == "core id" and physical_id is not None:
            cores.add((physical_id, value.strip()))
    return len(cores) or None


def _memory() -> tuple[int | None, int | None, int | None]:
    """Return (total, used, free) with *free* meaning reclaimable memory."""
    raw = _read_text("/proc/meminfo")
    if not raw:
        return None, None, None
    values: dict[str, int] = {}
    for line in raw.splitlines():
        key, _, rest = line.partition(":")
        fields = rest.split()
        if fields and fields[0].isdigit():
            values[key] = int(fields[0]) * 1024
    total = values.get("MemTotal")
    if total is None:
        return None, None, None
    free = values.get("MemAvailable")
    if free is None:
        free = values.get("MemFree")
    used = total - free if free is not None else None
    return total, used, free


def _disk() -> tuple[int | None, int | None, int | None]:
    try:
        usage = shutil.disk_usage("/")
    except OSError:
        return None, None, None
    return usage.total, usage.used, usage.free


def _host_uptime() -> float | None:
    raw = _read_text("/proc/uptime")
    if not raw:
        return None
    with contextlib.suppress(ValueError, IndexError):
        return float(raw.split()[0])
    return None


def _boot_time() -> float | None:
    raw = _read_text("/proc/stat")
    if not raw:
        return None
    for line in raw.splitlines():
        if line.startswith("btime "):
            with contextlib.suppress(ValueError, IndexError):
                return float(line.split()[1])
    return None


def _bot_uptime() -> float:
    """Lifetime of this process, so restarts are visible in the report."""
    raw = _read_text("/proc/self/stat")
    boot = _boot_time()
    if raw and boot is not None:
        with contextlib.suppress(ValueError, IndexError):
            # Fields after the (possibly space-containing) command name:
            # index 19 is starttime, in clock ticks since boot.
            fields = raw[raw.rindex(")") + 2:].split()
            started = boot + float(fields[19]) / _clock_ticks()
            return max(time.time() - started, 0.0)
    return max(time.monotonic() - _STARTED_AT, 0.0)


def _net_sample() -> _NetSample | None:
    raw = _read_text("/proc/net/dev")
    if not raw:
        return None
    sent = received = 0
    interfaces: list[str] = []
    for line in raw.splitlines()[2:]:
        name, _, data = line.partition(":")
        name = name.strip()
        fields = data.split()
        if not name or name.startswith(_VIRTUAL_INTERFACES) or len(fields) < 9:
            continue
        try:
            received += int(fields[0])
            sent += int(fields[8])
        except ValueError:
            continue
        interfaces.append(name)
    return _NetSample(sent=sent, received=received, interfaces=tuple(interfaces))


def _cpu_load(first: _CpuSample | None, second: _CpuSample | None) -> float | None:
    if not first or not second:
        return None
    total = second.total - first.total
    idle = second.idle - first.idle
    if total <= 0 or idle < 0:
        return None
    return min(max((1.0 - idle / total) * 100.0, 0.0), 100.0)


def _rates(first: _NetSample | None, second: _NetSample | None, elapsed: float) -> tuple[float | None, float | None]:
    if not first or not second or elapsed <= 0:
        return None, None
    up = max(second.sent - first.sent, 0) / elapsed
    down = max(second.received - first.received, 0) / elapsed
    return up, down


def _load_avg() -> tuple[float, float, float] | None:
    with contextlib.suppress(AttributeError, OSError):
        return os.getloadavg()
    return None


def _cpu_count() -> tuple[int, int | None]:
    logical = os.cpu_count() or 1
    with contextlib.suppress(AttributeError, OSError):
        logical = len(os.sched_getaffinity(0)) or logical
    return logical, _physical_cores(_read_text("/proc/cpuinfo"))


async def collect(window: float = DEFAULT_WINDOW) -> Snapshot:
    """Sample the host twice ``window`` seconds apart and return the deltas."""
    cpu_before = _cpu_sample()
    net_before = _net_sample()
    started = time.monotonic()

    await asyncio.sleep(window)

    elapsed = time.monotonic() - started
    cpu_after = _cpu_sample()
    net_after = _net_sample()

    logical, physical = _cpu_count()
    mem_total, mem_used, mem_free = _memory()
    disk_total, disk_used, disk_free = _disk()
    up_bps, down_bps = _rates(net_before, net_after, elapsed)
    net_latest = net_after or net_before

    return Snapshot(
        host_uptime=_host_uptime(),
        bot_uptime=_bot_uptime(),
        cpu_percent=_cpu_load(cpu_before, cpu_after),
        cpu_logical=logical,
        cpu_physical=physical,
        load_avg=_load_avg(),
        mem_total=mem_total,
        mem_used=mem_used,
        mem_free=mem_free,
        disk_total=disk_total,
        disk_used=disk_used,
        disk_free=disk_free,
        net_up_bps=up_bps,
        net_down_bps=down_bps,
        net_sent_total=net_latest.sent if net_latest else None,
        net_recv_total=net_latest.received if net_latest else None,
        net_interfaces=net_latest.interfaces if net_latest else (),
        sampled_at=datetime.now(UTC),
        window=elapsed,
    )
