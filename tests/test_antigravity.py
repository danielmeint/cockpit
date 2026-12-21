"""Antigravity CLI backend tests (synthetic SQLite + JSONL fixtures)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from cockpit.models import KIND_MESSAGE, KIND_META, KIND_THINKING, KIND_TOOL
from cockpit.providers import ProviderSettings
from cockpit.providers.antigravity import AntigravityProvider, classify_workspaces


def _init_summaries_db(root: Path) -> sqlite3.Connection:
    root.mkdir(parents=True, exist_ok=True)
    db = root / "conversation_summaries.db"
    con = sqlite3.connect(str(db))
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS conversation_summaries (
            conversation_id TEXT PRIMARY KEY,
            title TEXT NOT NULL DEFAULT "",
            preview TEXT NOT NULL DEFAULT "",
            step_count INTEGER NOT NULL DEFAULT 0,
            last_modified_time DATETIME NOT NULL,
            workspace_uris TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT "",
            parent_conversation_id TEXT NOT NULL DEFAULT ""
        )
        """
    )
    con.commit()
    return con


def write_agy_session(
    root: Path,
    cid: str,
    steps: list[dict],
    *,
    title: str = "AGY Session",
    workspaces: list[str] | None = None,
    status: str = "CASCADE_RUN_STATUS_IDLE",
    parent: str = "",
    modified: str = "2026-12-20 10:00:00+00:00",
    annotation_title: str | None = None,
    full: bool = True,
) -> Path:
    con = _init_summaries_db(root)
    uris = json.dumps(workspaces or ["file:///Users/daniel/projects/personal"])
    con.execute(
        """
        INSERT OR REPLACE INTO conversation_summaries
            (conversation_id, title, workspace_uris, status, parent_conversation_id, last_modified_time)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (cid, title, uris, status, parent, modified),
    )
    con.commit()
    con.close()

    logs = root / "brain" / cid / ".system_generated" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    tpath = logs / ("transcript_full.jsonl" if full else "transcript.jsonl")
    tpath.write_text("".join(json.dumps(s) + "\n" for s in steps))

    conv_dir = root / "conversations"
    conv_dir.mkdir(exist_ok=True)
    (conv_dir / f"{cid}.db").write_bytes(b"x" * 2048)

    if annotation_title is not None:
        ann_dir = root / "annotations"
        ann_dir.mkdir(exist_ok=True)
        (ann_dir / f"{cid}.pbtxt").write_text(f'title:"{annotation_title}"\n')

    return tpath


def agy_user(text: str, *, source: str = "USER_EXPLICIT", wrapped: bool = True) -> dict:
    body = f"<USER_REQUEST>\n{text}\n</USER_REQUEST>" if wrapped else text
    return {
        "step_index": 0,
        "type": "USER_INPUT",
        "source": source,
        "created_at": "2026-12-20T09:59:00Z",
        "content": body,
    }


def agy_reply(
    content: str = "",
    *,
    thinking: str = "",
    tool_calls: list[dict] | None = None,
) -> dict:
    rec: dict = {
        "step_index": 1,
        "type": "PLANNER_RESPONSE",
        "source": "MODEL",
        "created_at": "2026-12-20T09:59:05Z",
    }
    if content:
        rec["content"] = content
    if thinking:
        rec["thinking"] = thinking
    if tool_calls:
        rec["tool_calls"] = tool_calls
    return rec


def test_classify_workspaces_prefers_stage_dir_and_strips_it():
    raw = json.dumps(
        [
            "file:///Users/daniel/Downloads/Mobile%20Docs",
            "file:///private/var/tmp/agy-harness-501/personal",
        ]
    )
    cwd, profile = classify_workspaces(raw)
    assert cwd == "/Users/daniel/Downloads/Mobile Docs"
    assert profile == "personal"

    work_raw = json.dumps(
        [
            "file:///Users/daniel/projects/work/bmw",
            "file:///private/var/tmp/agy-harness-501/work-bmw",
        ]
    )
    cwd, profile = classify_workspaces(work_raw)
    assert cwd == "/Users/daniel/projects/work/bmw"
    assert profile == "work"


def test_classify_workspaces_falls_back_to_workspace_path():
    assert classify_workspaces('["file:///Users/daniel/projects/personal/cockpit"]') == (
        "/Users/daniel/projects/personal/cockpit",
        "personal",
    )
    assert classify_workspaces('["file:///Users/daniel/projects/work/lidl"]') == (
        "/Users/daniel/projects/work/lidl",
        "work",
    )
    assert classify_workspaces('["file:///Users/daniel"]') == ("/Users/daniel", "other")


def test_turns_classification_and_prompt_count(tmp_path):
    write_agy_session(
        tmp_path,
        "agy-1",
        [
            {"type": "SYSTEM_MESSAGE", "source": "SYSTEM", "content": "system setup"},
            agy_user("Check Techniker Krankenkasse letter"),
            agy_reply(
                thinking="Let me search files",
                tool_calls=[{"name": "run_command", "args": {"cmd": "ls"}}],
            ),
            {"type": "GENERIC", "source": "MODEL", "content": "tool stdout output"},
            agy_reply("Found the Techniker Krankenkasse PDF."),
            agy_user("auto-injected", source="SYSTEM", wrapped=False),
            {"type": "CHECKPOINT", "source": "SYSTEM", "content": "compacted summary"},
        ],
    )
    provider = AntigravityProvider(ProviderSettings(state_dir=tmp_path))
    turns = list(provider.turns("agy-1"))

    kinds = [(t.role, t.kind) for t in turns]
    assert kinds == [
        ("user", KIND_META),
        ("user", KIND_MESSAGE),
        ("assistant", KIND_THINKING),
        ("assistant", KIND_TOOL),
        ("user", KIND_TOOL),
        ("assistant", KIND_MESSAGE),
        ("user", KIND_META),
        ("user", KIND_META),
    ]
    # <USER_REQUEST> envelope is stripped from human prompts.
    prompts = [t for t in turns if t.is_prompt]
    assert [t.text for t in prompts] == ["Check Techniker Krankenkasse letter"]
    assert provider.count_prompts("agy-1") == 1


def test_profile_partitioning_and_subagent_filtering(tmp_path):
    write_agy_session(
        tmp_path,
        "p1",
        [agy_user("personal task")],
        title="Personal",
        workspaces=[
            "file:///Users/daniel/Desktop",
            "file:///private/var/tmp/agy-harness-501/personal",
        ],
        annotation_title="Renamed Personal",
    )
    write_agy_session(
        tmp_path,
        "w1",
        [agy_user("work task")],
        title="Work",
        workspaces=[
            "file:///Users/daniel/projects/work/bmw",
            "file:///private/var/tmp/agy-harness-501/work-bmw",
        ],
        status="CASCADE_RUN_STATUS_RUNNING",
    )
    write_agy_session(
        tmp_path,
        "child1",
        [agy_user("subagent prompt")],
        title="Child",
        parent="p1",
    )

    p_personal = AntigravityProvider(
        ProviderSettings(state_dir=tmp_path, profile="personal", binary="agy-personal"),
        name="agy-personal",
    )
    p_work = AntigravityProvider(
        ProviderSettings(state_dir=tmp_path, profile="work", binary="agy-work"),
        name="agy-work",
    )

    personal_sessions = list(p_personal.discover())
    work_sessions = list(p_work.discover())

    assert [s.id for s in personal_sessions] == ["p1"]
    assert personal_sessions[0].summary == "Renamed Personal"
    assert personal_sessions[0].cwd == "/Users/daniel/Desktop"
    assert p_personal.resume_argv(personal_sessions[0]) == ["agy-personal", "--resume", "p1"]

    assert [s.id for s in work_sessions] == ["w1"]
    assert work_sessions[0].active is True
    assert work_sessions[0].status == "running"
    assert p_work.resume_argv(work_sessions[0]) == ["agy-work", "--resume", "w1"]
    # Cross-profile get() returns None so bare UUID resolution stays unambiguous.
    assert p_personal.get("w1") is None
    assert p_work.get("p1") is None


def test_delete_removes_synthetic_session(tmp_path):
    write_agy_session(tmp_path, "del1", [agy_user("bye")], annotation_title="Temp")
    provider = AntigravityProvider(ProviderSettings(state_dir=tmp_path))
    freed = provider.delete("del1")
    assert freed >= 2048
    assert provider.get("del1") is None
    assert not (tmp_path / "brain" / "del1").exists()
    assert not (tmp_path / "conversations" / "del1.db").exists()


def test_missing_store_and_malformed_lines(tmp_path):
    empty_provider = AntigravityProvider(ProviderSettings(state_dir=tmp_path / "missing"))
    assert not empty_provider.available
    assert list(empty_provider.discover()) == []

    tpath = write_agy_session(tmp_path, "bad", [agy_user("good prompt")])
    with open(tpath, "a") as f:
        f.write("{broken json\n\n")
    provider = AntigravityProvider(ProviderSettings(state_dir=tmp_path))
    assert provider.count_prompts("bad") == 1
    assert pytest.approx(provider.get("bad").turn_count) == 1
