"""Behavior tests for channel messages, /stop, spawning, and closing."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from conftest import Env, agent_json, http_error


async def send(env: Env, text: str, **kwargs: Any) -> list[str]:
    """Send a channel message and return the texts the bot left behind."""
    before = len(env.agent_channel.messages)
    await env.bot.on_message(env.message(text, **kwargs))
    return [m.content for m in env.agent_channel.messages[before:] if not m.deleted]


async def test_turn_delivers_new_answer_only(env: Env) -> None:
    await env.sync()
    env.herdr.hooks["agent prompt"] = lambda args: env.answer("Fresh answer")
    assert await send(env, "hello") == ["Fresh answer"]
    assert env.herdr.named("agent prompt")[0][3] == "hello"
    await env.sync()
    assert env.agent_channel.texts().count("Fresh answer") == 1


async def test_silent_turn_does_not_repeat_old_answer(env: Env) -> None:
    await env.sync()
    assert await send(env, "hello") == ["Finished. No response text was captured."]


async def test_blocked_turn_posts_card_then_answer(env: Env) -> None:
    await env.sync()

    def block(args: list[str]) -> None:
        env.set_agent(agent_status="blocked", state_change_seq=11)

    env.herdr.hooks["agent prompt"] = block
    replies = await send(env, "do it")
    assert "waiting for approval" in replies[0]
    await env.sync()
    assert len(env.agent_channel.cards()) == 1

    env.answer("Done after approval")
    env.set_agent(agent_status="idle", state_change_seq=13)
    await env.sync()
    assert env.agent_channel.texts()[-1] == "Done after approval"


async def test_blocked_agent_rejects_message(env: Env) -> None:
    await env.sync()
    env.set_agent(agent_status="blocked", state_change_seq=11)
    replies = await send(env, "hello")
    assert "was not sent" in replies[0]
    assert env.herdr.named("agent prompt") == []
    assert len(env.agent_channel.cards()) == 1


async def test_timeout_answer_arrives_later(env: Env) -> None:
    await env.sync()
    env.herdr.errors["agent prompt"] = ("timeout", "timed out")
    assert "Still running" in (await send(env, "long task"))[0]
    env.answer("Late answer")
    await env.sync()
    assert env.agent_channel.texts()[-1] == "Late answer"


async def test_agent_without_log_falls_back_to_screen_diff(env: Env) -> None:
    env.herdr.agents = [agent_json(session=None)]
    env.herdr.screen = "ready"
    await env.sync()

    def answer(args: list[str]) -> None:
        env.herdr.screen = "ready\nscreen answer"

    env.herdr.hooks["agent prompt"] = answer
    assert await send(env, "hello") == ["screen answer"]


async def test_waits_for_turn_started_on_pc(env: Env) -> None:
    await env.sync()
    env.set_agent(agent_status="working", state_change_seq=11)

    def finish(args: list[str]) -> None:
        env.answer("PC answer")
        env.set_agent(agent_status="idle", state_change_seq=12)

    env.herdr.hooks["agent wait"] = finish
    env.herdr.hooks["agent prompt"] = lambda args: env.answer("Discord answer")
    assert await send(env, "hello") == ["PC answer", "Discord answer"]
    order = [" ".join(c[:2]) for c in env.herdr.calls]
    assert order.index("agent wait") < order.index("agent prompt")


async def test_failed_post_is_retried_by_sync(env: Env) -> None:
    await env.sync()

    def answer(args: list[str]) -> None:
        env.answer("Do not lose me")
        env.agent_channel.send_error = http_error(500)

    env.herdr.hooks["agent prompt"] = answer
    assert "will be retried" in (await send(env, "hello"))[0]
    env.agent_channel.send_error = None
    await env.sync()
    assert env.agent_channel.texts()[-1] == "Do not lose me"


async def test_long_error_and_unexpected_error_update_status(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    await env.sync()
    env.herdr.errors["agent prompt"] = ("boom", "x" * 5000)
    reply = (await send(env, "hello"))[0]
    assert "boom" in reply and len(reply) <= 2000
    monkeypatch.setattr(env.bot, "_run_turn", AsyncMock(side_effect=RuntimeError("bug")))
    assert "Unexpected bridge error" in (await send(env, "hello"))[0]


async def test_very_long_answer_has_balanced_preview(env: Env) -> None:
    await env.sync()
    env.herdr.hooks["agent prompt"] = lambda args: env.answer("```py\n" + "a = 1\n" * 3000 + "```")
    preview = (await send(env, "hello"))[0]
    assert preview.count("```") == 2
    assert env.agent_channel.messages[-1].kwargs["file"].filename == "response.md"


async def start_blocking_turn(env: Env) -> tuple[asyncio.Task[None], asyncio.Event]:
    release, started = asyncio.Event(), asyncio.Event()

    async def hold() -> None:
        started.set()
        await release.wait()

    env.herdr.hooks["agent prompt"] = lambda args: hold()
    task = asyncio.create_task(env.bot.on_message(env.message("first")))
    await asyncio.wait_for(started.wait(), 5)
    return task, release


async def queue_second(env: Env) -> asyncio.Task[None]:
    task = asyncio.create_task(env.bot.on_message(env.message("second")))
    while not any("Queued" in t for t in env.agent_channel.texts()):
        await asyncio.sleep(0.01)
    return task


async def test_queued_message_is_dropped_when_sync_turns_off(env: Env) -> None:
    await env.sync()
    first, release = await start_blocking_turn(env)
    second = await queue_second(env)
    await env.bot.db.set_pc_sync_enabled(False)
    release.set()
    await asyncio.gather(first, second)
    assert [c[3] for c in env.herdr.named("agent prompt")] == ["first"]
    assert "was not sent" in env.agent_channel.texts()[-1]


async def test_stop_clears_queue_and_has_cooldown(env: Env) -> None:
    await env.sync()
    first, release = await start_blocking_turn(env)
    second = await queue_second(env)
    env.set_agent(agent_status="working")
    assert "Sent Ctrl+C" in (await send(env, "/stop"))[0]
    assert "just sent" in (await send(env, "/stop"))[0]
    release.set()
    await asyncio.gather(first, second)
    assert [c[3] for c in env.herdr.named("agent prompt")] == ["first"]
    assert len(env.herdr.named("agent send-keys")) == 1


async def test_stop_works_while_sync_is_off_but_not_on_idle(env: Env) -> None:
    await env.sync()
    await env.bot.db.set_pc_sync_enabled(False)
    assert "not working" in (await send(env, "/stop"))[0]
    env.set_agent(agent_status="working")
    assert "Sent Ctrl+C" in (await send(env, "/stop"))[0]


async def test_notices_for_attachments_exited_agent_and_sync_off(env: Env) -> None:
    await env.sync()
    assert "left out" in (await send(env, "", attachments=[attachment("text/plain")]))[0]
    await env.bot.db.set_pc_sync_enabled(False)
    assert "**OFF**" in (await send(env, "hello"))[0]
    await env.bot.db.mark_agent_closed("w1:p1")
    assert "has exited" in (await send(env, "hello"))[0]
    assert await send(env, "hello", user_id=999) == []
    assert env.herdr.named("agent prompt") == []


def attachment(kind: str, size: int = 3, error: Exception | None = None) -> Any:
    item = MagicMock(spec=discord.Attachment, content_type=kind, size=size)
    item.filename = "../../evil.sh"

    async def save(path: Path) -> int:
        path.write_bytes(b"img")
        if error is not None:
            raise error
        return 3

    item.save = AsyncMock(side_effect=save)
    return item


async def test_images_are_stored_and_their_paths_sent(env: Env) -> None:
    await env.sync()
    env.herdr.hooks["agent prompt"] = lambda args: env.answer("I see it")
    images = [attachment("image/png"), attachment("image/jpeg")]
    assert await send(env, "what is this?", attachments=images) == ["I see it"]
    prompt = env.herdr.named("agent prompt")[0][3]
    assert prompt.startswith("what is this?\n")
    paths = [Path(line[2:]) for line in prompt.splitlines() if line.startswith("- ")]
    assert [p.suffix for p in paths] == [".png", ".jpg"]
    assert all(p.parent == env.root / "attachments" and p.read_bytes() == b"img" for p in paths)
    assert (env.root / "attachments").stat().st_mode & 0o077 == 0


async def test_image_without_text_is_sent_and_other_files_are_not(env: Env) -> None:
    await env.sync()
    other = attachment("application/pdf")
    replies = await send(env, "", attachments=[other, attachment("image/webp")])
    assert "left out" in replies[0]
    assert ".webp" in env.herdr.named("agent prompt")[0][3]
    other.save.assert_not_awaited()


async def test_failed_or_oversized_image_sends_nothing(env: Env) -> None:
    await env.sync()
    for bad in (
        attachment("image/png", error=http_error(500)),
        attachment("image/png", size=50_000_000),
    ):
        replies = await send(env, "look", attachments=[attachment("image/png"), bad])
        assert "was not sent" in replies[0]
    assert env.herdr.named("agent prompt") == []
    assert list((env.root / "attachments").iterdir()) == []


async def test_only_the_newest_images_are_kept(env: Env) -> None:
    await env.sync()
    folder = env.root / "attachments"
    folder.mkdir()
    for age in range(20):
        path = folder / f"old-{age}.png"
        path.write_bytes(b"img")
        os.utime(path, (1000 - age, 1000 - age))
    await send(env, "one more", attachments=[attachment("image/png")])
    names = {p.name for p in folder.iterdir()}
    assert len(names) == 20
    assert "old-19.png" not in names and "old-18.png" in names
    assert len([n for n in names if not n.startswith("old-")]) == 1


async def test_spawn_uses_real_split_reply(env: Env) -> None:
    await env.sync()
    inter = env.interaction(env.ws_channel.id)
    await env.bot.handle_spawn_agent(inter, "claude")
    assert "Started `claude-1`" in inter.replies[-1]
    start = env.herdr.named("agent start")[0]
    assert start[start.index("--pane") + 1] == "w1:p2"
    assert env.herdr.named("pane close") == []


async def test_spawn_shows_progress_at_once(env: Env) -> None:
    await env.sync()
    inter = env.interaction(env.ws_channel.id)
    await env.bot.handle_spawn_agent(inter, "claude")
    inter.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)


async def test_own_pin_notice_is_deleted(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    await env.sync()
    me = object()
    monkeypatch.setattr(type(env.bot), "user", me)
    notice = env.message("")
    notice.type, notice.author = discord.MessageType.pins_add, me
    await env.bot.on_message(notice)
    notice.delete.assert_awaited_once()


async def test_failed_spawn_closes_only_the_new_pane(env: Env) -> None:
    await env.sync()
    env.herdr.errors["agent start"] = ("timeout", "not ready")
    inter = env.interaction(env.ws_channel.id)
    await env.bot.handle_spawn_agent(inter, "agy")
    assert "Failed" in inter.replies[-1]
    assert env.herdr.named("pane close") == [["pane", "close", "w1:p2"]]


async def test_agent_blocked_at_startup_keeps_its_pane(env: Env) -> None:
    await env.sync()
    env.herdr.errors["agent start"] = ("agent_not_ready", "blocked")
    inter = env.interaction(env.ws_channel.id)
    await env.bot.handle_spawn_agent(inter, "agy")
    assert "waiting for input" in inter.replies[-1]
    assert env.herdr.named("pane close") == []


async def test_spawn_outside_allowed_roots_is_refused(env: Env) -> None:
    await env.sync()
    env.set_agent(cwd="/etc")
    inter = env.interaction(env.ws_channel.id)
    await env.bot.handle_spawn_agent(inter, "claude")
    assert "allowed_root_dirs" in inter.replies[-1]
    assert env.herdr.named("pane split") == []


async def test_concurrent_spawns_get_distinct_names(env: Env) -> None:
    await env.sync()

    def started(args: list[str]) -> None:
        env.herdr.agents.append(agent_json(pane_id=f"w1:{args[2]}", name=args[2], session=None))

    env.herdr.hooks["agent start"] = started
    await asyncio.gather(
        *(
            env.bot.handle_spawn_agent(env.interaction(env.ws_channel.id), "claude")
            for _ in range(2)
        )
    )
    assert [c[2] for c in env.herdr.named("agent start")] == ["claude-1", "claude-2"]


async def test_bot_defaults_and_ordered_shutdown(env: Env) -> None:
    assert env.bot.allowed_mentions.to_dict() == discord.AllowedMentions.none().to_dict()
    await env.sync()
    first, _ = await start_blocking_turn(env)
    await env.bot.close()
    assert first.cancelled()
    with pytest.raises(RuntimeError):
        _ = env.bot.db.conn


async def test_state_of_exited_agent_is_released(env: Env) -> None:
    await env.sync()
    await send(env, "hello")
    assert env.bot._channel_locks and env.bot.delivery._locks
    env.herdr.agents = []
    await env.sync()
    await env.sync()
    assert not env.bot._channel_locks and not env.bot.delivery._locks
