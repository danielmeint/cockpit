# cockpit

Manage, search, and clean up local coding-agent sessions.

Works across [GitHub Copilot CLI](https://github.com/features/copilot/cli),
[Claude Code](https://claude.com/claude-code), Antigravity CLI, and OpenAI Codex — one
list, one search, one set of commands. Supports multiple named profiles (e.g.
`claude-personal` / `claude-work`, `agy-personal` / `agy-work`) and named scopes
(`-s personal`, `-s work`). Other agents slot in behind the same interface
(see [docs/adding-a-provider.md](docs/adding-a-provider.md)).

## Prerequisites

- Python ≥ 3.11
- [fzf](https://github.com/junegunn/fzf) (for the interactive picker)
- [ripgrep](https://github.com/BurntSushi/ripgrep) (optional; speeds up `search`)

## Install

```bash
# From GitHub (recommended)
pipx install git+https://github.com/danielmeint/cockpit.git

# Or for development
git clone https://github.com/danielmeint/cockpit.git
cd cockpit
pip install -e ".[dev]"
```

## Usage

```bash
cockpit                     # interactive fzf picker (press ctrl-s for live content search)
cockpit -s personal         # picker limited to a configured scope
cockpit search --live       # start directly in live FTS5 content search
cockpit list                # plain-text list with turn counts
cockpit list --size         # include disk usage per session
cockpit info <ID>           # detailed session view
cockpit fork [ID]           # fork/branch a session
cockpit fork -n 5           # fork, keeping only last 5 turns
cockpit prune               # delete empty sessions (interactive)
cockpit prune --dry-run     # show what would be deleted
cockpit search <QUERY>      # full-text search across sessions (--fts, --pick, --live)
cockpit index               # sync & inspect the local SQLite FTS5 index
cockpit stats               # aggregate statistics
cockpit providers           # show which agent backends and scopes were found
```

Sessions are addressed by bare id (`cockpit info 0df58cac-…`) or, when two backends
could hold the same id, by qualified id (`cockpit info copilot:0df58cac-…`). Every
listing command takes `-p/--provider` to narrow to one backend.

### Search

```bash
cockpit search "flaky test" -i           # case-insensitive
cockpit search "Techniker" -i -s personal --pick  # search scope & pick to resume
cockpit search 'TODO\(\w+\)' -e          # regular expression
cockpit search deploy --role user        # only what you typed
cockpit search deploy --repo myapp       # filter by repository
cockpit search deploy -p claude-personal # only one backend/profile
cockpit search deploy -C 120             # wider snippets
```

By default search covers real conversation only: what you typed and what the agent
replied. Tool output, harness-injected text and subagent transcripts match far more
often than they help, so each is opt-in:

| Flag | Adds | Tag |
|---|---|---|
| *(default)* | your prompts and the agent's replies | `[user]` `[assistant]` |
| `--include-meta` | skill bodies, system notices, slash-command scaffolding | `[user~]` |
| `--include-tools` | tool calls and their output | `[user^]` `[assistant^]` |
| `--include-thinking` | extended reasoning blocks | `[assistant?]` |
| `--include-subagents` | anything produced by a subagent | trailing `*` |

For one Copilot query this is the difference between 24 sessions of real conversation
and 52 where most matches sit inside skill instructions.

When ripgrep is installed, search uses it to narrow candidates before parsing anything
— roughly 4× faster for a rare term and 13× for one that appears nowhere. It is only
used when the query is guaranteed to appear byte-for-byte in the stored JSON, because
text there is escaped (`…` is written `\u2026`, quotes and backslashes are escaped).
Anything else — a regex, non-ASCII, quotes, backslashes, `--include-tools` — silently
falls back to a full scan, so results never depend on whether ripgrep is present.
`--no-prefilter` forces the full scan.

## Picker keybindings

| Key      | Action                                          |
|----------|-------------------------------------------------|
| `enter`  | Resume selected session                         |
| `ctrl-s` | Toggle between session list and live FTS5 search |
| `ctrl-g` | Cycle configured scopes (`all → personal → …`)  |
| `ctrl-y` | Copy session ID to clipboard                    |
| `ctrl-d` | Delete session + refresh list                   |
| `ctrl-f` | Fork session                                    |
| `ctrl-r` | Refresh list                                    |

## Configuration

Optional config file at `~/.config/cockpit/config.toml`:

```toml
providers = ["copilot", "claude"]   # which backends to use, in display order

[providers.copilot]
resume_args = ["--yolo"]            # extra args passed when resuming
state_dir = "~/.copilot/session-state"

[providers.claude]
enabled = true
state_dir = "~/.claude"
```

With no config file, every backend found on the machine is used.

The older top-level `copilot_args = [...]` key still works.

## Backends

| | Copilot CLI | Claude Code |
|---|---|---|
| store | `~/.copilot/session-state/<id>/` | `~/.claude/projects/<cwd-slug>/<id>.jsonl` |
| list / info / search / stats | ✅ | ✅ |
| resume | ✅ | ✅ |
| delete / prune | ✅ | ✅ (also drops `file-history/<id>/`) |
| fork | ✅ | ✗ — no branch concept upstream |

`cockpit providers` shows what was found on your machine.

## Turn counts

A "turn" is a message *you typed*. Agent transcripts file a lot more than that under
the same record type — tool output, skill bodies, system notices, slash-command
scaffolding, subagent traffic — so cockpit's counts run lower than a raw record count.
On this author's history that is ~20% lower for Copilot, and up to 26× lower for a
tool-heavy Claude Code session (7 real turns against 182 `user` records).
`fork -n N` keeps the same N that `list` displays.

## Example output

```
$ cockpit list -n 5
● 2026-05-13 06:32    [5↻]  Refactor Auth Module  │  ~/projects/myapp
● 2026-05-13 06:30   [20↻]  Debug Flaky Tests  │  ~/projects/myapp
  2026-05-12 15:22   [14↻]  Plan API Redesign  │  ~/projects/api
  2026-05-12 14:31   [35↻]  Migrate Database Schema  │  ~/projects/api
  2026-05-12 09:02   [18↻]  Review PR #42  │  ~/projects/myapp

$ cockpit providers
  ●  claude     delete,resume          ~/.claude
  ●  copilot    delete,fork,resume     ~/.copilot/session-state
```

## Development

```bash
pytest          # test suite (synthetic fixtures; never touches your real sessions)
ruff check .
```

## License

[MIT](LICENSE)
