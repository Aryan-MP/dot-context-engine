"""Cursor integration.

Registers the Dot MCP server in the project's .cursor/mcp.json so Cursor's
agent gets native dot_context / dot_remember / dot_handoff / dot_status tools.
Cursor also reads AGENTS.md (see dot.integrations.agents_md), so the two
together make Cursor a first-class citizen, not a curl snippet.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from dot.config import ProjectConfig

logger = logging.getLogger(__name__)


def install(config: ProjectConfig) -> list[str]:
    """Register the Dot MCP server in .cursor/mcp.json. Idempotent."""
    cursor_dir = Path(config.project_root) / ".cursor"
    mcp_path = cursor_dir / "mcp.json"
    mcp_config: dict = {}
    if mcp_path.exists():
        try:
            mcp_config = json.loads(mcp_path.read_text())
        except json.JSONDecodeError:
            logger.warning("could not parse %s; not modifying it", mcp_path)
            return []
    servers = mcp_config.setdefault("mcpServers", {})
    if "dot" in servers:
        return []
    servers["dot"] = {"command": "dot", "args": ["mcp"]}
    cursor_dir.mkdir(exist_ok=True)
    mcp_path.write_text(json.dumps(mcp_config, indent=2) + "\n")
    return ["registered Dot MCP server in .cursor/mcp.json"]
