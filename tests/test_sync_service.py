"""Behavior tests for the background sync against a fake Discord server."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock

import discord
import pytest
from conftest import USER_ID, Env, agent_json, http_error

from herdr_discord import sync_service
from herdr_discord.sync_service import sanitize_channel_name


async def test_first_pass_builds_private_structure(env: Env) -> None:
    result = await env.sync()
    assert result.ok, result.errors
    layout = {c.name: [ch.name for ch in c.channels] for c in env.guild.categories}
    assert layout == {"demo": ["demo", "claude-w1-p1"], "CONTROL": ["control-panel"]}

    # H1: every category and channel is hidden from everyone and open to allowed users
    assert len(env.guild.overwrites) == 5
    for overwrites in env.guild.overwrites:
        assert overwrites[env.guild.default_role].view_channel is False
        assert overwrites[env.guild.me].view_channel is True
        users = {getattr(t, "id", None): p for t, p in overwrites.items()}
        assert users[USER_ID].view_channel is True

    # Existing history is not replayed
    assert not any("Old answer" in t for t in env.agent_channel.texts())


async def test_overwrites_only_use_permissions_the_bot_has(env: Env) -> None:
    env.guild.me.guild_permissions = discord.Permissions(view_channel=True, send_messages=True)
    await env.sync()
    allow, _ = env.guild.overwrites[0][env.guild.me].pair()
    assert allow == discord.Permissions(view_channel=True, send_messages=True)


async def test_public_channel_is_reported(env: Env) -> None:
    env.guild.public = True
    await env.sync()
    await env.sync()
    fields = env.control_channel.cards()[0].embeds[0].fields
    assert any(f.name == "Privacy Warning" for f in fields)


async def test_unchanged_cards_are_not_edited(env: Env) -> None:
    await env.sync()
    cards = [env.ws_channel.cards()[0], env.control_channel.cards()[0]]
    for _ in range(3):
        await env.sync()
    assert [c.edits for c in cards] == [0, 0]

    env.herdr.agents.append(agent_json(pane_id="w1:p2", session=None))
    await env.sync()
    await env.sync()
    assert [c.edits for c in cards] == [1, 1]


async def test_deleted_card_is_recreated(env: Env) -> None:
    await env.sync()
    card = env.ws_channel.cards()[0]
    card.deleted = True
    env.bot.sync_service.forget_card(card.id)
    await env.sync()
    assert len(env.ws_channel.cards()) == 2


async def test_transient_error_does_not_duplicate_card(env: Env) -> None:
    await env.sync()
    card = env.ws_channel.cards()[0]
    card.edit = AsyncMock(side_effect=http_error(503))
    result = await env.sync(force=True)
    assert not result.ok
    assert len(env.ws_channel.cards()) == 1


async def test_transient_error_does_not_duplicate_channel(env: Env) -> None:
    await env.sync()
    channel = env.agent_channel
    del env.guild.channels[channel.id]
    env.guild.fetch_error = http_error(503)
    env.answer("New answer")
    assert not (await env.sync()).ok
    assert env.agent_channels == []

    env.guild.fetch_error = None
    env.guild.channels[channel.id] = channel
    env.bot.delivery._failures.clear()
    await env.sync()
    assert env.agent_channel.texts()[-1] == "New answer"


async def test_deleted_channel_is_recreated_when_needed(env: Env) -> None:
    await env.sync()
    await env.agent_channel.delete()
    env.answer("New answer")
    await env.sync()
    assert env.agent_channel.texts()[-1] == "New answer"


async def test_unavailable_guild_is_left_alone(env: Env) -> None:
    env.guild.unavailable = True
    result = await env.sync()
    assert not result.ok
    assert env.guild.categories == []


async def test_restarted_agent_in_same_pane_is_reactivated(env: Env) -> None:
    await env.sync()
    running = env.herdr.agents
    env.herdr.agents = []
    await env.sync()
    assert (await env.bot.db.get_agent("w1:p1")).status == "active"
    await env.sync()
    assert (await env.bot.db.get_agent("w1:p1")).status == "archived"
    assert env.archived == [env.agent_channel]

    env.herdr.agents = [{**running[0], "agent": "agy", "state_change_seq": 50}]
    await env.sync()
    record = await env.bot.db.get_agent("w1:p1")
    assert (record.status, record.agent_kind) == ("active", "agy")
    assert env.agent_channel in env.category("demo").channels
    assert len(env.agent_channels) == 1


async def test_final_answer_is_delivered_before_closing(env: Env) -> None:
    await env.sync()
    env.set_agent(agent_status="working")
    await env.sync()
    env.answer("Goodbye")
    env.herdr.agents = []
    await env.sync()
    await env.sync()
    assert env.agent_channel.texts()[-2] == "Goodbye"
    assert "exited" in env.agent_channel.texts()[-1]


async def test_pc_answer_is_delivered_once(env: Env) -> None:
    await env.sync()
    env.set_agent(agent_status="working", state_change_seq=11)
    env.answer("Interim text")
    await env.sync()
    assert "Interim text" not in env.agent_channel.texts()

    env.answer("Answer typed on the PC")
    env.set_agent(agent_status="idle", state_change_seq=12)
    for _ in range(3):
        await env.sync()
    assert env.agent_channel.texts().count("Answer typed on the PC") == 1


async def test_failed_delivery_is_retried_with_backoff(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    await env.sync()
    env.answer("Important")
    env.agent_channel.send_error = http_error(500)
    assert not (await env.sync()).ok
    env.agent_channel.send_error = None

    # Still inside the backoff window
    await env.sync()
    assert "Important" not in env.agent_channel.texts()
    env.bot.delivery._failures["w1:p1"] = (1, 0.0)
    await env.sync()
    assert env.agent_channel.texts()[-1] == "Important"


async def test_new_session_log_is_followed(env: Env) -> None:
    await env.sync()
    env.log = env.log.with_name("sess-2.jsonl")
    env.answer("From the new session")
    env.set_agent(agent_session={"kind": "id", "value": "sess-2"}, state_change_seq=11)
    await env.sync()
    await env.sync()
    assert env.agent_channel.texts().count("From the new session") == 1


async def test_each_blocked_state_gets_one_card(env: Env) -> None:
    await env.sync()
    env.set_agent(agent_status="blocked", state_change_seq=20)
    await env.sync()
    await env.sync()
    assert len(env.agent_channel.cards()) == 1

    # The agent moved on and blocked again between two polls
    env.set_agent(state_change_seq=22)
    await env.sync()
    cards = env.agent_channel.cards()
    assert len(cards) == 2
    assert cards[1].embeds[0].footer.text == "pane_id: w1:p1 | seq: 22"

    # Only the allowed users are mentioned
    assert cards[0].content == f"<@{USER_ID}>"
    mentions = cards[0].kwargs["allowed_mentions"].to_dict()
    assert (mentions["parse"], mentions["users"]) == ([], [USER_ID])
    assert "waiting for approval" in env.ws_channel.cards()[0].embeds[0].fields[0].value


async def test_failing_workspace_does_not_stop_others(env: Env) -> None:
    await env.sync()
    env.ws_channel.cards()[0].edit = AsyncMock(side_effect=http_error(403))
    env.herdr.workspaces.append({"workspace_id": "w2", "label": "second"})
    result = await env.sync(force=True)
    assert len(result.errors) == 1
    assert "demo" in result.message
    assert "second" in {c.name for c in env.guild.channels.values()}


async def test_malformed_or_single_empty_reply_closes_nothing(env: Env) -> None:
    await env.sync()
    workspaces, agents = env.herdr.workspaces, env.herdr.agents
    env.herdr.workspaces = None
    assert not (await env.sync()).ok
    env.herdr.workspaces, env.herdr.agents = [], []
    await env.sync()
    env.herdr.workspaces, env.herdr.agents = workspaces, agents
    await env.sync()
    env.herdr.workspaces, env.herdr.agents = [], []
    await env.sync()
    assert len(await env.bot.db.list_active_workspaces()) == 1
    assert len(await env.bot.db.list_active_agents()) == 1


async def test_closed_workspace_card_is_disabled(env: Env) -> None:
    await env.sync()
    env.herdr.workspaces, env.herdr.agents = [], []
    env.bot.sync_service.confirm_closed("w1")
    await env.sync()
    assert await env.bot.db.list_active_workspaces() == []
    assert await env.bot.db.list_active_agents() == []
    assert all(b.disabled for b in env.ws_channel.cards()[0].view.children)


async def make_old_layout(env: Env) -> tuple[Any, Any]:
    """Recreate what the thread-based version left behind."""
    old = await env.guild.create_category("HERDR WORKSPACES", {})
    channel = await env.guild.create_text_channel("demo", old, {}, topic="Herdr workspace w1")
    thread = await channel.create_thread("claude-w1-p1", None)
    await env.bot.db.upsert_workspace("w1", "demo", discord_channel_id=channel.id)
    await env.bot.db.upsert_agent("w1:p1", "w1", "claude", session_id="sess-1", last_state_seq=10)
    await env.bot.db.conn.execute("UPDATE agents SET discord_thread_id = ?", (thread.id,))
    await env.bot.db.set_log_cursor("w1:p1", "sess-1", env.log.stat().st_size, 0.0)
    return channel, thread


async def test_old_thread_layout_is_migrated_once(env: Env) -> None:
    channel, thread = await make_old_layout(env)
    env.answer("Written while the bridge was updated")
    for _ in range(3):
        result = await env.sync()
        assert result.ok, result.errors
    assert env.category("demo").channels == [channel, env.agent_channel]
    assert thread.texts() == [f"This conversation continues in <#{env.agent_channel.id}>."]
    thread.edit.assert_awaited_once_with(archived=True, locked=True)
    assert env.agent_channel.texts().count("Written while the bridge was updated") == 1
    assert not any("Old answer" in t for t in env.agent_channel.texts())


async def test_migration_shows_pending_approval_again(env: Env) -> None:
    await make_old_layout(env)
    await env.bot.db.set_last_approval_seq("w1:p1", 20)
    env.set_agent(agent_status="blocked", state_change_seq=20)
    await env.sync()
    await env.sync()
    assert len(env.agent_channel.cards()) == 1


async def test_failed_thread_retirement_does_not_block_migration(env: Env) -> None:
    _, thread = await make_old_layout(env)
    thread.send_error = http_error(403)
    assert (await env.sync()).ok
    assert len(env.agent_channels) == 1


async def test_workspaces_with_the_same_label_stay_apart(env: Env) -> None:
    env.herdr.workspaces.append({"workspace_id": "w2", "label": "demo"})
    await env.sync()
    await env.sync()
    assert [c.name for c in env.guild.categories].count("demo") == 2


async def test_changed_label_renames_category_and_channel_once_settled(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    await env.sync()
    category, channel = env.category("demo"), env.ws_channel
    env.herdr.workspaces[0]["label"] = "New Name"
    await env.sync()
    await env.sync()
    assert (category.name, channel.name) == ("demo", "demo")

    monkeypatch.setattr(sync_service, "RENAME_SETTLE_SECONDS", 0.0)
    assert (await env.sync()).ok
    assert (category.name, channel.name) == ("New Name", "new-name")
    assert "New Name" in channel.topic

    # A name that someone sets in Discord afterwards is left alone
    category.name = "Mine"
    await env.sync()
    assert category.name == "Mine"
    assert (category.edit.await_count, channel.edit.await_count) == (1, 1)


async def test_wrong_name_from_an_earlier_run_is_corrected(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    await env.sync()
    category, channel = env.category("demo"), env.ws_channel
    category.name = channel.name = "old-name"
    env.bot.sync_service = sync_service.SyncService(env.bot)
    monkeypatch.setattr(sync_service, "RENAME_SETTLE_SECONDS", 0.0)
    await env.sync()
    assert (category.name, channel.name) == ("demo", "demo")


async def test_renames_respect_the_cooldown(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sync_service, "RENAME_SETTLE_SECONDS", 0.0)
    await env.sync()
    category = env.category("demo")
    for label in ("one", "two"):
        env.herdr.workspaces[0]["label"] = label
        await env.sync()
    assert category.name == "one"

    env.bot.sync_service._next_rename.clear()
    await env.sync()
    assert category.name == "two"


async def test_rate_limited_rename_does_not_block_the_pass(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sync_service, "RENAME_SETTLE_SECONDS", 0.0)
    monkeypatch.setattr(sync_service, "RENAME_TIMEOUT_SECONDS", 0.01)
    await env.sync()
    category = env.category("demo")
    rename = category.edit.side_effect

    async def rate_limited(name: str) -> None:
        await asyncio.sleep(60)

    category.edit.side_effect = rate_limited
    env.herdr.workspaces[0]["label"] = "later"
    env.answer("Still delivered")
    assert (await env.sync()).ok
    assert env.agent_channel.texts()[-1] == "Still delivered"
    assert category.name == "demo"

    category.edit.side_effect = rename
    env.bot.sync_service._next_rename.clear()
    await env.sync()
    assert category.name == "later"


async def test_card_lists_agent_states_with_links(env: Env) -> None:
    env.set_agent(agent_status="working")
    await env.sync()
    value = env.ws_channel.cards()[0].embeds[0].fields[0].value
    assert f"<#{env.agent_channel.id}> working" in value


async def close_everything(env: Env) -> None:
    env.herdr.workspaces, env.herdr.agents = [], []
    env.bot.sync_service.confirm_closed("w1")
    await env.sync()


async def test_closed_workspace_is_archived_and_its_category_removed(env: Env) -> None:
    await env.sync()
    ws_channel, agent_channel = env.ws_channel, env.agent_channel
    await close_everything(env)
    await env.sync()
    assert env.archived == [agent_channel, ws_channel]
    assert "demo" not in {c.name for c in env.guild.categories}


async def test_category_with_a_foreign_channel_is_kept(env: Env) -> None:
    await env.sync()
    notes = await env.guild.create_text_channel("my-notes", env.category("demo"), {})
    await close_everything(env)
    await env.sync()
    assert env.category("demo").channels == [notes]


async def test_failed_archive_move_is_retried(env: Env) -> None:
    await env.sync()
    channel = env.agent_channel
    move, channel.edit = channel.edit, AsyncMock(side_effect=http_error(500))
    env.herdr.agents = []
    await env.sync()
    assert not (await env.sync()).ok
    channel.edit = move
    assert (await env.sync()).ok
    assert env.archived == [channel]
    assert sum("exited" in t for t in channel.texts()) == 1


async def test_full_archive_drops_only_the_oldest_bridge_channel(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sync_service, "CATEGORY_CHANNEL_LIMIT", 4)
    archive = await env.guild.create_category("ARCHIVE", {})
    notes = await env.guild.create_text_channel("my-notes", archive, {})
    env.herdr.agents = [agent_json(pane_id=f"w1:p{i}", session=None) for i in (1, 2, 3)]
    await env.sync()
    first, second, third = env.agent_channels
    for _ in range(3):
        env.herdr.agents = env.herdr.agents[1:]
        await env.sync()
        await env.sync()
    assert env.archived == [notes, second, third]
    first.delete.assert_awaited_once()
    assert (await env.bot.db.get_agent("w1:p1")).discord_channel_id is None


async def test_archive_keeps_only_the_newest_channels(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sync_service, "MAX_ARCHIVED_CHANNELS", 2)
    archive = await env.guild.create_category("ARCHIVE", {})
    notes = await env.guild.create_text_channel("my-notes", archive, {})
    env.herdr.agents = [agent_json(pane_id=f"w1:p{i}", session=None) for i in (1, 2, 3)]
    await env.sync()
    first, second, third = env.agent_channels
    for _ in range(2):
        env.herdr.agents = env.herdr.agents[1:]
        await env.sync()
        await env.sync()
    assert env.archived == [notes, first, second]

    env.herdr.agents = []
    await env.sync()
    await env.sync()
    # The control channel and channels made by hand neither count nor get deleted
    assert env.archived == [notes, second, third]
    assert "archive" in {c.name for c in archive.channels}


async def test_loop_survives_failures(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    env.bot.config.herdr.sync_interval_seconds = 0
    passes = asyncio.Event()
    calls = 0

    async def flaky(force: bool = False) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("first pass fails")
        passes.set()

    monkeypatch.setattr(env.bot.sync_service, "sync_once", flaky)
    await env.bot.on_ready()
    await asyncio.wait_for(passes.wait(), timeout=5)


async def test_sync_off_pauses_polling(env: Env) -> None:
    await env.bot.db.set_pc_sync_enabled(False)
    assert (await env.sync()).skipped
    assert env.herdr.calls == []


@pytest.mark.parametrize(
    ("label", "expected"),
    [("한글 프로젝트", "한글-프로젝트"), ("내앱 v2", "내앱-v2"), ("My App!", "my-app"), ("!!!", "ws-w1")],
)
def test_channel_names_keep_unicode(label: str, expected: str) -> None:
    assert sanitize_channel_name(label, fallback="ws-w1") == expected
