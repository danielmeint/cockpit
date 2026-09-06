# Making cockpit multi-agent

*Design note — how to generalise cockpit from "GitHub Copilot CLI session manager" to
"session manager for any local coding agent", with cross-agent search as the headline
feature.*

---

## 1. Where we are

cockpit is ~1150 lines, cleanly layered already:

```
models.py     Session dataclass (the only shared vocabulary)
store.py      ALL Copilot-specific I/O — the single choke point
config.py     ~/.config/cockpit/config.toml
commands/     list, info, search, stats, prune, fork, picker
preview.py    fzf preview renderer
```

Every command consumes `collect_sessions()` / `get_session()` and formats `Session`
objects. That is a lucky position to be in: **`store.py` is essentially already the
provider adapter**, it just hasn't been named as one. The commands barely need to change.

Two leaks to be aware of:

- `picker.py:66` hardcodes `rm -rf ~/.copilot/session-state/%` in an fzf keybinding.
- `picker.py:118` `os.execvp("copilot", ...)`, and `fork.py` writes Copilot's
  `workspace.yaml` / `events.jsonl` schema directly.

---

## 2. What we're integrating with

I inspected both stores on this machine. They are structurally different in ways that
matter.

### Copilot CLI — `~/.copilot/session-state/<uuid>/`

```
workspace.yaml          ← metadata SIDECAR (id, cwd, name, summary, created_at,
                          updated_at, repository, branch, branch_of, branch_note)
events.jsonl            ← {"type":"user.message","data":{"content":"..."}}
inuse.<pid>.lock        ← liveness
session.db, checkpoints/, rewind-snapshots/, files/
```

Flat, one directory per session, cheap metadata (parse a 258-byte YAML), content is a
flat typed event stream with `content` always a plain string.

### Claude Code — `~/.claude/projects/<slugified-cwd>/<uuid>.jsonl`

```
~/.claude/projects/-Users-daniel-projects-personal-cockpit/<uuid>.jsonl
~/.claude/sessions/<pid>.json     ← liveness + status + friendly name
~/.claude/history.jsonl           ← global prompt history (display, project, sessionId)
```

One *file* per session, **no metadata sidecar**. Everything is inline records in the
same jsonl:

| record `type` | carries |
|---|---|
| `ai-title` | `aiTitle` — the summary equivalent (rewritten as the session grows; last wins) |
| `last-prompt` | `lastPrompt` — pre-truncated preview string |
| `user` / `assistant` | `cwd`, `gitBranch`, `timestamp`, `version`, `uuid`, `parentUuid`, `isSidechain` |
| `mode`, `permission-mode`, `atis-latch`, `bridge-session` | control state |
| `file-history-snapshot` | edit tracking |

Messages are **Anthropic-API-shaped**, not flat: `message.content` is *either* a string
*or* a list of blocks (`text`, `tool_use`, `tool_result`, `thinking`, `image`).

Verified on this machine: filename ≡ `sessionId`, 1:1, no exceptions.

### The trap that will bite a naive port

In my local Claude Code history, records with `type: "user"`:

```
2149  content = [tool_result]        ← tool output, NOT a human turn
  82  content = str, promptSource=typed
  79  content = str, promptSource=None
  45  content = str, isMeta=true     ← system-injected, NOT a human turn
  37  content = str, promptSource=system
  17  content = [text]
  13  content = str, suggestion_accepted
```

A direct port of `count_turns()` (`evt["type"] == "user.message"` → `evt["type"] ==
"user"`) would report **~10× the real turn count** and would spray tool output all over
search results and the fzf preview. Turn extraction has to be provider-specific and
filter on `isMeta` / `promptSource` / block type / `isSidechain`.

### Scale (this machine, today)

| | sessions | transcript bytes |
|---|---|---|
| Copilot | 163 | 231 MB |
| Claude Code | 23 (8 projects) | 38 MB |

A full pure-Python scan of the Copilot corpus takes **~0.3 s warm**. `du` reports 1.2 GB
for `session-state`, but 907 MB of that is one session's `files/` directory — the actual
searchable text is ~270 MB total. **Search is not currently a performance problem.**
Remember this when reading option C.

---

## 3. Alternatives

### A. Fork the tool — `claudepit`

Copy the repo, `s/copilot/claude/`, adjust the parser.

**Pros** — a day's work; zero regression risk to the working Copilot tool; each stays
simple and idiomatic to its backend.

**Cons** — every fix lands twice; two picker configs, two muscle memories, two installs;
and critically **it cannot do the thing you actually asked for** — one search across
*all* your sessions regardless of which agent produced them. Stats and prune fragment
the same way.

**Verdict:** rejected. It fails the stated requirement by construction.

---

### B. Provider adapters behind the existing `Session` model

Turn the implicit adapter into an explicit one.

```
cockpit/providers/__init__.py    registry, resolve(), all_providers()
cockpit/providers/base.py        Provider protocol + Capability flags
cockpit/providers/copilot.py     ← today's store.py, unchanged logic
cockpit/providers/claude.py      new
cockpit/store.py                 thin fan-out over enabled providers
```

```python
class Provider(Protocol):
    name: str                                  # "copilot" | "claude"
    capabilities: frozenset[Capability]        # RESUME|FORK|DELETE|BRANCH_META

    def discover(self, *, include_empty: bool, compute_disk: bool) -> Iterator[Session]
    def get(self, sid: str) -> Session | None
    def turns(self, sid: str) -> Iterator[Turn]   # ← the key addition
    def resume_argv(self, s: Session, cfg) -> list[str]
    def delete(self, sid: str) -> int
    def fork(self, sid: str, keep_turns: int | None) -> str
```

The one genuinely new abstraction is **`Turn`**:

```python
@dataclass
class Turn:
    role: Literal["user", "assistant"]
    text: str
    timestamp: str = ""
    kind: Literal["human", "tool", "meta", "thinking"] = "human"
    sidechain: bool = False
```

`search`, `preview`, `info`, and `count_turns` all become provider-agnostic the moment
they consume `Turn` instead of raw jsonl. That single change is what makes cross-agent
search fall out for free — and it's also what structurally prevents the tool_result bug
above, because the filtering decision lives in exactly one place per provider.

`Session` gains `provider: str` and everything else stays as-is.

**Pros** — smallest change that satisfies the requirement; commands need only cosmetic
edits (add a provider badge to the line format); genuinely extensible — Codex CLI,
Gemini CLI, Aider and Cursor all keep jsonl-ish local transcripts, each is then ~120
lines; capability flags let `fork` degrade honestly instead of crashing.

**Cons** — touches every command; needs answers for ID addressing and for verbs one
backend can't do (below); `fork` for Claude Code is copy-file + rewrite `sessionId` on
every record, which is unsupported-by-vendor territory.

---

### C. Normalize everything into a SQLite FTS5 index

An ingest step writes both stores into `~/.local/share/cockpit/index.db`; all commands
become SQL queries.

**Pros** — genuinely instant search with BM25 ranking and real snippet highlighting;
filters (`--repo`, `--cwd`, `--since`, `--role`) become trivial `WHERE` clauses;
`stats` becomes one aggregate query; scales indefinitely.

**Cons** — a permanent staleness question (index on every command? a daemon? mtime
watermarks?); a whole second failure mode ("why is this session missing"); duplicated
storage; and at 270 MB / 0.3 s scan speed **it is optimising a problem you do not have**.

**Verdict:** right answer eventually, wrong answer now. Design B so this can be dropped
in later as a *cache* behind `Provider.turns()`, and revisit when a cold scan crosses
~2 s.

---

### D. Shell out to ripgrep for the content search

Keep Python for metadata and formatting; let `rg --json` do the byte-pushing over both
trees, then map hit files back to sessions.

**Pros** — 10–50× faster than Python `json.loads` per line, and stays fast as history
grows; ~40 lines; `rg` is already installed here.

**Cons** — it matches *raw JSON*, so hits land inside escaped newlines, base64 image
blobs, tool_use parameters and thinking blocks. My measurement: `rg -l kubectl` over the
Copilot tree returns **91** files, the semantically-correct message-content scan returns
**52**. Nearly half are noise. Usable only as a *prefilter* — `rg -l` to pick candidate
sessions, then parse only those properly to extract and rank snippets. That two-stage
shape keeps precision and gets most of the speed. Adds a second external dependency
after fzf (make it optional, fall back to the Python path).

---

## 4. Recommendation

**Adopt B as the architecture. Implement search as D's two-stage prefilter (optional,
degrading to pure Python). Keep C on the shelf.**

Concretely: `rg -l --null <pattern>` over both roots to get candidate sessions in
milliseconds → `Provider.turns()` on just those → filter, rank, snippet. Correct
results, near-`rg` speed, and if `rg` is missing the same code path runs with the
candidate list set to "everything".

### Decisions worth making up front

**Addressing.** Both backends use bare UUIDs, so `cockpit info <ID>` is ambiguous in
principle. Accept a bare UUID and resolve across all enabled providers — a collision is
practically impossible, and if one occurs, error and ask. Also accept the explicit
`claude:<uuid>` / `copilot:<uuid>` form, and add `--provider/-p` to filter any listing
command. Do *not* force the prefix as the primary form; it wrecks the ergonomics of the
tool's best feature.

**Capability gaps.** Publish them rather than discovering them at runtime:

| verb | Copilot | Claude Code |
|---|---|---|
| list / info / search / stats | ✅ | ✅ |
| resume | `copilot --resume=<id>` | `claude --resume <id>` (from the session's cwd) |
| delete | `rmtree(dir)` | `unlink(file)` — plus dangling refs in `history.jsonl` and `file-history/` |
| prune "empty" | 0 turns | 0 *human* turns; also worth pruning sessions that are only `mode`/`permission-mode` records |
| fork | native-ish (existing code) | copy + rewrite `sessionId` on every record — unofficial, gate behind `--experimental` |
| branch metadata | `branch_of` in sidecar | no place to store it → cockpit-side sidecar in `~/.local/share/cockpit/` |

**Liveness.** Claude Code's `~/.claude/sessions/<pid>.json` is strictly better than
Copilot's lock files — it carries `status` (`busy`/`idle`), a friendly `name`, `cwd` and
`version`. Surface `status` in the picker for Claude sessions; leave Copilot's
`kill(pid, 0)` probe as-is.

**Metadata cost.** Copilot reads a 258-byte YAML per session; Claude Code needs the
jsonl opened to learn *anything*. Don't scan the whole file: `ai-title` / `last-prompt`
records are appended late, so **read the tail** (last ~64 KB) for title/preview/timestamp
and the head for `cwd`, and fall back to `mtime` for `updated_at` and the directory slug
for `cwd`. This keeps `cockpit list` instant. Turn *counts* need a full pass, so make
`compute_turns` opt-in the way `compute_disk` already is, or cache it keyed on
`(path, mtime, size)`.

**Config.** Rename toward providers, keeping the old key working for a release:

```toml
providers = ["copilot", "claude"]        # order = tie-break + display order
default_provider = "claude"              # for `fork` with no ID, etc.

[providers.copilot]
resume_args = ["--yolo"]                 # was: copilot_args

[providers.claude]
resume_args = []
state_dir = "~/.claude"                  # overridable for both
```

**Search UX once it spans agents.** The flags that start earning their keep:
`--provider/-p`, `--role user|assistant`, `--since 30d`, `--include-subagents` (Claude
Code's `isSidechain`; zero in my history today but the field exists and subagent use is
growing), and `-C/--context` for snippet width. Prefix each result line with a provider
badge — an unlabelled cross-agent result list is confusing.

### Phasing

1. **✅ Done — extract the provider layer, Copilot only.** Landed as the provider
   protocol + registry, the `Turn` abstraction, a `cockpit providers` command, and a
   47-test suite on synthetic fixtures. Two deviations from "behaviour-identical",
   both deliberate: turn counts dropped ~20% because skill/system-injected prompts are
   no longer counted as human turns (no session changed empty/non-empty status, so
   `prune`'s blast radius is unchanged), and `search` now excludes injected text by
   default behind `--include-meta`. See `docs/adding-a-provider.md`.
   Add `Turn` and make `search`/`preview`/`info` consume it. Fix the two leaks in
   `picker.py` (route delete and resume through the provider). Land tests here — the
   `tests/` directory is currently empty apart from `__init__.py`, and this is the step
   where a regression is invisible.
2. **✅ Done — add the Claude Code provider.** Classification rule, validated against
   every local transcript (versions 2.1.226–2.1.261): a `user` record is a human prompt
   **iff `promptSource` is `typed`, `queued` or `suggestion_accepted`**, with a
   conservative fallback for transcripts predating that field (it accepts nothing extra
   on current data). Everything else under `type: "user"` is tool output, a
   local-command caveat, a task notification, slash-command scaffolding, or a
   compaction preamble. Yields 102 prompts across 22 sessions; the 5 sessions it scores
   as empty were each verified to be someone opening Claude Code and typing `/exit`.

3. **✅ Done — cross-agent picker and search.** Provider badges appear only when more
   than one backend is live, `-p` filters every listing command, and bare uuids resolve
   across backends with `provider:id` as the tie-break.

4. **Write verbs for Claude Code** — ✅ delete and prune (delete also removes
   `file-history/<id>/`, which is session-scoped and would otherwise be orphaned;
   `history.jsonl` is left alone since it is shared global state that already carries
   dangling references). Fork remains **not offered**: Claude Code has no branch
   concept and no sidecar to record `branch_of`.
5. **✅ Done — optional `rg` prefilter.** Landed with a stricter gate than option D
   above envisaged. Profiling first showed where the time actually went: of a 1.2 s
   search, 0.58 s was *discovery* (metadata + turn counts for all 185 sessions) and
   0.52 s content scanning, with ripgrep itself only 0.04 s. So the candidate set is
   applied **before** discovery via `discover(only_ids=...)`, not as a post-filter —
   otherwise the win is ~1.1×. Measured: 12.7× for an absent term, 4.2× for a rare
   one, 1.1× for a term in half the corpus.

   The risk analysis inverted along the way. Option D worried about false *positives*,
   which are harmless — candidates are still parsed and filtered properly. The real
   hazard is a false **negative**: ripgrep matches raw JSON, where `…` is stored as
   `\u2026` (37 local files contain such escapes), so a naive probe would silently
   drop sessions that do contain the query. `safe_probe()` therefore only permits
   printable-ASCII literals without `"` or `\`, and refuses regexes (a pattern would
   anchor to a JSON record, not a message) and `--include-tools` (tool_use turn text
   is synthesized by cockpit, not read verbatim). Everything else falls back to the
   full scan. A differential suite asserts identical results either way.

### One thing I'd push back on

`fork` is the only command here that *writes into a vendor's private state format*. It
already resets `session.db`, rewind snapshots and checkpoints for Copilot — undocumented
surface that will break on a Copilot update. Replicating that for Claude Code doubles
that exposure. Keep fork Copilot-only until the read-side is solid, and when it does
land for Claude Code, make it loud that it's unsupported.

---

## 5. Summary

| | A: fork tool | **B: providers** | C: FTS index | D: ripgrep |
|---|---|---|---|---|
| cross-agent search | ❌ | ✅ | ✅ | ✅ |
| effort | low | medium | high | low |
| new failure modes | none | few | staleness | false positives |
| extensible to Codex/Gemini/Aider | ❌ | ✅ | ✅ | n/a |
| justified at today's scale | — | ✅ | ❌ | as prefilter |

**Recommendation: B, with D's prefilter inside `search`, and C deferred behind
`Provider.turns()` until a cold scan actually hurts.** The `Turn` abstraction is the
load-bearing piece — it is what makes search cross-agent, and it is what stops 2149
tool_results from being counted as conversation.
