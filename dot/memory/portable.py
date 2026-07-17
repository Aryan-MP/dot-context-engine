"""Portable memory bundles for `dot copy` / `dot paste`.

A machine-local "clipboard" (``~/.dot/clipboard.json``, override with
``DOT_HOME``) that carries a curated slice of context — a plan, a decision,
a handful of notes — from one project to another without needing a shared
git history. Reuses the same content-addressed, idempotent import path as
team-shared memories (`dot memory share` / `pull`), so pasting twice is safe.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path

from dot.config import ProjectConfig, dot_home
from dot.memory.shared import _author, import_records, memory_to_record
from dot.memory.store import Store

CLIPBOARD_FILE = "clipboard.json"

# Raw mined chat is noisy and project-specific; leave it out of a copy
# bundle unless the caller asks for it explicitly via --kind.
DEFAULT_EXCLUDED_KINDS = {"conversation"}


def clipboard_path() -> Path:
    return dot_home() / CLIPBOARD_FILE


def build_bundle(
    store: Store,
    config: ProjectConfig,
    pattern: str | None = None,
    kind: str | None = None,
) -> dict:
    """Select memories for a copy bundle. `kind` overrides the default
    exclusions; `pattern` filters by regex/substring match on content."""
    memories = store.list_memories(limit=100_000, include_archived=False)
    if kind:
        memories = [m for m in memories if m.kind == kind]
    else:
        memories = [m for m in memories if m.kind not in DEFAULT_EXCLUDED_KINDS]
    if pattern:
        regex = re.compile(pattern, re.IGNORECASE)
        memories = [m for m in memories if regex.search(m.content)]

    author = _author(config.project_root)
    records = [memory_to_record(m, author) for m in memories]
    return {
        "origin_project": config.project_name,
        "copied_at": datetime.now(UTC).isoformat(),
        "memories": records,
    }


def write_bundle(bundle: dict, path: Path | None = None) -> Path:
    target = path or clipboard_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(bundle, indent=2, ensure_ascii=False), encoding="utf-8")
    return target


def read_bundle(path: Path | None = None) -> dict:
    target = path or clipboard_path()
    if not target.exists():
        raise FileNotFoundError(target)
    data = json.loads(target.read_text(encoding="utf-8"))
    return {"memories": data} if isinstance(data, list) else data


def paste_bundle(store: Store, bundle: dict) -> int:
    """Import a bundle's memories into `store`. Returns count newly added."""
    return import_records(store, bundle.get("memories", []), provenance_tag="pasted")
