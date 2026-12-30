"""Persistent Discord approval view for blocked Herdr agent states."""

from __future__ import annotations

import asyncio
import re
import time
from typing import TYPE_CHECKING

import discord

from herdr_discord.herdr_client import AgentInfo, HerdrError
from herdr_discord.ui.common import AuthorizedModal, AuthorizedView, check_write, respond

if TYPE_CHECKING:
    from herdr_discord.bot import HerdrDiscordBot

_FOOTER_RE = re.compile(r"^pane_id: (\S+) \| seq: (\d+)$")
_MAX_SCREEN_LEN = 1800

# How long to watch for the agent to leave the blocked state after sending input
SETTLE_ATTEMPTS = 6
SETTLE_DELAY_SECONDS = 0.5


def _screen_block(screen_text: str) -> str:
    # Zero-width spaces keep backticks on screen from closing the code block
    safe = screen_text.strip().replace("```", "`\u200b`\u200b`")
    return f"```text\n{safe[-_MAX_SCREEN_LEN:] or '(no visible output)'}\n```"


def build_approval_embed(
    pane_id: str, agent_kind: str, screen_text: str, state_seq: int = 0
) -> discord.Embed:
    """Build an orange approval embed displaying the blocked terminal prompt."""
    embed = discord.Embed(
        title=f"Approval Required ({agent_kind})",
        description=_screen_block(screen_text),
        color=discord.Color.orange(),
    )
    embed.set_footer(text=f"pane_id: {pane_id} | seq: {state_seq}")
    return embed


def parse_approval_target(message: discord.Message | None) -> tuple[str, int] | None:
    """Read the pane ID and blocked-state sequence that a card was created for."""
    if message is None or not message.embeds:
        return None
    match = _FOOTER_RE.match(message.embeds[0].footer.text or "")
    return (match.group(1), int(match.group(2))) if match else None


async def _close_card(
    bot: HerdrDiscordBot,
    message: discord.Message,
    title: str,
    status: str,
    color: discord.Color,
) -> None:
    """Disable every button and show the final status on the card."""
    embed = message.embeds[0].copy() if message.embeds else discord.Embed()
    embed.title = title
    embed.color = color
    embed.clear_fields()
    embed.add_field(name="Status", value=status, inline=False)
    view = ApprovalView(bot, disabled=True)
    # A stopped view is rendered but not registered for dispatch
    view.stop()
    try:
        await message.edit(embed=embed, view=view)
    except discord.HTTPException:
        # The input was already handled; a stale card is still guarded by its sequence
        pass


async def _wait_until_unblocked(
    bot: HerdrDiscordBot, pane_id: str, seq: int
) -> AgentInfo | None:
    """Return the agent if it is still blocked on the same prompt, otherwise None."""
    live: AgentInfo | None = None
    for _ in range(SETTLE_ATTEMPTS):
        await asyncio.sleep(SETTLE_DELAY_SECONDS)
        live = await bot.herdr.get_agent(pane_id)
        if live is None or live.agent_status != "blocked" or live.state_change_seq != seq:
            return None
    return live


async def submit_approval(
    bot: HerdrDiscordBot,
    interaction: discord.Interaction,
    action: str,
    keys: tuple[str, ...] = (),
    text: str | None = None,
) -> None:
    """Send input to a blocked agent, only if the card still matches its prompt."""
    message = interaction.message
    target = parse_approval_target(message)
    if message is None or target is None:
        await respond(interaction, "This card is outdated. Use the newest approval card.")
        return
    if not await check_write(bot, interaction):
        return
    pane_id, seq = target

    # Reject instead of queueing: a second tap must never answer the next question
    lock = bot.approval_lock(pane_id)
    if lock.locked():
        await respond(interaction, "Another approval action is already in progress.")
        return

    async with lock:
        await interaction.response.defer(ephemeral=True)
        try:
            live = await bot.herdr.get_agent(pane_id)
            if live is None or live.agent_status != "blocked" or live.state_change_seq != seq:
                await _close_card(
                    bot,
                    message,
                    "Approval Expired",
                    "The agent is no longer waiting on this prompt. Nothing was sent.",
                    discord.Color.light_grey(),
                )
                await respond(interaction, "This prompt is no longer active. Nothing was sent.")
                return

            if text is not None:
                await bot.herdr.send_text(pane_id, text)
            if keys:
                await bot.herdr.send_keys(pane_id, *keys)
        except HerdrError as exc:
            await respond(interaction, f"{action} failed: {exc}", keep=True)
            return

        try:
            still_blocked = await _wait_until_unblocked(bot, pane_id, seq)
            screen = (
                await bot.herdr.read_agent(pane_id, source="visible", lines=40)
                if still_blocked
                else ""
            )
        except HerdrError as exc:
            await respond(
                interaction, f"{action} was sent, but its result is unknown: {exc}", keep=True
            )
            return

        if still_blocked is not None:
            # The same dialog is open, for example a choice that needs Enter to confirm
            embed = build_approval_embed(pane_id, still_blocked.agent, screen, seq)
            embed.add_field(
                name="Status", value=f"{action} sent. Still waiting for input.", inline=False
            )
            await message.edit(embed=embed, view=ApprovalView(bot))
            await respond(interaction, f"{action} sent, but the agent is still waiting.")
            return

        await _close_card(
            bot,
            message,
            "Approval Resolved",
            f"{action} by <@{interaction.user.id}> at <t:{int(time.time())}:f>",
            discord.Color.green(),
        )
        await respond(interaction, f"{action} sent to `{pane_id}`.")


class CustomInputModal(AuthorizedModal, title="Send Text to Agent"):
    """Modal for typing a free-form answer to a blocked agent."""

    text_input: discord.ui.TextInput[CustomInputModal] = discord.ui.TextInput(
        label="Text (Enter is added) or a single digit",
        placeholder="e.g. yes, use the second approach",
        required=True,
        max_length=1000,
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        value = self.text_input.value.strip()
        if not value:
            await respond(interaction, "Nothing to send.")
            return
        if len(value) == 1 and value.isascii() and value.isdigit():
            # Menus react to the digit itself; an extra Enter could answer the next prompt
            await submit_approval(self.bot, interaction, f"Choice {value}", keys=(value,))
            return
        await submit_approval(self.bot, interaction, "Text", keys=("enter",), text=value)


class ApprovalView(AuthorizedView):
    """Persistent approval buttons for blocked agent prompts."""

    def __init__(self, bot: HerdrDiscordBot, disabled: bool = False) -> None:
        super().__init__(bot)
        if disabled:
            for item in self.children:
                if isinstance(item, discord.ui.Button):
                    item.disabled = True

    @discord.ui.button(label="1", custom_id="herdr:approval:key1", row=0)
    async def choice1_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button[ApprovalView]
    ) -> None:
        await submit_approval(self.bot, interaction, "Choice 1", keys=("1",))

    @discord.ui.button(label="2", custom_id="herdr:approval:key2", row=0)
    async def choice2_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button[ApprovalView]
    ) -> None:
        await submit_approval(self.bot, interaction, "Choice 2", keys=("2",))

    @discord.ui.button(label="3", custom_id="herdr:approval:key3", row=0)
    async def choice3_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button[ApprovalView]
    ) -> None:
        await submit_approval(self.bot, interaction, "Choice 3", keys=("3",))

    @discord.ui.button(label="Esc", custom_id="herdr:approval:esc", row=0)
    async def esc_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button[ApprovalView]
    ) -> None:
        await submit_approval(self.bot, interaction, "Esc", keys=("esc",))

    @discord.ui.button(
        label="Approve (Enter)",
        style=discord.ButtonStyle.success,
        custom_id="herdr:approval:approve",
        row=1,
    )
    async def approve_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button[ApprovalView]
    ) -> None:
        await submit_approval(self.bot, interaction, "Approve (Enter)", keys=("enter",))

    @discord.ui.button(
        label="Reject",
        style=discord.ButtonStyle.danger,
        custom_id="herdr:approval:reject",
        row=1,
    )
    async def reject_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button[ApprovalView]
    ) -> None:
        # Both supported agents cancel a permission dialog with Escape
        await submit_approval(self.bot, interaction, "Reject", keys=("esc",))

    @discord.ui.button(
        label="Send Text",
        style=discord.ButtonStyle.primary,
        custom_id="herdr:approval:custom",
        row=1,
    )
    async def custom_btn(
        self, interaction: discord.Interaction, button: discord.ui.Button[ApprovalView]
    ) -> None:
        if await check_write(self.bot, interaction):
            await interaction.response.send_modal(CustomInputModal(self.bot))
