"""dot — the Dot CLI (Typer).

    dot init                 initialize Dot in a project
    dot status               what Dot knows about the current project
    dot ask "question"       query your codebase in natural language
    dot memory list|add|export   browse and manage captured decisions
    dot inject               print assembled context (pipe anywhere)
    dot sync                 force re-index
    dot forget "pattern"     remove memories matching a pattern
    dot copy / dot paste     carry memories between projects, no git required
    dot dashboard            open the web UI
    dot daemon run|start|stop|install-service
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from dot import DEFAULT_PORT, __version__
from dot.config import ProjectConfig, find_project_root

app = typer.Typer(
    name="dot",
    help="Dot — local-first AI context memory daemon.",
    no_args_is_help=True,
)
memory_app = typer.Typer(help="Browse and manage captured decisions.", no_args_is_help=True)
daemon_app = typer.Typer(help="Control the background daemon.", no_args_is_help=True)
plan_app = typer.Typer(help="Work with the active handoff plan.", no_args_is_help=True)
app.add_typer(memory_app, name="memory")
app.add_typer(daemon_app, name="daemon")
app.add_typer(plan_app, name="plan")

# Piped/redirected output on Windows defaults to a legacy codepage (cp1252)
# that can't encode ✓/✗ — degrade unsupported characters instead of crashing.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(errors="replace")
        except (ValueError, OSError):
            pass

console = Console()


def _load_config(project: Path | None = None, require_init: bool = True) -> ProjectConfig:
    root = (project or find_project_root())
    if root is None:
        console.print("[red]No project found.[/red] Run inside a project, or `dot init` first.")
        raise typer.Exit(1)
    config = ProjectConfig.load(Path(root))
    if require_init and not config.dot_dir.exists():
        console.print(f"[yellow]Dot isn't initialized in {root}.[/yellow] Run `dot init`.")
        raise typer.Exit(1)
    return config


def _api_base(config: ProjectConfig) -> str:
    return f"http://{config.api_host}:{config.api_port}"


def _try_api(config: ProjectConfig, method: str, path: str, **kwargs):
    """Call the running daemon's API; returns None if it isn't up.

    Timeout semantics mirror the MCP server's: a connection failure means the
    daemon is down (safe to fall back to the local store), but a slow response
    on a write means the request may have landed — falling back would
    double-write, so reads fall back and writes stop with a warning.
    """
    import httpx

    kwargs.setdefault("timeout", 60.0)
    try:
        response = httpx.request(method, _api_base(config) + path, **kwargs)
        response.raise_for_status()
        return response
    except (httpx.ConnectError, httpx.ConnectTimeout):
        return None
    except httpx.TimeoutException:
        if method.upper() in ("GET", "HEAD"):
            return None  # reads are idempotent — local fallback is safe
        console.print(
            "[yellow]![/yellow] sent to the daemon, but it was slow to confirm. "
            "It most likely landed — check with `dot memory list`. "
            "Not re-sent, to avoid a duplicate."
        )
        raise typer.Exit(0) from None


def _local_daemon(config: ProjectConfig):
    """In-process fallback when the background daemon isn't running."""
    from dot.daemon import Daemon

    return Daemon(config)


def _memory_rows(config: ProjectConfig, **params) -> list[dict] | None:
    """Fetch memories from the running daemon as dicts; None when it's down.

    CLI commands must not open a second store (ChromaDB/SQLite) while the
    daemon holds one — always try the API first, same rule as the MCP server.
    """
    response = _try_api(
        config, "GET", "/memory", params={k: v for k, v in params.items() if v is not None}
    )
    if response is None:
        return None
    return response.json()["memories"]


def _memory_to_row(memory) -> dict:
    """Shape a local Memory record like the API's JSON rows."""
    return {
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


def _print_version(value: bool) -> None:
    if value:
        console.print(f"dot {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    verbose: bool = typer.Option(False, "--verbose", "-v"),
    version: bool = typer.Option(
        False,
        "--version",
        "-V",
        callback=_print_version,
        is_eager=True,
        help="Print the Dot version and exit.",
    ),
) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.WARNING,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )


@app.command()
def version() -> None:
    """Print the Dot version."""
    console.print(f"dot {__version__}")


@app.command()
def doctor(
    project: Path | None = typer.Option(
        None, "--project", help="Project directory to check (default: auto-detect)"
    ),
) -> None:
    """Run first-run health checks and report exactly what's wrong."""
    from dot.doctor import render, run_doctor

    root = (project.resolve() if project else find_project_root())
    port = DEFAULT_PORT
    if root is not None:
        try:
            port = ProjectConfig.load(Path(root)).api_port
        except Exception:
            pass
    checks = run_doctor(project_root=Path(root) if root else None, port=port)
    ok, warns, fails = render(checks, console)
    console.print(
        f"\n[bold]{ok} ok, {warns} warnings, {fails} failures[/bold]"
    )
    if fails:
        raise typer.Exit(1)


def _sync_with_progress(daemon, force: bool = False) -> dict:
    """Run a foreground full_sync with a rich progress bar."""
    from rich.progress import BarColumn, MofNCompleteColumn, Progress, TextColumn

    with Progress(
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        MofNCompleteColumn(),
        console=console,
        transient=True,
    ) as progress:
        task = progress.add_task("indexing…", total=None)

        def _tick(done: int, total: int, path: Path) -> None:
            progress.update(task, total=total, completed=done, description=f"indexing {path.name}")

        return daemon.full_sync(force=force, on_progress=_tick)


def _detect_claude(root: Path) -> bool:
    """Wire Claude Code if the project shows evidence of it, or the CLI is installed."""
    import shutil

    return (
        (root / ".claude").is_dir()
        or (root / "CLAUDE.md").exists()
        or (root / ".mcp.json").exists()
        or shutil.which("claude") is not None
    )


def _embedder_degraded() -> bool:
    """True when no semantic backend is available (hash-embedder fallback)."""
    for module in ("sentence_transformers", "fastembed"):
        try:
            __import__(module)
            return False
        except ImportError:
            continue
    return True


def _embedder_tier_label() -> str:
    try:
        __import__("sentence_transformers")
        return "[green]sentence-transformers (semantic, full ML stack)[/green]"
    except ImportError:
        pass
    try:
        __import__("fastembed")
        return "[green]fastembed (semantic, ONNX)[/green]"
    except ImportError:
        return "[yellow]keyword-hash fallback (degraded)[/yellow]"


_DEGRADED_MSG = (
    "semantic search is degraded — no ML stack, using a keyword-hash embedder. "
    'Fix: pip install "dot-context[ml]"'
)


def _warn_if_degraded_embedder() -> None:
    # stderr so the warning never pollutes piped output (dot ask/inject)
    if _embedder_degraded():
        from rich.markup import escape

        Console(stderr=True).print(f"[yellow]![/yellow] {escape(_DEGRADED_MSG)}")


def _ensure_gitignored(root: Path) -> bool:
    """Make sure the project's .gitignore covers Dot's local state."""
    gitignore = root / ".gitignore"
    entry = ".dot/"
    if gitignore.exists():
        lines = gitignore.read_text().splitlines()
        if any(line.strip().rstrip("/") == ".dot" for line in lines):
            return False
        gitignore.write_text(
            gitignore.read_text().rstrip() + "\n\n# Dot local index (machine-specific)\n" + entry + "\n"
        )
    else:
        gitignore.write_text("# Dot local index (machine-specific)\n" + entry + "\n")
    return True


@app.command()
def init(
    path: Path = typer.Argument(Path("."), help="Project directory"),
    claude: bool | None = typer.Option(
        None,
        "--claude/--no-claude",
        help="Wire up Claude Code (CLAUDE.md + hooks + MCP). Default: auto-detect.",
    ),
    copilot: bool = typer.Option(
        False, "--copilot", help="Maintain .github/copilot-instructions.md for Copilot"
    ),
    cursor: bool | None = typer.Option(
        None,
        "--cursor/--no-cursor",
        help="Register the Dot MCP server for Cursor (.cursor/mcp.json). Default: auto-detect.",
    ),
    agents_md: bool = typer.Option(
        True,
        "--agents-md/--no-agents-md",
        help="Add a Dot section to AGENTS.md (read by Codex, Cursor, Copilot, Windsurf, …)",
    ),
    conversations: bool = typer.Option(
        False, "--conversations",
        help="Auto-capture decisions from Claude Code session transcripts "
             "(local ~/.claude JSONL, opt-in, no network)",
    ),
    git_hook: bool = typer.Option(True, help="Install git post-commit hook"),
    sync_now: bool = typer.Option(True, "--sync/--no-sync", help="Run initial index"),
) -> None:
    """Initialize Dot in a project."""
    root = path.resolve()
    config = ProjectConfig(project_root=str(root))

    use_claude = _detect_claude(root) if claude is None else claude
    use_cursor = (root / ".cursor").is_dir() if cursor is None else cursor
    config.integrations = [
        name
        for name, enabled in (
            ("claude", use_claude),
            ("copilot", copilot),
            ("cursor", use_cursor),
            ("agents-md", agents_md),
        )
        if enabled
    ]
    config.capture_conversations = conversations
    config.save()
    console.print(f"[green]✓[/green] initialized .dot/ in [bold]{root}[/bold]")
    if _ensure_gitignored(root):
        console.print("[green]✓[/green] added .dot/ to .gitignore")
    if conversations:
        console.print(
            "[green]✓[/green] conversation capture enabled — Claude Code session "
            "decisions will be captured locally (opt-in, ~/.claude only, no network)"
        )

    hook_installed = False
    if git_hook:
        from dot.integrations.git import GitIntegration

        hook_installed = GitIntegration(str(root)).install_post_commit_hook()
        if hook_installed:
            console.print("[green]✓[/green] installed git post-commit hook")
    if use_claude:
        from dot.integrations import claude as claude_integration

        for action in claude_integration.install(config):
            console.print(f"[green]✓[/green] {action}")
    elif claude is None:
        console.print(
            "[yellow]![/yellow] Claude Code not detected (no .claude/, CLAUDE.md, .mcp.json, "
            "or `claude` on PATH) — run `dot init --claude` to wire it up."
        )
    if agents_md:
        from dot.integrations import agents_md as agents_md_integration

        for action in agents_md_integration.install(config):
            console.print(f"[green]✓[/green] {action}")
    if use_cursor:
        from dot.integrations import cursor as cursor_integration

        for action in cursor_integration.install(config):
            console.print(f"[green]✓[/green] {action}")

    if sync_now:
        if not _embedder_degraded():
            console.print("[dim]first run downloads the embedding model (~90 MB, one-time)…[/dim]")
        daemon = _local_daemon(config)
        result = _sync_with_progress(daemon)
        message = (
            f"[green]✓[/green] indexed {result['files_indexed']} files "
            f"({result['chunks_written']} chunks), "
            f"captured {result['decisions_captured']} decisions from git"
        )
        if result.get("shared_imported"):
            message += f", imported {result['shared_imported']} shared memories"
        console.print(message)
        if not result.get("git_available"):
            console.print(
                "[yellow]![/yellow] no git repository found — decision mining and "
                "commit hooks are disabled until you `git init`"
            )
    if copilot:
        from dot.integrations.copilot import write_instructions_file

        write_instructions_file(_local_daemon(config).store, config)
        console.print("[green]✓[/green] created .github/copilot-instructions.md")

    summary = Table(title="Setup summary", show_header=False)
    summary.add_column(style="bold")
    summary.add_column()
    summary.add_row("embeddings", _embedder_tier_label())
    summary.add_row(
        "Claude Code",
        "[green]wired[/green] (CLAUDE.md + hooks + MCP)" if use_claude else "[dim]skipped[/dim]",
    )
    summary.add_row(
        "Copilot instructions",
        "[green]wired[/green]" if copilot else "[dim]skipped (--copilot to enable)[/dim]",
    )
    summary.add_row(
        "AGENTS.md (Codex/Cursor/Windsurf/…)",
        "[green]wired[/green]" if agents_md else "[dim]skipped[/dim]",
    )
    summary.add_row(
        "Cursor MCP",
        "[green]wired[/green] (.cursor/mcp.json)"
        if use_cursor
        else "[dim]skipped (--cursor to enable)[/dim]",
    )
    summary.add_row(
        "git hook",
        "[green]installed[/green]"
        if hook_installed
        else "[dim]skipped[/dim]"
        if not git_hook
        else "[yellow]not installed (no git repo, or an existing non-Dot hook)[/yellow]",
    )
    console.print(summary)
    _warn_if_degraded_embedder()
    console.print(
        "\nNext: [bold]dot daemon start[/bold] to keep Dot watching in the background."
        "\nSomething off? [bold]dot doctor[/bold] diagnoses your setup."
    )


@app.command()
def status() -> None:
    """Show what Dot knows about the current project."""
    config = _load_config()
    response = _try_api(config, "GET", "/status")
    if response is not None:
        data = response.json()
        daemon_state = f"[green]running[/green] ({_api_base(config)})"
    else:
        data = _local_daemon(config).status()
        daemon_state = "[yellow]not running[/yellow] — start with `dot daemon start`"

    table = Table(title=f"Dot · {data.get('project')}", show_header=False)
    table.add_column(style="bold cyan")
    table.add_column()
    table.add_row("daemon", daemon_state)
    table.add_row("project root", str(data.get("project_root")))
    table.add_row("files indexed", str(data.get("files_indexed")))
    table.add_row("chunks", str(data.get("chunks")))
    table.add_row("memories", str(data.get("memories")))
    table.add_row("last indexed", str(data.get("last_indexed") or "never"))
    table.add_row("embeddings", str(data.get("embedding_backend")))
    table.add_row("vector store", str(data.get("vector_backend")))
    if data.get("storage_human"):
        table.add_row("local storage", str(data.get("storage_human")))
    if data.get("git_branch"):
        table.add_row("git branch", str(data.get("git_branch")))
    console.print(table)
    if "hash" in str(data.get("embedding_backend", "")).lower():
        from rich.markup import escape

        console.print(f"[yellow]![/yellow] {escape(_DEGRADED_MSG)}")
    if data.get("embedder_changed_from"):
        console.print(
            "[yellow]![/yellow] the embedding backend changed since this project was "
            f"indexed (was: {data['embedder_changed_from']}) — old and new vectors are "
            "incompatible. Run [bold]dot sync --force[/bold] to re-embed everything."
        )


@app.command()
def ask(
    question: str = typer.Argument(..., help="Natural-language question about the codebase"),
    fmt: str = typer.Option("markdown", "--fmt", help="markdown | claude | copilot | raw"),
    file: str | None = typer.Option(None, "--file", help="Anchor file for proximity ranking"),
) -> None:
    """Query your codebase in natural language."""
    config = _load_config()
    response = _try_api(
        config, "POST", "/ask",
        json={"question": question, "current_file": file, "fmt": fmt},
    )
    if response is not None:
        output = response.json() if fmt == "raw" else response.text
    else:
        from dot.context.formatter import context_to_dict, format_context

        daemon = _local_daemon(config)
        context = daemon.assembler.assemble(question, current_file=file)
        output = context_to_dict(context) if fmt == "raw" else format_context(context, fmt)
    if isinstance(output, dict):
        console.print_json(json.dumps(output))
    else:
        console.print(output)
    _warn_if_degraded_embedder()


@app.command()
def inject(
    query: str = typer.Argument("", help="Optional query to focus the context"),
    file: str | None = typer.Option(None, "--file", help="Current file"),
    fmt: str = typer.Option("claude", "--fmt", help="claude | copilot | markdown | raw"),
    budget: int | None = typer.Option(None, "--budget", help="Token budget"),
    profile: str | None = typer.Option(None, "--profile", help="quick-assist | deep-dive"),
) -> None:
    """Assemble context and print it — pipe into any AI tool."""
    config = _load_config()
    params = {"query": query, "fmt": fmt}
    if file:
        params["file"] = file
    if budget:
        params["token_budget"] = budget
    if profile:
        params["profile"] = profile
    response = _try_api(config, "GET", "/context", params=params)
    if response is not None:
        sys.stdout.write(response.text + "\n")
        return
    from dot.context.formatter import format_context

    daemon = _local_daemon(config)
    context = daemon.assembler.assemble(query, current_file=file, token_budget=budget, profile=profile)
    sys.stdout.write(format_context(context, fmt) + "\n")


@app.command()
def sync(force: bool = typer.Option(False, "--force", help="Re-index unchanged files too")) -> None:
    """Force a re-index of the current project."""
    config = _load_config()
    response = _try_api(config, "POST", "/sync", json={"force": force})
    if response is not None:
        console.print("[green]✓[/green] sync started on the running daemon")
        return
    console.print("daemon not running — syncing in-process…")
    result = _sync_with_progress(_local_daemon(config), force=force)
    console.print(
        f"[green]✓[/green] {result['files_indexed']} files indexed, "
        f"{result['chunks_written']} chunks, {result['decisions_captured']} decisions"
    )


@app.command()
def capture() -> None:
    """Capture decisions from Claude Code session transcripts (on-demand scan).

    Reads local JSONL transcripts (``~/.claude`` or ``$CLAUDE_CONFIG_DIR``)
    for the current project and feeds decision-bearing turns through Dot's
    existing capture pipeline. Incremental and idempotent — safe to re-run.
    Enable with ``dot init --conversations`` (off by default, no network).
    """
    config = _load_config()
    if not config.capture_conversations:
        console.print(
            "[yellow]conversation capture is off[/yellow] — enable with "
            "[bold]dot init --conversations[/bold] (local ~/.claude only, opt-in, no network)"
        )
        return
    response = _try_api(config, "POST", "/conversations/scan")
    if response is not None:
        result = response.json()
    else:
        console.print("daemon not running — scanning in-process…")
        result = _local_daemon(config).scan_conversations()
    console.print(
        f"[green]✓[/green] scanned {result.get('transcripts_scanned', 0)} transcripts, "
        f"{result.get('decisions_captured', 0)} decisions captured "
        f"({result.get('newly_captured', 0)} new this run)"
    )
    if result.get("errors"):
        console.print(f"[yellow]![/yellow] {result['errors']} transcript(s) failed (see daemon log)")


@app.command()
def handoff(
    plan: str | None = typer.Argument(
        None, help="The plan text. Omit to read from stdin (pipe a plan file in)."
    ),
    label: str = typer.Option("", "--label", help="Short label, e.g. 'billing refactor'"),
    file: Path | None = typer.Option(None, "--file", help="Read the plan from a file"),
) -> None:
    """Hand off a plan so another AI tool can build from it.

    The plan is stored verbatim and durably (exempt from decay); every tool
    reading from Dot — Copilot, Cursor, a fresh Claude session — sees it as
    the active plan until a new handoff supersedes it.
    """
    if file is not None:
        content = file.read_text(encoding="utf-8", errors="replace")
    elif plan is not None:
        content = plan
    elif not sys.stdin.isatty():
        content = sys.stdin.read()
    else:
        console.print("[red]No plan given.[/red] Pass it as an argument, --file, or pipe it in.")
        raise typer.Exit(1)
    content = content.strip()
    if len(content) < 3:
        console.print("[red]Plan is empty — nothing handed off.[/red]")
        raise typer.Exit(1)
    if label:
        content = f"# Plan: {label}\n\n{content}"

    config = _load_config()
    response = _try_api(
        config, "POST", "/memory",
        json={"content": content, "kind": "plan", "source": "cli-handoff"},
    )
    if response is None:
        _local_daemon(config).store.add_memory(
            content=content, kind="plan", source="cli-handoff"
        )
    console.print(
        "[green]✓[/green] plan handed off — it's now the active plan for every tool "
        "reading from Dot (supersedes any previous plan)."
    )


@plan_app.command("show")
def plan_show(
    fmt: str = typer.Option("text", "--fmt", help="text | json"),
) -> None:
    """Print the active handoff plan, if any."""
    config = _load_config()
    rows = _memory_rows(config, kind="plan", limit=1)
    if rows is None:
        plan = _local_daemon(config).store.latest_plan()
        rows = [_memory_to_row(plan)] if plan else []
    if not rows:
        console.print("no active plan — hand one off with `dot handoff` or the dot_handoff MCP tool")
        raise typer.Exit(1)
    row = rows[0]
    if fmt == "json":
        console.print_json(json.dumps(row))
        return
    date = (row.get("created_at") or "")[:10]
    console.print(f"[dim]{date} · {row['source']}[/dim]\n")
    console.print(row["content"])


@app.command()
def forget(pattern: str = typer.Argument(..., help="Regex/substring to match memories")) -> None:
    """Remove memories matching a pattern."""
    config = _load_config()
    rows = _memory_rows(config, limit=10_000)
    store = None
    if rows is None:
        store = _local_daemon(config).store
        rows = [_memory_to_row(m) for m in store.list_memories(limit=10_000)]
    matches = [row for row in rows if pattern.lower() in row["content"].lower()]
    if not matches:
        console.print("no matching memories")
        return
    for row in matches[:10]:
        console.print(f"  [dim]{row['id'][:8]}[/dim] {' '.join(row['content'].split())[:90]}")
    if len(matches) > 10:
        console.print(f"  … and {len(matches) - 10} more")
    if not typer.confirm(f"Delete {len(matches)} memories?"):
        raise typer.Abort()
    if store is None:
        response = _try_api(config, "POST", "/memory/forget", json={"pattern": pattern})
        removed = response.json()["removed"] if response is not None else 0
    else:
        removed = store.forget_pattern(pattern)
    console.print(f"[green]✓[/green] forgot {removed} memories")


@app.command("import")
def import_cmd(
    file: Path | None = typer.Argument(
        None,
        help="Memories file to import (.json from `dot memory export`, or .jsonl). "
        "Default: the project's shared dot-memories.jsonl",
    ),
) -> None:
    """Import memories into this project (shared team file, or an exported file)."""
    import httpx

    from dot.memory.shared import import_file, import_shared

    config = _load_config()
    source = "dot-memories.jsonl" if file is None else str(file)
    try:
        response = httpx.post(
            _api_base(config) + "/memory/import",
            json={"path": str(file.resolve()) if file else None},
            timeout=60.0,
        )
    except (httpx.ConnectError, httpx.ConnectTimeout):
        response = None
    if response is not None:
        if response.status_code == 400:
            console.print(f"[red]{response.json()['detail']}[/red]")
            raise typer.Exit(1)
        response.raise_for_status()
        imported = response.json()["imported"]
        if imported:
            console.print(f"[green]✓[/green] imported {imported} memories from {source}")
        else:
            console.print(f"nothing new to import from {source}")
        return
    store = _local_daemon(config).store
    if file is None:
        imported = import_shared(store, config)
    else:
        try:
            imported = import_file(store, file)
        except (FileNotFoundError, ValueError) as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(1) from exc
        source = str(file)
    if imported:
        console.print(f"[green]✓[/green] imported {imported} memories from {source}")
    else:
        console.print(f"nothing new to import from {source}")


@app.command()
def copy(
    pattern: str | None = typer.Argument(
        None, help="Regex/substring filter on content, e.g. 'auth' or a memory topic"
    ),
    kind: str | None = typer.Option(
        None, "--kind", help="Restrict to one kind (default: everything but raw conversations)"
    ),
    output: Path | None = typer.Option(
        None, "--output", "-o", help="Write here instead of the shared clipboard (- for stdout)"
    ),
) -> None:
    """Copy a curated slice of this project's memory to the Dot clipboard.

    Writes to a machine-global file (~/.dot/clipboard.json, override with
    DOT_HOME) — no git required. `cd` into another project and `dot paste`
    to carry a plan, decisions, or notes across projects or sessions.
    """
    import httpx

    config = _load_config()
    try:
        response = httpx.get(
            _api_base(config) + "/memory/copy",
            params={"pattern": pattern, "kind": kind, "write": output is None},
            timeout=60.0,
        )
    except (httpx.ConnectError, httpx.ConnectTimeout):
        response = None
    if response is not None:
        if response.status_code == 400:
            console.print(f"[red]{response.json()['detail']}[/red]")
            raise typer.Exit(1)
        response.raise_for_status()
        bundle = response.json()
    else:
        from dot.memory.portable import build_bundle

        try:
            bundle = build_bundle(_local_daemon(config).store, config, pattern=pattern, kind=kind)
        except re.error as exc:
            console.print(f"[red]bad pattern: {exc}[/red]")
            raise typer.Exit(1) from exc
        if output is None:
            from dot.memory.portable import write_bundle

            write_bundle(bundle)

    count = len(bundle["memories"])
    if count == 0:
        console.print("[yellow]nothing matched — clipboard left untouched[/yellow]")
        raise typer.Exit(1)
    if output is not None and str(output) == "-":
        console.print_json(json.dumps(bundle))
    elif output is not None:
        output.write_text(json.dumps(bundle, indent=2, ensure_ascii=False), encoding="utf-8")
        console.print(f"[green]✓[/green] copied {count} memories to {output}")
    else:
        from dot.memory.portable import clipboard_path

        console.print(
            f"[green]✓[/green] copied {count} memories to the clipboard "
            f"({clipboard_path()}) — `dot paste` in another project to bring them over"
        )


@app.command()
def paste(
    file: Path | None = typer.Option(
        None, "--file", "-f", help="Read a bundle from here instead of the clipboard"
    ),
) -> None:
    """Paste the last `dot copy` bundle into this project. Idempotent."""
    import httpx

    config = _load_config()
    if file is not None:
        from dot.memory.portable import read_bundle

        try:
            bundle = read_bundle(file)
        except FileNotFoundError:
            console.print(f"[red]{file} not found[/red]")
            raise typer.Exit(1) from None
        response = _try_api(config, "POST", "/memory/paste", json={"bundle": bundle})
        if response is not None:
            data = response.json()
        else:
            from dot.memory.portable import paste_bundle

            data = {
                "imported": paste_bundle(_local_daemon(config).store, bundle),
                "origin_project": bundle.get("origin_project"),
            }
    else:
        try:
            response = httpx.post(_api_base(config) + "/memory/paste", timeout=60.0)
        except (httpx.ConnectError, httpx.ConnectTimeout):
            response = None
        if response is not None:
            if response.status_code == 400:
                console.print(f"[red]{response.json()['detail']}[/red]")
                raise typer.Exit(1)
            response.raise_for_status()
            data = response.json()
        else:
            from dot.memory.portable import paste_bundle, read_bundle

            try:
                bundle = read_bundle()
            except FileNotFoundError:
                console.print(
                    "[red]nothing on the clipboard[/red] — run `dot copy` in another project first"
                )
                raise typer.Exit(1) from None
            data = {
                "imported": paste_bundle(_local_daemon(config).store, bundle),
                "origin_project": bundle.get("origin_project"),
            }

    origin = f" from {data['origin_project']}" if data.get("origin_project") else ""
    if data["imported"]:
        console.print(f"[green]✓[/green] pasted {data['imported']} memories{origin}")
    else:
        console.print(f"nothing new to paste{origin}")


@app.command()
def mcp(
    project: Path | None = typer.Option(None, "--project", help="Project root"),
) -> None:
    """Run the MCP server on stdio (used by Claude Code via .mcp.json)."""
    from dot.integrations.mcp import serve

    config = _load_config(project, require_init=False)
    serve(config.project_root)


@app.command("hook-todo", hidden=True)
def hook_todo(
    project: Path | None = typer.Option(None, "--project", help="Project root"),
) -> None:
    """PostToolUse(TodoWrite) hook: record the live todo list as the active plan.

    Reads Claude Code's hook payload (JSON) on stdin. Best-effort and
    non-blocking: with no daemon up, no todos, or no Dot project, it exits
    quietly without touching anything — so it never slows Claude down.
    """
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        return
    todos = (payload.get("tool_input") or {}).get("todos") or []
    if not todos:
        return

    mark = {"completed": "x", "in_progress": "»", "pending": " "}
    lines = []
    for todo in todos:
        text = (todo.get("content") or todo.get("activeForm") or "").strip()
        if text:
            lines.append(f"- [{mark.get(todo.get('status', 'pending'), ' ')}] {text}")
    if not lines:
        return
    content = "# Plan (live, from Claude Code)\n\n" + "\n".join(lines)
    _hook_post_plan(project, content, source="claude-code-todo")


@app.command("hook-plan", hidden=True)
def hook_plan(
    project: Path | None = typer.Option(None, "--project", help="Project root"),
) -> None:
    """PostToolUse(ExitPlanMode) hook: record the approved plan-mode plan.

    Plan mode never calls TodoWrite, so without this hook a plan written in
    Claude Code's plan mode would never reach Dot. Reads the hook payload
    (JSON) on stdin; the plan text is in tool_input.plan. Best-effort and
    non-blocking, like hook-todo.
    """
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        return
    plan = ((payload.get("tool_input") or {}).get("plan") or "").strip()
    if len(plan) < 3:
        return
    content = "# Plan (from Claude Code plan mode)\n\n" + plan
    _hook_post_plan(project, content, source="claude-code-plan-mode")


def _hook_post_plan(project: Path | None, content: str, source: str) -> None:
    """Post a captured plan through a running daemon; skip quietly otherwise.

    Recording only through the daemon (warm embedder, single writer) keeps
    hooks fast. If nothing's up, manual handoff still covers it.
    """
    root = project or find_project_root()
    if root is None:
        return
    config = ProjectConfig.load(Path(root))
    if not config.dot_dir.exists():
        return

    from dot.daemon import read_pid_file

    info = read_pid_file(config)
    port = info[1] if info else config.api_port
    import httpx

    try:
        httpx.post(
            f"http://{config.api_host}:{port}/memory",
            json={"content": content, "kind": "plan", "source": source},
            timeout=5.0,
        )
    except Exception:  # noqa: BLE001 -- a hook must never break the tool that calls it
        pass


@app.command()
def dashboard() -> None:
    """Open the web dashboard."""
    import webbrowser

    config = _load_config()
    url = f"{_api_base(config)}/ui"
    if _try_api(config, "GET", "/status") is None:
        console.print("[yellow]daemon not running[/yellow] — start it with `dot daemon start`")
        raise typer.Exit(1)
    console.print(f"opening {url}")
    webbrowser.open(url)


# ----------------------------------------------------------------------
# dot memory …
# ----------------------------------------------------------------------
@memory_app.command("list")
def memory_list(
    kind: str | None = typer.Option(None, help="decision | rejected | action_item | note | agent_note"),
    query: str | None = typer.Option(None, "--query", "-q", help="Semantic search"),
    limit: int = typer.Option(20, help="Max results"),
) -> None:
    """Browse captured memories."""
    config = _load_config()
    rows = _memory_rows(config, kind=kind, query=query, limit=limit)
    if rows is None:
        store = _local_daemon(config).store
        memories = (
            store.query_memories(query, n=limit) if query else store.list_memories(kind, limit)
        )
        rows = [_memory_to_row(m) for m in memories]
    if not rows:
        console.print("no memories yet — they accrue from git commits, comments, and captures")
        return
    table = Table(title="Memories")
    table.add_column("id", style="dim", width=8)
    table.add_column("kind", style="cyan")
    table.add_column("content", max_width=80)
    table.add_column("weight", justify="right")
    table.add_column("source", style="dim")
    for row in rows:
        table.add_row(
            row["id"][:8], row["kind"],
            " ".join(row["content"].split())[:120],
            f"{row['weight']:.2f}", row["source"],
        )
    console.print(table)


def _capture_memory(
    content: str, kind: str, source: str, file: str = "", tags: list[str] | None = None,
    share: bool = False,
) -> None:
    """Record one memory through the daemon (or local store) and print the result."""
    from dot.config import SHARED_MEMORIES_FILE

    config = _load_config()
    response = _try_api(
        config, "POST", "/memory",
        json={"content": content, "kind": kind, "source": source,
              "file_path": file, "tags": tags or [], "share": share},
    )
    if response is not None:
        data = response.json()
        console.print(f"[green]✓[/green] captured {data['id'][:8]} ({data['kind']})")
        shared = data.get("shared", False)
    else:
        from dot.memory.shared import export_memory

        memory = _local_daemon(config).store.add_memory(
            content=content, kind=kind, source=source, file_path=file, tags=tags or []
        )
        console.print(f"[green]✓[/green] captured {memory.memory_id[:8]} ({kind})")
        shared = share and export_memory(config, memory)
    if shared:
        console.print(
            f"[green]✓[/green] shared — commit [bold]{SHARED_MEMORIES_FILE}[/bold] "
            "to publish it to your team"
        )


@memory_app.command("add")
def memory_add(
    content: str = typer.Argument(..., help="The decision/note to remember"),
    kind: str = typer.Option("decision", help="decision | rejected | action_item | note | agent_note"),
    file: str = typer.Option("", "--file", help="Related file path"),
    tag: list[str] = typer.Option([], "--tag", help="Tags (repeatable)"),
    share: bool = typer.Option(
        False, "--share", help="Also append to dot-memories.jsonl so teammates get it"
    ),
) -> None:
    """Capture a decision manually."""
    _capture_memory(content, kind=kind, source="manual", file=file, tags=tag, share=share)


@app.command("add")
def add(
    content: str = typer.Argument(..., help="What was decided, and why"),
    kind: str = typer.Option(
        "decision", help="decision | rejected | action_item | note | agent_note"
    ),
    source: str = typer.Option(
        "manual", "--as", "--source",
        help="Who is recording this, e.g. 'cursor', 'copilot', 'ci' — shows up as provenance",
    ),
    file: str = typer.Option("", "--file", help="Related file path"),
    tag: list[str] = typer.Option([], "--tag", help="Tags (repeatable)"),
    share: bool = typer.Option(
        False, "--share", help="Also append to dot-memories.jsonl so teammates get it"
    ),
) -> None:
    """Record a decision — the one-word front door, for humans and agents alike.

    Any tool that can run a shell command can write to Dot's shared memory:
    `dot add "chose SQLite over Postgres: zero-config local-first" --as cursor`.
    """
    _capture_memory(content, kind=kind, source=source, file=file, tags=tag, share=share)


@app.command("note")
def note(
    content: str = typer.Argument(..., help="The note to leave for other agents/sessions"),
    source: str = typer.Option(
        "agent", "--as", "--source",
        help="Which agent/tool is writing, e.g. 'claude-code', 'cursor', 'copilot'",
    ),
    file: str = typer.Option("", "--file", help="Related file path"),
    share: bool = typer.Option(False, "--share", help="Also share via dot-memories.jsonl"),
) -> None:
    """Leave an agent note: working context for the next agent or session.

    Agent notes get their own section in assembled context and DECISIONS.md —
    observations, gotchas, and state ("tests fail without the daemon up",
    "auth refactor half-done, resume at api.py") that aren't decisions but
    save the next agent from rediscovering them.
    """
    _capture_memory(content, kind="agent_note", source=source, file=file, share=share)


@memory_app.command("share")
def memory_share(
    memory_id: str = typer.Argument(..., help="Memory id (prefix ok) to share with the team"),
) -> None:
    """Append an existing memory to dot-memories.jsonl for the team."""
    import httpx

    from dot.config import SHARED_MEMORIES_FILE
    from dot.memory.shared import export_memory

    config = _load_config()
    try:
        response = httpx.post(
            _api_base(config) + f"/memory/{memory_id}/share", timeout=60.0
        )
    except (httpx.ConnectError, httpx.ConnectTimeout):
        response = None
    if response is not None:
        if response.status_code == 404:
            console.print("[red]no memory with that id[/red]")
            raise typer.Exit(1)
        if response.status_code == 409:
            console.print(f"[red]{response.json()['detail']}; be more specific[/red]")
            raise typer.Exit(1)
        response.raise_for_status()
        data = response.json()
        if data["shared"]:
            console.print(
                f"[green]✓[/green] shared {data['id'][:8]} — commit "
                f"[bold]{SHARED_MEMORIES_FILE}[/bold] to publish it"
            )
        else:
            console.print("[yellow]already shared[/yellow]")
        return
    store = _local_daemon(config).store
    candidates = [
        m for m in store.list_memories(limit=10_000, include_archived=True)
        if m.memory_id.startswith(memory_id)
    ]
    if not candidates:
        console.print("[red]no memory with that id[/red]")
        raise typer.Exit(1)
    if len(candidates) > 1:
        console.print(f"[red]{len(candidates)} memories match that prefix; be more specific[/red]")
        raise typer.Exit(1)
    if export_memory(config, candidates[0]):
        console.print(
            f"[green]✓[/green] shared {candidates[0].memory_id[:8]} — commit "
            f"[bold]{SHARED_MEMORIES_FILE}[/bold] to publish it"
        )
    else:
        console.print("[yellow]already shared[/yellow]")


@memory_app.command("pull")
def memory_pull() -> None:
    """Import shared memories from dot-memories.jsonl (after a git pull)."""
    config = _load_config()
    response = _try_api(config, "POST", "/memory/import", json={"path": None})
    if response is not None:
        imported = response.json()["imported"]
    else:
        from dot.memory.shared import import_shared

        imported = import_shared(_local_daemon(config).store, config)
    if imported:
        console.print(f"[green]✓[/green] imported {imported} shared memories")
    else:
        console.print("nothing new to import")


@memory_app.command("export")
def memory_export(
    output: Path | None = typer.Option(None, "--output", "-o"),
    md: bool = typer.Option(
        False, "--md",
        help="Write a human-readable DECISIONS.md instead of JSON. The daemon "
        "keeps it fresh hourly once it exists — commit it to share the log.",
    ),
) -> None:
    """Export all memories as structured JSON, or as a committable DECISIONS.md."""
    config = _load_config()
    if md:
        from dot.memory.decision_log import render_decision_log, write_decision_log

        store = _local_daemon(config).store
        if output is not None:
            output.write_text(render_decision_log(store), encoding="utf-8")
            path = output
        else:
            path = write_decision_log(store, config)
        console.print(
            f"[green]✓[/green] wrote {path} — commit it to share the decision log; "
            "the daemon refreshes it hourly while it exists"
        )
        return
    output = output or Path("dot-memories.json")
    response = _try_api(config, "GET", "/memory/export")
    if response is not None:
        payload = response.json()
    else:
        store = _local_daemon(config).store
        payload = {"project": config.project_name, "memories": store.export_memories()}
    output.write_text(json.dumps(payload, indent=2))
    console.print(f"[green]✓[/green] exported {len(payload['memories'])} memories to {output}")


@memory_app.command("delete")
def memory_delete(memory_id: str = typer.Argument(..., help="Memory id (prefix ok)")) -> None:
    """Forget a single memory by id."""
    config = _load_config()
    rows = _memory_rows(config, limit=10_000, include_archived=True)
    if rows is not None:
        ids = [row["id"] for row in rows if row["id"].startswith(memory_id)]
        delete = lambda mid: _try_api(config, "DELETE", f"/memory/{mid}")  # noqa: E731
    else:
        store = _local_daemon(config).store
        ids = [m.memory_id for m in store.list_memories(limit=10_000, include_archived=True)
               if m.memory_id.startswith(memory_id)]
        delete = store.delete_memory
    if not ids:
        console.print("[red]no memory with that id[/red]")
        raise typer.Exit(1)
    if len(ids) > 1:
        console.print(f"[red]{len(ids)} memories match that prefix; be more specific[/red]")
        raise typer.Exit(1)
    delete(ids[0])
    console.print(f"[green]✓[/green] deleted {ids[0][:8]}")


# ----------------------------------------------------------------------
# dot daemon …
# ----------------------------------------------------------------------
@daemon_app.command("run")
def daemon_run(
    project: Path | None = typer.Option(None, "--project", help="Project root"),
    port: int = typer.Option(DEFAULT_PORT, "--port"),
) -> None:
    """Run the daemon in the foreground."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    config = _load_config(project)
    from dot.daemon import Daemon

    Daemon(config).run(port=port)


@daemon_app.command("start")
def daemon_start(
    project: Path | None = typer.Option(None, "--project", help="Project root"),
    port: int = typer.Option(DEFAULT_PORT, "--port"),
) -> None:
    """Start the daemon in the background."""
    from dot.daemon import is_running

    config = _load_config(project)
    if is_running(config):
        console.print("[yellow]daemon already running[/yellow]")
        return
    log_path = config.dot_dir / "daemon.log"

    # Detach the child so it outlives this shell. start_new_session is
    # Unix-only; on Windows use the equivalent process-creation flags.
    popen_kwargs: dict = {}
    if sys.platform == "win32":
        popen_kwargs["creationflags"] = (
            subprocess.CREATE_NEW_PROCESS_GROUP | 0x00000008  # DETACHED_PROCESS
        )
    else:
        popen_kwargs["start_new_session"] = True

    with open(log_path, "ab") as log_file:
        process = subprocess.Popen(
            [sys.executable, "-m", "dot.cli", "daemon", "run",
             "--project", str(config.project_root), "--port", str(port)],
            stdout=log_file, stderr=log_file,
            **popen_kwargs,
        )

    # Don't report success blindly: a port clash, bad config, or import error
    # would kill the child immediately. Give it a moment, then verify.
    import time as _time

    for _ in range(20):  # up to ~2s
        if process.poll() is not None:
            break
        _time.sleep(0.1)

    if process.poll() is not None and process.returncode != 0:
        console.print("[red]✗ daemon failed to start.[/red] Last log lines:")
        try:
            tail = log_path.read_text(errors="replace").splitlines()[-15:]
            for line in tail:
                console.print(f"  [dim]{line}[/dim]")
        except OSError:
            pass
        console.print(f"\nFull log: {log_path}. Try [bold]dot doctor[/bold] to diagnose.")
        raise typer.Exit(1)

    if process.poll() is not None and process.returncode == 0:
        # The child exited cleanly without staying up: a daemon for this
        # project was already listening, so it declined to start a duplicate.
        console.print(
            "[yellow]daemon already running for this project[/yellow] — "
            "[bold]dot status[/bold] shows the port"
        )
        return

    console.print(
        f"[green]✓[/green] daemon started (pid {process.pid}) — logs at {log_path}\n"
        f"  requested port {port}; if busy the next free port is used — "
        "[bold]dot status[/bold] shows the actual one"
    )


@daemon_app.command("stop")
def daemon_stop(project: Path | None = typer.Option(None, "--project")) -> None:
    """Stop the background daemon."""
    import signal as signal_module

    from dot.daemon import read_pid_file, remove_pid_file

    config = _load_config(project)
    info = read_pid_file(config)
    if info is None:
        console.print("daemon not running")
        return
    pid, _port = info
    try:
        os.kill(pid, signal_module.SIGTERM)
        console.print(f"[green]✓[/green] stopped daemon (pid {pid})")
    except ProcessLookupError:
        console.print("daemon process already gone")
    remove_pid_file(config)


@daemon_app.command("install-service")
def daemon_install_service(project: Path | None = typer.Option(None, "--project")) -> None:
    """Install Dot as a user-level system service (launchd/systemd)."""
    from dot.daemon import install_service

    config = _load_config(project)
    try:
        path = install_service(config)
    except RuntimeError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1) from exc
    console.print(f"[green]✓[/green] wrote {path}")
    if sys.platform == "darwin":
        console.print(f"enable with: [bold]launchctl load {path}[/bold]")
    else:
        console.print(
            f"enable with: [bold]systemctl --user enable --now {path.stem}.service[/bold]"
        )


if __name__ == "__main__":
    app()
