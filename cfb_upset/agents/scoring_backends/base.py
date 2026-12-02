"""Scoring backend boundary shared by the deterministic and decision backends."""

from __future__ import annotations

from typing import Protocol

from cfb_upset.contracts import ScoreBackend, ScoreRequest, UpsetScore


class ScoringBackend(Protocol):
    """One way to turn a ``ScoreRequest`` into a validated ``UpsetScore``.

    Backends never emit citations: the ``UpsetScorer`` attaches provenance from
    the active spec set, so a backend cannot invent evidence.
    """

    name: ScoreBackend
    model_version: str

    async def score(self, request: ScoreRequest) -> UpsetScore: ...


__all__ = ["ScoringBackend"]
