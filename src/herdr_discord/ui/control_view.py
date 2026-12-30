"""Persistent Discord control views for global dashboard and workspace channels."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

import discord

from herdr_discord.herdr_client import HerdrError
from herdr_discord.ui.common import (
    NOTICE_SECONDS,
    AuthorizedModal,
    AuthorizedView,
    check_write,
    finish,
    respond,
    show_progress,
)

if TYPE_CHECKING:
    from herdr_discord.bot import HerdrDiscordBot
    from herdr_discord.db import AgentRecord
    from herdr_discord.usage import UsageReading

STATUS_ICONS = {
    "working": "\N{LARGE YELLOW CIRCLE}",
    "blocked": "\N{LARGE RED CIRCLE}",
    "idle": "\N{LARGE GREEN CIRCLE}",
    "done": "\N{LARGE GREEN CIRCLE}",
}
# Keeps the list below the 1024 character limit of an embed field
MAX_LISTED_AGENTS = 15
# Discord allows at most this many options in one menu
MAX_SELECT_OPTIONS = 25


def _usage_text(reading: UsageReading | None) -> str:
    if reading is None:
        return "No reading yet"
    lines = [
        f"{w.label}: **{w.remaining_percent}%** left"
        + (f", resets <t:{w.resets_at}:R>" if w.resets_at else "")
        for w in reading.windows
    ]
    return "\n".join([*lines, f"Updated <t:{reading.updated_at}:R>"])[:1024]


def build_global_control_embed(
    pc_sync_enabled: bool,
    workspace_count: int,
    agent_count: int,
    exposed_channels: int = 0,
    usage: dict[str, UsageReading | None] | None = None,
) -> discord.Embed:
    """Build the #control-panel dashboard embed."""
    color = discord.Color.green() if pc_sync_enabled else discord.Color.red()
    status_label = "ON (Active)" if pc_sync_enabled else "OFF (Paused / Locked)"
    embed = discord.Embed(
        title="Herdr Remote Hub - Control Panel",
        description="Manage PC Herdr workspaces and AI coding agents from Discord.",
        color=color,
    )
    embed.add_field(name="PC Sync", value=status_label, inline=True)
    embed.add_field(name="Workspaces", value=str(workspace_count), inline=True)
    embed.add_field(name="Active Agents", value=str(agent_count), inline=True)
    for name, reading in (usage or {}).items():
        embed.add_field(name=f"{name} Usage", value=_usage_text(reading), inline=False)
    if exposed_channels:
        embed.add_field(
            name="Privacy Warning",
            value=(
                f"{exposed_channels} bridge channel(s) can be read by everyone in this server. "
                "Deny View Channel for the everyone role."
            ),
            inline=False,
        )
    return embed


def displayed_sync_state(interaction: discord.Interaction) -> bool | None:
    """Return the PC Sync state shown on the card the user tapped, if readable."""
    if interaction.message is None:
        return None
    for row in interaction.message.components:
        for item in getattr(row, "children", []):
            if (getattr(item, "custom_id", None) or "").endswith(":toggle_sync"):
                return (item.label or "").endswith("ON")
    return None


async def create_workspace(
    bot: HerdrDiscordBot, interaction: discord.Interaction, label: str, raw_path: str
) -> None:
    """Validate the path, create the workspace, and report the outcome."""
    if not await check_write(bot, interaction):
        return
    try:
        cwd = str(bot.config.resolve_workspace_dir(raw_path))
    except ValueError as exc:
        await respond(interaction, f"{exc} (`{raw_path}`)", keep=True)
        return

    await show_progress(interaction)
    try:
        await bot.herdr.create_workspace(label=label, cwd=cwd, focus=False)
    except HerdrError as exc:
        await finish(interaction, f"Failed to create workspace: {exc}", ok=False)
        return
    result = await bot.sync_service.sync_once(force=True)
    await finish(
        interaction, f"Created workspace `{label}` at `{cwd}`.{result.suffix}", ok=result.ok
    )


@dataclass(frozen=True, slots=True)
class ArchivedChannel:
    """One bridge channel in the archive category."""

    channel_id: int
    name: str
    archived_at: str


def _agent_line(agent: AgentRecord) -> str:
    icon = STATUS_ICONS.get(agent.last_status, "\N{MEDIUM WHITE CIRCLE}")
    target = f"<#{agent.discord_channel_id}>" if agent.discord_channel_id else f"`{agent.pane_id}`"
    status = "waiting for approval" if agent.last_status == "blocked" else agent.last_status
    return f"{icon} {target} {status}"


def build_workspace_control_embed(
    workspace_id: str,
    label: str,
    pc_sync_enabled: bool,
    agents: list[AgentRecord],
) -> discord.Embed:
    """Build the pinned control card embed for a workspace channel."""
    color = discord.Color.blurple() if pc_sync_enabled else discord.Color.red()
    sync_label = "ON" if pc_sync_enabled else "OFF (Locked)"
    embed = discord.Embed(
        title=f"Workspace: {label}",
        description=f"Herdr ID: `{workspace_id}` | PC Sync: **{sync_label}** | Agents: **{len(agents)}**",
        color=color,
    )
    if agents:
        lines = [_agent_line(a) for a in agents[:MAX_LISTED_AGENTS]]
        if len(agents) > MAX_LISTED_AGENTS:
            lines.append(f"... and {len(agents) - MAX_LISTED_AGENTS} more")
        embed.add_field(name="Agents", value="\n".join(lines), inline=False)
    embed.set_footer(text=f"workspace_id: {workspace_id}")
    return embed


class NewWorkspaceModal(AuthorizedModal, title="Create Herdr Workspace"):
    """Modal dialog for creating a new workspace with label and cwd."""

    label_input: discord.ui.TextInput[NewWorkspaceModal] = discord.ui.TextInput(
        label="Workspace Label",
        placeholder="my_project",
        required=True,
        max_length=50,
    )
    cwd_input: discord.ui.TextInput[NewWorkspaceModal] = discord.ui.TextInput(
        label="Working Directory (cwd)",
        placeholder="~/work/my_project",
        required=True,
        max_length=300,
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        label = self.label_input.value.strip()
        if not label:
            await respond(interaction, "Workspace label is required.")
            return
        await create_workspace(self.bot, interaction, label, self.cwd_input.value)


async def open_new_workspace_modal(bot: HerdrDiscordBot, interaction: discord.Interaction) -> None:
    """Open the workspace form unless PC Sync is OFF."""
    if await check_write(bot, interaction):
        await interaction.response.send_modal(NewWorkspaceModal(bot))


class GlobalControlView(AuthorizedView):
    """Persistent control view for #control-panel."""

    def __init__(self, bot: HerdrDiscordBot, pc_sync_enabled: bool = True) -> None:
        super().__init__(bot)
        self._configure_sync_button(pc_sync_enabled)
        self._populate_presets()

    def _configure_sync_button(self, enabled: bool) -> None:
        self.toggle_sync_btn.label = "PC Sync: ON" if enabled else "PC Sync: OFF"
        self.toggle_sync_btn.style = (
            discord.ButtonStyle.success if enabled else discord.ButtonStyle.danger
        )

    def _populate_presets(self) -> None:
        presets = self.bot.config.discover_workspace_presets(limit=25)
        if not presets:
            self.preset_select.disabled = True
            self.preset_select.options = [
                discord.SelectOption(label="No presets found", value="__none__")
            ]
            return
        self.preset_select.disabled = False
        self.preset_select.options = [
            discord.SelectOption(
                label=(p.label.strip() or "workspace")[:100],
                description=p.cwd if len(p.cwd) <= 100 else f"...{p.cwd[-97:]}",
                value=p.key,
            )
            for p in presets
        ]

    @discord.ui.button(
        label="PC Sync: ON",
        style=discord.ButtonStyle.success,
        custom_id="herdr:global:toggle_sync",
        row=0,
    )
    async def toggle_sync_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button[GlobalControlView]
    ) -> None:
        await self.bot.handle_toggle_sync(interaction)

    @discord.ui.button(
        label="+ New Workspace",
        style=discord.ButtonStyle.primary,
        custom_id="herdr:global:new_ws",
        row=0,
    )
    async def new_ws_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button[GlobalControlView]
    ) -> None:
        await open_new_workspace_modal(self.bot, interaction)

    @discord.ui.button(
        label="Refresh",
        style=discord.ButtonStyle.secondary,
        custom_id="herdr:global:refresh",
        row=0,
    )
    async def refresh_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button[GlobalControlView]
    ) -> None:
        await show_progress(interaction)
        result = await self.bot.sync_service.sync_once(force=True)
        await finish(interaction, result.message, ok=result.ok)

    @discord.ui.select(
        placeholder="Quick-create workspace from folder preset...",
        custom_id="herdr:global:preset_select",
        min_values=1,
        max_values=1,
        row=1,
    )
    async def preset_select(
        self, interaction: discord.Interaction, select: discord.ui.Select[GlobalControlView]
    ) -> None:
        key = select.values[0]
        if key == "__none__":
            await respond(interaction, "No presets available.")
            return
        preset = self.bot.config.find_preset(key)
        if preset is None:
            await respond(interaction, "This preset no longer exists. Tap Refresh and try again.")
            return
        await create_workspace(
            self.bot, interaction, preset.label.strip() or "workspace", preset.cwd
        )


def build_archive_control_embed(count: int) -> discord.Embed:
    """Build the pinned control card embed for the archive channel."""
    text = f"Archived channels: **{count}**\nDeleting a channel removes its conversation for good."
    if count > MAX_SELECT_OPTIONS:
        text += f"\nThe menu lists the newest {MAX_SELECT_OPTIONS}."
    return discord.Embed(title="Archive", description=text, color=discord.Color.light_grey())


class ArchiveControlView(AuthorizedView):
    """Persistent control view pinned in the archive channel."""

    def __init__(
        self,
        bot: HerdrDiscordBot,
        archived: Sequence[ArchivedChannel] = (),
        selected: Collection[int] = (),
    ) -> None:
        super().__init__(bot)
        self._populate_archive(archived, selected)

    def _populate_archive(
        self, archived: Sequence[ArchivedChannel], selected: Collection[int]
    ) -> None:
        shown = archived[:MAX_SELECT_OPTIONS]
        self.archive_select.disabled = self.delete_archived_btn.disabled = not shown
        self.archive_select.max_values = max(1, len(shown))
        self.archive_select.options = [
            discord.SelectOption(
                label=f"#{a.name}"[:100],
                description=f"Archived {a.archived_at}",
                value=str(a.channel_id),
                default=a.channel_id in selected,
            )
            for a in shown
        ] or [discord.SelectOption(label="Archive is empty", value="__none__")]

    @discord.ui.select(
        placeholder="Select archived channels to delete...",
        custom_id="herdr:archive:select",
        min_values=1,
        max_values=1,
        row=0,
    )
    async def archive_select(
        self, interaction: discord.Interaction, select: discord.ui.Select[ArchiveControlView]
    ) -> None:
        await self.bot.handle_select_archived(
            interaction, {int(v) for v in select.values if v.isdigit()}
        )

    @discord.ui.button(
        label="Delete Selected",
        style=discord.ButtonStyle.danger,
        custom_id="herdr:archive:delete",
        row=1,
    )
    async def delete_archived_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button[ArchiveControlView]
    ) -> None:
        await self.bot.handle_delete_archived(interaction)


class WorkspaceControlView(AuthorizedView):
    """Persistent control view pinned inside each workspace channel."""

    def __init__(
        self,
        bot: HerdrDiscordBot,
        pc_sync_enabled: bool = True,
        closed: bool = False,
        agents: Sequence[AgentRecord] = (),
        selected: str | None = None,
    ) -> None:
        super().__init__(bot)
        self._populate_agents(agents, selected)
        if closed:
            for item in self.children:
                if isinstance(item, (discord.ui.Button, discord.ui.Select)):
                    item.disabled = True

    def _populate_agents(self, agents: Sequence[AgentRecord], selected: str | None) -> None:
        self.agent_select.disabled = self.close_agent_btn.disabled = not agents
        # States are left out: a changed menu would reset a selection in progress
        self.agent_select.options = [
            discord.SelectOption(
                label=(a.name or f"{a.agent_kind}-{a.pane_id.replace(':', '-')}")[:100],
                description=f"{a.agent_kind} in pane {a.pane_id}"[:100],
                value=a.pane_id,
                default=a.pane_id == selected,
            )
            for a in agents[:MAX_SELECT_OPTIONS]
        ] or [discord.SelectOption(label="No agents", value="__none__")]

    @discord.ui.button(
        label="+ Claude",
        style=discord.ButtonStyle.primary,
        custom_id="herdr:ws:add_claude",
        row=0,
    )
    async def add_claude_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button[WorkspaceControlView]
    ) -> None:
        await self.bot.handle_spawn_agent(interaction, "claude")

    @discord.ui.button(
        label="+ Agy",
        style=discord.ButtonStyle.primary,
        custom_id="herdr:ws:add_agy",
        row=0,
    )
    async def add_agy_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button[WorkspaceControlView]
    ) -> None:
        await self.bot.handle_spawn_agent(interaction, "agy")

    @discord.ui.button(
        label="+ New Workspace",
        style=discord.ButtonStyle.secondary,
        custom_id="herdr:ws:new_ws",
        row=0,
    )
    async def new_ws_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button[WorkspaceControlView]
    ) -> None:
        await open_new_workspace_modal(self.bot, interaction)

    @discord.ui.select(
        placeholder="Select an agent to close...",
        custom_id="herdr:ws:agent_select",
        min_values=1,
        max_values=1,
        row=1,
    )
    async def agent_select(
        self, interaction: discord.Interaction, select: discord.ui.Select[WorkspaceControlView]
    ) -> None:
        await self.bot.handle_select_agent(interaction, select.values[0])

    @discord.ui.button(
        label="Close Agent",
        style=discord.ButtonStyle.danger,
        custom_id="herdr:ws:close_agent",
        row=2,
    )
    async def close_agent_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button[WorkspaceControlView]
    ) -> None:
        await self.bot.handle_close_selected_agent(interaction)

    @discord.ui.button(
        label="Close WS",
        style=discord.ButtonStyle.danger,
        custom_id="herdr:ws:close_ws",
        row=2,
    )
    async def close_ws_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button[WorkspaceControlView]
    ) -> None:
        await self.bot.handle_close_workspace(interaction)


class ConfirmCloseView(AuthorizedView):
    """Short-lived ephemeral confirmation before closing a workspace."""

    def __init__(self, bot: HerdrDiscordBot, workspace_id: str, label: str) -> None:
        super().__init__(bot, timeout=60)
        self.workspace_id = workspace_id
        self.label = label

    @discord.ui.button(label="Yes, close it", style=discord.ButtonStyle.danger)
    async def confirm_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button[ConfirmCloseView]
    ) -> None:
        self.stop()
        await self.bot.close_workspace_confirmed(interaction, self.workspace_id, self.label)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button[ConfirmCloseView]
    ) -> None:
        self.stop()
        await interaction.response.edit_message(
            content="Close cancelled.", view=None, delete_after=NOTICE_SECONDS
        )


class ConfirmCloseAgentView(AuthorizedView):
    """Short-lived ephemeral confirmation before ending one agent."""

    def __init__(self, bot: HerdrDiscordBot, pane_id: str) -> None:
        super().__init__(bot, timeout=60)
        self.pane_id = pane_id

    @discord.ui.button(label="Yes, end it", style=discord.ButtonStyle.danger)
    async def confirm_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button[ConfirmCloseAgentView]
    ) -> None:
        self.stop()
        await self.bot.close_agent_confirmed(interaction, self.pane_id)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button[ConfirmCloseAgentView]
    ) -> None:
        self.stop()
        await interaction.response.edit_message(
            content="Close cancelled.", view=None, delete_after=NOTICE_SECONDS
        )


class ConfirmDeleteArchivedView(AuthorizedView):
    """Short-lived ephemeral confirmation before deleting archived channels."""

    def __init__(self, bot: HerdrDiscordBot, channel_ids: set[int]) -> None:
        super().__init__(bot, timeout=60)
        self.channel_ids = channel_ids

    @discord.ui.button(label="Yes, delete permanently", style=discord.ButtonStyle.danger)
    async def confirm_btn(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button[ConfirmDeleteArchivedView],
    ) -> None:
        self.stop()
        await self.bot.delete_archived_confirmed(interaction, self.channel_ids)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel_btn(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button[ConfirmDeleteArchivedView],
    ) -> None:
        self.stop()
        await interaction.response.edit_message(
            content="Delete cancelled.", view=None, delete_after=NOTICE_SECONDS
        )
