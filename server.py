#!/usr/bin/env python3
"""Stdio MCP server exposing Claude Code as resumable, role-scoped subagents."""

from __future__ import annotations

import glob
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

SERVER_NAME = "claude-subagent"
SERVER_VERSION = "1.0.0"
DEFAULT_PROTOCOL_VERSION = "2024-11-05"
MAX_STORED_SESSIONS = 100
SESSIONS_PATH = Path(__file__).resolve().parent / ".sessions.json"

ROLE_PRESETS: dict[str, dict[str, Any]] = {
    "researcher": {
        "description": "Read-only codebase exploration and architecture tracing.",
        "allowed_tools": "Read,Grep,Glob",
        "disallowed_tools": "Edit,Write",
        "permission_mode": None,
        "preamble": (
            "[ROLE: CODEBASE RESEARCHER]\n"
            "Explore the codebase read-only. Cite exact file paths, symbol names, "
            "and line numbers for everything you observe. Do not speculate."
        ),
    },
    "reviewer": {
        "description": "Read-only adversarial reviewer for diffs, plans, and code.",
        "allowed_tools": "Read,Grep,Glob,Bash(git diff*),Bash(git log*),Bash(git status),Bash(git show*)",
        "disallowed_tools": "Edit,Write",
        "permission_mode": None,
        "preamble": (
            "[ROLE: ADVERSARIAL REVIEWER]\n"
            "Critically audit the target for bugs, race conditions, security flaws, "
            "edge cases, and hidden assumptions. Do not give generic praise. "
            "Cite exact file paths and line numbers for every finding, ranked by severity."
        ),
    },
    "coder": {
        "description": "Implementation and debugging agent with edit access and scoped test commands.",
        "allowed_tools": (
            "Read,Edit,Write,Grep,Glob,"
            "Bash(git status),Bash(git diff*),Bash(git log*),"
            "Bash(npm test*),Bash(pnpm test*),Bash(yarn test*),"
            "Bash(pytest*),Bash(uv run pytest*),Bash(python3 -m unittest*),"
            "Bash(cargo test*),Bash(go test*),Bash(make test*)"
        ),
        "disallowed_tools": None,
        "permission_mode": "acceptEdits",
        "preamble": (
            "[ROLE: IMPLEMENTATION SUBAGENT]\n"
            "Implement the requested changes cleanly, run relevant tests to verify, "
            "and report modified files, test results, and any remaining caveats."
        ),
    },
    "autonomous": {
        "description": "Full-access subagent (Read/Edit/Write/Bash). Pair with worktree=true.",
        "allowed_tools": "Read,Edit,Write,Grep,Glob,Bash",
        "disallowed_tools": None,
        "permission_mode": "acceptEdits",
        "preamble": (
            "[ROLE: AUTONOMOUS SUBAGENT]\n"
            "Complete the task end-to-end, verify with builds/tests, and report "
            "exact files changed and command outcomes."
        ),
    },
}


def _version_key(path: Path) -> tuple[tuple[int, ...], float]:
    """Extract numeric version tuple (e.g. .../claude-code/2.1.330/...) and mtime for sorting."""
    for part in path.parts:
        if all(seg.isdigit() for seg in part.split(".")) and "." in part:
            return (tuple(int(seg) for seg in part.split(".")), path.stat().st_mtime)
    return ((0,), path.stat().st_mtime)


def find_claude_binary() -> str | None:
    """Locate the native Claude Code CLI binary (including Claude Desktop's bundled CLI)."""
    env_bin = os.environ.get("CLAUDE_BIN")
    if env_bin and os.path.isfile(env_bin) and os.access(env_bin, os.X_OK):
        return env_bin

    on_path = shutil.which("claude")
    if on_path:
        return on_path

    home = Path.home()
    candidates: list[Path] = [
        home / ".local" / "bin" / "claude",
        home / ".claude" / "local" / "claude",
        Path("/opt/homebrew/bin/claude"),
        Path("/usr/local/bin/claude"),
        home / ".npm-global" / "bin" / "claude",
        home / ".bun" / "bin" / "claude",
    ]
    for pattern in (str(home / ".nvm" / "versions" / "node" / "*" / "bin" / "claude"),):
        candidates.extend(Path(p) for p in sorted(glob.glob(pattern), reverse=True))

    # Claude Desktop (macOS) bundles native arm64/x64 Claude Code under Application Support
    desktop_pattern = str(
        home
        / "Library"
        / "Application Support"
        / "Claude"
        / "claude-code"
        / "*"
        / "*"
        / "claude.app"
        / "Contents"
        / "MacOS"
        / "claude"
    )
    desktop_bins = [
        Path(p) for p in glob.glob(desktop_pattern) if os.path.isfile(p) and os.access(p, os.X_OK)
    ]
    desktop_bins.sort(key=_version_key, reverse=True)
    candidates.extend(desktop_bins)

    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def load_sessions() -> dict[str, dict[str, Any]]:
    if not SESSIONS_PATH.exists():
        return {}
    try:
        data = json.loads(SESSIONS_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_sessions(sessions: dict[str, dict[str, Any]]) -> None:
    if len(sessions) > MAX_STORED_SESSIONS:
        ordered = sorted(
            sessions.items(),
            key=lambda kv: kv[1].get("updated_at", kv[1].get("created_at", 0)),
            reverse=True,
        )[:MAX_STORED_SESSIONS]
        sessions = dict(ordered)
    SESSIONS_PATH.write_text(json.dumps(sessions, indent=2), encoding="utf-8")


def record_session(session_id: str, meta: dict[str, Any]) -> None:
    sessions = load_sessions()
    existing = sessions.get(session_id, {})
    existing.update(meta)
    sessions[session_id] = existing
    save_sessions(sessions)


def build_claude_args(
    claude_bin: str,
    session_id: str,
    role: str,
    resume: bool = False,
    worktree: bool | str = False,
    model: str | None = None,
    max_turns: int = 0,
    bare: bool = False,
) -> list[str]:
    preset = ROLE_PRESETS[role]
    cmd = [claude_bin, "-p"]

    if resume:
        cmd.extend(["--resume", session_id])
    else:
        cmd.extend(["--session-id", session_id])

    cmd.extend(["--output-format", "json"])
    if max_turns and max_turns > 0:
        cmd.extend(["--max-turns", str(max_turns)])

    if preset["permission_mode"]:
        cmd.extend(["--permission-mode", preset["permission_mode"]])
    if preset["allowed_tools"]:
        cmd.extend(["--allowedTools", preset["allowed_tools"]])
    if preset["disallowed_tools"]:
        cmd.extend(["--disallowedTools", preset["disallowed_tools"]])

    if not resume and worktree:
        if isinstance(worktree, str) and worktree.strip():
            cmd.extend(["--worktree", worktree.strip()])
        else:
            cmd.append("--worktree")

    if model:
        cmd.extend(["--model", model])
    if bare:
        cmd.append("--bare")

    return cmd


def parse_claude_json_output(raw_stdout: str) -> dict[str, Any]:
    text = raw_stdout.strip()
    if not text:
        return {"result": ""}
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    return {"result": text}


def run_claude_subprocess(
    cmd: list[str],
    prompt: str,
    cwd: str,
    timeout_seconds: int | None,
) -> tuple[int, dict[str, Any], str]:
    effective_timeout = timeout_seconds if (timeout_seconds and timeout_seconds > 0) else None
    proc = subprocess.run(
        cmd,
        input=prompt,
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=effective_timeout,
    )
    parsed = parse_claude_json_output(proc.stdout)
    return proc.returncode, parsed, proc.stderr.strip()


def missing_claude_error() -> str:
    return (
        "Claude Code CLI (`claude`) was not found on PATH or standard install locations "
        "(~/.local/bin/claude, /opt/homebrew/bin/claude, /usr/local/bin/claude, ~/.nvm/...).\n"
        "Install it with one of:\n"
        "  - curl -fsSL https://claude.ai/install.sh | bash\n"
        "  - npm install -g @anthropic-ai/claude-code\n"
        "  - brew install --cask claude-code\n"
        "Then authenticate (`claude` / `claude auth login` or set ANTHROPIC_API_KEY). "
        "You can also set CLAUDE_BIN in mcp_config.json env if installed in a custom path."
    )


def handle_claude_health(_args: dict[str, Any]) -> dict[str, Any]:
    claude_bin = find_claude_binary()
    if not claude_bin:
        return {"ok": False, "error": missing_claude_error()}

    try:
        ver_res = subprocess.run(
            [claude_bin, "--version"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if ver_res.returncode != 0:
            return {
                "ok": False,
                "claude_bin": claude_bin,
                "error": (ver_res.stderr or ver_res.stdout).strip() or "Failed to run claude --version",
            }

        auth_res = subprocess.run(
            [claude_bin, "auth", "status"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        auth_info: dict[str, Any] = {}
        try:
            parsed_auth = json.loads((auth_res.stdout or "").strip())
            if isinstance(parsed_auth, dict):
                auth_info = parsed_auth
        except json.JSONDecodeError:
            pass

        logged_in = auth_info.get("loggedIn")
        result: dict[str, Any] = {
            "ok": logged_in is not False,
            "claude_bin": claude_bin,
            "version": (ver_res.stdout or ver_res.stderr).strip(),
            "roles": list(ROLE_PRESETS.keys()),
        }
        if auth_info:
            result["loggedIn"] = logged_in
            result["authMethod"] = auth_info.get("authMethod")
        if logged_in is False:
            result["error"] = (
                f'Claude Code CLI is not logged in. Run `"{claude_bin}" auth login` '
                "or set ANTHROPIC_API_KEY in mcp_config.json env."
            )
        return result
    except Exception as exc:
        return {"ok": False, "claude_bin": claude_bin, "error": str(exc)}


def handle_claude_spawn(args: dict[str, Any]) -> dict[str, Any]:
    task = (args.get("task") or "").strip()
    cwd = (args.get("cwd") or "").strip()
    role = (args.get("role") or "reviewer").strip()
    worktree = args.get("worktree", False)
    model = args.get("model")
    max_turns = int(args.get("max_turns") or 0)
    bare = bool(args.get("bare", False))
    timeout_seconds = int(args.get("timeout_seconds") or 0)

    if not task:
        raise ValueError("`task` must be a non-empty string.")
    if not cwd or not os.path.isdir(cwd):
        raise ValueError(f"`cwd` must be an existing directory: {cwd!r}")
    if role not in ROLE_PRESETS:
        raise ValueError(f"Unknown role {role!r}. Valid roles: {', '.join(ROLE_PRESETS)}")

    claude_bin = find_claude_binary()
    if not claude_bin:
        return {"ok": False, "error": missing_claude_error()}

    session_id = str(uuid.uuid4())
    prompt = f"{ROLE_PRESETS[role]['preamble']}\n\n{task}"
    cmd = build_claude_args(
        claude_bin=claude_bin,
        session_id=session_id,
        role=role,
        resume=False,
        worktree=worktree,
        model=model,
        max_turns=max_turns,
        bare=bare,
    )

    now = time.time()
    returncode, parsed, stderr = run_claude_subprocess(
        cmd, prompt=prompt, cwd=cwd, timeout_seconds=timeout_seconds
    )
    returned_sid = parsed.get("session_id") or session_id

    record_session(
        returned_sid,
        {
            "session_id": returned_sid,
            "cwd": cwd,
            "role": role,
            "worktree": worktree,
            "model": model,
            "task_preview": task[:160],
            "created_at": now,
            "updated_at": now,
            "turns": 1,
        },
    )

    payload: dict[str, Any] = {
        "ok": returncode == 0 and not parsed.get("is_error", False),
        "session_id": returned_sid,
        "role": role,
        "cwd": cwd,
        "worktree": worktree,
        "exit_code": returncode,
        "output": parsed.get("result", ""),
    }
    for key in ("num_turns", "duration_ms", "total_cost_usd"):
        if key in parsed:
            payload[key] = parsed[key]
    if stderr and returncode != 0:
        payload["stderr"] = stderr
    return payload


def handle_claude_message(args: dict[str, Any]) -> dict[str, Any]:
    session_id = (args.get("session_id") or "").strip()
    message = (args.get("message") or "").strip()
    max_turns = int(args.get("max_turns") or 0)
    timeout_seconds = int(args.get("timeout_seconds") or 0)

    if not session_id:
        raise ValueError("`session_id` is required.")
    if not message:
        raise ValueError("`message` must be a non-empty string.")

    sessions = load_sessions()
    stored = sessions.get(session_id, {})
    cwd = (args.get("cwd") or stored.get("cwd") or "").strip()
    role = (args.get("role") or stored.get("role") or "reviewer").strip()
    model = args.get("model") or stored.get("model")

    if not cwd or not os.path.isdir(cwd):
        raise ValueError(f"`cwd` must be an existing directory (or known from session): {cwd!r}")
    if role not in ROLE_PRESETS:
        raise ValueError(f"Unknown role {role!r}. Valid roles: {', '.join(ROLE_PRESETS)}")

    claude_bin = find_claude_binary()
    if not claude_bin:
        return {"ok": False, "error": missing_claude_error()}

    cmd = build_claude_args(
        claude_bin=claude_bin,
        session_id=session_id,
        role=role,
        resume=True,
        model=model,
        max_turns=max_turns,
    )

    returncode, parsed, stderr = run_claude_subprocess(
        cmd, prompt=message, cwd=cwd, timeout_seconds=timeout_seconds
    )
    returned_sid = parsed.get("session_id") or session_id

    record_session(
        returned_sid,
        {
            "session_id": returned_sid,
            "cwd": cwd,
            "role": role,
            "model": model,
            "updated_at": time.time(),
            "turns": int(stored.get("turns", 1)) + 1,
        },
    )

    payload: dict[str, Any] = {
        "ok": returncode == 0 and not parsed.get("is_error", False),
        "session_id": returned_sid,
        "role": role,
        "cwd": cwd,
        "exit_code": returncode,
        "output": parsed.get("result", ""),
    }
    for key in ("num_turns", "duration_ms", "total_cost_usd"):
        if key in parsed:
            payload[key] = parsed[key]
    if stderr and returncode != 0:
        payload["stderr"] = stderr
    return payload


def handle_claude_list_sessions(args: dict[str, Any]) -> dict[str, Any]:
    limit = int(args.get("limit", 20))
    sessions = list(load_sessions().values())
    sessions.sort(key=lambda s: s.get("updated_at", s.get("created_at", 0)), reverse=True)
    return {"sessions": sessions[:limit], "total": len(sessions)}


TOOLS: list[dict[str, Any]] = [
    {
        "name": "claude_spawn",
        "description": (
            "Spawn a new Claude Code subagent session headlessly (`claude -p`) with a role preset "
            "('researcher', 'reviewer', 'coder', 'autonomous') and optional git worktree isolation. "
            "Returns a `session_id` you can pass to `claude_message` for multi-turn follow-ups."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task": {
                    "type": "string",
                    "description": "Clear assignment, context, and expected output for the Claude subagent.",
                },
                "cwd": {
                    "type": "string",
                    "description": "Absolute path to the repository or working directory.",
                },
                "role": {
                    "type": "string",
                    "enum": list(ROLE_PRESETS.keys()),
                    "default": "reviewer",
                    "description": (
                        "Permission & persona preset: researcher (read-only), reviewer (read-only + git diff/log), "
                        "coder (acceptEdits + test runners), autonomous (acceptEdits + full Bash)."
                    ),
                },
                "worktree": {
                    "type": ["boolean", "string"],
                    "default": False,
                    "description": "Pass true (or a branch/worktree name string) to isolate Claude in `claude --worktree`.",
                },
                "model": {
                    "type": "string",
                    "description": "Optional Claude model alias or name (e.g. 'sonnet', 'opus', 'haiku').",
                },
                "max_turns": {
                    "type": "integer",
                    "default": 0,
                    "description": "Maximum agentic turns for this call (0 = unlimited).",
                },
                "bare": {
                    "type": "boolean",
                    "default": False,
                    "description": "Skip local project hooks and ambient MCP servers (`--bare`).",
                },
                "timeout_seconds": {
                    "type": "integer",
                    "default": 0,
                    "description": "Subprocess timeout in seconds (0 = no timeout).",
                },
            },
            "required": ["task", "cwd"],
        },
    },
    {
        "name": "claude_message",
        "description": (
            "Send a follow-up message to an existing Claude Code subagent session (`--resume <session_id>`), "
            "preserving its full conversation context and role permissions."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "Session UUID returned by `claude_spawn`.",
                },
                "message": {
                    "type": "string",
                    "description": "Follow-up task, critique, or question.",
                },
                "cwd": {
                    "type": "string",
                    "description": "Working directory (optional if recorded from `claude_spawn`).",
                },
                "role": {
                    "type": "string",
                    "enum": list(ROLE_PRESETS.keys()),
                    "description": "Optional role override (defaults to the session's original role).",
                },
                "max_turns": {
                    "type": "integer",
                    "default": 0,
                    "description": "Maximum agentic turns for this follow-up (0 = unlimited).",
                },
                "timeout_seconds": {
                    "type": "integer",
                    "default": 0,
                    "description": "Subprocess timeout in seconds (0 = no timeout).",
                },
            },
            "required": ["session_id", "message"],
        },
    },
    {
        "name": "claude_list_sessions",
        "description": "List recent Claude Code subagent sessions spawned through this MCP server.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "default": 20,
                    "description": "Maximum number of recent sessions to return.",
                }
            },
        },
    },
    {
        "name": "claude_health",
        "description": "Verify that the `claude` CLI binary is installed, executable, and check its version.",
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
]

TOOL_HANDLERS = {
    "claude_spawn": handle_claude_spawn,
    "claude_message": handle_claude_message,
    "claude_list_sessions": handle_claude_list_sessions,
    "claude_health": handle_claude_health,
}


def process_request(msg: dict[str, Any]) -> dict[str, Any] | None:
    """Process one JSON-RPC 2.0 request/notification. Returns None for notifications."""
    msg_id = msg.get("id")
    method = msg.get("method", "")
    params = msg.get("params") or {}

    if msg_id is None:
        # Notification (e.g. notifications/initialized, notifications/cancelled)
        return None

    try:
        if method == "initialize":
            client_version = params.get("protocolVersion") or DEFAULT_PROTOCOL_VERSION
            result = {
                "protocolVersion": client_version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            tool_name = params.get("name", "")
            tool_args = params.get("arguments") or {}
            handler = TOOL_HANDLERS.get(tool_name)
            if handler is None:
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "error": {"code": -32601, "message": f"Unknown tool: {tool_name}"},
                }
            try:
                data = handler(tool_args)
                is_error = isinstance(data, dict) and data.get("ok") is False
                result = {
                    "content": [{"type": "text", "text": json.dumps(data, indent=2)}],
                    "isError": is_error,
                }
            except subprocess.TimeoutExpired as exc:
                result = {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(
                                {"ok": False, "error": f"Claude Code timed out after {exc.timeout}s"},
                                indent=2,
                            ),
                        }
                    ],
                    "isError": True,
                }
            except Exception as exc:
                result = {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps({"ok": False, "error": str(exc)}, indent=2),
                        }
                    ],
                    "isError": True,
                }
        else:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }

        return {"jsonrpc": "2.0", "id": msg_id, "result": result}
    except Exception as exc:
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {"code": -32603, "message": str(exc)},
        }


def main() -> None:
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            err = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
            sys.stdout.write(json.dumps(err) + "\n")
            sys.stdout.flush()
            continue

        resp = process_request(msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
