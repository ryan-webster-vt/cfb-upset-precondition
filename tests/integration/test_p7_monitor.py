"""P7 acceptance: screen first, selected games only, parallel workers, replay."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest

from cfb_upset.agents.base import AgentContext
from cfb_upset.agents.monitor_orchestrator import MonitorOptions, MonitorOrchestrator
from cfb_upset.agents.monitor_worker import MonitorWorker
from cfb_upset.config import Settings
from cfb_upset.contracts import FetchedPage, MonitorDecisionType, RunStatus
from cfb_upset.domain.screen import screen_game
from cfb_upset.fixtures.demo import demo_contexts, demo_games, demo_specs
from cfb_upset.ids import FrozenClock, sha256_hex
from cfb_upset.observability.budget import Budget
from cfb_upset.observability.trace import Trace
from cfb_upset.store.db import Database
from cfb_upset.store.repositories import Repositories

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)


class EvidenceCounter:
    def __init__(self, *, fail_games: set[str] | None = None, text: str | None = None) -> None:
        self.calls: list[str] = []
        self.worker_ids: list[str] = []
        self.fail_games = fail_games or set()
        self.text = text

    async def __call__(self, task):
        self.calls.append(task.game.game_id)
        self.worker_ids.append(task.worker_id)
        await asyncio.sleep(0)
        if task.game.game_id in self.fail_games:
            raise RuntimeError("fixture provider failed")
        text = self.text or "This preview notes short rest, long road trip travel, and look ahead."
        return [
            FetchedPage(
                url=f"https://www.espn.com/college-football/story/{task.game.game_id}",
                domain="espn.com",
                title="Preview",
                text=text,
                fetched_at=NOW,
                published_at=datetime(2026, 11, 26, 12, 0, tzinfo=UTC),
                content_hash=sha256_hex(text),
                evidence_id=f"ev-{task.game.game_id}",
            )
        ]


@pytest.fixture()
def env(tmp_path):
    database = Database(tmp_path / "p7.db")
    database.initialize()
    repositories = Repositories(database)
    settings = Settings(
        llm_mode="off",
        worker_count=2,
        run_budget_seconds=300,
        brave_api_key=None,
    )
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


def _orchestrator(context, provider) -> MonitorOrchestrator:
    worker = MonitorWorker(context, evidence_provider=provider)
    return MonitorOrchestrator(context, worker=worker, worker_count=2)


def test_empty_slate_makes_zero_calls(env) -> None:
    context, _ = env
    provider = EvidenceCounter()
    outcome = _orchestrator(context, provider).run([], demo_specs(), {})

    assert outcome.result.status is RunStatus.NO_PRECONDITIONS_MATCHED
    assert provider.calls == []
    assert outcome.attempts == []


def test_unmatched_slate_makes_zero_calls(env) -> None:
    context, _ = env
    provider = EvidenceCounter()
    game = next(item for item in demo_games() if item.game_id == "401700002")

    outcome = _orchestrator(context, provider).run(
        [game], demo_specs(), demo_contexts(), MonitorOptions()
    )

    assert outcome.result.status is RunStatus.NO_PRECONDITIONS_MATCHED
    assert provider.calls == []


def test_only_selected_games_are_processed(env) -> None:
    context, _ = env
    provider = EvidenceCounter()
    games = demo_games()

    outcome = _orchestrator(context, provider).run(
        games,
        demo_specs(),
        demo_contexts(),
        MonitorOptions(selected_game_ids=["401700001"]),
    )

    assert outcome.result.status is RunStatus.COMPLETED
    assert provider.calls == ["401700001"]
    assert len(outcome.confirmed_flags) == 1
    assert outcome.confirmed_flags[0].evidence_ids == ["ev-401700001"]


def test_all_dropped_returns_no_qualifying_flags(env) -> None:
    context, _ = env
    provider = EvidenceCounter(text="A generic preview with no rule language.")

    outcome = _orchestrator(context, provider).run(
        demo_games(), demo_specs(), demo_contexts(), MonitorOptions()
    )

    assert outcome.result.status is RunStatus.NO_QUALIFYING_FLAGS
    assert outcome.confirmed_flags == []
    assert outcome.attempts


def test_failure_is_isolated_to_one_game(env) -> None:
    context, _ = env

    class ExplodingWorker(MonitorWorker):
        async def run(self, task, **kwargs):
            if task.game.game_id == "401700003":
                raise RuntimeError("worker crashed")
            return await super().run(task, **kwargs)

    worker = ExplodingWorker(context, evidence_provider=EvidenceCounter())
    orchestrator = MonitorOrchestrator(context, worker=worker, worker_count=2)

    outcome = orchestrator.run(demo_games(), demo_specs(), demo_contexts(), MonitorOptions())

    assert outcome.result.status is RunStatus.DEGRADED
    assert outcome.result.degraded is True
    assert "401700003" in outcome.failures
    assert [flag.game_id for flag in outcome.confirmed_flags] == ["401700001"]


def test_two_workers_interleave(env) -> None:
    context, _ = env
    provider = EvidenceCounter()
    base = next(item for item in demo_games() if item.game_id == "401700001")
    games = [base.model_copy(update={"game_id": f"game-{index}"}) for index in range(4)]
    contexts = {game.game_id: demo_contexts()["401700001"] for game in games}

    outcome = _orchestrator(context, provider).run(games, demo_specs(), contexts, MonitorOptions())

    started = [event for event in outcome.result.events if event.event_type == "monitor_started"]
    worker_ids = [event.payload["worker_id"] for event in started]
    assert set(worker_ids) == {"monitor-worker-1", "monitor-worker-2"}
    assert worker_ids[0] != worker_ids[1]
    assert len(outcome.attempts) == 4


def test_second_run_replays_cache_without_provider_calls(env) -> None:
    context, _ = env
    provider = EvidenceCounter()
    orchestrator = _orchestrator(context, provider)
    games = demo_games()
    options = MonitorOptions()

    first = orchestrator.run(games, demo_specs(), demo_contexts(), options)
    calls_after_first = list(provider.calls)
    second = orchestrator.run(games, demo_specs(), demo_contexts(), options)

    assert first.result.status is RunStatus.COMPLETED
    assert second.result.status is RunStatus.COMPLETED
    assert provider.calls == calls_after_first
    assert second.cache_hits == 2
    assert [a.decision.model_dump(exclude={"created_at"}) for a in first.attempts] == [
        a.decision.model_dump(exclude={"created_at"}) for a in second.attempts
    ]


def test_budget_exhaustion_returns_degraded(env) -> None:
    context, _ = env
    context.budget = Budget(name="monitor", deadline_s=0)
    orchestrator = _orchestrator(context, EvidenceCounter())

    outcome = orchestrator.run(demo_games(), demo_specs(), demo_contexts(), MonitorOptions())

    assert outcome.result.status is RunStatus.DEGRADED
    assert outcome.result.degraded is True
    assert set(outcome.failures) == {"401700001", "401700003"}
    assert all("budget exhausted" in reason for reason in outcome.failures.values())


def test_cache_key_ignores_fetch_time_provenance() -> None:
    from cfb_upset.store.cache import monitor_cache_key

    game = demo_games()[0]
    reread = game.model_copy(
        update={
            "provenance": {},
            "weather": game.weather.model_copy(
                update={"known_at": datetime(2026, 11, 28, 6, tzinfo=UTC)}
            ),
        }
    )

    specs = demo_specs()
    first = monitor_cache_key(game=game, specs=specs, context=demo_contexts()[game.game_id])
    second = monitor_cache_key(game=reread, specs=specs, context=demo_contexts()[game.game_id])

    assert first == second


def test_offline_cli_writes_a_report(tmp_path) -> None:
    import json

    from cfb_upset.pipelines.run_monitor import main

    exit_code = main(
        [
            "--offline",
            "--report-dir",
            str(tmp_path),
            "--games",
            "401700001",
        ]
    )

    assert exit_code == 0
    payloads = list(tmp_path.glob("run_*.json"))
    assert len(payloads) == 1
    body = json.loads(payloads[0].read_text(encoding="utf-8"))
    assert body["status"] == "completed"
    assert body["decisions"][0]["decision"] == "confirmed"
    assert body["confirmed_flags"][0]["evidence_ids"]


def test_worker_returns_insufficient_when_model_faults(env) -> None:
    context, _ = env

    class BrokenModel:
        async def choose(self, task, pages):
            raise RuntimeError("model down")

    game = next(item for item in demo_games() if item.game_id == "401700001")
    match = screen_game(game, demo_specs(), demo_contexts()[game.game_id])
    from cfb_upset.contracts import MonitorTask

    task = MonitorTask(
        task_id="task-1",
        game=game,
        matched_specs=match.matched_specs,
        context=demo_contexts()[game.game_id],
        worker_id="monitor-worker-1",
    )
    worker = MonitorWorker(
        context,
        evidence_provider=EvidenceCounter(),
        decision_model=BrokenModel(),
    )
    context.settings = context.settings.model_copy(update={"llm_mode": "required"})

    attempt = asyncio.run(worker.run(task, cache_key="k"))

    assert attempt.decision.decision is MonitorDecisionType.INSUFFICIENT
    assert "decision model failed" in attempt.decision.rationale
