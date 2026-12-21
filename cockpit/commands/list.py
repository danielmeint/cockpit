"""Plain-text session list."""

from __future__ import annotations

import click

from cockpit.format import format_date, format_size, format_turns
from cockpit.store import collect_sessions, multiple_providers_active, resolve_selection


@click.command()
@click.option("-n", "--limit", default=50, help="Max sessions to show (0 = all).")
@click.option("--empty", is_flag=True, help="Include sessions with 0 turns.")
@click.option("--size", is_flag=True, help="Show disk usage per session.")
@click.option("-p", "--provider", "providers", multiple=True, help="Limit to these providers.")
@click.option("-s", "--scope", "scopes", multiple=True, help="Limit to these configured scopes.")
@click.option("--all", "include_excluded", is_flag=True, help="Include sessions matching exclude_cwd.")
def list_cmd(
    limit: int,
    empty: bool,
    size: bool,
    providers: tuple[str, ...],
    scopes: tuple[str, ...],
    include_excluded: bool,
):
    """List sessions with turn counts."""
    selected = resolve_selection(providers, scopes)
    sessions = collect_sessions(
        limit=limit,
        include_empty=empty,
        compute_disk=size,
        providers=selected,
        include_excluded=include_excluded,
    )

    if not sessions:
        click.echo("No sessions found.")
        return

    show_provider = (selected is None or len(selected) != 1) and multiple_providers_active()
    badge_width = max((len(s.provider) for s in sessions), default=8) if show_provider else 0

    for s in sessions:
        dot = "● " if s.active else "  "
        badge = f"{s.provider:>{badge_width}}  " if show_provider else ""
        branch = " ⑂" if s.is_branch else ""
        sz = f"  {format_size(s.disk_bytes)}" if size else ""
        click.echo(
            f"{dot}{badge}{format_date(s)}  {format_turns(s):>6}  "
            f"{s.display_name}{branch}{sz}  │  {s.display_cwd}"
        )
