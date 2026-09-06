"""Claude Code backend — mostly a test of honest turn classification."""

from __future__ import annotations

from cockpit.models import KIND_MESSAGE, KIND_META, KIND_THINKING, KIND_TOOL
from cockpit.providers import Capability
from cockpit.providers.claude import decode_project_slug, is_prompt_record
from tests.conftest import (
    cc_prompt,
    cc_reply,
    cc_tool_result,
    text_block,
    write_claude_session,
)


def test_tool_results_are_not_human_turns(claude, claude_root):
    """The trap: Claude files tool output under type "user" like a real prompt."""
    write_claude_session(
        claude_root,
        "s1",
        [
            cc_prompt("what is failing?"),
            *[cc_tool_result(f"output {i}") for i in range(50)],
            cc_reply(text_block("here is why")),
        ],
    )
    assert claude.count_prompts("s1") == 1
    kinds = [(t.role, t.kind) for t in claude.turns("s1")]
    assert kinds.count(("user", KIND_TOOL)) == 50
    assert kinds.count(("user", KIND_MESSAGE)) == 1


def test_prompt_sources_that_count_as_typed(claude, claude_root):
    write_claude_session(
        claude_root,
        "s1",
        [
            cc_prompt("typed one", source="typed"),
            cc_prompt("queued one", source="queued"),
            cc_prompt("accepted one", source="suggestion_accepted"),
        ],
    )
    assert claude.count_prompts("s1") == 3


def test_injected_and_machinery_records_are_meta(claude, claude_root):
    write_claude_session(
        claude_root,
        "s1",
        [
            cc_prompt("real question"),
            cc_prompt("<task-notification>build done</task-notification>", source="system"),
            {
                "type": "user",
                "isMeta": True,
                "message": {"role": "user", "content": "<local-command-caveat>...</local-command-caveat>"},
            },
            {
                "type": "user",
                "message": {"role": "user", "content": "<command-name>/exit</command-name>"},
            },
            {"type": "user", "message": {"role": "user", "content": "/compact"}},
            {
                "type": "user",
                "message": {
                    "role": "user",
                    "content": "This session is being continued from a previous conversation.",
                },
            },
        ],
    )
    assert claude.count_prompts("s1") == 1
    assert [t.kind for t in claude.turns("s1")] == [KIND_MESSAGE] + [KIND_META] * 5


def test_a_session_of_only_slash_commands_is_empty(claude, claude_root):
    """Sessions where the user opened Claude and typed /exit must count as empty."""
    write_claude_session(
        claude_root,
        "s1",
        [
            {
                "type": "user",
                "isMeta": True,
                "message": {"role": "user", "content": "<local-command-caveat>x</local-command-caveat>"},
            },
            {"type": "user", "message": {"role": "user", "content": "<command-name>/exit</command-name>"}},
            {
                "type": "user",
                "message": {"role": "user", "content": "<local-command-stdout>Bye!</local-command-stdout>"},
            },
        ],
    )
    assert claude.count_prompts("s1") == 0
    assert list(claude.discover()) == []
    assert len(list(claude.discover(include_empty=True))) == 1


def test_fallback_accepts_prompts_from_transcripts_without_promptsource(claude, claude_root):
    """Older transcripts predate promptSource; plain text must still count."""
    write_claude_session(
        claude_root,
        "s1",
        [{"type": "user", "message": {"role": "user", "content": "fix the build please"}}],
    )
    assert claude.count_prompts("s1") == 1


def test_prompt_with_an_attached_image_still_counts(claude, claude_root):
    write_claude_session(
        claude_root,
        "s1",
        [
            {
                "type": "user",
                "promptSource": "typed",
                "message": {
                    "role": "user",
                    "content": [{"type": "image", "source": {}}, text_block("what is this?")],
                },
            }
        ],
    )
    turns = list(claude.turns("s1"))
    assert [(t.kind, t.text) for t in turns] == [(KIND_MESSAGE, "what is this?")]
    assert claude.count_prompts("s1") == 1


def test_assistant_blocks_split_by_kind_and_keep_order(claude, claude_root):
    write_claude_session(
        claude_root,
        "s1",
        [
            cc_reply(
                {"type": "thinking", "thinking": "let me consider"},
                text_block("first half"),
                text_block("second half"),
                {"type": "tool_use", "name": "Bash", "input": {"command": "ls -la"}},
                text_block("done"),
            )
        ],
    )
    turns = list(claude.turns("s1"))
    assert [t.kind for t in turns] == [KIND_THINKING, KIND_MESSAGE, KIND_TOOL, KIND_MESSAGE]
    # Consecutive text blocks join into one reply.
    assert turns[1].text == "first half\nsecond half"
    assert "ls -la" in turns[2].text


def test_subagent_records_are_flagged_sidechain(claude, claude_root):
    write_claude_session(
        claude_root,
        "s1",
        [cc_prompt("main"), cc_prompt("delegated", isSidechain=True)],
    )
    assert [t.sidechain for t in claude.turns("s1")] == [False, True]
    assert claude.count_prompts("s1") == 1


def test_metadata_comes_from_inline_records(claude, claude_root):
    write_claude_session(
        claude_root,
        "s1",
        [
            {"type": "mode", "mode": "normal"},
            cc_prompt("hello", cwd="/Users/me/work/app", gitBranch="feature/x"),
            {"type": "ai-title", "aiTitle": "First title"},
            {"type": "ai-title", "aiTitle": "Refined title"},
        ],
    )
    session = claude.get("s1")
    assert session.summary == "Refined title"  # the latest title wins
    assert session.cwd == "/Users/me/work/app"
    assert session.branch == "feature/x"
    assert session.provider == "claude"
    assert session.qualified_id == "claude:s1"


def test_cwd_falls_back_to_the_directory_slug(claude, claude_root):
    write_claude_session(
        claude_root,
        "s1",
        [{"type": "user", "message": {"role": "user", "content": "hi"}}],
        project="-Users-me-code",
    )
    assert claude.get("s1").cwd == "/Users/me/code"


def test_slug_decoding_is_documented_as_lossy():
    # A directory whose own name contains a dash cannot round-trip; this is why the
    # provider prefers a real cwd from the transcript.
    assert decode_project_slug("-Users-me-kfz-muenchen-booking") == "/Users/me/kfz/muenchen/booking"


def test_liveness_reads_the_sessions_directory(claude, claude_root):
    import json
    import os

    write_claude_session(claude_root, "s1", [cc_prompt("hi")])
    sessions = claude_root / "sessions"
    sessions.mkdir()
    (sessions / "live.json").write_text(
        json.dumps({"pid": os.getpid(), "sessionId": "s1", "status": "busy"})
    )
    session = claude.get("s1")
    assert session.active and session.status == "busy"


def test_stale_and_malformed_liveness_files_are_ignored(claude, claude_root):
    write_claude_session(claude_root, "s1", [cc_prompt("hi")])
    sessions = claude_root / "sessions"
    sessions.mkdir()
    (sessions / "stale.json").write_text('{"pid": 999999, "sessionId": "s1"}')
    (sessions / "broken.json").write_text("{not json")
    assert claude.get("s1").active is False


def test_delete_removes_only_the_transcript(claude, claude_root):
    path = write_claude_session(claude_root, "s1", [cc_prompt("hi")])
    sibling = write_claude_session(claude_root, "s2", [cc_prompt("hi")])
    assert claude.delete("s1") > 0
    assert not path.exists()
    assert sibling.exists()
    assert claude.delete("s1") == 0  # already gone


def test_fork_is_not_offered(claude):
    assert not claude.supports(Capability.FORK)
    assert claude.supports(Capability.RESUME)
    assert claude.supports(Capability.DELETE)


def test_resume_command_uses_the_session_directory(claude, claude_root):
    write_claude_session(claude_root, "s1", [cc_prompt("hi", cwd="/Users/me/app")])
    session = claude.get("s1")
    assert claude.resume_argv(session) == ["claude", "--resume", "s1"]
    assert claude.resume_command(session) == "cd /Users/me/app && claude --resume s1"


def test_unknown_session_and_missing_store_are_quiet(claude, claude_root):
    assert claude.get("nope") is None
    assert list(claude.turns("nope")) == []
    assert claude.count_prompts("nope") == 0


def test_is_prompt_record_ignores_non_user_records():
    assert not is_prompt_record({"type": "assistant", "message": {"content": "hi"}})
    assert not is_prompt_record({"type": "ai-title", "aiTitle": "x"})


def test_size_and_delete_include_edit_snapshots(claude, claude_root):
    """file-history/<id>/ is session-scoped state; it must not be orphaned."""
    write_claude_session(claude_root, "s1", [cc_prompt("hi")])
    history = claude_root / "file-history" / "s1"
    history.mkdir(parents=True)
    (history / "snapshot.txt").write_text("x" * 5000)

    session = claude.get("s1")
    assert session.disk_bytes > 5000  # transcript + snapshots

    freed = claude.delete("s1")
    assert freed > 5000
    assert not history.exists()
    assert claude.transcript_path("s1") is None


def test_delete_survives_a_session_without_snapshots(claude, claude_root):
    write_claude_session(claude_root, "s1", [cc_prompt("hi")])
    assert claude.delete("s1") > 0


def test_status_is_surfaced_for_a_live_session(claude, claude_root):
    import json
    import os

    from click.testing import CliRunner

    from cockpit.cli import cli
    from cockpit.config import Config, get_config
    from cockpit.providers import ProviderSettings

    write_claude_session(claude_root, "s1", [cc_prompt("hi")])
    sessions = claude_root / "sessions"
    sessions.mkdir()
    (sessions / "live.json").write_text(
        json.dumps({"pid": os.getpid(), "sessionId": "s1", "status": "busy"})
    )

    config = Config(providers=["claude"], settings={"claude": ProviderSettings(state_dir=claude_root)})
    get_config.cache_clear()
    import cockpit.store as store

    original = store.get_config
    store.get_config = lambda: config
    try:
        assert "busy" in CliRunner().invoke(cli, ["info", "s1"]).output
        assert "BUSY" in CliRunner().invoke(cli, ["_preview", "s1"]).output
    finally:
        store.get_config = original
        get_config.cache_clear()
