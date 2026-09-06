"""The ripgrep prefilter must never change what search finds.

It matches raw JSON, where text is escaped, so the hazard is a false negative: a
session quietly dropped. These tests pin the gate that prevents that.
"""

from __future__ import annotations

import shutil

import pytest
from click.testing import CliRunner

from cockpit.cli import cli
from cockpit.prefilter import rg_candidates, safe_probe
from tests.conftest import cc_prompt, cc_reply, cc_tool_result, text_block, write_claude_session

needs_rg = pytest.mark.skipif(shutil.which("rg") is None, reason="ripgrep not installed")


# -- the gate --------------------------------------------------------------


@pytest.mark.parametrize("query", ["kubectl", "nix-darwin", "battery pass", "a.b", "TODO(me)"])
def test_plain_ascii_queries_are_probed(query):
    assert safe_probe(query, regex=False, synthesized_kinds=False) == query


@pytest.mark.parametrize(
    ("query", "why"),
    [
        ('say "hello"', "double quotes are escaped in JSON"),
        (r"C:\path", "backslashes are escaped in JSON"),
        ("interaction)…", "non-ASCII may be stored as a \\uXXXX escape"),
        ("mit Grüßen", "same, for accented characters"),
        ("line\nbreak", "newlines are stored as \\n"),
        ("tab\there", "tabs are stored as \\t"),
        ("ab", "too short to narrow anything"),
    ],
)
def test_unsafe_queries_fall_back_to_a_full_scan(query, why):
    assert safe_probe(query, regex=False, synthesized_kinds=False) is None, why


def test_regex_queries_are_never_probed():
    # A pattern would be applied to JSON, not to message text: ^ would anchor to the
    # start of a record rather than the start of a message.
    assert safe_probe("^TODO", regex=True, synthesized_kinds=False) is None
    assert safe_probe("plain", regex=True, synthesized_kinds=False) is None


def test_synthesized_turn_text_disables_the_probe():
    # tool_use turns are rendered as "<name> <json input>", which appears nowhere in
    # the file as written, so ripgrep cannot vouch for them.
    assert safe_probe("Bash", regex=False, synthesized_kinds=True) is None


# -- the ripgrep pass ------------------------------------------------------


@needs_rg
def test_candidate_ids_narrows_to_matching_transcripts(claude, claude_root):
    write_claude_session(claude_root, "hit", [cc_prompt("mentions kubectl here")])
    write_claude_session(claude_root, "miss", [cc_prompt("something else entirely")])
    assert claude.candidate_ids("kubectl") == {"hit"}


@needs_rg
def test_candidate_ids_is_case_sensitive_unless_asked(claude, claude_root):
    write_claude_session(claude_root, "s1", [cc_prompt("Kubectl")])
    assert claude.candidate_ids("kubectl") == set()
    assert claude.candidate_ids("kubectl", ignore_case=True) == {"s1"}


@needs_rg
def test_candidate_ids_sees_every_kind_of_content(claude, claude_root):
    """The probe runs over the raw file, so it is a superset of any turn filter."""
    write_claude_session(claude_root, "s1", [cc_prompt("hi"), cc_tool_result("deep-inside-tool")])
    assert claude.candidate_ids("deep-inside-tool") == {"s1"}


def test_an_empty_store_yields_no_candidates(claude):
    assert claude.candidate_ids("anything") == set()


def test_missing_ripgrep_means_no_narrowing(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda _: None)
    assert rg_candidates([("s1", "/tmp/x.jsonl")], "probe") is None


def test_a_failing_ripgrep_means_no_narrowing(monkeypatch):
    class Boom:
        returncode = 2
        stdout = ""

    monkeypatch.setattr("shutil.which", lambda _: "/usr/bin/rg")
    monkeypatch.setattr("subprocess.run", lambda *a, **k: Boom())
    assert rg_candidates([("s1", "/tmp/x.jsonl")], "probe") is None


def test_ripgrep_crashing_means_no_narrowing(monkeypatch):
    def explode(*a, **k):
        raise OSError("no rg for you")

    monkeypatch.setattr("shutil.which", lambda _: "/usr/bin/rg")
    monkeypatch.setattr("subprocess.run", explode)
    assert rg_candidates([("s1", "/tmp/x.jsonl")], "probe") is None


# -- end to end ------------------------------------------------------------


@pytest.fixture
def run(both):
    runner = CliRunner()
    return lambda *args: runner.invoke(cli, list(args))


def _ids(output: str) -> set[str]:
    return {line.split("id:")[1].strip() for line in output.splitlines() if "id:" in line}


@needs_rg
@pytest.mark.parametrize(
    "query",
    ["widget", "Widget", "the escaped …", 'quoted "thing"', r"back\slash", "wi"],
)
def test_search_results_are_identical_with_and_without_the_prefilter(
    both, claude_root, run, query
):
    write_claude_session(
        claude_root,
        "s1",
        [cc_prompt("deploy the widget"), cc_reply(text_block("done"))],
    )
    write_claude_session(claude_root, "s2", [cc_prompt("the escaped … character")])
    write_claude_session(claude_root, "s3", [cc_prompt('he said "thing" loudly')])
    write_claude_session(claude_root, "s4", [cc_prompt(r"a back\slash here")])
    write_claude_session(claude_root, "s5", [cc_prompt("nothing relevant")])

    assert _ids(run("search", query, "-i").output) == _ids(
        run("search", query, "-i", "--no-prefilter").output
    )


@needs_rg
def test_escaped_unicode_is_still_found(both, claude_root, run):
    """The regression this gate exists for: '…' is stored as \\u2026 in the file."""
    write_claude_session(claude_root, "s1", [cc_prompt("an ellipsis … lives here")])
    output = run("search", "ellipsis … lives").output
    assert "1 session(s) matched." in output
    assert "claude:s1" in output


@needs_rg
def test_the_prefilter_does_not_hide_tool_matches(both, claude_root, run):
    write_claude_session(claude_root, "s1", [cc_prompt("hi"), cc_tool_result("token-abc-123")])
    assert "1 session(s) matched." in run("search", "token-abc-123", "--include-tools").output
