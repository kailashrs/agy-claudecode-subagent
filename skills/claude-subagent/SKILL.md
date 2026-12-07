---
name: claude-subagent
description: >-
  Delegate coding, debugging, research, or adversarial review tasks to Claude Code
  as an asynchronous, multi-turn subagent via the `claude-subagent` MCP server.
  Use whenever the user asks to invoke Claude Code, spawn a Claude subagent, or
  get a Claude adversarial review / second opinion.
---

# Claude Code Subagent Orchestration

Use the `claude-subagent` MCP server (`claude_spawn`, `claude_message`,
`claude_list_sessions`, `claude_health`) wrapped inside Antigravity subagents
(`define_subagent` + `invoke_subagent`) so Claude Code runs asynchronously in the
background without blocking the main conversation.

## Role Presets

Choose the tightest preset that fits the task:

| `role` | Use Case | Permissions & Isolation |
| :--- | :--- | :--- |
| `researcher` | Trace architecture, inspect files, answer codebase questions | Read-only (`Read,Grep,Glob`; `Edit,Write` disallowed) |
| `reviewer` | Adversarial code/plan review, bug & security audit | Read-only + git inspection (`Bash(git diff*)`, `Bash(git log*)`, `Bash(git status)`, `Bash(git show*)`; `Edit,Write` disallowed) |
| `coder` | Implement changes, fix bugs, run unit tests | `acceptEdits` + scoped test runners (`pytest`, `npm test`, `cargo test`, `go test`, etc.) |
| `autonomous` | Complex tasks needing arbitrary build/CLI commands | `acceptEdits` + full `Bash` — **always set `worktree: true`** (or a branch name) |

## Asynchronous & Parallel Workflow

1. **Define the proxy subagent once per session** (unless `claude-worker` is already available):
   Call `define_subagent` with:
   - `Name`: `"claude-worker"`
   - `EnableMCPTools`: `true`
   - `EnableWriteTools`: `false` (Claude handles edits/tests via MCP; keep `true` only if the proxy also needs local git worktree inspection)
   - `SystemPrompt`: Instruct the proxy to:
     1. Call `claude_spawn` via `call_mcp_tool` (`ServerName: "claude-subagent_claude-subagent"`, `ToolName: "claude_spawn"`—or match the active server name in `<mcp_servers>`) using the requested `cwd`, `role`, `worktree`, and `task`.
     2. Return `session_id`, `role`, `worktree`, and a faithful summary of Claude's `output` (do not drop file paths, line numbers, or errors).
     3. On any follow-up message from the parent agent, call `claude_message` with that `session_id` to continue the same Claude Code session (`--resume`).
2. **Launch concurrently with `invoke_subagent`**:
   - Launch one `invoke_subagent` per independent task (e.g., one `coder` in `worktree: true` and one `reviewer` on the design/diff).
   - After launching, stop calling tools (or continue unrelated work); Antigravity wakes up automatically when each subagent finishes.
3. **Multi-turn follow-ups & adversarial back-and-forth**:
   - Use `send_message` to the existing `claude-worker` conversation ID to ask Claude follow-ups, challenge its review findings, or ask it to fix an issue it introduced.
   - Alternatively, call `claude_message` directly with the saved `session_id`.
4. **Verify & land work**:
   - Never accept `reviewer` or `coder` claims blindly: inspect modified files/worktrees and run final verification in the main workspace before merging or reporting success.
   - If `claude_health` or `claude_spawn` reports `claude` CLI is missing, tell the user how to install/authenticate it or set `CLAUDE_BIN` in `mcp_config.json`.
