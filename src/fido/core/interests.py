"""Interest weights (M2). Pure rules; storage lives in the repository.

Design notes for study:
- Interests are SLOW state, kept apart from transient mood/energy and from stable
  identity. They explain what FIDO tends to be curious about.
- Two sources: owner-triggered discoveries (strong, with provenance) and words that
  recur in the owner's messages ACROSS sessions (weak, at most once per session, so
  repeating a word ten times in one evening counts once).
- A topic only becomes an *interest* (and reaches the model's context) after it
  crosses `promote_threshold`; below that it is just "emerging".
- Weights decay exponentially (half-life), computed lazily at read time: the same
  composable math as personality recovery, so restarts can't double-count.
- Privacy: words containing digits are never learned (phone numbers, PINs), topics
  are capped, everything is inspectable and resettable, and conversation learning
  can be turned off.
"""

from __future__ import annotations

import re
from datetime import datetime

from pydantic import Field

from fido.core.contracts import Frozen
from fido.core.text import tokenize, tokenize_ordered

_SPACES = re.compile(r"\s+")


class InterestRules(Frozen):
    half_life_days: float = Field(default=14, gt=0)
    conversation_increment: float = Field(default=1.0, ge=0)
    discovery_increment: float = Field(default=2.0, ge=0)
    promote_threshold: float = Field(default=2.5, gt=0)
    prune_below: float = Field(default=0.05, ge=0)
    max_topics: int = Field(default=100, ge=1)
    context_limit: int = Field(default=5, ge=0)
    min_word_length: int = Field(default=4, ge=2)


class Interest(Frozen):
    topic: str
    weight: float  # decayed to "now" when returned by the repository
    updated_at: datetime
    first_seen_at: datetime
    conversation_sessions: int
    discoveries: int
    provenance: str

    def is_interest(self, rules: InterestRules) -> bool:
        return self.weight >= rules.promote_threshold


def decayed(weight: float, since: datetime, now: datetime, rules: InterestRules) -> float:
    elapsed_days = (now - since).total_seconds() / 86_400
    if elapsed_days <= 0:  # clock rewind: never inflate
        return weight
    return weight * 0.5 ** (elapsed_days / rules.half_life_days)


def conversation_topics(text: str, rules: InterestRules) -> set[str]:
    """Candidate topics from one owner message: meaningful words, no digits."""
    return {
        t
        for t in tokenize(text)
        if len(t) >= rules.min_word_length and not any(ch.isdigit() for ch in t)
    }


def normalize_topic(raw: str) -> str:
    """Normalize a discovery topic so it can meet conversation topics.

    One word is normalized exactly like conversation words ("Volcanoes" -> "volcanoe"),
    so a discovery and later mentions add up. Phrases are usually names, so their words
    stay whole ("James Webb" -> "james webb", not "jame webb").
    """
    whole = tokenize_ordered(raw, stem=False)
    if len(whole) == 1:
        words = tokenize_ordered(raw)
    else:
        words = whole or [_SPACES.sub(" ", raw.strip().lower())]
    return " ".join(words)[:80]
