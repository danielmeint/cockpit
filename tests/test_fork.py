"""Forking — the only verb that writes into a vendor's private state format."""

from __future__ import annotations

import json

import pytest

from cockpit.providers import Capability, NotSupportedError, ProviderSettings
from cockpit.providers.base import Provider
from tests.conftest import assistant_msg, user_msg, write_session


def _events(provider, sid):
    return [json.loads(line) for line in (provider.session_dir(sid) / "events.jsonl").read_text().splitlines()]


def test_fork_copies_history_and_repoints_session_id(provider, state_dir):
    write_session(
        state_dir,
        "src",
        events=[
            {"type": "session.start", "data": {"sessionId": "src"}},
            user_msg("one"),
            assistant_msg("reply one"),
        ],
        summary="Original",
    )
    result = provider.fork("src")

    assert result.new_id != "src"
    assert not result.truncated
    starts = [e for e in _events(provider, result.new_id) if e["type"] == "session.start"]
    assert starts[0]["data"]["sessionId"] == result.new_id
    # The source is untouched.
    assert _events(provider, "src")[0]["data"]["sessionId"] == "src"


def test_fork_records_its_parent(provider, state_dir):
    write_session(state_dir, "src", events=[user_msg("one")], summary="Original")
    result = provider.fork("src")

    forked = provider.get(result.new_id)
    assert forked.branch_of == "src"
    assert forked.is_branch
    assert "Original" in forked.branch_note


def test_fork_truncates_to_last_n_turns(provider, state_dir):
    write_session(
        state_dir,
        "src",
        events=[
            {"type": "session.start", "data": {"sessionId": "src"}},
            user_msg("one"),
            assistant_msg("a"),
            user_msg("two"),
            assistant_msg("b"),
            user_msg("three"),
        ],
    )
    result = provider.fork("src", keep_turns=1)

    assert result.truncated
    assert (result.kept_turns, result.total_turns) == (1, 3)
    texts = [t.text for t in provider.turns(result.new_id)]
    assert texts == ["three"]
    # The preamble before the first prompt survives truncation.
    assert _events(provider, result.new_id)[0]["type"] == "session.start"


def test_fork_keeps_all_turns_when_n_exceeds_history(provider, state_dir):
    write_session(state_dir, "src", events=[user_msg("one"), user_msg("two")])
    result = provider.fork("src", keep_turns=10)

    assert not result.truncated
    assert result.total_turns == 2
    assert provider.count_prompts(result.new_id) == 2


def test_fork_resets_shared_artifacts_and_locks(provider, state_dir):
    session_dir = write_session(state_dir, "src", events=[user_msg("one")])
    (session_dir / "session.db").write_text("stale")
    (session_dir / "inuse.999.lock").write_text("")
    rewind = session_dir / "rewind-snapshots"
    (rewind / "backups").mkdir(parents=True)
    (rewind / "index.json").write_text('{"snapshots":[1,2,3]}')
    (rewind / "backups" / "old.txt").write_text("x")

    new_dir = provider.session_dir(provider.fork("src").new_id)

    assert not (new_dir / "session.db").exists()
    assert list(new_dir.glob("inuse.*.lock")) == []
    assert json.loads((new_dir / "rewind-snapshots" / "index.json").read_text())["snapshots"] == []
    assert list((new_dir / "rewind-snapshots" / "backups").iterdir()) == []


def test_fork_of_missing_session_raises(provider):
    with pytest.raises(Exception, match="Session not found"):
        provider.fork("nope")


def test_providers_without_fork_refuse_clearly(state_dir):
    class ReadOnly(Provider):
        name = "readonly"
        label = "readonly"
        binary = "readonly"
        default_state_dir = str(state_dir)
        capabilities = frozenset({Capability.RESUME})

        def discover(self, **kw):
            return iter(())

        def get(self, session_id):
            return None

        def turns(self, session_id):
            return iter(())

        def resume_argv(self, session):
            return ["readonly"]

        def delete(self, session_id):
            return 0

    backend = ReadOnly(ProviderSettings())
    assert not backend.supports(Capability.FORK)
    with pytest.raises(NotSupportedError):
        backend.fork("anything")


def test_truncation_counts_human_prompts_not_raw_records(provider, state_dir):
    """`fork -n N` must mean the same N that `list`/`info` display."""
    write_session(
        state_dir,
        "src",
        events=[
            user_msg("one"),
            user_msg("injected", source="skill-x"),
            user_msg("two"),
            user_msg("system notice", source="system"),
            user_msg("three"),
        ],
    )
    assert provider.count_prompts("src") == 3

    result = provider.fork("src", keep_turns=2)
    assert (result.kept_turns, result.total_turns) == (2, 3)
    assert provider.count_prompts(result.new_id) == 2
    assert [t.text for t in provider.turns(result.new_id) if t.is_prompt] == ["two", "three"]
