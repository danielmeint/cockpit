"""One picker, one search, both backends — the point of the provider layer."""

from __future__ import annotations

import pytest
from click.testing import CliRunner

from cockpit.cli import cli
from cockpit.store import AmbiguousSessionError, collect_sessions, resolve
from tests.conftest import (
    assistant_msg,
    cc_prompt,
    cc_reply,
    cc_tool_result,
    text_block,
    user_msg,
    write_claude_session,
    write_session,
)


@pytest.fixture
def run(both):
    runner = CliRunner()
    return lambda *args: runner.invoke(cli, list(args))


@pytest.fixture
def populated(both, state_dir, claude_root):
    write_session(
        state_dir,
        "cop1",
        events=[user_msg("deploy the widget"), assistant_msg("deployed")],
        summary="Copilot Session",
        updated_at="2026-01-02T00:00:00Z",
    )
    write_claude_session(
        claude_root,
        "cla1",
        [
            cc_prompt("deploy the widget too"),
            cc_reply(text_block("done")),
            {"type": "ai-title", "aiTitle": "Claude Session"},
        ],
    )
    return None


def test_both_backends_appear_in_one_list(populated, run):
    output = run("list").output
    assert "Copilot Session" in output
    assert "Claude Session" in output
    # With two backends live, each row is labelled.
    assert "copilot" in output and "claude" in output


def test_one_search_spans_both_backends(populated, run):
    output = run("search", "widget").output
    assert "2 session(s) matched." in output
    assert "copilot:cop1" in output
    assert "claude:cla1" in output


def test_provider_filter_narrows_and_drops_the_badge(populated, run):
    output = run("search", "widget", "-p", "claude").output
    assert "1 session(s) matched." in output
    assert "claude:cla1" in output
    assert "copilot:cop1" not in output


def test_stats_breaks_down_by_provider(populated, run):
    output = run("stats").output
    assert "─── By provider ───" in output
    assert "Total turns:  2" in output


def test_sessions_from_both_backends_sort_together(populated, run):
    ids = [s.qualified_id for s in collect_sessions(limit=0)]
    assert set(ids) == {"copilot:cop1", "claude:cla1"}
    # Copilot session is newer, so it sorts first.
    assert ids[0] == "copilot:cop1"


def test_bare_ids_resolve_across_backends(populated):
    assert resolve("cop1")[0].name == "copilot"
    assert resolve("cla1")[0].name == "claude"


def test_qualified_ids_pin_the_backend(populated, run):
    assert "Provider:   claude" in run("info", "claude:cla1").output
    assert "Provider:   copilot" in run("info", "copilot:cop1").output


def test_a_shared_id_is_reported_not_guessed(both, state_dir, claude_root):
    write_session(state_dir, "same", events=[user_msg("hi")])
    write_claude_session(claude_root, "same", [cc_prompt("hi")])

    with pytest.raises(AmbiguousSessionError) as excinfo:
        resolve("same")
    assert "copilot:same" in str(excinfo.value)
    assert "claude:same" in str(excinfo.value)

    # The qualified form still works.
    assert resolve("claude:same")[0].name == "claude"


def test_ambiguity_surfaces_as_a_clean_cli_error(both, state_dir, claude_root, run):
    write_session(state_dir, "same", events=[user_msg("hi")])
    write_claude_session(claude_root, "same", [cc_prompt("hi")])
    result = run("info", "same")
    assert result.exit_code != 0
    assert "multiple providers" in result.output
    assert "Traceback" not in result.output


def test_tool_output_is_excluded_from_search_by_default(both, claude_root, run):
    write_claude_session(
        claude_root,
        "cla1",
        [cc_prompt("check it"), cc_tool_result("secret-token-12345")],
    )
    assert 'No matches for "secret-token-12345".' in run("search", "secret-token-12345").output

    included = run("search", "secret-token-12345", "--include-tools")
    assert "1 session(s) matched." in included.output
    assert "[user^]" in included.output


def test_thinking_is_excluded_from_search_by_default(both, claude_root, run):
    write_claude_session(
        claude_root,
        "cla1",
        [cc_prompt("hi"), cc_reply({"type": "thinking", "thinking": "pondering deeply"})],
    )
    assert 'No matches for "pondering".' in run("search", "pondering").output
    assert "[assistant?]" in run("search", "pondering", "--include-thinking").output


def test_fork_refuses_claude_sessions_cleanly(both, claude_root, run):
    write_claude_session(claude_root, "cla1", [cc_prompt("hi")])
    result = run("fork", "claude:cla1")
    assert result.exit_code != 0
    assert "cannot be forked" in result.output
    assert "Traceback" not in result.output


def test_prune_spans_both_backends(populated, both, state_dir, claude_root, run):
    write_session(state_dir, "blank-cop", events=[])
    write_claude_session(
        claude_root,
        "blank-cla",
        [{"type": "user", "message": {"role": "user", "content": "<command-name>/exit</command-name>"}}],
    )
    result = run("prune", "--force")
    assert result.exit_code == 0
    assert not (state_dir / "blank-cop").exists()
    assert not (claude_root / "projects" / "-tmp-project" / "blank-cla.jsonl").exists()
    # Real sessions survive.
    assert (state_dir / "cop1").exists()
    assert (claude_root / "projects" / "-tmp-project" / "cla1.jsonl").exists()


def test_providers_command_lists_both(run):
    output = run("providers").output
    assert "copilot" in output and "claude" in output
    assert "fork" in output  # copilot supports it


def test_picker_lines_carry_qualified_ids(populated, run):
    for line in run("_fzf-reload").output.strip().splitlines():
        session_id, cwd, _display = line.split("\t")
        assert session_id.split(":")[0] in {"copilot", "claude"}
