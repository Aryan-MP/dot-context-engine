# Hooks

A hook is a small command another tool runs at a defined moment — Claude Code
runs them around tool calls and sessions, git runs them around commits. Dot uses
hooks to **capture memory automatically** and to **inject context** when work
starts, so you never have to stop and tell it anything. This page covers the
hooks `dot init` installs and how to write your own.

Everything a hook does, it does through one of two stable surfaces:

- the **REST API** on `http://127.0.0.1:7337` (`POST /memory`, `GET /context`, …)
- the **`dot` CLI**, which wraps the same API

Both are local-only. A hook never has to import Dot's internals.

## What `dot init` installs

When the Claude integration is on (`dot init --claude`, or auto-detected), Dot
writes these into the project:

| Hook | Where | What it does |
|------|-------|--------------|
| **SessionStart** | `.claude/settings.json` | `curl`s `GET /context` and injects assembled context when a Claude session begins |
| **PostToolUse · TodoWrite** | `.claude/settings.json` | runs `dot hook-todo`, recording Claude's live todo list as the **active plan** (`kind="plan"`) every time it changes |
| **PostToolUse · ExitPlanMode** | `.claude/settings.json` | runs `dot hook-plan`, recording the **approved plan-mode plan** as the active plan the moment you approve it |
| **post-commit** | `.git/hooks/` | pings `POST /hooks/git/commit` so a decision phrased in a commit message becomes a memory |

These two capture hooks are what make **cross-tool handoff** automatic: plan in
Claude Code, and the plan is already in Dot for Copilot or a terminal agent to
read back — no one has to ask Claude to "record" anything. See
[Integrations](integrations.md) for the handoff flow end to end.

**Why two matchers?** Claude Code produces plans two different ways. In normal
sessions, its live `TodoWrite` todo list *is* the working plan. But in **plan
mode**, Claude never calls TodoWrite — the plan exits through the `ExitPlanMode`
tool when you approve it. Without the second matcher, "plan in Claude's plan
mode, build in another tool" would silently lose the plan. With it, approving a
plan-mode plan is itself the handoff.

### The capture hooks, concretely

`.claude/settings.json`:

```json
{
  "hooks": {
    "PostToolUse": [
      {
        "matcher": "TodoWrite",
        "hooks": [{ "type": "command", "command": "dot hook-todo" }]
      },
      {
        "matcher": "ExitPlanMode",
        "hooks": [{ "type": "command", "command": "dot hook-plan" }]
      }
    ]
  }
}
```

Claude Code pipes the tool payload to the command on stdin as JSON. `dot
hook-todo` reads the todo list from it; `dot hook-plan` reads the approved plan
text (`tool_input.plan`); both `POST` the result as the active plan. They are
**best-effort and non-blocking**: with no daemon up, no payload, or no Dot
project, they exit 0 without doing anything, so they can never slow Claude down.

Already initialized before these hooks existed? Re-run `dot init` — it merges
missing matchers into your existing `.claude/settings.json` without duplicating
what's there.

## Writing your own hook

Any event in any tool can write to Dot. The pattern is always: **on event →
`POST /memory`**.

### Capture a decision when a session ends (Claude Code `Stop`)

A `Stop` hook fires when Claude finishes responding. This one records a one-line
summary you pass it — or wire it to your own extractor:

```json
{
  "hooks": {
    "Stop": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "curl -s --max-time 3 -X POST http://127.0.0.1:7337/memory -H 'content-type: application/json' -d '{\"content\":\"session wrapped: see transcript\",\"kind\":\"note\",\"source\":\"claude-stop\"}' || true"
          }
        ]
      }
    ]
  }
}
```

### Capture from any tool or script

`POST /memory` is the whole interface. From a CI step, a chatbot, a pre-push
hook — anything that can make an HTTP request:

```bash
curl -s -X POST http://127.0.0.1:7337/memory \
  -H 'content-type: application/json' \
  -d '{"content":"Decided to shard by tenant id","kind":"decision","source":"standup"}'
```

Fields (`POST /memory`):

| Field | Values | Notes |
|-------|--------|-------|
| `content` | string (≥ 3 chars) | required; stored verbatim |
| `kind` | `decision` · `rejected` · `action_item` · `note` · `plan` | default `note`. `plan` is durable (never decays) and supersedes the previous plan |
| `source` | string | free-form provenance, e.g. `claude-stop`, `ci`, `standup` |
| `share` | bool | also append to the committed `dot-memories.jsonl` for the team |

### Reading context from a hook

To *inject* context (rather than capture it), `GET /context`:

```bash
# dense, XML-tagged — what Claude parses best
curl -s 'http://127.0.0.1:7337/context?query=auth%20flow&fmt=claude'
```

`fmt` is one of `claude`, `copilot`, `markdown`, `raw`. The active plan, when one
exists, is always included **in full** (it isn't collapsed to a one-line summary
like ranked decisions are).

## Guidelines for hooks

- **Never block the tool.** Use a short `--max-time` / `timeout` and `|| true`
  so a slow or down daemon can't hang the host tool.
- **Best-effort, not transactional.** If the daemon is down, skip quietly; the
  background conversation scan and manual capture still cover you.
- **Pick a clear `source`.** It's how you (and `dot memory list`) tell where a
  memory came from.
- **Use `kind="plan"` for handoffs.** It's durable and supersedes the last plan,
  so the receiving tool always sees the current one.
