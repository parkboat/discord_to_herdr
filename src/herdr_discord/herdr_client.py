"""Async CLI wrapper for Herdr socket API commands."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Any, Awaitable, Callable


class HerdrError(RuntimeError):
    """Raised when a herdr CLI command fails or returns an error payload."""

    def __init__(self, message: str, code: str = "herdr_error", returncode: int = 1) -> None:
        super().__init__(message)
        self.code = code
        self.returncode = returncode


@dataclass(slots=True)
class WorkspaceInfo:
    """Parsed workspace metadata from `herdr workspace list`."""

    workspace_id: str
    label: str
    active_tab_id: str | None
    agent_status: str
    pane_count: int
    tab_count: int
    number: int
    focused: bool


@dataclass(slots=True)
class PaneInfo:
    """Parsed pane metadata from `herdr pane list`."""

    pane_id: str
    workspace_id: str
    tab_id: str | None
    cwd: str | None
    foreground_cwd: str | None
    focused: bool
    title: str | None


@dataclass(slots=True)
class AgentInfo:
    """Parsed agent metadata from `herdr agent list`."""

    pane_id: str
    workspace_id: str
    tab_id: str | None
    agent: str
    agent_status: str
    cwd: str | None
    foreground_cwd: str | None
    terminal_title_stripped: str | None
    state_change_seq: int
    session_id: str | None
    name: str | None
    focused: bool


DEFAULT_TIMEOUT_SECONDS = 10.0
CREATE_TIMEOUT_SECONDS = 30.0

CommandRunner = Callable[[list[str], float | None], Awaitable[tuple[int, str, str]]]


async def run_command(
    cmd: list[str], timeout: float | None = None, env: dict[str, str] | None = None
) -> tuple[int, str, str]:
    """Execute a subprocess asynchronously and return (returncode, stdout, stderr)."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
    except (OSError, ValueError) as exc:
        # ValueError: an argument contains an embedded null byte
        raise HerdrError(f"Cannot run {cmd[0]}: {exc}", code="exec_failed", returncode=127) from exc
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError as exc:
        await _kill_process(proc)
        # Only name the subcommand: the full argv may contain the user's prompt
        raise HerdrError(
            f"Command timed out: {' '.join(cmd[:3])}", code="timeout", returncode=124
        ) from exc
    except asyncio.CancelledError:
        await _kill_process(proc)
        raise

    return (
        proc.returncode or 0,
        stdout_b.decode("utf-8", errors="replace"),
        stderr_b.decode("utf-8", errors="replace"),
    )


async def _kill_process(proc: asyncio.subprocess.Process) -> None:
    """Terminate and reap a child process that may already have exited."""
    try:
        proc.kill()
    except ProcessLookupError:
        pass
    await proc.wait()


def _error_from_payload(payload: dict[str, Any], fallback: str, returncode: int = 1) -> HerdrError:
    """Build a HerdrError from a payload whose error is an object or a plain string."""
    err = payload.get("error")
    if isinstance(err, dict):
        return HerdrError(
            str(err.get("message") or fallback),
            code=str(err.get("code") or "herdr_error"),
            returncode=returncode,
        )
    return HerdrError(str(err or fallback), returncode=returncode)


def _require_list(data: dict[str, Any], key: str) -> list[dict[str, Any]]:
    """Return result[key], refusing to treat a malformed reply as an empty list."""
    result = data.get("result")
    items = result.get(key) if isinstance(result, dict) else None
    if not isinstance(items, list):
        raise HerdrError(f"Missing '{key}' list in herdr response", code="invalid_response")
    return items


def parse_agent(item: dict[str, Any]) -> AgentInfo:
    """Convert a herdr AgentInfo JSON object into an AgentInfo."""
    session = item.get("agent_session")
    session_id = session.get("value") if isinstance(session, dict) else None
    return AgentInfo(
        pane_id=str(item["pane_id"]),
        workspace_id=str(item.get("workspace_id") or ""),
        tab_id=item.get("tab_id"),
        agent=str(item.get("agent") or "unknown"),
        agent_status=str(item.get("agent_status") or "unknown"),
        cwd=item.get("cwd"),
        foreground_cwd=item.get("foreground_cwd"),
        terminal_title_stripped=item.get("terminal_title_stripped"),
        state_change_seq=int(item.get("state_change_seq") or 0),
        session_id=str(session_id) if session_id else None,
        name=item.get("name"),
        focused=bool(item.get("focused", False)),
    )


def _agent_from_result(data: dict[str, Any]) -> AgentInfo | None:
    """Extract the nested agent object from agent_prompted / agent_info replies."""
    result = data.get("result")
    agent = result.get("agent") if isinstance(result, dict) else None
    return parse_agent(agent) if isinstance(agent, dict) and "pane_id" in agent else None


class HerdrClient:
    """Async client wrapping the local `herdr` CLI."""

    def __init__(self, binary: str = "herdr", runner: CommandRunner | None = None) -> None:
        self._binary = binary
        self._runner = runner or run_command

    async def _run(self, *args: str, timeout: float = DEFAULT_TIMEOUT_SECONDS) -> str:
        cmd = [self._binary, *args]
        returncode, stdout, stderr = await self._runner(cmd, timeout)
        if returncode != 0:
            err_msg = stderr.strip() or stdout.strip() or f"Command failed with exit code {returncode}"
            # Check if stdout/stderr contains a structured herdr JSON error
            for candidate in (stdout.strip(), stderr.strip()):
                if candidate.startswith("{"):
                    try:
                        payload = json.loads(candidate)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(payload, dict) and "error" in payload:
                        raise _error_from_payload(payload, err_msg, returncode)
            raise HerdrError(err_msg, code="command_failed", returncode=returncode)
        return stdout

    async def _run_json(
        self, *args: str, timeout: float = DEFAULT_TIMEOUT_SECONDS
    ) -> dict[str, Any]:
        raw = await self._run(*args, timeout=timeout)
        text = raw.strip()
        if not text:
            return {}
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise HerdrError(f"Invalid JSON from herdr: {text[:200]}", code="invalid_json") from exc

        if not isinstance(data, dict):
            raise HerdrError("Unexpected JSON from herdr", code="invalid_response")
        if "error" in data:
            raise _error_from_payload(data, "Unknown herdr error")
        return data

    async def list_workspaces(self) -> list[WorkspaceInfo]:
        """Return all active Herdr workspaces."""
        data = await self._run_json("workspace", "list")
        items = _require_list(data, "workspaces")
        return [
            WorkspaceInfo(
                workspace_id=str(item["workspace_id"]),
                label=str(item.get("label") or item["workspace_id"]),
                active_tab_id=item.get("active_tab_id"),
                agent_status=str(item.get("agent_status", "unknown")),
                pane_count=int(item.get("pane_count", 1)),
                tab_count=int(item.get("tab_count", 1)),
                number=int(item.get("number", 0)),
                focused=bool(item.get("focused", False)),
            )
            for item in items
        ]

    async def create_workspace(self, label: str, cwd: str, focus: bool = False) -> dict[str, Any]:
        """Create a new Herdr workspace and return the result payload."""
        args = ["workspace", "create", "--label", label, "--cwd", cwd]
        args.append("--focus" if focus else "--no-focus")
        data = await self._run_json(*args, timeout=CREATE_TIMEOUT_SECONDS)
        return data.get("result", data)

    async def close_workspace(self, workspace_id: str) -> None:
        """Close a Herdr workspace by ID."""
        await self._run("workspace", "close", workspace_id)

    async def list_panes(self, workspace_id: str | None = None) -> list[PaneInfo]:
        """List panes globally or within a specific workspace."""
        args = ["pane", "list"]
        if workspace_id:
            args.extend(["--workspace", workspace_id])
        data = await self._run_json(*args)
        items = _require_list(data, "panes")
        return [
            PaneInfo(
                pane_id=str(item["pane_id"]),
                workspace_id=str(item.get("workspace_id", "")),
                tab_id=item.get("tab_id"),
                cwd=item.get("cwd"),
                foreground_cwd=item.get("foreground_cwd"),
                focused=bool(item.get("focused", False)),
                title=item.get("title") or item.get("terminal_title_stripped"),
            )
            for item in items
        ]

    async def split_pane(
        self,
        pane_id: str,
        direction: str = "right",
        cwd: str | None = None,
        focus: bool = False,
    ) -> str:
        """Split an existing pane and return the newly created pane_id."""
        args = ["pane", "split", "--pane", pane_id, "--direction", direction]
        if cwd:
            args.extend(["--cwd", cwd])
        args.append("--focus" if focus else "--no-focus")
        data = await self._run_json(*args)
        result = data.get("result", data)
        pane = result.get("pane") if isinstance(result, dict) else None
        new_pane_id = pane.get("pane_id") if isinstance(pane, dict) else None
        if not new_pane_id:
            raise HerdrError(f"Missing pane_id in split response: {result}", code="invalid_response")
        return str(new_pane_id)

    async def close_pane(self, pane_id: str) -> None:
        """Close a single pane by ID."""
        await self._run("pane", "close", pane_id)

    async def send_text(self, pane_id: str, text: str) -> None:
        """Type literal text into a pane without pressing Enter."""
        await self._run("pane", "send-text", pane_id, text)

    async def list_agents(self) -> list[AgentInfo]:
        """List all detected AI agents across workspaces."""
        data = await self._run_json("agent", "list")
        return [parse_agent(item) for item in _require_list(data, "agents")]

    async def get_agent(self, pane_id: str) -> AgentInfo | None:
        """Return the live agent in a pane, or None when no agent runs there."""
        return next((a for a in await self.list_agents() if a.pane_id == pane_id), None)

    async def start_agent(
        self,
        name: str,
        kind: str,
        pane_id: str,
        agent_args: list[str] | None = None,
        timeout_ms: int = 30000,
    ) -> dict[str, Any]:
        """Start an interactive agent inside an existing shell pane."""
        args = [
            "agent",
            "start",
            name,
            "--kind",
            kind,
            "--pane",
            pane_id,
            "--timeout",
            str(timeout_ms),
        ]
        if agent_args:
            args.append("--")
            args.extend(agent_args)
        data = await self._run_json(*args, timeout=(timeout_ms / 1000.0) + 15.0)
        return data.get("result", data)

    async def prompt_agent(
        self,
        target: str,
        text: str,
        wait: bool = True,
        timeout_ms: int = 300000,
        until: list[str] | None = None,
    ) -> AgentInfo | None:
        """Submit a prompt and return the agent state reported after submission."""
        args = ["agent", "prompt", target, text]
        if wait:
            args.append("--wait")
            args.extend(["--timeout", str(timeout_ms)])
        if until:
            for state in until:
                args.extend(["--until", state])
        cmd_timeout = (timeout_ms / 1000.0) + 15.0 if wait else 30.0
        data = await self._run_json(*args, timeout=cmd_timeout)
        return _agent_from_result(data)

    async def read_agent(
        self,
        target: str,
        source: str = "recent-unwrapped",
        lines: int = 200,
    ) -> str:
        """Read terminal output text for an agent pane."""
        return await self._run(
            "agent",
            "read",
            target,
            "--source",
            source,
            "--lines",
            str(lines),
            "--format",
            "text",
        )

    async def send_keys(self, target: str, *keys: str) -> None:
        """Send key presses (e.g. enter, esc, ctrl+c) to an agent pane."""
        if not keys:
            return
        await self._run("agent", "send-keys", target, *keys)

    async def wait_agent(
        self,
        target: str,
        until: list[str],
        timeout_ms: int = 30000,
    ) -> AgentInfo | None:
        """Wait until an agent reaches one of the requested states."""
        args = ["agent", "wait", target, "--timeout", str(timeout_ms)]
        for state in until:
            args.extend(["--until", state])
        data = await self._run_json(*args, timeout=(timeout_ms / 1000.0) + 10.0)
        return _agent_from_result(data)
