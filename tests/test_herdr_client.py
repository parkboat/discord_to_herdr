"""Unit tests for HerdrClient CLI wrapper."""

from __future__ import annotations

import asyncio
import json
import sys
import time

import pytest
from conftest import agent_json, load_fixture

from herdr_discord.herdr_client import HerdrClient, HerdrError, run_command


class FakeRunner:
    """Recorded fake subprocess runner for HerdrClient tests."""

    def __init__(self, responses: list[tuple[int, str, str]]) -> None:
        self._responses = list(responses)
        self.calls: list[list[str]] = []

    async def __call__(self, cmd: list[str], timeout: float | None = None) -> tuple[int, str, str]:
        self.calls.append(cmd)
        return self._responses.pop(0)


async def test_list_workspaces_and_agents() -> None:
    ws_payload = {
        "id": "cli:workspace:list",
        "result": {
            "type": "workspace_list",
            "workspaces": [
                {
                    "workspace_id": "w1",
                    "label": "demo",
                    "active_tab_id": "w1:t1",
                    "agent_status": "working",
                    "pane_count": 2,
                    "tab_count": 1,
                    "number": 6,
                    "focused": True,
                }
            ],
        },
    }
    agent_payload = {
        "id": "cli:agent:list",
        "result": {
            "type": "agent_list",
            "agents": [
                {
                    "agent": "agy",
                    "agent_session": {"agent": "agy", "kind": "id", "value": "uuid-123"},
                    "agent_status": "idle",
                    "cwd": "/srv/projects/demo",
                    "pane_id": "w1:p1",
                    "workspace_id": "w1",
                    "tab_id": "w1:t1",
                    "state_change_seq": 42,
                    "terminal_title_stripped": "Test",
                    "name": "agy-1",
                    "focused": False,
                }
            ],
        },
    }
    runner = FakeRunner([(0, json.dumps(ws_payload), ""), (0, json.dumps(agent_payload), "")])
    client = HerdrClient(binary="herdr", runner=runner)

    workspaces = await client.list_workspaces()
    assert len(workspaces) == 1
    assert workspaces[0].workspace_id == "w1"
    assert workspaces[0].label == "demo"

    agents = await client.list_agents()
    assert len(agents) == 1
    assert agents[0].pane_id == "w1:p1"
    assert agents[0].session_id == "uuid-123"
    assert agents[0].state_change_seq == 42


async def test_split_pane_and_start_agent_commands() -> None:
    split_resp = load_fixture("pane_split.json")
    start_resp = {"result": {"status": "ready"}}
    runner = FakeRunner([(0, json.dumps(split_resp), ""), (0, json.dumps(start_resp), "")])
    client = HerdrClient(runner=runner)

    new_pane = await client.split_pane("w1:p1", direction="right", cwd="/tmp/proj", focus=False)
    assert new_pane == "w1:p2"
    assert runner.calls[0] == [
        "herdr",
        "pane",
        "split",
        "--pane",
        "w1:p1",
        "--direction",
        "right",
        "--cwd",
        "/tmp/proj",
        "--no-focus",
    ]

    await client.start_agent(
        name="agy-1",
        kind="agy",
        pane_id=new_pane,
        agent_args=["--dangerously-skip-permissions", "--mode", "accept-edits"],
        timeout_ms=30000,
    )
    assert runner.calls[1] == [
        "herdr",
        "agent",
        "start",
        "agy-1",
        "--kind",
        "agy",
        "--pane",
        "w1:p2",
        "--timeout",
        "30000",
        "--",
        "--dangerously-skip-permissions",
        "--mode",
        "accept-edits",
    ]


async def test_prompt_read_send_keys_and_error() -> None:
    err_payload = {"error": {"code": "agent_blocked", "message": "Agent is blocked"}}
    runner = FakeRunner(
        [
            (0, json.dumps({"result": {"type": "agent_prompted", "agent": agent_json(agent_status="blocked")}}), ""),
            (0, "line 1\nline 2\n", ""),
            (0, "", ""),
            (1, json.dumps(err_payload), ""),
        ]
    )
    client = HerdrClient(runner=runner)

    res = await client.prompt_agent("w1:p1", "hello", wait=True, timeout_ms=5000)
    assert res is not None
    assert res.agent_status == "blocked"
    assert res.state_change_seq == 10
    assert runner.calls[0] == [
        "herdr",
        "agent",
        "prompt",
        "w1:p1",
        "hello",
        "--wait",
        "--timeout",
        "5000",
    ]

    text = await client.read_agent("w1:p1", source="visible", lines=50)
    assert "line 1" in text

    await client.send_keys("w1:p1", "enter")
    assert runner.calls[2] == ["herdr", "agent", "send-keys", "w1:p1", "enter"]

    with pytest.raises(HerdrError) as exc_info:
        await client.prompt_agent("w1:p1", "blocked test")
    assert exc_info.value.code == "agent_blocked"


async def test_split_rejects_reply_without_pane() -> None:
    client = HerdrClient(runner=FakeRunner([(0, '{"result": {"pane_id": "w1:p2"}}', "")]))
    with pytest.raises(HerdrError) as exc_info:
        await client.split_pane("w1:p1")
    assert exc_info.value.code == "invalid_response"


@pytest.mark.parametrize("payload", ["{}", '{"result": {}}', '{"result": {"agents": null}}'])
async def test_missing_list_is_an_error_not_empty(payload: str) -> None:
    client = HerdrClient(runner=FakeRunner([(0, payload, "")]))
    with pytest.raises(HerdrError) as exc_info:
        await client.list_agents()
    assert exc_info.value.code == "invalid_response"


async def test_string_error_and_null_agent_kind() -> None:
    agents = {"result": {"agents": [agent_json(agent=None, session=None)]}}
    client = HerdrClient(
        runner=FakeRunner([(1, "", '{"error": "boom"}'), (0, json.dumps(agents), "")])
    )
    with pytest.raises(HerdrError, match="boom"):
        await client.list_agents()
    agent = (await client.list_agents())[0]
    assert agent.agent == "unknown"
    assert agent.session_id is None


async def test_missing_binary_becomes_herdr_error() -> None:
    with pytest.raises(HerdrError) as exc_info:
        await HerdrClient(binary="/nonexistent/herdr").list_workspaces()
    assert exc_info.value.code == "exec_failed"


async def test_timeout_kills_process_and_hides_prompt() -> None:
    started = time.monotonic()
    with pytest.raises(HerdrError) as exc_info:
        await run_command(
            [sys.executable, "-c", "import time; time.sleep(30)", "secret prompt"], 0.2
        )
    assert exc_info.value.code == "timeout"
    assert "secret prompt" not in str(exc_info.value)
    assert time.monotonic() - started < 10


async def test_cancellation_reaps_process(monkeypatch: pytest.MonkeyPatch) -> None:
    created = []
    original = asyncio.create_subprocess_exec

    async def spy(*args: object, **kwargs: object) -> asyncio.subprocess.Process:
        created.append(await original(*args, **kwargs))
        return created[-1]

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)
    task = asyncio.create_task(
        run_command([sys.executable, "-c", "import time; time.sleep(30)"], 60)
    )
    while not created:
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert created[0].returncode is not None
