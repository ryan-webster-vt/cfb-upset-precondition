"""Versioned analysis-cache keys for the monitor pipeline (R23).

The key deliberately excludes retrieved evidence: a second identical run must
be able to hit the cache *before* it spends a search or fetch call. Anything
that can change the decision (game, active spec versions, pre-kickoff context,
prompt and decision versions) is part of the hash instead.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any

from cfb_upset.contracts import CacheEntry, MonitorDecision, PreconditionSpec, SlateGame
from cfb_upset.ids import stable_hash

MONITOR_DECISION_VERSION = "monitor-decision-p7-v1"
MONITOR_PROMPT_VERSION = "monitor-evidence-p7-v1"


def spec_set_hash(specs: Iterable[PreconditionSpec]) -> str:
    ordered = sorted(specs, key=lambda spec: (spec.spec_id, spec.version))
    return stable_hash([(spec.spec_id, spec.version) for spec in ordered])


def context_hash(context: Mapping[str, Any]) -> str:
    return stable_hash(dict(context))


def monitor_cache_key(
    *,
    game: SlateGame,
    specs: Iterable[PreconditionSpec],
    context: Mapping[str, Any],
    decision_version: str = MONITOR_DECISION_VERSION,
    prompt_version: str = MONITOR_PROMPT_VERSION,
) -> str:
    return stable_hash(
        {
            "game": _game_projection(game),
            "specs": sorted((spec.spec_id, spec.version) for spec in specs),
            "context": context_hash(context),
            "decision_version": decision_version,
            "prompt_version": prompt_version,
        }
    )


def _game_projection(game: SlateGame) -> dict[str, Any]:
    """Drop fetch-time provenance so two live reads of one game share a key."""

    payload = game.model_dump(mode="json", exclude={"provenance", "weather"})
    if game.weather is not None:
        weather = game.weather.model_dump(mode="json")
        for volatile in ("known_at", "lead_hours", "source"):
            weather.pop(volatile, None)
        payload["weather"] = weather
    return payload


def monitor_cache_entry(
    *,
    cache_key: str,
    game: SlateGame,
    specs: Iterable[PreconditionSpec],
    decision: MonitorDecision,
    created_at: datetime,
    embedding_version: str = "not-used",
) -> CacheEntry:
    return CacheEntry(
        cache_key=cache_key,
        game_id=game.game_id,
        spec_set_hash=spec_set_hash(specs),
        evidence_hash=stable_hash(sorted(decision.evidence_ids) or [decision.decision.value]),
        scorer_version=MONITOR_DECISION_VERSION,
        embedding_version=embedding_version,
        result_json=decision.model_dump(mode="json"),
        created_at=created_at,
    )


def decision_from_cache(entry: CacheEntry) -> MonitorDecision:
    return MonitorDecision.model_validate(entry.result_json)


__all__ = [
    "MONITOR_DECISION_VERSION",
    "MONITOR_PROMPT_VERSION",
    "context_hash",
    "decision_from_cache",
    "monitor_cache_entry",
    "monitor_cache_key",
    "spec_set_hash",
]
