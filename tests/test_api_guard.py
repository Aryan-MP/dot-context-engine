"""Web pages must not reach the local API, by DNS rebinding or cross-site posts."""

import pytest
from fastapi.testclient import TestClient

from dot.api import create_app
from dot.daemon import Daemon


@pytest.fixture
def client(project):
    daemon = Daemon(project)
    return TestClient(create_app(daemon), base_url="http://127.0.0.1:7337")


@pytest.mark.parametrize("host", ["evil.example", "evil.example:7337", "127.0.0.1.evil.example", ""])
def test_foreign_host_is_refused(client, host):
    assert client.get("/memory", headers={"host": host}).status_code == 403
    body = {"content": "planted decision"}
    assert client.post("/memory", json=body, headers={"host": host}).status_code == 403
    assert client.get("/memory").json()["memories"] == []


@pytest.mark.parametrize("host", ["127.0.0.1:7337", "localhost:7337", "LOCALHOST", "[::1]:7337"])
def test_local_hosts_work(client, host):
    assert client.get("/memory", headers={"host": host}).status_code == 200


@pytest.mark.parametrize("origin", ["https://evil.example", "http://localhost:9999", "null"])
def test_foreign_origin_is_refused(client, origin):
    # A POST without a body needs no CORS preflight, so CORS alone lets it in.
    assert client.post("/hooks/git/commit", headers={"origin": origin}).status_code == 403


@pytest.mark.parametrize("origin", ["http://127.0.0.1:7337", "http://localhost:5173"])
def test_dashboard_origins_work(client, origin):
    assert client.get("/memory", headers={"origin": origin}).status_code == 200


def test_listening_on_all_interfaces_is_the_users_choice(project):
    project.api_host = "0.0.0.0"
    client = TestClient(create_app(Daemon(project)), base_url="http://192.168.1.5:7337")
    assert client.get("/memory").status_code == 200
