"""Monitor Worker (Pipeline 3a): gather evidence and confirm or drop a flag.

Phase 7 is built fixture-first. This worker therefore supports three evidence
shapes behind one boundary:

* an injected ``evidence_provider`` (offline fixtures / tests),
* Brave search plus whitelisted Fetch with evidence snapshots (live),
* no evidence at all, which always degrades to ``insufficient``.

The decision model is optional. With ``LLM_MODE=off`` (or no model injected)
the deterministic fallback confirms only when a whitelisted page explicitly
contains a predicate phrase for one of the matched specs.
"""

from __future__ import annotations

import inspect
import re
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Protocol

from cfb_upset.adapters.fetch import FetchAdapter
from cfb_upset.adapters.search import SearchAdapter
from cfb_upset.agents.base import AgentContext
from cfb_upset.contracts import (
    FetchedPage,
    MatchedSpec,
    MonitorDecision,
    MonitorDecisionType,
    MonitorTask,
    PreconditionSpec,
)
from cfb_upset.ids import stable_hash

EvidenceProvider = Callable[[MonitorTask], Awaitable[list[FetchedPage]]]

DETERMINISTIC_VERSION = "monitor-deterministic-p7-v1"

_STOPWORDS = {
    "a",
    "an",
    "and",
    "at",
    "away",
    "for",
    "from",
    "home",
    "in",
    "is",
    "of",
    "on",
    "the",
    "to",
    "team",
    "with",
}

# Explicit phrases make the offline fallback predictable for the canonical P4
# catalog. Unknown fields still fall back to title keywords rather than
# silently confirming.
PREDICATE_PHRASES: dict[str, tuple[str, ...]] = {
    "rest_days_away": ("short rest", "days rest", "rest"),
    "rest_days_home": ("short rest", "days rest", "rest"),
    "short_week_away": ("short week", "short rest"),
    "short_week_home": ("short week", "short rest"),
    "travel_km_away": ("travel", "road trip", "distance"),
    "timezone_delta_away": ("time zone", "timezone", "travel"),
    "lookahead_next_rank": ("look ahead", "lookahead", "next week"),
    "post_bye_home": ("bye", "week off"),
    "post_bye_away": ("bye", "week off"),
    "temperature_c": ("temperature", "cold", "weather"),
    "wind_kph": ("wind", "weather"),
    "altitude_m": ("altitude", "elevation"),
}


class DecisionModel(Protocol):
    """One ``choice`` question over an anonymised evidence bundle (P7.3)."""

    async def choose(
        self,
        task: MonitorTask,
        pages: list[FetchedPage],
    ) -> MonitorDecision: ...


@dataclass(frozen=True)
class MonitorAttempt:
    task: MonitorTask
    decision: MonitorDecision
    cache_key: str
    cache_hit: bool = False
    evidence_hash: str = ""
    error: str | None = None


@dataclass
class MonitorWorker:
    name = "Monitor-Worker"

    context: AgentContext
    search: SearchAdapter | None = None
    fetch: FetchAdapter | None = None
    decision_model: DecisionModel | None = None
    evidence_provider: EvidenceProvider | None = None
    specs_by_key: Mapping[tuple[str, int], PreconditionSpec] = field(default_factory=dict)
    worker_id: str = "monitor-worker-1"

    async def run(
        self,
        task: MonitorTask,
        *,
        cache_key: str,
        cached_decision: MonitorDecision | None = None,
    ) -> MonitorAttempt:
        self.context.check_budget("monitor")
        self.context.emit(
            self.name,
            "evidence",
            "monitor_started",
            {
                "worker_id": task.worker_id,
                "game_id": task.game.game_id,
                "matched_specs": len(task.matched_specs),
            },
        )

        if cached_decision is not None:
            self.context.emit(
                self.name,
                "cache",
                "cache_hit",
                {"worker_id": task.worker_id, "game_id": task.game.game_id},
            )
            return MonitorAttempt(
                task=task,
                decision=cached_decision,
                cache_key=cache_key,
                cache_hit=True,
                evidence_hash=stable_hash(sorted(cached_decision.evidence_ids)),
            )

        pages = await self._gather(task)
        evidence_hash = stable_hash(sorted(page.content_hash for page in pages))

        now = self.context.clock.now()
        if self.decision_model is not None and self.context.settings.llm_mode != "off":
            decision = await self._model_decision(task, pages, now=now)
        else:
            decision = deterministic_decision(task, pages, now=now)

        # A confirmed flag without a resovable snapshot is not evidence.
        if decision.decision is MonitorDecisionType.CONFIRMED and not decision.evidence_ids:
            decision = decision.model_copy(
                update={
                    "decision": MonitorDecisionType.INSUFFICIENT,
                    "confidence": 0.0,
                    "rationale": (
                        "evidence did not include a retrievable snapshot; "
                        "cannot confirm the flag"
                    ),
                }
            )

        self.context.emit(
            self.name,
            "decision",
            "monitor_completed",
            {
                "worker_id": task.worker_id,
                "game_id": task.game.game_id,
                "decision": decision.decision.value,
                "evidence": len(pages),
                "evidence_ids": len(decision.evidence_ids),
            },
        )
        return MonitorAttempt(
            task=task,
            decision=decision,
            cache_key=cache_key,
            evidence_hash=evidence_hash,
        )

    async def _model_decision(
        self, task: MonitorTask, pages: list[FetchedPage], *, now: datetime
    ) -> MonitorDecision:
        assert self.decision_model is not None
        try:
            return await self.decision_model.choose(task, pages)
        except Exception as exc:  # a model fault degrades, never crashes the run
            return insufficient(
                task,
                rationale=f"decision model failed: {exc}",
                dissent=[str(exc)],
                now=now,
            )

    async def _gather(self, task: MonitorTask) -> list[FetchedPage]:
        if self.evidence_provider is not None:
            try:
                evidence = self.evidence_provider(task)
                if inspect.isawaitable(evidence):
                    evidence = await evidence
                return list(evidence)
            except Exception as exc:
                self.context.emit(
                    self.name,
                    "evidence",
                    "evidence_failed",
                    {"game_id": task.game.game_id, "error": str(exc)},
                )
                return []
        if self.search is None or self.fetch is None:
            return []

        pages: list[FetchedPage] = []
        seen: set[str] = set()
        for matched in task.matched_specs:
            query = self._query(task, matched)
            try:
                hits = await self.search.search(query, count=3)
            except Exception as exc:
                self.context.emit(
                    self.name,
                    "evidence",
                    "search_failed",
                    {"game_id": task.game.game_id, "spec_id": matched.spec_id, "error": str(exc)},
                )
                continue
            for hit in hits:
                if hit.url in seen:
                    continue
                seen.add(hit.url)
                if hit.published_at is not None and hit.published_at >= task.game.kickoff_utc:
                    self.context.emit(
                        self.name,
                        "evidence",
                        "post_kickoff_dropped",
                        {"game_id": task.game.game_id, "url": hit.url},
                    )
                    continue
                if len(pages) >= self.context.settings.max_fetches_per_game:
                    return pages
                try:
                    self.context.budget.consume_fetch(phase="monitor")
                    page = await self.fetch.fetch(
                        hit.url,
                        published_at=hit.published_at,
                        kind="monitor_evidence",
                        title=hit.title,
                    )
                except Exception as exc:
                    self.context.emit(
                        self.name,
                        "evidence",
                        "fetch_failed",
                        {"game_id": task.game.game_id, "url": hit.url, "error": str(exc)},
                    )
                    continue
                if page.published_at is not None and page.published_at >= task.game.kickoff_utc:
                    continue
                pages.append(page)
        return pages

    @staticmethod
    def _query(task: MonitorTask, matched: MatchedSpec) -> str:
        return (
            f'"{matched.title}" {task.game.away.school} {task.game.home.school} ' "college football"
        )


def deterministic_decision(
    task: MonitorTask,
    pages: list[FetchedPage],
    *,
    now: datetime | None = None,
) -> MonitorDecision:
    """Confirm only on an explicit predicate phrase in a snapshotted page."""

    created_at = now or datetime.now(UTC)

    evidence_ids: list[str] = []
    quotes: list[str] = []
    confirmed_specs: list[str] = []
    for page in pages:
        if not page.evidence_id:
            continue
        text = page.text.lower()
        matched = [spec for spec in task.matched_specs if _contains_predicate(spec, text)]
        if not matched:
            continue
        evidence_ids.append(page.evidence_id)
        quote = _quote_for(page.text, matched)
        if quote:
            quotes.append(quote)
        confirmed_specs.extend(
            spec.spec_id for spec in matched if spec.spec_id not in confirmed_specs
        )

    if confirmed_specs and evidence_ids:
        urls = [page.url for page in pages if page.evidence_id in set(evidence_ids)]
        return MonitorDecision(
            game_id=task.game.game_id,
            decision=MonitorDecisionType.CONFIRMED,
            probabilities={
                MonitorDecisionType.CONFIRMED.value: 1.0,
                MonitorDecisionType.CONTRADICTED.value: 0.0,
                MonitorDecisionType.INSUFFICIENT.value: 0.0,
            },
            confidence=1.0,
            rationale=(
                "Deterministic confirmation: whitelisted evidence contains the predicate "
                f"phrase for {', '.join(confirmed_specs)} ({'; '.join(urls[:3])})."
            ),
            quotes=quotes,
            evidence_ids=evidence_ids,
            created_at=created_at,
        )

    reason = (
        "evidence did not explicitly contain a matched predicate phrase"
        if pages
        else "no evidence was retrieved"
    )
    return insufficient(task, rationale=reason, now=created_at)


def insufficient(
    task: MonitorTask,
    *,
    rationale: str,
    dissent: list[str] | None = None,
    now: datetime | None = None,
) -> MonitorDecision:
    return MonitorDecision(
        game_id=task.game.game_id,
        decision=MonitorDecisionType.INSUFFICIENT,
        probabilities={
            MonitorDecisionType.CONFIRMED.value: 0.0,
            MonitorDecisionType.CONTRADICTED.value: 0.0,
            MonitorDecisionType.INSUFFICIENT.value: 1.0,
        },
        confidence=0.0,
        rationale=rationale,
        dissent=dissent or [],
        created_at=now or datetime.now(UTC),
    )


def _contains_predicate(spec: MatchedSpec, text: str) -> bool:
    phrases = PREDICATE_PHRASES.get(_field_for(spec))
    if phrases:
        return any(phrase in text for phrase in phrases)
    terms = _title_terms(spec.title)
    return bool(terms) and all(term in text for term in terms)


def _field_for(spec: MatchedSpec) -> str:
    # ``RuleEvidence`` carries the field name; use it when present.
    return spec.evidence.field


def _title_terms(title: str) -> list[str]:
    words = re.findall(r"[a-z0-9]+", title.lower())
    return [word for word in words if len(word) > 3 and word not in _STOPWORDS]


def _quote_for(text: str, specs: Iterable[MatchedSpec]) -> str | None:
    lowered = text.lower()
    phrases: list[str] = []
    for spec in specs:
        explicit = PREDICATE_PHRASES.get(_field_for(spec))
        phrases.extend(explicit or _title_terms(spec.title))
    for phrase in phrases:
        index = lowered.find(phrase)
        if index == -1:
            continue
        start = max(lowered.rfind(".", 0, index), lowered.rfind("\n", 0, index)) + 1
        end = lowered.find(".", index)
        end = len(text) if end == -1 else end + 1
        quote = text[start:end].strip()
        if quote:
            return quote[:500]
    return None


__all__ = [
    "DETERMINISTIC_VERSION",
    "DecisionModel",
    "MonitorAttempt",
    "MonitorWorker",
    "PREDICATE_PHRASES",
    "deterministic_decision",
    "insufficient",
]
