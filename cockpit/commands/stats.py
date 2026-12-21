"""Aggregate session statistics."""

from __future__ import annotations

from collections import Counter

import click

from cockpit.format import format_size
from cockpit.store import collect_sessions, multiple_providers_active, resolve_selection


@click.command()
@click.option("-p", "--provider", "providers", multiple=True, help="Limit to these providers.")
@click.option("-s", "--scope", "scopes", multiple=True, help="Limit to these configured scopes.")
@click.option("--all", "include_excluded", is_flag=True, help="Include sessions matching exclude_cwd.")
def stats_cmd(providers: tuple[str, ...], scopes: tuple[str, ...], include_excluded: bool):
    """Show aggregate session statistics."""
    selected = resolve_selection(providers, scopes)
    sessions = collect_sessions(
        limit=0,
        include_empty=True,
        compute_disk=True,
        providers=selected,
        include_excluded=include_excluded,
    )
    if not sessions:
        click.echo("No sessions found.")
        return

    click.echo("═══ Cockpit Stats ═══")
    click.echo("")
    click.echo(f"Sessions:     {len(sessions)}")
    click.echo(f"  Active:     {sum(1 for s in sessions if s.active)}")
    empty = [s for s in sessions if s.is_empty]
    click.echo(f"  Empty:      {len(empty)} ({format_size(sum(s.disk_bytes for s in empty))})")
    click.echo(f"  Branches:   {sum(1 for s in sessions if s.is_branch)}")
    click.echo(f"Total turns:  {sum(s.turn_count for s in sessions)}")
    click.echo(f"Disk usage:   {format_size(sum(s.disk_bytes for s in sessions))}")
    click.echo("")

    if (selected is None or len(selected) != 1) and multiple_providers_active():
        click.echo("─── By provider ───")
        by_provider: Counter[str] = Counter(s.provider for s in sessions)
        width = max((len(name) for name in by_provider), default=10)
        for name, count in by_provider.most_common():
            size = format_size(sum(s.disk_bytes for s in sessions if s.provider == name))
            click.echo(f"  {count:4d}  {name:<{width}}  {size:>7}")
        click.echo("")

    repos: Counter[str] = Counter(s.repository or "(none)" for s in sessions)
    click.echo("─── By repository ───")
    for repo, count in repos.most_common(10):
        click.echo(f"  {count:4d}  {repo}")
    click.echo("")

    click.echo("─── Largest sessions ───")
    for s in sorted(sessions, key=lambda s: s.disk_bytes, reverse=True)[:5]:
        click.echo(
            f"  {format_size(s.disk_bytes):>6}  [{s.turn_count}↻]  "
            f"{s.display_name}  │  {s.display_cwd}"
        )

    months: Counter[str] = Counter()
    for s in sessions:
        ts = s.updated_at or s.created_at
        if ts and len(ts) >= 7:
            months[ts[:7]] += 1
    if months:
        click.echo("")
        click.echo("─── By month ───")
        for month in sorted(months, reverse=True)[:6]:
            click.echo(f"  {month}  {months[month]:4d} sessions")
