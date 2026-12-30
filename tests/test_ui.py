"""Behavior tests for approval cards, control cards, and modals."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from conftest import Env, agent_json, http_error

from herdr_discord.ui import (
    ApprovalView,
    ConfirmCloseAgentView,
    ConfirmCloseView,
    ConfirmDeleteArchivedView,
    GlobalControlView,
    WorkspaceControlView,
    build_approval_embed,
)
from herdr_discord.ui.approval_view import CustomInputModal
from herdr_discord.ui.common import respond
from herdr_discord.ui.control_view import NewWorkspaceModal


def button(view: Any, custom_id: str) -> Any:
    return next(c for c in view.children if c.custom_id == custom_id)


async def blocked_card(env: Env) -> Any:
    await env.sync()
    env.set_agent(agent_status="blocked", state_change_seq=20)
    await env.sync()
    return env.agent_channel.cards()[-1]


def unblock_on(env: Env, command: str) -> None:
    def hook(args: list[str]) -> None:
        env.set_agent(agent_status="working", state_change_seq=21)

    env.herdr.hooks[command] = hook


async def tap(env: Env, card: Any, name: str) -> Any:
    inter = env.interaction(env.agent_channel.id, card)
    await button(ApprovalView(env.bot), f"herdr:approval:{name}").callback(inter)
    return inter


async def test_views_are_persistent_with_unique_ids(env: Env) -> None:
    views = [GlobalControlView(env.bot), WorkspaceControlView(env.bot), ApprovalView(env.bot)]
    ids = [c.custom_id for v in views for c in v.children]
    assert all(v.is_persistent() for v in views)
    assert len(ids) == len(set(ids))
    labels = [c.label for c in views[2].children]
    assert labels == ["1", "2", "3", "Esc", "Approve (Enter)", "Reject", "Send Text"]


async def test_workspace_card_layout(env: Env) -> None:
    rows: dict[int, list[str]] = {}
    for item in WorkspaceControlView(env.bot).children:
        rows.setdefault(item.row, []).append(item.custom_id.removeprefix("herdr:ws:"))
    assert rows == {
        0: ["add_claude", "add_agy", "new_ws"],
        1: ["agent_select"],
        2: ["close_agent", "close_ws"],
    }


@pytest.mark.parametrize(
    ("name", "key"),
    [("key1", "1"), ("key2", "2"), ("key3", "3"), ("esc", "esc"), ("approve", "enter"), ("reject", "esc")],
)
async def test_approval_sends_key_and_resolves_card(env: Env, name: str, key: str) -> None:
    card = await blocked_card(env)
    unblock_on(env, "agent send-keys")
    await tap(env, card, name)
    assert env.herdr.named("agent send-keys") == [["agent", "send-keys", "w1:p1", key]]
    assert card.embeds[0].title == "Approval Resolved"
    assert "<@7>" in card.embeds[0].fields[0].value
    assert all(b.disabled for b in card.view.children)


async def test_stale_card_sends_nothing(env: Env) -> None:
    card = await blocked_card(env)
    # A different prompt is on screen now
    env.set_agent(state_change_seq=30)
    inter = await tap(env, card, "approve")
    assert env.herdr.named("agent send-keys") == []
    assert card.embeds[0].title == "Approval Expired"
    assert "Nothing was sent" in inter.replies[-1]


async def test_second_tap_during_action_is_rejected(env: Env) -> None:
    card = await blocked_card(env)
    release = asyncio.Event()
    env.herdr.hooks["agent send-keys"] = lambda args: release.wait()
    first = asyncio.create_task(tap(env, card, "approve"))
    while not env.herdr.named("agent send-keys"):
        await asyncio.sleep(0.01)
    second = await tap(env, card, "approve")
    assert "already in progress" in second.replies[-1]
    release.set()
    await first
    assert len(env.herdr.named("agent send-keys")) == 1


async def test_card_stays_usable_while_dialog_is_open(env: Env) -> None:
    card = await blocked_card(env)
    await tap(env, card, "key2")
    assert card.embeds[0].title.startswith("Approval Required")
    assert "Still waiting" in card.embeds[0].fields[0].value
    assert not any(b.disabled for b in card.view.children)


async def test_approval_failure_is_reported(env: Env) -> None:
    card = await blocked_card(env)
    env.herdr.errors["agent send-keys"] = ("invalid", "unsupported key")
    inter = await tap(env, card, "approve")
    assert "failed: unsupported key" in inter.replies[-1]


async def submit_text(env: Env, card: Any, value: str) -> None:
    modal = CustomInputModal(env.bot)
    modal.text_input._value = value
    await modal.on_submit(env.interaction(env.agent_channel.id, card))


async def test_custom_text_is_typed_literally(env: Env) -> None:
    card = await blocked_card(env)
    await submit_text(env, card, "yes please")
    assert env.herdr.named("pane send-text") == [["pane", "send-text", "w1:p1", "yes please"]]
    assert env.herdr.named("agent send-keys") == [["agent", "send-keys", "w1:p1", "enter"]]


async def test_custom_digit_has_no_extra_enter(env: Env) -> None:
    card = await blocked_card(env)
    await submit_text(env, card, "4")
    assert env.herdr.named("pane send-text") == []
    assert env.herdr.named("agent send-keys") == [["agent", "send-keys", "w1:p1", "4"]]


async def test_sync_off_locks_every_write_action(env: Env) -> None:
    card = await blocked_card(env)
    await env.bot.db.set_pc_sync_enabled(False)
    env.herdr.calls.clear()
    preset = env.bot.config.discover_workspace_presets()[0]

    for name in ("key1", "esc", "approve", "reject", "custom"):
        assert "**OFF**" in (await tap(env, card, name)).replies[-1]
    ws_view = WorkspaceControlView(env.bot)
    for name in ("add_claude", "add_agy", "new_ws", "close_ws"):
        inter = env.interaction(env.ws_channel.id)
        await button(ws_view, f"herdr:ws:{name}").callback(inter)
        assert "**OFF**" in inter.replies[-1], name

    global_view = GlobalControlView(env.bot)
    global_view.preset_select._values = [preset.key]
    inter = env.interaction()
    await global_view.preset_select.callback(inter)
    assert "**OFF**" in inter.replies[-1]

    inter = env.interaction()
    await env.bot.close_workspace_confirmed(inter, "w1", "demo")
    assert "**OFF**" in inter.replies[-1]
    assert env.herdr.calls == []


def test_backticks_on_screen_cannot_close_the_block() -> None:
    embed = build_approval_embed("p", "claude", "a\n```\nb" + "`" * 3000)
    assert embed.description.count("```") == 2
    assert len(embed.description) <= 4096


async def test_close_requires_confirmation(env: Env) -> None:
    await env.sync()
    env.set_agent(agent_status="working", state_change_seq=11)
    await env.sync()
    inter = env.interaction(env.ws_channel.id)
    await env.bot.handle_close_workspace(inter)
    assert "**1** agent(s)" in inter.replies[0] and "**1** of them" in inter.replies[0]
    assert env.herdr.named("workspace close") == []

    view = inter.response.send_message.await_args.kwargs["view"]
    assert isinstance(view, ConfirmCloseView)
    cancel = env.interaction()
    await view.cancel_btn.callback(cancel)
    assert env.herdr.named("workspace close") == []

    def closed(args: list[str]) -> None:
        env.herdr.workspaces, env.herdr.agents = [], []

    env.herdr.hooks["workspace close"] = closed
    confirm = env.interaction()
    await ConfirmCloseView(env.bot, "w1", "demo").confirm_btn.callback(confirm)
    assert env.herdr.named("workspace close") == [["workspace", "close", "w1"]]
    assert "Closed workspace" in confirm.replies[-1]
    assert await env.bot.db.list_active_workspaces() == []


async def ask_to_close_agent(env: Env) -> tuple[ConfirmCloseAgentView, str]:
    inter = env.interaction(env.agent_channel.id)
    await env.bot.handle_close_agent(inter)
    return inter.response.send_message.await_args.kwargs["view"], inter.replies[0]


async def test_close_agent_archives_only_that_agent(env: Env) -> None:
    env.herdr.agents.append(agent_json(pane_id="w1:p9", session=None))
    env.set_agent(agent_status="working")
    await env.sync()
    channel, other = env.agent_channels
    view, question = await ask_to_close_agent(env)
    assert "unfinished work" in question
    assert env.herdr.named("pane close") == []

    def closed(args: list[str]) -> None:
        env.herdr.agents = env.herdr.agents[1:]

    env.herdr.hooks["pane close"] = closed
    confirm = env.interaction()
    await view.confirm_btn.callback(confirm)
    assert env.herdr.named("pane close") == [["pane", "close", "w1:p1"]]
    # It was the only pane, so an empty shell keeps the workspace open
    assert len(env.herdr.named("pane split")) == 1
    assert "Ended" in confirm.replies[-1]
    assert env.archived == [channel]
    assert other in env.category("demo").channels


async def test_workspace_card_closes_the_selected_agent(env: Env) -> None:
    env.herdr.agents.append(agent_json(pane_id="w1:p9", name="helper", session=None))
    await env.sync()
    view = env.ws_channel.cards()[0].view
    assert [o.value for o in view.agent_select.options] == ["w1:p1", "w1:p9"]
    assert view.agent_select.options[1].label == "helper"

    early = env.interaction(env.ws_channel.id)
    await view.close_agent_btn.callback(early)
    assert "Select an agent" in early.replies[-1]

    view.agent_select._values = ["w1:p9"]
    choice = env.interaction(env.ws_channel.id)
    await view.agent_select.callback(choice)
    shown = choice.response.edit_message.await_args.kwargs["view"]
    assert [o.default for o in shown.agent_select.options] == [False, True]
    # Later redraws keep showing the choice
    await env.sync()
    redrawn = env.ws_channel.cards()[0].view
    assert [o.default for o in redrawn.agent_select.options] == [False, True]

    inter = env.interaction(env.ws_channel.id)
    await view.close_agent_btn.callback(inter)
    assert "End `helper`" in inter.replies[-1]
    confirm = inter.response.send_message.await_args.kwargs["view"]

    def closed(args: list[str]) -> None:
        env.herdr.agents = env.herdr.agents[:1]

    env.herdr.hooks["pane close"] = closed
    await confirm.confirm_btn.callback(env.interaction())
    assert ["pane", "close", "w1:p9"] in env.herdr.named("pane close")
    assert env.bot.selected_agents == {}


async def archive_three(env: Env) -> list[Any]:
    env.herdr.agents = [
        agent_json(pane_id=f"w1:p{i}", name=f"helper-{i}", session=None) for i in (1, 2, 3)
    ]
    await env.sync()
    channels = env.agent_channels
    env.herdr.agents = []
    await env.sync()
    await env.sync()
    return channels


async def test_selected_archived_channels_are_deleted(env: Env) -> None:
    first, second, third = await archive_three(env)
    # Deleting changes only Discord
    await env.bot.db.set_pc_sync_enabled(False)
    view = env.archive_card.view
    assert {o.label for o in view.archive_select.options} == {
        "#helper-1", "#helper-2", "#helper-3",
    }  # fmt: skip
    early = env.interaction()
    await view.delete_archived_btn.callback(early)
    assert "Select archived" in early.replies[-1]

    view.archive_select._values = [str(first.id), str(second.id)]
    choice = env.interaction()
    await view.archive_select.callback(choice)
    shown = choice.response.edit_message.await_args.kwargs["view"]
    assert sum(o.default for o in shown.archive_select.options) == 2

    ask = env.interaction()
    await view.delete_archived_btn.callback(ask)
    assert "#helper-1" in ask.replies[-1] and "#helper-3" not in ask.replies[-1]
    confirm = ask.response.send_message.await_args.kwargs["view"]
    assert isinstance(confirm, ConfirmDeleteArchivedView)
    first.delete.assert_not_awaited()
    done = env.interaction()
    await confirm.confirm_btn.callback(done)
    assert done.replies == ["Deleting...", "Deleted 2 archived channel(s)."]
    # One message becomes the result and disappears
    done.followup.send.assert_not_awaited()
    done.final.delete.assert_awaited_once()
    assert env.archived == [third]
    assert len(env.archive_card.view.children) == 2
    options = env.archive_card.view.archive_select.options
    assert [o.label for o in options] == ["#helper-3"]


async def test_channel_moved_out_of_the_archive_is_never_deleted(env: Env) -> None:
    first, *_ = await archive_three(env)
    await first.edit(category=env.category("demo"))
    foreign = await env.guild.create_text_channel("my-notes", env.category("ARCHIVE"), {})
    done = env.interaction()
    await env.bot.delete_archived_confirmed(done, {first.id, foreign.id, env.ws_channel.id})
    assert "Deleted 0" in done.replies[-1]
    for channel in (first, foreign, env.ws_channel):
        channel.delete.assert_not_awaited()


async def test_failed_archive_delete_is_reported(env: Env) -> None:
    first, second, _ = await archive_three(env)
    first.delete.side_effect = http_error(403)
    done = env.interaction()
    await env.bot.delete_archived_confirmed(done, {first.id, second.id})
    assert "Deleted 1" in done.replies[-1] and "problem" in done.replies[-1]
    done.final.delete.assert_not_awaited()
    assert (await env.bot.db.get_agent("w1:p1")).discord_channel_id == first.id


async def test_archive_channel_exists_only_with_an_archive(env: Env) -> None:
    await env.sync()
    assert "ARCHIVE" not in {c.name for c in env.guild.categories}
    channels = await archive_three(env)
    await env.sync()
    assert [c.name for c in env.category("ARCHIVE").channels].count("archive") == 1
    await env.bot.delete_archived_confirmed(env.interaction(), {c.id for c in channels})
    view = env.archive_card.view
    assert view.archive_select.disabled and view.delete_archived_btn.disabled


async def test_agent_menu_is_disabled_without_agents(env: Env) -> None:
    env.herdr.agents = []
    await env.sync()
    view = env.ws_channel.cards()[0].view
    assert view.agent_select.disabled and view.close_agent_btn.disabled


async def test_private_notices_disappear_but_problems_stay(env: Env) -> None:
    for keep in (False, True):
        first, later = env.interaction(), env.interaction()
        await respond(first, "note", keep=keep)
        delete_after = first.response.send_message.await_args.kwargs["delete_after"]
        assert (delete_after is None) is keep
        await later.response.defer()
        await respond(later, "note", keep=keep)
        assert later.final.delete.await_count == (0 if keep else 1)


async def test_close_agent_can_be_cancelled(env: Env) -> None:
    await env.sync()
    view, _ = await ask_to_close_agent(env)
    await view.cancel_btn.callback(env.interaction())
    assert env.herdr.named("pane close") == []


async def test_failed_agent_close_removes_the_spare_pane(env: Env) -> None:
    await env.sync()
    env.herdr.errors["pane close"] = ("boom", "refused")
    confirm = env.interaction()
    await env.bot.close_agent_confirmed(confirm, "w1:p1")
    assert "Failed to end" in confirm.replies[-1]
    assert [c[2] for c in env.herdr.named("pane close")] == ["w1:p1", "w1:p2"]
    assert (await env.bot.db.get_agent("w1:p1")).status == "active"


async def test_close_agent_is_refused_when_not_applicable(env: Env) -> None:
    await env.sync()
    wrong = env.interaction(env.ws_channel.id)
    await env.bot.handle_close_agent(wrong)
    assert "not an agent channel" in wrong.replies[-1]
    await env.bot.db.set_pc_sync_enabled(False)
    for call in (
        lambda i: env.bot.handle_close_agent(i),
        lambda i: env.bot.close_agent_confirmed(i, "w1:p1"),
    ):
        inter = env.interaction(env.agent_channel.id)
        await call(inter)
        assert "**OFF**" in inter.replies[-1]
    await env.bot.db.mark_agent_closed("w1:p1")
    exited = env.interaction(env.agent_channel.id)
    await env.bot.handle_close_agent(exited)
    assert "already exited" in exited.replies[-1]
    assert env.herdr.named("pane close") == []


async def test_preset_selection_resolves_key(env: Env) -> None:
    await env.sync()
    view = GlobalControlView(env.bot)
    option = view.preset_select.options[0]
    assert len(option.value) == 16
    view.preset_select._values = [option.value]
    inter = env.interaction()
    await view.preset_select.callback(inter)
    created = env.herdr.named("workspace create")[0]
    assert created[created.index("--cwd") + 1] == str((env.root / "work" / "demo").resolve())

    view.preset_select._values = ["unknown"]
    inter = env.interaction()
    await view.preset_select.callback(inter)
    assert "no longer exists" in inter.replies[-1]


async def test_new_workspace_modal_validates_path(env: Env) -> None:
    modal = NewWorkspaceModal(env.bot)
    modal.label_input._value = "demo"
    for bad in ("/etc", "~no-such-user-zz/x", str(env.root / "work" / "missing")):
        modal.cwd_input._value = bad
        inter = env.interaction()
        await modal.on_submit(inter)
        assert bad in inter.replies[-1]
    assert env.herdr.named("workspace create") == []


def card_showing(state: str) -> Any:
    item = SimpleNamespace(custom_id="herdr:global:toggle_sync", label=f"PC Sync: {state}")
    return SimpleNamespace(components=[SimpleNamespace(children=[item])], embeds=[])


async def test_double_tap_toggles_once(env: Env) -> None:
    await env.sync()
    taps = [env.interaction(message=card_showing("ON")) for _ in range(2)]
    await asyncio.gather(*(env.bot.handle_toggle_sync(t) for t in taps))
    assert await env.bot.db.is_pc_sync_enabled() is False
    assert button(env.control_channel.cards()[0].view, "herdr:global:toggle_sync").label.endswith("OFF")
    assert "OFF" in (env.ws_channel.cards()[0].embeds[0].description or "")
    assert len(env.control_channel.cards()) == 1


async def test_refresh_reports_real_outcome(env: Env) -> None:
    refresh = button(GlobalControlView(env.bot), "herdr:global:refresh")
    inter = env.interaction()
    await refresh.callback(inter)
    assert inter.replies == ["Synced with PC Herdr."]
    env.herdr.errors["workspace list"] = ("down", "server is not running")
    inter = env.interaction()
    await refresh.callback(inter)
    assert "server is not running" in inter.replies[-1]


async def test_unauthorized_and_error_replies(env: Env) -> None:
    for item in (ApprovalView(env.bot), GlobalControlView(env.bot), NewWorkspaceModal(env.bot)):
        inter = env.interaction(user_id=999)
        assert await item.interaction_check(inter) is False
        assert inter.replies == ["Unauthorized user."]
    view = ApprovalView(env.bot)
    inter = env.interaction()
    await inter.response.defer()
    await view.on_error(inter, RuntimeError("bug"), view.children[0])
    assert "Action failed" in inter.replies[-1]
