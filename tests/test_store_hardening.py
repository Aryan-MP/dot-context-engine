"""Phase-1 hardening: concurrency, walk pruning, embedder-space guard."""

import json
import threading
from pathlib import Path

from dot.indexer.watcher import walk_project
from dot.memory.store import Store


def test_concurrent_memory_writes_do_not_lock(project):
    """Watcher/scheduler/API threads all write; none may crash on a lock."""
    store = Store(project)
    errors: list[Exception] = []

    def write(i: int) -> None:
        try:
            store.add_memory(content=f"decision number {i}", kind="decision", source="test")
        except Exception as exc:  # pragma: no cover - the assertion is the point
            errors.append(exc)

    threads = [threading.Thread(target=write, args=(i,)) for i in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert len(store.list_memories(kind="decision", limit=100)) == 16


def test_walk_project_prunes_ignored_dirs(project):
    junk = Path(project.project_root) / "node_modules" / "lib"
    junk.mkdir(parents=True)
    (junk / "bundled.py").write_text("x = 1\n")
    files = walk_project(project)
    assert files, "sample project files should be found"
    assert not any("node_modules" in str(f) for f in files)


def test_embedder_backend_switch_is_detected(project):
    store = Store(project)
    # Pretend the index was built with a different vector space.
    (project.dot_dir / "embedder.json").write_text(
        json.dumps({"identity": "some-other-backend/999"}) + "\n"
    )
    store.add_memory(content="anything that triggers an embed", kind="note")
    store._note_embedder()
    assert store.embedder_changed_from == "some-other-backend/999"
    assert store.stats()["embedder_changed_from"] == "some-other-backend/999"

    # A forced re-index re-stamps the marker and clears the flag.
    store.reset_embedder_marker()
    assert store.embedder_changed_from is None
    marker = json.loads((project.dot_dir / "embedder.json").read_text())
    assert marker["identity"] == store.embedder.identity


def test_superseded_plan_leaves_only_one_active(project):
    store = Store(project)
    store.add_memory(content="# Plan: v1\n- step", kind="plan", source="test")
    store.add_memory(content="# Plan: v2\n- step", kind="plan", source="test")
    active = store.list_memories(kind="plan", limit=10)
    assert len(active) == 1
    assert "v2" in active[0].content
