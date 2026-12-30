"""Periodic Claude and agy plan usage readings for the control panel."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from herdr_discord.herdr_client import CommandRunner, HerdrError, run_command

if TYPE_CHECKING:
    from herdr_discord.bot import HerdrDiscordBot

logger = logging.getLogger(__name__)

COMMAND_TIMEOUT_SECONDS = 45.0
MIN_REFRESH_SECONDS = 60.0
# How soon a due reading starts after PC Sync is turned back ON
CHECK_SECONDS = 5.0

# Both commands only read plan limits; they start no model turn and use no tokens
CLAUDE_COMMAND = [
    "claude", "-p", "/usage", "--output-format", "json", "--no-session-persistence",
    "--strict-mcp-config", "--settings", '{"disableAllHooks":true}',
]  # fmt: skip
AGY_COMMAND = ["agy", "usage", "--json"]

_CLAUDE_LINE = re.compile(
    r"^Current (session|week)(?: \((.+?)\))?: (\d+(?:\.\d+)?)% used(?:.*?resets (.+))?$",
    re.MULTILINE,
)
_CLAUDE_RESET = re.compile(
    r"(\w{3}) (\d{1,2})(?:, (\d{4}))?, (\d{1,2})(?::(\d{2}))?(am|pm) \((.+)\)"
)


@dataclass(frozen=True, slots=True)
class UsageWindow:
    """Remaining share of one plan limit window."""

    label: str
    remaining_percent: int
    resets_at: int | None


@dataclass(frozen=True, slots=True)
class UsageReading:
    """Latest successful reading of one provider."""

    windows: tuple[UsageWindow, ...]
    updated_at: int


def _claude_reset(text: str | None, now: datetime | None = None) -> int | None:
    """Convert 'Dec 30, 10:30pm (Asia/Seoul)' to a Unix time, or None when unreadable."""
    match = _CLAUDE_RESET.search(text or "")
    if match is None:
        return None
    month, day, year, hour, minute, half, zone = match.groups()
    try:
        tz = ZoneInfo(zone)
        today = (now or datetime.now(tz)).astimezone(tz)
        stamp = f"{month} {day} {year or today.year} {hour}:{minute or '00'}{half}"
        moment = datetime.strptime(stamp, "%b %d %Y %I:%M%p").replace(tzinfo=tz)
        if year is None and moment < today - timedelta(days=30):
            # The year is left out, so a date long past belongs to the next year
            moment = moment.replace(year=moment.year + 1)
    except (ValueError, OSError, KeyError):
        return None
    return int(moment.timestamp())


def parse_claude_usage(output: str) -> tuple[UsageWindow, ...]:
    """Read the plan limit lines of `claude -p /usage --output-format json`."""
    text = json.loads(output)["result"]
    windows = []
    for kind, scope, used, reset in _CLAUDE_LINE.findall(text):
        label = "5-hour" if kind == "session" else "Weekly"
        if scope and scope != "all models":
            label += f" ({scope})"
        remaining = max(0, min(100, round(100 - float(used))))
        windows.append(UsageWindow(label, remaining, _claude_reset(reset)))
    return tuple(windows)


def parse_agy_usage(output: str) -> tuple[UsageWindow, ...]:
    """Read the buckets of `agy usage --json`, leaving out untouched secondary models."""
    windows = []
    groups: list[dict[str, Any]] = json.loads(output)["command"]["data"]["groups"]
    for index, group in enumerate(groups):
        for bucket in sorted(group["buckets"], key=lambda b: b["window"] != "5h"):
            fraction = float(bucket["remaining_fraction"])
            if index and fraction >= 1:
                continue
            label = {"5h": "5-hour", "weekly": "Weekly"}.get(bucket["window"], bucket["window"])
            reset = bucket.get("reset_time")
            windows.append(
                UsageWindow(
                    f"{label} ({group['name']})" if index else label,
                    max(0, min(100, round(fraction * 100))),
                    int(datetime.fromisoformat(reset).timestamp()) if reset else None,
                )
            )
    return tuple(windows)


async def _run_isolated(cmd: list[str], timeout: float | None = None) -> tuple[int, str, str]:
    """Run a command that cannot report itself as the pane the bridge was started from."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("HERDR_", "CLAUDE"))}
    return await run_command(cmd, timeout, env=env)


class UsageService:
    """Keeps only the latest reading per provider and redraws the control panel."""

    def __init__(self, bot: HerdrDiscordBot, runner: CommandRunner = _run_isolated) -> None:
        self.bot = bot
        self.runner = runner
        # None means that the provider has not been read successfully yet
        self.latest: dict[str, UsageReading | None] = {"Claude": None, "Agy": None}
        self._task: asyncio.Task[None] | None = None
        self._last_attempt = float("-inf")

    def start(self) -> None:
        """Start the refresh loop once."""
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run_loop(), name="usage-loop")

    async def stop(self) -> None:
        """Cancel the refresh loop."""
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.wait({task})

    async def _run_loop(self) -> None:
        while True:
            try:
                await self.refresh_if_due()
            except Exception:
                logger.exception("Unexpected error during usage refresh")
            await asyncio.sleep(CHECK_SECONDS)

    async def refresh_if_due(self) -> None:
        """Refresh once per interval, and never while PC Sync is OFF."""
        interval = max(MIN_REFRESH_SECONDS, self.bot.config.usage.refresh_seconds)
        if time.monotonic() - self._last_attempt < interval:
            return
        if not await self.bot.db.is_pc_sync_enabled():
            return
        self._last_attempt = time.monotonic()
        await self.refresh()

    async def refresh(self) -> None:
        """Read both providers side by side, then redraw the cards."""
        await asyncio.gather(
            self._read("Claude", CLAUDE_COMMAND, parse_claude_usage),
            self._read("Agy", AGY_COMMAND, parse_agy_usage),
        )
        await self.bot.sync_service.refresh_control_cards()

    async def _read(
        self, name: str, cmd: list[str], parse: Callable[[str], tuple[UsageWindow, ...]]
    ) -> None:
        """Replace the reading on success; keep the previous one on failure."""
        try:
            code, stdout, _ = await self.runner(cmd, COMMAND_TIMEOUT_SECONDS)
            windows = parse(stdout) if code == 0 else ()
        except (HerdrError, ValueError, KeyError, TypeError, AttributeError) as exc:
            logger.warning("Could not read %s usage: %s", name, type(exc).__name__)
            return
        if not windows:
            logger.warning("Could not read %s usage: exit code %s, no limits found", name, code)
            return
        self.latest[name] = UsageReading(windows, int(time.time()))
