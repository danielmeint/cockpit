"""Codex CLI backend tests (synthetic SQLite fixtures)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from cockpit.models import KIND_MESSAGE, KIND_META, KIND_THINKING, KIND_TOOL
from cockpit.providers import ProviderSettings
from cockpit.providers.codex import CodexProvider


def _init_codex_dbs(root: Path) -> tuple[sqlite3.Connection, sqlite3.Connection]:
    root.mkdir(parents=True, exist_ok=True)
    state = sqlite3.connect(str(root / "state_5.sqlite"))
    state.execute(
        """
        CREATE TABLE IF NOT EXISTS threads (
            id TEXT PRIMARY KEY,
            rollout_path TEXT NOT NULL DEFAULT "",
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            cwd TEXT NOT NULL DEFAULT "",
            title TEXT NOT NULL DEFAULT "",
            name TEXT,
            first_user_message TEXT NOT NULL DEFAULT "",
            git_branch TEXT,
            git_origin_url TEXT,
            archived INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    state.execute(
        """
        CREATE TABLE IF NOT EXISTS thread_spawn_edges (
            parent_thread_id TEXT NOT NULL,
            child_thread_id TEXT NOT NULL PRIMARY KEY,
            status TEXT NOT NULL DEFAULT "open"
        )
        """
    )
    state.commit()

    hist = sqlite3.connect(str(root / "thread_history_1.sqlite"))
    hist.execute(
        """
        CREATE TABLE IF NOT EXISTS thread_items (
            thread_id TEXT NOT NULL,
            turn_id TEXT NOT NULL,
            item_id TEXT NOT NULL,
            rollout_ordinal INTEGER NOT NULL,
            created_at_ms INTEGER NOT NULL,
            item_json TEXT NOT NULL,
            item_type TEXT NOT NULL DEFAULT "",
            PRIMARY KEY (thread_id, turn_id, item_id)
        )
        """
    )
    hist.commit()
    return state, hist


def write_codex_session(
    root: Path,
    tid: str,
    items: list[tuple[str, dict]],
    *,
    cwd: str = "/Users/daniel/projects/personal/nix-config",
    title: str = "Codex Thread",
    git_branch: str = "main",
    git_origin_url: str = "https://github.com/danielmeint/nix-config.git",
    updated_at: int = 1794000000,
    parent_id: str | None = None,
) -> None:
    state, hist = _init_codex_dbs(root)
    state.execute(
        """
        INSERT OR REPLACE INTO threads
            (id, rollout_path, created_at, updated_at, cwd, title, git_branch, git_origin_url)
        VALUES (?, "", ?, ?, ?, ?, ?, ?)
        """,
        (tid, updated_at - 60, updated_at, cwd, title, git_branch, git_origin_url),
    )
    if parent_id:
        state.execute(
            "INSERT OR REPLACE INTO thread_spawn_edges (parent_thread_id, child_thread_id) VALUES (?, ?)",
            (parent_id, tid),
        )
    state.commit()
    state.close()

    for idx, (itype, payload) in enumerate(items):
        hist.execute(
            """
            INSERT OR REPLACE INTO thread_items
                (thread_id, turn_id, item_id, rollout_ordinal, created_at_ms, item_json, item_type)
            VALUES (?, "t1", ?, ?, ?, ?, ?)
            """,
            (tid, f"i{idx}", idx, updated_at * 1000 + idx * 1000, json.dumps(payload), itype),
        )
    hist.commit()
    hist.close()


def test_codex_discovery_turns_and_prefilter(tmp_path):
    write_codex_session(
        tmp_path,
        "cx-1",
        [
            ("userMessage", {"content": [{"type": "text", "text": "Install kind via nix-darwin"}]}),
            ("reasoning", {"summary": [{"text": "Checking homebrew vs nixpkgs"}]}),
            ("commandExecution", {"command": "nix search nixpkgs#kind", "output": "found"}),
            ("fileChange", {"changes": [{"path": "modules/home/cli.nix"}]}),
            ("webSearch", {"query": "kind nix-darwin"}),
            ("agentMessage", {"text": "Added kind to cli.nix."}),
            ("contextCompaction", {"summary": "compacted"}),
            ("subAgentActivity", {"kind": "started", "agentThreadId": "cx-child"}),
        ],
        title="Install kind",
    )
    write_codex_session(
        tmp_path,
        "cx-child",
        [("userMessage", {"content": [{"type": "text", "text": "child work"}]})],
        parent_id="cx-1",
    )

    provider = CodexProvider(ProviderSettings(state_dir=tmp_path))
    assert provider.available

    sessions = list(provider.discover(compute_disk=True))
    assert [s.id for s in sessions] == ["cx-1"]
    s = sessions[0]
    assert s.repository == "danielmeint/nix-config"
    assert s.branch == "main"
    assert s.turn_count == 1
    assert s.disk_bytes > 0
    assert provider.resume_argv(s) == ["codex", "resume", "cx-1"]

    turns = list(provider.turns("cx-1"))
    assert [(t.role, t.kind, t.sidechain) for t in turns] == [
        ("user", KIND_MESSAGE, False),
        ("assistant", KIND_THINKING, False),
        ("assistant", KIND_TOOL, False),
        ("assistant", KIND_TOOL, False),
        ("assistant", KIND_TOOL, False),
        ("assistant", KIND_MESSAGE, False),
        ("user", KIND_META, False),
        ("assistant", KIND_TOOL, True),
    ]

    assert provider.candidate_ids("nix-darwin") == {"cx-1"}
    assert provider.candidate_ids("NIX-DARWIN", ignore_case=False) == set()
    assert provider.candidate_ids("NIX-DARWIN", ignore_case=True) == {"cx-1"}


def test_codex_delete_and_missing_store(tmp_path):
    missing = CodexProvider(ProviderSettings(state_dir=tmp_path / "nope"))
    assert not missing.available
    assert list(missing.discover()) == []

    write_codex_session(
        tmp_path,
        "cx-del",
        [("userMessage", {"content": [{"type": "text", "text": "remove me"}]})],
    )
    provider = CodexProvider(ProviderSettings(state_dir=tmp_path))
    freed = provider.delete("cx-del")
    assert freed > 0
    assert provider.get("cx-del") is None
