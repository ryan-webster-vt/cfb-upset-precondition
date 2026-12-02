"""P7.4 deterministic monitor fallback: explicit evidence or insufficient."""

from __future__ import annotations

from datetime import UTC, datetime

from cfb_upset.agents.monitor_worker import deterministic_decision, insufficient
from cfb_upset.contracts import FetchedPage, MonitorDecisionType
from cfb_upset.domain.screen import screen_game
from cfb_upset.fixtures.demo import demo_contexts, demo_games, demo_specs
from cfb_upset.ids import sha256_hex

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)


def _task():
    game = next(item for item in demo_games() if item.game_id == "401700001")
    match = screen_game(game, demo_specs(), demo_contexts()[game.game_id])
    from cfb_upset.contracts import MonitorTask

    return MonitorTask(
        task_id=f"task-{game.game_id}",
        game=game,
        matched_specs=match.matched_specs,
        context=demo_contexts()[game.game_id],
        worker_id="monitor-worker-1",
    )


def _page(text: str, evidence_id: str = "ev-1") -> FetchedPage:
    return FetchedPage(
        url="https://www.espn.com/college-football/story/test",
        domain="espn.com",
        title="Preview",
        text=text,
        fetched_at=NOW,
        published_at=datetime(2026, 11, 26, 12, 0, tzinfo=UTC),
        content_hash=sha256_hex(text),
        evidence_id=evidence_id,
    )


def test_deterministic_confirms_only_with_predicate_and_snapshot() -> None:
    task = _task()
    page = _page("The preview notes short rest and a long road trip travel spot.")

    decision = deterministic_decision(task, [page], now=NOW)

    assert decision.decision is MonitorDecisionType.CONFIRMED
    assert decision.evidence_ids == ["ev-1"]
    assert decision.quotes
    assert decision.created_at == NOW
    assert "Deterministic confirmation" in decision.rationale


def test_deterministic_is_insufficient_without_predicate() -> None:
    task = _task()

    decision = deterministic_decision(
        task, [_page("A generic preview with no rule language.")], now=NOW
    )

    assert decision.decision is MonitorDecisionType.INSUFFICIENT
    assert decision.evidence_ids == []
    assert decision.created_at == NOW


def test_deterministic_is_insufficient_without_retrievable_snapshot() -> None:
    task = _task()
    page = _page("short rest and long road trip travel").model_copy(update={"evidence_id": None})

    decision = deterministic_decision(task, [page], now=NOW)

    assert decision.decision is MonitorDecisionType.INSUFFICIENT


def test_insufficient_helper_is_typed() -> None:
    decision = insufficient(_task(), rationale="nothing found", now=NOW)

    assert decision.decision is MonitorDecisionType.INSUFFICIENT
    assert decision.probabilities[MonitorDecisionType.INSUFFICIENT.value] == 1.0
    assert decision.created_at == NOW
