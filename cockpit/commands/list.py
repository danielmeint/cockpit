"""Plain-text session list."""

from __future__ import annotations

import click

from cockpit.format import format_date, format_size, format_turns
from cockpit.store import collect_sessions, multiple_providers_active


@click.command()
@click.option("-n", "--limit", default=50, help="Max sessions to show (0 = all).")
@click.option("--empty", is_flag=True, help="Include sessions with 0 turns.")
@click.option("--size", is_flag=True, help="Show disk usage per session.")
@click.option("-p", "--provider", "providers", multiple=True, help="Limit to these providers.")
def list_cmd(limit: int, empty: bool, size: bool, providers: tuple[str, ...]):
    """List sessions with turn counts."""
    sessions = collect_sessions(
        limit=limit,
        include_empty=empty,
        compute_disk=size,
        providers=list(providers) or None,
    )

    if not sessions:
        click.echo("No sessions found.")
        return

    show_provider = len(providers) != 1 and multiple_providers_active()

    for s in sessions:
        dot = "● " if s.active else "  "
        badge = f"{s.provider:>8}  " if show_provider else ""
        branch = " ⑂" if s.is_branch else ""
        sz = f"  {format_size(s.disk_bytes)}" if size else ""
        click.echo(
            f"{dot}{badge}{format_date(s)}  {format_turns(s):>6}  "
            f"{s.display_name}{branch}{sz}  │  {s.display_cwd}"
        )
