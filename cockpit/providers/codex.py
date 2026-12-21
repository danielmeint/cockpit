"""OpenAI Codex CLI backend.

Layout: ``~/.codex/`` holding:
- ``state_5.sqlite`` — ``threads`` metadata (id, cwd, title, timestamps, git branch,
  origin URL, rollout path) and ``thread_spawn_edges`` (subagent parent→child links).
- ``thread_history_1.sqlite`` — ``thread_items`` with typed items (``userMessage``,
  ``agentMessage``, ``reasoning``, ``commandExecution``, ``fileChange``, ``webSearch``,
  etc.) ordered by ``rollout_ordinal``.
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

_GITHUB_URL_RE = re.compile(r"[:/]([^/:]+/[^/]+?)(?:\.git)?$")


def _ro_connect(path: Path) -> sqlite3.Connection | None:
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


def _epoch_to_iso(value: int | float | None) -> str:
    if not value:
        return ""
    secs = value / 1000.0 if value > 1e12 else float(value)
    return datetime.fromtimestamp(secs, UTC).isoformat().replace("+00:00", "Z")


def _extract_repo(origin_url: str | None) -> str:
    if not origin_url:
        return ""
    match = _GITHUB_URL_RE.search(origin_url.strip())
    return match.group(1) if match else ""


def _clean_summary(name: str | None, title: str | None, first_msg: str | None) -> str:
    raw = (name or title or first_msg or "").strip()
    if not raw:
        return ""
    first_line = raw.splitlines()[0].strip()
    return first_line[:120] + "…" if len(first_line) > 120 else first_line


def _extract_text_list(items: object) -> str:
    if isinstance(items, str):
        return items
    if not isinstance(items, list):
        return ""
    parts: list[str] = []
    for entry in items:
        if isinstance(entry, str):
            parts.append(entry)
        elif isinstance(entry, dict):
            text = entry.get("text")
            if isinstance(text, str) and text:
                parts.append(text)
    return "\n".join(parts)


@register
class CodexProvider(Provider):
    name = "codex"
    label = "codex"
    binary = "codex"
    default_state_dir = "~/.codex"
    capabilities = frozenset({Capability.RESUME, Capability.DELETE})

    @property
    def state_db(self) -> Path:
        return self.state_dir / "state_5.sqlite"

    @property
    def history_db(self) -> Path:
        return self.state_dir / "thread_history_1.sqlite"

    @property
    def available(self) -> bool:
        return self.state_db.is_file()

    # -- helpers ---------------------------------------------------------

    def _child_ids(self, con: sqlite3.Connection) -> set[str]:
        try:
            rows = con.execute("SELECT child_thread_id FROM thread_spawn_edges").fetchall()
            return {r[0] for r in rows}
        except sqlite3.Error:
            return set()

    def _prompt_counts(self) -> dict[str, int]:
        con = _ro_connect(self.history_db)
        if con is None:
            return {}
        try:
            rows = con.execute(
                "SELECT thread_id, COUNT(*) FROM thread_items "
                "WHERE item_type = 'userMessage' GROUP BY thread_id"
            ).fetchall()
            return {tid: cnt for tid, cnt in rows}
        except sqlite3.Error:
            return {}
        finally:
            con.close()

    def _history_bytes(self) -> dict[str, int]:
        con = _ro_connect(self.history_db)
        if con is None:
            return {}
        try:
            rows = con.execute(
                "SELECT thread_id, SUM(LENGTH(item_json)) FROM thread_items GROUP BY thread_id"
            ).fetchall()
            return {tid: int(sz or 0) for tid, sz in rows}
        except sqlite3.Error:
            return {}
        finally:
            con.close()

    @staticmethod
    def _rollout_bytes(rollout_path: str | None) -> int:
        if not rollout_path:
            return 0
        for candidate in (Path(rollout_path), Path(rollout_path + ".zst")):
            try:
                if candidate.is_file():
                    return candidate.stat().st_size
            except OSError:
                pass
        return 0

    # -- discovery -------------------------------------------------------

    def _query_threads(self, only_ids: set[str] | None = None) -> list[dict]:
        con = _ro_connect(self.state_db)
        if con is None:
            return []
        try:
            children = self._child_ids(con)
            rows = con.execute(
                """
                SELECT id, cwd, title, name, first_user_message, created_at,
                       updated_at, git_branch, git_origin_url, rollout_path, archived
                FROM threads
                """
            ).fetchall()
        except sqlite3.Error:
            return []
        finally:
            con.close()

        threads: list[dict] = []
        for (
            tid,
            cwd,
            title,
            name,
            first_msg,
            created_at,
            updated_at,
            branch,
            origin_url,
            rollout_path,
            archived,
        ) in rows:
            if tid in children:
                continue
            if only_ids is not None and tid not in only_ids:
                continue
            threads.append(
                {
                    "id": tid,
                    "cwd": cwd or "",
                    "summary": _clean_summary(name, title, first_msg),
                    "name": name or "",
                    "created_at": _epoch_to_iso(created_at),
                    "updated_at": _epoch_to_iso(updated_at or created_at),
                    "branch": branch or "",
                    "repository": _extract_repo(origin_url),
                    "rollout_path": rollout_path or "",
                    "archived": bool(archived),
                }
            )
        return threads

    def _build(
        self,
        row: dict,
        prompt_counts: dict[str, int],
        history_sizes: dict[str, int] | None,
    ) -> Session:
        tid = row["id"]
        disk = 0
        if history_sizes is not None:
            disk = history_sizes.get(tid, 0) + self._rollout_bytes(row["rollout_path"])
        return Session(
            id=tid,
            provider=self.name,
            cwd=row["cwd"],
            summary=row["summary"],
            name=row["name"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            branch=row["branch"],
            repository=row["repository"],
            status="archived" if row["archived"] else "",
            turn_count=prompt_counts.get(tid, 0),
            disk_bytes=disk,
        )

    def discover(
        self,
        *,
        include_empty: bool = False,
        compute_disk: bool = False,
        only_ids: set[str] | None = None,
        compute_turns: bool = True,
    ) -> Iterator[Session]:
        threads = self._query_threads(only_ids=only_ids)
        if not threads:
            return
        prompt_counts = self._prompt_counts() if compute_turns else {}
        history_sizes = self._history_bytes() if compute_disk else None
        for row in threads:
            session = self._build(row, prompt_counts, history_sizes)
            if compute_turns and not include_empty and session.is_empty:
                continue
            yield session

    def get(self, session_id: str) -> Session | None:
        rows = self._query_threads(only_ids={session_id})
        if not rows:
            return None
        return self._build(rows[0], self._prompt_counts(), self._history_bytes())

    def session_fingerprints(self) -> dict[str, str] | None:
        if not self.available:
            return {}
        threads = self._query_threads()
        if not threads:
            return {}
        item_meta: dict[str, tuple[int, int]] = {}
        con = _ro_connect(self.history_db)
        if con is not None:
            try:
                rows = con.execute(
                    "SELECT thread_id, COUNT(*), COALESCE(MAX(rollout_ordinal), 0) "
                    "FROM thread_items GROUP BY thread_id"
                ).fetchall()
                item_meta = {tid: (cnt, max_ord) for tid, cnt, max_ord in rows}
            except sqlite3.Error:
                pass
            finally:
                con.close()
        stamps: dict[str, str] = {}
        for row in threads:
            tid = row["id"]
            cnt, max_ord = item_meta.get(tid, (0, 0))
            stamps[tid] = (
                f"{row['updated_at']}:{cnt}:{max_ord}:{row['summary']}:{int(row['archived'])}"
            )
        return stamps

    # -- search prefilter ------------------------------------------------

    def candidate_ids(self, probe: str, *, ignore_case: bool = False) -> set[str] | None:
        con = _ro_connect(self.history_db)
        if con is None:
            return set()
        try:
            if ignore_case:
                rows = con.execute(
                    "SELECT DISTINCT thread_id FROM thread_items "
                    "WHERE instr(lower(item_json), ?) > 0",
                    (probe.lower(),),
                ).fetchall()
            else:
                rows = con.execute(
                    "SELECT DISTINCT thread_id FROM thread_items WHERE instr(item_json, ?) > 0",
                    (probe,),
                ).fetchall()
            return {r[0] for r in rows}
        except sqlite3.Error:
            return None
        finally:
            con.close()

    # -- content ---------------------------------------------------------

    def turns(self, session_id: str) -> Iterator[Turn]:
        con = _ro_connect(self.history_db)
        if con is None:
            return
        try:
            rows = con.execute(
                """
                SELECT item_type, created_at_ms, item_json
                FROM thread_items
                WHERE thread_id = ?
                ORDER BY rollout_ordinal, rowid
                """,
                (session_id,),
            ).fetchall()
        except sqlite3.Error:
            return
        finally:
            con.close()

        for item_type, created_ms, raw_json in rows:
            try:
                item = json.loads(raw_json)
            except json.JSONDecodeError:
                continue
            ts = _epoch_to_iso(created_ms)

            if item_type == "userMessage":
                text = _extract_text_list(item.get("content"))
                if text.strip():
                    yield Turn(role="user", text=text, timestamp=ts, kind=KIND_MESSAGE)

            elif item_type == "agentMessage":
                text = str(item.get("text") or "")
                if text.strip():
                    yield Turn(role="assistant", text=text, timestamp=ts, kind=KIND_MESSAGE)

            elif item_type == "reasoning":
                parts = [
                    _extract_text_list(item.get("summary")),
                    _extract_text_list(item.get("content")),
                ]
                text = "\n".join(p for p in parts if p.strip())
                if text:
                    yield Turn(role="assistant", text=text, timestamp=ts, kind=KIND_THINKING)

            elif item_type == "commandExecution":
                cmd = str(item.get("command") or "")
                out = str(item.get("aggregatedOutput") or item.get("output") or "")
                text = "\n".join(p for p in (cmd, out) if p.strip())
                if text:
                    yield Turn(role="assistant", text=text, timestamp=ts, kind=KIND_TOOL)

            elif item_type == "fileChange":
                changes = item.get("changes") or []
                paths = [str(c.get("path", "")) for c in changes if isinstance(c, dict)]
                text = "fileChange " + ", ".join(p for p in paths if p)
                if paths:
                    yield Turn(role="assistant", text=text, timestamp=ts, kind=KIND_TOOL)

            elif item_type == "webSearch":
                query = str(item.get("query") or "")
                if query.strip():
                    yield Turn(role="assistant", text=f"webSearch {query}", timestamp=ts, kind=KIND_TOOL)

            elif item_type == "contextCompaction":
                text = str(item.get("summary") or item.get("text") or "contextCompaction")
                yield Turn(role="user", text=text, timestamp=ts, kind=KIND_META)

            elif item_type in ("subAgentActivity", "collabAgentToolCall"):
                text = json.dumps(item, separators=(",", ":"))
                yield Turn(role="assistant", text=text, timestamp=ts, kind=KIND_TOOL, sidechain=True)

    # -- actions ---------------------------------------------------------

    def resume_argv(self, session: Session) -> list[str]:
        return [self.binary, *self.settings.resume_args, "resume", session.id]

    def delete(self, session_id: str) -> int:
        rows = self._query_threads(only_ids={session_id})
        if not rows:
            return 0
        row = rows[0]
        freed = self._history_bytes().get(session_id, 0) + self._rollout_bytes(row["rollout_path"])

        default_dir = Path(self.default_state_dir).expanduser().resolve()
        if self.state_dir.resolve() == default_dir and shutil.which("codex"):
            result = subprocess.run(
                ["codex", "delete", "--force", session_id],
                capture_output=True,
                text=True,
            )
            if result.returncode != 0:
                msg = (result.stderr or result.stdout).strip() or f"exit {result.returncode}"
                raise ProviderError(f"codex failed to delete {session_id}: {msg}")
            return freed

        # Synthetic / custom store path: clean SQLite tables and rollout file directly.
        for db, tables in (
            (self.state_db, ("DELETE FROM threads WHERE id = ?",)),
            (
                self.history_db,
                (
                    "DELETE FROM thread_items WHERE thread_id = ?",
                    "DELETE FROM thread_turns WHERE thread_id = ?",
                ),
            ),
        ):
            if db.is_file():
                try:
                    con = sqlite3.connect(str(db), timeout=2.0)
                    for sql in tables:
                        try:
                            con.execute(sql, (session_id,))
                        except sqlite3.Error:
                            pass
                    con.commit()
                    con.close()
                except sqlite3.Error:
                    pass
        if row["rollout_path"]:
            for candidate in (Path(row["rollout_path"]), Path(row["rollout_path"] + ".zst")):
                try:
                    if candidate.is_file():
                        candidate.unlink()
                except OSError:
                    pass
        return freed
