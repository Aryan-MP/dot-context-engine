"""The SessionStart hook must inject this project's context, never another's."""

import json
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

import dot.daemon
from dot.cli import app
from dot.integrations.claude import install

runner = CliRunner()


@pytest.fixture
def api(project, monkeypatch):
    calls = []

    def get(url, **_kwargs):
        calls.append(url)
        return httpx.Response(200, text="- [x] the plan", request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "get", get)
    monkeypatch.chdir(project.project_root)
    return calls


def test_injects_context_from_the_port_the_daemon_really_uses(project, monkeypatch, api):
    monkeypatch.setattr(dot.daemon, "read_pid_file", lambda _config: (1, 7341))
    monkeypatch.setattr(dot.daemon, "_daemon_project_root", lambda *a, **kw: project.project_root)
    result = runner.invoke(app, ["hook-session"])
    assert result.output.strip() == "- [x] the plan"
    assert ":7341/context" in api[0]


@pytest.mark.parametrize("served", ["/some/other/project", None])
def test_prints_nothing_for_another_project_or_no_daemon(monkeypatch, api, served):
    monkeypatch.setattr(dot.daemon, "_daemon_project_root", lambda *a, **kw: served)
    result = runner.invoke(app, ["hook-session"])
    assert (result.exit_code, result.output, api) == (0, "", [])


def _commands(root):
    settings = json.loads((Path(root) / ".claude" / "settings.json").read_text())
    return [h["command"] for entry in settings["hooks"]["SessionStart"] for h in entry["hooks"]]


def test_init_replaces_its_old_hook_and_keeps_the_users_own(project):
    path = Path(project.project_root) / ".claude" / "settings.json"
    path.parent.mkdir(exist_ok=True)
    old = "curl -s --max-time 2 'http://127.0.0.1:7337/context?query=session%20start&fmt=claude' || true"
    hooks = [{"hooks": [{"type": "command", "command": c} for c in ("echo mine", old)]}]
    path.write_text(json.dumps({"hooks": {"SessionStart": hooks}}))
    install(project)
    assert _commands(project.project_root) == ["echo mine", "dot hook-session"]
