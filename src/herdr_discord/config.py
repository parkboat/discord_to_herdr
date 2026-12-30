"""Configuration loader and path validation for Herdr Discord bridge."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, SecretStr


class _SafeModel(BaseModel):
    """Base model that never echoes raw input values (such as the token) in errors."""

    model_config = ConfigDict(hide_input_in_errors=True)


class DiscordConfig(_SafeModel):
    """Discord bot and channel configuration."""

    token: SecretStr
    guild_id: int
    allowed_user_ids: list[int] = Field(default_factory=list)
    control_category_name: str = "CONTROL"
    control_channel_name: str = "control-panel"
    archive_category_name: str = "ARCHIVE"


class HerdrConfig(_SafeModel):
    """Herdr CLI and agent execution configuration."""

    binary: str = "herdr"
    sync_interval_seconds: float = 5.0
    prompt_timeout_ms: int = 300000
    agent_start_timeout_ms: int = 30000
    default_agent_args: dict[str, list[str]] = Field(
        default_factory=lambda: {
            "claude": ["--dangerously-skip-permissions"],
            "agy": ["--dangerously-skip-permissions", "--mode", "accept-edits"],
        }
    )


class PresetConfig(_SafeModel):
    """Workspace folder preset entry."""

    label: str
    cwd: str

    @property
    def key(self) -> str:
        """Short stable identifier that fits Discord's 100-char select value limit."""
        return hashlib.sha256(self.cwd.encode("utf-8")).hexdigest()[:16]


class WorkspacesConfig(_SafeModel):
    """Workspace directory scanning and security boundary configuration."""

    scan_roots: list[str] = Field(default_factory=lambda: ["~/work"])
    allowed_root_dirs: list[str] = Field(default_factory=lambda: ["~/work"])
    presets: list[PresetConfig] = Field(default_factory=list)


class DatabaseConfig(_SafeModel):
    """SQLite database configuration."""

    path: str = "./herdr_discord.db"


class UsageConfig(_SafeModel):
    """Plan usage display on the control panel."""

    refresh_seconds: float = 300.0


class AppConfig(_SafeModel):
    """Top-level application configuration."""

    discord: DiscordConfig
    herdr: HerdrConfig = Field(default_factory=HerdrConfig)
    workspaces: WorkspacesConfig = Field(default_factory=WorkspacesConfig)
    database: DatabaseConfig = Field(default_factory=DatabaseConfig)
    usage: UsageConfig = Field(default_factory=UsageConfig)

    def is_user_allowed(self, user_id: int) -> bool:
        """Return True if the Discord user ID is in the whitelist."""
        return user_id in self.discord.allowed_user_ids

    def is_path_allowed(self, target_path: str | Path) -> bool:
        """Return True if target_path resolves inside any allowed_root_dirs."""
        try:
            resolved_target = Path(target_path).expanduser().resolve()
        except (OSError, RuntimeError, ValueError):
            # RuntimeError: unknown "~user"; ValueError: embedded null byte
            return False

        for root in self.workspaces.allowed_root_dirs:
            try:
                resolved_root = Path(root).expanduser().resolve()
            except (OSError, RuntimeError, ValueError):
                continue
            if resolved_target == resolved_root or resolved_target.is_relative_to(resolved_root):
                return True
        return False

    def resolve_workspace_dir(self, raw_path: str) -> Path:
        """Return the resolved directory, or raise ValueError with a user-facing reason."""
        try:
            expanded = Path(raw_path.strip()).expanduser()
            if not expanded.is_absolute():
                raise ValueError("Path must be absolute.")
            resolved = expanded.resolve()
            if not self.is_path_allowed(resolved):
                raise ValueError("Path is outside allowed_root_dirs.")
            if not resolved.is_dir():
                raise ValueError("Directory does not exist.")
        except (OSError, RuntimeError) as exc:
            raise ValueError("Path could not be resolved.") from exc
        return resolved

    def find_preset(self, key: str) -> PresetConfig | None:
        """Look up a preset by the key stored in a select option."""
        presets = self.discover_workspace_presets(limit=None)
        return next((p for p in presets if p.key == key), None)

    def discover_workspace_presets(self, limit: int | None = 25) -> list[PresetConfig]:
        """Collect explicit presets and immediate subdirectories under scan_roots."""
        seen_paths: set[str] = set()
        results: list[PresetConfig] = []

        for preset in self.workspaces.presets:
            try:
                resolved = str(Path(preset.cwd).expanduser().resolve())
            except (OSError, RuntimeError, ValueError):
                continue
            if resolved not in seen_paths and self.is_path_allowed(resolved):
                seen_paths.add(resolved)
                results.append(PresetConfig(label=preset.label, cwd=resolved))

        for root in self.workspaces.scan_roots:
            try:
                root_path = Path(root).expanduser()
                if not root_path.is_dir():
                    continue
                children = sorted(
                    (p for p in root_path.iterdir() if p.is_dir() and not p.name.startswith(".")),
                    key=lambda p: p.name.lower(),
                )
            except (OSError, RuntimeError, ValueError):
                continue

            for child in children:
                resolved = str(child.resolve())
                if resolved not in seen_paths and self.is_path_allowed(resolved):
                    seen_paths.add(resolved)
                    results.append(PresetConfig(label=child.name, cwd=resolved))
                if limit is not None and len(results) >= limit:
                    return results[:limit]

        return results[:limit]


def load_config(config_path: str | Path | None = None) -> AppConfig:
    """Load AppConfig from a YAML file path or HERDR_DISCORD_CONFIG env var."""
    path_str = str(config_path) if config_path else os.environ.get("HERDR_DISCORD_CONFIG", "config.yaml")
    path = Path(path_str).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"Configuration file not found: {path}")

    with path.open("r", encoding="utf-8") as fh:
        raw: dict[str, Any] = yaml.safe_load(fh) or {}

    return AppConfig.model_validate(raw)
