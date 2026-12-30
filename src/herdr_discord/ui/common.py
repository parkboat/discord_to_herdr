"""Shared interaction helpers for authorized Discord views and modals."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import discord

if TYPE_CHECKING:
    from herdr_discord.bot import HerdrDiscordBot

logger = logging.getLogger(__name__)

MAX_REPLY_LEN = 1900
# Private notices disappear by themselves so that they do not pile up
NOTICE_SECONDS = 8.0


async def respond(interaction: discord.Interaction, text: str, keep: bool = False) -> None:
    """Send a private reply that disappears soon, unless it reports a problem to keep."""
    clipped = text if len(text) <= MAX_REPLY_LEN else text[:MAX_REPLY_LEN] + "..."
    if interaction.response.is_done():
        message = await interaction.followup.send(clipped, ephemeral=True, wait=True)
        if not keep:
            await message.delete(delay=NOTICE_SECONDS)
    else:
        await interaction.response.send_message(
            clipped, ephemeral=True, delete_after=None if keep else NOTICE_SECONDS
        )


async def show_progress(interaction: discord.Interaction) -> None:
    """Answer a slow action with a private "thinking" reply that finish() then fills in.

    A plain defer() left the pressed button in its loading state on the Android app.
    """
    await interaction.response.defer(ephemeral=True, thinking=True)


async def finish(interaction: discord.Interaction, text: str, ok: bool = True) -> None:
    """Turn the progress reply into the result. Success disappears soon, problems stay."""
    clipped = text if len(text) <= MAX_REPLY_LEN else text[:MAX_REPLY_LEN] + "..."
    message = await interaction.edit_original_response(content=clipped, view=None)
    if ok:
        await message.delete(delay=NOTICE_SECONDS)


async def report_error(interaction: discord.Interaction, error: Exception) -> None:
    """Log an unexpected error and tell the user that the action failed."""
    logger.error("Interaction failed", exc_info=error)
    try:
        await respond(
            interaction,
            f"Action failed ({type(error).__name__}). See the bridge log.",
            keep=True,
        )
    except discord.HTTPException:
        logger.warning("Could not report the failure to Discord")


async def check_user(bot: HerdrDiscordBot, interaction: discord.Interaction) -> bool:
    """Reject users outside the whitelist."""
    if bot.config.is_user_allowed(interaction.user.id):
        return True
    await respond(interaction, "Unauthorized user.")
    return False


async def check_write(bot: HerdrDiscordBot, interaction: discord.Interaction) -> bool:
    """Reject actions that would change PC state while PC Sync is OFF."""
    if await bot.db.is_pc_sync_enabled():
        return True
    await respond(interaction, "PC Sync is **OFF**. Turn it ON to control PC Herdr.")
    return False


class AuthorizedView(discord.ui.View):
    """View enforcing the user whitelist and reporting callback errors."""

    def __init__(self, bot: HerdrDiscordBot, timeout: float | None = None) -> None:
        super().__init__(timeout=timeout)
        self.bot = bot

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await check_user(self.bot, interaction)

    async def on_error(
        self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any]
    ) -> None:
        await report_error(interaction, error)


class AuthorizedModal(discord.ui.Modal):
    """Modal enforcing the user whitelist and reporting submit errors."""

    def __init__(self, bot: HerdrDiscordBot) -> None:
        super().__init__()
        self.bot = bot

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await check_user(self.bot, interaction)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await report_error(interaction, error)
