"""GitHub Copilot CLI backend.

Layout: ``~/.copilot/session-state/<uuid>/`` holding a ``workspace.yaml`` metadata
sidecar, an ``events.jsonl`` transcript, and ``inuse.<pid>.lock`` liveness files.
"""

from __future__ import annotations

import glob
import json
import os
import shutil
import uuid
from collections.abc import Iterator
from pathlib import Path

from cockpit.models import KIND_MESSAGE, KIND_META, Session, Turn
from cockpit.providers import register
from cockpit.providers.base import Capability, ForkResult, Provider, ProviderError

#: ``user.message`` sources that mean "the harness injected this", not "a human typed it".
_META_SOURCE_PREFIXES = ("skill-", "instruction-")
_META_SOURCES = frozenset({"system"})

_EMPTY_REWIND_INDEX = '{"version":1,"snapshots":[],"filePathMap":{}}'
_CHECKPOINT_HEADER = (
    "# Checkpoint History\n\n"
    "Checkpoints are listed in chronological order. "
    "Checkpoint 1 is the oldest, higher numbers are more recent.\n\n"
    "| # | Title | File |\n"
    "|---|-------|------|\n"
)


def _read_events(path: Path) -> Iterator[dict]:
    """Yield parsed JSON records, skipping blank and malformed lines."""
    try:
        with open(path, errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    yield json.loads(line)
                except json.JSONDecodeError:
                    continue
    except OSError:
        return


def _classify(evt: dict) -> tuple[str, str, bool] | None:
    """Classify one record as (role, kind, sidechain), or None if it is not content.

    This is the *only* place Copilot records are interpreted. Both the transcript
    reader and the fork truncator go through it, so they cannot drift apart.
    """
    etype = evt.get("type", "")
    if etype not in ("user.message", "assistant.message"):
        return None
    # A subagent's traffic carries an agentId on the envelope.
    sidechain = "agentId" in evt
    kind = KIND_MESSAGE
    if etype == "user.message":
        source = (evt.get("data") or {}).get("source") or ""
        if source.startswith("agent-"):
            sidechain = True
        elif source in _META_SOURCES or source.startswith(_META_SOURCE_PREFIXES):
            kind = KIND_META
        return "user", kind, sidechain
    return "assistant", kind, sidechain


def _is_prompt(evt: dict) -> bool:
    """True when a record is a message a human actually typed."""
    classified = _classify(evt)
    if classified is None:
        return False
    role, kind, sidechain = classified
    return role == "user" and kind == KIND_MESSAGE and not sidechain


def _dir_size(path: Path) -> int:
    total = 0
    try:
        for entry in path.rglob("*"):
            if entry.is_file():
                total += entry.stat().st_size
    except OSError:
        pass
    return total


@register
class CopilotProvider(Provider):
    name = "copilot"
    label = "copilot"
    binary = "copilot"
    default_state_dir = "~/.copilot/session-state"
    capabilities = frozenset({Capability.RESUME, Capability.DELETE, Capability.FORK})

    # -- paths -----------------------------------------------------------

    def session_dir(self, session_id: str) -> Path:
        return self.state_dir / session_id

    def _events_path(self, session_id: str) -> Path:
        return self.session_dir(session_id) / "events.jsonl"

    # -- metadata --------------------------------------------------------

    @staticmethod
    def _parse_workspace(path: Path) -> dict[str, str]:
        fields: dict[str, str] = {}
        try:
            with open(path) as f:
                for line in f:
                    line = line.rstrip()
                    if ": " in line:
                        key, val = line.split(": ", 1)
                        fields[key] = val
        except OSError:
            pass
        return fields

    def active_sessions(self) -> dict[str, int]:
        """Map session id -> pid for sessions whose owning process is alive."""
        active: dict[str, int] = {}
        for lock in glob.glob(str(self.state_dir / "*/inuse.*.lock")):
            parts = os.path.basename(lock).split(".")
            if len(parts) < 3:
                continue
            try:
                pid = int(parts[1])
            except ValueError:
                continue
            sid = os.path.basename(os.path.dirname(lock))
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                continue
            except PermissionError:
                pass  # owned by another user, but alive
            active[sid] = pid
        return active

    def _build(
        self,
        ws_path: Path,
        active: dict[str, int],
        *,
        compute_disk: bool,
        compute_turns: bool = True,
    ) -> Session:
        session_dir = ws_path.parent
        fields = self._parse_workspace(ws_path)
        sid = fields.get("id", session_dir.name)
        return Session(
            id=sid,
            provider=self.name,
            cwd=fields.get("cwd", ""),
            summary=fields.get("summary", ""),
            name=fields.get("name", ""),
            updated_at=fields.get("updated_at", fields.get("created_at", "")),
            created_at=fields.get("created_at", ""),
            branch_of=fields.get("branch_of", ""),
            branch_note=fields.get("branch_note", ""),
            repository=fields.get("repository", ""),
            branch=fields.get("branch", ""),
            active=sid in active,
            pid=active.get(sid),
            turn_count=self.count_prompts(sid) if compute_turns else 0,
            disk_bytes=_dir_size(session_dir) if compute_disk else 0,
        )

    def discover(
        self,
        *,
        include_empty: bool = False,
        compute_disk: bool = False,
        only_ids: set[str] | None = None,
        compute_turns: bool = True,
    ) -> Iterator[Session]:
        if not self.state_dir.is_dir():
            return
        active = self.active_sessions()
        for ws_path in self.state_dir.glob("*/workspace.yaml"):
            if only_ids is not None and ws_path.parent.name not in only_ids:
                continue
            session = self._build(
                ws_path, active, compute_disk=compute_disk, compute_turns=compute_turns
            )
            if compute_turns and not include_empty and session.is_empty:
                continue
            yield session

    def transcript_files(self) -> Iterator[tuple[str, Path]]:
        if not self.state_dir.is_dir():
            return
        for path in self.state_dir.glob("*/events.jsonl"):
            yield path.parent.name, path

    def session_fingerprints(self) -> dict[str, str] | None:
        if not self.state_dir.is_dir():
            return {}
        stamps: dict[str, str] = {}
        for ws_path in self.state_dir.glob("*/workspace.yaml"):
            sid = ws_path.parent.name
            try:
                ws_st = ws_path.stat()
                ws_part = f"{ws_st.st_mtime_ns}:{ws_st.st_size}"
            except OSError:
                continue
            ev_path = ws_path.parent / "events.jsonl"
            try:
                ev_st = ev_path.stat()
                ev_part = f"{ev_st.st_mtime_ns}:{ev_st.st_size}"
            except OSError:
                ev_part = "0:0"
            stamps[sid] = f"{ws_part}:{ev_part}"
        return stamps

    def live_status(self) -> dict[str, tuple[int | None, str]]:
        return {sid: (pid, "") for sid, pid in self.active_sessions().items()}

    def get(self, session_id: str) -> Session | None:
        ws_path = self.session_dir(session_id) / "workspace.yaml"
        if not ws_path.exists():
            return None
        return self._build(ws_path, self.active_sessions(), compute_disk=True)

    # -- content ---------------------------------------------------------

    def turns(self, session_id: str) -> Iterator[Turn]:
        for evt in _read_events(self._events_path(session_id)):
            classified = _classify(evt)
            if classified is None:
                continue
            content = (evt.get("data") or {}).get("content") or ""
            if not content.strip():
                continue
            role, kind, sidechain = classified
            yield Turn(
                role=role,
                text=content,
                timestamp=evt.get("timestamp", ""),
                kind=kind,
                sidechain=sidechain,
            )

    # -- actions ---------------------------------------------------------

    def resume_argv(self, session: Session) -> list[str]:
        return [self.binary, *self.settings.resume_args, f"--resume={session.id}"]

    def delete(self, session_id: str) -> int:
        session_dir = self.session_dir(session_id)
        if not session_dir.is_dir():
            return 0
        size = _dir_size(session_dir)
        shutil.rmtree(session_dir)
        return size

    def fork(self, session_id: str, keep_turns: int | None = None) -> ForkResult:
        source = self.get(session_id)
        if source is None:
            raise ProviderError(f"Session not found: {session_id}")

        new_id = str(uuid.uuid4())
        new_dir = self.session_dir(new_id)
        shutil.copytree(self.session_dir(session_id), new_dir)

        self._rewrite_workspace(new_dir / "workspace.yaml", new_id, source)
        kept, total = self._rewrite_events(new_dir / "events.jsonl", new_id, keep_turns)
        self._reset_artifacts(new_dir)
        for lock in new_dir.glob("inuse.*.lock"):
            lock.unlink()

        return ForkResult(new_id=new_id, source_id=session_id, kept_turns=kept, total_turns=total)

    @staticmethod
    def _rewrite_workspace(ws_path: Path, new_id: str, source: Session) -> None:
        lines = [
            f"id: {new_id}" if line.startswith("id: ") else line
            for line in ws_path.read_text().splitlines()
        ]
        lines.append(f"branch_of: {source.id}")
        lines.append(f'branch_note: "Branched from: {source.display_name}"')
        ws_path.write_text("\n".join(lines) + "\n")

    @staticmethod
    def _rewrite_events(
        events_path: Path, new_session_id: str, keep_turns: int | None
    ) -> tuple[int | None, int | None]:
        """Repoint the transcript at the new session, optionally truncating it."""
        if not events_path.exists():
            return None, None

        events = list(_read_events(events_path))
        for evt in events:
            if evt.get("type") == "session.start":
                evt.setdefault("data", {})["sessionId"] = new_session_id

        # Truncate on human prompts so `fork -n N` means the same N the UI shows.
        prompt_indices = [i for i, e in enumerate(events) if _is_prompt(e)]
        total = len(prompt_indices)
        kept = total

        if keep_turns is not None and keep_turns < total:
            # Keep the session preamble, then jump to the Nth-from-last prompt.
            events = events[: prompt_indices[0]] + events[prompt_indices[-keep_turns] :]
            kept = keep_turns

        with open(events_path, "w") as f:
            for evt in events:
                f.write(json.dumps(evt, separators=(",", ":")) + "\n")
        return kept, total

    @staticmethod
    def _reset_artifacts(session_dir: Path) -> None:
        """Clear state that must not be shared between a session and its fork."""
        rewind_dir = session_dir / "rewind-snapshots"
        if rewind_dir.is_dir():
            (rewind_dir / "index.json").write_text(_EMPTY_REWIND_INDEX)
            backups = rewind_dir / "backups"
            if backups.is_dir():
                shutil.rmtree(backups)
                backups.mkdir()

        db = session_dir / "session.db"
        if db.exists():
            db.unlink()

        ckpt_dir = session_dir / "checkpoints"
        if ckpt_dir.is_dir():
            (ckpt_dir / "index.md").write_text(_CHECKPOINT_HEADER)
