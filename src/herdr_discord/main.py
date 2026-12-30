"""CLI entrypoint for Herdr Discord bridge."""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys

import discord
import yaml
from pydantic import ValidationError

from herdr_discord.bot import HerdrDiscordBot
from herdr_discord.config import load_config

logger = logging.getLogger(__name__)

# Restarting cannot fix a bad configuration or token (EX_CONFIG from sysexits.h)
EXIT_CONFIG_ERROR = 78


async def run_bot(bot: HerdrDiscordBot, token: str) -> None:
    """Run the bot until it stops by itself or SIGTERM/SIGINT requests a shutdown."""
    loop = asyncio.get_running_loop()
    stop_requested = asyncio.Event()
    signals = (signal.SIGTERM, signal.SIGINT)
    for sig in signals:
        loop.add_signal_handler(sig, stop_requested.set)

    stopper = asyncio.create_task(stop_requested.wait())
    try:
        async with bot:
            runner = asyncio.create_task(bot.start(token))
            await asyncio.wait({runner, stopper}, return_when=asyncio.FIRST_COMPLETED)
            if not runner.done():
                logger.info("Shutdown requested")
                await bot.close()
                runner.cancel()
                # Errors caused by tearing down the connection are not failures
                await asyncio.gather(runner, return_exceptions=True)
            else:
                runner.result()
    finally:
        stopper.cancel()
        for sig in signals:
            loop.remove_signal_handler(sig)


def main(argv: list[str] | None = None) -> int:
    """Parse CLI arguments, load configuration, and run the Discord bot."""
    parser = argparse.ArgumentParser(description="Herdr <-> Discord bidirectional AI bridge")
    parser.add_argument(
        "--config",
        default=None,
        help="Path to config.yaml (defaults to HERDR_DISCORD_CONFIG or ./config.yaml)",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Logging verbosity",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    try:
        config = load_config(args.config)
    except yaml.YAMLError:
        # The parser error quotes the offending line, which may contain the token
        logger.error("Configuration file is not valid YAML")
        return EXIT_CONFIG_ERROR
    except (OSError, ValidationError) as exc:
        logger.error("Invalid configuration: %s", exc)
        return EXIT_CONFIG_ERROR
    if not config.discord.allowed_user_ids:
        logger.warning("discord.allowed_user_ids is empty; every user will be rejected")

    try:
        asyncio.run(run_bot(HerdrDiscordBot(config), config.discord.token.get_secret_value()))
    except discord.LoginFailure:
        logger.error("Discord rejected the bot token")
        return EXIT_CONFIG_ERROR
    except discord.PrivilegedIntentsRequired:
        logger.error("Enable Message Content Intent in the Discord Developer Portal")
        return EXIT_CONFIG_ERROR
    return 0


if __name__ == "__main__":
    sys.exit(main())
