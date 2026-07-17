"""Local REST API, served on localhost:7337.

Endpoints:
    GET    /status         daemon health + project stats
    GET    /context        assembled context for a file/query
    POST   /memory         capture a decision/memory
    GET    /memory         browse memories
    DELETE /memory/{id}    forget a memory
    GET    /graph          dependency graph as JSON
    POST   /ask            natural-language query of the codebase
    POST   /sync           force re-index
    GET    /memory/copy    curated bundle for the `~/.dot` clipboard
    POST   /memory/paste   import a copied bundle
    POST   /hooks/git/commit   git post-commit ping (installed by dot init)
    GET    /ui             web dashboard (when dashboard/dist is built)
"""

from __future__ import annotations

import logging
import re
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from fastapi import FastAPI, HTTPException, Query, Response
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from dot import __version__
from dot.context.formatter import FORMATS, context_to_dict, format_context

if TYPE_CHECKING:
    from dot.daemon import Daemon

logger = logging.getLogger(__name__)


class MemoryIn(BaseModel):
    content: str = Field(min_length=3)
    kind: Literal[
        "decision", "rejected", "action_item", "note", "agent_note", "conversation", "plan"
    ] = "note"
    source: str = "api"
    file_path: str = ""
    tags: list[str] = []
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    share: bool = False  # also append to dot-memories.jsonl for the team


class ConversationIn(BaseModel):
    transcript: str = Field(min_length=10)
    source: str = "conversation"


class ForgetIn(BaseModel):
    pattern: str = Field(min_length=1)


class ImportIn(BaseModel):
    # Path to a local export file; None imports the project's shared
    # dot-memories.jsonl. Localhost-only API, same machine, same filesystem.
    path: str | None = None


class PasteIn(BaseModel):
    # Bundle to import directly (e.g. pasted by MCP tool call); None reads
    # the machine-global clipboard file at ~/.dot/clipboard.json.
    bundle: dict | None = None


class AskIn(BaseModel):
    question: str = Field(min_length=3)
    current_file: str | None = None
    fmt: str = "markdown"


class SyncIn(BaseModel):
    force: bool = False


def create_app(daemon: Daemon) -> FastAPI:
    app = FastAPI(
        title="Dot",
        version=__version__,
        description="Local-first AI context memory daemon",
    )
    # The dashboard dev server (vite) runs on another port; same machine only.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.get("/status")
    def status() -> dict:
        return daemon.status()

    @app.get("/context")
    def get_context(
        query: str = "",
        file: str | None = Query(default=None, description="current file path"),
        fmt: str = Query(default="raw", description=f"one of {FORMATS}"),
        token_budget: int | None = Query(default=None, ge=100, le=100_000),
        profile: str | None = None,
    ):
        if fmt not in FORMATS:
            raise HTTPException(422, f"fmt must be one of {FORMATS}")
        context = daemon.assembler.assemble(
            query=query, current_file=file, token_budget=token_budget, profile=profile
        )
        if fmt == "raw":
            return context_to_dict(context)
        return Response(
            content=format_context(context, fmt),
            media_type="text/plain; charset=utf-8",
            headers={"x-dot-assembly-ms": f"{context.assembly_ms:.1f}"},
        )

    @app.post("/memory", status_code=201)
    def add_memory(body: MemoryIn) -> dict:
        memory = daemon.store.add_memory(
            content=body.content,
            kind=body.kind,
            source=body.source,
            file_path=body.file_path,
            tags=body.tags,
            confidence=body.confidence,
        )
        shared = False
        if body.share:
            from dot.memory.shared import export_memory

            shared = export_memory(daemon.config, memory)
        return {"id": memory.memory_id, "kind": memory.kind, "shared": shared}

    @app.post("/memory/conversation", status_code=201)
    def capture_conversation(body: ConversationIn) -> dict:
        captured = daemon.decisions.capture_from_conversation(body.transcript, body.source)
        return {"captured": len(captured), "ids": [memory.memory_id for memory in captured]}

    @app.get("/memory")
    def list_memories(
        kind: str | None = None,
        query: str | None = None,
        limit: int = Query(default=50, ge=1, le=10_000),
        include_archived: bool = False,
    ) -> dict:
        if query:
            memories = daemon.store.query_memories(query, n=limit)
        else:
            memories = daemon.store.list_memories(
                kind=kind, limit=limit, include_archived=include_archived
            )
        return {
            "memories": [
                {
                    "id": memory.memory_id,
                    "kind": memory.kind,
                    "content": memory.content,
                    "source": memory.source,
                    "file_path": memory.file_path,
                    "tags": memory.tags,
                    "confidence": memory.confidence,
                    "weight": round(memory.weight, 4),
                    "created_at": memory.created_at.isoformat() if memory.created_at else None,
                }
                for memory in memories
            ]
        }

    @app.get("/memory/export")
    def export_memories() -> dict:
        return {"project": daemon.config.project_name, "memories": daemon.store.export_memories()}

    @app.delete("/memory/{memory_id}")
    def delete_memory(memory_id: str) -> dict:
        if not daemon.store.delete_memory(memory_id):
            raise HTTPException(404, "memory not found")
        return {"deleted": memory_id}

    @app.post("/memory/forget")
    def forget_memories(body: ForgetIn) -> dict:
        return {"removed": daemon.store.forget_pattern(body.pattern)}

    @app.post("/memory/import")
    def import_memories(body: ImportIn | None = None) -> dict:
        from dot.memory.shared import import_file, import_shared

        path = body.path if body else None
        try:
            if path:
                imported = import_file(daemon.store, Path(path))
            else:
                imported = import_shared(daemon.store, daemon.config)
        except (FileNotFoundError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"imported": imported}

    @app.get("/memory/copy")
    def copy_memories(
        pattern: str | None = Query(None, description="Regex/substring filter on content"),
        kind: str | None = Query(None, description="Restrict to one kind"),
        write: bool = Query(True, description="Also write the bundle to ~/.dot/clipboard.json"),
    ) -> dict:
        from dot.memory.portable import build_bundle, write_bundle

        try:
            bundle = build_bundle(daemon.store, daemon.config, pattern=pattern, kind=kind)
        except re.error as exc:
            raise HTTPException(400, f"bad pattern: {exc}") from exc
        if write:
            write_bundle(bundle)
        return bundle

    @app.post("/memory/paste")
    def paste_memories(body: PasteIn | None = None) -> dict:
        from dot.memory.portable import paste_bundle, read_bundle

        bundle = body.bundle if body and body.bundle else None
        if bundle is None:
            try:
                bundle = read_bundle()
            except FileNotFoundError as exc:
                raise HTTPException(400, "nothing on the clipboard — run `dot copy` first") from exc
        imported = paste_bundle(daemon.store, bundle)
        return {"imported": imported, "origin_project": bundle.get("origin_project")}

    @app.post("/memory/{memory_id}/share")
    def share_memory(memory_id: str) -> dict:
        from dot.memory.shared import export_memory

        matches = [
            m
            for m in daemon.store.list_memories(limit=10_000, include_archived=True)
            if m.memory_id.startswith(memory_id)
        ]
        if not matches:
            raise HTTPException(404, "memory not found")
        if len(matches) > 1:
            raise HTTPException(409, f"{len(matches)} memories match that prefix")
        return {
            "id": matches[0].memory_id,
            "shared": export_memory(daemon.config, matches[0]),
        }

    @app.get("/graph")
    def graph(
        memories: bool = Query(
            False, description="Overlay memories as nodes linked to their files"
        ),
    ) -> dict:
        return daemon.store.dependency_graph(include_memories=memories)

    @app.post("/ask")
    def ask(body: AskIn):
        """Natural-language query: returns the most relevant code + decisions.

        Dot is model-agnostic and fully local — it retrieves and ranks; the
        calling tool (Claude, Copilot, a script) does the generation.
        """
        context = daemon.assembler.assemble(body.question, current_file=body.current_file)
        if body.fmt == "raw":
            return context_to_dict(context)
        if body.fmt not in FORMATS:
            raise HTTPException(422, f"fmt must be one of {FORMATS}")
        return Response(
            content=format_context(context, body.fmt),
            media_type="text/plain; charset=utf-8",
        )

    @app.post("/sync", status_code=202)
    def sync(body: SyncIn | None = None) -> dict:
        force = bool(body and body.force)
        thread = threading.Thread(
            target=daemon.full_sync, kwargs={"force": force}, daemon=True, name="dot-api-sync"
        )
        thread.start()
        return {"status": "sync started", "force": force}

    @app.post("/conversations/scan", status_code=200)
    def scan_conversations() -> dict:
        """Incrementally scan Claude Code transcripts and capture decisions.

        Unlike :http:post:`/sync` (which fires a heavy re-index in the
        background), this runs synchronously: a conversation scan is cheap
        (incremental byte-offset reads of local JSONL) so the caller gets the
        real counts back immediately. Returns ``{"enabled": False, ...}`` when
        capture is off rather than erroring, so clients can probe safely.
        """
        return daemon.scan_conversations()

    @app.post("/hooks/git/commit")
    def git_commit_hook() -> dict:
        captured = daemon.decisions.mine_git(max_count=5)
        return {"decisions_captured": captured}

    # Serve the built dashboard at /ui: packaged copy first (pip installs),
    # then a repo-local dev build.
    package_dist = Path(__file__).resolve().parent / "dashboard_dist"
    repo_dist = Path(__file__).resolve().parent.parent / "dashboard" / "dist"
    dist = package_dist if package_dist.is_dir() else repo_dist
    if dist.is_dir():
        from fastapi.staticfiles import StaticFiles

        app.mount("/ui", StaticFiles(directory=str(dist), html=True), name="dashboard")
    else:
        from fastapi.responses import HTMLResponse

        @app.get("/ui", response_class=HTMLResponse)
        def ui_placeholder() -> str:
            return (
                "<!doctype html><title>Dot dashboard</title>"
                "<body style='font-family:system-ui;max-width:34rem;margin:4rem auto'>"
                "<h2>Dashboard not bundled in this build</h2>"
                "<p>This install of Dot was packaged without the web dashboard. "
                "The daemon itself is running fine.</p>"
                "<p>From a source checkout: <code>cd dashboard && npm install && "
                "npm run build</code>, then restart the daemon.</p></body>"
            )

    return app
