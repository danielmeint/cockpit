"""Interactive fzf session picker."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys

import click

from cockpit.format import format_date, format_turns
from cockpit.models import Session
from cockpit.providers import Capability
from cockpit.store import (
    collect_sessions,
    delete_session,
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
) -> str:
    """Generate fzf input lines. Shared with the `_fzf-reload` binding."""
    sessions = collect_sessions(limit=limit, include_empty=include_empty, providers=providers)
    show_provider = (providers is None or len(providers) != 1) and multiple_providers_active()
    badge_width = max((len(s.provider) for s in sessions), default=8) if show_provider else 0
    return "\n".join(
        _fzf_line(s, show_provider=show_provider, badge_width=badge_width) for s in sessions
    )


def _reload_argv(
    limit: int,
    empty: bool,
    providers: tuple[str, ...],
    scopes: tuple[str, ...] = (),
) -> str:
    parts = [f"cockpit _fzf-reload --limit={limit}"]
    if empty:
        parts.append("--empty")
    parts.extend(f"--provider={p}" for p in providers)
    parts.extend(f"--scope={s}" for s in scopes)
    return " ".join(parts)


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


@click.command()
@click.argument("query", default="")
@click.option("-n", "--limit", default=50, help="Max sessions to show (0 = all).")
@click.option("--empty", is_flag=True, help="Include sessions with 0 turns.")
@click.option("-p", "--provider", "providers", multiple=True, help="Limit to these providers.")
@click.option("-s", "--scope", "scopes", multiple=True, help="Limit to these configured scopes.")
def picker_cmd(
    query: str,
    limit: int,
    empty: bool,
    providers: tuple[str, ...],
    scopes: tuple[str, ...],
):
    """Interactive session picker (default command)."""
    if shutil.which("fzf") is None:
        click.echo("fzf is required for the picker. Install it or use 'cockpit list'.", err=True)
        sys.exit(1)

    selected = resolve_selection(providers, scopes)
    fzf_input = fzf_lines(limit=limit, include_empty=empty, providers=selected)
    if not fzf_input:
        click.echo("No sessions found.", err=True)
        sys.exit(1)

    reload_cmd = _reload_argv(limit, empty, providers, scopes)
    result = subprocess.run(
        [
            "fzf",
            "--query", query,
            "--with-nth=3",
            "--delimiter=\t",
            "--ansi",
            "--reverse",
            "--height=~50%",
            "--no-sort",
            "--header=enter=resume  ctrl-y=copy ID  ctrl-d=delete  ctrl-f=fork  ctrl-r=refresh",
            "--preview=cockpit _preview {1}",
            "--preview-window=down:6:wrap",
            "--bind=ctrl-y:execute-silent(echo -n {1} | pbcopy)+abort",
            f"--bind=ctrl-d:execute-silent(cockpit _delete {{1}})+reload({reload_cmd})",
            "--bind=ctrl-f:execute(cockpit fork {1})",
            f"--bind=ctrl-r:reload({reload_cmd})",
        ],
        input=fzf_input,
        capture_output=True,
        text=True,
    )

    if result.returncode != 0 or not result.stdout.strip():
        sys.exit(0)

    sid = result.stdout.strip().split("\t")[0]
    resume_session(sid)


@click.command(hidden=True)
@click.option("-n", "--limit", default=50)
@click.option("--empty", is_flag=True)
@click.option("-p", "--provider", "providers", multiple=True)
@click.option("-s", "--scope", "scopes", multiple=True)
def fzf_reload_cmd(
    limit: int,
    empty: bool,
    providers: tuple[str, ...],
    scopes: tuple[str, ...],
):
    """Internal: regenerate fzf lines for the reload binding."""
    selected = resolve_selection(providers, scopes)
    click.echo(fzf_lines(limit=limit, include_empty=empty, providers=selected))


@click.command(hidden=True)
@click.argument("session_id")
def delete_cmd(session_id: str):
    """Internal: delete a session on behalf of the picker."""
    freed = delete_session(session_id)
    click.echo(f"Deleted {session_id} ({freed} bytes)")
