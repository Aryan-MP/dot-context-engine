# Integrations

Dot is model-agnostic: anything that can hit `http://127.0.0.1:7337` can use it.

## Claude Code

`dot init` wires this when it detects Claude usage in the project (a `.claude/`
directory, CLAUDE.md, or .mcp.json - force with `--claude`):

- an **MCP server** registered in `.mcp.json` (`dot mcp` on stdio), giving
  Claude native tools: `dot_context` (retrieve ranked context),
  `dot_remember` (record a decision, optionally `share: true` for the team),
  `dot_note` (leave an agent note for whoever picks the work up next),
  `dot_handoff` (hand a plan to another tool), `dot_paste` (pull in a
  `dot copy` bundle from another project), and `dot_status`. When a daemon
  is running, these tools read and write *through* it, so anything recorded is
  visible to every other tool instantly — no restart
- a **CLAUDE.md section** telling Claude how to query Dot's REST API
- a **SessionStart hook** in `.claude/settings.json` that injects assembled
  context when a session begins
- **PostToolUse hooks** on `TodoWrite` *and* `ExitPlanMode` that record
  Claude's live todo list and its approved plan-mode plans as the active
  handoff plan automatically — see [Hooks](hooks.md)

### Cross-tool handoff

Plan in Claude Code, build in another tool, without re-explaining:

1. Claude plans (its `TodoWrite` list, an approved **plan-mode** plan, or an
   explicit `dot_handoff`). The plan lands in Dot as `kind="plan"` — stored
   verbatim, durable, superseding the previous plan.
2. Switch to Copilot (`#dotContext`), a terminal agent, or a fresh session.
   `GET /context` returns the active plan **in full** at the top of the context.
3. Build from it. The receiving tool never needed the original conversation.

From any shell, the same flow is `dot handoff` (argument, `--file plan.md`, or
piped stdin; `--label` prefixes a title) and `dot plan show` to read the active
plan back. Everything human-readable that Dot knows can also be exported as a
committable log: `dot memory export --md` writes `DECISIONS.md` (decisions,
rejected alternatives, the active plan and its superseded lineage); while that
file exists, the daemon refreshes it hourly.

### Cross-project copy/paste

`dot handoff` moves a plan between tools *in the same project*. `dot copy` /
`dot paste` move memory *between projects or machines*, with no shared git
history required:

```bash
cd ~/work/service-a
dot copy auth              # bundle memories matching "auth" (default: everything but conversation)

cd ~/work/service-b
dot paste                   # imports the bundle; idempotent, safe to re-run
```

The bundle is written to `~/.dot/clipboard.json` (override with `DOT_HOME`),
so `dot copy` in one terminal and `dot paste` in another just works, no file
path to remember. Pass `--kind`/a pattern to `dot copy` to curate, or
`--output -` to pipe the bundle (e.g. to `scp` it to another machine and
`dot paste --file`). The `dot_paste` MCP tool gives an agent the same pull.

Manual usage inside any session:

```bash
curl 'http://127.0.0.1:7337/context?query=how%20does%20billing%20work&fmt=claude'
```

The `claude` format is XML-tagged (`<codebase_context>`, `<decisions>`,
`<code_chunks>`) - dense and structured the way Claude parses best.

### Automatic session capture

Manual transcript pasting is optional now. Opt in once:

```bash
dot init --conversations
```

This sets `capture_conversations` in `.dot/config.json` (off by default). The
daemon then resolves the project's transcript directory (respecting
`CLAUDE_CONFIG_DIR`, falling back to `~/.claude`), watches it for new and
modified `.jsonl` files, and runs an incremental scan roughly every 10
minutes (plus immediately on file events, debounced). On demand:

```bash
dot capture                          # CLI
# or POST /conversations/scan        # REST endpoint, mirrors /sync
```

Capture is strictly local: it reads only `~/.claude` (or `$CLAUDE_CONFIG_DIR`)
for this project, maps sessions via each transcript line's `cwd` field (not
folder-name encoding), drops everything that isn't a decision, and never
sends transcript contents anywhere. It degrades to a silent no-op when
Claude Code isn't installed. Captured decisions surface in `dot memory list`
and `GET /memory` with `source: conversation:<session-id>` and flow into
`/context` assembly like any other memory.

## VS Code + Copilot

Install the extension from `vscode-extension/` (`npm install && npm run compile`,
then F5 or `vsce package`). It provides:

- **sidebar** ("What Dot knows") - decisions and related code for the active file,
  click to jump
- **Language Model tool** - registers `#dotContext` so Copilot Chat (and any LM
  API consumer) can pull project memory on demand
- **decorations** - hover markers on lines with captured decisions
- **commands** - `Dot: Capture This Decision` (one click from any selection or
  chat), `Show Context`, `Force Re-index`, `Start/Stop Daemon`, `Open Dashboard`
- auto-starts the daemon when a `.dot/` workspace opens

For plain Copilot without the extension, the daemon refreshes a Dot-managed
section of `.github/copilot-instructions.md` hourly with the top-weighted
decisions - Copilot picks that file up natively.

## Cursor

`dot init` registers the Dot MCP server in `.cursor/mcp.json` automatically
when a `.cursor/` directory exists (force with `--cursor`). Cursor's agent
gets the same native tools as Claude Code: `dot_context`, `dot_remember`,
`dot_handoff`, `dot_status` — reading and writing through the running daemon.
Cursor also reads AGENTS.md (below), so even without MCP enabled it knows how
to reach Dot.

## AGENTS.md (Codex, Windsurf, Aider, Zed, …)

AGENTS.md is the cross-tool instruction standard read by dozens of agents.
`dot init` adds a Dot section to it (creating the file if needed, `--no-agents-md`
to skip) that teaches every AGENTS.md-reading agent to:

1. check for an active handoff plan before re-planning,
2. pull ranked context from `GET /context`,
3. record decisions back via `POST /memory`.

This is how tools Dot has never heard of become integrated: they read the
standard file, and the standard file points at the daemon.

## Git

`dot init` installs a `post-commit` hook that pings `/hooks/git/commit`, so a
decision phrased in a commit message ("chose X over Y because…") becomes a
memory seconds after you commit. A 15-minute scheduled scan catches anything
the hook misses (rebases, pulls).

## Custom tools

```bash
# raw JSON with scores - build your own prompt
curl 'http://127.0.0.1:7337/context?query=auth&fmt=raw' | jq .

# pipe markdown context into any CLI tool
dot inject "reviewing the cache layer" --fmt markdown | llm "explain risks"

# capture a decision from a script or chat-bot hook
curl -X POST http://127.0.0.1:7337/memory \
  -H 'content-type: application/json' \
  -d '{"content": "Decided to shard by tenant id", "kind": "decision", "source": "standup"}'

# extract decisions from a whole conversation transcript
curl -X POST http://127.0.0.1:7337/memory/conversation \
  -H 'content-type: application/json' \
  -d '{"transcript": "...", "source": "claude-chat"}'
```

Context profiles (`?profile=quick-assist` / `deep-dive`, configurable in
`.dot/config.json`) let different tools request different depths without
coordinating token budgets.
