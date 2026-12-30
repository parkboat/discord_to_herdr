"""Tests for process startup and shutdown."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
from pathlib import Path
from typing import Any

import pytest

from herdr_discord.main import EXIT_CONFIG_ERROR, main, run_bot


class FakeBot:
    """Stands in for the Discord client lifecycle."""

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.closed = 0
        self.running = asyncio.Event()

    async def __aenter__(self) -> FakeBot:
        return self

    async def __aexit__(self, *args: Any) -> None:
        if not self.closed:
            await self.close()

    async def start(self, token: str) -> None:
        self.running.set()
        if self.error is not None:
            raise self.error
        await asyncio.Event().wait()

    async def close(self) -> None:
        self.closed += 1


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
async def test_signal_closes_bot(sig: signal.Signals) -> None:
    bot = FakeBot()
    task = asyncio.create_task(run_bot(bot, "token"))
    await bot.running.wait()
    os.kill(os.getpid(), sig)
    await asyncio.wait_for(task, timeout=5)
    assert bot.closed == 1


async def test_startup_error_is_raised() -> None:
    bot = FakeBot(RuntimeError("login failed"))
    with pytest.raises(RuntimeError, match="login failed"):
        await run_bot(bot, "token")
    assert bot.closed == 1


@pytest.mark.parametrize(
    "content", [None, "discord: {token: SECRET}", "discord: [SECRET", "- SECRET"]
)
def test_bad_config_exits_without_leaking_token(
    tmp_path: Path, content: str | None, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "config.yaml"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    with caplog.at_level(logging.ERROR):
        assert main(["--config", str(path)]) == EXIT_CONFIG_ERROR
    assert "SECRET" not in caplog.text
