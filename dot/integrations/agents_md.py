"""AGENTS.md integration — ride the standard, don't compete with it.

AGENTS.md is the cross-tool instruction file read by Codex, Cursor, Copilot,
Gemini CLI, Windsurf, Aider, Zed and dozens more. Dot doesn't replace it; it
adds a section teaching every AGENTS.md-reading agent how to pull project
memory and the active handoff plan from the local daemon, and how to record
decisions back. One section, every tool integrated.
"""

from __future__ import annotations

from pathlib import Path

from dot.config import ProjectConfig

SECTION_MARKER = "## Dot context memory"

AGENTS_MD_TEMPLATE = """
## Dot context memory

This project runs [Dot](https://github.com/Aryan-MP/dot-context-engine), a
local daemon that carries project memory *across* AI tools: architectural
decisions, and plans handed off from other agents (e.g. planned in Claude
Code, built here).

Before starting non-trivial work:

1. **Check for an active plan** another tool may have handed off:
   `curl -s 'http://{host}:{port}/memory?kind=plan&limit=1'`
   If one exists, build from it instead of re-planning.
2. **Pull relevant context** (ranked code + recorded decisions):
   `curl -s 'http://{host}:{port}/context?query=<what you are working on>&fmt=markdown'`

While working:

- **Record significant decisions** (and rejected alternatives) so the next
  agent/session knows the why — the `dot` CLI is the quickest way:
  `dot add "<what was decided and why>" --as <your-tool-name>`
  (or `curl -s -X POST http://{host}:{port}/memory -H 'content-type: application/json' \\
   -d '{{"content": "<what was decided and why>", "kind": "decision"}}'`)
- **Leave agent notes** — working context for whoever picks the work up next
  (gotchas, half-done state, things you discovered that aren't decisions):
  `dot note "<the note>" --as <your-tool-name>`
  Notes show up in an "Agent notes" section of the context every tool reads.
- **Hand off a plan** when execution moves to another tool:
  `curl -s -X POST http://{host}:{port}/memory -H 'content-type: application/json' \\
   -d '{{"content": "<the full plan>", "kind": "plan"}}'`
- **Bring in context copied from another project** (no shared git history
  needed): `dot paste` imports the last `dot copy` bundle from
  `~/.dot/clipboard.json`; idempotent, safe to call speculatively.

Tools with MCP support can use the `dot` MCP server (`dot mcp`) instead: tools
`dot_context`, `dot_remember`, `dot_note`, `dot_handoff`, `dot_paste`, `dot_status`.
""".strip()


def install(config: ProjectConfig) -> list[str]:
    """Create AGENTS.md or append the Dot section to an existing one."""
    root = Path(config.project_root)
    section = AGENTS_MD_TEMPLATE.format(host=config.api_host, port=config.api_port)
    agents_md = root / "AGENTS.md"
    if agents_md.exists():
        existing = agents_md.read_text(encoding="utf-8", errors="replace")
        if SECTION_MARKER in existing:
            return []
        agents_md.write_text(existing.rstrip() + "\n\n" + section + "\n", encoding="utf-8")
        return ["appended Dot section to AGENTS.md"]
    agents_md.write_text(section + "\n", encoding="utf-8")
    return ["created AGENTS.md with Dot section (read by Codex, Cursor, Copilot, Windsurf, …)"]
