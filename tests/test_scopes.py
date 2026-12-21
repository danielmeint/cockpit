"""Multi-instance providers, scopes, and cross-harness search/resume."""

from __future__ import annotations

from click.testing import CliRunner

from cockpit.cli import cli
from cockpit.config import Config, get_config
from cockpit.providers import ProviderSettings
from cockpit.store import resolve
from tests.conftest import cc_prompt, cc_reply, text_block, write_claude_session
from tests.test_antigravity import agy_reply, agy_user, write_agy_session
from tests.test_codex import write_codex_session


def test_config_loads_instances_and_scopes(tmp_path):
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        """
[scopes]
personal = ["claude-personal", "agy-personal"]
work = ["claude-work", "agy-work"]

[providers.claude-personal]
type = "claude"
state_dir = "~/.claude"
binary = "claude-personal"

[providers.agy-personal]
type = "antigravity"
state_dir = "~/.gemini/antigravity-cli"
binary = "agy-personal"
profile = "personal"

[providers.claude-work]
type = "claude"
state_dir = "~/.claude-work"
binary = "claude-work"

[providers.agy-work]
type = "antigravity"
state_dir = "~/.gemini/antigravity-cli"
binary = "agy-work"
profile = "work"
"""
    )
    cfg = Config.load(cfg_path)
    assert cfg.order() == ["claude-personal", "agy-personal", "claude-work", "agy-work"]
    assert cfg.settings_for("claude-personal").type == "claude"
    assert cfg.settings_for("claude-personal").binary == "claude-personal"
    assert cfg.settings_for("agy-personal").profile == "personal"
    assert cfg.expand_selection(scopes=["personal"]) == ["claude-personal", "agy-personal"]
    assert cfg.expand_selection(scopes=["personal"], providers=["claude-work"]) == [
        "claude-personal",
        "agy-personal",
        "claude-work",
    ]


def test_scope_search_spans_claude_and_antigravity_personal_only(monkeypatch, tmp_path):
    claude_p = tmp_path / "claude-p"
    claude_w = tmp_path / "claude-w"
    agy_dir = tmp_path / "agy"
    codex_dir = tmp_path / "codex"

    write_claude_session(
        claude_p,
        "cp1",
        [
            cc_prompt("Check Techniker Krankenkasse contribution"),
            cc_reply(text_block("TK rate is 2.69%")),
            {"type": "ai-title", "aiTitle": "TK Rate Check"},
        ],
    )
    write_claude_session(
        claude_w,
        "cw1",
        [
            cc_prompt("Check Techniker Krankenkasse in work chat"),
            cc_reply(text_block("work reply")),
            {"type": "ai-title", "aiTitle": "Work TK"},
        ],
    )
    write_agy_session(
        agy_dir,
        "ap1",
        [
            agy_user("Draft letter to Techniker Krankenkasse"),
            agy_reply("Here is the draft."),
        ],
        title="TK Letter",
        workspaces=["file:///Users/daniel/Desktop", "file:///private/var/tmp/agy-harness-501/personal"],
    )
    write_agy_session(
        agy_dir,
        "aw1",
        [
            agy_user("Techniker Krankenkasse work note"),
            agy_reply("Noted."),
        ],
        title="Work AGY",
        workspaces=["file:///Users/daniel/projects/work/bmw", "file:///private/var/tmp/agy-harness-501/work"],
    )
    write_codex_session(
        codex_dir,
        "cx1",
        [("userMessage", {"content": [{"type": "text", "text": "Techniker Krankenkasse codex"}]})],
        title="Codex TK",
    )

    config = Config(
        providers=["claude-personal", "agy-personal", "claude-work", "agy-work", "codex"],
        settings={
            "claude-personal": ProviderSettings(
                type="claude", state_dir=claude_p, binary="claude-personal"
            ),
            "agy-personal": ProviderSettings(
                type="antigravity", state_dir=agy_dir, binary="agy-personal", profile="personal"
            ),
            "claude-work": ProviderSettings(
                type="claude", state_dir=claude_w, binary="claude-work"
            ),
            "agy-work": ProviderSettings(
                type="antigravity", state_dir=agy_dir, binary="agy-work", profile="work"
            ),
            "codex": ProviderSettings(type="codex", state_dir=codex_dir),
        },
        scopes={
            "personal": ["claude-personal", "agy-personal"],
            "work": ["claude-work", "agy-work"],
        },
    )
    get_config.cache_clear()
    monkeypatch.setattr("cockpit.store.get_config", lambda: config)
    monkeypatch.setattr("cockpit.commands.providers.get_config", lambda: config)

    runner = CliRunner()

    # Personal scope returns only claude-personal + agy-personal, regardless of cwd.
    res = runner.invoke(cli, ["search", "Techniker Krankenkasse", "-s", "personal"])
    assert res.exit_code == 0, res.output
    assert "2 session(s) matched." in res.output
    assert "claude-personal:cp1" in res.output
    assert "agy-personal:ap1" in res.output
    assert "claude-work:cw1" not in res.output
    assert "agy-work:aw1" not in res.output
    assert "codex:cx1" not in res.output

    # Differential check: --no-prefilter returns identical results.
    res_raw = runner.invoke(
        cli, ["search", "Techniker Krankenkasse", "-s", "personal", "--no-prefilter"]
    )
    assert res_raw.output == res.output

    # Unscoped search spans all 5 instances.
    res_all = runner.invoke(cli, ["search", "Techniker Krankenkasse"])
    assert "5 session(s) matched." in res_all.output

    # Unknown scope fails cleanly.
    res_bad = runner.invoke(cli, ["search", "Techniker", "-s", "nope"])
    assert res_bad.exit_code != 0
    assert "Unknown scope 'nope'" in res_bad.output

    # Bare and qualified resolution works across instances and uses the right binary.
    prov_cp, sess_cp = resolve("claude-personal:cp1")
    assert prov_cp.resume_argv(sess_cp) == ["claude-personal", "--resume", "cp1"]
    prov_ap, sess_ap = resolve("ap1")
    assert prov_ap.name == "agy-personal"
    assert prov_ap.resume_argv(sess_ap) == ["agy-personal", "--resume", "ap1"]

    # `cockpit providers` displays instances and scopes.
    res_prov = runner.invoke(cli, ["providers"])
    assert "claude-personal" in res_prov.output
    assert "agy-personal" in res_prov.output
    assert "Scopes:" in res_prov.output
    assert "personal" in res_prov.output

    # Top-level `cockpit -s personal` and `cockpit -S -s personal` forward to the picker.
    captured: dict = {}

    def fake_run_picker(**kwargs):
        captured.update(kwargs)

    monkeypatch.setattr("cockpit.commands.picker.run_picker", fake_run_picker)
    res_root = runner.invoke(cli, ["-s", "personal", "-S"])
    assert res_root.exit_code == 0, res_root.output
    assert captured["scopes"] == ("personal",)
    assert captured["content_search"] is True

    get_config.cache_clear()


def test_exclude_cwd_hides_noise_unless_all_is_passed(monkeypatch, tmp_path):
    claude_dir = tmp_path / "claude"
    write_claude_session(
        claude_dir,
        "real1",
        [
            cc_prompt("real work on widget", cwd="/Users/daniel/projects/personal/cockpit"),
            {"type": "ai-title", "aiTitle": "Real Session"},
        ],
    )
    write_claude_session(
        claude_dir,
        "smoke1",
        [
            cc_prompt("smoke test widget", cwd="/Users/daniel/.local/share/agent-harness/smoke/run1"),
            {"type": "ai-title", "aiTitle": "Smoke Session"},
        ],
    )

    config = Config(
        providers=["claude"],
        settings={"claude": ProviderSettings(type="claude", state_dir=claude_dir)},
        exclude_cwd=["*/agent-harness/smoke*"],
    )
    get_config.cache_clear()
    monkeypatch.setattr("cockpit.store.get_config", lambda: config)
    monkeypatch.setattr("cockpit.commands.search.get_config", lambda: config)
    monkeypatch.setattr("cockpit.commands.picker.get_config", lambda: config)

    runner = CliRunner()

    out_list = runner.invoke(cli, ["list"]).output
    assert "Real Session" in out_list
    assert "Smoke Session" not in out_list

    out_list_all = runner.invoke(cli, ["list", "--all"]).output
    assert "Real Session" in out_list_all
    assert "Smoke Session" in out_list_all

    out_search = runner.invoke(cli, ["search", "widget", "--fts"]).output
    assert "claude:real1" in out_search
    assert "claude:smoke1" not in out_search

    out_search_all = runner.invoke(cli, ["search", "widget", "--fts", "--all"]).output
    assert "claude:real1" in out_search_all
    assert "claude:smoke1" in out_search_all

    get_config.cache_clear()


def test_fzf_scope_cycling_and_mode_toggle(monkeypatch, tmp_path):
    from cockpit.commands.picker import (
        build_transform_action,
        format_prompt,
        next_scope,
        parse_prompt,
    )

    assert format_prompt("sessions", None) == "sessions [all]> "
    assert format_prompt("content", "personal") == "content [personal]> "
    assert parse_prompt("content [personal]> ") == ("content", "personal")
    assert parse_prompt("sessions [all]> ") == ("sessions", None)

    scopes = {"personal": ["claude-personal"], "work": ["claude-work"]}
    assert next_scope(None, scopes) == "personal"
    assert next_scope("personal", scopes) == "work"
    assert next_scope("work", scopes) is None

    config = Config(
        providers=["claude-personal", "claude-work"],
        settings={
            "claude-personal": ProviderSettings(type="claude", state_dir=tmp_path / "p"),
            "claude-work": ProviderSettings(type="claude", state_dir=tmp_path / "w"),
        },
        scopes=scopes,
    )
    get_config.cache_clear()
    monkeypatch.setattr("cockpit.commands.picker.get_config", lambda: config)

    # Toggle sessions [personal] -> content [personal]
    act = build_transform_action("toggle-mode", "sessions [personal]> ", query="tk")
    assert "disable-search" in act
    assert "change-prompt(content [personal]> )" in act
    assert "--scope=personal" in act

    # Cycle content [personal] -> content [work]
    act2 = build_transform_action("next-scope", "content [personal]> ", query="tk")
    assert "change-prompt(content [work]> )" in act2
    assert "_fzf-search" in act2
    assert "--scope=work" in act2

    # Cycle content [work] -> content [all]
    act3 = build_transform_action("next-scope", "content [work]> ", query="tk")
    assert "change-prompt(content [all]> )" in act3
    assert "--scope=" not in act3

    # CLI _fzf-action wrapper outputs the same transform string
    runner = CliRunner()
    res = runner.invoke(cli, ["_fzf-action", "next-scope", "--prompt", "sessions [all]> "])
    assert res.exit_code == 0, res.output
    assert "change-prompt(sessions [personal]> )" in res.output

    get_config.cache_clear()
