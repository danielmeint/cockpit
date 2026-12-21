"""Interactive fzf session picker with live FTS5 content search and scope cycling."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys

import click

from cockpit.config import get_config
from cockpit.format import format_date, format_turns
from cockpit.models import KIND_META, KIND_THINKING, KIND_TOOL, Session, Turn
from cockpit.providers import Capability
from cockpit.store import (
    collect_sessions,
    delete_session,
    enabled_providers,
    get_index,
    multiple_providers_active,
    resolve,
    resolve_selection,
)

_BOLD = "\033[1m"
_DIM = "\033[2m"
_GREEN = "\033[32m"
_CYAN = "\033[36m"
_MAGENTA = "\033[35m"
_BLUE = "\033[34m"
_RESET = "\033[0m"

_KIND_MARKERS = {KIND_META: "~", KIND_TOOL: "^", KIND_THINKING: "?"}

_LIST_HEADER = (
    "enter=resume  ctrl-s=content  ctrl-g=scope  ctrl-y=copy ID  "
    "ctrl-d=delete  ctrl-f=fork  ctrl-r=refresh"
)
_SEARCH_HEADER = "enter=resume  ctrl-s=sessions  ctrl-g=scope  ctrl-y=copy ID"

_PREVIEW_CMD = (
    "cockpit _preview {1}; "
    "if [ -n {4} ]; then "
    "printf '\\n\\033[2m─── matches ───\\033[0m\\n'; "
    "printf '%s\\n' {4} | tr '\\037' '\\n'; "
    "fi"
)

_PROMPT_RE = re.compile(r"^(sessions|content)\s+\[([^\]]+)\]>")


def format_prompt(mode: str, scope: str | None) -> str:
    return f"{mode} [{scope or 'all'}]> "


def parse_prompt(prompt: str) -> tuple[str, str | None]:
    match = _PROMPT_RE.match((prompt or "").strip())
    if not match:
        return "sessions", None
    mode, raw_scope = match.group(1), match.group(2).strip()
    return mode, (None if raw_scope in ("", "all") else raw_scope)


def next_scope(current: str | None, scopes_cfg: dict[str, list[str]]) -> str | None:
    if not scopes_cfg:
        return None
    cycle: list[str | None] = [None, *scopes_cfg.keys()]
    try:
        idx = cycle.index(current)
    except ValueError:
        return cycle[0]
    return cycle[(idx + 1) % len(cycle)]


def _turn_tag(turn: Turn) -> str:
    return f"{turn.role}{_KIND_MARKERS.get(turn.kind, '')}{'*' if turn.sidechain else ''}"


def format_fzf_line(
    s: Session,
    *,
    show_provider: bool,
    badge_width: int = 8,
    extra: str = "",
) -> str:
    dot = f"{_GREEN}●{_RESET} " if s.active else "  "
    badge = f"{_BLUE}{s.provider:>{badge_width}}{_RESET}  " if show_provider else ""
    branch = f" {_MAGENTA}⑂{_RESET}" if s.is_branch else ""
    name_color = _BOLD if s.turn_count > 0 else _DIM
    display = (
        f"{dot}{badge}{_DIM}{format_date(s)}{_RESET}  {_CYAN}{format_turns(s):>6}{_RESET}  "
        f"{name_color}{s.display_name}{_RESET}{branch}  │  {_DIM}{s.display_cwd}{_RESET}"
    )
    # Columns 1 and 2 are machine-readable; fzf displays column 3 only.
    if extra:
        return f"{s.qualified_id}\t{s.cwd}\t{display}\t{extra}"
    return f"{s.qualified_id}\t{s.cwd}\t{display}"


def _fzf_line(s: Session, *, show_provider: bool, badge_width: int = 8) -> str:
    return format_fzf_line(s, show_provider=show_provider, badge_width=badge_width)


def fzf_lines(
    limit: int = 50,
    include_empty: bool = False,
    providers: list[str] | None = None,
    *,
    sync_index: bool = True,
    include_excluded: bool = False,
) -> str:
    """Generate fzf input lines. Shared with the `_fzf-reload` binding."""
    sessions = collect_sessions(
        limit=limit,
        include_empty=include_empty,
        providers=providers,
        sync_index=sync_index,
        include_excluded=include_excluded,
    )
    show_provider = (providers is None or len(providers) != 1) and multiple_providers_active()
    badge_width = max((len(s.provider) for s in sessions), default=8) if show_provider else 0
    return "\n".join(
        _fzf_line(s, show_provider=show_provider, badge_width=badge_width) for s in sessions
    )


def fzf_search_lines(
    query: str,
    *,
    limit: int = 50,
    providers: list[str] | None = None,
    sync_index: bool = False,
    include_excluded: bool = False,
    include_tools: bool = False,
    include_meta: bool = False,
    include_thinking: bool = False,
) -> str:
    """Generate FTS5-ranked fzf lines (with snippet preview in column 4)."""
    if not query.strip():
        return fzf_lines(
            limit=limit,
            include_empty=False,
            providers=providers,
            sync_index=sync_index,
            include_excluded=include_excluded,
        )

    config = get_config()
    filter_excluded = not include_excluded and bool(config.exclude_cwd)
    active = enabled_providers(providers)
    kinds = frozenset(
        k
        for k, on in (
            (KIND_META, include_meta),
            (KIND_TOOL, include_tools),
            (KIND_THINKING, include_thinking),
        )
        if on
    )
    matches = get_index().search_fts(
        query,
        active,
        limit=0 if filter_excluded else limit,
        kinds=kinds,
        sort="rank",
        sync_first=sync_index,
    )
    if filter_excluded:
        matches = [(s, hits) for s, hits in matches if not config.is_excluded_cwd(s.cwd)]
        if limit > 0:
            matches = matches[:limit]

    show_provider = (providers is None or len(providers) != 1) and multiple_providers_active()
    badge_width = max((len(s.provider) for s, _ in matches), default=8) if show_provider else 0

    lines: list[str] = []
    for session, hits in matches:
        snippet_blob = "\x1f".join(
            f"[{_turn_tag(turn)}] {snippet}".replace("\t", " ") for turn, snippet in hits
        )
        lines.append(
            format_fzf_line(
                session,
                show_provider=show_provider,
                badge_width=badge_width,
                extra=snippet_blob,
            )
        )
    return "\n".join(lines)


def _reload_argv(
    limit: int,
    empty: bool,
    providers: tuple[str, ...],
    scopes: tuple[str, ...] = (),
    *,
    include_excluded: bool = False,
    from_prompt: bool = False,
) -> str:
    parts = [f"cockpit _fzf-reload --limit={limit}"]
    if empty:
        parts.append("--empty")
    if include_excluded:
        parts.append("--all")
    if from_prompt:
        parts.append('--from-prompt="$FZF_PROMPT"')
    else:
        parts.extend(f"--scope={shlex.quote(s)}" for s in scopes)
    parts.extend(f"--provider={shlex.quote(p)}" for p in providers)
    return " ".join(parts)


def _search_reload_argv(
    limit: int,
    providers: tuple[str, ...],
    scopes: tuple[str, ...] = (),
    *,
    include_excluded: bool = False,
    from_prompt: bool = False,
) -> str:
    parts = [f"cockpit _fzf-search --no-sync --limit={limit}"]
    if include_excluded:
        parts.append("--all")
    if from_prompt:
        parts.append('--from-prompt="$FZF_PROMPT"')
    else:
        parts.extend(f"--scope={shlex.quote(s)}" for s in scopes)
    parts.extend(f"--provider={shlex.quote(p)}" for p in providers)
    return " ".join(parts)


def _action_argv(
    action: str,
    limit: int,
    empty: bool,
    providers: tuple[str, ...],
    *,
    include_excluded: bool = False,
) -> str:
    parts = [f"cockpit _fzf-action {action} --limit={limit}"]
    if empty:
        parts.append("--empty")
    if include_excluded:
        parts.append("--all")
    parts.extend(f"--provider={shlex.quote(p)}" for p in providers)
    parts.append('--prompt="$FZF_PROMPT"')
    parts.append("--query={q}")
    return " ".join(parts)


def build_transform_action(
    action: str,
    prompt: str,
    *,
    query: str = "",
    limit: int = 50,
    empty: bool = False,
    providers: tuple[str, ...] = (),
    include_excluded: bool = False,
) -> str:
    """Compute the fzf ``transform`` action string for mode/scope transitions."""
    mode, current_scope = parse_prompt(prompt)
    if action == "toggle-mode":
        new_mode = "sessions" if mode == "content" else "content"
        new_scope = current_scope
    elif action == "next-scope":
        new_mode = mode
        new_scope = next_scope(current_scope, get_config().scopes)
    else:
        return ""

    new_prompt = format_prompt(new_mode, new_scope)
    new_header = _SEARCH_HEADER if new_mode == "content" else _LIST_HEADER
    scope_tuple = (new_scope,) if new_scope else ()

    if new_mode == "content":
        reload_cmd = (
            _search_reload_argv(
                limit, providers, scope_tuple, include_excluded=include_excluded
            )
            + f" {shlex.quote(query)}"
        )
        if action == "toggle-mode":
            return (
                f"disable-search+change-prompt({new_prompt})+change-header({new_header})"
                f"+rebind(change)+reload({reload_cmd})"
            )
        return f"change-prompt({new_prompt})+reload({reload_cmd})"

    reload_cmd = _reload_argv(
        limit, empty, providers, scope_tuple, include_excluded=include_excluded
    )
    if action == "toggle-mode":
        return (
            f"enable-search+change-prompt({new_prompt})+change-header({new_header})"
            f"+unbind(change)+reload({reload_cmd})"
        )
    return f"change-prompt({new_prompt})+reload({reload_cmd})"


def resume_session(sid: str) -> None:
    """Resolve and exec into the session's agent binary in its original directory."""
    provider, session = resolve(sid)

    if not provider.supports(Capability.RESUME):
        click.echo(f"{provider.label} sessions cannot be resumed by cockpit.", err=True)
        sys.exit(1)

    if session.active:
        click.echo(f"Session is already active (pid {session.pid}).")
        click.echo(f"\n    {provider.resume_command(session)}")
        sys.exit(1)

    cwd = session.cwd or os.path.expanduser("~")
    if not os.path.isdir(cwd):
        click.echo(f"Original directory no longer exists ({cwd}); resuming in ~.", err=True)
        cwd = os.path.expanduser("~")
    argv = provider.resume_argv(session)
    click.echo(f"Resuming in {cwd} ...")
    os.chdir(cwd)
    os.execvp(argv[0], argv)


def run_picker(
    *,
    query: str = "",
    limit: int = 50,
    empty: bool = False,
    providers: tuple[str, ...] = (),
    scopes: tuple[str, ...] = (),
    content_search: bool = False,
    include_excluded: bool = False,
) -> None:
    """Launch the interactive fzf picker (session list or live FTS5 content search)."""
    if shutil.which("fzf") is None:
        click.echo("fzf is required for the picker. Install it or use 'cockpit list'.", err=True)
        sys.exit(1)

    selected = resolve_selection(providers, scopes)
    # Sync all enabled providers up front so ctrl-g scope cycling stays instant.
    all_active = enabled_providers(None)
    if all_active and all(p.session_fingerprints() is not None for p in all_active):
        get_index().sync(all_active)

    if content_search and query.strip():
        fzf_input = fzf_search_lines(
            query,
            limit=limit,
            providers=selected,
            sync_index=False,
            include_excluded=include_excluded,
        )
    else:
        fzf_input = fzf_lines(
            limit=limit,
            include_empty=empty,
            providers=selected,
            sync_index=False,
            include_excluded=include_excluded,
        )

    if not fzf_input and not content_search:
        click.echo("No sessions found.", err=True)
        sys.exit(1)

    initial_scope = scopes[0] if len(scopes) == 1 else None
    initial_mode = "content" if content_search else "sessions"
    initial_prompt = format_prompt(initial_mode, initial_scope)

    reload_prompt_cmd = _reload_argv(
        limit, empty, providers, include_excluded=include_excluded, from_prompt=True
    )
    search_prompt_cmd = _search_reload_argv(
        limit, providers, include_excluded=include_excluded, from_prompt=True
    )
    toggle_cmd = _action_argv(
        "toggle-mode", limit, empty, providers, include_excluded=include_excluded
    )
    cycle_cmd = _action_argv(
        "next-scope", limit, empty, providers, include_excluded=include_excluded
    )

    fzf_args = [
        "fzf",
        "--query",
        query,
        "--with-nth=3",
        "--delimiter=\t",
        "--ansi",
        "--reverse",
        "--height=~60%",
        "--no-sort",
        f"--prompt={initial_prompt}",
        f"--header={_SEARCH_HEADER if content_search else _LIST_HEADER}",
        f"--preview={_PREVIEW_CMD}",
        "--preview-window=down:9:wrap",
        f"--bind=change:reload:{search_prompt_cmd} {{q}}",
        f"--bind=ctrl-s:transform:{toggle_cmd}",
        f"--bind=ctrl-g:transform:{cycle_cmd}",
        "--bind=ctrl-y:execute-silent(echo -n {1} | pbcopy)+abort",
        f"--bind=ctrl-d:execute-silent(cockpit _delete {{1}})+reload({reload_prompt_cmd})",
        "--bind=ctrl-f:execute(cockpit fork {1})",
        f"--bind=ctrl-r:reload({reload_prompt_cmd})",
    ]
    if content_search:
        fzf_args.append("--disabled")
    else:
        fzf_args.append("--bind=start:unbind(change)")

    result = subprocess.run(
        fzf_args,
        input=fzf_input,
        capture_output=True,
        text=True,
    )

    if result.returncode != 0 or not result.stdout.strip():
        sys.exit(0)

    sid = result.stdout.strip().split("\t")[0]
    resume_session(sid)


@click.command()
@click.argument("query", default="")
@click.option("-n", "--limit", default=50, help="Max sessions to show (0 = all).")
@click.option("--empty", is_flag=True, help="Include sessions with 0 turns.")
@click.option("-p", "--provider", "providers", multiple=True, help="Limit to these providers.")
@click.option("-s", "--scope", "scopes", multiple=True, help="Limit to these configured scopes.")
@click.option(
    "-S",
    "--content",
    is_flag=True,
    help="Start in live full-text content search mode (toggle anytime with ctrl-s).",
)
@click.option("--all", "include_excluded", is_flag=True, help="Include sessions matching exclude_cwd.")
def picker_cmd(
    query: str,
    limit: int,
    empty: bool,
    providers: tuple[str, ...],
    scopes: tuple[str, ...],
    content: bool,
    include_excluded: bool,
):
    """Interactive session picker (default command)."""
    run_picker(
        query=query,
        limit=limit,
        empty=empty,
        providers=providers,
        scopes=scopes,
        content_search=content,
        include_excluded=include_excluded,
    )


def _effective_scopes(scopes: tuple[str, ...], from_prompt: str | None) -> tuple[str, ...]:
    if from_prompt is not None:
        _, parsed_scope = parse_prompt(from_prompt)
        return (parsed_scope,) if parsed_scope else ()
    return scopes


@click.command(hidden=True)
@click.option("-n", "--limit", default=50)
@click.option("--empty", is_flag=True)
@click.option("-p", "--provider", "providers", multiple=True)
@click.option("-s", "--scope", "scopes", multiple=True)
@click.option("--all", "include_excluded", is_flag=True)
@click.option("--from-prompt", default=None)
def fzf_reload_cmd(
    limit: int,
    empty: bool,
    providers: tuple[str, ...],
    scopes: tuple[str, ...],
    include_excluded: bool,
    from_prompt: str | None,
):
    """Internal: regenerate fzf lines for the reload binding."""
    selected = resolve_selection(providers, _effective_scopes(scopes, from_prompt))
    click.echo(
        fzf_lines(
            limit=limit,
            include_empty=empty,
            providers=selected,
            include_excluded=include_excluded,
        )
    )


@click.command(hidden=True)
@click.argument("query", default="")
@click.option("-n", "--limit", default=50)
@click.option("-p", "--provider", "providers", multiple=True)
@click.option("-s", "--scope", "scopes", multiple=True)
@click.option("--all", "include_excluded", is_flag=True)
@click.option("--from-prompt", default=None)
@click.option("--no-sync", is_flag=True)
def fzf_search_cmd(
    query: str,
    limit: int,
    providers: tuple[str, ...],
    scopes: tuple[str, ...],
    include_excluded: bool,
    from_prompt: str | None,
    no_sync: bool,
):
    """Internal: FTS5 live-search lines for fzf's change:reload binding."""
    selected = resolve_selection(providers, _effective_scopes(scopes, from_prompt))
    click.echo(
        fzf_search_lines(
            query,
            limit=limit,
            providers=selected,
            sync_index=not no_sync,
            include_excluded=include_excluded,
        )
    )


@click.command(hidden=True)
@click.argument("action", type=click.Choice(["toggle-mode", "next-scope"]))
@click.option("--prompt", default="")
@click.option("--query", default="")
@click.option("-n", "--limit", default=50)
@click.option("--empty", is_flag=True)
@click.option("-p", "--provider", "providers", multiple=True)
@click.option("--all", "include_excluded", is_flag=True)
def fzf_action_cmd(
    action: str,
    prompt: str,
    query: str,
    limit: int,
    empty: bool,
    providers: tuple[str, ...],
    include_excluded: bool,
):
    """Internal: emit fzf transform actions for ctrl-s and ctrl-g."""
    click.echo(
        build_transform_action(
            action,
            prompt,
            query=query,
            limit=limit,
            empty=empty,
            providers=providers,
            include_excluded=include_excluded,
        )
    )


@click.command(hidden=True)
@click.argument("session_id")
def delete_cmd(session_id: str):
    """Internal: delete a session on behalf of the picker."""
    freed = delete_session(session_id)
    click.echo(f"Deleted {session_id} ({freed} bytes)")
