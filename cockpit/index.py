"""Incremental SQLite FTS5 index cache behind cockpit's providers.

Stores normalised :class:`~cockpit.models.Session` metadata and :class:`~cockpit.models.Turn`
text in ``~/.local/share/cockpit/index.db`` (override via ``COCKPIT_INDEX``), keyed by
each provider's cheap per-session fingerprint. Unchanged sessions are skipped on sync,
while active liveness (``active``, ``pid``, ``status``) is always overlaid live.
"""

from __future__ import annotations

import os
import re
import sqlite3
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from cockpit.models import KIND_MESSAGE, Session, Turn
from cockpit.providers import Provider

SCHEMA_VERSION = 1

_FTS_OPERATOR_RE = re.compile(r'(?:"[^"]*"|\b(?:OR|NOT|NEAR)\b|\*)')
_WORD_TOKEN_RE = re.compile(r"[\w]+", re.UNICODE)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    provider TEXT NOT NULL,
    session_id TEXT NOT NULL,
    cwd TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT '',
    branch_of TEXT NOT NULL DEFAULT '',
    branch_note TEXT NOT NULL DEFAULT '',
    repository TEXT NOT NULL DEFAULT '',
    branch TEXT NOT NULL DEFAULT '',
    turn_count INTEGER NOT NULL DEFAULT 0,
    disk_bytes INTEGER NOT NULL DEFAULT 0,
    fingerprint TEXT NOT NULL,
    PRIMARY KEY (provider, session_id)
);

CREATE INDEX IF NOT EXISTS idx_sessions_updated ON sessions(updated_at DESC);

CREATE TABLE IF NOT EXISTS turns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    provider TEXT NOT NULL,
    session_id TEXT NOT NULL,
    turn_index INTEGER NOT NULL,
    role TEXT NOT NULL,
    kind TEXT NOT NULL,
    sidechain INTEGER NOT NULL DEFAULT 0,
    timestamp TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_turns_session ON turns(provider, session_id);
CREATE INDEX IF NOT EXISTS idx_turns_filter ON turns(provider, kind, role, sidechain);

CREATE VIRTUAL TABLE IF NOT EXISTS turns_fts USING fts5(
    text,
    content='turns',
    content_rowid='id',
    tokenize='unicode61 remove_diacritics 2'
);

CREATE TRIGGER IF NOT EXISTS turns_ai AFTER INSERT ON turns BEGIN
    INSERT INTO turns_fts(rowid, text) VALUES (new.id, new.text);
END;

CREATE TRIGGER IF NOT EXISTS turns_ad AFTER DELETE ON turns BEGIN
    INSERT INTO turns_fts(turns_fts, rowid, text) VALUES ('delete', old.id, old.text);
END;

CREATE VIRTUAL TABLE IF NOT EXISTS sessions_fts USING fts5(
    provider UNINDEXED,
    session_id UNINDEXED,
    title,
    cwd,
    repository,
    tokenize='unicode61 remove_diacritics 2'
);
"""


def default_index_path() -> Path:
    override = os.environ.get("COCKPIT_INDEX")
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "share"
    return base / "cockpit" / "index.db"


@dataclass
class SyncStats:
    indexed: int = 0
    removed: int = 0
    unchanged: int = 0
    elapsed_ms: float = 0.0


@dataclass
class IndexStatus:
    path: Path
    exists: bool
    size_bytes: int
    sessions: int
    turns: int
    by_provider: dict[str, int]
    last_sync: str


def _snippet_around(text: str, match: re.Match, context: int) -> str:
    start = max(0, match.start() - context)
    end = min(len(text), match.end() + context)
    body = text[start:end].replace("\n", " ").strip()
    return ("…" if start > 0 else "") + body + ("…" if end < len(text) else "")


def _fts_tokens(query: str) -> list[str]:
    return [tok for tok in _WORD_TOKEN_RE.findall(query) if tok]


def build_fts_query(query: str) -> tuple[str, bool]:
    """Build an FTS5 MATCH expression and whether raw FTS operators were kept.

    Plain queries like ``techniker beitrag`` become prefix-AND expressions
    (``"techniker"* "beitrag"*``), while explicit FTS5 syntax (``OR``, ``NOT``,
    ``"exact phrase"``, ``*``) is preserved verbatim.
    """
    stripped = query.strip()
    if not stripped:
        return "", False
    if _FTS_OPERATOR_RE.search(stripped):
        return stripped, True
    tokens = _fts_tokens(stripped)
    if not tokens:
        return "", False
    return " ".join(f'"{t.replace(chr(34), "")}"*' for t in tokens), False


def _token_highlight_pattern(query: str) -> re.Pattern | None:
    tokens = _fts_tokens(query)
    if not tokens:
        return None
    # Prefer longer tokens first so snippet centres on the most specific word.
    ordered = sorted(set(tokens), key=len, reverse=True)
    return re.compile("|".join(re.escape(t) for t in ordered), re.IGNORECASE)


def _session_from_row(row: tuple, live: dict[str, tuple[int | None, str]]) -> Session:
    (
        provider,
        session_id,
        cwd,
        summary,
        name,
        created_at,
        updated_at,
        branch_of,
        branch_note,
        repository,
        branch,
        turn_count,
        disk_bytes,
    ) = row
    pid, status = live.get(session_id, (None, ""))
    return Session(
        id=session_id,
        provider=provider,
        cwd=cwd,
        summary=summary,
        name=name,
        created_at=created_at,
        updated_at=updated_at,
        branch_of=branch_of,
        branch_note=branch_note,
        repository=repository,
        branch=branch,
        active=session_id in live,
        pid=pid,
        status=status,
        turn_count=turn_count,
        disk_bytes=disk_bytes,
    )


class SessionIndex:
    """SQLite FTS5 store for sessions and turns."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = (path or default_index_path()).expanduser()

    def _connect(self, *, create: bool = True) -> sqlite3.Connection:
        if create:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(str(self.path), timeout=5.0)
        con.execute("PRAGMA journal_mode = WAL")
        con.execute("PRAGMA synchronous = NORMAL")
        con.execute("PRAGMA busy_timeout = 5000")
        if create:
            self._ensure_schema(con)
        return con

    def _ensure_schema(self, con: sqlite3.Connection) -> None:
        try:
            row = con.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
            if row and int(row[0]) == SCHEMA_VERSION:
                return
        except sqlite3.Error:
            pass

        # Fresh DB or schema bump: recreate all tables cleanly.
        con.executescript(
            """
            DROP TRIGGER IF EXISTS turns_ai;
            DROP TRIGGER IF EXISTS turns_ad;
            DROP TABLE IF EXISTS turns_fts;
            DROP TABLE IF EXISTS sessions_fts;
            DROP TABLE IF EXISTS turns;
            DROP TABLE IF EXISTS sessions;
            DROP TABLE IF EXISTS meta;
            """
        )
        con.executescript(_SCHEMA_SQL)
        con.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
        con.commit()

    def clear(self) -> int:
        """Delete the index database files. Returns bytes freed."""
        freed = 0
        for suffix in ("", "-wal", "-shm"):
            target = Path(str(self.path) + suffix)
            try:
                if target.is_file():
                    freed += target.stat().st_size
                    target.unlink()
            except OSError:
                pass
        return freed

    def status(self) -> IndexStatus:
        if not self.path.is_file():
            return IndexStatus(
                path=self.path,
                exists=False,
                size_bytes=0,
                sessions=0,
                turns=0,
                by_provider={},
                last_sync="",
            )
        size = 0
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(self.path) + suffix)
            if p.is_file():
                size += p.stat().st_size
        con = self._connect(create=True)
        try:
            sess_cnt = con.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
            turn_cnt = con.execute("SELECT COUNT(*) FROM turns").fetchone()[0]
            rows = con.execute(
                "SELECT provider, COUNT(*) FROM sessions GROUP BY provider ORDER BY COUNT(*) DESC"
            ).fetchall()
            last_row = con.execute("SELECT value FROM meta WHERE key = 'last_sync'").fetchone()
            return IndexStatus(
                path=self.path,
                exists=True,
                size_bytes=size,
                sessions=sess_cnt,
                turns=turn_cnt,
                by_provider={p: c for p, c in rows},
                last_sync=last_row[0] if last_row else "",
            )
        finally:
            con.close()

    def remove_session(self, provider_name: str, session_id: str) -> None:
        if not self.path.is_file():
            return
        con = self._connect(create=False)
        try:
            with con:
                con.execute(
                    "DELETE FROM turns WHERE provider = ? AND session_id = ?",
                    (provider_name, session_id),
                )
                con.execute(
                    "DELETE FROM sessions WHERE provider = ? AND session_id = ?",
                    (provider_name, session_id),
                )
                con.execute(
                    "DELETE FROM sessions_fts WHERE provider = ? AND session_id = ?",
                    (provider_name, session_id),
                )
        except sqlite3.Error:
            pass
        finally:
            con.close()

    def sync(self, providers: Sequence[Provider], *, rebuild: bool = False) -> SyncStats:
        """Incrementally sync indexed sessions/turns for ``providers``."""
        t0 = time.monotonic()
        stats = SyncStats()
        con = self._connect(create=True)
        try:
            if rebuild:
                with con:
                    con.execute("DELETE FROM turns")
                    con.execute("DELETE FROM sessions")
                    con.execute("DELETE FROM sessions_fts")
                    con.execute("INSERT INTO turns_fts(turns_fts) VALUES ('rebuild')")

            for provider in providers:
                current = provider.session_fingerprints()
                if current is None:
                    continue

                stored = {
                    sid: fp
                    for sid, fp in con.execute(
                        "SELECT session_id, fingerprint FROM sessions WHERE provider = ?",
                        (provider.name,),
                    )
                }
                removed = set(stored) - set(current)
                changed = {sid for sid, fp in current.items() if stored.get(sid) != fp}
                stats.unchanged += len(current) - len(changed)

                if not removed and not changed:
                    continue

                discovered: dict[str, Session] = {}
                if changed:
                    for s in provider.discover(
                        include_empty=True,
                        compute_disk=False,
                        only_ids=changed,
                        compute_turns=False,
                    ):
                        discovered[s.id] = s

                with con:
                    to_delete = removed | changed
                    for sid in to_delete:
                        con.execute(
                            "DELETE FROM turns WHERE provider = ? AND session_id = ?",
                            (provider.name, sid),
                        )
                        con.execute(
                            "DELETE FROM sessions WHERE provider = ? AND session_id = ?",
                            (provider.name, sid),
                        )
                        con.execute(
                            "DELETE FROM sessions_fts WHERE provider = ? AND session_id = ?",
                            (provider.name, sid),
                        )
                    stats.removed += len(removed)

                    for sid in changed:
                        session = discovered.get(sid)
                        if session is None:
                            continue
                        turns = list(provider.turns(sid))
                        prompt_count = sum(1 for t in turns if t.is_prompt)
                        summary = session.summary
                        if not summary and prompt_count > 0:
                            full = provider.get(sid)
                            if full and full.summary:
                                summary = full.summary
                                session.cwd = session.cwd or full.cwd
                                session.created_at = session.created_at or full.created_at
                                session.updated_at = session.updated_at or full.updated_at
                                session.branch = session.branch or full.branch

                        con.execute(
                            """
                            INSERT INTO sessions (
                                provider, session_id, cwd, summary, name,
                                created_at, updated_at, branch_of, branch_note,
                                repository, branch, turn_count, disk_bytes, fingerprint
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                provider.name,
                                session.id,
                                session.cwd,
                                summary,
                                session.name,
                                session.created_at,
                                session.updated_at,
                                session.branch_of,
                                session.branch_note,
                                session.repository,
                                session.branch,
                                prompt_count,
                                session.disk_bytes,
                                current[sid],
                            ),
                        )
                        con.execute(
                            "INSERT INTO sessions_fts (provider, session_id, title, cwd, repository) "
                            "VALUES (?, ?, ?, ?, ?)",
                            (
                                provider.name,
                                session.id,
                                summary or session.name,
                                session.cwd,
                                session.repository,
                            ),
                        )
                        if turns:
                            con.executemany(
                                """
                                INSERT INTO turns (
                                    provider, session_id, turn_index, role, kind,
                                    sidechain, timestamp, text
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                                """,
                                [
                                    (
                                        provider.name,
                                        session.id,
                                        idx,
                                        t.role,
                                        t.kind,
                                        1 if t.sidechain else 0,
                                        t.timestamp,
                                        t.text,
                                    )
                                    for idx, t in enumerate(turns)
                                ],
                            )
                        stats.indexed += 1

            now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")
            with con:
                con.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES ('last_sync', ?)",
                    (now_iso,),
                )
        finally:
            con.close()

        stats.elapsed_ms = (time.monotonic() - t0) * 1000.0
        return stats

    # -- queries ---------------------------------------------------------

    def list_sessions(
        self,
        providers: Sequence[Provider],
        *,
        limit: int = 50,
        include_empty: bool = False,
        sync_first: bool = True,
    ) -> list[Session]:
        """Return sessions from the index with live active status overlaid."""
        if not providers:
            return []
        if sync_first:
            self.sync(providers)
        if not self.path.is_file():
            return []

        names = [p.name for p in providers]
        live_by_provider = {p.name: p.live_status() for p in providers}
        placeholders = ",".join("?" for _ in names)
        empty_clause = "" if include_empty else "AND turn_count > 0"

        con = self._connect(create=False)
        try:
            rows = con.execute(
                f"""
                SELECT provider, session_id, cwd, summary, name,
                       created_at, updated_at, branch_of, branch_note,
                       repository, branch, turn_count, disk_bytes
                FROM sessions
                WHERE provider IN ({placeholders}) {empty_clause}
                """,
                names,
            ).fetchall()
        finally:
            con.close()

        sessions = [_session_from_row(row, live_by_provider.get(row[0], {})) for row in rows]
        sessions.sort(key=lambda s: (s.active, s.updated_at or s.created_at), reverse=True)
        return sessions[:limit] if limit > 0 else sessions

    def _load_sessions_map(
        self,
        con: sqlite3.Connection,
        keys: set[tuple[str, str]],
        live_by_provider: dict[str, dict[str, tuple[int | None, str]]],
    ) -> dict[tuple[str, str], Session]:
        if not keys:
            return {}
        result: dict[tuple[str, str], Session] = {}
        by_prov: dict[str, list[str]] = {}
        for p, sid in keys:
            by_prov.setdefault(p, []).append(sid)
        for p, sids in by_prov.items():
            placeholders = ",".join("?" for _ in sids)
            rows = con.execute(
                f"""
                SELECT provider, session_id, cwd, summary, name,
                       created_at, updated_at, branch_of, branch_note,
                       repository, branch, turn_count, disk_bytes
                FROM sessions
                WHERE provider = ? AND session_id IN ({placeholders})
                """,
                [p, *sids],
            ).fetchall()
            live = live_by_provider.get(p, {})
            for row in rows:
                result[(row[0], row[1])] = _session_from_row(row, live)
        return result

    def search_fts(
        self,
        query: str,
        providers: Sequence[Provider],
        *,
        limit: int = 0,
        repo: str | None = None,
        cwd: str | None = None,
        roles: tuple[str, ...] = ("user", "assistant"),
        kinds: frozenset[str] = frozenset(),
        include_subagents: bool = False,
        max_snippets: int = 3,
        context: int = 60,
        sort: str = "rank",
        sync_first: bool = True,
    ) -> list[tuple[Session, list[tuple[Turn, str]]]]:
        """Full-text FTS5 search with BM25 ranking, prefix matching, and title hits."""
        if not providers or not query.strip():
            return []
        if sync_first:
            self.sync(providers)
        if not self.path.is_file():
            return []

        fts_expr, is_raw = build_fts_query(query)
        if not fts_expr:
            return []

        allowed_kinds = sorted({KIND_MESSAGE, *kinds})
        names = [p.name for p in providers]
        live_by_provider = {p.name: p.live_status() for p in providers}

        prov_ph = ",".join("?" for _ in names)
        kind_ph = ",".join("?" for _ in allowed_kinds)
        role_ph = ",".join("?" for _ in roles)
        sidechain_sql = "" if include_subagents else "AND t.sidechain = 0"

        extra_where: list[str] = []
        extra_params: list[str] = []
        if repo:
            extra_where.append("instr(lower(s.repository), ?) > 0")
            extra_params.append(repo.lower())
        if cwd:
            extra_where.append("instr(s.cwd, ?) > 0")
            extra_params.append(cwd)
        extra_sql = ("AND " + " AND ".join(extra_where)) if extra_where else ""

        con = self._connect(create=False)
        try:
            def _run_turn_match(expr: str) -> list[tuple]:
                return con.execute(
                    f"""
                    SELECT t.provider, t.session_id, t.role, t.kind, t.sidechain,
                           t.timestamp, t.text, bm25(turns_fts) AS score
                    FROM turns_fts
                    JOIN turns t ON t.id = turns_fts.rowid
                    JOIN sessions s ON s.provider = t.provider AND s.session_id = t.session_id
                    WHERE turns_fts MATCH ?
                      AND t.provider IN ({prov_ph})
                      AND t.kind IN ({kind_ph})
                      AND t.role IN ({role_ph})
                      AND s.turn_count > 0
                      {sidechain_sql}
                      {extra_sql}
                    ORDER BY score ASC
                    LIMIT 500
                    """,
                    [expr, *names, *allowed_kinds, *roles, *extra_params],
                ).fetchall()

            def _run_title_match(expr: str) -> list[tuple]:
                return con.execute(
                    f"""
                    SELECT sf.provider, sf.session_id, bm25(sessions_fts) AS score
                    FROM sessions_fts sf
                    JOIN sessions s ON s.provider = sf.provider AND s.session_id = sf.session_id
                    WHERE sessions_fts MATCH ?
                      AND sf.provider IN ({prov_ph})
                      AND s.turn_count > 0
                      {extra_sql}
                    ORDER BY score ASC
                    LIMIT 100
                    """,
                    [expr, *names, *extra_params],
                ).fetchall()

            try:
                turn_rows = _run_turn_match(fts_expr)
                title_rows = _run_title_match(fts_expr)
            except sqlite3.OperationalError:
                if not is_raw:
                    return []
                # Fall back to safe tokenized query if raw FTS5 syntax is incomplete.
                tokens = _fts_tokens(query)
                if not tokens:
                    return []
                safe_expr = " ".join(f'"{t}"*' for t in tokens)
                turn_rows = _run_turn_match(safe_expr)
                title_rows = _run_title_match(safe_expr)

            # Cross-turn multi-word match: if the user typed multiple words (e.g.
            # "techniker 2027") that appear in different turns of the same session.
            tokens = _fts_tokens(query)
            cross_turn_rows: list[tuple] = []
            if not is_raw and len(tokens) > 1:
                per_token_sessions: list[set[tuple[str, str]]] = []
                for tok in tokens:
                    tok_rows = con.execute(
                        f"""
                        SELECT DISTINCT t.provider, t.session_id
                        FROM turns_fts
                        JOIN turns t ON t.id = turns_fts.rowid
                        JOIN sessions s ON s.provider = t.provider AND s.session_id = t.session_id
                        WHERE turns_fts MATCH ?
                          AND t.provider IN ({prov_ph})
                          AND t.kind IN ({kind_ph})
                          AND t.role IN ({role_ph})
                          AND s.turn_count > 0
                          {sidechain_sql}
                          {extra_sql}
                        """,
                        [f'"{tok}"*', *names, *allowed_kinds, *roles, *extra_params],
                    ).fetchall()
                    per_token_sessions.append({(r[0], r[1]) for r in tok_rows})
                common = set.intersection(*per_token_sessions) if per_token_sessions else set()
                already = {(r[0], r[1]) for r in turn_rows}
                extra_keys = common - already
                if extra_keys:
                    or_expr = " OR ".join(f'"{t}"*' for t in tokens)
                    for p, sid in extra_keys:
                        rows = con.execute(
                            f"""
                            SELECT t.provider, t.session_id, t.role, t.kind, t.sidechain,
                                   t.timestamp, t.text, bm25(turns_fts) AS score
                            FROM turns_fts
                            JOIN turns t ON t.id = turns_fts.rowid
                            WHERE turns_fts MATCH ?
                              AND t.provider = ? AND t.session_id = ?
                              AND t.kind IN ({kind_ph})
                              AND t.role IN ({role_ph})
                              {sidechain_sql}
                            ORDER BY score ASC
                            LIMIT ?
                            """,
                            [or_expr, p, sid, *allowed_kinds, *roles, max_snippets],
                        ).fetchall()
                        # Slightly penalize cross-turn matches behind same-turn matches.
                        cross_turn_rows.extend((*r[:7], r[7] + 5.0) for r in rows)

            highlight = _token_highlight_pattern(query)
            scores: dict[tuple[str, str], float] = {}
            hits_by_key: dict[tuple[str, str], list[tuple[Turn, str]]] = {}

            for p, sid, role, kind, sidechain, ts, text, score in (*turn_rows, *cross_turn_rows):
                key = (p, sid)
                scores[key] = min(scores.get(key, float("inf")), float(score))
                bucket = hits_by_key.setdefault(key, [])
                if len(bucket) >= max_snippets:
                    continue
                turn = Turn(
                    role=role,
                    text=text,
                    timestamp=ts,
                    kind=kind,
                    sidechain=bool(sidechain),
                )
                match = highlight.search(text) if highlight else None
                if match is not None:
                    snip = _snippet_around(text, match, context)
                else:
                    body = text.replace("\n", " ").strip()
                    snip = body[: context * 2] + ("…" if len(body) > context * 2 else "")
                bucket.append((turn, snip))

            for p, sid, score in title_rows:
                key = (p, sid)
                # Slight boost when the session title itself matches.
                scores[key] = min(scores.get(key, float("inf")), float(score) - 0.5)
                hits_by_key.setdefault(key, [])

            sessions_map = self._load_sessions_map(con, set(scores), live_by_provider)
        finally:
            con.close()

        ordered_keys = [k for k in scores if k in sessions_map]
        if sort == "date":
            ordered_keys.sort(
                key=lambda k: (
                    sessions_map[k].active,
                    sessions_map[k].updated_at or sessions_map[k].created_at,
                ),
                reverse=True,
            )
        else:
            ordered_keys.sort(key=lambda k: scores[k])

        if limit > 0:
            ordered_keys = ordered_keys[:limit]
        return [(sessions_map[k], hits_by_key[k]) for k in ordered_keys]

    def search_pattern(
        self,
        query: str,
        pattern: re.Pattern,
        providers: Sequence[Provider],
        *,
        regex: bool = False,
        ignore_case: bool = False,
        limit: int = 0,
        repo: str | None = None,
        cwd: str | None = None,
        roles: tuple[str, ...] = ("user", "assistant"),
        kinds: frozenset[str] = frozenset(),
        include_subagents: bool = False,
        max_snippets: int = 3,
        context: int = 60,
        sort: str = "date",
        sync_first: bool = True,
    ) -> list[tuple[Session, list[tuple[Turn, str]]]]:
        """Exact substring or regex search backed by the synced SQLite ``turns`` table."""
        if not providers:
            return []
        if sync_first:
            self.sync(providers)
        if not self.path.is_file():
            return []

        allowed_kinds = sorted({KIND_MESSAGE, *kinds})
        names = [p.name for p in providers]
        live_by_provider = {p.name: p.live_status() for p in providers}

        prov_ph = ",".join("?" for _ in names)
        kind_ph = ",".join("?" for _ in allowed_kinds)
        role_ph = ",".join("?" for _ in roles)
        sidechain_sql = "" if include_subagents else "AND t.sidechain = 0"

        where = [
            f"t.provider IN ({prov_ph})",
            f"t.kind IN ({kind_ph})",
            f"t.role IN ({role_ph})",
            "s.turn_count > 0",
        ]
        params: list = [*names, *allowed_kinds, *roles]

        if repo:
            where.append("instr(lower(s.repository), ?) > 0")
            params.append(repo.lower())
        if cwd:
            where.append("instr(s.cwd, ?) > 0")
            params.append(cwd)

        # For non-regex ASCII queries, SQLite's instr() filters in C with zero false
        # negatives (unlike FTS5, it also matches infixes, suffixes, and punctuation).
        # Non-ASCII case-insensitive queries skip SQL lower() because SQLite's built-in
        # lower() only folds ASCII A-Z (not ü/Ü etc.).
        if not regex and query:
            if not ignore_case:
                where.append("instr(t.text, ?) > 0")
                params.append(query)
            elif query.isascii():
                where.append("instr(lower(t.text), ?) > 0")
                params.append(query.lower())

        sql = f"""
            SELECT t.provider, t.session_id, t.role, t.kind, t.sidechain,
                   t.timestamp, t.text
            FROM turns t
            JOIN sessions s ON s.provider = t.provider AND s.session_id = t.session_id
            WHERE {" AND ".join(where)} {sidechain_sql}
            ORDER BY s.updated_at DESC, t.turn_index ASC
        """

        con = self._connect(create=False)
        try:
            hits_by_key: dict[tuple[str, str], list[tuple[Turn, str]]] = {}
            hit_counts: dict[tuple[str, str], int] = {}
            for p, sid, role, kind, sidechain, ts, text in con.execute(sql, params):
                key = (p, sid)
                bucket = hits_by_key.get(key)
                if bucket is not None and len(bucket) >= max_snippets and sort == "date":
                    continue
                match = pattern.search(text)
                if match is None:
                    continue
                hit_counts[key] = hit_counts.get(key, 0) + 1
                if bucket is None:
                    bucket = []
                    hits_by_key[key] = bucket
                if len(bucket) < max_snippets:
                    turn = Turn(
                        role=role,
                        text=text,
                        timestamp=ts,
                        kind=kind,
                        sidechain=bool(sidechain),
                    )
                    bucket.append((turn, _snippet_around(text, match, context)))

            sessions_map = self._load_sessions_map(con, set(hits_by_key), live_by_provider)
        finally:
            con.close()

        ordered_keys = [k for k in hits_by_key if k in sessions_map]
        if sort == "rank":
            ordered_keys.sort(
                key=lambda k: (
                    hit_counts[k],
                    sessions_map[k].updated_at or sessions_map[k].created_at,
                ),
                reverse=True,
            )
        else:
            ordered_keys.sort(
                key=lambda k: (
                    sessions_map[k].active,
                    sessions_map[k].updated_at or sessions_map[k].created_at,
                ),
                reverse=True,
            )

        if limit > 0:
            ordered_keys = ordered_keys[:limit]
        return [(sessions_map[k], hits_by_key[k]) for k in ordered_keys]
