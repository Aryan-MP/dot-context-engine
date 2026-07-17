import pytest
from fastapi.testclient import TestClient

from dot.api import create_app


@pytest.fixture
def client(daemon):
    daemon.full_sync()
    return TestClient(create_app(daemon))


def test_status(client):
    response = client.get("/status")
    assert response.status_code == 200
    data = response.json()
    assert data["files_indexed"] >= 2
    assert data["chunks"] > 0


def test_context_raw(client):
    response = client.get("/context", params={"query": "authorize payment", "fmt": "raw"})
    assert response.status_code == 200
    data = response.json()
    assert data["chunks"]
    assert data["tokens_used"] <= data["token_budget"]


def test_context_claude_format(client):
    response = client.get(
        "/context",
        params={"query": "payments", "fmt": "claude", "file": "billing/payments.py"},
    )
    assert response.status_code == 200
    assert response.text.startswith("<codebase_context>")
    assert "x-dot-assembly-ms" in response.headers


def test_context_rejects_bad_format(client):
    assert client.get("/context", params={"fmt": "yaml"}).status_code == 422


def test_memory_crud(client):
    created = client.post(
        "/memory",
        json={"content": "Decided to pin Python 3.11 for tree-sitter wheels", "kind": "decision"},
    )
    assert created.status_code == 201
    memory_id = created.json()["id"]

    listed = client.get("/memory").json()["memories"]
    assert any(memory["id"] == memory_id for memory in listed)

    searched = client.get("/memory", params={"query": "python version"}).json()["memories"]
    assert any(memory["id"] == memory_id for memory in searched)

    assert client.delete(f"/memory/{memory_id}").status_code == 200
    assert client.delete(f"/memory/{memory_id}").status_code == 404


def test_conversation_capture(client):
    transcript = (
        "User: should we cache embeddings?\n\n"
        "Assistant: yes — we decided to cache embeddings by content hash "
        "because re-embedding unchanged files wastes 90% of indexing time.\n\n"
        "TODO: add an LRU bound on the cache."
    )
    response = client.post("/memory/conversation", json={"transcript": transcript})
    assert response.status_code == 201
    # The explicit decision is kept; the low-confidence TODO is dropped —
    # conversations only capture confident matches (MIN_CONVERSATION_CONFIDENCE).
    assert response.json()["captured"] == 1


def test_graph(client):
    response = client.get("/graph")
    assert response.status_code == 200
    data = response.json()
    assert len(data["nodes"]) >= 2
    # refunds.py imports billing.payments — should resolve to an internal edge
    assert any(edge["internal"] for edge in data["edges"])


def test_ask(client):
    response = client.post("/ask", json={"question": "how are refunds processed"})
    assert response.status_code == 200
    assert "refund" in response.text.lower()


def test_sync(client):
    response = client.post("/sync", json={"force": False})
    assert response.status_code == 202


def test_copy_paste_via_api(client, daemon, monkeypatch, tmp_path):
    monkeypatch.setenv("DOT_HOME", str(tmp_path))
    daemon.store.add_memory("Chose Redis for the session cache", kind="decision")

    copied = client.get("/memory/copy")
    assert copied.status_code == 200
    assert (tmp_path / "clipboard.json").exists()
    assert any("Redis" in m["content"] for m in copied.json()["memories"])

    pasted = client.post("/memory/paste")
    assert pasted.status_code == 200
    body = pasted.json()
    assert body["imported"] == 0  # already in this same store
    assert body["origin_project"] == daemon.config.project_name


def test_paste_without_clipboard_is_400(client, monkeypatch, tmp_path):
    monkeypatch.setenv("DOT_HOME", str(tmp_path))
    response = client.post("/memory/paste")
    assert response.status_code == 400


def test_copy_bad_pattern_is_400(client, monkeypatch, tmp_path):
    monkeypatch.setenv("DOT_HOME", str(tmp_path))
    response = client.get("/memory/copy", params={"pattern": "("})
    assert response.status_code == 400
