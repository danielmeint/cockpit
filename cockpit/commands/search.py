"""Full-text search across session transcripts."""

from __future__ import annotations

import re

import click

from cockpit.format import format_date, format_turns
from cockpit.models import KIND_META, KIND_THINKING, KIND_TOOL, Session, Turn
from cockpit.prefilter import safe_probe
from cockpit.store import (
    collect_sessions,
    enabled_providers,
    multiple_providers_active,
    provider_for,
)

_KIND_MARKERS = {KIND_META: "~", KIND_TOOL: "^", KIND_THINKING: "?"}


def _tag(turn: Turn) -> str:
    return f"{turn.role}{_KIND_MARKERS.get(turn.kind, '')}{'*' if turn.sidechain else ''}"


def _snippet(text: str, match: re.Match, context: int) -> str:
    start = max(0, match.start() - context)
    end = min(len(text), match.end() + context)
    body = text[start:end].replace("\n", " ").strip()
    return ("…" if start > 0 else "") + body + ("…" if end < len(text) else "")


def search_session(
    session: Session,
    pattern: re.Pattern,
    *,
    max_snippets: int = 3,
    context: int = 60,
    roles: tuple[str, ...] = ("user", "assistant"),
    include_subagents: bool = False,
    kinds: frozenset[str] = frozenset(),
) -> list[tuple[Turn, str]]:
    """Return (turn, snippet) pairs for matching transcript content."""
    hits: list[tuple[Turn, str]] = []
    for turn in provider_for(session).turns(session.id):
        if turn.role not in roles:
            continue
        if not turn.is_message and turn.kind not in kinds:
            continue
        if turn.sidechain and not include_subagents:
            continue
        match = pattern.search(turn.text)
        if match is None:
            continue
        hits.append((turn, _snippet(turn.text, match, context)))
        if len(hits) >= max_snippets:
            break
    return hits


def _candidates(
    query: str,
    *,
    regex: bool,
    ignore_case: bool,
    include_tools: bool,
    providers: tuple[str, ...],
) -> dict[str, set[str] | None] | None:
    """Ask ripgrep which sessions could possibly match, before anything is parsed.

    Returns None to mean "no narrowing" — the query is not safe to match against raw
    JSON, or ripgrep is unavailable. Any provider that cannot answer maps to None and
    is walked in full: a slow correct search beats a fast one that quietly loses
    results.
    """
    probe = safe_probe(query, regex=regex, synthesized_kinds=include_tools)
    if probe is None:
        return None
    return {
        provider.name: provider.candidate_ids(probe, ignore_case=ignore_case)
        for provider in enabled_providers(list(providers) or None)
    }


@click.command()
@click.argument("query")
@click.option("-n", "--limit", default=0, help="Max sessions to search (0 = all).")
@click.option("-p", "--provider", "providers", multiple=True, help="Limit to these providers.")
@click.option("--repo", default=None, help="Filter by repository name.")
@click.option("--cwd", default=None, help="Filter by working directory (substring).")
@click.option("-i", "--ignore-case", is_flag=True, help="Case-insensitive search.")
@click.option("-e", "--regex", is_flag=True, help="Treat QUERY as a regular expression.")
@click.option(
    "--role",
    type=click.Choice(["user", "assistant", "any"]),
    default="any",
    help="Only match messages from this role.",
)
@click.option("--include-subagents", is_flag=True, help="Also search subagent transcripts.")
@click.option(
    "--include-meta",
    is_flag=True,
    help="Also search harness-injected text (skill instructions, system notices).",
)
@click.option("--include-tools", is_flag=True, help="Also search tool calls and their output.")
@click.option("--include-thinking", is_flag=True, help="Also search extended reasoning blocks.")
@click.option("-C", "--context", default=60, help="Characters of context around each match.")
@click.option(
    "--no-prefilter",
    is_flag=True,
    help="Skip the ripgrep candidate pass and parse every session.",
)
def search_cmd(
    query: str,
    limit: int,
    providers: tuple[str, ...],
    repo: str | None,
    cwd: str | None,
    ignore_case: bool,
    regex: bool,
    role: str,
    include_subagents: bool,
    include_meta: bool,
    include_tools: bool,
    include_thinking: bool,
    context: int,
    no_prefilter: bool,
):
    """Search across all session conversations."""
    flags = re.IGNORECASE if ignore_case else 0
    try:
        pattern = re.compile(query if regex else re.escape(query), flags)
    except re.error as e:
        raise click.BadParameter(f"Invalid search pattern: {e}") from e

    candidates = None
    if not no_prefilter:
        candidates = _candidates(
            query,
            regex=regex,
            ignore_case=ignore_case,
            include_tools=include_tools,
            providers=providers,
        )

    sessions = collect_sessions(
        limit=limit,
        include_empty=False,
        providers=list(providers) or None,
        candidates=candidates,
    )
    if repo:
        sessions = [s for s in sessions if repo.lower() in (s.repository or "").lower()]
    if cwd:
        sessions = [s for s in sessions if cwd in s.cwd]

    roles = ("user", "assistant") if role == "any" else (role,)
    kinds = frozenset(
        k
        for k, on in (
            (KIND_META, include_meta),
            (KIND_TOOL, include_tools),
            (KIND_THINKING, include_thinking),
        )
        if on
    )
    show_provider = len(providers) != 1 and multiple_providers_active()

    found = 0
    for s in sessions:
        hits = search_session(
            s,
            pattern,
            context=context,
            roles=roles,
            include_subagents=include_subagents,
            kinds=kinds,
        )
        if not hits:
            continue
        found += 1
        badge = f"{s.provider}  " if show_provider else ""
        click.echo(
            f"\n● {badge}{format_date(s)}  {format_turns(s)}  "
            f"{s.display_name}  │  {s.display_cwd}"
        )
        click.echo(f"  id: {s.qualified_id}")
        for turn, snippet in hits:
            click.echo(f"  [{_tag(turn)}] {snippet}")

    if found == 0:
        click.echo(f'No matches for "{query}".')
    else:
        click.echo(f"\n{found} session(s) matched.")
