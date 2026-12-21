"""Full-text search across session transcripts."""

from __future__ import annotations

import re
import shutil
import subprocess
import sys

import click

from cockpit.commands.picker import format_fzf_line, resume_session, run_picker
from cockpit.config import get_config
from cockpit.format import format_date, format_turns
from cockpit.models import KIND_META, KIND_THINKING, KIND_TOOL, Session, Turn
from cockpit.prefilter import safe_probe
from cockpit.store import (
    collect_sessions,
    enabled_providers,
    get_index,
    multiple_providers_active,
    provider_for,
    resolve_selection,
)

_KIND_MARKERS = {KIND_META: "~", KIND_TOOL: "^", KIND_THINKING: "?"}


def _tag(turn: Turn) -> str:
    return f"{turn.role}{_KIND_MARKERS.get(turn.kind, '')}{'*' if turn.sidechain else ''}"


def _snippet(text: str, match: re.Match, context: int) -> str:
    start = max(0, match.start() - context)
    end = min(len(text), match.end() + context)
    body = text[start:end].replace("\n", " ").strip()
    return ("…" if start > 0 else "") + body + ("…" if end < len(text) else "")


def _search_and_count(
    session: Session,
    pattern: re.Pattern,
    *,
    max_snippets: int = 3,
    context: int = 60,
    roles: tuple[str, ...] = ("user", "assistant"),
    include_subagents: bool = False,
    kinds: frozenset[str] = frozenset(),
    count_prompts: bool = False,
) -> tuple[list[tuple[Turn, str]], int]:
    """Return ``(hits, prompt_count)`` in a single pass over the session transcript."""
    hits: list[tuple[Turn, str]] = []
    prompts = 0
    for turn in provider_for(session).turns(session.id):
        if count_prompts and turn.is_prompt:
            prompts += 1
        if len(hits) >= max_snippets:
            if not count_prompts:
                break
            continue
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
        if len(hits) >= max_snippets and not count_prompts:
            break
    return hits, prompts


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
    hits, _ = _search_and_count(
        session,
        pattern,
        max_snippets=max_snippets,
        context=context,
        roles=roles,
        include_subagents=include_subagents,
        kinds=kinds,
        count_prompts=False,
    )
    return hits


def _candidates(
    query: str,
    *,
    regex: bool,
    ignore_case: bool,
    include_tools: bool,
    providers: list[str] | None,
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
        for provider in enabled_providers(providers)
    }


def _pick_matches(
    matches: list[tuple[Session, list[tuple[Turn, str]]]],
    *,
    show_provider: bool,
) -> None:
    if shutil.which("fzf") is None:
        click.echo("fzf is required for --pick.", err=True)
        sys.exit(1)

    badge_width = max((len(s.provider) for s, _ in matches), default=8) if show_provider else 0
    lines: list[str] = []
    for session, hits in matches:
        snippet_blob = "\x1f".join(
            f"[{_tag(turn)}] {snippet}".replace("\t", " ") for turn, snippet in hits
        )
        lines.append(
            format_fzf_line(
                session,
                show_provider=show_provider,
                badge_width=badge_width,
                extra=snippet_blob,
            )
        )

    preview_cmd = (
        "cockpit _preview {1}; "
        "printf '\\n\\033[2m─── matches ───\\033[0m\\n'; "
        "printf '%s\\n' {4} | tr '\\037' '\\n'"
    )
    result = subprocess.run(
        [
            "fzf",
            "--with-nth=3",
            "--delimiter=\t",
            "--ansi",
            "--reverse",
            "--height=~60%",
            "--no-sort",
            "--header=enter=resume  ctrl-y=copy ID",
            f"--preview={preview_cmd}",
            "--preview-window=down:10:wrap",
            "--bind=ctrl-y:execute-silent(echo -n {1} | pbcopy)+abort",
        ],
        input="\n".join(lines),
        capture_output=True,
        text=True,
    )
    if result.returncode != 0 or not result.stdout.strip():
        sys.exit(0)
    sid = result.stdout.strip().split("\t")[0]
    resume_session(sid)


@click.command()
@click.argument("query", default="")
@click.option("-n", "--limit", default=0, help="Max sessions to search (0 = all).")
@click.option("-p", "--provider", "providers", multiple=True, help="Limit to these providers.")
@click.option("-s", "--scope", "scopes", multiple=True, help="Limit to these configured scopes.")
@click.option("--repo", default=None, help="Filter by repository name.")
@click.option("--cwd", default=None, help="Filter by working directory (substring).")
@click.option("-i", "--ignore-case", is_flag=True, help="Case-insensitive search.")
@click.option("-e", "--regex", is_flag=True, help="Treat QUERY as a regular expression.")
@click.option(
    "-f",
    "--fts",
    is_flag=True,
    help="Ranked FTS5 multi-word/prefix search (case- and diacritic-insensitive, includes titles).",
)
@click.option(
    "--sort",
    "sort_by",
    type=click.Choice(["date", "rank"]),
    default=None,
    help="Order results by recency or relevance (defaults to rank with --fts, date otherwise).",
)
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
@click.option("--pick", is_flag=True, help="Open matches in fzf and resume the chosen session.")
@click.option("--live", is_flag=True, help="Open interactive live FTS5 content search in fzf.")
@click.option("--all", "include_excluded", is_flag=True, help="Include sessions matching exclude_cwd.")
@click.option(
    "--no-index",
    is_flag=True,
    help="Bypass the SQLite FTS5 index and scan session files directly.",
)
@click.option(
    "--no-prefilter",
    is_flag=True,
    help="Skip index and ripgrep prefilter; parse every session directly.",
)
def search_cmd(
    query: str,
    limit: int,
    providers: tuple[str, ...],
    scopes: tuple[str, ...],
    repo: str | None,
    cwd: str | None,
    ignore_case: bool,
    regex: bool,
    fts: bool,
    sort_by: str | None,
    role: str,
    include_subagents: bool,
    include_meta: bool,
    include_tools: bool,
    include_thinking: bool,
    context: int,
    pick: bool,
    live: bool,
    include_excluded: bool,
    no_index: bool,
    no_prefilter: bool,
):
    """Search across all session conversations."""
    if live:
        run_picker(
            query=query,
            limit=limit or 50,
            providers=providers,
            scopes=scopes,
            content_search=True,
            include_excluded=include_excluded,
        )
        return

    if not query:
        raise click.UsageError("Missing argument 'QUERY' (or pass --live for interactive search).")

    if fts and regex:
        raise click.UsageError("--fts and --regex cannot be combined.")
    if fts and (no_index or no_prefilter):
        raise click.UsageError("--fts requires the SQLite FTS5 index (cannot use --no-index).")

    selected = resolve_selection(providers, scopes)
    active = enabled_providers(selected)
    config = get_config()
    filter_excluded = not include_excluded and bool(config.exclude_cwd)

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
    show_provider = (selected is None or len(selected) != 1) and multiple_providers_active()

    can_index = (
        not no_index
        and not no_prefilter
        and bool(active)
        and all(p.session_fingerprints() is not None for p in active)
    )

    if fts:
        if not can_index:
            raise click.ClickException("FTS5 index is not available for the selected providers.")
        matches = get_index().search_fts(
            query,
            active,
            limit=0 if filter_excluded else limit,
            repo=repo,
            cwd=cwd,
            roles=roles,
            kinds=kinds,
            include_subagents=include_subagents,
            context=context,
            sort=sort_by or "rank",
        )
    else:
        flags = re.IGNORECASE if ignore_case else 0
        try:
            pattern = re.compile(query if regex else re.escape(query), flags)
        except re.error as e:
            raise click.BadParameter(f"Invalid search pattern: {e}") from e

        if can_index:
            matches = get_index().search_pattern(
                query,
                pattern,
                active,
                regex=regex,
                ignore_case=ignore_case,
                limit=0 if filter_excluded else limit,
                repo=repo,
                cwd=cwd,
                roles=roles,
                kinds=kinds,
                include_subagents=include_subagents,
                context=context,
                sort=sort_by or "date",
            )
        else:
            candidates = None
            if not no_prefilter:
                candidates = _candidates(
                    query,
                    regex=regex,
                    ignore_case=ignore_case,
                    include_tools=include_tools,
                    providers=selected,
                )

            sessions = collect_sessions(
                limit=limit,
                include_empty=True,
                compute_turns=False,
                providers=selected,
                candidates=candidates,
                use_index=False,
                include_excluded=include_excluded,
            )
            if repo:
                sessions = [s for s in sessions if repo.lower() in (s.repository or "").lower()]
            if cwd:
                sessions = [s for s in sessions if cwd in s.cwd]

            matches = []
            for s in sessions:
                hits, prompts = _search_and_count(
                    s,
                    pattern,
                    context=context,
                    roles=roles,
                    include_subagents=include_subagents,
                    kinds=kinds,
                    count_prompts=True,
                )
                if not hits or prompts == 0:
                    continue
                s.turn_count = prompts
                if not s.summary:
                    full = provider_for(s).get(s.id)
                    if full and full.summary:
                        s.summary = full.summary
                matches.append((s, hits))

    if filter_excluded:
        matches = [(s, hits) for s, hits in matches if not config.is_excluded_cwd(s.cwd)]
        if limit > 0:
            matches = matches[:limit]

    if not matches:
        click.echo(f'No matches for "{query}".')
        return

    if pick:
        _pick_matches(matches, show_provider=show_provider)
        return

    for s, hits in matches:
        badge = f"{s.provider}  " if show_provider else ""
        click.echo(
            f"\n● {badge}{format_date(s)}  {format_turns(s)}  "
            f"{s.display_name}  │  {s.display_cwd}"
        )
        click.echo(f"  id: {s.qualified_id}")
        for turn, snippet in hits:
            click.echo(f"  [{_tag(turn)}] {snippet}")

    click.echo(f"\n{len(matches)} session(s) matched.")
