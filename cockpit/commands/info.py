"""Detailed session info."""

from __future__ import annotations

import click

from cockpit.format import format_size
from cockpit.providers import Capability
from cockpit.store import provider_for, resolve


@click.command()
@click.argument("session_id")
def info_cmd(session_id: str):
    """Show detailed information about a session."""
    provider, session = resolve(session_id)

    state = "● ACTIVE" if session.active else "  inactive"
    if session.status:
        state += f" ({session.status})"
    if session.pid:
        state += f" (pid {session.pid})"
    click.echo(f"Session:    {session.id}")
    click.echo(f"Provider:   {provider.label}")
    click.echo(f"Status:     {state}")
    click.echo(f"Summary:    {session.display_name}")
    click.echo(f"Directory:  {session.display_cwd}")
    if session.repository:
        click.echo(f"Repository: {session.repository}")
    if session.branch:
        click.echo(f"Branch:     {session.branch}")
    click.echo(f"Turns:      {session.turn_count}")
    click.echo(f"Size:       {format_size(session.disk_bytes)}")
    click.echo(f"Created:    {session.created_at}")
    click.echo(f"Updated:    {session.updated_at}")
    if session.is_branch:
        click.echo(f"Fork of:    {session.branch_of}")
        if session.branch_note:
            click.echo(f"Note:       {session.branch_note}")

    if provider.supports(Capability.RESUME):
        click.echo(f"\nResume:     {provider.resume_command(session)}")

    prompts = [t for t in provider_for(session).turns(session.id) if t.is_prompt]
    if prompts:
        click.echo("\n─── last message ───")
        text = prompts[-1].text
        click.echo(text[:500] + "…" if len(text) > 500 else text)
