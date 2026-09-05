"""Core data model shared by every provider."""

from __future__ import annotations

import os
from dataclasses import dataclass

# Turn.kind vocabulary.
#   message  — real conversational content (a human prompt / an agent reply)
#   meta     — injected into the transcript by the harness (skills, system notices)
#   tool     — tool invocations and their output
#   thinking — extended reasoning blocks
KIND_MESSAGE = "message"
KIND_META = "meta"
KIND_TOOL = "tool"
KIND_THINKING = "thinking"


@dataclass
class Turn:
    """One unit of transcript content, normalised across providers.

    Providers are responsible for classifying their own records into this shape.
    Doing it here — once per provider — is what keeps tool output and harness-injected
    text from being counted and searched as if a human had typed it.
    """

    role: str  # "user" | "assistant"
    text: str
    timestamp: str = ""
    kind: str = KIND_MESSAGE
    sidechain: bool = False  # produced by a subagent, not the main thread

    @property
    def is_message(self) -> bool:
        return self.kind == KIND_MESSAGE

    @property
    def is_prompt(self) -> bool:
        """A message a human actually typed."""
        return self.is_message and self.role == "user" and not self.sidechain


@dataclass
class Session:
    id: str
    provider: str = ""
    cwd: str = ""
    summary: str = ""
    name: str = ""
    updated_at: str = ""
    created_at: str = ""
    branch_of: str = ""
    branch_note: str = ""
    repository: str = ""
    branch: str = ""
    active: bool = False
    pid: int | None = None
    status: str = ""
    turn_count: int = 0
    disk_bytes: int = 0

    @property
    def display_cwd(self) -> str:
        home = os.path.expanduser("~")
        return self.cwd.replace(home, "~") if self.cwd else "~"

    @property
    def display_name(self) -> str:
        return self.summary or self.name or "(no summary)"

    @property
    def qualified_id(self) -> str:
        """Unambiguous address, e.g. ``copilot:0df58cac-...``."""
        return f"{self.provider}:{self.id}" if self.provider else self.id

    @property
    def is_empty(self) -> bool:
        return self.turn_count == 0

    @property
    def is_branch(self) -> bool:
        return bool(self.branch_of)
