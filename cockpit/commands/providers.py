"""Show which agent backends cockpit can see."""

from __future__ import annotations

import os

import click

from cockpit.config import get_config
from cockpit.providers import Capability, build, registered_names


@click.command()
def providers_cmd():
    """List registered providers and whether they are present on this machine."""
    config = get_config()
    order = config.order()
    unlisted = [n for n in sorted(registered_names()) if n not in order]

    for name in [*order, *unlisted]:
        settings = config.settings_for(name)
        try:
            provider = build(name, settings)
        except Exception:  # noqa: BLE001 - a broken provider must not break the listing
            click.echo(f"  ?  {name:<10} (failed to load)")
            continue

        if not settings.enabled:
            mark, note = "-", "disabled in config"
        elif provider.available:
            mark, note = "●", str(provider.state_dir).replace(os.path.expanduser("~"), "~")
        else:
            home = os.path.expanduser("~")
            mark, note = " ", f"not found at {str(provider.state_dir).replace(home, chr(126))}"

        caps = ",".join(sorted(c.value for c in Capability if provider.supports(c)))
        click.echo(f"  {mark}  {name:<10} {caps:<22} {note}")
