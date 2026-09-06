# Adding an agent backend

cockpit talks to agent session stores through one interface. Adding an agent — codex,
pi, gemini, aider, anything with a local transcript on disk — means writing one module
in `cockpit/providers/` and registering it. No command, no formatter, and no test
outside that module should need to change.

## The contract

```python
# cockpit/providers/codex.py
from cockpit.providers import register
from cockpit.providers.base import Capability, Provider

@register
class CodexProvider(Provider):
    name = "codex"                          # config key + `codex:<id>` addresses
    label = "codex"                         # badge shown in listings
    binary = "codex"                        # executable used to resume
    default_state_dir = "~/.codex/sessions"
    capabilities = frozenset({Capability.RESUME, Capability.DELETE})

    def discover(self, *, include_empty=False, compute_disk=False): ...
    def get(self, session_id): ...
    def turns(self, session_id): ...
    def resume_argv(self, session): ...
    def delete(self, session_id): ...
```

Then add the import at the bottom of `cockpit/providers/__init__.py`:

```python
from cockpit.providers import codex as _codex  # noqa: E402,F401
```

That is the whole integration. `list`, `info`, `search`, `stats`, `prune` and the picker
pick it up automatically, and `cockpit providers` will show it.

## Getting `turns()` right

This is the part that actually takes thought; everything else is directory walking.

`turns()` yields `Turn(role, text, timestamp, kind, sidechain)`. The `kind` field is
what keeps the tool honest:

| kind | meaning |
|---|---|
| `message` | text a human or the agent actually said |
| `meta` | injected by the harness — skill bodies, system notices, instruction discovery |
| `tool` | tool calls and their output |
| `thinking` | extended reasoning blocks |

**Do not map every "user" record to a human turn.** Every agent transcript studied so far
mixes real prompts with injected and tool content under the same label:

- Copilot marks injected prompts with `data.source` of `skill-*`, `instruction-*` or
  `system`, and subagent traffic with an `agentId` on the envelope. Ignoring these
  inflated cockpit's turn counts by **1.20×**.
- Claude Code puts tool output in `type: "user"` records whose `message.content` is a
  list of `tool_result` blocks, and injected text behind `isMeta` / `promptSource`.
  The working rule, validated across every local transcript: a record is a human prompt
  **iff `promptSource` is `typed`, `queued` or `suggestion_accepted`**. One tool-heavy
  session has 7 real turns against 182 `user` records — a **26×** over-report if read
  naively.

Prefer an **allowlist** (what counts as a prompt) over a blocklist of things to skip:
new harness features add new kinds of injected records, and a blocklist silently
mis-counts them as conversation. Where an allowlist could under-count old transcripts,
add a narrow fallback and verify against real data that it accepts nothing extra —
`cockpit/providers/claude.py` does exactly this for transcripts predating
`promptSource`.

Classify in exactly one helper and have both `turns()` and any truncation logic call it.
`count_prompts()` is deliberately derived from `turns()` in the base class so a provider
cannot end up with two disagreeing definitions of a turn.

## Capabilities

Declare only what you can actually do. `Capability.FORK` in particular means writing into
a vendor's private state format; leaving it out gives a clean "not supported" message
instead of a crash, and the picker and `fork` command both check before acting. The
Claude Code provider omits it — there is no branch concept upstream and nowhere to
record a parent.

## Deleting

Sessions often own state outside the transcript. Claude Code keeps edit snapshots in
`~/.claude/file-history/<session-id>/`, which the provider removes alongside the
transcript and counts toward `disk_bytes` — otherwise `prune` orphans data and
under-reports what it freed. Leave *shared* state alone: `~/.claude/history.jsonl` is
global and already carries dangling references from Claude Code's own cleanup.

## Configuration

Users select and configure backends in `~/.config/cockpit/config.toml`:

```toml
providers = ["copilot", "codex"]     # also sets display order

[providers.codex]
resume_args = []
state_dir = "~/.codex/sessions"      # override the default location
enabled = true
```

`state_dir` is passed in as `ProviderSettings.state_dir` and resolved for you into
`self.state_dir` — always read that rather than `default_state_dir`, so tests and user
overrides work.

## Testing

`tests/conftest.py` builds synthetic session directories; tests never touch a real store.
Add an equivalent fixture writer for the new layout and cover, at minimum:

- a human prompt and an agent reply become `message` turns
- injected/tool records do **not** count toward `count_prompts()`
- subagent records are flagged `sidechain`
- malformed and empty records are skipped rather than raising
- `discover()` on a missing state directory yields nothing

The `ReadOnly` provider in `tests/test_fork.py` shows the minimum viable subclass if you
just need a stub.
