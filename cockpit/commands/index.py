"""Manage the local SQLite FTS5 search index."""

from __future__ import annotations

import os

import click

from cockpit.format import format_size
from cockpit.store import enabled_providers, get_index, resolve_selection


@click.command()
@click.option("-p", "--provider", "providers", multiple=True, help="Limit sync to these providers.")
@click.option("-s", "--scope", "scopes", multiple=True, help="Limit sync to these configured scopes.")
@click.option("--rebuild", is_flag=True, help="Drop and rebuild the index from scratch.")
@click.option("--clear", is_flag=True, help="Delete the index database file.")
@click.option("--status", "status_only", is_flag=True, help="Show index status without syncing.")
def index_cmd(
    providers: tuple[str, ...],
    scopes: tuple[str, ...],
    rebuild: bool,
    clear: bool,
    status_only: bool,
):
    """Sync, inspect, or rebuild the local SQLite FTS5 session index."""
    index = get_index()
    home = os.path.expanduser("~")
    display_path = str(index.path).replace(home, "~")

    if clear:
        freed = index.clear()
        click.echo(f"Cleared index at {display_path} ({format_size(freed)} freed).")
        return

    if not status_only:
        selected = resolve_selection(providers, scopes)
        active = enabled_providers(selected)
        stats = index.sync(active, rebuild=rebuild)
        verb = "Rebuilt" if rebuild else "Synced"
        click.echo(
            f"{verb} index in {stats.elapsed_ms:.0f} ms "
            f"(indexed={stats.indexed}, unchanged={stats.unchanged}, removed={stats.removed})."
        )

    st = index.status()
    if not st.exists:
        click.echo(f"Index not created yet ({display_path}). Run 'cockpit index' to build it.")
        return

    click.echo(f"Path:      {display_path}")
    click.echo(f"Size:      {format_size(st.size_bytes)}")
    click.echo(f"Sessions:  {st.sessions}")
    click.echo(f"Turns:     {st.turns}")
    if st.last_sync:
        click.echo(f"Last sync: {st.last_sync}")
    if st.by_provider:
        width = max(len(p) for p in st.by_provider)
        click.echo("By provider:")
        for name, count in st.by_provider.items():
            click.echo(f"  {count:4d}  {name:<{width}}")
