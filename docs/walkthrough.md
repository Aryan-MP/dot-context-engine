# Try it: one feature, three tools, nothing re-explained

A 15-minute scenario that exercises every headline feature of Dot on a real
project of yours: plan handoff (including plan mode), decisions, agent notes,
the decision log, and the graph. Each step says what to run and what you should
see — if you see it, that feature works on your machine.

You need: `pip install dot-context`, a project to try it on, and Claude Code
(steps 3–4; everything else works with any terminal).

## 1. Wire up

```bash
cd your-project
dot init            # index + wire git hook, CLAUDE.md/AGENTS.md, MCP, Claude hooks
dot daemon start
dot status          # expect: files indexed > 0, daemon running
```

`dot init` is idempotent — re-running it upgrades older installs (for example,
it adds the `ExitPlanMode` plan-capture hook if you initialized before it
existed) without duplicating anything.

## 2. Prove recall

```bash
dot ask "where do we handle <something your project does>?"
```

**Expect:** real files and symbols back, even when your words don't literally
appear in the code. This is the memory-of-the-codebase layer working.

## 3. The flagship: plan in Claude, build anywhere

Open Claude Code in the project and enter **plan mode** (shift+tab). Ask it to
plan something small but real — "plan how we'd add rate limiting to the API".
When it presents the plan, **approve it**. That approval is the handoff: the
`ExitPlanMode` hook records the plan into Dot the moment you accept it. Then,
from a plain terminal (or tomorrow, or another tool):

```bash
dot plan show
```

**Expect:** the exact approved plan, verbatim, with source
`claude-code-plan-mode`. If Claude instead works through a todo list in a
normal session, the `TodoWrite` hook mirrors that live — same command to read
it back.

Now open the tool you *build* with. VS Code's Dot sidebar shows the active
plan; Copilot Chat gets it via `#dotContext`; Cursor and Codex read it through
MCP/AGENTS.md; anything else:

```bash
curl -s 'http://127.0.0.1:7337/context?query=rate%20limiting&fmt=markdown'
```

**Expect:** the plan at the top, in full, followed by relevant code. That's the
tool boundary crossed without re-explaining.

## 4. Decisions and agent notes

Record a decision as yourself, and one as a tool would:

```bash
dot add "Rate limit per API key, not per IP — corporate NATs share IPs"
dot add "Rejected sliding-window counters: too much Redis churn" --kind rejected
```

Agents do the same thing with provenance — Claude Code has the `dot_remember`
and `dot_note` MCP tools, and every AGENTS.md-reading tool is taught to run:

```bash
dot note "rate-limit middleware half-done; token bucket lives in limiter.py" --as cursor
```

Read it all back the way an agent would:

```bash
dot inject "rate limiting" --fmt markdown
```

**Expect:** an **Agent notes** section (the cursor note, with attribution)
separate from **Relevant decisions**. Fresh notes surface even when they don't
match your query — they're session state, not search results.

## 5. The readable log

```bash
dot memory export --md
```

**Expect:** a `DECISIONS.md` in the project root with the active plan, your
decision, the rejected alternative, and the agent note under its own "Agent
notes" heading. Commit it; the daemon keeps it fresh hourly. This is the
part per-tool memory can't give you: a log you can read, diff, and review.

## 6. The graph

```bash
curl -s 'http://127.0.0.1:7337/graph?memories=true' | python -m json.tool | head -40
```

**Expect:** file nodes with import edges, plus your memories as nodes — any
memory recorded with `--file` is linked to its file with an `about` edge, so
"what do we know about this file" is one hop. The dashboard
(`dot dashboard`) visualizes the same data.

## If something doesn't match

`dot doctor` diagnoses Python, the ML stack, the port, git hooks, and daemon
health, and says exactly what to fix. Hooks are best-effort by design: if the
daemon is down when a plan is approved, nothing breaks — `dot handoff --file
plan.md` covers you manually.
