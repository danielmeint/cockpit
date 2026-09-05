# cockpit

Manage, search, and clean up local coding-agent sessions.

Today it drives [GitHub Copilot CLI](https://github.com/features/copilot/cli); the
backend is pluggable, so Claude Code, Codex and others slot in behind the same commands
(see [docs/adding-a-provider.md](docs/adding-a-provider.md)).

## Prerequisites

- Python ≥ 3.11
- [fzf](https://github.com/junegunn/fzf) (for the interactive picker)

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
cockpit                  # interactive fzf picker (default)
cockpit list             # plain-text list with turn counts
cockpit list --size      # include disk usage per session
cockpit info <ID>        # detailed session view
cockpit fork [ID]        # fork/branch a session
cockpit fork -n 5        # fork, keeping only last 5 turns
cockpit prune            # delete empty sessions (interactive)
cockpit prune --dry-run  # show what would be deleted
cockpit search <QUERY>   # full-text search across sessions
cockpit stats            # aggregate statistics
cockpit providers        # show which agent backends were found
```

Sessions are addressed by bare id (`cockpit info 0df58cac-…`) or, when two backends
could hold the same id, by qualified id (`cockpit info copilot:0df58cac-…`). Every
listing command takes `-p/--provider` to narrow to one backend.

### Search

```bash
cockpit search "flaky test" -i        # case-insensitive
cockpit search 'TODO\(\w+\)' -e       # regular expression
cockpit search deploy --role user     # only what you typed
cockpit search deploy --repo myapp    # filter by repository
cockpit search deploy --include-meta  # also search injected skill/system text
cockpit search deploy -C 120          # wider snippets
```

By default search covers real conversation only. Harness-injected text (skill bodies,
system notices) and subagent transcripts are excluded — they match far more often than
they help — and are reachable with `--include-meta` and `--include-subagents`. Matches
in those categories are tagged `[user~]` and `[user*]` respectively.

## Picker keybindings

| Key      | Action                        |
|----------|-------------------------------|
| `enter`  | Resume selected session       |
| `ctrl-y` | Copy session ID to clipboard  |
| `ctrl-d` | Delete session + refresh list |
| `ctrl-f` | Fork session                  |
| `ctrl-r` | Refresh list                  |

## Configuration

Optional config file at `~/.config/cockpit/config.toml`:

```toml
providers = ["copilot"]        # which backends to use, in display order

[providers.copilot]
resume_args = ["--yolo"]       # extra args passed when resuming
state_dir = "~/.copilot/session-state"
```

The older top-level `copilot_args = [...]` key still works.

## Turn counts

A "turn" is a message *you typed*. Agent transcripts also carry harness-injected
prompts (skill bodies, system notices) and subagent traffic under the same record type;
cockpit filters those out, so its counts run lower than a raw record count — about 20%
lower for Copilot histories. `fork -n N` keeps the same N that `list` displays.

## Example output

```
$ cockpit list -n 5
● 2026-05-13 06:32    [5↻]  Refactor Auth Module  │  ~/projects/myapp
● 2026-05-13 06:30   [20↻]  Debug Flaky Tests  │  ~/projects/myapp
  2026-05-12 15:22   [14↻]  Plan API Redesign  │  ~/projects/api
  2026-05-12 14:31   [35↻]  Migrate Database Schema  │  ~/projects/api
  2026-05-12 09:02   [18↻]  Review PR #42  │  ~/projects/myapp

$ cockpit providers
  ●  copilot    delete,fork,resume     ~/.copilot/session-state
```

## Development

```bash
pytest          # test suite (synthetic fixtures; never touches your real sessions)
ruff check .
```

## License

[MIT](LICENSE)
