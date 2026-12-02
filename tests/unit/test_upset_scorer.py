"""P8 Upset-Scorer: backend selection, citations, fallback, ranking."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from cfb_upset.agents.base import AgentContext
from cfb_upset.agents.scoring_backends import (
    CalibratedRulesBackend,
    D3MiniBackend,
    RuleCountBackend,
)
from cfb_upset.agents.upset_scorer import UpsetScorer, build_scorer
from cfb_upset.config import Settings
from cfb_upset.contracts import (
    ConfirmedFlag,
    MonitorDecision,
    MonitorDecisionType,
    ScoreBackend,
    ScoreRequest,
    ScreenMatch,
)
from cfb_upset.domain.scoring_model import (
    FAVORITE_IS_HOME_FEATURE,
    MARKET_LOGIT_FEATURE,
    ScorerArtifact,
    save_artifact,
)
from cfb_upset.domain.screen import screen_slate
from cfb_upset.errors import ConfigError, TransientProviderError
from cfb_upset.fixtures.demo import demo_contexts, demo_games, demo_specs
from cfb_upset.ids import FrozenClock
from cfb_upset.observability.trace import Trace
from cfb_upset.store.db import Database
from cfb_upset.store.repositories import Repositories

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)


def _context(settings: Settings | None = None) -> AgentContext:
    database = Database(":memory:")
    database.initialize()
    clock = FrozenClock(NOW)
    return AgentContext.create(
        Repositories(database),
        trace=Trace(clock=clock),
        clock=clock,
        settings=settings or Settings(llm_mode="off"),
    )


def _matches() -> list[ScreenMatch]:
    return screen_slate(demo_games(), demo_specs(), demo_contexts())


def _flag(context: AgentContext, match: ScreenMatch, reason: str = "fixture") -> ConfirmedFlag:
    evidence_ids = [f"ev-{match.game_id}"]
    return ConfirmedFlag(
        game_id=match.game_id,
        matched_specs=list(match.matched_specs),
        rationale=reason,
        evidence_ids=evidence_ids,
        decision=MonitorDecision(
            game_id=match.game_id,
            decision=MonitorDecisionType.CONFIRMED,
            rationale=reason,
            evidence_ids=evidence_ids,
            created_at=context.clock.now(),
        ),
        confirmed_at=context.clock.now(),
    )


def _request(context: AgentContext, match: ScreenMatch, game) -> ScoreRequest:
    scorer = UpsetScorer(context, RuleCountBackend(), specs=demo_specs())
    return scorer.request_for(_flag(context, match), game, demo_contexts()[game.game_id])


def _artifact() -> ScorerArtifact:
    return ScorerArtifact(
        model_version="scorer-test",
        git_sha="sha",
        created_at=NOW,
        training_seasons=[2021],
        feature_names=[MARKET_LOGIT_FEATURE, FAVORITE_IS_HOME_FEATURE],
        coefficients=[-1.0, 0.8, 0.0],
        impute_values={MARKET_LOGIT_FEATURE: 0.0, FAVORITE_IS_HOME_FEATURE: 0.0},
        n_train=100,
        n_calibration=0,
    )


async def test_rule_count_backend_is_deterministic_and_monotone() -> None:
    context = _context()
    matches = {match.game_id: match for match in _matches()}
    games = {game.game_id: game for game in demo_games()}
    backend = RuleCountBackend(base_rate=0.20)
    three = await backend.score(_request(context, matches["401700001"], games["401700001"]))
    two = await backend.score(_request(context, matches["401700003"], games["401700003"]))

    assert three.probability == 0.38
    assert two.probability == 0.32
    assert three.probability > two.probability
    assert three.backend is ScoreBackend.CALIBRATED_RULES
    assert "not a trained probability" in three.rationale


async def test_calibrated_backend_uses_the_artifact() -> None:
    context = _context()
    matches = {match.game_id: match for match in _matches()}
    games = {game.game_id: game for game in demo_games()}
    backend = CalibratedRulesBackend(_artifact(), base_rate=0.2)

    score = await backend.score(_request(context, matches["401700001"], games["401700001"]))

    assert score.model_version == "scorer-test"
    assert score.raw_probability is not None
    assert score.probability == pytest.approx(score.raw_probability, abs=0.2)


async def test_scorer_attaches_only_matched_spec_citations() -> None:
    context = _context()
    matches = _matches()
    games = demo_games()
    specs = demo_specs()
    scorer = UpsetScorer(context, RuleCountBackend(), specs=specs)
    flags = [_flag(context, match) for match in matches if match.matched_count]

    outcome = await scorer.score_flags(
        flags, matches=matches, games=games, contexts=demo_contexts()
    )

    by_game = {alert.game.game_id: alert for alert in outcome.alerts}
    assert set(by_game) == {"401700001", "401700003"}
    assert len(by_game["401700001"].citations) == 3
    assert len(by_game["401700003"].citations) == 2
    assert [alert.rank for alert in outcome.alerts] == [1, 2]
    assert outcome.alerts[0].score.probability > outcome.alerts[1].score.probability
    assert outcome.alerts[0].citations == outcome.alerts[0].score.citations
    assert not outcome.degraded


async def test_provider_failure_degrades_to_fallback_with_an_event() -> None:
    class FailingBackend:
        name = ScoreBackend.D3_MINI
        model_version = "failing"

        async def score(self, request: ScoreRequest):
            raise TransientProviderError("d3-mini unavailable")

    context = _context()
    match = {item.game_id: item for item in _matches()}["401700001"]
    game = {item.game_id: item for item in demo_games()}["401700001"]
    scorer = UpsetScorer(
        context,
        FailingBackend(),
        specs=demo_specs(),
        fallback=RuleCountBackend(base_rate=0.2),
    )

    score = await scorer.score_request(_request(context, match, game))

    assert score.backend is ScoreBackend.CALIBRATED_RULES
    assert score.degraded_reason is not None
    assert "d3-mini unavailable" in score.degraded_reason
    assert score.model_version == "rule-count-p0-v1"
    assert any(event.event_type == "scoring_degraded" for event in context.trace.events)


async def test_provider_failure_without_fallback_is_raised() -> None:
    class FailingBackend:
        name = ScoreBackend.D3_MINI
        model_version = "failing"

        async def score(self, request: ScoreRequest):
            raise TransientProviderError("down")

    context = _context()
    match = {item.game_id: item for item in _matches()}["401700001"]
    game = {item.game_id: item for item in demo_games()}["401700001"]
    scorer = UpsetScorer(context, FailingBackend(), specs=demo_specs())

    with pytest.raises(TransientProviderError):
        await scorer.score_request(_request(context, match, game))


async def test_one_scoring_failure_does_not_hide_the_other_alerts() -> None:
    class FlakyBackend:
        name = ScoreBackend.D3_MINI
        model_version = "flaky"

        def __init__(self) -> None:
            self.inner = RuleCountBackend(base_rate=0.2)

        async def score(self, request: ScoreRequest):
            if request.game.game_id == "401700001":
                raise TransientProviderError("only this game fails")
            return await self.inner.score(request)

    context = _context()
    matches = _matches()
    games = demo_games()
    scorer = UpsetScorer(context, FlakyBackend(), specs=demo_specs())
    flags = [_flag(context, match) for match in matches if match.matched_count]

    outcome = await scorer.score_flags(
        flags, matches=matches, games=games, contexts=demo_contexts()
    )

    assert "401700001" in outcome.failures
    assert [alert.game.game_id for alert in outcome.alerts] == ["401700003"]
    assert outcome.degraded


async def test_flag_for_an_unknown_game_is_a_failure_not_a_crash() -> None:
    context = _context()
    match = {item.game_id: item for item in _matches()}["401700001"]
    scorer = UpsetScorer(context, RuleCountBackend(), specs=demo_specs())

    outcome = await scorer.score_flags(
        [_flag(context, match)], matches=[match], games=[], contexts={}
    )

    assert outcome.failures == {"401700001": "confirmed flag references an unknown game"}
    assert outcome.alerts == []


def test_build_scorer_explicit_rule_count() -> None:
    scorer = build_scorer(
        _context(),
        demo_specs(),
        settings=Settings(llm_mode="off", scorer_backend="rule_count"),
    )

    assert isinstance(scorer.backend, RuleCountBackend)


def test_build_scorer_auto_without_artifact_uses_rule_count(tmp_path) -> None:
    scorer = build_scorer(
        _context(),
        demo_specs(),
        settings=Settings(
            llm_mode="off",
            scorer_backend="auto",
            scorer_model_path=str(tmp_path / "missing.json"),
        ),
    )

    assert isinstance(scorer.backend, RuleCountBackend)


def test_build_scorer_auto_uses_a_present_artifact(tmp_path) -> None:
    path = tmp_path / "scorer.json"
    save_artifact(_artifact(), path)

    scorer = build_scorer(
        _context(),
        demo_specs(),
        settings=Settings(llm_mode="off", scorer_backend="auto", scorer_model_path=str(path)),
    )

    assert isinstance(scorer.backend, CalibratedRulesBackend)


def test_build_scorer_calibrated_rules_without_artifact_is_a_config_error(tmp_path) -> None:
    with pytest.raises(ConfigError):
        build_scorer(
            _context(),
            demo_specs(),
            settings=Settings(
                llm_mode="off",
                scorer_backend="calibrated_rules",
                scorer_model_path=str(tmp_path / "missing.json"),
            ),
        )


def test_build_scorer_d3_mini_is_opt_in_and_has_a_fallback(tmp_path) -> None:
    scorer = build_scorer(
        _context(),
        demo_specs(),
        settings=Settings(
            llm_mode="off",
            scorer_backend="d3_mini",
            scorer_model_path=str(tmp_path / "missing.json"),
        ),
    )

    assert isinstance(scorer.backend, D3MiniBackend)
    assert isinstance(scorer.fallback, RuleCountBackend)


def test_request_id_is_stable_for_the_same_flag() -> None:
    context = _context()
    match = {item.game_id: item for item in _matches()}["401700001"]
    game = {item.game_id: item for item in demo_games()}["401700001"]
    scorer = UpsetScorer(context, RuleCountBackend(), specs=demo_specs())
    flag = _flag(context, match)

    first = scorer.request_for(flag, game, demo_contexts()[game.game_id])
    second = scorer.request_for(flag, game, demo_contexts()[game.game_id])

    assert first.request_id == second.request_id
    assert first.market_prob == pytest.approx(0.28)


def test_titles_are_preserved_as_key_signals() -> None:
    import asyncio

    context = _context()
    match = {item.game_id: item for item in _matches()}["401700001"]
    game = {item.game_id: item for item in demo_games()}["401700001"]
    scorer = UpsetScorer(context, RuleCountBackend(), specs=demo_specs())

    score = asyncio.run(scorer.score_request(_request(context, match, game)))

    assert score.key_signals == [matched.title for matched in match.matched_specs]
