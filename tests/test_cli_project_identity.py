"""A daemon on our port that serves another project must be left alone."""

import httpx
import pytest
from typer.testing import CliRunner

import dot.daemon
from dot.cli import app
from dot.memory.store import Store

runner = CliRunner()


@pytest.fixture
def foreign_daemon(monkeypatch):
    """Another project's daemon answers on our port; record what reaches it."""
    calls = []

    def fake(method, url, **_kwargs):
        calls.append((method, url))
        return httpx.Response(
            200,
            json={"id": "foreign00", "kind": "plan", "imported": 1, "shared": True, "memories": []},
            request=httpx.Request(method, url),
        )

    monkeypatch.setattr(httpx, "request", fake)
    monkeypatch.setattr(httpx, "post", lambda url, **kw: fake("POST", url, **kw))
    monkeypatch.setattr(dot.daemon, "_daemon_project_root", lambda *a, **kw: "/some/other/project")
    return calls


def test_cli_does_not_write_to_another_projects_daemon(project, monkeypatch, foreign_daemon):
    monkeypatch.chdir(project.project_root)
    assert runner.invoke(app, ["handoff", "our plan"]).exit_code == 0
    assert runner.invoke(app, ["import"]).exit_code == 0
    todos = '{"tool_input": {"todos": [{"content": "step", "status": "pending"}]}}'
    assert runner.invoke(app, ["hook-todo"], input=todos).exit_code == 0
    assert foreign_daemon == []
    assert Store(project).latest_plan().content == "our plan"
