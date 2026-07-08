"""Agent surface: plan-mode capture hook, `dot add` / `dot note`, agent notes,
memory-overlay graph."""

import json

from typer.testing import CliRunner

from dot.cli import app
from dot.memory.decision_log import render_decision_log
from dot.memory.store import Store

runner = CliRunner()


# ----------------------------------------------------------------------
# Plan-mode capture (ExitPlanMode hook)
# ----------------------------------------------------------------------
def test_hook_plan_posts_plan_mode_plan(project, monkeypatch):
    """`dot hook-plan` extracts tool_input.plan and posts it as the active plan."""
    import httpx

    posted = {}

    def fake_post(url, json=None, timeout=None):
        posted["url"] = url
        posted["json"] = json

    monkeypatch.setattr(httpx, "post", fake_post)
    payload = {
        "tool_name": "ExitPlanMode",
        "tool_input": {"plan": "1. add endpoint\n2. write tests"},
    }
    result = runner.invoke(
        app, ["hook-plan", "--project", project.project_root], input=json.dumps(payload)
    )
    assert result.exit_code == 0, result.output
    assert posted["json"]["kind"] == "plan"
    assert posted["json"]["source"] == "claude-code-plan-mode"
    assert "add endpoint" in posted["json"]["content"]


def test_hook_plan_ignores_empty_and_garbage(project, monkeypatch):
    import httpx

    def fail_post(*args, **kwargs):  # pragma: no cover - must not be called
        raise AssertionError("nothing should be posted")

    monkeypatch.setattr(httpx, "post", fail_post)
    for stdin in ["", "not json", json.dumps({"tool_input": {"plan": ""}})]:
        result = runner.invoke(
            app, ["hook-plan", "--project", project.project_root], input=stdin
        )
        assert result.exit_code == 0


def test_claude_install_writes_both_capture_hooks(project, tmp_path):
    from dot.integrations import claude

    claude.install(project)
    settings = json.loads((tmp_path / ".claude" / "settings.json").read_text())
    matchers = {entry["matcher"] for entry in settings["hooks"]["PostToolUse"]}
    assert matchers == {"TodoWrite", "ExitPlanMode"}


def test_claude_install_upgrades_todo_only_settings(project, tmp_path):
    """Existing installs that only match TodoWrite gain ExitPlanMode on re-init."""
    from dot.integrations import claude

    settings_dir = tmp_path / ".claude"
    settings_dir.mkdir()
    (settings_dir / "settings.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "PostToolUse": [
                        {
                            "matcher": "TodoWrite",
                            "hooks": [{"type": "command", "command": "dot hook-todo"}],
                        }
                    ]
                }
            }
        )
    )
    actions = claude.install(project)
    assert any("ExitPlanMode" in action for action in actions)
    settings = json.loads((settings_dir / "settings.json").read_text())
    matchers = [entry["matcher"] for entry in settings["hooks"]["PostToolUse"]]
    assert matchers.count("TodoWrite") == 1  # not duplicated
    assert "ExitPlanMode" in matchers


# ----------------------------------------------------------------------
# dot add / dot note
# ----------------------------------------------------------------------
def test_dot_add_records_decision_with_source(project, monkeypatch):
    monkeypatch.chdir(project.project_root)
    result = runner.invoke(app, ["add", "Chose SQLite over Postgres", "--as", "cursor"])
    assert result.exit_code == 0, result.output
    assert "captured" in result.output

    store = Store(project)
    memories = store.list_memories(kind="decision")
    assert any(
        "SQLite over Postgres" in m.content and m.source == "cursor" for m in memories
    )


def test_dot_note_records_agent_note(project, monkeypatch):
    monkeypatch.chdir(project.project_root)
    result = runner.invoke(
        app, ["note", "auth refactor half-done, resume at api.py", "--as", "copilot"]
    )
    assert result.exit_code == 0, result.output

    store = Store(project)
    notes = store.list_memories(kind="agent_note")
    assert len(notes) == 1
    assert notes[0].source == "copilot"


# ----------------------------------------------------------------------
# Agent notes in context + DECISIONS.md
# ----------------------------------------------------------------------
def test_agent_notes_get_their_own_context_section(project, daemon):
    from dot.context.assembler import ContextAssembler
    from dot.context.formatter import format_context

    daemon.full_sync()
    daemon.store.add_memory(
        content="tests fail without the daemon up", kind="agent_note", source="cursor"
    )
    daemon.store.add_memory(
        content="Chose Decimal over float for money", kind="decision", source="manual"
    )

    context = ContextAssembler(daemon.store, project).assemble(query="payments")
    claude_fmt = format_context(context, "claude")
    assert "<agent_notes>" in claude_fmt
    assert 'from="cursor"' in claude_fmt

    markdown = format_context(context, "markdown")
    assert "### Agent notes" in markdown

    copilot = format_context(context, "copilot")
    assert "[note from cursor]" in copilot


def test_agent_notes_surface_even_without_query_match(project, daemon):
    """Fresh notes are session context — included regardless of semantic match."""
    from dot.context.assembler import ContextAssembler

    daemon.full_sync()
    daemon.store.add_memory(
        content="zzz unrelated gotcha about CI runners", kind="agent_note", source="ci"
    )
    context = ContextAssembler(daemon.store, project).assemble(query="payments")
    assert any(m.kind == "agent_note" for m in context.decisions)


def test_decision_log_renders_agent_notes_section(project):
    store = Store(project)
    store.add_memory(content="watch out for the flaky test", kind="agent_note", source="claude-code")
    markdown = render_decision_log(store)
    assert "## Agent notes" in markdown
    assert "watch out for the flaky test" in markdown


# ----------------------------------------------------------------------
# Graph with memory overlay
# ----------------------------------------------------------------------
def test_graph_memory_overlay(project, daemon):
    daemon.full_sync()
    daemon.store.add_memory(
        content="payments must use Decimal",
        kind="decision",
        source="manual",
        file_path="billing/payments.py",
    )

    plain = daemon.store.dependency_graph()
    assert all(node["type"] == "file" for node in plain["nodes"])

    overlay = daemon.store.dependency_graph(include_memories=True)
    memory_nodes = [n for n in overlay["nodes"] if n["type"] == "memory"]
    assert memory_nodes and memory_nodes[0]["label"].startswith("payments must use")
    about_edges = [e for e in overlay["edges"] if e["kind"] == "about"]
    assert about_edges
    assert about_edges[0]["target"].replace("\\", "/") == "billing/payments.py"
