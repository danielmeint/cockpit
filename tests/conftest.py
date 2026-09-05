"""Synthetic session fixtures — tests never touch the real ~/.copilot store."""

from __future__ import annotations

import json

import pytest

from cockpit.config import Config, get_config
from cockpit.providers import ProviderSettings
from cockpit.providers.copilot import CopilotProvider


def write_session(
    root,
    session_id: str,
    *,
    events: list[dict] | None = None,
    **workspace,
):
    """Create a Copilot-shaped session directory under ``root``."""
    session_dir = root / session_id
    session_dir.mkdir(parents=True)

    fields = {"id": session_id, "cwd": "/tmp/project", **workspace}
    session_dir.joinpath("workspace.yaml").write_text(
        "\n".join(f"{k}: {v}" for k, v in fields.items()) + "\n"
    )

    lines = [json.dumps(e) for e in (events or [])]
    session_dir.joinpath("events.jsonl").write_text("\n".join(lines) + ("\n" if lines else ""))
    return session_dir


def user_msg(content: str, *, source: str | None = None, agent: bool = False) -> dict:
    data: dict = {"content": content}
    if source is not None:
        data["source"] = source
    evt = {"type": "user.message", "timestamp": "2026-01-01T00:00:00Z", "data": data}
    if agent:
        evt["agentId"] = "agent-1"
    return evt


def assistant_msg(content: str, *, agent: bool = False) -> dict:
    evt = {"type": "assistant.message", "timestamp": "2026-01-01T00:00:01Z", "data": {"content": content}}
    if agent:
        evt["agentId"] = "agent-1"
    return evt


@pytest.fixture
def state_dir(tmp_path):
    d = tmp_path / "session-state"
    d.mkdir()
    return d


@pytest.fixture
def provider(state_dir):
    return CopilotProvider(ProviderSettings(state_dir=state_dir))


@pytest.fixture
def configured(monkeypatch, state_dir):
    """Point the whole store facade at the temporary state dir."""
    config = Config(
        providers=["copilot"],
        settings={"copilot": ProviderSettings(state_dir=state_dir)},
    )
    get_config.cache_clear()
    monkeypatch.setattr("cockpit.store.get_config", lambda: config)
    yield config
    get_config.cache_clear()
