"""P8 wiring: confirmed flags become ranked alerts, failures stay isolated."""

from __future__ import annotations

import argparse
import asyncio
from datetime import UTC, datetime

import pytest

from cfb_upset.agents.base import AgentContext
from cfb_upset.agents.monitor_orchestrator import MonitorOptions, MonitorOrchestrator
from cfb_upset.agents.monitor_worker import MonitorWorker
from cfb_upset.agents.scoring_backends import RuleCountBackend
from cfb_upset.agents.upset_scorer import UpsetScorer
from cfb_upset.config import Settings
from cfb_upset.contracts import (
    FetchedPage,
    PreconditionSpec,
    RunStatus,
    ScoreBackend,
    ScoreRequest,
    UpsetScore,
)
from cfb_upset.errors import TransientProviderError
from cfb_upset.fixtures.demo import demo_contexts, demo_games, demo_specs
from cfb_upset.ids import FrozenClock, sha256_hex
from cfb_upset.observability.budget import Budget
from cfb_upset.observability.trace import Trace
from cfb_upset.pipelines.run_monitor import run_offline
from cfb_upset.store.db import Database
from cfb_upset.store.repositories import Repositories

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)


class EvidenceCounter:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def __call__(self, task):
        self.calls.append(task.game.game_id)
        await asyncio.sleep(0)
        text = "This preview notes short rest, long road travel, and a look-ahead spot."
        return [
            FetchedPage(
                url=f"https://www.espn.com/college-football/story/{task.game.game_id}",
                domain="espn.com",
                title="Preview",
                text=text,
                fetched_at=NOW,
                published_at=datetime(2026, 11, 30, 12, 0, tzinfo=UTC),
                content_hash=sha256_hex(text),
                evidence_id=f"ev-{task.game.game_id}",
            )
        ]


@pytest.fixture()
def env(tmp_path):
    database = Database(tmp_path / "p8.db")
    database.initialize()
    repositories = Repositories(database)
    settings = Settings(llm_mode="off", worker_count=2, run_budget_seconds=300, brave_api_key=None)
    clock = FrozenClock(NOW)
    context = AgentContext.create(
        repositories,
        trace=Trace(clock=clock),
        clock=clock,
        settings=settings,
        budget=Budget(name="monitor", deadline_s=300),
        worker_count=2,
    )
    return context, repositories


def _orchestrator(context, provider, scorer: UpsetScorer | None = None) -> MonitorOrchestrator:
    worker = MonitorWorker(context, evidence_provider=provider)
    return MonitorOrchestrator(context, worker=worker, worker_count=2, scorer=scorer)


def _scorer(context, backend=None) -> UpsetScorer:
    specs: list[PreconditionSpec] = demo_specs()
    return UpsetScorer(context, backend or RuleCountBackend(base_rate=0.2), specs=specs)


def test_confirmed_flags_become_ranked_alerts(env) -> None:
    context, _ = env
    provider = EvidenceCounter()
    scorer = _scorer(context)

    outcome = _orchestrator(context, provider, scorer).run(
        demo_games(), demo_specs(), demo_contexts()
    )

    assert outcome.result.status is RunStatus.COMPLETED
    assert len(outcome.confirmed_flags) == 2
    assert [alert.rank for alert in outcome.result.alerts] == [1, 2]
    assert [alert.game.game_id for alert in outcome.result.alerts] == ["401700001", "401700003"]
    assert all(alert.citations for alert in outcome.result.alerts)
    assert outcome.result.alerts[0].score.probability > outcome.result.alerts[1].score.probability
    assert outcome.failures == {}


def test_scoring_can_be_disabled(env) -> None:
    context, _ = env
    provider = EvidenceCounter()

    outcome = _orchestrator(context, provider, _scorer(context)).run(
        demo_games(), demo_specs(), demo_contexts(), MonitorOptions(score=False)
    )

    assert outcome.result.status is RunStatus.COMPLETED
    assert len(outcome.confirmed_flags) == 2
    assert outcome.result.alerts == []


def test_one_scoring_failure_degrades_but_keeps_the_other_alert(env) -> None:
    class FlakyBackend:
        name = ScoreBackend.D3_MINI
        model_version = "flaky"

        def __init__(self) -> None:
            self.inner = RuleCountBackend(base_rate=0.2)

        async def score(self, request: ScoreRequest) -> UpsetScore:
            if request.game.game_id == "401700001":
                raise TransientProviderError("only game 401700001 fails")
            return await self.inner.score(request)

    context, _ = env
    provider = EvidenceCounter()
    scorer = _scorer(context, FlakyBackend())

    outcome = _orchestrator(context, provider, scorer).run(
        demo_games(), demo_specs(), demo_contexts()
    )

    assert outcome.result.status is RunStatus.DEGRADED
    assert [alert.game.game_id for alert in outcome.result.alerts] == ["401700003"]
    assert "401700001" in outcome.failures
    assert "scoring failed" in outcome.failures["401700001"]


def test_empty_slate_never_calls_the_scorer(env) -> None:
    class CountingBackend:
        name = ScoreBackend.CALIBRATED_RULES
        model_version = "counting"

        def __init__(self) -> None:
            self.calls = 0

        async def score(self, request: ScoreRequest) -> UpsetScore:  # pragma: no cover
            self.calls += 1
            raise AssertionError("empty slate must not score")

    context, _ = env
    backend = CountingBackend()
    provider = EvidenceCounter()

    outcome = _orchestrator(context, provider, _scorer(context, backend)).run([], [], {})

    assert outcome.result.status is RunStatus.NO_PRECONDITIONS_MATCHED
    assert outcome.result.alerts == []
    assert backend.calls == 0
    assert provider.calls == []


def test_run_offline_wires_the_scorer_from_settings() -> None:
    args = argparse.Namespace(
        games=None,
        no_cache=True,
        worker_count=2,
        feature_version="features_v1",
    )

    outcome = run_offline(args, settings=Settings(llm_mode="off", demo_mode="offline"))

    assert outcome.result.status is RunStatus.COMPLETED
    assert [alert.game.game_id for alert in outcome.result.alerts] == ["401700001", "401700003"]
    assert all(alert.score.citations for alert in outcome.result.alerts)
