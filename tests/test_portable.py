import json

from dot.config import ProjectConfig
from dot.memory.portable import (
    build_bundle,
    clipboard_path,
    paste_bundle,
    read_bundle,
    write_bundle,
)


def test_copy_excludes_conversation_kind_by_default(daemon):
    store = daemon.store
    store.add_memory("Chose SQLite over Postgres for local-first", kind="decision")
    store.add_memory("user mentioned they prefer dark mode", kind="conversation")

    bundle = build_bundle(store, daemon.config)
    kinds = {m["kind"] for m in bundle["memories"]}
    assert "conversation" not in kinds
    assert "decision" in kinds


def test_copy_kind_filter_includes_conversation_when_asked(daemon):
    store = daemon.store
    store.add_memory("raw transcript snippet", kind="conversation")

    bundle = build_bundle(store, daemon.config, kind="conversation")
    assert len(bundle["memories"]) == 1
    assert bundle["memories"][0]["kind"] == "conversation"


def test_copy_pattern_filters_content(daemon):
    store = daemon.store
    store.add_memory("auth refactor half-done, resume at api.py", kind="agent_note")
    store.add_memory("chose Kafka over RabbitMQ for replay", kind="decision")

    bundle = build_bundle(store, daemon.config, pattern="auth")
    assert [m["content"] for m in bundle["memories"]] == [
        "auth refactor half-done, resume at api.py"
    ]


def test_copy_paste_roundtrip_across_projects(daemon, tmp_path_factory):
    daemon.store.add_memory("Chose JWT over sessions for the mobile API", kind="decision")
    bundle = build_bundle(daemon.store, daemon.config)
    assert bundle["origin_project"] == daemon.config.project_name

    other_root = tmp_path_factory.mktemp("other-project")
    other_config = ProjectConfig(project_root=str(other_root))
    other_config.save()
    from dot.daemon import Daemon

    other = Daemon(other_config)
    imported = paste_bundle(other.store, bundle)
    assert imported == 1
    [memory] = other.store.list_memories(kind="decision")
    assert memory.content.startswith("Chose JWT")
    assert "pasted" in memory.tags

    # idempotent: pasting the same bundle again imports nothing new
    assert paste_bundle(other.store, bundle) == 0


def test_write_and_read_bundle_roundtrip(tmp_path):
    bundle = {"origin_project": "x", "memories": [{"id": "a", "kind": "note", "content": "hi"}]}
    path = tmp_path / "bundle.json"
    write_bundle(bundle, path)
    assert json.loads(path.read_text())["origin_project"] == "x"
    assert read_bundle(path) == bundle


def test_read_bundle_accepts_bare_list(tmp_path):
    path = tmp_path / "bundle.json"
    path.write_text(json.dumps([{"id": "a", "kind": "note", "content": "hi"}]))
    bundle = read_bundle(path)
    assert bundle["memories"][0]["id"] == "a"


def test_read_missing_bundle_raises(tmp_path):
    import pytest

    with pytest.raises(FileNotFoundError):
        read_bundle(tmp_path / "missing.json")


def test_clipboard_path_respects_dot_home(monkeypatch, tmp_path):
    monkeypatch.setenv("DOT_HOME", str(tmp_path))
    assert clipboard_path() == tmp_path / "clipboard.json"
