"""Turn classification — the abstraction the whole tool now rests on."""

from __future__ import annotations

from cockpit.models import KIND_MESSAGE, KIND_META
from tests.conftest import assistant_msg, user_msg, write_session


def test_human_prompts_and_replies_are_messages(provider, state_dir):
    write_session(
        state_dir,
        "s1",
        events=[user_msg("hello"), assistant_msg("hi back")],
    )
    turns = list(provider.turns("s1"))
    assert [(t.role, t.text, t.kind) for t in turns] == [
        ("user", "hello", KIND_MESSAGE),
        ("assistant", "hi back", KIND_MESSAGE),
    ]
    assert provider.count_prompts("s1") == 1


def test_injected_sources_are_meta_not_prompts(provider, state_dir):
    write_session(
        state_dir,
        "s1",
        events=[
            user_msg("real question"),
            user_msg("skill body", source="skill-grafana"),
            user_msg("system notice", source="system"),
            user_msg("discovered instructions", source="instruction-discovery"),
        ],
    )
    turns = list(provider.turns("s1"))
    assert [t.kind for t in turns] == [KIND_MESSAGE, KIND_META, KIND_META, KIND_META]
    # This is the regression that inflated turn counts by 1.20x.
    assert provider.count_prompts("s1") == 1


def test_source_user_is_a_real_prompt(provider, state_dir):
    write_session(state_dir, "s1", events=[user_msg("typed", source="user")])
    assert provider.count_prompts("s1") == 1


def test_subagent_traffic_is_marked_sidechain(provider, state_dir):
    write_session(
        state_dir,
        "s1",
        events=[
            user_msg("main thread"),
            user_msg("delegated", source="agent-abc", agent=True),
            assistant_msg("subagent reply", agent=True),
        ],
    )
    turns = list(provider.turns("s1"))
    assert [t.sidechain for t in turns] == [False, True, True]
    # Sidechain prompts are messages, but they are not turns the human typed.
    assert provider.count_prompts("s1") == 1


def test_blank_and_malformed_records_are_skipped(provider, state_dir):
    session_dir = write_session(state_dir, "s1", events=[user_msg("kept")])
    events = session_dir / "events.jsonl"
    events.write_text(events.read_text() + "\n{not json}\n" + '{"type":"user.message","data":{"content":"   "}}\n')
    assert [t.text for t in provider.turns("s1")] == ["kept"]


def test_missing_transcript_yields_nothing(provider, state_dir):
    (state_dir / "s1").mkdir()
    assert list(provider.turns("s1")) == []
    assert provider.count_prompts("s1") == 0
