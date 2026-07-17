# Changelog

## Unreleased

### Portable context: `dot copy` / `dot paste`

- New `dot copy [pattern]` / `dot paste` commands: carry a curated slice of
  memory (a plan, decisions, agent notes) between projects or machines
  without a shared git history. Writes to a machine-global clipboard file
  (`~/.dot/clipboard.json`, override with `DOT_HOME`) so `dot copy` in one
  project and `dot paste` in another just works — no file path to pass
  around. `--kind`/a content pattern curate what's copied (raw mined
  conversations are excluded by default); `--output`/`--file` support piping
  a bundle to another machine.
- New `GET /memory/copy` and `POST /memory/paste` API endpoints, and a
  `dot_paste` MCP tool so an agent can pull in copied context on its own.
- Reuses the same content-addressed, idempotent import path as
  `dot memory share`/`pull` — pasting the same bundle twice is a no-op.

### Plan mode is now truly captured

- New `ExitPlanMode` PostToolUse hook (`dot hook-plan`): approving a plan in
  Claude Code's **plan mode** records it as the active handoff plan. Previously
  only the `TodoWrite` hook existed, and plan mode never calls TodoWrite — so
  "plan in Claude, build elsewhere" silently lost plan-mode plans.
- `dot init` now *merges* missing capture hooks into an existing
  `.claude/settings.json` instead of skipping when `PostToolUse` already
  exists — re-run it once to upgrade older installs.

### Agent notes + the one-word front door

- `dot add "…" --as <tool>` — top-level decision capture with provenance, so
  any agent or script can write to the shared memory with one word.
- `dot note "…" --as <tool>` — a new `agent_note` memory kind: working context
  (gotchas, half-done state) for whoever picks the work up next. Notes get
  their own **Agent notes** section in assembled context (all formats) and in
  DECISIONS.md, and the freshest notes are always included even when they
  don't match the query.
- New `dot_note` MCP tool; `dot_remember` accepts `kind: agent_note`.
- AGENTS.md and CLAUDE.md templates teach agents `dot add` / `dot note`.

### Graph

- `GET /graph?memories=true` overlays memories as nodes linked to the files
  they were recorded against (`about` edges), so "what do we know about this
  file" is one hop. File-path matching is separator-agnostic.

### Docs

- New [Try it walkthrough](docs/walkthrough.md): one feature, three tools,
  every headline capability exercised in ~15 minutes.

## 0.1.0 — 2026-07-08

First stable release. Dot is now positioned around its flagship flow: **plan in
one AI tool, build in another** — with a shared codebase memory underneath and
a decision log you can actually read.

### Cross-tool handoff (the headline)

- `dot handoff` and `dot plan show` — hand off a plan from any shell; every
  tool reading from Dot sees it as the active plan until a new one supersedes
  it. Plans are stored verbatim and never decay.
- Claude Code hands off automatically: a `TodoWrite` hook mirrors its live
  plan into Dot, and the `dot_handoff` MCP tool records explicit handoffs.
- The context assembler always injects the active plan **in full** (never
  clipped), in every output format, with its own budget slice.

### New integrations

- **AGENTS.md**: `dot init` writes a Dot section into AGENTS.md — every tool
  that reads the standard (Codex, Cursor, Copilot, Windsurf, Aider, Zed, …)
  learns to check the active plan, pull context, and record decisions.
- **Cursor**: `dot init` registers the Dot MCP server in `.cursor/mcp.json`
  (auto-detected, or `--cursor`).
- **DECISIONS.md**: `dot memory export --md` writes a committable, diffable
  decision log — decisions, rejected alternatives, the active plan and its
  superseded lineage. The daemon refreshes it hourly while it exists.

### Retrieval

- **Hybrid search**: BM25 (SQLite FTS5, symbol names weighted 5×) fused with
  vector search via reciprocal-rank fusion, plus a hard boost for exact
  symbol-name matches. Looking up one specific function is now as reliable as
  asking a vague question.
- **Semantic search on the default install**: `fastembed` (ONNX, no torch) is
  now a default dependency — plain `pip install dot-context` gets real
  embeddings. The `[ml]` extra (sentence-transformers) uses the same model
  weights, so upgrading requires no re-index.
- Embedding-backend switches are detected (`.dot/embedder.json`); `dot status`
  warns and `dot sync --force` re-embeds instead of silently mixing vector
  spaces.

### Correctness & robustness

- One writer, always: CLI memory commands route through the running daemon's
  REST API instead of opening a second ChromaDB/SQLite client against a live
  index. Slow writes warn instead of double-writing.
- SQLite WAL mode + busy timeout + an in-process write lock — concurrent
  writers (watcher, scheduler, API, CLI) no longer race.
- The git post-commit hook reads the daemon's real port from
  `.dot/config.json` (multi-project machines pinged the wrong daemon).
- Superseded plans and decay-pruned memories delete their vectors — retrieval
  quality no longer degrades as the store ages.
- Conversation mining only keeps confident matches (≥ 0.7), and git re-mining
  skips already-captured commits.
- First-index shows a real progress bar; ignored directories (node_modules,
  .git, …) are pruned before walking, not after.

### First-run experience

- `dot --version` works (the README said so; now the CLI agrees).
- `dot init` prints a setup summary table, detects Claude Code via the CLI on
  PATH too, and says exactly what was wired or skipped and why.
- `dot doctor` reports the active embedding tier and is linked from the README
  and init output.
- The web dashboard ships inside the wheel — `dot dashboard` works on a plain
  pip install.
- A degraded (hash) embedder is loudly flagged in init, status, and ask.
- Full test suite green on Windows (117 tests), including two long-standing
  Windows-only doctor failures.

### VS Code extension 0.2.0

- Shows the active handoff plan in the sidebar.
- Daemon identity checks: never shows (or feeds Copilot) another project's
  memory; warns on mismatch.
- Resolves the daemon port from `.dot/config.json` instead of assuming 7337.
- Start/Stop Daemon runs the CLI as a child process with real error reporting;
  new `dot.executablePath` setting for venv/pipx installs.

## 0.1.0a2 and earlier

Alpha iterations: initial daemon, indexer, memory store, MCP server, VS Code
extension, Claude Code hooks, and the web dashboard.
