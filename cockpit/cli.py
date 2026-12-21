"""CLI entrypoint for cockpit."""

import click

from cockpit.commands.fork import fork_cmd
from cockpit.commands.index import index_cmd
from cockpit.commands.info import info_cmd
from cockpit.commands.list import list_cmd
from cockpit.commands.picker import (
    delete_cmd,
    fzf_action_cmd,
    fzf_reload_cmd,
    fzf_search_cmd,
    picker_cmd,
)
from cockpit.commands.providers import providers_cmd
from cockpit.commands.prune import prune_cmd
from cockpit.commands.search import search_cmd
from cockpit.commands.stats import stats_cmd
from cockpit.preview import preview_cmd
from cockpit.providers import ProviderError


class CockpitGroup(click.Group):
    """Renders provider failures as clean CLI errors instead of tracebacks."""

    def invoke(self, ctx: click.Context):
        try:
            return super().invoke(ctx)
        except ProviderError as e:
            raise click.ClickException(str(e)) from e


@click.group(cls=CockpitGroup, invoke_without_command=True)
@click.option("-n", "--limit", default=50, help="Max sessions in the default picker (0 = all).")
@click.option("--empty", is_flag=True, help="Include empty sessions in the default picker.")
@click.option("-p", "--provider", "providers", multiple=True, help="Limit to these providers.")
@click.option("-s", "--scope", "scopes", multiple=True, help="Limit to these configured scopes.")
@click.option(
    "-S",
    "--content",
    is_flag=True,
    help="Start the default picker in live full-text content search mode.",
)
@click.option("--all", "include_excluded", is_flag=True, help="Include sessions matching exclude_cwd.")
@click.pass_context
def cli(
    ctx: click.Context,
    limit: int,
    empty: bool,
    providers: tuple[str, ...],
    scopes: tuple[str, ...],
    content: bool,
    include_excluded: bool,
):
    """Manage, search, and clean up local coding-agent sessions."""
    if ctx.invoked_subcommand is None:
        ctx.invoke(
            picker_cmd,
            limit=limit,
            empty=empty,
            providers=providers,
            scopes=scopes,
            content=content,
            include_excluded=include_excluded,
        )


cli.add_command(list_cmd, "list")
cli.add_command(picker_cmd, "resume")
cli.add_command(fork_cmd, "fork")
cli.add_command(index_cmd, "index")
cli.add_command(info_cmd, "info")
cli.add_command(prune_cmd, "prune")
cli.add_command(providers_cmd, "providers")
cli.add_command(search_cmd, "search")
cli.add_command(stats_cmd, "stats")

# Internal commands used by fzf bindings.
cli.add_command(fzf_action_cmd, "_fzf-action")
cli.add_command(fzf_reload_cmd, "_fzf-reload")
cli.add_command(fzf_search_cmd, "_fzf-search")
cli.add_command(preview_cmd, "_preview")
cli.add_command(delete_cmd, "_delete")
