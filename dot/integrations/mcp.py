"""MCP (Model Context Protocol) server over stdio.

Gives Claude Code (and any MCP client) native tools backed by the local Dot
store — no daemon required, no extra dependencies. Registered per-project via
.mcp.json (written by ``dot init``):

    {"mcpServers": {"dot": {"command": "dot", "args": ["mcp"]}}}

Implements the minimal protocol surface MCP clients need: ``initialize``,
``tools/list``, ``tools/call``, and ``ping``, speaking newline-delimited
JSON-RPC 2.0 on stdin/stdout. Logs go to stderr only — stdout belongs to
the protocol.
"""

from __future__ import annotations

import json
import logging
import sys
from typing import Any

from dot import __version__

logger = logging.getLogger(__name__)

PROTOCOL_VERSION = "2024-11-05"

TOOLS = [
    {
        "name": "dot_context",
        "description": (
            "Retrieve relevant code chunks and recorded architectural decisions "
            "for this project from Dot's local index. Use for project-specific "
            "questions: how something is implemented, why a choice was made, or "
            "which files relate to a topic."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Natural-language question or topic",
                },
                "file": {
                    "type": "string",
                    "description": "Optional current file path for proximity ranking",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "dot_remember",
        "description": (
            "Record an architectural decision, rejected approach, or important "
            "note into Dot's project memory so future sessions (in any AI tool) "
            "know about it."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "content": {"type": "string", "description": "What was decided, and why"},
                "kind": {
                    "type": "string",
                    "enum": ["decision", "rejected", "action_item", "note", "agent_note"],
                    "description": "Kind of memory (default: decision)",
                },
                "share": {
                    "type": "boolean",
                    "description": "Also append to the committed dot-memories.jsonl so teammates get it",
                },
            },
            "required": ["content"],
        },
    },
    {
        "name": "dot_handoff",
        "description": (
            "Hand off a plan to Dot so another tool (Copilot, a terminal agent, "
            "a fresh session) can pick it up and build from it without you "
            "re-explaining. Stores the plan verbatim and durably — use this when "
            "planning is done and execution moves to a different tool."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "plan": {
                    "type": "string",
                    "description": "The full plan to hand off, verbatim (steps, order, rationale)",
                },
                "label": {
                    "type": "string",
                    "description": "Optional short title for the plan, e.g. 'auth refactor'",
                },
            },
            "required": ["plan"],
        },
    },
    {
        "name": "dot_note",
        "description": (
            "Leave an agent note: working context for whoever (or whichever "
            "tool) picks this work up next — gotchas, half-done state, things "
            "you discovered that aren't decisions. Notes appear in an 'Agent "
            "notes' section of the context every tool reads."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "content": {
                    "type": "string",
                    "description": "The note, e.g. 'auth refactor half-done, resume at api.py'",
                },
            },
            "required": ["content"],
        },
    },
    {
        "name": "dot_paste",
        "description": (
            "Pull in the last `dot copy` bundle — a curated slice of memory "
            "(a plan, decisions, notes) a developer copied from another "
            "project or session. Use when starting fresh in a project and the "
            "user mentions context copied from elsewhere. Idempotent."
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "dot_status",
        "description": "What Dot knows about this project: files indexed, chunks, memories.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


class McpServer:
    """One project-scoped MCP session.

    Reads and writes go *through the running daemon* when one is serving this
    project, so a memory recorded here is instantly visible to every other tool
    (VS Code/Copilot, another terminal) — no daemon restart, and no second
    process touching the same ChromaDB index. Only when no daemon is up does it
    fall back to opening the on-disk store directly (the original behaviour).
    """

    def __init__(self, project_root: str) -> None:
        self.project_root = project_root
        self._assembler = None
        self._store = None
        self._config = None

    def _load_config(self):
        if self._config is None:
            from pathlib import Path

            from dot.config import ProjectConfig

            self._config = ProjectConfig.load(Path(self.project_root))
        return self._config

    def _ensure_loaded(self):
        if self._store is None:
            from dot.context.assembler import ContextAssembler
            from dot.memory.store import Store

            config = self._load_config()
            self._store = Store(config)
            self._assembler = ContextAssembler(self._store, config)
        return self._store, self._assembler, self._config

    def _daemon_base(self) -> str | None:
        """Base URL of a daemon serving this project, or None if none is up."""
        from dot.daemon import is_running, read_pid_file

        config = self._load_config()
        if not is_running(config):
            return None
        info = read_pid_file(config)
        if info is None:
            return None
        _pid, port = info
        return f"http://{config.api_host}:{port}"

    # ---- tool implementations ----

    def tool_dot_context(self, args: dict) -> str:
        query = args.get("query", "")
        file = args.get("file")

        base = self._daemon_base()
        if base is not None:
            import httpx

            params = {"query": query, "fmt": "markdown"}
            if file:
                params["file"] = file
            try:
                response = httpx.get(f"{base}/context", params=params, timeout=8.0)
                if response.status_code == 200 and response.text.strip():
                    return response.text
            except Exception:  # noqa: BLE001 -- fall back to the local store
                logger.warning("daemon /context failed; using local store", exc_info=True)

        from dot.context.formatter import format_context

        _store, assembler, _config = self._ensure_loaded()
        context = assembler.assemble(query=query, current_file=file)
        if context.is_empty:
            return "Dot has no indexed context for this query yet. Run `dot sync` first."
        return format_context(context, "markdown")

    def tool_dot_remember(self, args: dict) -> str:
        content = args.get("content", "").strip()
        if len(content) < 3:
            return "Nothing recorded: content too short."
        return self._record(content, kind=args.get("kind", "decision"), share=bool(args.get("share")))

    def tool_dot_note(self, args: dict) -> str:
        content = args.get("content", "").strip()
        if len(content) < 3:
            return "Nothing recorded: note too short."
        return self._record(content, kind="agent_note", share=False)

    def tool_dot_handoff(self, args: dict) -> str:
        plan = args.get("plan", "").strip()
        if len(plan) < 3:
            return "Nothing handed off: plan is empty."
        label = args.get("label", "").strip()
        content = f"# Plan: {label}\n\n{plan}" if label else plan
        message = self._record(content, kind="plan", share=False)
        return (
            message
            + " Another tool can pick it up via dot_context (or `GET /context`) "
            "without you re-explaining."
        )

    def _record(self, content: str, kind: str, share: bool) -> str:
        """Persist a memory through the daemon if up, else the local store.

        Writes only fall back to the local store when the daemon is genuinely
        *unreachable* (connection refused/timed out). A slow response is left
        to the daemon — retrying locally would double-write, since the request
        may already have landed server-side, and would also open a second
        ChromaDB client against the live index.
        """
        base = self._daemon_base()
        if base is not None:
            import httpx

            try:
                # Generous timeout: the daemon may be loading its embedding
                # model on the first write after start.
                response = httpx.post(
                    f"{base}/memory",
                    json={"content": content, "kind": kind, "source": "claude-code", "share": share},
                    timeout=60.0,
                )
                if response.status_code in (200, 201):
                    data = response.json()
                    message = f"Recorded {data.get('kind', kind)} {data.get('id', '')[:8]}."
                    if data.get("shared"):
                        message += " Shared via dot-memories.jsonl (commit it to publish to the team)."
                    return message
                logger.warning("daemon POST /memory returned %s", response.status_code)
                return (
                    f"Dot's daemon returned an error ({response.status_code}); nothing recorded. "
                    "Check `dot status`."
                )
            except (httpx.ConnectError, httpx.ConnectTimeout):
                logger.info("daemon unreachable; recording to local store")
                # Daemon never received the request — safe to write locally.
            except httpx.HTTPError:
                logger.warning("daemon POST /memory failed mid-flight", exc_info=True)
                return (
                    "Sent it to Dot, but the daemon was slow to confirm. It most likely "
                    "landed — verify with `dot memory list`. Not re-recorded, to avoid a duplicate."
                )

        store, _assembler, config = self._ensure_loaded()
        memory = store.add_memory(content=content, kind=kind, source="claude-code")
        message = f"Recorded {memory.kind} {memory.memory_id[:8]}."
        if share:
            from dot.memory.shared import export_memory

            if export_memory(config, memory):
                message += " Shared via dot-memories.jsonl (commit it to publish to the team)."
        return message

    def tool_dot_paste(self, _args: dict) -> str:
        base = self._daemon_base()
        if base is not None:
            import httpx

            try:
                response = httpx.post(f"{base}/memory/paste", timeout=60.0)
                if response.status_code == 400:
                    return "Nothing on the clipboard — run `dot copy` in another project first."
                if response.status_code == 200:
                    data = response.json()
                    origin = f" from {data['origin_project']}" if data.get("origin_project") else ""
                    if data["imported"]:
                        return f"Pasted {data['imported']} memories{origin}."
                    return f"Nothing new to paste{origin}."
                logger.warning("daemon POST /memory/paste returned %s", response.status_code)
            except (httpx.ConnectError, httpx.ConnectTimeout):
                logger.info("daemon unreachable; pasting via local store")
            except httpx.HTTPError:
                logger.warning("daemon POST /memory/paste failed mid-flight", exc_info=True)
                return "Sent it to Dot, but the daemon was slow to confirm. Check `dot memory list`."

        from dot.memory.portable import paste_bundle, read_bundle

        store, _assembler, _config = self._ensure_loaded()
        try:
            bundle = read_bundle()
        except FileNotFoundError:
            return "Nothing on the clipboard — run `dot copy` in another project first."
        imported = paste_bundle(store, bundle)
        origin = f" from {bundle.get('origin_project')}" if bundle.get("origin_project") else ""
        return f"Pasted {imported} memories{origin}." if imported else f"Nothing new to paste{origin}."

    def tool_dot_status(self, _args: dict) -> str:
        base = self._daemon_base()
        if base is not None:
            import httpx

            try:
                response = httpx.get(f"{base}/status", timeout=8.0)
                if response.status_code == 200:
                    return json.dumps(response.json(), indent=2)
            except Exception:  # noqa: BLE001 -- fall back to the local store
                logger.warning("daemon /status failed; using local store", exc_info=True)

        store, _assembler, _config = self._ensure_loaded()
        return json.dumps(store.stats(), indent=2)

    # ---- protocol plumbing ----

    def handle(self, message: dict) -> dict | None:
        method = message.get("method")
        msg_id = message.get("id")
        is_notification = msg_id is None

        try:
            if method == "initialize":
                result: Any = {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "dot", "version": __version__},
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "tools/call":
                params = message.get("params") or {}
                tool_name = params.get("name", "")
                tool_args = params.get("arguments") or {}
                handler = getattr(self, f"tool_{tool_name}", None)
                if handler is None:
                    return _error(msg_id, -32602, f"unknown tool: {tool_name}")
                text = handler(tool_args)
                result = {"content": [{"type": "text", "text": text}], "isError": False}
            elif is_notification:
                return None  # notifications/initialized etc. — nothing to do
            else:
                return _error(msg_id, -32601, f"method not found: {method}")
        except Exception as exc:
            logger.exception("error handling %s", method)
            if is_notification:
                return None
            if method == "tools/call":
                return _result(msg_id, {
                    "content": [{"type": "text", "text": f"dot error: {exc}"}],
                    "isError": True,
                })
            return _error(msg_id, -32603, str(exc))

        return None if is_notification else _result(msg_id, result)

    def serve_forever(self) -> None:
        """Read newline-delimited JSON-RPC from stdin until EOF."""
        logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                _write(_error(None, -32700, "parse error"))
                continue
            response = self.handle(message)
            if response is not None:
                _write(response)


def _result(msg_id: Any, result: Any) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _error(msg_id: Any, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def _write(message: dict) -> None:
    sys.stdout.write(json.dumps(message, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def serve(project_root: str) -> None:
    McpServer(project_root).serve_forever()
