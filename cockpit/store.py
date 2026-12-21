"""Session discovery across every enabled provider.

Commands talk to this module, never to a provider directly, so adding a backend does
not require touching the command layer.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence

from cockpit.config import get_config
from cockpit.index import SessionIndex
from cockpit.models import Session, Turn
from cockpit.providers import Provider, ProviderError, build


class SessionNotFoundError(ProviderError):
    pass


class AmbiguousSessionError(ProviderError):
    def __init__(self, session_id: str, providers: list[str]) -> None:
        names = ", ".join(f"{p}:{session_id}" for p in providers)
        super().__init__(f"Session id '{session_id}' exists in multiple providers: {names}")
        self.session_id = session_id
        self.providers = providers


def enabled_providers(names: list[str] | None = None) -> list[Provider]:
    """Providers that are configured, registered, and present on this machine.

    An explicit ``names`` list is treated as a user request: unknown names raise
    rather than silently yielding an empty result.
    """
    config = get_config()
    explicit = names is not None
    providers = []
    for name in names if explicit else config.order():
        settings = config.settings_for(name)
        if not settings.enabled and not explicit:
            continue
        try:
            provider = build(name, settings)
        except ProviderError:
            if explicit:
                raise
            continue
        if provider.available:
            providers.append(provider)
    return providers


def resolve_selection(
    providers: Sequence[str] | None = None,
    scopes: Sequence[str] | None = None,
) -> list[str] | None:
    """Expand ``--provider`` and ``--scope`` flags via the active config."""
    return get_config().expand_selection(
        list(providers) if providers else None,
        list(scopes) if scopes else None,
    )


def split_id(session_id: str) -> tuple[str | None, str]:
    """Split a ``provider:id`` address; a bare id yields ``(None, id)``."""
    name, sep, rest = session_id.partition(":")
    if sep and name in get_config().known_provider_names():
        return name, rest
    return None, session_id


def resolve(session_id: str) -> tuple[Provider, Session]:
    """Find a session by bare id or ``provider:id`` address."""
    name, sid = split_id(session_id)
    candidates = enabled_providers([name] if name else None)

    matches = [(p, s) for p in candidates if (s := p.get(sid)) is not None]
    if not matches:
        raise SessionNotFoundError(f"Session not found: {session_id}")
    if len(matches) > 1:
        raise AmbiguousSessionError(sid, [p.name for p, _ in matches])
    return matches[0]


def get_index() -> SessionIndex:
    return SessionIndex()


def collect_sessions(
    *,
    limit: int = 50,
    include_empty: bool = False,
    compute_disk: bool = False,
    compute_turns: bool = True,
    providers: list[str] | None = None,
    candidates: dict[str, set[str] | None] | None = None,
    use_index: bool = True,
    sync_index: bool = True,
    include_excluded: bool = False,
) -> list[Session]:
    """Sessions from every enabled provider, newest first, active first.

    ``candidates`` optionally maps a provider name to the only ids worth reading; a
    provider missing from the mapping (or mapped to None) is walked in full.
    """
    config = get_config()
    filter_excluded = not include_excluded and bool(config.exclude_cwd)
    active_providers = enabled_providers(providers)
    if (
        use_index
        and not compute_disk
        and candidates is None
        and active_providers
        and all(p.session_fingerprints() is not None for p in active_providers)
    ):
        sessions = get_index().list_sessions(
            active_providers,
            limit=0 if filter_excluded else limit,
            include_empty=include_empty,
            sync_first=sync_index,
        )
        if filter_excluded:
            sessions = [s for s in sessions if not config.is_excluded_cwd(s.cwd)]
            return sessions[:limit] if limit > 0 else sessions
        return sessions

    sessions = []
    for provider in active_providers:
        only = candidates.get(provider.name) if candidates else None
        sessions.extend(
            provider.discover(
                include_empty=include_empty,
                compute_disk=compute_disk,
                only_ids=only,
                compute_turns=compute_turns,
            )
        )

    if filter_excluded:
        sessions = [s for s in sessions if not config.is_excluded_cwd(s.cwd)]

    # Active first, then most recently touched.
    sessions.sort(key=lambda s: (s.active, s.updated_at or s.created_at), reverse=True)
    return sessions[:limit] if limit > 0 else sessions


def get_session(session_id: str) -> Session | None:
    try:
        return resolve(session_id)[1]
    except SessionNotFoundError:
        return None


def provider_for(session: Session) -> Provider:
    for provider in enabled_providers([session.provider] if session.provider else None):
        if provider.name == session.provider:
            return provider
    raise ProviderError(f"No provider available for '{session.provider}'.")


def session_turns(session: Session) -> Iterator[Turn]:
    return provider_for(session).turns(session.id)


def delete_session(session_id: str) -> int:
    provider, session = resolve(session_id)
    freed = provider.delete(session.id)
    get_index().remove_session(provider.name, session.id)
    return freed


def multiple_providers_active() -> bool:
    return len(enabled_providers()) > 1
