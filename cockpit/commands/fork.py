"""Fork (branch) a session."""

from __future__ import annotations

import click

from cockpit.providers import Capability, ProviderError
from cockpit.store import collect_sessions, resolve


def _latest_session_id() -> str | None:
    sessions = collect_sessions(limit=1, include_empty=True)
    return sessions[0].qualified_id if sessions else None


@click.command()
@click.argument("session_id", required=False)
@click.option("-n", "--turns", type=int, default=None, help="Only keep the last N turns.")
def fork_cmd(session_id: str | None, turns: int | None):
    """Fork a session, creating an independent branch with shared history."""
    if not session_id:
        session_id = _latest_session_id()
        if not session_id:
            raise click.ClickException("No sessions found.")
        click.echo(f"Auto-selected latest session: {session_id}")

    provider, source = resolve(session_id)

    if not provider.supports(Capability.FORK):
        raise click.ClickException(f"{provider.label} sessions cannot be forked yet.")

    click.echo("Forking session...")
    try:
        result = provider.fork(source.id, keep_turns=turns)
    except ProviderError as e:
        raise click.ClickException(str(e)) from e

    if result.truncated:
        click.echo(f"Truncated: kept {result.kept_turns} of {result.total_turns} turns")
    elif turns is not None and result.total_turns is not None:
        click.echo(f"Only {result.total_turns} turns exist, keeping all")

    forked = provider.get(result.new_id) or source
    forked.cwd = forked.cwd or source.cwd

    click.echo("")
    click.echo("Session forked successfully!")
    click.echo("")
    click.echo(f"New session: {result.new_id}")
    if source.summary:
        click.echo(f"From:        {source.display_name}")
    click.echo("")
    click.echo("To start the forked session:")
    click.echo("")
    click.echo(f"    {provider.resume_command(forked)}")
    click.echo("")
    click.echo("To return to the original:")
    click.echo("")
    click.echo(f"    {provider.resume_command(source)}")
