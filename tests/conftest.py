"""Shared fakes: a scripted herdr CLI and an in-memory Discord server."""

from __future__ import annotations

import copy
import itertools
import json
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from herdr_discord import delivery
from herdr_discord.bot import HerdrDiscordBot
from herdr_discord.config import AppConfig
from herdr_discord.herdr_client import HerdrClient
from herdr_discord.response_reader import ResponseReader
from herdr_discord.ui import approval_view

FIXTURES = Path(__file__).parent / "fixtures"
USER_ID = 7
GUILD_ID = 1


def load_fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def agent_json(**changes: Any) -> dict[str, Any]:
    item = load_fixture("agent.json")
    session = changes.pop("session", "sess-1")
    item["agent_session"] = {"kind": "id", "value": session} if session else None
    return {**item, **changes}


def http_error(status: int) -> discord.HTTPException:
    response = SimpleNamespace(status=status, reason="test")
    kind = {403: discord.Forbidden, 404: discord.NotFound}.get(status, discord.HTTPException)
    return kind(response, "test")


class FakeHerdr:
    """Answers herdr CLI commands using the JSON shapes of herdr 0.8.2."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.workspaces = load_fixture("workspace_list.json")["result"]["workspaces"]
        self.agents = [agent_json()]
        self.screen = "Do you want to proceed?\n1. Yes\n2. No"
        self.errors: dict[str, tuple[str, str]] = {}
        self.hooks: dict[str, Any] = {}

    async def __call__(self, cmd: list[str], timeout: float | None = None) -> tuple[int, str, str]:
        assert timeout is not None, "every herdr command needs a timeout"
        args = cmd[1:]
        self.calls.append(args)
        name = " ".join(args[:2])
        if name in self.hooks:
            outcome = self.hooks[name](args)
            if outcome is not None:
                await outcome
        if name in self.errors:
            code, message = self.errors[name]
            return 1, "", json.dumps({"error": {"code": code, "message": message}, "id": "cli"})
        if name == "agent read":
            return 0, self.screen, ""
        return 0, json.dumps({"id": "cli", "result": self._result(name, args)}), ""

    def _result(self, name: str, args: list[str]) -> dict[str, Any]:
        if name == "workspace list":
            return {"type": "workspace_list", "workspaces": self.workspaces}
        if name == "agent list":
            return {"type": "agent_list", "agents": copy.deepcopy(self.agents)}
        if name == "pane list":
            pane = {"pane_id": "w1:p1", "workspace_id": "w1", "cwd": self.agents[0]["cwd"]}
            return {"type": "pane_list", "panes": [pane]}
        if name == "pane split":
            return load_fixture("pane_split.json")["result"]
        if name in ("agent prompt", "agent wait"):
            agent = next(a for a in self.agents if a["pane_id"] == args[2])
            kind = "agent_prompted" if name == "agent prompt" else "agent_info"
            return {"type": kind, "agent": copy.deepcopy(agent)}
        return {"type": "ok"}

    def named(self, name: str) -> list[list[str]]:
        return [c for c in self.calls if " ".join(c[:2]) == name]


class FakeMessage:
    """A sent message that can be edited, pinned, or deleted."""

    def __init__(self, message_id: int, content: str | None, embed: Any, view: Any) -> None:
        self.id = message_id
        self.content = content
        self.embeds = [embed] if embed else []
        self.view = view
        self.components: list[Any] = []
        self.deleted = False
        self.edits = 0
        self.pin = AsyncMock()

    async def edit(self, **changes: Any) -> None:
        if self.deleted:
            raise http_error(404)
        self.edits += 1
        self.content = changes.get("content", self.content)
        self.view = changes.get("view", self.view)
        if "embed" in changes:
            self.embeds = [changes["embed"]]

    async def delete(self) -> None:
        self.deleted = True


class FakeGuild:
    """Minimal stateful Discord server built on spec'd mocks."""

    def __init__(self) -> None:
        self.ids = itertools.count(100)
        self.id = GUILD_ID
        self.unavailable = False
        self.default_role = MagicMock(spec=discord.Role, id=GUILD_ID)
        self.me = MagicMock(spec=discord.Member, id=2)
        self.me.guild_permissions = discord.Permissions.all()
        self.categories: list[Any] = []
        self.channels: dict[int, Any] = {}
        self.threads: dict[int, Any] = {}
        self.cached_threads: set[int] = set()
        self.fetch_error: discord.HTTPException | None = None
        self.overwrites: list[Any] = []
        self.public = False

    def _sendable(self, mock: Any) -> Any:
        mock.messages = []
        mock.send_error = None

        async def send(content: str | None = None, **kwargs: Any) -> FakeMessage:
            if mock.send_error is not None:
                raise mock.send_error
            assert content is None or 0 < len(content) <= 2000
            message = FakeMessage(
                next(self.ids), content, kwargs.get("embed"), kwargs.get("view")
            )
            message.kwargs = kwargs
            mock.messages.append(message)
            return message

        mock.send = AsyncMock(side_effect=send)
        mock.texts = lambda: [m.content for m in mock.messages if m.content and not m.deleted]
        mock.cards = lambda: [m for m in mock.messages if m.embeds]
        return mock

    async def create_category(self, name: str, overwrites: Any) -> Any:
        self.overwrites.append(overwrites)
        category = MagicMock(spec=discord.CategoryChannel, id=next(self.ids))
        category.name = name
        category.text_channels = category.channels = []

        async def delete() -> None:
            self.categories.remove(category)
            del self.channels[category.id]

        async def edit(name: str) -> None:
            category.name = name

        category.delete = AsyncMock(side_effect=delete)
        category.edit = AsyncMock(side_effect=edit)
        self.categories.append(category)
        self.channels[category.id] = category
        return category

    async def create_text_channel(
        self, name: str, category: Any, overwrites: Any, topic: str = "", position: int = 1
    ) -> Any:
        self.overwrites.append(overwrites)
        channel = self._sendable(MagicMock(spec=discord.TextChannel, id=next(self.ids)))
        channel.name = name
        channel.topic = topic
        channel.category_id = category.id

        async def edit(category: Any = None, name: str = "", topic: str = "") -> None:
            channel.name = name or channel.name
            channel.topic = topic or channel.topic
            if category is None:
                return
            self.channels[channel.category_id].channels.remove(channel)
            category.channels.append(channel)
            channel.category_id = category.id

        async def delete() -> None:
            self.channels[channel.category_id].channels.remove(channel)
            del self.channels[channel.id]

        channel.edit = AsyncMock(side_effect=edit)
        channel.delete = AsyncMock(side_effect=delete)
        channel.permissions_for = lambda role: discord.Permissions(view_channel=self.public)

        def partial(message_id: int) -> Any:
            found = next((m for m in channel.messages if m.id == message_id), None)
            if found is None:
                found = FakeMessage(message_id, None, None, None)
                found.deleted = True
            return found

        async def create_thread(name: str, type: Any) -> Any:
            thread = self._sendable(MagicMock(spec=discord.Thread, id=next(self.ids)))
            thread.name = name
            thread.parent = channel
            thread.mention = f"<#{thread.id}>"
            thread.archived = False
            thread.edit = AsyncMock()
            self.threads[thread.id] = thread
            self.cached_threads.add(thread.id)
            return thread

        channel.get_partial_message = partial
        channel.create_thread = AsyncMock(side_effect=create_thread)
        category.text_channels.append(channel)
        self.channels[channel.id] = channel
        return channel

    def get_channel(self, channel_id: int) -> Any:
        return self.channels.get(channel_id)

    def get_thread(self, thread_id: int) -> Any:
        return self.threads[thread_id] if thread_id in self.cached_threads else None

    async def fetch_channel(self, channel_id: int) -> Any:
        if self.fetch_error is not None:
            raise self.fetch_error
        found = self.channels.get(channel_id) or self.threads.get(channel_id)
        if found is None:
            raise http_error(404)
        return found


class Env:
    """Everything a behavior test needs."""

    def __init__(self, bot: HerdrDiscordBot, herdr: FakeHerdr, guild: FakeGuild, root: Path):
        self.bot, self.herdr, self.guild, self.root = bot, herdr, guild, root
        self.log = root / "claude" / "proj" / "sess-1.jsonl"

    async def sync(self, force: bool = False) -> Any:
        return await self.bot.sync_service.sync_once(force=force)

    def answer(self, text: str) -> None:
        entry = {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}
        with self.log.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")

    def set_agent(self, **changes: Any) -> None:
        self.herdr.agents[0].update(changes)

    @property
    def agent_channels(self) -> list[Any]:
        return [
            c
            for c in self.guild.channels.values()
            if isinstance(c, discord.TextChannel) and c.topic.startswith("Herdr agent")
        ]

    @property
    def agent_channel(self) -> Any:
        return self.agent_channels[0]

    @property
    def archived(self) -> list[Any]:
        """Channels in the archive besides its control channel."""
        return [c for c in self.category("ARCHIVE").channels if c.name != "archive"]

    @property
    def archive_card(self) -> Any:
        channel = next(c for c in self.category("ARCHIVE").channels if c.name == "archive")
        return channel.cards()[0]

    def category(self, name: str) -> Any:
        return next(c for c in self.guild.categories if c.name == name)

    @property
    def ws_channel(self) -> Any:
        return next(c for c in self.guild.channels.values() if c.name == "demo" and hasattr(c, "topic"))

    @property
    def control_channel(self) -> Any:
        return next(c for c in self.guild.channels.values() if c.name == "control-panel")

    def message(self, text: str, attachments: Any = (), user_id: int = USER_ID) -> Any:
        message = MagicMock(spec=discord.Message)
        message.author = SimpleNamespace(bot=False, id=user_id)
        message.channel = self.agent_channel
        message.content = text
        message.id = 1
        message.attachments = list(attachments)
        return message

    def interaction(self, channel_id: int = 0, message: Any = None, user_id: int = USER_ID) -> Any:
        inter = MagicMock(spec=discord.Interaction)
        inter.user = SimpleNamespace(id=user_id)
        inter.channel_id = channel_id
        inter.message = message
        inter.replies = []
        inter.response = MagicMock()
        state = {"done": False}

        def responder(record: bool) -> AsyncMock:
            async def call(content: str | None = None, **kwargs: Any) -> None:
                assert not state["done"], "interaction answered twice"
                state["done"] = True
                if record:
                    inter.replies.append(content or kwargs.get("content"))

            return AsyncMock(side_effect=call)

        async def followup(content: str, **kwargs: Any) -> Any:
            assert state["done"]
            inter.replies.append(content)
            return inter.final

        inter.response.is_done = lambda: state["done"]
        inter.response.defer = responder(False)
        inter.response.send_message = responder(True)
        inter.response.edit_message = responder(True)
        inter.response.send_modal = responder(False)
        inter.followup.send = AsyncMock(side_effect=followup)
        inter.final = MagicMock(delete=AsyncMock())

        async def edit_original(content: str, view: Any) -> Any:
            assert state["done"] and view is None
            inter.replies.append(content)
            return inter.final

        inter.edit_original_response = AsyncMock(side_effect=edit_original)
        return inter


@pytest.fixture
async def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Env]:
    monkeypatch.setattr(approval_view, "SETTLE_DELAY_SECONDS", 0)
    monkeypatch.setattr(delivery, "LOG_FLUSH_DELAY_SECONDS", 0)
    project = tmp_path / "work" / "demo"
    project.mkdir(parents=True)
    (tmp_path / "claude" / "proj").mkdir(parents=True)

    config = AppConfig.model_validate(
        {
            "discord": {"token": "secret", "guild_id": GUILD_ID, "allowed_user_ids": [USER_ID]},
            "workspaces": {
                "scan_roots": [str(tmp_path / "work")],
                "allowed_root_dirs": [str(tmp_path / "work")],
            },
            "database": {"path": str(tmp_path / "bridge.db")},
        }
    )
    bot = HerdrDiscordBot(config)
    herdr, guild = FakeHerdr(), FakeGuild()
    herdr.agents[0].update(cwd=str(project), foreground_cwd=str(project))
    bot.herdr = HerdrClient(runner=herdr)
    bot.response_reader = ResponseReader(tmp_path / "claude", tmp_path / "agy")
    bot.usage.runner = AsyncMock(return_value=(1, "", ""))
    monkeypatch.setattr(bot, "get_guild", lambda guild_id: guild)
    await bot.db.connect()

    result = Env(bot, herdr, guild, tmp_path)
    result.answer("Old answer from before the bridge started")
    yield result
    await bot.sync_service.stop()
    await bot.db.close()
