"""The contract every agent backend implements.

Adding a new agent (codex, pi, gemini, aider, ...) means writing one module here that
subclasses :class:`Provider` and registers itself. Nothing outside ``cockpit/providers/``
should need to change.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterator
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import ClassVar

from cockpit.models import Session, Turn


class Capability(StrEnum):
    """Verbs a provider may or may not be able to perform."""

    RESUME = "resume"
    DELETE = "delete"
    FORK = "fork"


class ProviderError(Exception):
    """Raised when a provider cannot complete an operation."""


class NotSupportedError(ProviderError):
    """Raised when a verb is not available for this backend."""


@dataclass
class ProviderSettings:
    """Per-provider user configuration."""

    enabled: bool = True
    type: str | None = None
    label: str | None = None
    binary: str | None = None
    state_dir: Path | None = None
    resume_args: list[str] = field(default_factory=list)
    profile: str | None = None


@dataclass
class ForkResult:
    new_id: str
    source_id: str
    kept_turns: int | None = None
    total_turns: int | None = None

    @property
    def truncated(self) -> bool:
        return (
            self.kept_turns is not None
            and self.total_turns is not None
            and self.kept_turns < self.total_turns
        )


class Provider(ABC):
    """A local coding-agent session store."""

    #: stable identifier, used in config and in ``provider:id`` addresses
    name: ClassVar[str]
    #: short badge shown in listings when more than one provider is active
    label: ClassVar[str]
    #: executable used to resume a session
    binary: ClassVar[str]
    #: where this agent keeps its sessions, before user override
    default_state_dir: ClassVar[str]
    capabilities: ClassVar[frozenset[Capability]] = frozenset()

    def __init__(
        self,
        settings: ProviderSettings | None = None,
        *,
        name: str | None = None,
    ) -> None:
        self.settings = settings or ProviderSettings()
        cls = type(self)
        self.name = name or cls.name
        self.label = self.settings.label or (name or cls.label)
        self.binary = self.settings.binary or cls.binary
        raw = self.settings.state_dir or Path(cls.default_state_dir)
        self.state_dir = Path(raw).expanduser()

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<{type(self).__name__} name={self.name!r} state_dir={self.state_dir}>"

    # -- capability ------------------------------------------------------

    def supports(self, capability: Capability) -> bool:
        return capability in self.capabilities

    def require(self, capability: Capability) -> None:
        if not self.supports(capability):
            raise NotSupportedError(f"{self.name} sessions do not support '{capability.value}'.")

    @property
    def available(self) -> bool:
        """True when this agent actually has a session store on this machine."""
        return self.state_dir.is_dir()

    # -- discovery -------------------------------------------------------

    @abstractmethod
    def discover(
        self,
        *,
        include_empty: bool = False,
        compute_disk: bool = False,
        only_ids: set[str] | None = None,
        compute_turns: bool = True,
    ) -> Iterator[Session]:
        """Yield sessions in this store.

        ``only_ids`` restricts the walk to those ids and must be checked *before* any
        expensive per-session work, so a caller that already knows which sessions can
        possibly match does not pay to read the rest.

        ``compute_turns=False`` lets callers (such as ``search``) skip counting human
        turns during discovery when they are about to stream the transcript anyway.
        """

    @abstractmethod
    def get(self, session_id: str) -> Session | None:
        """Return one session, or None when this store doesn't have it."""

    # -- content ---------------------------------------------------------

    @abstractmethod
    def turns(self, session_id: str) -> Iterator[Turn]:
        """Yield the transcript as normalised :class:`Turn` objects.

        Implementations must classify records honestly: tool output is
        ``KIND_TOOL``, harness-injected text is ``KIND_META``, and only text a
        human or the agent actually said is ``KIND_MESSAGE``.
        """

    def transcript_files(self) -> Iterator[tuple[str, Path]]:
        """Yield ``(session_id, transcript path)`` for every session in this store.

        Used by the search prefilter to narrow candidates before parsing. A provider
        whose content is not in plain files can leave this empty; search then scans
        every session, which is always correct, just slower.
        """
        return iter(())

    def session_fingerprints(self) -> dict[str, str] | None:
        """Map ``session_id -> change stamp`` cheaply without parsing transcripts.

        Used by the SQLite FTS5 index to skip unchanged sessions on incremental sync.
        Returning None opts the provider out of indexing (falls back to direct scan).
        """
        return None

    def live_status(self) -> dict[str, tuple[int | None, str]]:
        """Map ``session_id -> (pid, status)`` for currently active sessions."""
        return {}

    def candidate_ids(self, probe: str, *, ignore_case: bool = False) -> set[str] | None:
        """Session ids whose raw transcript contains ``probe``; None if unavailable."""
        from cockpit.prefilter import rg_candidates

        return rg_candidates(self.transcript_files(), probe, ignore_case=ignore_case)

    def count_prompts(self, session_id: str) -> int:
        """Number of turns a human actually typed.

        Deliberately derived from :meth:`turns` rather than reimplemented, so a
        provider cannot have two disagreeing definitions of what a turn is.
        """
        return sum(1 for turn in self.turns(session_id) if turn.is_prompt)

    # -- actions ---------------------------------------------------------

    @abstractmethod
    def resume_argv(self, session: Session) -> list[str]:
        """argv to exec in order to resume ``session``."""

    def resume_command(self, session: Session) -> str:
        """Copy-pasteable shell command that resumes ``session``."""
        import shlex

        argv = shlex.join(self.resume_argv(session))
        cwd = session.cwd or "."
        return f"cd {shlex.quote(cwd)} && {argv}"

    @abstractmethod
    def delete(self, session_id: str) -> int:
        """Remove a session. Returns bytes freed."""

    def fork(self, session_id: str, keep_turns: int | None = None) -> ForkResult:
        raise NotSupportedError(f"{self.name} sessions cannot be forked.")
