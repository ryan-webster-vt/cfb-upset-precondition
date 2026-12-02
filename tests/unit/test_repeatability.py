"""P8 repeatability harness: deterministic pass, unstable failure."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

from cfb_upset.agents.base import AgentContext
from cfb_upset.agents.scoring_backends import RuleCountBackend
from cfb_upset.agents.upset_scorer import UpsetScorer
from cfb_upset.config import Settings
from cfb_upset.contracts import (
    ConfirmedFlag,
    MonitorDecision,
    MonitorDecisionType,
    ScoreBackend,
    ScoreRequest,
    UpsetScore,
)
from cfb_upset.domain.screen import screen_slate
from cfb_upset.fixtures.demo import demo_contexts, demo_games, demo_specs
from cfb_upset.ids import FrozenClock
from cfb_upset.observability.trace import Trace
from cfb_upset.pipelines.repeatability import run_repeatability
from cfb_upset.store.db import Database
from cfb_upset.store.repositories import Repositories

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)


def _env() -> AgentContext:
    database = Database(":memory:")
    database.initialize()
    clock = FrozenClock(NOW)
    return AgentContext.create(
        Repositories(database),
        trace=Trace(clock=clock),
        clock=clock,
        settings=Settings(llm_mode="off", scorer_backend="rule_count"),
    )


def _flag(context: AgentContext, match) -> ConfirmedFlag:
    evidence_ids = [f"ev-{match.game_id}"]
    return ConfirmedFlag(
        game_id=match.game_id,
        matched_specs=list(match.matched_specs),
        rationale="repeatability fixture",
        evidence_ids=evidence_ids,
        decision=MonitorDecision(
            game_id=match.game_id,
            decision=MonitorDecisionType.CONFIRMED,
            rationale="repeatability fixture",
            evidence_ids=evidence_ids,
            created_at=context.clock.now(),
        ),
        confirmed_at=context.clock.now(),
    )


def _fixtures():
    context = _env()
    specs = demo_specs()
    games = demo_games()
    contexts = demo_contexts()
    matches = screen_slate(games, specs, contexts)
    scorer = UpsetScorer(context, RuleCountBackend(base_rate=0.2), specs=specs)
    by_game = {game.game_id: game for game in games}
    requests = [
        scorer.request_for(
            _flag(context, match),
            by_game[match.game_id],
            contexts.get(match.game_id, {}),
        )
        for match in matches
        if match.matched_count
    ]
    return context, specs, games, matches, scorer, requests


def test_repeatability_passes_for_a_deterministic_backend() -> None:
    _context, specs, games, matches, scorer, requests = _fixtures()

    payload = asyncio.run(run_repeatability(scorer, requests, specs, games, matches, runs=5))

    assert payload["scored_games"] == len(requests)
    assert payload["agreement"]["jaccard"] == 1.0
    assert payload["agreement"]["kendall_tau"] == 1.0
    assert payload["agreement"]["max_spread"] == 0.0
    assert payload["agreement"]["flips"] == 0
    assert payload["passed"] is True


def test_repeatability_reports_an_unstable_backend() -> None:
    class DriftingBackend:
        name = ScoreBackend.D3_MINI
        model_version = "drifting"

        def __init__(self) -> None:
            self.calls = 0

        async def score(self, request: ScoreRequest) -> UpsetScore:
            self.calls += 1
            probability = 0.20 + 0.01 * (self.calls % 5)
            return UpsetScore(
                game_id=request.game.game_id,
                probability=probability,
                raw_probability=probability,
                backend=self.name,
                model_version=self.model_version,
                rationale="drifting fixture",
            )

    context, specs, games, matches, _scorer, requests = _fixtures()
    scorer = UpsetScorer(context, DriftingBackend(), specs=specs)

    payload = asyncio.run(run_repeatability(scorer, requests, specs, games, matches, runs=5))

    assert payload["agreement"]["max_spread"] > 0.03
    assert payload["pass"]["spread_ok"] is False
    assert payload["passed"] is False


def test_repeatability_handles_an_empty_request_set() -> None:
    context, specs, games, _matches, scorer, _requests = _fixtures()

    payload = asyncio.run(run_repeatability(scorer, [], specs, games, [], runs=2))

    assert payload["scored_games"] == 0
    assert payload["agreement"]["jaccard"] == 1.0
    assert payload["passed"] is True
    assert payload["per_game_spread"] == {}


def test_fixtures_are_two_distinct_candidates() -> None:
    _context, _specs, _games, _matches, _scorer, requests = _fixtures()

    assert len(requests) == 2
    assert {request.game.game_id for request in requests} == {"401700001", "401700003"}
    assert all(isinstance(request, ScoreRequest) for request in requests)
    assert all(isinstance(request.context, dict) for request in requests)
    assert all(isinstance(request.created_at, datetime) for request in requests)
    assert all(request.created_at.tzinfo is not None for request in requests)


def test_repeatability_inputs_are_not_mutated() -> None:
    _context, specs, games, matches, scorer, requests = _fixtures()
    before: list[Any] = [(request.request_id, request.context.copy()) for request in requests]

    asyncio.run(run_repeatability(scorer, requests, specs, games, matches, runs=3))

    after = [(request.request_id, request.context.copy()) for request in requests]
    assert before == after
