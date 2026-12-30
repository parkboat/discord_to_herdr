"""Unit tests for async SQLite Database repository."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from herdr_discord.db import Database


async def test_db_settings_workspaces_and_agents(tmp_path: Path) -> None:
    db = Database(tmp_path / "test.db")
    await db.connect()

    try:
        # Default PC Sync is enabled
        assert await db.is_pc_sync_enabled() is True
        await db.set_pc_sync_enabled(False)
        assert await db.is_pc_sync_enabled() is False

        # Workspace CRUD
        await db.upsert_workspace("w1", "demo", discord_channel_id=1001)
        await db.set_workspace_control_message("w1", 2001)
        ws = await db.get_workspace_by_channel(1001)
        assert ws is not None
        assert ws.workspace_id == "w1"
        assert ws.control_message_id == 2001

        # Agent CRUD
        await db.upsert_agent(
            pane_id="w1:p1",
            workspace_id="w1",
            agent_kind="agy",
            name="agy-1",
            cwd="/srv/projects/demo",
            session_id="sess-1",
            discord_channel_id=3001,
            last_state_seq=10,
            last_status="idle",
        )
        agent = await db.get_agent_by_channel(3001)
        assert agent is not None
        assert agent.pane_id == "w1:p1"
        assert agent.last_state_seq == 10

        await db.update_agent_state("w1:p1", last_state_seq=15, last_status="blocked")
        updated = await db.get_agent("w1:p1")
        assert updated is not None
        assert updated.last_state_seq == 15
        assert updated.last_status == "blocked"

        await db.mark_agent_closed("w1:p1")
        assert await db.list_active_agents("w1") == []

        await db.mark_workspace_closed("w1")
        assert await db.list_active_workspaces() == []
    finally:
        await db.close()


async def test_home_directory_is_expanded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    db = Database("~/data/bridge.db")
    await db.connect()
    await db.close()
    assert (tmp_path / "data" / "bridge.db").is_file()


async def test_old_database_is_upgraded(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as conn:
        conn.execute(
            """
            CREATE TABLE agents (
                pane_id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL, agent_kind TEXT NOT NULL,
                name TEXT, cwd TEXT, session_id TEXT, discord_thread_id INTEGER UNIQUE,
                last_state_seq INTEGER NOT NULL DEFAULT 0,
                last_status TEXT NOT NULL DEFAULT 'unknown',
                status TEXT NOT NULL DEFAULT 'active', updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "INSERT INTO agents (pane_id, workspace_id, agent_kind, updated_at) "
            "VALUES ('w1:p1', 'w1', 'claude', 'now')"
        )
    conn.close()

    db = Database(path)
    await db.connect()
    try:
        agent = await db.get_agent("w1:p1")
        assert agent is not None
        assert (agent.last_approval_seq, agent.log_offset, agent.log_since) == (-1, 0, None)
        await db.set_log_cursor("w1:p1", "sess", 42, 1.5)
        await db.set_last_approval_seq("w1:p1", 9)
        agent = await db.get_agent("w1:p1")
        assert (agent.log_session_id, agent.log_offset, agent.last_approval_seq) == ("sess", 42, 9)
    finally:
        await db.close()
