"""Unit tests for configuration, path checks, and presets."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from herdr_discord.config import AppConfig


def make_config(tmp_path: Path) -> AppConfig:
    return AppConfig.model_validate(
        {
            "discord": {"token": "SECRET", "guild_id": 1},
            "workspaces": {"scan_roots": [str(tmp_path)], "allowed_root_dirs": [str(tmp_path)]},
        }
    )


def test_token_is_never_printed(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    assert "SECRET" not in repr(config)
    assert config.discord.token.get_secret_value() == "SECRET"
    with pytest.raises(ValidationError) as exc_info:
        AppConfig.model_validate({"discord": {"token": "SECRET"}})
    assert "SECRET" not in str(exc_info.value)


@pytest.mark.parametrize("path", ["~no-such-user-zz/x", "bad\0path", "/etc", "{root}/../.."])
def test_bad_paths_are_rejected_without_crashing(tmp_path: Path, path: str) -> None:
    config = make_config(tmp_path)
    path = path.replace("{root}", str(tmp_path))
    assert config.is_path_allowed(path) is False
    with pytest.raises(ValueError):
        config.resolve_workspace_dir(path)


def test_resolve_workspace_dir(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    (tmp_path / "app").mkdir()
    (tmp_path / "escape").symlink_to("/etc")
    assert config.resolve_workspace_dir(f" {tmp_path}/app ") == (tmp_path / "app").resolve()
    for bad in ("relative/app", f"{tmp_path}/missing", f"{tmp_path}/escape"):
        with pytest.raises(ValueError):
            config.resolve_workspace_dir(bad)


def test_long_paths_get_short_unique_keys(tmp_path: Path) -> None:
    base = tmp_path / ("a" * 100)
    base.mkdir()
    for index in range(30):
        (base / f"project-{index:02}").mkdir()
    config = make_config(tmp_path)
    config.workspaces.scan_roots = [str(base)]

    presets = config.discover_workspace_presets(limit=None)
    assert len(presets) == 30
    assert len({p.key for p in presets}) == 30
    assert all(len(p.key) <= 100 for p in presets)
    assert config.find_preset(presets[29].key) == presets[29]
    assert config.find_preset("unknown") is None
    assert len(config.discover_workspace_presets()) == 25
