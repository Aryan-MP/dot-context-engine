"""`dot forget` must show exactly what it is about to delete."""

from typer.testing import CliRunner

from dot.cli import app
from dot.memory.store import Store

runner = CliRunner()


def test_forget_preview_lists_every_memory_it_deletes(project, monkeypatch):
    monkeypatch.chdir(project.project_root)
    store = Store(project)
    store.add_memory(content="Use a.b style", kind="decision")
    store.add_memory(content="Use aXb style", kind="decision")  # regex match only
    store.add_memory(content="old a.b plan", kind="plan")  # archived by the next plan
    store.add_memory(content="new plan", kind="plan")

    result = runner.invoke(app, ["forget", "a.b"], input="y\n")
    assert result.exit_code == 0, result.output
    assert "Delete 3 memories?" in result.output
    assert "aXb" in result.output
    assert "forgot 3 memories" in result.output
    assert [m.content for m in Store(project).list_memories(include_archived=True)] == ["new plan"]


def test_forget_accepts_a_regex(project, monkeypatch):
    monkeypatch.chdir(project.project_root)
    Store(project).add_memory(content="Use redis", kind="decision")
    result = runner.invoke(app, ["forget", "redis|memcached"], input="y\n")
    assert "forgot 1 memories" in result.output
