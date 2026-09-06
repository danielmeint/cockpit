"""Config parsing, including the pre-provider-layer format."""

from __future__ import annotations

from pathlib import Path

from cockpit.config import Config
from cockpit.providers import registered_names


def _write(tmp_path, body: str) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(body)
    return path


def test_missing_config_is_all_defaults(tmp_path):
    config = Config.load(tmp_path / "absent.toml")
    assert config.providers == []
    assert config.settings_for("copilot").resume_args == []
    # With no config, every registered backend is used, in a stable order.
    assert config.order() == sorted(registered_names())
    assert {"copilot", "claude"} <= set(config.order())


def test_legacy_copilot_args_still_apply(tmp_path):
    config = Config.load(_write(tmp_path, 'copilot_args = ["--yolo"]\n'))
    assert config.settings_for("copilot").resume_args == ["--yolo"]


def test_provider_list_selects_and_orders(tmp_path):
    config = Config.load(_write(tmp_path, 'providers = ["claude", "copilot"]\n'))
    assert config.order() == ["claude", "copilot"]


def test_provider_tables_configure_each_backend(tmp_path):
    config = Config.load(
        _write(
            tmp_path,
            """
[providers.copilot]
resume_args = ["--yolo"]
state_dir = "/tmp/elsewhere"

[providers.claude]
enabled = false
""",
        )
    )
    copilot = config.settings_for("copilot")
    assert copilot.resume_args == ["--yolo"]
    assert copilot.state_dir == Path("/tmp/elsewhere")
    assert config.settings_for("claude").enabled is False
    assert set(config.order()) == {"copilot", "claude"}


def test_explicit_tables_win_over_legacy_key(tmp_path):
    config = Config.load(
        _write(tmp_path, 'copilot_args = ["--old"]\n\n[providers.copilot]\nresume_args = ["--new"]\n')
    )
    assert config.settings_for("copilot").resume_args == ["--new"]


def test_malformed_config_does_not_crash(tmp_path):
    assert Config.load(_write(tmp_path, "this is not toml {{{")).providers == []
