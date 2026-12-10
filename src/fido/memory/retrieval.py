"""Relevance-ranked memory selection (M2). Pure functions, stdlib only.

Why not embeddings? The spec asks for SQLite first and an understandable baseline.
This is classic keyword retrieval, the same family of ideas behind search engines:

- normalize text: lowercase, strip accents ("memória" -> "memoria"), split into
  words, drop stopwords ("the", "de", "que"...), fold simple plurals
- score each memory by the words it shares with the query, weighted by IDF
  (inverse document frequency): a word found in few memories is a stronger signal
  than a word found in many
- the current message counts fully; the owner's earlier messages in this session
  count half, so a follow-up like "and when is it due?" keeps its topic

Selection never silently hides everything: pinned keys always go in, then the most
relevant, then the most recent fill any free slots. Every pick carries a reason so
the owner can inspect it with /context.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence

from fido.core.contracts import Frozen
from fido.core.text import tokenize
from fido.memory.repository import MemoryRecord

# Always included when present: they shape every reply (language, how to address the owner).
PINNED_KEYS = frozenset({"preferred_language", "language", "owner_name", "name"})

HISTORY_WEIGHT = 0.5


def memory_tokens(memory: MemoryRecord) -> set[str]:
    return tokenize(memory.key.replace("_", " ").replace(".", " ").replace("-", " ")) | tokenize(
        memory.value
    )


class ScoredMemory(Frozen):
    memory: MemoryRecord
    score: float
    reason: str  # "pinned", "matched: robot, zebra", or "recent"


def select_memories(
    memories: Sequence[MemoryRecord],
    query: str,
    history: Iterable[str] = (),
    limit: int = 20,
) -> list[ScoredMemory]:
    """Pick up to `limit` memories for the context, most useful first.

    `memories` should be ordered most recently updated first (as the repository
    returns them); that order is the recency fallback and the tie-breaker.
    """
    if limit <= 0 or not memories:
        return []

    weights: dict[str, float] = {}
    for text in history:
        for token in tokenize(text):
            weights[token] = max(weights.get(token, 0.0), HISTORY_WEIGHT)
    for token in tokenize(query):
        weights[token] = 1.0

    token_sets = [memory_tokens(m) for m in memories]
    n = len(memories)
    df: dict[str, int] = {}
    for tokens in token_sets:
        for token in tokens & weights.keys():
            df[token] = df.get(token, 0) + 1

    picked: list[ScoredMemory] = []
    scored: list[tuple[float, int, ScoredMemory]] = []
    rest: list[ScoredMemory] = []
    for rank, (memory, tokens) in enumerate(zip(memories, token_sets, strict=True)):
        if memory.key in PINNED_KEYS:
            picked.append(ScoredMemory(memory=memory, score=math.inf, reason="pinned"))
            continue
        matched = sorted(tokens & weights.keys())
        if matched:
            score = sum(weights[t] * math.log(1 + n / df[t]) for t in matched)
            reason = "matched: " + ", ".join(matched[:5])
            scored.append((score, rank, ScoredMemory(memory=memory, score=score, reason=reason)))
        else:
            rest.append(ScoredMemory(memory=memory, score=0.0, reason="recent"))

    scored.sort(key=lambda item: (-item[0], item[1]))  # best score, then most recent
    picked.extend(item[2] for item in scored)
    picked.extend(rest)  # already most-recent-first
    return picked[:limit]
