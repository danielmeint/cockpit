"""Claude Code backend.

Layout: ``~/.claude/projects/<slugified-cwd>/<uuid>.jsonl`` — one file per session,
filename equal to the session id, with **no metadata sidecar**. Title, cwd, git branch
and timestamps are inline records in the transcript itself. Liveness lives separately
in ``~/.claude/sessions/<pid>.json``.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from pathlib import Path

from cockpit.models import (
    KIND_MESSAGE,
    KIND_META,
    KIND_THINKING,
    KIND_TOOL,
    Session,
    Turn,
)
from cockpit.providers import register
from cockpit.providers.base import Capability, Provider

#: ``promptSource`` values that mark a message a human actually submitted.
_PROMPT_SOURCES = frozenset({"typed", "queued", "suggestion_accepted"})

#: Text shapes that are harness machinery rather than conversation: XML-ish wrappers
#: (``<command-name>``, ``<local-command-stdout>``, ``<bash-input>``, ...), bare slash
#: commands, and the preamble of a compaction summary.
_MACHINERY_PREFIXES = ("<", "/")
_CONTINUATION_PREFIX = "This session is being continued"


def _read_records(path: Path) -> Iterator[dict]:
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


def _content(record: dict):
    return (record.get("message") or {}).get("content")


def is_prompt_record(record: dict) -> bool:
    """True when a ``user`` record is a message a human actually submitted.

    Claude Code files tool output, injected notices and slash-command scaffolding under
    the same ``type: "user"`` label as real prompts — in one local history, 2149 tool
    results against ~100 real prompts. ``promptSource`` is the reliable discriminator.

    The trailing heuristic is a safety net for transcripts written before
    ``promptSource`` existed; on every version observed (2.1.226–2.1.261) it accepts
    nothing the allowlist has not already accepted.
    """
    if record.get("type") != "user":
        return False
    source = record.get("promptSource")
    if source in _PROMPT_SOURCES:
        return True
    if source or record.get("isMeta"):
        return False  # e.g. promptSource "system", or a local-command caveat

    content = _content(record)
    if not isinstance(content, str):
        return False
    text = content.strip()
    return bool(
        text
        and not text.startswith(_MACHINERY_PREFIXES)
        and not text.startswith(_CONTINUATION_PREFIX)
    )


def _text_blocks(blocks: list, wanted: str) -> str:
    parts = [b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == wanted]
    return "\n".join(p for p in parts if p)


def _tool_result_text(blocks: list) -> str:
    """Flatten tool_result blocks, whose payload is a string or nested text blocks."""
    parts: list[str] = []
    for block in blocks:
        if not isinstance(block, dict) or block.get("type") != "tool_result":
            continue
        payload = block.get("content")
        if isinstance(payload, str):
            parts.append(payload)
        elif isinstance(payload, list):
            parts.append(_text_blocks(payload, "text"))
    return "\n".join(p for p in parts if p)


def _dir_size(path: Path) -> int:
    total = 0
    try:
        for entry in path.rglob("*"):
            if entry.is_file():
                total += entry.stat().st_size
    except OSError:
        pass
    return total


def decode_project_slug(slug: str) -> str:
    """Best-effort reverse of Claude Code's directory naming.

    Lossy — a directory whose own name contains a dash (``kfz-muenchen-booking``)
    cannot be told apart from a path separator. Only used when no record in the
    transcript carries a real ``cwd``.
    """
    return "/" + slug.lstrip("-").replace("-", "/")


@register
class ClaudeProvider(Provider):
    name = "claude"
    label = "claude"
    binary = "claude"
    default_state_dir = "~/.claude"
    # No FORK: Claude Code has no branch concept, and copying a transcript means
    # rewriting a vendor's private format. See docs/multi-agent-design.md.
    capabilities = frozenset({Capability.RESUME, Capability.DELETE})

    @property
    def projects_dir(self) -> Path:
        return self.state_dir / "projects"

    @property
    def available(self) -> bool:
        return self.projects_dir.is_dir()

    # -- paths -----------------------------------------------------------

    def transcript_path(self, session_id: str) -> Path | None:
        for path in self.projects_dir.glob(f"*/{session_id}.jsonl"):
            return path
        return None

    def file_history_dir(self, session_id: str) -> Path:
        """Edit snapshots Claude Code keeps outside the transcript, keyed by session id."""
        return self.state_dir / "file-history" / session_id

    def _session_bytes(self, session_id: str, transcript: Path) -> int:
        try:
            size = transcript.stat().st_size
        except OSError:
            size = 0
        return size + _dir_size(self.file_history_dir(session_id))

    # -- liveness --------------------------------------------------------

    def active_sessions(self) -> dict[str, tuple[int, str]]:
        """Map session id -> (pid, status) for sessions whose process is alive."""
        active: dict[str, tuple[int, str]] = {}
        for path in (self.state_dir / "sessions").glob("*.json"):
            try:
                data = json.loads(path.read_text())
            except (OSError, json.JSONDecodeError):
                continue
            sid, pid = data.get("sessionId"), data.get("pid")
            if not sid or not isinstance(pid, int):
                continue
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                continue  # stale file from a session that has exited
            except PermissionError:
                pass
            active[sid] = (pid, data.get("status", ""))
        return active

    # -- metadata --------------------------------------------------------

    def _scan(self, path: Path) -> dict:
        """One pass over a transcript for everything a listing needs.

        There is no sidecar to read, so metadata and the prompt count are gathered
        together rather than walking the file twice.
        """
        meta: dict = {"title": "", "cwd": "", "branch": "", "first": "", "last": "", "prompts": 0}
        for record in _read_records(path):
            rtype = record.get("type")
            if rtype == "ai-title":
                meta["title"] = record.get("aiTitle") or meta["title"]
            elif rtype == "summary" and not meta["title"]:
                meta["title"] = record.get("summary") or ""

            if not meta["cwd"] and record.get("cwd"):
                meta["cwd"] = record["cwd"]
            if record.get("gitBranch"):
                meta["branch"] = record["gitBranch"]

            ts = record.get("timestamp")
            if ts:
                meta["first"] = meta["first"] or ts
                meta["last"] = ts

            if not record.get("isSidechain") and is_prompt_record(record):
                meta["prompts"] += 1
        return meta

    def _scan_fast(self, path: Path) -> dict:
        """Read only head + tail slices for cheap metadata when turns aren't needed."""
        meta: dict = {"title": "", "cwd": "", "branch": "", "first": "", "last": "", "prompts": 0}
        head_bytes = 32 * 1024
        tail_bytes = 128 * 1024
        try:
            size = path.stat().st_size
            if size <= head_bytes + tail_bytes:
                return self._scan(path)
            with open(path, "rb") as f:
                head_chunk = f.read(head_bytes).decode("utf-8", errors="replace")
                f.seek(size - tail_bytes)
                tail_chunk = f.read(tail_bytes).decode("utf-8", errors="replace")
        except OSError:
            return meta

        lines = head_chunk.splitlines()
        # Drop the partial first line of the tail slice.
        tail_lines = tail_chunk.splitlines()[1:]
        for line in (*lines, *tail_lines):
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            rtype = record.get("type")
            if rtype == "ai-title":
                meta["title"] = record.get("aiTitle") or meta["title"]
            elif rtype == "summary" and not meta["title"]:
                meta["title"] = record.get("summary") or ""
            if not meta["cwd"] and record.get("cwd"):
                meta["cwd"] = record["cwd"]
            if record.get("gitBranch"):
                meta["branch"] = record["gitBranch"]
            ts = record.get("timestamp")
            if ts:
                meta["first"] = meta["first"] or ts
                meta["last"] = ts
        return meta

    def _build(
        self,
        path: Path,
        active: dict[str, tuple[int, str]],
        *,
        compute_disk: bool,
        compute_turns: bool = True,
    ) -> Session:
        sid = path.stem
        meta = self._scan(path) if compute_turns else self._scan_fast(path)
        pid, status = active.get(sid, (None, ""))

        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = 0.0

        updated = meta["last"]
        if not updated and mtime:
            from datetime import UTC, datetime

            updated = datetime.fromtimestamp(mtime, UTC).isoformat().replace("+00:00", "Z")

        return Session(
            id=sid,
            provider=self.name,
            cwd=meta["cwd"] or decode_project_slug(path.parent.name),
            summary=meta["title"],
            updated_at=updated,
            created_at=meta["first"],
            branch=meta["branch"],
            active=sid in active,
            pid=pid,
            status=status,
            turn_count=meta["prompts"],
            disk_bytes=self._session_bytes(sid, path) if compute_disk else 0,
        )

    def discover(
        self,
        *,
        include_empty: bool = False,
        compute_disk: bool = False,
        only_ids: set[str] | None = None,
        compute_turns: bool = True,
    ) -> Iterator[Session]:
        if not self.projects_dir.is_dir():
            return
        active = self.active_sessions()
        for path in self.projects_dir.glob("*/*.jsonl"):
            if only_ids is not None and path.stem not in only_ids:
                continue
            session = self._build(
                path, active, compute_disk=compute_disk, compute_turns=compute_turns
            )
            if compute_turns and not include_empty and session.is_empty:
                continue
            yield session

    def transcript_files(self) -> Iterator[tuple[str, Path]]:
        if not self.projects_dir.is_dir():
            return
        for path in self.projects_dir.glob("*/*.jsonl"):
            yield path.stem, path

    def session_fingerprints(self) -> dict[str, str] | None:
        if not self.projects_dir.is_dir():
            return {}
        stamps: dict[str, str] = {}
        for path in self.projects_dir.glob("*/*.jsonl"):
            try:
                st = path.stat()
            except OSError:
                continue
            stamps[path.stem] = f"{st.st_mtime_ns}:{st.st_size}"
        return stamps

    def live_status(self) -> dict[str, tuple[int | None, str]]:
        return {sid: (pid, status) for sid, (pid, status) in self.active_sessions().items()}

    def get(self, session_id: str) -> Session | None:
        path = self.transcript_path(session_id)
        if path is None:
            return None
        return self._build(path, self.active_sessions(), compute_disk=True)

    # -- content ---------------------------------------------------------

    def turns(self, session_id: str) -> Iterator[Turn]:
        path = self.transcript_path(session_id)
        if path is None:
            return
        for record in _read_records(path):
            rtype = record.get("type")
            if rtype == "user":
                yield from self._user_turns(record)
            elif rtype == "assistant":
                yield from self._assistant_turns(record)

    @staticmethod
    def _user_turns(record: dict) -> Iterator[Turn]:
        ts = record.get("timestamp", "")
        sidechain = bool(record.get("isSidechain"))
        content = _content(record)
        prompt = is_prompt_record(record)

        if isinstance(content, str):
            if content.strip():
                yield Turn(
                    role="user",
                    text=content,
                    timestamp=ts,
                    kind=KIND_MESSAGE if prompt else KIND_META,
                    sidechain=sidechain,
                )
            return

        if not isinstance(content, list):
            return

        text = _text_blocks(content, "text")
        if text:
            yield Turn(
                role="user",
                text=text,
                timestamp=ts,
                kind=KIND_MESSAGE if prompt else KIND_META,
                sidechain=sidechain,
            )
        results = _tool_result_text(content)
        if results:
            yield Turn(role="user", text=results, timestamp=ts, kind=KIND_TOOL, sidechain=sidechain)

    @staticmethod
    def _assistant_turns(record: dict) -> Iterator[Turn]:
        ts = record.get("timestamp", "")
        sidechain = bool(record.get("isSidechain"))
        content = _content(record)

        if isinstance(content, str):
            if content.strip():
                yield Turn("assistant", content, ts, KIND_MESSAGE, sidechain)
            return
        if not isinstance(content, list):
            return

        # Blocks are ordered; buffer consecutive text so one reply is one Turn, but
        # flush before any thinking/tool block so the transcript order is preserved.
        buffer: list[str] = []

        def flush() -> Iterator[Turn]:
            joined = "\n".join(b for b in buffer if b)
            buffer.clear()
            if joined.strip():
                yield Turn("assistant", joined, ts, KIND_MESSAGE, sidechain)

        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text":
                buffer.append(block.get("text", ""))
                continue
            yield from flush()
            if btype == "thinking":
                thought = block.get("thinking", "")
                if thought.strip():
                    yield Turn("assistant", thought, ts, KIND_THINKING, sidechain)
            elif btype == "tool_use":
                name = block.get("name", "tool")
                payload = json.dumps(block.get("input", {}), separators=(",", ":"))
                yield Turn("assistant", f"{name} {payload}", ts, KIND_TOOL, sidechain)
        yield from flush()

    # -- actions ---------------------------------------------------------

    def resume_argv(self, session: Session) -> list[str]:
        return [self.binary, *self.settings.resume_args, "--resume", session.id]

    def delete(self, session_id: str) -> int:
        """Remove the transcript and the session's edit snapshots.

        Entries in ``~/.claude/history.jsonl`` are left alone: they are shared global
        state, and Claude Code already carries dangling references there for sessions
        it has cleaned up itself.
        """
        path = self.transcript_path(session_id)
        if path is None:
            return 0

        freed = self._session_bytes(session_id, path)
        try:
            path.unlink()
        except OSError:
            return 0

        history = self.file_history_dir(session_id)
        if history.is_dir():
            import shutil

            shutil.rmtree(history, ignore_errors=True)
        return freed
