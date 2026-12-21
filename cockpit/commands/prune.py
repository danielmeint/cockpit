"""Prune empty sessions."""

from __future__ import annotations

from datetime import UTC, datetime

import click

from cockpit.format import format_date, format_size
from cockpit.models import Session
from cockpit.store import collect_sessions, provider_for, resolve_selection

_UNITS = {"h": 3600, "d": 86400, "w": 604800}


def _parse_age(age_str: str) -> int:
    """Parse an age string like '30d', '2w', '6h' into seconds."""
    suffix = age_str[-1].lower() if age_str else ""
    if suffix not in _UNITS:
        raise click.BadParameter(f"Unknown unit '{suffix}'. Use h/d/w (e.g. 30d, 2w).")
    try:
        value = int(age_str[:-1])
    except ValueError as exc:
        raise click.BadParameter(f"Invalid number in '{age_str}'.") from exc
    return value * _UNITS[suffix]


def _older_than(session: Session, max_age_secs: int, now: datetime) -> bool:
    ts = session.updated_at or session.created_at
    if not ts:
        return True  # no timestamp to trust; treat as stale
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return True
    return (now - dt).total_seconds() > max_age_secs


@click.command()
@click.option("--older-than", default=None, help="Only prune sessions older than this (e.g. 30d, 2w).")
@click.option("-p", "--provider", "providers", multiple=True, help="Limit to these providers.")
@click.option("-s", "--scope", "scopes", multiple=True, help="Limit to these configured scopes.")
@click.option("--dry-run", is_flag=True, help="Show what would be deleted without deleting.")
@click.option("--force", is_flag=True, help="Delete without confirmation.")
def prune_cmd(
    older_than: str | None,
    providers: tuple[str, ...],
    scopes: tuple[str, ...],
    dry_run: bool,
    force: bool,
):
    """Delete empty sessions (no human turns) to free disk space."""
    selected = resolve_selection(providers, scopes)
    sessions = collect_sessions(
        limit=0, include_empty=True, compute_disk=True, providers=selected
    )
    candidates = [s for s in sessions if s.is_empty and not s.active]

    if older_than:
        max_age = _parse_age(older_than)
        now = datetime.now(UTC)
        candidates = [s for s in candidates if _older_than(s, max_age, now)]

    if not candidates:
        click.echo("No empty sessions to prune.")
        return

    total_bytes = sum(s.disk_bytes for s in candidates)
    click.echo(f"Found {len(candidates)} empty session(s) ({format_size(total_bytes)}):")
    click.echo("")
    for s in candidates[:20]:
        click.echo(
            f"  {format_date(s)}  {format_size(s.disk_bytes):>5}  "
            f"{s.display_name}  │  {s.display_cwd}"
        )
    if len(candidates) > 20:
        click.echo(f"  ... and {len(candidates) - 20} more")

    if dry_run:
        click.echo(f"\nDry run — would free {format_size(total_bytes)}.")
        return

    if not force:
        click.echo("")
        click.confirm(
            f"Delete {len(candidates)} session(s) and free {format_size(total_bytes)}?", abort=True
        )

    freed = sum(provider_for(s).delete(s.id) for s in candidates)
    click.echo(f"\nDeleted {len(candidates)} session(s), freed {format_size(freed)}.")
