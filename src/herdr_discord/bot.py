"""Discord bot core handling slash commands, channel messages, and UI actions."""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands

from herdr_discord.attachments import (
    AttachmentError,
    AttachmentStore,
    image_suffix,
    with_images,
)
from herdr_discord.config import AppConfig
from herdr_discord.db import AgentRecord, Database
from herdr_discord.delivery import DeliveryService
from herdr_discord.herdr_client import AgentInfo, HerdrClient, HerdrError
from herdr_discord.response_reader import ResponseReader
from herdr_discord.sync_service import SyncService
from herdr_discord.usage import UsageService
from herdr_discord.ui.approval_view import ApprovalView
from herdr_discord.ui.common import check_user, check_write, finish, report_error, respond, show_progress
from herdr_discord.ui.control_view import (
    ArchiveControlView,
    ConfirmCloseAgentView,
    ConfirmCloseView,
    ConfirmDeleteArchivedView,
    GlobalControlView,
    WorkspaceControlView,
    displayed_sync_state,
)

logger = logging.getLogger(__name__)

# Two quick Ctrl+C presses make an idle agent exit, so ignore rapid repeats
STOP_COOLDOWN_SECONDS = 3.0
SYNC_OFF_NOTICE = "PC Sync is **OFF**. Turn PC Sync ON to send messages to the agent."


class HerdrDiscordBot(commands.Bot):
    """Discord bot bridging user messages and buttons to local Herdr agents."""

    def __init__(self, config: AppConfig) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        intents.guilds = True

        super().__init__(
            command_prefix="!",
            intents=intents,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        self.config = config
        self.db = Database(config.database.path)
        self.herdr = HerdrClient(binary=config.herdr.binary)
        self.response_reader = ResponseReader()
        self.delivery = DeliveryService(self)
        self.sync_service = SyncService(self)
        self.usage = UsageService(self)
        self.attachments = AttachmentStore(
            Path(config.database.path).expanduser().absolute().parent / "attachments"
        )

        self._channel_locks: dict[int, asyncio.Lock] = {}
        self._approval_locks: dict[str, asyncio.Lock] = {}
        # Bumped by /stop so that messages queued before it are dropped
        self._queue_generation: dict[int, int] = {}
        self._last_stop: dict[str, float] = {}
        # Pane chosen in the menu of each workspace card, by channel ID
        self.selected_agents: dict[int, str] = {}
        # Channels chosen in the menu of the archive card
        self.selected_archived: set[int] = set()
        self._active_panes: set[str] = set()
        self._turn_tasks: set[asyncio.Task[None]] = set()
        self._toggle_lock = asyncio.Lock()
        # Agent names are global across workspaces, so spawns are serialized globally
        self._spawn_lock = asyncio.Lock()

        self._register_app_commands()

    # Shared state

    def _get_channel_lock(self, channel_id: int) -> asyncio.Lock:
        return self._channel_locks.setdefault(channel_id, asyncio.Lock())

    def approval_lock(self, pane_id: str) -> asyncio.Lock:
        """Return the lock serializing approval input for a pane."""
        return self._approval_locks.setdefault(pane_id, asyncio.Lock())

    def is_turn_active(self, pane_id: str) -> bool:
        """Return True while a Discord message is being processed by this pane."""
        return pane_id in self._active_panes

    def forget_agent(self, pane_id: str, channel_id: int | None) -> None:
        """Release in-memory state of an exited agent."""
        self.selected_agents = {c: p for c, p in self.selected_agents.items() if p != pane_id}
        self.delivery.forget(pane_id)
        self._last_stop.pop(pane_id, None)
        approval = self._approval_locks.get(pane_id)
        if approval is not None and not approval.locked():
            del self._approval_locks[pane_id]
        if channel_id is not None:
            lock = self._channel_locks.get(channel_id)
            if lock is not None and not lock.locked():
                del self._channel_locks[channel_id]
                self._queue_generation.pop(channel_id, None)

    # Lifecycle

    async def setup_hook(self) -> None:
        """Initialize database, register persistent views, and sync slash commands."""
        await self.db.connect()
        pc_sync = await self.db.is_pc_sync_enabled()

        self.add_view(GlobalControlView(self, pc_sync_enabled=pc_sync))
        self.add_view(WorkspaceControlView(self, pc_sync_enabled=pc_sync))
        self.add_view(ArchiveControlView(self))
        self.add_view(ApprovalView(self))

        guild_obj = discord.Object(id=self.config.discord.guild_id)
        self.tree.copy_global_to(guild=guild_obj)
        try:
            await self.tree.sync(guild=guild_obj)
        except discord.HTTPException as exc:
            # Buttons and channel messages still work without slash commands
            logger.error("Could not register slash commands: %s", exc)

    async def on_ready(self) -> None:
        """Start background sync; the loop retries failures on its own."""
        logger.info("Logged in as %s (ID: %s)", self.user, self.user.id if self.user else "?")
        self.sync_service.start()
        self.usage.start()

    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        """Recreate a control card on the next pass when someone deletes it."""
        self.sync_service.forget_card(payload.message_id)

    async def close(self) -> None:
        """Stop background work, disconnect, and close the database last."""
        await self.usage.stop()
        await self.sync_service.stop()
        tasks = [t for t in self._turn_tasks if t is not asyncio.current_task()]
        for task in tasks:
            # Unfinished answers are delivered from the log after the next start
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=5)
        await super().close()
        await self.db.close()

    # Slash commands

    def _register_app_commands(self) -> None:
        @self.tree.command(name="stop", description="Interrupt the agent and clear its queue")
        async def stop_cmd(interaction: discord.Interaction) -> None:
            if not await check_user(self, interaction):
                return
            await interaction.response.defer(ephemeral=True)
            outcome = await self.stop_agent(interaction.channel_id)
            await finish(interaction, outcome, ok=not outcome.startswith("Failed"))

        @self.tree.command(name="close", description="End the agent of this channel on the PC")
        async def close_cmd(interaction: discord.Interaction) -> None:
            if await check_user(self, interaction):
                await self.handle_close_agent(interaction)

        @self.tree.command(name="sync", description="Force an immediate sync with PC Herdr")
        async def sync_cmd(interaction: discord.Interaction) -> None:
            if not await check_user(self, interaction):
                return
            await interaction.response.defer(ephemeral=True)
            result = await self.sync_service.sync_once(force=True)
            await finish(interaction, result.message, ok=result.ok)

        @self.tree.command(name="status", description="Show PC Sync and active agent counts")
        async def status_cmd(interaction: discord.Interaction) -> None:
            if not await check_user(self, interaction):
                return
            pc_sync = await self.db.is_pc_sync_enabled()
            workspaces = await self.db.list_active_workspaces()
            agents = await self.db.list_active_agents()
            await respond(
                interaction,
                f"PC Sync: **{'ON' if pc_sync else 'OFF'}** | "
                f"Workspaces: **{len(workspaces)}** | Agents: **{len(agents)}**",
            )

        @self.tree.error
        async def on_command_error(
            interaction: discord.Interaction, error: app_commands.AppCommandError
        ) -> None:
            await report_error(interaction, error)

    async def stop_agent(self, channel_id: int | None) -> str:
        """Clear queued messages and interrupt the agent. Works even when PC Sync is OFF."""
        agent = await self.db.get_agent_by_channel(channel_id) if channel_id is not None else None
        if agent is None or channel_id is None:
            return "This channel is not an agent channel."
        self._queue_generation[channel_id] = self._queue_generation.get(channel_id, 0) + 1

        now = time.monotonic()
        if now - self._last_stop.get(agent.pane_id, float("-inf")) < STOP_COOLDOWN_SECONDS:
            return "Ctrl+C was just sent. Wait a few seconds before trying again."
        try:
            live = await self.herdr.get_agent(agent.pane_id)
        except HerdrError:
            # Status is unknown, so still try to interrupt
            pass
        else:
            if live is None:
                return "The agent is no longer running."
            if live.agent_status in ("idle", "done"):
                return "The agent is not working. Queued messages were cleared."
        self._last_stop[agent.pane_id] = now
        try:
            await self.herdr.send_keys(agent.pane_id, "ctrl+c")
        except HerdrError as exc:
            self._last_stop.pop(agent.pane_id, None)
            return f"Failed to interrupt agent: {exc}"
        return f"Sent Ctrl+C to `{agent.pane_id}` and cleared queued messages."

    # Channel messages

    async def on_message(self, message: discord.Message) -> None:
        """Forward user messages inside mapped agent channels to Herdr."""
        if message.type is discord.MessageType.pins_add and message.author == self.user:
            # Discord announces every pinned card; keep only the card itself
            try:
                await message.delete()
            except discord.HTTPException:
                logger.warning("Could not delete a pin notice")
            return
        if message.author.bot or not self.config.is_user_allowed(message.author.id):
            return
        channel = message.channel
        if not isinstance(channel, discord.TextChannel):
            return
        agent = await self.db.get_agent_by_channel(channel.id)
        if agent is None:
            return

        prompt_text = message.content.strip()
        if self.user is not None:
            for prefix in (f"<@{self.user.id}>", f"<@!{self.user.id}>"):
                if prompt_text.startswith(prefix):
                    prompt_text = prompt_text[len(prefix):].strip()
                    break
        if prompt_text.lower() == "/stop":
            await channel.send(await self.stop_agent(channel.id))
            return
        if prompt_text.lower() == "/close":
            # Typed as plain text, so the command menu did not run it
            await channel.send("Pick `/close` from the command menu to end this agent.")
            return
        if agent.status != "active":
            await channel.send(
                "This agent has exited. Start a new one from the workspace channel."
            )
            return
        images = [a for a in message.attachments if image_suffix(a)]
        if len(images) < len(message.attachments):
            await channel.send(
                "Only PNG, JPEG, GIF, and WebP images are forwarded to the agent. "
                "Other files were left out."
            )
        if not prompt_text and not images:
            return
        if not await self.db.is_pc_sync_enabled():
            await channel.send(SYNC_OFF_NOTICE)
            return

        task = asyncio.current_task()
        if task is not None:
            self._turn_tasks.add(task)
        try:
            if images:
                paths = await self.attachments.save_images(message.id, images)
                prompt_text = with_images(prompt_text, paths)
            await self._queue_turn(channel, agent.pane_id, prompt_text)
        except AttachmentError as exc:
            await channel.send(f"This message was not sent: {exc}. Please try again.")
        finally:
            if task is not None:
                self._turn_tasks.discard(task)

    async def _queue_turn(self, channel: discord.TextChannel, pane_id: str, prompt_text: str) -> None:
        """Run turns of one channel in order, dropping those cancelled by /stop."""
        generation = self._queue_generation.get(channel.id, 0)
        lock = self._get_channel_lock(channel.id)
        if lock.locked():
            await channel.send("Queued: waiting for the current turn to complete...")
        async with lock:
            await self._execute_agent_turn(channel, pane_id, prompt_text, generation)

    async def _blocked_reason(self, channel_id: int, generation: int) -> str | None:
        """Return why a queued message must not be sent anymore, if any."""
        if self._queue_generation.get(channel_id, 0) != generation:
            return "Cancelled by /stop. This message was not sent."
        if not await self.db.is_pc_sync_enabled():
            return f"{SYNC_OFF_NOTICE} This message was not sent."
        return None

    async def _execute_agent_turn(
        self, channel: discord.TextChannel, pane_id: str, prompt_text: str, generation: int = 0
    ) -> None:
        reason = await self._blocked_reason(channel.id, generation)
        if reason:
            await channel.send(reason)
            return

        status_msg = await channel.send("Working...")
        self._active_panes.add(pane_id)
        try:
            outcome = await self._run_turn(channel, status_msg, pane_id, prompt_text, generation)
        except HerdrError as exc:
            outcome = f"Herdr error ({exc.code}): {str(exc)[:1500]}"
        except discord.HTTPException:
            logger.exception("Could not deliver the response of %s", pane_id)
            outcome = "The response could not be posted to Discord. It will be retried."
        except Exception:
            logger.exception("Agent turn failed for %s", pane_id)
            outcome = "Unexpected bridge error. See the bridge log."
        finally:
            self._active_panes.discard(pane_id)

        try:
            if outcome is None:
                await status_msg.delete()
            else:
                await status_msg.edit(content=outcome)
        except discord.HTTPException:
            logger.warning("Could not update the status message for %s", pane_id)

    async def _run_turn(
        self,
        channel: discord.TextChannel,
        status_msg: discord.Message,
        pane_id: str,
        prompt_text: str,
        generation: int,
    ) -> str | None:
        """Send one prompt and deliver its answer. Return a final status text, or None."""
        timeout_ms = self.config.herdr.prompt_timeout_ms

        async def get_channel() -> discord.TextChannel:
            return channel

        live = await self.herdr.get_agent(pane_id)
        if live is not None and live.agent_status == "working":
            # A prompt sent now could be answered by the completion of the PC's own turn
            await status_msg.edit(content="Waiting for the turn already running on the PC...")
            try:
                await self.herdr.wait_agent(
                    pane_id, until=["idle", "done", "blocked"], timeout_ms=timeout_ms
                )
            except HerdrError as exc:
                if exc.code == "timeout":
                    return "The agent is still busy on the PC. This message was not sent."
                raise
            reason = await self._blocked_reason(channel.id, generation)
            if reason:
                return reason
            await status_msg.edit(content="Working...")
            live = await self.herdr.get_agent(pane_id)
        if live is None:
            return "The agent is no longer running. This message was not sent."
        if live.agent_status == "blocked":
            await self.delivery.send_approval_card(live, get_channel)
            return "The agent is waiting for approval. This message was not sent."

        # Flush answers from the PC first so that the cursor starts at this prompt
        await self.delivery.deliver(pane_id, live.agent, live.session_id, get_channel)
        self.delivery.expect_response(
            pane_id, await self.herdr.read_agent(pane_id, source="recent-unwrapped", lines=200)
        )

        try:
            settled = await self.herdr.prompt_agent(
                pane_id, prompt_text, wait=True, timeout_ms=timeout_ms
            )
        except HerdrError as exc:
            if exc.code == "timeout":
                return "Still running. The answer will be posted here when it is finished."
            self.delivery.cancel_expected(pane_id)
            if exc.code == "agent_blocked":
                blocked = await self.herdr.get_agent(pane_id)
                if blocked is not None and blocked.agent_status == "blocked":
                    await self.delivery.send_approval_card(blocked, get_channel)
                return "The agent is waiting for approval. This message was not sent."
            if exc.code == "agent_prompt_stalled":
                return "The message was sent, but the agent did not start working on it."
            raise

        if settled is None or settled.session_id is None:
            settled = await self.herdr.get_agent(pane_id) or settled
        if settled is None:
            return "The agent exited before answering."
        if settled.agent_status == "blocked":
            await self.delivery.send_approval_card(settled, get_channel)
            return "The agent is waiting for approval. The answer will follow afterwards."
        return await self._deliver_answer(settled, channel)

    async def _deliver_answer(self, agent: AgentInfo, channel: discord.TextChannel) -> str | None:
        async def get_channel() -> discord.TextChannel:
            return channel

        delivered = await self.delivery.deliver(
            agent.pane_id, agent.agent, agent.session_id, get_channel, attempts=5
        )
        return None if delivered else "Finished. No response text was captured."

    # Control card actions

    async def handle_toggle_sync(self, interaction: discord.Interaction) -> None:
        """Flip PC Sync relative to what the tapped card shows, then redraw the cards."""
        shown = displayed_sync_state(interaction)
        await interaction.response.defer()
        async with self._toggle_lock:
            current = await self.db.is_pc_sync_enabled()
            # A double tap sees the same card twice and therefore toggles only once
            target = not (current if shown is None else shown)
            if target != current:
                await self.db.set_pc_sync_enabled(target)
        if target:
            result = await self.sync_service.sync_once(force=True)
        else:
            result = await self.sync_service.refresh_control_cards()
        if not result.ok:
            await respond(
                interaction,
                f"PC Sync is now **{'ON' if target else 'OFF'}**.{result.suffix}",
                keep=True,
            )

    async def handle_spawn_agent(self, interaction: discord.Interaction, kind: str) -> None:
        """Split a pane in the workspace and launch a new Claude or Agy agent."""
        ws = (
            await self.db.get_workspace_by_channel(interaction.channel_id)
            if interaction.channel_id is not None
            else None
        )
        if ws is None:
            await respond(interaction, "This channel is not mapped to a Herdr workspace.")
            return
        if not await check_write(self, interaction):
            return

        await show_progress(interaction)
        try:
            async with self._spawn_lock:
                started = await self._spawn_agent(ws.workspace_id, kind)
        except HerdrError as exc:
            await finish(interaction, f"Failed to start {kind} agent: {exc}", ok=False)
            return
        result = await self.sync_service.sync_once(force=True)
        await finish(interaction, f"{started}{result.suffix}", ok=result.ok)

    async def _spawn_agent(self, workspace_id: str, kind: str) -> str:
        """Start an agent in a new pane, removing that pane again if the start fails."""
        panes = await self.herdr.list_panes(workspace_id=workspace_id)
        if not panes:
            raise HerdrError(f"No panes found in workspace {workspace_id}", code="no_panes")
        base = panes[0]
        cwd = base.foreground_cwd or base.cwd
        if not cwd or not self.config.is_path_allowed(cwd):
            raise HerdrError(
                f"Workspace directory is outside allowed_root_dirs: {cwd}", code="path_denied"
            )

        used = {a.name for a in await self.herdr.list_agents() if a.name}
        index = 1
        while f"{kind}-{index}" in used:
            index += 1
        name = f"{kind}-{index}"

        pane_id = await self.herdr.split_pane(base.pane_id, direction="right", cwd=cwd)
        try:
            await self.herdr.start_agent(
                name=name,
                kind=kind,
                pane_id=pane_id,
                agent_args=self.config.herdr.default_agent_args.get(kind, []),
                timeout_ms=self.config.herdr.agent_start_timeout_ms,
            )
        except HerdrError as exc:
            if exc.code == "agent_not_ready":
                # The agent runs but shows a startup dialog; sync posts an approval card
                return f"Started `{name}` on pane `{pane_id}`. It is waiting for input."
            try:
                await self.herdr.close_pane(pane_id)
            except HerdrError as cleanup_exc:
                logger.warning("Could not close pane %s: %s", pane_id, cleanup_exc)
            raise
        return f"Started `{name}` ({kind}) on pane `{pane_id}`."

    async def handle_close_workspace(self, interaction: discord.Interaction) -> None:
        """Ask for confirmation before closing the workspace of this channel."""
        ws = (
            await self.db.get_workspace_by_channel(interaction.channel_id)
            if interaction.channel_id is not None
            else None
        )
        if ws is None or ws.status != "active":
            await respond(interaction, "This channel is not mapped to an open Herdr workspace.")
            return
        if not await check_write(self, interaction):
            return
        agents = await self.db.list_active_agents(ws.workspace_id)
        busy = sum(1 for a in agents if a.last_status in ("working", "blocked"))
        await interaction.response.send_message(
            f"Close workspace `{ws.label}`? This ends **{len(agents)}** agent(s) on the PC, "
            f"**{busy}** of them still busy.",
            view=ConfirmCloseView(self, ws.workspace_id, ws.label),
            ephemeral=True,
        )

    async def close_workspace_confirmed(
        self, interaction: discord.Interaction, workspace_id: str, label: str
    ) -> None:
        """Close the workspace after the user confirmed it."""
        if not await check_write(self, interaction):
            return
        await interaction.response.edit_message(content=f"Closing `{label}`...", view=None)
        try:
            await self.herdr.close_workspace(workspace_id)
        except HerdrError as exc:
            await finish(interaction, f"Failed to close workspace: {exc}", ok=False)
            return
        self.sync_service.confirm_closed(workspace_id)
        result = await self.sync_service.sync_once(force=True)
        await finish(interaction, f"Closed workspace `{label}`.{result.suffix}", ok=result.ok)

    async def handle_close_agent(self, interaction: discord.Interaction) -> None:
        """Ask for confirmation before ending the agent of this channel."""
        agent = (
            await self.db.get_agent_by_channel(interaction.channel_id)
            if interaction.channel_id is not None
            else None
        )
        if agent is None:
            await respond(interaction, "This channel is not an agent channel.")
            return
        await self._confirm_close_agent(interaction, agent)

    async def handle_select_agent(self, interaction: discord.Interaction, pane_id: str) -> None:
        """Remember the menu choice, because the button press does not carry it."""
        channel_id = interaction.channel_id
        ws = await self.db.get_workspace_by_channel(channel_id) if channel_id is not None else None
        if ws is None or channel_id is None:
            await respond(interaction, "This channel is not mapped to a Herdr workspace.")
            return
        self.selected_agents[channel_id] = pane_id
        agents = await self.db.list_active_agents(ws.workspace_id)
        # The card itself shows the choice, so it survives later redraws
        await interaction.response.edit_message(
            view=WorkspaceControlView(self, agents=agents, selected=pane_id)
        )

    async def handle_close_selected_agent(self, interaction: discord.Interaction) -> None:
        """Ask for confirmation before ending the agent chosen on the workspace card."""
        pane_id = self.selected_agents.get(interaction.channel_id or 0)
        agent = await self.db.get_agent(pane_id) if pane_id is not None else None
        if agent is None:
            await respond(interaction, "Select an agent in the menu first.")
            return
        await self._confirm_close_agent(interaction, agent)

    # Archive actions change only Discord, so they also work while PC Sync is OFF

    async def handle_select_archived(
        self, interaction: discord.Interaction, channel_ids: set[int]
    ) -> None:
        """Remember the archive menu choice and show it on the card."""
        self.selected_archived = channel_ids
        await interaction.response.edit_message(
            view=ArchiveControlView(
                self, archived=await self.sync_service.list_archived(), selected=channel_ids
            )
        )

    async def handle_delete_archived(self, interaction: discord.Interaction) -> None:
        """Ask for confirmation before deleting the chosen archived channels."""
        chosen = [
            a
            for a in await self.sync_service.list_archived()
            if a.channel_id in self.selected_archived
        ]
        if not chosen:
            await respond(interaction, "Select archived channels in the menu first.")
            return
        names = "\n".join(f"- #{a.name} ({a.archived_at})" for a in chosen)
        await interaction.response.send_message(
            f"Delete **{len(chosen)}** archived channel(s)? "
            f"Their conversations cannot be restored.\n{names}"[:2000],
            view=ConfirmDeleteArchivedView(self, {a.channel_id for a in chosen}),
            ephemeral=True,
        )

    async def delete_archived_confirmed(
        self, interaction: discord.Interaction, channel_ids: set[int]
    ) -> None:
        """Delete the archived channels after the user confirmed it."""
        await interaction.response.edit_message(content="Deleting...", view=None)
        deleted, result = await self.sync_service.delete_archived(channel_ids)
        self.selected_archived -= channel_ids
        result.errors += (await self.sync_service.refresh_control_cards()).errors
        await finish(
            interaction, f"Deleted {deleted} archived channel(s).{result.suffix}", ok=result.ok
        )

    async def _confirm_close_agent(
        self, interaction: discord.Interaction, agent: AgentRecord
    ) -> None:
        if agent.status != "active":
            await respond(interaction, "This agent has already exited.")
            return
        if not await check_write(self, interaction):
            return
        state = (
            f"It is **{agent.last_status}** and unfinished work will be lost."
            if agent.last_status in ("working", "blocked")
            else f"It is {agent.last_status}."
        )
        await interaction.response.send_message(
            f"End `{agent.name or agent.agent_kind}` (`{agent.pane_id}`) on the PC? {state} "
            "Its pane is closed and its channel moves to the archive.",
            view=ConfirmCloseAgentView(self, agent.pane_id),
            ephemeral=True,
        )

    async def close_agent_confirmed(self, interaction: discord.Interaction, pane_id: str) -> None:
        """Close the pane of one agent after the user confirmed it."""
        if not await check_write(self, interaction):
            return
        await interaction.response.edit_message(content=f"Ending `{pane_id}`...", view=None)
        try:
            live = await self.herdr.get_agent(pane_id)
            if live is None:
                await finish(interaction, "The agent is no longer running.")
                return
            await self._close_agent_pane(live)
        except HerdrError as exc:
            await finish(interaction, f"Failed to end the agent: {exc}", ok=False)
            return
        record = await self.db.get_agent(pane_id)
        if record is not None and record.discord_channel_id is not None:
            channel_id = record.discord_channel_id
            # Messages still waiting for this agent must not be sent
            self._queue_generation[channel_id] = self._queue_generation.get(channel_id, 0) + 1
        self.sync_service.confirm_closed(pane_id)
        result = await self.sync_service.sync_once(force=True)
        await finish(interaction, f"Ended `{pane_id}`.{result.suffix}", ok=result.ok)

    async def _close_agent_pane(self, agent: AgentInfo) -> None:
        """Close a pane, leaving an empty shell when it is the last one of its workspace."""
        spare: str | None = None
        cwd = agent.foreground_cwd or agent.cwd
        # Without another pane the whole workspace could close along with the agent
        if len(await self.herdr.list_panes(workspace_id=agent.workspace_id)) <= 1:
            if not cwd:
                raise HerdrError("Directory of the last pane is unknown", code="no_cwd")
            spare = await self.herdr.split_pane(agent.pane_id, direction="right", cwd=cwd)
        try:
            await self.herdr.close_pane(agent.pane_id)
        except HerdrError:
            if spare is not None:
                try:
                    await self.herdr.close_pane(spare)
                except HerdrError as exc:
                    logger.warning("Could not close pane %s: %s", spare, exc)
            raise
