"""SQLite FTS5 index sync, ranked search, live fzf search, and parity tests."""

from __future__ import annotations

import os
import time

import pytest
from click.testing import CliRunner

from cockpit.cli import cli
from cockpit.index import SessionIndex, build_fts_query
from cockpit.providers import ProviderSettings
from cockpit.providers.claude import ClaudeProvider
from cockpit.providers.copilot import CopilotProvider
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


def test_build_fts_query_modes():
    assert build_fts_query("techniker beitrag") == ('"techniker"* "beitrag"*', False)
    assert build_fts_query('"exact phrase"') == ('"exact phrase"', True)
    assert build_fts_query("foo OR bar") == ("foo OR bar", True)
    assert build_fts_query("   ") == ("", False)


def test_incremental_sync_tracks_adds_edits_and_deletes(tmp_path):
    cop_dir = tmp_path / "cop"
    cop_dir.mkdir()
    write_session(cop_dir, "s1", events=[user_msg("alpha one")], summary="First")
    write_session(cop_dir, "s2", events=[user_msg("beta two")], summary="Second")

    provider = CopilotProvider(ProviderSettings(state_dir=cop_dir))
    idx = SessionIndex(tmp_path / "index.db")

    # Cold build indexes both.
    st1 = idx.sync([provider])
    assert (st1.indexed, st1.unchanged, st1.removed) == (2, 0, 0)

    # Second sync is a no-op.
    st2 = idx.sync([provider])
    assert (st2.indexed, st2.unchanged, st2.removed) == (0, 2, 0)

    # Modify only s1 (bump mtime/size).
    ev_path = cop_dir / "s1" / "events.jsonl"
    with open(ev_path, "a") as f:
        f.write('{"type":"user.message","timestamp":"2026-01-02T00:00:00Z","data":{"content":"gamma three"}}\n')
    future = time.time() + 10
    os.utime(ev_path, (future, future))

    st3 = idx.sync([provider])
    assert (st3.indexed, st3.unchanged, st3.removed) == (1, 1, 0)
    sessions = {s.id: s for s in idx.list_sessions([provider], sync_first=False)}
    assert sessions["s1"].turn_count == 2

    # Delete s2; next sync cleans it out.
    provider.delete("s2")
    st4 = idx.sync([provider])
    assert (st4.indexed, st4.unchanged, st4.removed) == (0, 1, 1)
    assert [s.id for s in idx.list_sessions([provider], sync_first=False)] == ["s1"]


def test_list_sessions_overlays_live_liveness(tmp_path):
    claude_dir = tmp_path / "claude"
    write_claude_session(claude_dir, "live1", [cc_prompt("working")])
    provider = ClaudeProvider(ProviderSettings(state_dir=claude_dir))
    idx = SessionIndex(tmp_path / "index.db")
    idx.sync([provider])

    # Mark live AFTER indexing — list_sessions must still reflect active=True.
    sess_dir = claude_dir / "sessions"
    sess_dir.mkdir()
    (sess_dir / f"{os.getpid()}.json").write_text(
        f'{{"sessionId": "live1", "pid": {os.getpid()}, "status": "busy"}}'
    )
    sessions = idx.list_sessions([provider], sync_first=False)
    assert len(sessions) == 1
    assert sessions[0].active is True
    assert sessions[0].status == "busy"
    assert sessions[0].pid == os.getpid()


def test_fts_search_ranking_diacritics_titles_and_cross_turn(both, state_dir, claude_root):
    write_claude_session(
        claude_root,
        "tk1",
        [
            cc_prompt("Check Techniker Krankenkasse contribution"),
            cc_reply(text_block("The 2027 Zusatzbeitrag stays stable.")),
            {"type": "ai-title", "aiTitle": "Health Insurance Check"},
        ],
    )
    write_claude_session(
        claude_root,
        "umlaut",
        [
            cc_prompt("Viele Grüße über München"),
            cc_reply(text_block("Antwort erhalten.")),
            {"type": "ai-title", "aiTitle": "Greeting"},
        ],
    )
    write_session(
        state_dir,
        "noise",
        events=[user_msg("unrelated deploy"), assistant_msg("ok")],
        summary="Vodafone Router Debug",
    )

    runner = CliRunner()

    # Cross-turn multi-word prefix match ("techni" in turn 1, "2027" in turn 2).
    res = runner.invoke(cli, ["search", "techni 2027", "--fts"])
    assert res.exit_code == 0, res.output
    assert "claude:tk1" in res.output
    assert "1 session(s) matched." in res.output

    # Diacritic-insensitive FTS5 match ("uber" matches "über", "munchen" matches "München").
    res_d = runner.invoke(cli, ["search", "uber munchen", "--fts"])
    assert "claude:umlaut" in res_d.output

    # Title match even when the title word ("Vodafone") is not in the turns.
    res_t = runner.invoke(cli, ["search", "vodafone", "--fts"])
    assert "copilot:noise" in res_t.output

    # Incomplete / malformed FTS5 syntax (e.g. half-typed quote in live search) degrades gracefully.
    res_mal = runner.invoke(cli, ["search", '"techniker', "--fts"])
    assert res_mal.exit_code == 0
    assert "claude:tk1" in res_mal.output


@pytest.mark.parametrize(
    ("query", "extra_flags"),
    [
        ("kasse", ["-i"]),  # infix substring (would be missed by naive FTS5 prefix)
        ("Krankenkasse", []),  # case-sensitive exact
        ("krankenkasse", []),  # case-sensitive miss
        ("grüßen", ["-i"]),  # non-ASCII case-insensitive
        ("202[0-9]", ["-e"]),  # regex
        ("deep-tool-token", ["--include-tools"]),  # tool output
    ],
)
def test_index_search_matches_no_index_exactly(both, claude_root, query, extra_flags):
    write_claude_session(
        claude_root,
        "s1",
        [
            cc_prompt("Techniker Krankenkasse 2027"),
            cc_reply(text_block("Mit Grüßen")),
            cc_tool_result("deep-tool-token inside output"),
        ],
    )
    runner = CliRunner()
    indexed = runner.invoke(cli, ["search", query, *extra_flags])
    direct = runner.invoke(cli, ["search", query, *extra_flags, "--no-index"])
    assert indexed.exit_code == 0
    assert indexed.output == direct.output


def test_fzf_search_and_index_cli(both, claude_root):
    write_claude_session(
        claude_root,
        "tk1",
        [
            cc_prompt("Techniker Krankenkasse tariff comparison"),
            cc_reply(text_block("Comparing TK Wahltarife.")),
            {"type": "ai-title", "aiTitle": "TK Tariffs"},
        ],
    )
    runner = CliRunner()

    # Build & inspect index via CLI.
    res_idx = runner.invoke(cli, ["index"])
    assert res_idx.exit_code == 0, res_idx.output
    assert "Synced index" in res_idx.output
    assert "Sessions:  1" in res_idx.output

    # _fzf-search returns 4-column lines with snippets in column 4.
    res_fs = runner.invoke(cli, ["_fzf-search", "--no-sync", "techniker"])
    assert res_fs.exit_code == 0, res_fs.output
    parts = res_fs.output.strip().split("\t")
    assert len(parts) == 4
    assert parts[0] == "claude:tk1"
    assert "Techniker" in parts[3]

    # Rebuild & clear work cleanly.
    assert "Rebuilt index" in runner.invoke(cli, ["index", "--rebuild"]).output
    assert "Cleared index" in runner.invoke(cli, ["index", "--clear"]).output
    assert "not created yet" in runner.invoke(cli, ["index", "--status"]).output
