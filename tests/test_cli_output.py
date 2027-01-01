"""The CLI must print stored text as it is: no markup parsing, no wrapping."""

from typer.testing import CliRunner

from dot.cli import app
from dot.memory.store import Store

runner = CliRunner()

PLAN = (
    "- [x] add charge(items: list[int])\n"
    "- [ ] " + "a long step " * 12 + "end\n"
    "- close the [/red] tag :warning:"
)


def test_plan_show_prints_the_plan_verbatim(project, monkeypatch):
    monkeypatch.chdir(project.project_root)
    assert runner.invoke(app, ["handoff"], input=PLAN).exit_code == 0
    shown = runner.invoke(app, ["plan", "show"])
    assert shown.exit_code == 0, shown.output
    assert PLAN in shown.output


def test_ask_keeps_square_brackets_in_code(project, monkeypatch):
    monkeypatch.chdir(project.project_root)
    Store(project).add_memory(content=PLAN, kind="plan")
    result = runner.invoke(app, ["ask", "charge"])
    assert result.exit_code == 0, result.output
    assert PLAN in result.output


def test_memory_list_survives_markup_in_content(project, monkeypatch):
    monkeypatch.chdir(project.project_root)
    Store(project).add_memory(content="use [/foo] and list[int]", kind="decision")
    result = runner.invoke(app, ["memory", "list"])
    assert result.exit_code == 0, result.output
    assert "list[int]" in result.output
