"""End-to-end CLI behaviour against a synthetic store."""

from __future__ import annotations

import pytest
from click.testing import CliRunner

from cockpit.cli import cli
from tests.conftest import assistant_msg, user_msg, write_session


@pytest.fixture
def run(configured):
    runner = CliRunner()
    return lambda *args: runner.invoke(cli, list(args))


def test_list_shows_sessions(run, state_dir):
    write_session(state_dir, "s1", events=[user_msg("hi")], summary="My Session")
    result = run("list")
    assert result.exit_code == 0
    assert "My Session" in result.output
    assert "[1↻]" in result.output


def test_list_handles_an_empty_store(run):
    result = run("list")
    assert result.exit_code == 0
    assert "No sessions found." in result.output


def test_info_reports_provider_and_resume_command(run, state_dir):
    write_session(state_dir, "s1", events=[user_msg("the question")], summary="S")
    result = run("info", "s1")
    assert result.exit_code == 0
    assert "Provider:   copilot" in result.output
    assert "copilot --resume=s1" in result.output
    assert "the question" in result.output


def test_info_on_unknown_session_fails_cleanly(run):
    result = run("info", "nope")
    assert result.exit_code != 0
    assert "Session not found" in result.output
    assert "Traceback" not in result.output


def test_search_matches_conversation(run, state_dir):
    write_session(state_dir, "s1", events=[user_msg("deploy the widget")], summary="S")
    result = run("search", "widget")
    assert "1 session(s) matched." in result.output
    assert "copilot:s1" in result.output


def test_search_skips_injected_text_unless_asked(run, state_dir):
    write_session(state_dir, "s1", events=[user_msg("hi"), user_msg("widget", source="skill-x")])
    assert 'No matches for "widget".' in run("search", "widget").output

    included = run("search", "widget", "--include-meta")
    assert "1 session(s) matched." in included.output
    assert "[user~]" in included.output


def test_search_role_filter(run, state_dir):
    write_session(state_dir, "s1", events=[user_msg("question"), assistant_msg("answer")])
    assert "1 session(s) matched." in run("search", "answer", "--role", "assistant").output
    assert 'No matches for "answer".' in run("search", "answer", "--role", "user").output


def test_search_is_case_sensitive_by_default(run, state_dir):
    write_session(state_dir, "s1", events=[user_msg("Widget")])
    assert 'No matches for "widget".' in run("search", "widget").output
    assert "1 session(s) matched." in run("search", "widget", "-i").output


def test_search_regex_is_opt_in(run, state_dir):
    write_session(state_dir, "s1", events=[user_msg("a.b")])
    # Without -e the dot is literal, so it must not match "axb".
    write_session(state_dir, "s2", events=[user_msg("axb")])
    assert run("search", "a.b").output.count("id:") == 1
    assert run("search", "a.b", "-e").output.count("id:") == 2


def test_unknown_provider_is_a_clean_error(run):
    result = run("list", "-p", "nope")
    assert result.exit_code != 0
    assert "Unknown provider 'nope'" in result.output
    assert "Traceback" not in result.output


def test_prune_dry_run_deletes_nothing(run, state_dir):
    write_session(state_dir, "blank", events=[])
    result = run("prune", "--dry-run")
    assert "would free" in result.output
    assert (state_dir / "blank").exists()


def test_prune_removes_empty_sessions(run, state_dir):
    write_session(state_dir, "blank", events=[])
    write_session(state_dir, "real", events=[user_msg("hi")])
    result = run("prune", "--force")
    assert result.exit_code == 0
    assert not (state_dir / "blank").exists()
    assert (state_dir / "real").exists()


def test_prune_age_filter_spares_recent_sessions(run, state_dir):
    write_session(state_dir, "blank", events=[], updated_at="2099-01-01T00:00:00Z")
    result = run("prune", "--older-than", "30d", "--force")
    assert "No empty sessions to prune." in result.output
    assert (state_dir / "blank").exists()


def test_prune_rejects_a_bad_age_unit(run, state_dir):
    write_session(state_dir, "blank", events=[])
    result = run("prune", "--older-than", "30y")
    assert result.exit_code != 0
    assert (state_dir / "blank").exists()


def test_stats_counts_only_human_turns(run, state_dir):
    write_session(state_dir, "s1", events=[user_msg("one"), user_msg("skill", source="skill-x")])
    assert "Total turns:  1" in run("stats").output


def test_preview_renders_recent_messages(run, state_dir):
    write_session(state_dir, "s1", events=[user_msg("my prompt"), assistant_msg("my reply")])
    result = run("_preview", "s1")
    assert "my prompt" in result.output
    assert "my reply" in result.output
    assert "copilot" in result.output


def test_delete_removes_the_session_directory(run, state_dir):
    write_session(state_dir, "s1", events=[user_msg("hi")])
    assert run("_delete", "s1").exit_code == 0
    assert not (state_dir / "s1").exists()


def test_fork_command_reports_both_resume_commands(run, state_dir):
    write_session(state_dir, "s1", events=[user_msg("hi")], summary="Original")
    result = run("fork", "s1")
    assert result.exit_code == 0
    assert "Session forked successfully!" in result.output
    assert result.output.count("copilot --resume=") == 2
