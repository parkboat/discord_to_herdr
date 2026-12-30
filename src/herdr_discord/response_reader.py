"""Incremental session log reader with terminal snapshot diff helpers."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")

# Session logs can reach hundreds of megabytes; never parse more than this at once.
MAX_READ_BYTES = 64 * 1024 * 1024

# Agy timestamps have one-second resolution, so allow slack when filtering by time.
_TIMESTAMP_SLACK_SECONDS = 2.0


def strip_ansi(text: str) -> str:
    """Remove ANSI escape sequences from terminal output."""
    return _ANSI_ESCAPE_RE.sub("", text)


def diff_snapshot(previous: str | None, current: str) -> str:
    """Extract newly appended lines between previous and current terminal snapshots."""
    clean_curr = strip_ansi(current).strip()
    if not previous:
        return clean_curr

    clean_prev = strip_ansi(previous).strip()
    if not clean_prev:
        return clean_curr
    if clean_curr == clean_prev:
        return ""

    prev_lines = clean_prev.splitlines()
    curr_lines = clean_curr.splitlines()

    # Find longest suffix of prev_lines that matches a prefix of curr_lines
    max_overlap = min(len(prev_lines), len(curr_lines))
    for overlap in range(max_overlap, 0, -1):
        if prev_lines[-overlap:] == curr_lines[:overlap]:
            return "\n".join(curr_lines[overlap:]).strip()

    # Fallback: find last occurrence of the last previous line
    anchor = prev_lines[-1]
    for idx in range(len(curr_lines) - 1, -1, -1):
        if curr_lines[idx] == anchor:
            return "\n".join(curr_lines[idx + 1 :]).strip()

    return clean_curr


@dataclass(slots=True)
class LogBatch:
    """Result of reading a session log from an offset."""

    text: str | None
    offset: int


def _parse_timestamp(value: Any) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value).timestamp()
    except ValueError:
        return None


def _claude_text(entry: dict[str, Any]) -> str | None:
    """Return assistant text from a Claude Code log entry."""
    if entry.get("type") != "assistant" or entry.get("isSidechain"):
        return None
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return content.strip() or None
    if not isinstance(content, list):
        return None
    parts = [
        block["text"].strip()
        for block in content
        if isinstance(block, dict)
        and block.get("type") == "text"
        and isinstance(block.get("text"), str)
    ]
    return "\n".join(p for p in parts if p) or None


def _agy_text(entry: dict[str, Any]) -> str | None:
    """Return assistant text from an Agy transcript entry."""
    if entry.get("type") != "PLANNER_RESPONSE":
        return None
    content = entry.get("content") or entry.get("response")
    return content.strip() or None if isinstance(content, str) else None


class ResponseReader:
    """Reads assistant responses appended to local Claude and Agy session logs.

    All methods do blocking file I/O and must be called through asyncio.to_thread.
    """

    def __init__(
        self,
        claude_projects_dir: str | Path | None = None,
        agy_brain_dir: str | Path | None = None,
    ) -> None:
        self._claude_projects_dir = (
            Path(claude_projects_dir).expanduser()
            if claude_projects_dir
            else Path.home() / ".claude" / "projects"
        )
        self._agy_brain_dir = (
            Path(agy_brain_dir).expanduser()
            if agy_brain_dir
            else Path.home() / ".gemini" / "antigravity-cli" / "brain"
        )

    def _find_log(self, agent_kind: str, session_id: str | None) -> Path | None:
        # The ID becomes part of a path and glob pattern, so accept plain names only
        if not session_id or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", session_id):
            return None
        kind = agent_kind.lower()
        try:
            if kind == "claude":
                matches = list(self._claude_projects_dir.glob(f"*/{session_id}.jsonl"))
                return max(matches, key=lambda p: p.stat().st_mtime, default=None)
            if kind == "agy":
                path = (
                    self._agy_brain_dir
                    / session_id
                    / ".system_generated"
                    / "logs"
                    / "transcript.jsonl"
                )
                return path if path.is_file() else None
        except OSError:
            return None
        return None

    def log_size(self, agent_kind: str, session_id: str | None) -> int | None:
        """Return the current log size, or None when no log exists."""
        path = self._find_log(agent_kind, session_id)
        try:
            return path.stat().st_size if path else None
        except OSError:
            return None

    def read_new(
        self,
        agent_kind: str,
        session_id: str | None,
        offset: int = 0,
        since: float | None = None,
    ) -> LogBatch | None:
        """Return the last assistant text written after offset, or None without a log.

        When since is given, entries with an older timestamp are ignored. The returned
        offset never moves past an incomplete trailing line.
        """
        path = self._find_log(agent_kind, session_id)
        if path is None:
            return None

        is_claude = agent_kind.lower() == "claude"
        marker = b'"assistant"' if is_claude else b"PLANNER_RESPONSE"
        extract = _claude_text if is_claude else _agy_text
        last_text: str | None = None
        last_entry: dict[str, Any] = {}

        try:
            size = path.stat().st_size
            if offset > size:
                # The file was replaced or truncated
                offset = 0
            if offset == size:
                return LogBatch(None, offset)

            with path.open("rb") as fh:
                start = max(offset, size - MAX_READ_BYTES)
                fh.seek(start)
                position = start
                if start > offset:
                    # Landed mid-line after skipping ahead
                    position += len(fh.readline())

                for raw in fh:
                    entry: Any = None
                    complete = raw.endswith(b"\n")
                    if marker in raw or not complete:
                        try:
                            entry = json.loads(raw)
                        except ValueError:
                            if not complete:
                                break
                    position += len(raw)
                    if not isinstance(entry, dict):
                        continue
                    text = extract(entry)
                    if text is None:
                        continue
                    if since is not None:
                        stamp = _parse_timestamp(entry.get("timestamp") or entry.get("created_at"))
                        if stamp is not None and stamp < since - _TIMESTAMP_SLACK_SECONDS:
                            continue
                    last_text, last_entry = text, entry
        except OSError:
            return None

        if last_text and not is_claude and "content" in (last_entry.get("truncated_fields") or []):
            full = self._lookup_agy_full_step(
                path.with_name("transcript_full.jsonl"), last_entry.get("step_index")
            )
            last_text = full or last_text
        return LogBatch(last_text, position)

    @staticmethod
    def _lookup_agy_full_step(full_path: Path, step_index: Any) -> str | None:
        """Fetch untruncated content for a step from transcript_full.jsonl."""
        if step_index is None:
            return None
        try:
            with full_path.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if "PLANNER_RESPONSE" not in line:
                        continue
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(entry, dict) and entry.get("step_index") == step_index:
                        text = _agy_text(entry)
                        if text:
                            return text
        except OSError:
            return None
        return None
