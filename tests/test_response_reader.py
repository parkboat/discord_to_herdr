"""Unit tests for the incremental session log reader and pane diff."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from herdr_discord import response_reader
from herdr_discord.response_reader import ResponseReader, diff_snapshot


def claude_entry(text: str, **extra: object) -> dict[str, object]:
    return {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}, **extra}


def write_claude(tmp_path: Path, entries: list[dict[str, object]]) -> Path:
    log = tmp_path / "claude" / "-srv-demo" / "s1.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")
    return log


@pytest.fixture
def reader(tmp_path: Path) -> ResponseReader:
    return ResponseReader(tmp_path / "claude", tmp_path / "agy")


def test_claude_returns_last_text_and_advances(tmp_path: Path, reader: ResponseReader) -> None:
    log = write_claude(
        tmp_path,
        [
            {"type": "user", "message": {"role": "user", "content": "hi"}},
            claude_entry("First answer"),
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash"}]}},
            claude_entry("Final Claude answer"),
            claude_entry("Subagent text", isSidechain=True),
        ],
    )
    batch = reader.read_new("claude", "s1")
    assert batch is not None
    assert batch.text == "Final Claude answer"
    assert batch.offset == log.stat().st_size

    # An old answer is never returned again
    again = reader.read_new("claude", "s1", batch.offset)
    assert again is not None and again.text is None

    with log.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(claude_entry("Next")) + "\n")
    newer = reader.read_new("claude", "s1", batch.offset)
    assert newer is not None and newer.text == "Next"


def test_incomplete_line_is_left_for_later(tmp_path: Path, reader: ResponseReader) -> None:
    log = write_claude(tmp_path, [claude_entry("Done")])
    complete = log.stat().st_size
    line = json.dumps(claude_entry("Half written")) + "\n"
    with log.open("a", encoding="utf-8") as fh:
        fh.write(line[:30])
    batch = reader.read_new("claude", "s1")
    assert batch is not None and (batch.text, batch.offset) == ("Done", complete)
    with log.open("a", encoding="utf-8") as fh:
        fh.write(line[30:])
    batch = reader.read_new("claude", "s1", batch.offset)
    assert batch is not None and batch.text == "Half written"


def test_since_ignores_history_of_resumed_session(tmp_path: Path, reader: ResponseReader) -> None:
    write_claude(tmp_path, [claude_entry("Old", timestamp="2026-01-01T00:00:00.000Z")])
    since = datetime(2026, 6, 1, tzinfo=timezone.utc).timestamp()
    batch = reader.read_new("claude", "s1", 0, since)
    assert batch is not None and batch.text is None and batch.offset > 0


def test_huge_log_reads_only_the_tail(
    tmp_path: Path, reader: ResponseReader, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = write_claude(tmp_path, [claude_entry(f"answer {i}") for i in range(100)])
    monkeypatch.setattr(response_reader, "MAX_READ_BYTES", 300)
    batch = reader.read_new("claude", "s1")
    assert batch is not None
    assert (batch.text, batch.offset) == ("answer 99", log.stat().st_size)


def test_truncated_file_restarts(tmp_path: Path, reader: ResponseReader) -> None:
    write_claude(tmp_path, [claude_entry("Fresh")])
    batch = reader.read_new("claude", "s1", 10**9)
    assert batch is not None and batch.text == "Fresh"


@pytest.mark.parametrize("session_id", [None, "missing", "../s1", "*"])
def test_unknown_or_unsafe_session_has_no_log(
    tmp_path: Path, reader: ResponseReader, session_id: str | None
) -> None:
    write_claude(tmp_path, [claude_entry("x")])
    assert reader.read_new("claude", session_id) is None
    assert reader.log_size("claude", session_id) is None


def test_agy_uses_untruncated_transcript(tmp_path: Path, reader: ResponseReader) -> None:
    logs = tmp_path / "agy" / "s2" / ".system_generated" / "logs"
    logs.mkdir(parents=True)
    step = {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-30T04:13:31Z"}
    compact = [
        {**step, "content": "Short...", "truncated_fields": ["content"]},
        {**step, "step_index": 2, "tool_calls": []},
    ]
    (logs / "transcript.jsonl").write_text(
        "".join(json.dumps(e) + "\n" for e in compact), encoding="utf-8"
    )
    (logs / "transcript_full.jsonl").write_text(
        json.dumps({**step, "content": "Full Agy response."}) + "\n", encoding="utf-8"
    )
    batch = reader.read_new("agy", "s2")
    assert batch is not None and batch.text == "Full Agy response."


def test_pane_diff_strips_ansi() -> None:
    prev = "prompt> hello\nold line"
    curr = "prompt> hello\nold line\n\x1b[32mnew line 1\x1b[0m\nnew line 2"
    assert diff_snapshot(prev, curr) == "new line 1\nnew line 2"
