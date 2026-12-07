# Claude Code Subagent Plugin (`agy-claudecode-subagent`)

Antigravity plugin that bridges **Google Antigravity** with **Claude Code** (`claude -p`) over a zero-dependency stdio MCP server, allowing Antigravity to spawn, parallelize, and resume Claude Code subagents.

## Features

- **Async & parallel subagents**: Combine Antigravity's `define_subagent` / `invoke_subagent` with `claude_spawn` so multiple Claude Code workers run concurrently in the background.
- **Role presets**:
  - `researcher` — Read-only (`Read,Grep,Glob`; `Edit,Write` disallowed)
  - `reviewer` — Adversarial review (`Read,Grep,Glob` + read-only `git diff`/`log`/`status`/`show`; `Edit,Write` disallowed)
  - `coder` — Implementation (`--permission-mode acceptEdits` + scoped test runners like `pytest`, `npm test`, `cargo test`, `go test`)
  - `autonomous` — Full `Read,Edit,Write,Grep,Glob,Bash` with `acceptEdits` (pair with `worktree: true`)
- **Multi-turn session resumption**: Every `claude_spawn` returns a `session_id` that can be resumed via `claude_message` (`--resume <session_id>`), preserving full conversation history, working directory, and role permissions.
- **Git worktree isolation**: Pass `worktree: true` (or a branch/worktree name) to isolate parallel Claude workers with `claude --worktree`.
- **No artificial timeouts**: `mcp_config.json` sets `"timeoutSeconds": -1`, and `server.py` defaults `timeout_seconds=0` and `max_turns=0` (unlimited unless explicitly overridden).
- **Auto-discovery**: Finds `claude` on `PATH`, via `CLAUDE_BIN`, common install directories, or macOS Claude Desktop's bundled CLI (`~/Library/Application Support/Claude/claude-code/...`).

## Installation

1. Clone into your Antigravity global plugins directory:
   ```bash
   git clone https://github.com/kailashrs/agy-claudecode-subagent.git ~/.gemini/config/plugins/claude-subagent
   ```
2. Ensure Claude Code CLI is installed (or installed via Claude Desktop on macOS) and authenticated:
   ```bash
   claude auth login
   # or set ANTHROPIC_API_KEY in mcp_config.json env
   ```
3. (Optional) If `claude` is in a custom location, add `"env": { "CLAUDE_BIN": "/path/to/claude" }` inside `mcp_config.json`.

## MCP Tools

- `claude_spawn(task, cwd, role="reviewer", worktree=False, model=None, max_turns=0, bare=False, timeout_seconds=0)`
- `claude_message(session_id, message, cwd=None, role=None, max_turns=0, timeout_seconds=0)`
- `claude_list_sessions(limit=20)`
- `claude_health()`

## Tests

```bash
python3 -m unittest discover -s . -p "test_*.py" -v
```
