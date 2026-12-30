"""Async SQLite repository for Herdr <-> Discord state mapping."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import aiosqlite


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(slots=True)
class WorkspaceRecord:
    """Persisted workspace-to-Discord category and control channel mapping."""

    workspace_id: str
    label: str
    discord_channel_id: int | None
    control_message_id: int | None
    status: str
    updated_at: str
    discord_category_id: int | None = None


@dataclass(slots=True)
class AgentRecord:
    """Persisted agent pane-to-Discord channel mapping.

    discord_thread_id is only set for agents that still have a thread from the old layout.
    """

    pane_id: str
    workspace_id: str
    agent_kind: str
    name: str | None
    cwd: str | None
    session_id: str | None
    discord_thread_id: int | None
    last_state_seq: int
    last_status: str
    status: str
    updated_at: str
    last_approval_seq: int = -1
    log_session_id: str | None = None
    log_offset: int = 0
    log_since: float | None = None
    discord_channel_id: int | None = None


class Database:
    """Async SQLite repository managing settings, workspaces, and agents."""

    def __init__(self, db_path: str | Path) -> None:
        raw = str(db_path)
        self._db_path = raw if raw == ":memory:" else str(Path(raw).expanduser())
        self._conn: aiosqlite.Connection | None = None

    async def connect(self) -> None:
        """Open the SQLite connection and ensure schema exists."""
        if self._db_path != ":memory:":
            Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self._db_path)
        self._conn.row_factory = aiosqlite.Row
        await self.init_schema()

    async def close(self) -> None:
        """Close the SQLite connection."""
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database is not connected")
        return self._conn

    async def init_schema(self) -> None:
        """Create required tables if they do not exist."""
        await self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS workspaces (
                workspace_id TEXT PRIMARY KEY,
                label TEXT NOT NULL,
                discord_channel_id INTEGER UNIQUE,
                control_message_id INTEGER,
                status TEXT NOT NULL DEFAULT 'active',
                updated_at TEXT NOT NULL,
                discord_category_id INTEGER
            );

            CREATE TABLE IF NOT EXISTS agents (
                pane_id TEXT PRIMARY KEY,
                workspace_id TEXT NOT NULL,
                agent_kind TEXT NOT NULL,
                name TEXT,
                cwd TEXT,
                session_id TEXT,
                discord_thread_id INTEGER UNIQUE,
                last_state_seq INTEGER NOT NULL DEFAULT 0,
                last_status TEXT NOT NULL DEFAULT 'unknown',
                status TEXT NOT NULL DEFAULT 'active',
                updated_at TEXT NOT NULL,
                last_approval_seq INTEGER NOT NULL DEFAULT -1,
                log_session_id TEXT,
                log_offset INTEGER NOT NULL DEFAULT 0,
                log_since REAL,
                discord_channel_id INTEGER
            );
            """
        )
        await self._add_missing_columns("workspaces", {"discord_category_id": "INTEGER"})
        await self._add_missing_columns(
            "agents",
            {
                "last_approval_seq": "INTEGER NOT NULL DEFAULT -1",
                "log_session_id": "TEXT",
                "log_offset": "INTEGER NOT NULL DEFAULT 0",
                "log_since": "REAL",
                "discord_channel_id": "INTEGER",
            },
        )
        await self.conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS agents_channel ON agents (discord_channel_id)"
        )
        await self.conn.commit()

    async def _add_missing_columns(self, table: str, columns: dict[str, str]) -> None:
        """Upgrade databases created before these columns existed."""
        async with self.conn.execute(f"PRAGMA table_info({table})") as cursor:
            existing = {row["name"] for row in await cursor.fetchall()}
        for name, ddl in columns.items():
            if name not in existing:
                await self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")

    async def get_setting(self, key: str, default: str | None = None) -> str | None:
        """Retrieve a setting value by key."""
        async with self.conn.execute("SELECT value FROM settings WHERE key = ?", (key,)) as cursor:
            row = await cursor.fetchone()
            return row["value"] if row is not None else default

    async def set_setting(self, key: str, value: str) -> None:
        """Insert or update a setting value."""
        await self.conn.execute(
            """
            INSERT INTO settings (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (key, value),
        )
        await self.conn.commit()

    async def is_pc_sync_enabled(self) -> bool:
        """Return True if PC Sync is enabled (defaults to True)."""
        val = await self.get_setting("pc_sync_enabled", "true")
        return val.lower() == "true"

    async def set_pc_sync_enabled(self, enabled: bool) -> None:
        """Persist PC Sync ON/OFF state."""
        await self.set_setting("pc_sync_enabled", "true" if enabled else "false")

    async def upsert_workspace(
        self,
        workspace_id: str,
        label: str,
        discord_channel_id: int | None = None,
        control_message_id: int | None = None,
        status: str = "active",
        discord_category_id: int | None = None,
    ) -> None:
        """Insert or update a workspace mapping."""
        now = _utc_now_iso()
        await self.conn.execute(
            """
            INSERT INTO workspaces (
                workspace_id, label, discord_channel_id, control_message_id, status, updated_at,
                discord_category_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(workspace_id) DO UPDATE SET
                label = excluded.label,
                discord_channel_id = COALESCE(excluded.discord_channel_id, workspaces.discord_channel_id),
                control_message_id = COALESCE(excluded.control_message_id, workspaces.control_message_id),
                discord_category_id = COALESCE(excluded.discord_category_id, workspaces.discord_category_id),
                status = excluded.status,
                updated_at = excluded.updated_at
            """,
            (
                workspace_id,
                label,
                discord_channel_id,
                control_message_id,
                status,
                now,
                discord_category_id,
            ),
        )
        await self.conn.commit()

    async def set_workspace_control_message(self, workspace_id: str, message_id: int) -> None:
        """Update the pinned control card message ID for a workspace."""
        await self.conn.execute(
            "UPDATE workspaces SET control_message_id = ?, updated_at = ? WHERE workspace_id = ?",
            (message_id, _utc_now_iso(), workspace_id),
        )
        await self.conn.commit()

    async def get_workspace(self, workspace_id: str) -> WorkspaceRecord | None:
        """Fetch a workspace record by workspace_id."""
        async with self.conn.execute(
            "SELECT * FROM workspaces WHERE workspace_id = ?", (workspace_id,)
        ) as cursor:
            row = await cursor.fetchone()
            return self._row_to_workspace(row) if row is not None else None

    async def get_workspace_by_channel(self, discord_channel_id: int) -> WorkspaceRecord | None:
        """Fetch a workspace record by its Discord channel ID."""
        async with self.conn.execute(
            "SELECT * FROM workspaces WHERE discord_channel_id = ?", (discord_channel_id,)
        ) as cursor:
            row = await cursor.fetchone()
            return self._row_to_workspace(row) if row is not None else None

    async def list_active_workspaces(self) -> list[WorkspaceRecord]:
        """List all workspaces currently marked active."""
        return await self.list_workspaces("active")

    async def list_workspaces(self, status: str) -> list[WorkspaceRecord]:
        """List workspaces with the given status: active, closed, or archived."""
        async with self.conn.execute(
            "SELECT * FROM workspaces WHERE status = ? ORDER BY workspace_id", (status,)
        ) as cursor:
            rows = await cursor.fetchall()
            return [self._row_to_workspace(r) for r in rows]

    async def mark_workspace_closed(self, workspace_id: str) -> None:
        """Mark a workspace as closed without deleting its history."""
        await self.conn.execute(
            "UPDATE workspaces SET status = 'closed', updated_at = ? WHERE workspace_id = ?",
            (_utc_now_iso(), workspace_id),
        )
        await self.conn.commit()

    async def upsert_agent(
        self,
        pane_id: str,
        workspace_id: str,
        agent_kind: str,
        name: str | None = None,
        cwd: str | None = None,
        session_id: str | None = None,
        discord_channel_id: int | None = None,
        last_state_seq: int = 0,
        last_status: str = "unknown",
        status: str = "active",
    ) -> None:
        """Insert or update an agent pane mapping."""
        now = _utc_now_iso()
        await self.conn.execute(
            """
            INSERT INTO agents (
                pane_id, workspace_id, agent_kind, name, cwd, session_id,
                discord_channel_id, last_state_seq, last_status, status, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(pane_id) DO UPDATE SET
                workspace_id = excluded.workspace_id,
                agent_kind = excluded.agent_kind,
                name = COALESCE(excluded.name, agents.name),
                cwd = COALESCE(excluded.cwd, agents.cwd),
                session_id = COALESCE(excluded.session_id, agents.session_id),
                discord_channel_id = COALESCE(excluded.discord_channel_id, agents.discord_channel_id),
                last_state_seq = excluded.last_state_seq,
                last_status = excluded.last_status,
                status = excluded.status,
                updated_at = excluded.updated_at
            """,
            (
                pane_id,
                workspace_id,
                agent_kind,
                name,
                cwd,
                session_id,
                discord_channel_id,
                last_state_seq,
                last_status,
                status,
                now,
            ),
        )
        await self.conn.commit()

    async def get_agent(self, pane_id: str) -> AgentRecord | None:
        """Fetch an agent record by pane_id."""
        async with self.conn.execute("SELECT * FROM agents WHERE pane_id = ?", (pane_id,)) as cursor:
            row = await cursor.fetchone()
            return self._row_to_agent(row) if row is not None else None

    async def get_agent_by_channel(self, discord_channel_id: int) -> AgentRecord | None:
        """Fetch an agent record by its Discord channel ID."""
        async with self.conn.execute(
            "SELECT * FROM agents WHERE discord_channel_id = ?", (discord_channel_id,)
        ) as cursor:
            row = await cursor.fetchone()
            return self._row_to_agent(row) if row is not None else None

    async def list_active_agents(self, workspace_id: str | None = None) -> list[AgentRecord]:
        """List all active agents, optionally filtered by workspace_id."""
        if workspace_id is not None:
            query = "SELECT * FROM agents WHERE status = 'active' AND workspace_id = ? ORDER BY pane_id"
            params: tuple[object, ...] = (workspace_id,)
        else:
            query = "SELECT * FROM agents WHERE status = 'active' ORDER BY pane_id"
            params = ()
        async with self.conn.execute(query, params) as cursor:
            rows = await cursor.fetchall()
            return [self._row_to_agent(r) for r in rows]

    async def update_agent_state(
        self,
        pane_id: str,
        last_state_seq: int,
        last_status: str,
        session_id: str | None = None,
    ) -> None:
        """Update agent state sequence, status, and optional session ID."""
        await self.conn.execute(
            """
            UPDATE agents
            SET last_state_seq = ?,
                last_status = ?,
                session_id = COALESCE(?, session_id),
                updated_at = ?
            WHERE pane_id = ?
            """,
            (last_state_seq, last_status, session_id, _utc_now_iso(), pane_id),
        )
        await self.conn.commit()

    async def set_last_approval_seq(self, pane_id: str, seq: int) -> None:
        """Remember which blocked state already has an approval card."""
        await self.conn.execute(
            "UPDATE agents SET last_approval_seq = ? WHERE pane_id = ?", (seq, pane_id)
        )
        await self.conn.commit()

    async def set_log_cursor(
        self, pane_id: str, session_id: str | None, offset: int, since: float
    ) -> None:
        """Persist how far the agent's session log has been delivered to Discord."""
        await self.conn.execute(
            """
            UPDATE agents SET log_session_id = ?, log_offset = ?, log_since = ?
            WHERE pane_id = ?
            """,
            (session_id, offset, since, pane_id),
        )
        await self.conn.commit()

    async def mark_agent_closed(self, pane_id: str) -> None:
        """Mark an agent pane as closed without deleting its channel mapping."""
        await self.conn.execute(
            "UPDATE agents SET status = 'closed', updated_at = ? WHERE pane_id = ?",
            (_utc_now_iso(), pane_id),
        )
        await self.conn.commit()

    async def list_agents(self, status: str) -> list[AgentRecord]:
        """List agents with the given status: active, closed, or archived."""
        async with self.conn.execute(
            "SELECT * FROM agents WHERE status = ? ORDER BY pane_id", (status,)
        ) as cursor:
            return [self._row_to_agent(r) for r in await cursor.fetchall()]

    async def mark_agent_archived(self, pane_id: str) -> None:
        """Record that the channel of a closed agent needs no more work."""
        await self.conn.execute(
            "UPDATE agents SET status = 'archived', updated_at = ? WHERE pane_id = ?",
            (_utc_now_iso(), pane_id),
        )
        await self.conn.commit()

    async def mark_workspace_archived(self, workspace_id: str) -> None:
        """Record that the category of a closed workspace needs no more work."""
        await self.conn.execute(
            "UPDATE workspaces SET status = 'archived', updated_at = ? WHERE workspace_id = ?",
            (_utc_now_iso(), workspace_id),
        )
        await self.conn.commit()

    async def forget_channel(self, discord_channel_id: int) -> None:
        """Drop every mapping to a channel that was deleted from the archive."""
        for table in ("agents", "workspaces"):
            await self.conn.execute(
                f"UPDATE {table} SET discord_channel_id = NULL WHERE discord_channel_id = ?",
                (discord_channel_id,),
            )
        await self.conn.commit()

    async def clear_agent_thread(self, pane_id: str) -> None:
        """Forget the old-layout thread of an agent that now has a channel."""
        await self.conn.execute(
            "UPDATE agents SET discord_thread_id = NULL WHERE pane_id = ?", (pane_id,)
        )
        await self.conn.commit()

    @staticmethod
    def _row_to_workspace(row: aiosqlite.Row) -> WorkspaceRecord:
        return WorkspaceRecord(
            workspace_id=row["workspace_id"],
            label=row["label"],
            discord_channel_id=row["discord_channel_id"],
            control_message_id=row["control_message_id"],
            status=row["status"],
            updated_at=row["updated_at"],
            discord_category_id=row["discord_category_id"],
        )

    @staticmethod
    def _row_to_agent(row: aiosqlite.Row) -> AgentRecord:
        return AgentRecord(
            pane_id=row["pane_id"],
            workspace_id=row["workspace_id"],
            agent_kind=row["agent_kind"],
            name=row["name"],
            cwd=row["cwd"],
            session_id=row["session_id"],
            discord_thread_id=row["discord_thread_id"],
            last_state_seq=row["last_state_seq"],
            last_status=row["last_status"],
            status=row["status"],
            updated_at=row["updated_at"],
            last_approval_seq=row["last_approval_seq"],
            log_session_id=row["log_session_id"],
            log_offset=row["log_offset"],
            log_since=row["log_since"],
            discord_channel_id=row["discord_channel_id"],
        )
