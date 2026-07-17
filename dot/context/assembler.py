"""Context assembly engine — the core product value.

Implements the canonical algorithm:

1. vector-search chunks similar to the query
2. add file-proximity chunks (same module/package as the current file)
3. add recently modified chunks
4. pull relevant decisions/memories
5. rank + deduplicate everything
6. greedily fill the token budget from the top
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from dot.config import ProjectConfig
from dot.context.ranker import ScoredChunk, rank_and_deduplicate
from dot.indexer.chunker import estimate_tokens
from dot.memory.store import Memory, Store

# Reserve a slice of the budget for decisions — they're small and dense
# with "why", which code chunks can't provide.
DECISION_BUDGET_FRACTION = 0.2


@dataclass
class AssembledContext:
    query: str
    current_file: str | None
    chunks: list[ScoredChunk]
    decisions: list[Memory]
    token_budget: int
    tokens_used: int
    assembly_ms: float
    profile: str = "default"
    # The active handoff plan (kind="plan"), kept separate from one-line
    # decisions so it can be rendered in full — it's the payload another tool
    # builds from.
    plans: list[Memory] = field(default_factory=list)

    @property
    def is_empty(self) -> bool:
        return not self.chunks and not self.decisions and not self.plans


@dataclass
class ContextProfile:
    name: str = "default"
    token_budget: int = 4000
    n_chunks: int = 20
    include_decisions: bool = True

    @classmethod
    def from_config(cls, config: ProjectConfig, name: str | None) -> ContextProfile:
        if name and name in config.profiles:
            raw = config.profiles[name]
            return cls(
                name=name,
                token_budget=int(raw.get("token_budget", config.token_budget)),
                n_chunks=int(raw.get("n_chunks", 20)),
                include_decisions=bool(raw.get("include_decisions", True)),
            )
        return cls(token_budget=config.token_budget)


class ContextAssembler:
    def __init__(self, store: Store, config: ProjectConfig | None = None) -> None:
        self.store = store
        self.config = config or store.config

    def assemble(
        self,
        query: str,
        current_file: str | None = None,
        token_budget: int | None = None,
        profile: str | None = None,
    ) -> AssembledContext:
        started = time.perf_counter()
        prof = ContextProfile.from_config(self.config, profile)
        budget = token_budget or prof.token_budget

        # The query may be empty when a tool just wants "context for this
        # file" — fall back to the file path as the semantic anchor.
        effective_query = query.strip() or (current_file or "project overview")

        # 1. semantically similar chunks
        similar = self.store.query_chunks(effective_query, n_results=prof.n_chunks)
        # 2. file-proximity chunks
        proximate = self.store.get_proximate_chunks(current_file, n=10) if current_file else []
        # 2b. chunks from the current file itself rank highest on proximity
        own = self.store.get_chunks_for_file(current_file) if current_file else []
        # 3. recently modified chunks
        recent = self.store.get_recent_chunks(hours=24, n=10)
        # 4. relevant decisions/memories (plans are handled separately so an
        #    old completed plan doesn't crowd out fresh decisions, and so the
        #    active plan is always present, not just when it ranks highly)
        decisions = (
            [m for m in self.store.query_memories(effective_query, n=5) if m.kind != "plan"]
            if prof.include_decisions
            else []
        )
        # Agent notes are session-scoped working context ("resume at api.py"),
        # so the freshest ones matter even when they don't match the query.
        if prof.include_decisions:
            seen = {m.memory_id for m in decisions}
            decisions.extend(
                m for m in self.store.list_memories(kind="agent_note", limit=3)
                if m.memory_id not in seen
            )
        plan = self.store.latest_plan() if prof.include_decisions else None
        plans = [plan] if plan else []

        # 5. score and deduplicate
        scored = rank_and_deduplicate(
            similar + proximate + own + recent,
            current_file=current_file,
            recency_half_life_hours=self.config.recency_half_life_hours,
        )

        # 6. fill token budget greedily from top scores
        chunks, plans, decisions, tokens_used = _fill_budget(scored, plans, decisions, budget)

        return AssembledContext(
            query=query,
            current_file=current_file,
            chunks=chunks,
            decisions=decisions,
            plans=plans,
            token_budget=budget,
            tokens_used=tokens_used,
            assembly_ms=(time.perf_counter() - started) * 1000,
            profile=prof.name,
        )


# Cap so a plan can't swallow the whole budget and starve out code context,
# while still guaranteeing the latest plan is always included in full.
PLAN_BUDGET_FRACTION = 0.5


def _fill_budget(
    scored: list[ScoredChunk],
    plans: list[Memory],
    decisions: list[Memory],
    token_budget: int,
) -> tuple[list[ScoredChunk], list[Memory], list[Memory], int]:
    # Plans first and in full: the latest plan is always kept (it's the handoff
    # payload), additional plans only while under the cap.
    plan_cap = int(token_budget * PLAN_BUDGET_FRACTION)
    kept_plans: list[Memory] = []
    plan_tokens = 0
    for memory in plans:
        cost = estimate_tokens(memory.content) + 10
        if kept_plans and plan_tokens + cost > plan_cap:
            break
        kept_plans.append(memory)
        plan_tokens += cost

    remaining = max(0, token_budget - plan_tokens)
    decision_budget = int(remaining * DECISION_BUDGET_FRACTION)
    kept_decisions: list[Memory] = []
    decision_tokens = 0
    for memory in decisions:
        cost = estimate_tokens(memory.content) + 10  # formatting overhead
        if decision_tokens + cost > decision_budget:
            continue
        kept_decisions.append(memory)
        decision_tokens += cost

    chunk_budget = remaining - decision_tokens
    kept_chunks: list[ScoredChunk] = []
    chunk_tokens = 0
    for item in scored:
        cost = item.chunk.token_estimate + 15  # header/fence overhead
        if chunk_tokens + cost > chunk_budget:
            continue  # greedy: try smaller lower-ranked chunks that still fit
        kept_chunks.append(item)
        chunk_tokens += cost

    return kept_chunks, kept_plans, kept_decisions, plan_tokens + decision_tokens + chunk_tokens
