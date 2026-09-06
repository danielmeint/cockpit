"""Discovery, addressing, and cross-provider resolution."""

from __future__ import annotations

import pytest

from cockpit.store import (
    AmbiguousSessionError,
    SessionNotFoundError,
    collect_sessions,
    get_session,
    resolve,
    split_id,
)
from tests.conftest import assistant_msg, user_msg, write_session


def test_empty_sessions_are_hidden_by_default(configured, state_dir):
    write_session(state_dir, "full", events=[user_msg("hi")], summary="Full")
    write_session(state_dir, "blank", events=[], summary="Blank")

    assert [s.id for s in collect_sessions(limit=0)] == ["full"]
    assert {s.id for s in collect_sessions(limit=0, include_empty=True)} == {"full", "blank"}


def test_sessions_sort_active_first_then_by_recency(configured, state_dir):
    write_session(state_dir, "old", events=[user_msg("a")], updated_at="2026-01-01T00:00:00Z")
    write_session(state_dir, "new", events=[user_msg("b")], updated_at="2026-06-01T00:00:00Z")
    assert [s.id for s in collect_sessions(limit=0)] == ["new", "old"]


def test_limit_applies_after_sorting(configured, state_dir):
    for i in range(5):
        write_session(state_dir, f"s{i}", events=[user_msg("x")], updated_at=f"2026-0{i + 1}-01T00:00:00Z")
    assert [s.id for s in collect_sessions(limit=2)] == ["s4", "s3"]


def test_sessions_carry_their_provider(configured, state_dir):
    write_session(state_dir, "s1", events=[user_msg("hi")])
    session = get_session("s1")
    assert session.provider == "copilot"
    assert session.qualified_id == "copilot:s1"


def test_resolve_accepts_bare_and_qualified_ids(configured, state_dir):
    write_session(state_dir, "s1", events=[user_msg("hi")])
    assert resolve("s1")[1].id == "s1"
    assert resolve("copilot:s1")[1].id == "s1"


def test_resolve_raises_for_unknown_session(configured, state_dir):
    with pytest.raises(SessionNotFoundError):
        resolve("nope")
    assert get_session("nope") is None


def test_split_id_only_strips_known_provider_prefixes():
    assert split_id("copilot:abc") == ("copilot", "abc")
    # A colon that is not a provider name must be left alone.
    assert split_id("weird:abc") == (None, "weird:abc")
    assert split_id("abc") == (None, "abc")


def test_ambiguous_id_across_providers_is_reported(configured, state_dir, monkeypatch):
    write_session(state_dir, "dup", events=[user_msg("hi")])

    import cockpit.store as store

    real = store.enabled_providers

    def doubled(names=None):
        providers = real(names)
        # Simulate a second backend that happens to hold the same uuid.
        clone = type(providers[0])(providers[0].settings)
        clone.name = "other"
        return [providers[0], clone]

    monkeypatch.setattr(store, "enabled_providers", doubled)
    with pytest.raises(AmbiguousSessionError) as excinfo:
        store.resolve("dup")
    assert "copilot:dup" in str(excinfo.value)


def test_turn_count_excludes_injected_messages(configured, state_dir):
    write_session(
        state_dir,
        "s1",
        events=[user_msg("real"), user_msg("skill", source="skill-x"), assistant_msg("reply")],
    )
    assert get_session("s1").turn_count == 1
