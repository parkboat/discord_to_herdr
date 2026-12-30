"""Background synchronization service between PC Herdr and Discord."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import unicodedata
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

import discord

from herdr_discord.db import AgentRecord, WorkspaceRecord
from herdr_discord.herdr_client import AgentInfo, HerdrError, WorkspaceInfo
from herdr_discord.ui.control_view import (
    ArchiveControlView,
    ArchivedChannel,
    GlobalControlView,
    WorkspaceControlView,
    build_archive_control_embed,
    build_global_control_embed,
    build_workspace_control_embed,
)

if TYPE_CHECKING:
    from herdr_discord.bot import HerdrDiscordBot

logger = logging.getLogger(__name__)

GLOBAL_CARD_KEY = "global_control_message_id"
ARCHIVE_CHANNEL_KEY = "archive_channel_id"
ARCHIVE_CARD_KEY = "archive_control_message_id"
ARCHIVE_CHANNEL_NAME = "archive"

# Discord allows at most this many channels in one category
CATEGORY_CHANNEL_LIMIT = 50

# Archived bridge channels to keep; the oldest ones beyond this are deleted
MAX_ARCHIVED_CHANNELS = 10

# A pane or workspace must be absent this many passes in a row before it is closed
MISSING_PASSES_BEFORE_CLOSE = 2

STOP_GRACE_SECONDS = 5.0

# Discord allows about two renames per channel in ten minutes. A new label must stay
# unchanged for a while first, because Herdr changes it when a shell changes folders.
RENAME_SETTLE_SECONDS = 30.0
RENAME_COOLDOWN_SECONDS = 600.0
# discord.py waits out a rate limit, which would block the whole sync pass
RENAME_TIMEOUT_SECONDS = 10.0

_BOT_PERMISSIONS = (
    "view_channel",
    "send_messages",
    "send_messages_in_threads",
    "create_public_threads",
    "embed_links",
    "attach_files",
    "read_message_history",
    "manage_channels",
    "manage_messages",
    "manage_threads",
    "pin_messages",
)
_USER_PERMISSIONS = (
    "view_channel",
    "send_messages",
    "send_messages_in_threads",
    "read_message_history",
    "attach_files",
)


def sanitize_channel_name(label: str, fallback: str = "workspace") -> str:
    """Convert a label into a valid Discord channel name, keeping Unicode letters."""
    normalized = unicodedata.normalize("NFC", label).lower()
    cleaned = re.sub(r"[^\w-]", "-", normalized)
    cleaned = re.sub(r"-{2,}", "-", cleaned).strip("-_")
    return (cleaned or fallback)[:95]


@dataclass(slots=True)
class SyncResult:
    """Outcome of one synchronization pass."""

    errors: list[str] = field(default_factory=list)
    skipped: bool = False

    @property
    def ok(self) -> bool:
        return not self.errors

    @property
    def message(self) -> str:
        if self.errors:
            shown = "\n".join(f"- {err[:300]}" for err in self.errors[:5])
            return f"Sync finished with {len(self.errors)} problem(s):\n{shown}"
        return "Synced with PC Herdr."

    @property
    def suffix(self) -> str:
        """Text to append to another success message."""
        return "" if self.ok else f"\n{self.message}"


class SyncService:
    """Periodically polls Herdr and mirrors workspaces as categories and agents as channels."""

    def __init__(self, bot: HerdrDiscordBot) -> None:
        self.bot = bot
        self._task: asyncio.Task[None] | None = None
        self._sync_lock = asyncio.Lock()
        self._stop_event = asyncio.Event()
        # Last rendered content per control message ID, used to skip identical edits
        self._card_signatures: dict[int, str] = {}
        self._missing: dict[str, int] = {}
        self._confirmed_closed: set[str] = set()
        self._exposed_channels: set[int] = set()
        # Per workspace ID: the current label with the time it was first seen, the label
        # already applied to Discord, and the earliest time of the next rename
        self._labels: dict[str, tuple[str, float]] = {}
        self._applied_labels: dict[str, str] = {}
        self._next_rename: dict[str, float] = {}

    def start(self) -> None:
        """Start the background polling loop."""
        if self._task is None or self._task.done():
            self._stop_event.clear()
            self._task = asyncio.create_task(self._run_loop(), name="herdr-sync-loop")

    async def stop(self) -> None:
        """Let the current pass finish briefly, then stop the polling loop."""
        self._stop_event.set()
        task, self._task = self._task, None
        if task is None:
            return
        _, pending = await asyncio.wait({task}, timeout=STOP_GRACE_SECONDS)
        if pending:
            task.cancel()
            await asyncio.wait({task})

    async def _run_loop(self) -> None:
        interval = max(1.0, self.bot.config.herdr.sync_interval_seconds)
        while not self._stop_event.is_set():
            try:
                await self.sync_once(force=False)
            except Exception:
                logger.exception("Unexpected error during Herdr sync cycle")
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
            except asyncio.TimeoutError:
                continue

    def confirm_closed(self, item_id: str) -> None:
        """Treat a workspace or pane closed from Discord as gone without waiting."""
        self._confirmed_closed.add(item_id)

    def forget_card(self, message_id: int) -> None:
        """Force the next pass to verify a card, for example after it was deleted."""
        self._card_signatures.pop(message_id, None)

    async def sync_once(self, force: bool = False) -> SyncResult:
        """Run one synchronization pass between Herdr and Discord."""
        result = SyncResult()
        async with self._sync_lock:
            pc_sync_enabled = await self.bot.db.is_pc_sync_enabled()
            if not pc_sync_enabled and not force:
                result.skipped = True
                return result

            guild = self._available_guild()
            if guild is None:
                result.errors.append("Discord server is not available to the bot.")
                return result

            try:
                workspaces = await self.bot.herdr.list_workspaces()
                agents = await self.bot.herdr.list_agents()
            except HerdrError as exc:
                logger.warning("Herdr CLI error during sync: %s", exc)
                result.errors.append(f"Herdr: {exc}")
                return result

            if force:
                self._card_signatures.clear()

            for ws in workspaces:
                await self._isolated(
                    result,
                    f"workspace {ws.label}",
                    self._sync_workspace(guild, ws),
                )
            for agent in agents:
                await self._isolated(
                    result, f"agent {agent.pane_id}", self._sync_agent(guild, agent)
                )

            await self._close_missing(guild, workspaces, agents, result)
            await self._archive_closed(guild, result)
            await self._sync_cards(guild, pc_sync_enabled, result)
        return result

    async def refresh_control_cards(self) -> SyncResult:
        """Redraw control cards from stored state without polling Herdr."""
        result = SyncResult()
        async with self._sync_lock:
            guild = self._available_guild()
            if guild is None:
                result.errors.append("Discord server is not available to the bot.")
                return result
            pc_sync_enabled = await self.bot.db.is_pc_sync_enabled()
            await self._sync_cards(guild, pc_sync_enabled, result)
        return result

    async def _sync_cards(
        self, guild: discord.Guild, pc_sync_enabled: bool, result: SyncResult
    ) -> None:
        """Redraw every control card from stored state."""
        workspaces = await self.bot.db.list_active_workspaces()
        agents = await self.bot.db.list_active_agents()
        for ws in workspaces:
            channel = guild.get_channel(ws.discord_channel_id or 0)
            if not isinstance(channel, discord.TextChannel):
                continue
            own = [a for a in agents if a.workspace_id == ws.workspace_id]
            await self._isolated(
                result,
                f"workspace {ws.label}",
                self._upsert_workspace_card(channel, ws, pc_sync_enabled, own),
            )
        await self._isolated(
            result,
            "control panel",
            self._sync_global_card(guild, pc_sync_enabled, len(workspaces), len(agents)),
        )
        await self._isolated(result, "archive card", self._sync_archive_card(guild))

    def _available_guild(self) -> discord.Guild | None:
        guild = self.bot.get_guild(self.bot.config.discord.guild_id)
        # During an outage the channel cache is empty; syncing would duplicate everything
        if guild is None or guild.unavailable:
            logger.warning("Guild %s is not available", self.bot.config.discord.guild_id)
            return None
        return guild

    async def _isolated(self, result: SyncResult, what: str, work: Awaitable[None]) -> None:
        """Run one item so that its failure does not stop the rest of the pass."""
        try:
            await work
        except (discord.DiscordException, HerdrError, OSError) as exc:
            logger.warning("Sync of %s failed: %s", what, exc)
            result.errors.append(f"{what}: {exc}")
        except Exception as exc:
            logger.exception("Sync of %s failed unexpectedly", what)
            result.errors.append(f"{what}: {type(exc).__name__}")

    # Channels and categories

    def _private_overwrites(self, guild: discord.Guild) -> dict[Any, discord.PermissionOverwrite]:
        """Hide a channel from everyone except the bot and the allowed users."""
        granted = guild.me.guild_permissions
        # Discord rejects overwrites for permissions that the bot itself does not have
        usable = [p for p in _BOT_PERMISSIONS if getattr(granted, p, False)]
        overwrites: dict[Any, discord.PermissionOverwrite] = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            guild.me: discord.PermissionOverwrite(**{p: True for p in usable}),
        }
        for user_id in self.bot.config.discord.allowed_user_ids:
            target = discord.Object(id=user_id, type=discord.Member)
            overwrites[target] = discord.PermissionOverwrite(
                **{p: True for p in _USER_PERMISSIONS if getattr(granted, p, False)}
            )
        return overwrites

    def _check_privacy(self, guild: discord.Guild, channel: discord.TextChannel) -> None:
        """Warn once when an existing bridge channel is visible to everyone."""
        if not channel.permissions_for(guild.default_role).view_channel:
            self._exposed_channels.discard(channel.id)
        elif channel.id not in self._exposed_channels:
            self._exposed_channels.add(channel.id)
            logger.warning(
                "Channel #%s is visible to everyone in the server and exposes agent output",
                channel.name,
            )

    async def _ensure_category(self, guild: discord.Guild, name: str) -> discord.CategoryChannel:
        for cat in guild.categories:
            if cat.name.lower() == name.lower():
                return cat
        return await guild.create_category(name=name, overwrites=self._private_overwrites(guild))

    async def _ensure_control_channel(self, guild: discord.Guild) -> discord.TextChannel:
        category = await self._ensure_category(
            guild, self.bot.config.discord.control_category_name
        )
        name = sanitize_channel_name(
            self.bot.config.discord.control_channel_name, fallback="control-panel"
        )
        for channel in category.text_channels:
            if channel.name == name:
                self._check_privacy(guild, channel)
                return channel
        return await guild.create_text_channel(
            name=name, category=category, overwrites=self._private_overwrites(guild)
        )

    async def _find_channel(
        self, guild: discord.Guild, channel_id: int | None
    ) -> discord.TextChannel | None:
        """Resolve a channel; only a confirmed NotFound counts as deleted."""
        if channel_id is None:
            return None
        channel = guild.get_channel(channel_id)
        if channel is None:
            try:
                channel = await guild.fetch_channel(channel_id)
            except discord.NotFound:
                return None
        return channel if isinstance(channel, discord.TextChannel) else None

    async def _find_category(
        self, guild: discord.Guild, category_id: int | None
    ) -> discord.CategoryChannel | None:
        """Resolve a category; only a confirmed NotFound counts as deleted."""
        if category_id is None:
            return None
        category = guild.get_channel(category_id)
        if category is None:
            try:
                category = await guild.fetch_channel(category_id)
            except discord.NotFound:
                return None
        return category if isinstance(category, discord.CategoryChannel) else None

    # Control cards

    async def _upsert_card(
        self,
        channel: discord.TextChannel,
        message_id: int | None,
        embed: discord.Embed,
        view: discord.ui.View,
        save_id: Callable[[int], Awaitable[None]],
    ) -> None:
        """Edit a pinned card only when its content changed, or create it when missing."""
        signature = json.dumps([embed.to_dict(), view.to_components()], sort_keys=True)
        if message_id is not None:
            if self._card_signatures.get(message_id) == signature:
                return
            try:
                await channel.get_partial_message(message_id).edit(embed=embed, view=view)
                self._card_signatures[message_id] = signature
                return
            except discord.NotFound:
                self._card_signatures.pop(message_id, None)

        message = await channel.send(embed=embed, view=view)
        await save_id(message.id)
        self._card_signatures[message.id] = signature
        try:
            await message.pin()
        except discord.HTTPException:
            logger.warning("Could not pin the control card in #%s", channel.name)

    async def _sync_global_card(
        self, guild: discord.Guild, pc_sync_enabled: bool, workspace_count: int, agent_count: int
    ) -> None:
        channel = await self._ensure_control_channel(guild)

        async def save_id(message_id: int) -> None:
            await self.bot.db.set_setting(GLOBAL_CARD_KEY, str(message_id))

        await self._upsert_card(
            channel,
            await self._id_setting(GLOBAL_CARD_KEY),
            build_global_control_embed(
                pc_sync_enabled,
                workspace_count,
                agent_count,
                len(self._exposed_channels),
                self.bot.usage.latest,
            ),
            GlobalControlView(self.bot, pc_sync_enabled=pc_sync_enabled),
            save_id,
        )

    async def _id_setting(self, key: str) -> int | None:
        raw = await self.bot.db.get_setting(key)
        return int(raw) if raw and raw.isdigit() else None

    async def _sync_archive_card(self, guild: discord.Guild) -> None:
        """Keep a control channel in the archive once the archive exists."""
        archive = self._find_archive(guild)
        if archive is None:
            return
        channel = await self._find_channel(guild, await self._id_setting(ARCHIVE_CHANNEL_KEY))
        if channel is None:
            channel = await guild.create_text_channel(
                name=ARCHIVE_CHANNEL_NAME,
                category=archive,
                topic="Delete archived channels here",
                overwrites=self._private_overwrites(guild),
                position=0,
            )
            await self.bot.db.set_setting(ARCHIVE_CHANNEL_KEY, str(channel.id))

        async def save_id(message_id: int) -> None:
            await self.bot.db.set_setting(ARCHIVE_CARD_KEY, str(message_id))

        archived = await self.list_archived(guild)
        await self._upsert_card(
            channel,
            await self._id_setting(ARCHIVE_CARD_KEY),
            build_archive_control_embed(len(archived)),
            ArchiveControlView(
                self.bot, archived=archived, selected=self.bot.selected_archived
            ),
            save_id,
        )

    async def _upsert_workspace_card(
        self,
        channel: discord.TextChannel,
        ws: WorkspaceRecord,
        pc_sync_enabled: bool,
        agents: list[AgentRecord],
    ) -> None:
        async def save_id(message_id: int) -> None:
            await self.bot.db.set_workspace_control_message(ws.workspace_id, message_id)

        await self._upsert_card(
            channel,
            ws.control_message_id,
            build_workspace_control_embed(ws.workspace_id, ws.label, pc_sync_enabled, agents),
            WorkspaceControlView(
                self.bot,
                pc_sync_enabled=pc_sync_enabled,
                agents=agents,
                selected=self.bot.selected_agents.get(channel.id),
            ),
            save_id,
        )

    # Workspaces

    async def _sync_workspace(self, guild: discord.Guild, ws: WorkspaceInfo) -> None:
        """Give the workspace its own category holding its control channel."""
        record = await self.bot.db.get_workspace(ws.workspace_id)
        # Categories are tracked by ID because two workspaces may share a label
        category = await self._find_category(guild, record.discord_category_id if record else None)
        if category is None:
            category = await guild.create_category(
                name=self._category_name(ws),
                overwrites=self._private_overwrites(guild),
            )
            # Save it first so that a later failure cannot create a second category
            await self.bot.db.upsert_workspace(
                workspace_id=ws.workspace_id, label=ws.label, discord_category_id=category.id
            )
            record = await self.bot.db.get_workspace(ws.workspace_id)

        channel = await self._find_channel(guild, record.discord_channel_id if record else None)
        if channel is None:
            channel = await guild.create_text_channel(
                name=self._control_channel_name(ws),
                category=category,
                topic=self._control_channel_topic(ws),
                overwrites=self._private_overwrites(guild),
            )
        else:
            self._check_privacy(guild, channel)
            await self._place(channel, category)

        if (
            record is None
            or record.discord_channel_id != channel.id
            or record.label != ws.label
            or record.status != "active"
        ):
            await self.bot.db.upsert_workspace(
                workspace_id=ws.workspace_id,
                label=ws.label,
                discord_channel_id=channel.id,
                status="active",
            )
        await self._follow_label(ws, category, channel)

    @staticmethod
    def _category_name(ws: WorkspaceInfo) -> str:
        return ws.label.strip()[:100] or f"workspace-{ws.workspace_id}"

    @staticmethod
    def _control_channel_name(ws: WorkspaceInfo) -> str:
        return sanitize_channel_name(ws.label, fallback=f"workspace-{ws.workspace_id}")

    @staticmethod
    def _control_channel_topic(ws: WorkspaceInfo) -> str:
        return f"Herdr workspace {ws.workspace_id} ({ws.label})"[:1024]

    async def _follow_label(
        self,
        ws: WorkspaceInfo,
        category: discord.CategoryChannel,
        channel: discord.TextChannel,
    ) -> None:
        """Rename the category and control channel once a changed label has settled."""
        now = time.monotonic()
        label, since = self._labels.get(ws.workspace_id, (None, now))
        if label != ws.label:
            self._labels[ws.workspace_id] = (ws.label, now)
            since = now
        # Each label is applied once, so a name Discord stores differently is not sent again
        if (
            self._applied_labels.get(ws.workspace_id) == ws.label
            or now - since < RENAME_SETTLE_SECONDS
            or now < self._next_rename.get(ws.workspace_id, 0.0)
        ):
            return

        category_name = self._category_name(ws)
        channel_name = self._control_channel_name(ws)
        edits: list[Awaitable[Any]] = []
        if category.name != category_name:
            edits.append(category.edit(name=category_name))
        if channel.name != channel_name:
            edits.append(channel.edit(name=channel_name, topic=self._control_channel_topic(ws)))
        if edits:
            self._next_rename[ws.workspace_id] = now + RENAME_COOLDOWN_SECONDS
            try:
                async with asyncio.timeout(RENAME_TIMEOUT_SECONDS):
                    await asyncio.gather(*edits)
            except TimeoutError:
                logger.warning("Rename of workspace %s timed out; retrying later", ws.label)
                return
            logger.info("Renamed Discord category and channel to %s", ws.label)
        self._applied_labels[ws.workspace_id] = ws.label

    @staticmethod
    async def _place(channel: discord.TextChannel, category: discord.CategoryChannel) -> None:
        """Move a channel into a category unless it is already there."""
        if channel.category_id != category.id:
            await channel.edit(category=category)

    # Agents

    async def _create_agent_channel(
        self, guild: discord.Guild, category: discord.CategoryChannel, agent: AgentInfo
    ) -> discord.TextChannel:
        fallback = f"{agent.agent}-{agent.pane_id.replace(':', '-')}"
        channel = await guild.create_text_channel(
            name=sanitize_channel_name(agent.name or fallback, fallback=fallback),
            category=category,
            topic=f"Herdr agent {agent.agent} in pane {agent.pane_id}"[:1024],
            overwrites=self._private_overwrites(guild),
        )
        # Save the mapping first so that a later failure cannot create a second channel
        await self._save_agent(agent, channel.id)
        await channel.send(
            f"Connected to `{agent.agent}` pane `{agent.pane_id}`\n"
            f"CWD: `{agent.cwd or 'unknown'}`\n"
            f"Session: `{agent.session_id or 'pending'}`"
        )
        return channel

    async def _save_agent(self, agent: AgentInfo, channel_id: int | None = None) -> None:
        await self.bot.db.upsert_agent(
            pane_id=agent.pane_id,
            workspace_id=agent.workspace_id,
            agent_kind=agent.agent,
            name=agent.name,
            cwd=agent.cwd,
            session_id=agent.session_id,
            discord_channel_id=channel_id,
            last_state_seq=agent.state_change_seq,
            last_status=agent.agent_status,
            status="active",
        )

    async def _find_thread(
        self, guild: discord.Guild, thread_id: int | None
    ) -> discord.Thread | None:
        """Resolve a thread of the old layout; only a confirmed NotFound counts as deleted."""
        if thread_id is None:
            return None
        thread = guild.get_thread(thread_id)
        if thread is None:
            try:
                # Archived threads are not cached
                thread = await guild.fetch_channel(thread_id)
            except discord.NotFound:
                return None
        return thread if isinstance(thread, discord.Thread) else None

    async def _retire_thread(self, guild: discord.Guild, record: AgentRecord) -> None:
        """Point the old-layout thread to the new channel, then lock and archive it once."""
        await self.bot.db.clear_agent_thread(record.pane_id)
        try:
            thread = await self._find_thread(guild, record.discord_thread_id)
            if thread is not None:
                await thread.send(f"This conversation continues in <#{record.discord_channel_id}>.")
                await thread.edit(archived=True, locked=True)
        except discord.HTTPException as exc:
            logger.warning("Could not archive the old thread of %s: %s", record.pane_id, exc)

    async def _sync_agent(self, guild: discord.Guild, agent: AgentInfo) -> None:
        ws = await self.bot.db.get_workspace(agent.workspace_id)
        category = await self._find_category(guild, ws.discord_category_id if ws else None)
        if category is None:
            return

        async def get_channel() -> discord.TextChannel:
            current = await self.bot.db.get_agent(agent.pane_id)
            found = await self._find_channel(guild, current.discord_channel_id if current else None)
            return found or await self._create_agent_channel(guild, category, agent)

        record = await self.bot.db.get_agent(agent.pane_id)
        if record is None or record.discord_channel_id is None:
            await self._create_agent_channel(guild, category, agent)
            if record is None or record.discord_thread_id is None:
                await self.bot.delivery.baseline(agent.pane_id, agent.agent, agent.session_id)
            else:
                # Coming from the old layout: show a pending approval again in the new channel
                await self.bot.db.set_last_approval_seq(agent.pane_id, -1)
        elif record.status != "active":
            # The agent was restarted in the same pane: reconnect its existing channel
            channel = await get_channel()
            await self._place(channel, category)
            await channel.send(f"Reconnected to `{agent.agent}` pane `{agent.pane_id}`.")
            await self._save_agent(agent)
        elif (
            record.last_state_seq != agent.state_change_seq
            or record.last_status != agent.agent_status
            or record.agent_kind != agent.agent
            or record.name != (agent.name or record.name)
            or record.session_id != (agent.session_id or record.session_id)
        ):
            await self._save_agent(agent)

        current = await self.bot.db.get_agent(agent.pane_id)
        if current is not None:
            if current.discord_thread_id is not None:
                await self._retire_thread(guild, current)
            cached = guild.get_channel(current.discord_channel_id or 0)
            if isinstance(cached, discord.TextChannel):
                self._check_privacy(guild, cached)
                await self._place(cached, category)

        if agent.agent_status == "blocked":
            await self.bot.delivery.send_approval_card(agent, get_channel)
        elif agent.agent_status in ("idle", "done") and not self.bot.is_turn_active(agent.pane_id):
            await self.bot.delivery.deliver_from_sync(agent, get_channel)

    # Closing

    def _is_gone(self, key: str) -> bool:
        """Count consecutive absences and report when an item is really gone."""
        self._missing[key] = self._missing.get(key, 0) + 1
        return self._missing[key] >= MISSING_PASSES_BEFORE_CLOSE

    async def _close_missing(
        self,
        guild: discord.Guild,
        workspaces: list[WorkspaceInfo],
        agents: list[AgentInfo],
        result: SyncResult,
    ) -> None:
        live = {ws.workspace_id for ws in workspaces} | {a.pane_id for a in agents}
        for key in live:
            self._missing.pop(key, None)
        # The PC may refuse a close; do not archive something that is still running
        confirmed, self._confirmed_closed = self._confirmed_closed - live, set()

        for agent in await self.bot.db.list_active_agents():
            if agent.pane_id in live:
                continue
            if confirmed & {agent.workspace_id, agent.pane_id} or self._is_gone(agent.pane_id):
                self._missing.pop(agent.pane_id, None)
                await self._isolated(
                    result, f"agent {agent.pane_id}", self._close_agent(guild, agent)
                )
        for ws in await self.bot.db.list_active_workspaces():
            if ws.workspace_id in live:
                continue
            if ws.workspace_id in confirmed or self._is_gone(ws.workspace_id):
                self._missing.pop(ws.workspace_id, None)
                await self._isolated(
                    result, f"workspace {ws.label}", self._close_workspace(guild, ws)
                )

    async def _close_agent(self, guild: discord.Guild, record: AgentRecord) -> None:
        async def get_channel() -> discord.TextChannel:
            found = await self._find_channel(guild, record.discord_channel_id)
            if found is None:
                raise HerdrError("Agent channel no longer exists", code="channel_missing")
            return found

        try:
            # The final answer may have been written just before the agent exited
            await self.bot.delivery.deliver(
                record.pane_id, record.agent_kind, record.session_id, get_channel
            )
        except (discord.HTTPException, HerdrError) as exc:
            logger.warning("Final response of %s was not delivered: %s", record.pane_id, exc)

        # Close before posting so that a failure cannot repeat the notice forever
        await self.bot.db.mark_agent_closed(record.pane_id)
        self.bot.forget_agent(record.pane_id, record.discord_channel_id)
        channel = await self._find_channel(guild, record.discord_channel_id)
        if channel is not None:
            await channel.send(f"Agent `{record.pane_id}` exited. Archiving channel.")

    async def _close_workspace(self, guild: discord.Guild, ws: WorkspaceRecord) -> None:
        await self.bot.db.mark_workspace_closed(ws.workspace_id)
        channel = await self._find_channel(guild, ws.discord_channel_id)
        if channel is None:
            return
        await channel.send(f"Workspace `{ws.label}` (`{ws.workspace_id}`) was closed on PC.")
        if ws.control_message_id is not None:
            self.forget_card(ws.control_message_id)
            embed = discord.Embed(
                title=f"Workspace: {ws.label} (closed)", color=discord.Color.light_grey()
            )
            view = WorkspaceControlView(self.bot, closed=True)
            view.stop()
            await channel.get_partial_message(ws.control_message_id).edit(embed=embed, view=view)

    # Archive

    async def _archive_closed(self, guild: discord.Guild, result: SyncResult) -> None:
        """Move channels of closed agents and workspaces to the archive, retrying failures."""
        for agent in await self.bot.db.list_agents("closed"):
            await self._isolated(
                result, f"archive of {agent.pane_id}", self._archive_agent(guild, agent)
            )
        for ws in await self.bot.db.list_workspaces("closed"):
            await self._isolated(
                result, f"archive of {ws.label}", self._archive_workspace(guild, ws)
            )
        await self._isolated(result, "archive limit", self._trim_archive(guild))

    async def _trim_archive(self, guild: discord.Guild) -> None:
        archive = self._find_archive(guild)
        if archive is None:
            return
        excess = len(await self._archived_channels(guild, archive)) - MAX_ARCHIVED_CHANNELS
        for _ in range(excess):
            await self._delete_oldest_archived(guild, archive)

    async def _archive_agent(self, guild: discord.Guild, record: AgentRecord) -> None:
        channel = await self._find_channel(guild, record.discord_channel_id)
        if channel is not None:
            await self._move_to_archive(guild, channel)
        await self.bot.db.mark_agent_archived(record.pane_id)

    async def _archive_workspace(self, guild: discord.Guild, ws: WorkspaceRecord) -> None:
        category = await self._find_category(guild, ws.discord_category_id)
        channel = await self._find_channel(guild, ws.discord_channel_id)
        if channel is not None and (category is None or channel.category_id == category.id):
            await self._move_to_archive(guild, channel)
        if category is not None:
            if category.channels:
                # Moves reach the cache a moment later; a channel added by hand also keeps it
                return
            await category.delete()
        await self.bot.db.mark_workspace_archived(ws.workspace_id)

    async def _move_to_archive(self, guild: discord.Guild, channel: discord.TextChannel) -> None:
        """Move a channel to the archive, deleting the oldest archived one when it is full."""
        archive = await self._ensure_category(
            guild, self.bot.config.discord.archive_category_name
        )
        if channel.category_id == archive.id:
            return
        if len(archive.channels) >= CATEGORY_CHANNEL_LIMIT:
            await self._delete_oldest_archived(guild, archive)
        await channel.edit(category=archive)

    async def _delete_oldest_archived(
        self, guild: discord.Guild, archive: discord.CategoryChannel
    ) -> None:
        """Delete one archived bridge channel. Channels the bridge did not make are kept."""
        channels = await self._archived_channels(guild, archive)
        if channels:
            channel, _ = channels[0]
            logger.info("Deleting the oldest archived channel #%s", channel.name)
            try:
                await channel.delete()
            except discord.NotFound:
                pass
            await self.bot.db.forget_channel(channel.id)

    async def _archived_channels(
        self, guild: discord.Guild, archive: discord.CategoryChannel
    ) -> list[tuple[discord.TextChannel, str]]:
        """Return bridge channels that are still in the archive with their time, oldest first."""
        records = [
            *await self.bot.db.list_agents("archived"),
            *await self.bot.db.list_workspaces("archived"),
        ]
        found = []
        for record in sorted(records, key=lambda r: r.updated_at):
            channel = guild.get_channel(record.discord_channel_id or 0)
            if isinstance(channel, discord.TextChannel) and channel.category_id == archive.id:
                found.append((channel, record.updated_at))
        return found

    def _find_archive(self, guild: discord.Guild) -> discord.CategoryChannel | None:
        name = self.bot.config.discord.archive_category_name.lower()
        return next((c for c in guild.categories if c.name.lower() == name), None)

    async def list_archived(self, guild: discord.Guild | None = None) -> list[ArchivedChannel]:
        """List deletable archived channels, newest first."""
        guild = guild or self._available_guild()
        archive = self._find_archive(guild) if guild is not None else None
        if guild is None or archive is None:
            return []
        return [
            ArchivedChannel(
                channel.id,
                channel.name,
                datetime.fromisoformat(stamp).astimezone().strftime("%Y-%m-%d %H:%M"),
            )
            for channel, stamp in reversed(await self._archived_channels(guild, archive))
        ]

    async def delete_archived(self, channel_ids: set[int]) -> tuple[int, SyncResult]:
        """Permanently delete the given channels if they are still in the archive."""
        result, deleted = SyncResult(), 0
        async with self._sync_lock:
            guild = self._available_guild()
            archive = self._find_archive(guild) if guild is not None else None
            if guild is None or archive is None:
                result.errors.append("The archive is not available.")
                return 0, result
            for channel, _ in await self._archived_channels(guild, archive):
                if channel.id not in channel_ids:
                    continue
                try:
                    await channel.delete()
                except discord.NotFound:
                    pass
                except discord.HTTPException as exc:
                    result.errors.append(f"#{channel.name}: {exc}")
                    continue
                await self.bot.db.forget_channel(channel.id)
                deleted += 1
        return deleted, result
