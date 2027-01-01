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


def test_hybrid_search_finds_exact_symbol(project, daemon):
    """A query naming a function must surface it via the lexical channel."""
    daemon.full_sync()
    store = daemon.store
    assert store.stats()["lexical_backend"] == "fts5"
    chunks = store.query_chunks("format_receipt", n_results=5)
    assert chunks, "hybrid search returned nothing"
    assert any(c.symbol == "format_receipt" for c in chunks)
    # The exact-symbol match must rank first (hard boost).
    assert chunks[0].symbol == "format_receipt"


def test_fts_rows_follow_file_lifecycle(project, daemon):
    daemon.full_sync()
    store = daemon.store
    from sqlalchemy import text

    def fts_count() -> int:
        with store.engine.connect() as conn:
            return conn.execute(text("SELECT count(*) FROM chunks_fts")).scalar() or 0

    before = fts_count()
    assert before > 0
    # Deleting a file removes its lexical rows too.
    files = {c.file_path for c in store.get_chunks_for_file("billing\\payments.py")} or {
        c.file_path
        for c in store.query_chunks("PaymentProcessor", n_results=5)
    }
    target = next(iter(files))
    removed = len(store.get_chunks_for_file(target))
    store.delete_file(target)
    assert fts_count() == before - removed


def test_lexical_channel_survives_reindex(project, daemon):
    """Re-indexing a file must not duplicate its FTS rows."""
    daemon.full_sync()
    store = daemon.store
    from sqlalchemy import text

    with store.engine.connect() as conn:
        before = conn.execute(text("SELECT count(*) FROM chunks_fts")).scalar()
    daemon.full_sync(force=True)
    with store.engine.connect() as conn:
        after = conn.execute(text("SELECT count(*) FROM chunks_fts")).scalar()
    assert after == before


def test_superseded_plan_leaves_only_one_active(project):
    store = Store(project)
    store.add_memory(content="# Plan: v1\n- step", kind="plan", source="test")
    store.add_memory(content="# Plan: v2\n- step", kind="plan", source="test")
    active = store.list_memories(kind="plan", limit=10)
    assert len(active) == 1
    assert "v2" in active[0].content


def test_status_does_not_report_hashing_before_the_model_loads():
    """The model loads on first use; until then status must not claim a fallback."""
    import importlib.util

    from dot.indexer.embedder import Embedder

    if importlib.util.find_spec("fastembed") is None:
        import pytest

        pytest.skip("fastembed not installed")
    embedder = Embedder()
    assert "hash" not in embedder.backend
    embedder._model_failed = True
    assert "hash" in embedder.backend
