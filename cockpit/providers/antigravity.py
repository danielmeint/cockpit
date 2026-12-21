"""Antigravity CLI backend.

Layout: ``~/.gemini/antigravity-cli/`` holding:
- ``conversation_summaries.db`` — SQLite table ``conversation_summaries`` with title,
  workspace URIs, status, parent conversation ID, and modified time.
- ``annotations/<id>.pbtxt`` — optional user-edited title (``title:"..."``).
- ``brain/<id>/.system_generated/logs/transcript_full.jsonl`` (and compact
  ``transcript.jsonl``) — line-delimited JSON steps.
- ``conversations/<id>.db`` — binary conversation state.

Profiles: Daniel's ``agy-personal`` and ``agy-work`` launchers share this single store
and pass ``--add-dir /private/var/tmp/agy-harness-<uid>/{personal,work}``. Configuring
``profile = "personal"`` or ``profile = "work"`` partitions the store cleanly without
splitting the underlying directory.
"""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
import subprocess
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import unquote, urlparse

from cockpit.models import (
    KIND_MESSAGE,
    KIND_META,
    KIND_THINKING,
    KIND_TOOL,
    Session,
    Turn,
)
from cockpit.providers import register
from cockpit.providers.base import Capability, Provider, ProviderError

_STAGE_RE = re.compile(r"/(?:agy-harness-[^/]+|agent-harness/agy)/(personal|work)(?:-|/|$)")
_USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
_ANNOTATION_TITLE_RE = re.compile(r'title\s*:\s*"((?:\\.|[^"\\])*)"')


def _ro_connect(path: Path) -> sqlite3.Connection | None:
    """Open a SQLite database read-only, tolerating active WAL files."""
    if not path.is_file():
        return None
    try:
        con = sqlite3.connect(str(path), timeout=2.0)
        con.execute("PRAGMA query_only = ON")
        return con
    except sqlite3.OperationalError:
        try:
            return sqlite3.connect(f"file:{path}?immutable=1", uri=True)
        except sqlite3.OperationalError:
            return None


def _parse_uri_path(uri: str) -> str:
    if uri.startswith("file://"):
        return unquote(urlparse(uri).path)
    return uri


def classify_workspaces(raw_uris: str) -> tuple[str, str]:
    """Return ``(primary_cwd, profile)`` from Antigravity's ``workspace_uris`` JSON.

    Strips staged harness manifest directories (``/private/var/tmp/agy-harness-*``)
    from ``primary_cwd`` while using them as the authoritative profile signal.
    """
    try:
        uris = json.loads(raw_uris) if raw_uris else []
    except json.JSONDecodeError:
        uris = []
    if not isinstance(uris, list):
        uris = []

    stage_profile: str | None = None
    real_paths: list[str] = []
    for raw in uris:
        if not isinstance(raw, str):
            continue
        path = _parse_uri_path(raw)
        match = _STAGE_RE.search(path)
        if match:
            stage_profile = match.group(1)
            continue
        if path:
            real_paths.append(path)

    cwd = real_paths[0] if real_paths else ""
    if stage_profile is not None:
        return cwd, stage_profile

    for path in real_paths:
        if "/projects/work" in path or "/agy/customers/" in path:
            return cwd, "work"
        if "/projects/personal" in path or "/Library/Mobile Documents/" in path:
            return cwd, "personal"
    return cwd, "other"


def _normalize_timestamp(raw: str) -> str:
    """Normalize Go/SQLite timestamps to ISO-8601 UTC; treat Go zero-time as empty."""
    if not raw or raw.startswith("0001-01-01"):
        return ""
    text = raw.strip()
    if " " in text and "T" not in text:
        text = text.replace(" ", "T", 1)
    if text.endswith("+00:00"):
        text = text[:-6] + "Z"
    return text


def _clean_user_input(content: str) -> str:
    """Strip Antigravity's ``<USER_REQUEST>`` envelope when present."""
    match = _USER_REQUEST_RE.search(content)
    if match:
        return match.group(1).strip()
    return content.strip()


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


def _dir_size(path: Path) -> int:
    total = 0
    try:
        for entry in path.rglob("*"):
            if entry.is_file():
                total += entry.stat().st_size
    except OSError:
        pass
    return total


def _format_tool_calls(tool_calls: list) -> str:
    parts: list[str] = []
    for call in tool_calls:
        if not isinstance(call, dict):
            continue
        name = call.get("name", "tool")
        args = call.get("args", {})
        parts.append(f"{name} {json.dumps(args, separators=(',', ':'))}")
    return "\n".join(parts)


@register
class AntigravityProvider(Provider):
    name = "antigravity"
    label = "agy"
    binary = "agy"
    default_state_dir = "~/.gemini/antigravity-cli"
    capabilities = frozenset({Capability.RESUME, Capability.DELETE})

    @property
    def summaries_db(self) -> Path:
        return self.state_dir / "conversation_summaries.db"

    @property
    def brain_dir(self) -> Path:
        return self.state_dir / "brain"

    @property
    def available(self) -> bool:
        return self.summaries_db.is_file() or self.brain_dir.is_dir()

    # -- paths -----------------------------------------------------------

    def transcript_path(self, session_id: str) -> Path | None:
        logs = self.brain_dir / session_id / ".system_generated" / "logs"
        for filename in ("transcript_full.jsonl", "transcript.jsonl"):
            path = logs / filename
            if path.is_file():
                return path
        return None

    def _annotation_title(self, session_id: str) -> str:
        path = self.state_dir / "annotations" / f"{session_id}.pbtxt"
        try:
            text = path.read_text(errors="replace")
        except OSError:
            return ""
        match = _ANNOTATION_TITLE_RE.search(text)
        if not match:
            return ""
        try:
            return json.loads(f'"{match.group(1)}"')
        except json.JSONDecodeError:
            return match.group(1)

    def _session_bytes(self, session_id: str) -> int:
        total = _dir_size(self.brain_dir / session_id)
        for conv_file in (self.state_dir / "conversations").glob(f"{session_id}.db*"):
            try:
                if conv_file.is_file():
                    total += conv_file.stat().st_size
            except OSError:
                pass
        ann = self.state_dir / "annotations" / f"{session_id}.pbtxt"
        try:
            if ann.is_file():
                total += ann.stat().st_size
        except OSError:
            pass
        return total

    # -- metadata --------------------------------------------------------

    def _matches_profile(self, profile: str) -> bool:
        wanted = self.settings.profile
        return wanted is None or profile == wanted

    def _query_summaries(self, only_ids: set[str] | None = None) -> list[dict]:
        con = _ro_connect(self.summaries_db)
        if con is None:
            return []
        try:
            rows = con.execute(
                """
                SELECT conversation_id, title, workspace_uris, status,
                       parent_conversation_id, last_modified_time
                FROM conversation_summaries
                """
            ).fetchall()
        except sqlite3.Error:
            return []
        finally:
            con.close()

        result: list[dict] = []
        for cid, title, wsu, status, parent, lmt in rows:
            if parent:
                continue  # omit subagent child conversations
            if only_ids is not None and cid not in only_ids:
                continue
            cwd, profile = classify_workspaces(wsu)
            if not self._matches_profile(profile):
                continue
            result.append(
                {
                    "id": cid,
                    "title": title or "",
                    "cwd": cwd,
                    "status": status or "",
                    "updated_at": _normalize_timestamp(str(lmt or "")),
                }
            )
        return result

    def _scan_transcript_meta(self, path: Path | None) -> tuple[int, str, str]:
        """Return ``(prompt_count, first_ts, last_ts)`` from a transcript file."""
        if path is None:
            return 0, "", ""
        prompts = 0
        first_ts = ""
        last_ts = ""
        for record in _read_records(path):
            ts = record.get("created_at") or ""
            if ts:
                first_ts = first_ts or ts
                last_ts = ts
            if record.get("type") == "USER_INPUT" and record.get("source") == "USER_EXPLICIT":
                if _clean_user_input(str(record.get("content") or "")):
                    prompts += 1
        return prompts, first_ts, last_ts

    def _build(
        self,
        row: dict,
        *,
        compute_disk: bool,
        compute_turns: bool = True,
    ) -> Session:
        cid = row["id"]
        tpath = self.transcript_path(cid)
        if compute_turns:
            prompts, first_ts, last_ts = self._scan_transcript_meta(tpath)
        else:
            prompts, first_ts, last_ts = 0, "", ""

        updated = row["updated_at"] or last_ts
        if not updated and tpath is not None:
            try:
                updated = (
                    datetime.fromtimestamp(tpath.stat().st_mtime, UTC)
                    .isoformat()
                    .replace("+00:00", "Z")
                )
            except OSError:
                updated = ""

        title = self._annotation_title(cid) or row["title"]
        running = row["status"] == "CASCADE_RUN_STATUS_RUNNING"

        return Session(
            id=cid,
            provider=self.name,
            cwd=row["cwd"],
            summary=title,
            updated_at=updated,
            created_at=first_ts,
            active=running,
            status="running" if running else "",
            turn_count=prompts,
            disk_bytes=self._session_bytes(cid) if compute_disk else 0,
        )

    def discover(
        self,
        *,
        include_empty: bool = False,
        compute_disk: bool = False,
        only_ids: set[str] | None = None,
        compute_turns: bool = True,
    ) -> Iterator[Session]:
        for row in self._query_summaries(only_ids=only_ids):
            session = self._build(row, compute_disk=compute_disk, compute_turns=compute_turns)
            if compute_turns and not include_empty and session.is_empty:
                continue
            yield session

    def transcript_files(self) -> Iterator[tuple[str, Path]]:
        for row in self._query_summaries():
            tpath = self.transcript_path(row["id"])
            if tpath is not None:
                yield row["id"], tpath

    def session_fingerprints(self) -> dict[str, str] | None:
        if not self.available:
            return {}
        stamps: dict[str, str] = {}
        for row in self._query_summaries():
            cid = row["id"]
            tpath = self.transcript_path(cid)
            if tpath is not None:
                try:
                    st = tpath.stat()
                    t_part = f"{st.st_mtime_ns}:{st.st_size}"
                except OSError:
                    t_part = "0:0"
            else:
                t_part = "0:0"
            ann = self.state_dir / "annotations" / f"{cid}.pbtxt"
            try:
                ann_mtime = ann.stat().st_mtime_ns
            except OSError:
                ann_mtime = 0
            stamps[cid] = f"{t_part}:{ann_mtime}:{row['updated_at']}:{row['title']}"
        return stamps

    def live_status(self) -> dict[str, tuple[int | None, str]]:
        return {
            row["id"]: (None, "running")
            for row in self._query_summaries()
            if row["status"] == "CASCADE_RUN_STATUS_RUNNING"
        }

    def get(self, session_id: str) -> Session | None:
        rows = self._query_summaries(only_ids={session_id})
        if not rows:
            return None
        return self._build(rows[0], compute_disk=True)

    # -- content ---------------------------------------------------------

    def turns(self, session_id: str) -> Iterator[Turn]:
        path = self.transcript_path(session_id)
        if path is None:
            return
        for record in _read_records(path):
            rtype = record.get("type", "")
            source = record.get("source", "")
            ts = record.get("created_at", "")

            if rtype == "USER_INPUT":
                raw = str(record.get("content") or "")
                if source == "USER_EXPLICIT":
                    text = _clean_user_input(raw)
                    if text:
                        yield Turn(role="user", text=text, timestamp=ts, kind=KIND_MESSAGE)
                elif raw.strip():
                    yield Turn(role="user", text=raw, timestamp=ts, kind=KIND_META)

            elif rtype == "PLANNER_RESPONSE":
                thinking = str(record.get("thinking") or "")
                if thinking.strip():
                    yield Turn(role="assistant", text=thinking, timestamp=ts, kind=KIND_THINKING)
                tool_calls = record.get("tool_calls")
                if isinstance(tool_calls, list) and tool_calls:
                    formatted = _format_tool_calls(tool_calls)
                    if formatted:
                        yield Turn(role="assistant", text=formatted, timestamp=ts, kind=KIND_TOOL)
                content = str(record.get("content") or "")
                if content.strip():
                    yield Turn(role="assistant", text=content, timestamp=ts, kind=KIND_MESSAGE)

            elif rtype == "GENERIC":
                content = str(record.get("content") or "")
                if content.strip():
                    yield Turn(role="user", text=content, timestamp=ts, kind=KIND_TOOL)

            elif rtype in ("SYSTEM_MESSAGE", "CHECKPOINT"):
                content = str(record.get("content") or "")
                if content.strip():
                    yield Turn(role="user", text=content, timestamp=ts, kind=KIND_META)

    # -- actions ---------------------------------------------------------

    def resume_argv(self, session: Session) -> list[str]:
        return [self.binary, *self.settings.resume_args, "--resume", session.id]

    def delete(self, session_id: str) -> int:
        if self.get(session_id) is None:
            return 0
        freed = self._session_bytes(session_id)

        default_dir = Path(self.default_state_dir).expanduser().resolve()
        if self.state_dir.resolve() == default_dir and shutil.which("agy"):
            result = subprocess.run(
                ["agy", "conversations", "clean", "--yes", session_id],
                capture_output=True,
                text=True,
            )
            if result.returncode != 0:
                msg = (result.stderr or result.stdout).strip() or f"exit {result.returncode}"
                raise ProviderError(f"agy failed to delete {session_id}: {msg}")
            return freed

        # Synthetic / custom store path: remove files and DB row directly.
        brain = self.brain_dir / session_id
        if brain.is_dir():
            shutil.rmtree(brain, ignore_errors=True)
        for pattern in (
            f"conversations/{session_id}.db*",
            f"annotations/{session_id}.pbtxt",
            f"presence/{session_id}.lock",
        ):
            for path in self.state_dir.glob(pattern):
                try:
                    path.unlink()
                except OSError:
                    pass
        if self.summaries_db.is_file():
            try:
                con = sqlite3.connect(str(self.summaries_db), timeout=2.0)
                con.execute(
                    "DELETE FROM conversation_summaries WHERE conversation_id = ?",
                    (session_id,),
                )
                con.commit()
                con.close()
            except sqlite3.Error:
                pass
        return freed
