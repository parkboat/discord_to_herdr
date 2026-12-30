"""Behavior tests for the plan usage shown on the control panel."""

from __future__ import annotations

import json
from datetime import datetime
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from conftest import Env

from herdr_discord import usage
from herdr_discord.herdr_client import HerdrError

SEOUL = ZoneInfo("Asia/Seoul")
CLAUDE_TEXT = """You are currently using your subscription to power your Claude Code usage

Current session: 11% used · 2h 32m of 5h · resets Dec 30, 10:30pm (Asia/Seoul)
Current week (all models): 2% used · day 2 of 7 · resets Jan 5, 2027, 7pm (Asia/Seoul)
Current week (Sonnet only): 40% used

Last 24h · 42 requests
  54%  Start fresh when you switch tasks"""


def claude(text: str = CLAUDE_TEXT) -> str:
    return json.dumps({"result": text})


def agy(five_hour: float = 0.928, other: float = 1) -> str:
    def group(name: str, short: float, week: float) -> dict[str, object]:
        reset = "2026-12-30T15:09:38Z"
        return {
            "name": name,
            "buckets": [
                {"window": "weekly", "remaining_fraction": week, "reset_time": reset},
                {"window": "5h", "remaining_fraction": short},
            ],
        }

    groups = [group("Gemini Models", five_hour, 0.956), group("Claude and GPT models", other, 1)]
    return json.dumps({"command": {"data": {"groups": groups}}})


class Runner:
    def __init__(self) -> None:
        self.outputs = {"claude": claude(), "agy": agy()}

    async def __call__(self, cmd: list[str], timeout: float | None = None) -> tuple[int, str, str]:
        assert timeout
        output = self.outputs[cmd[0]]
        if output is None:
            raise HerdrError("missing", code="exec_failed")
        return 0, output, ""


def fields(env: Env) -> dict[str, str]:
    return {f.name: f.value for f in env.control_channel.cards()[0].embeds[0].fields}


def test_claude_limits_are_parsed_as_remaining() -> None:
    windows = usage.parse_claude_usage(claude())
    assert [(w.label, w.remaining_percent) for w in windows] == [
        ("5-hour", 89),
        ("Weekly", 98),
        ("Weekly (Sonnet only)", 60),
    ]
    assert windows[1].resets_at == int(datetime(2027, 1, 5, 19, tzinfo=SEOUL).timestamp())
    assert windows[2].resets_at is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Dec 30, 10:30pm (Asia/Seoul)", datetime(2026, 12, 30, 22, 30, tzinfo=SEOUL)),
        ("Jan 1, 12am (Asia/Seoul)", datetime(2027, 1, 1, tzinfo=SEOUL)),
        ("tomorrow", None),
        ("Dec 30, 10pm (Nowhere/City)", None),
    ],
)
def test_claude_reset_time(text: str, expected: datetime | None) -> None:
    now = datetime(2026, 12, 30, 20, tzinfo=SEOUL)
    assert usage._claude_reset(text, now) == (int(expected.timestamp()) if expected else None)


def test_agy_lists_other_models_only_when_used() -> None:
    assert [(w.label, w.remaining_percent) for w in usage.parse_agy_usage(agy())] == [
        ("5-hour", 93),
        ("Weekly", 96),
    ]
    labels = [w.label for w in usage.parse_agy_usage(agy(other=0.5))]
    assert labels[2:] == ["5-hour (Claude and GPT models)"]


async def test_refresh_edits_one_card_with_the_latest_value(env: Env) -> None:
    await env.sync()
    env.bot.usage.runner = runner = Runner()
    await env.bot.usage.refresh()
    assert "5-hour: **93%** left" in fields(env)["Agy Usage"]
    runner.outputs["agy"] = agy(five_hour=0.5)
    await env.bot.usage.refresh()
    assert "**50%**" in fields(env)["Agy Usage"] and "93%" not in fields(env)["Agy Usage"]
    assert "5-hour: **89%** left" in fields(env)["Claude Usage"]
    assert len(env.control_channel.messages) == 1


async def test_failure_keeps_last_value_and_other_provider(env: Env) -> None:
    await env.sync()
    env.bot.usage.runner = runner = Runner()
    await env.bot.usage.refresh()
    before = env.bot.usage.latest["Claude"]
    for broken in (None, "not json", claude("Please log in"), "[]"):
        runner.outputs = {"claude": broken, "agy": agy(five_hour=0.25)}
        await env.bot.usage.refresh()
        assert env.bot.usage.latest["Claude"] is before
    assert "**25%**" in fields(env)["Agy Usage"]


async def test_usage_pauses_while_sync_is_off(env: Env) -> None:
    await env.sync()
    env.bot.usage.runner = Runner()
    await env.bot.db.set_pc_sync_enabled(False)
    await env.bot.usage.refresh_if_due()
    assert env.bot.usage.latest == {"Claude": None, "Agy": None}

    await env.bot.db.set_pc_sync_enabled(True)
    await env.bot.usage.refresh_if_due()
    assert "**89%**" in fields(env)["Claude Usage"]


async def test_usage_is_read_once_per_interval(env: Env) -> None:
    env.bot.usage.runner = runner = AsyncMock(return_value=(1, "", ""))
    await env.bot.usage.refresh_if_due()
    await env.bot.usage.refresh_if_due()
    assert runner.await_count == 2  # one command per provider


async def test_command_does_not_inherit_the_pane_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HERDR_PANE_ID", "w1:p1")
    monkeypatch.setenv("CLAUDECODE", "1")
    _, out, _ = await usage._run_isolated(["env"], 5)
    assert "HERDR_" not in out and "CLAUDECODE" not in out and "PATH=" in out
