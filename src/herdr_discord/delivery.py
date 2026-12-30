"""Single path for delivering agent responses and approval cards to Discord."""

from __future__ import annotations

import asyncio
import io
import logging
import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

import discord

from herdr_discord.herdr_client import AgentInfo, HerdrError
from herdr_discord.response_reader import diff_snapshot
from herdr_discord.ui.approval_view import ApprovalView, build_approval_embed
from herdr_discord.utils.message_splitter import should_attach_markdown, split_message

if TYPE_CHECKING:
    from herdr_discord.bot import HerdrDiscordBot

logger = logging.getLogger(__name__)

ChannelGetter = Callable[[], Awaitable[discord.TextChannel]]

LOG_FLUSH_DELAY_SECONDS = 0.5
MAX_BACKOFF_SECONDS = 300.0


async def send_long_response(channel: discord.TextChannel, text: str) -> None:
    """Send a response inline in chunks, or as a preview plus attachment when very long."""
    clean = text.strip()
    if should_attach_markdown(clean):
        preview = split_message(clean, max_len=1500)[0]
        file = discord.File(fp=io.BytesIO(clean.encode("utf-8")), filename="response.md")
        await channel.send(
            content=f"{preview}\n\n...(truncated, full response attached)", file=file
        )
        return
    for chunk in split_message(clean, max_len=2000):
        await channel.send(chunk)


class DeliveryService:
    """Delivers each response and approval prompt exactly once per agent pane.

    The session log cursor in the database advances only after Discord accepted the
    message, so anything that fails is retried by the next sync pass.
    """

    def __init__(self, bot: HerdrDiscordBot) -> None:
        self.bot = bot
        self._locks: dict[str, asyncio.Lock] = {}
        # Pane snapshots taken before a turn, used when an agent has no session log
        self._pending_snapshots: dict[str, str] = {}
        self._failures: dict[str, tuple[int, float]] = {}

    def _lock(self, pane_id: str) -> asyncio.Lock:
        return self._locks.setdefault(pane_id, asyncio.Lock())

    def forget(self, pane_id: str) -> None:
        """Drop in-memory state for an exited agent."""
        self._locks.pop(pane_id, None)
        self._pending_snapshots.pop(pane_id, None)
        self._failures.pop(pane_id, None)

    def expect_response(self, pane_id: str, snapshot: str) -> None:
        """Remember the screen before a prompt so a log-less answer can be diffed."""
        self._pending_snapshots[pane_id] = snapshot

    def cancel_expected(self, pane_id: str) -> None:
        """Forget a snapshot when the prompt was never accepted."""
        self._pending_snapshots.pop(pane_id, None)

    async def baseline(self, pane_id: str, kind: str, session_id: str | None) -> None:
        """Start tracking from now on, without replaying existing history."""
        size = await asyncio.to_thread(self.bot.response_reader.log_size, kind, session_id)
        # Without a log yet, leave the session unset so its log is read from the start
        await self.bot.db.set_log_cursor(
            pane_id, session_id if size is not None else None, size or 0, time.time()
        )

    async def deliver(
        self,
        pane_id: str,
        kind: str,
        session_id: str | None,
        get_channel: ChannelGetter,
        attempts: int = 1,
    ) -> bool:
        """Send any new response text. Return True when something was sent."""
        async with self._lock(pane_id):
            record = await self.bot.db.get_agent(pane_id)
            if record is None:
                return False
            if record.log_since is None:
                await self.baseline(pane_id, kind, session_id)
                return False

            # A different session means a new log: read it from the start, by timestamp
            same_session = session_id == record.log_session_id
            offset = record.log_offset if same_session else 0
            since = None if same_session else record.log_since

            batch = None
            for attempt in range(max(1, attempts)):
                if attempt:
                    # The agent may report idle slightly before its log is flushed
                    await asyncio.sleep(LOG_FLUSH_DELAY_SECONDS)
                batch = await asyncio.to_thread(
                    self.bot.response_reader.read_new, kind, session_id, offset, since
                )
                if batch is not None and batch.text:
                    break

            if batch is not None:
                if batch.text:
                    await send_long_response(await get_channel(), batch.text)
                    self._pending_snapshots.pop(pane_id, None)
                if batch.text or batch.offset != offset:
                    delivered_at = time.time() if batch.text else record.log_since
                    await self.bot.db.set_log_cursor(
                        pane_id, session_id, batch.offset, delivered_at
                    )
                return bool(batch.text)

            previous = self._pending_snapshots.get(pane_id)
            if previous is None:
                return False
            current = await self.bot.herdr.read_agent(
                pane_id, source="recent-unwrapped", lines=200
            )
            text = diff_snapshot(previous, current)
            if text:
                await send_long_response(await get_channel(), text)
            self._pending_snapshots.pop(pane_id, None)
            return bool(text)

    async def deliver_from_sync(self, agent: AgentInfo, get_channel: ChannelGetter) -> None:
        """Deliver during a sync pass, backing off after repeated Discord failures."""
        failures, retry_at = self._failures.get(agent.pane_id, (0, 0.0))
        if time.monotonic() < retry_at:
            return
        try:
            await self.deliver(agent.pane_id, agent.agent, agent.session_id, get_channel)
        except discord.HTTPException:
            delay = min(MAX_BACKOFF_SECONDS, 5.0 * 2**failures)
            self._failures[agent.pane_id] = (failures + 1, time.monotonic() + delay)
            raise
        self._failures.pop(agent.pane_id, None)

    async def send_approval_card(self, agent: AgentInfo, get_channel: ChannelGetter) -> bool:
        """Post one approval card per blocked state and mention the allowed users."""
        async with self._lock(agent.pane_id):
            record = await self.bot.db.get_agent(agent.pane_id)
            if record is None or record.last_approval_seq == agent.state_change_seq:
                return False

            try:
                visible = await self.bot.herdr.read_agent(
                    agent.pane_id, source="visible", lines=40
                )
            except HerdrError:
                visible = "(unable to read pane output)"

            channel = await get_channel()
            user_ids = self.bot.config.discord.allowed_user_ids
            await channel.send(
                content=" ".join(f"<@{uid}>" for uid in user_ids)[:2000] or None,
                embed=build_approval_embed(
                    agent.pane_id, agent.agent, visible, agent.state_change_seq
                ),
                view=ApprovalView(self.bot),
                allowed_mentions=discord.AllowedMentions(
                    everyone=False,
                    roles=False,
                    users=[discord.Object(id=uid) for uid in user_ids[:100]],
                ),
            )
            await self.bot.db.set_last_approval_seq(agent.pane_id, agent.state_change_seq)

        return True
