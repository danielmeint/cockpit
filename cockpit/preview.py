"""fzf preview renderer (invoked as `cockpit _preview <session_id>`)."""

from __future__ import annotations

import click

from cockpit.format import format_size
from cockpit.models import Turn
from cockpit.providers import ProviderError
from cockpit.store import provider_for, resolve

_DIM = "\033[2m"
_CYAN = "\033[36m"
_GREEN = "\033[32m"
_YELLOW = "\033[33m"
_RESET = "\033[0m"


def recent_messages(session, count: int = 2, max_length: int = 300) -> list[Turn]:
    """Last N conversational turns, trimmed to one line each."""
    messages = [t for t in provider_for(session).turns(session.id) if t.is_message]
    trimmed = []
    for turn in messages[-count:]:
        text = turn.text.replace("\n", " ").strip()
        if len(text) > max_length:
            text = text[:max_length] + "…"
        trimmed.append(Turn(role=turn.role, text=text, kind=turn.kind, sidechain=turn.sidechain))
    return trimmed


@click.command(hidden=True)
@click.argument("session_id")
def preview_cmd(session_id: str):
    """Internal: render the fzf preview for a session."""
    try:
        provider, session = resolve(session_id)
    except ProviderError as e:
        click.echo(str(e))
        return

    header = [f"{_CYAN}Turns: {session.turn_count}{_RESET}", f"Size: {format_size(session.disk_bytes)}"]
    if session.active:
        label = f"● {session.status.upper()}" if session.status else "● ACTIVE"
        header.insert(0, f"{_GREEN}{label}{_RESET}")
    header.append(f"{_DIM}{provider.label}{_RESET}")
    click.echo("  │  ".join(header))

    if session.repository:
        click.echo(f"{_DIM}Repo:  {session.repository}  │  Branch: {session.branch}{_RESET}")
    if session.is_branch:
        click.echo(f"{_DIM}Fork of: {session.branch_of}{_RESET}")

    messages = recent_messages(session)
    if not messages:
        click.echo(f"{_DIM}(no messages){_RESET}")
        return

    click.echo(f"{_DIM}─── recent messages ───{_RESET}")
    for turn in messages:
        if turn.role == "user":
            click.echo(f"{_YELLOW}▸ {turn.text}{_RESET}")
        else:
            click.echo(f"{_DIM}◂ {turn.text}{_RESET}")
