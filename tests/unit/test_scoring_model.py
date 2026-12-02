"""P8 scorer artifact: calibration, leakage guards, feature projection."""

from __future__ import annotations

from datetime import UTC, datetime

import numpy as np
import pytest

from cfb_upset.agents.upset_scorer import UpsetScorer
from cfb_upset.contracts import MatchedSpec, ScoreRequest
from cfb_upset.domain.scoring_model import (
    FAVORITE_IS_HOME_FEATURE,
    MARKET_LOGIT_FEATURE,
    MATCHED_COUNT_FEATURE,
    STRENGTH_FEATURE,
    CalibrationSpec,
    ScorerArtifact,
    TrainingRow,
    feature_names_for_specs,
    fit_artifact,
    load_artifact,
    logit,
    request_features,
    save_artifact,
    select_calibration,
    sigmoid,
    spec_feature_name,
)
from cfb_upset.errors import ContractError, LeakageError
from cfb_upset.fixtures.demo import demo_contexts, demo_games, demo_specs

NAMES = [MARKET_LOGIT_FEATURE, FAVORITE_IS_HOME_FEATURE, STRENGTH_FEATURE, MATCHED_COUNT_FEATURE]


def _rows(count: int = 600) -> list[TrainingRow]:
    rng = np.random.default_rng(7)
    rows: list[TrainingRow] = []
    for index in range(count):
        season = 2021 + index % 3
        market = float(rng.normal(0.8, 0.4))
        home = float(rng.integers(0, 2))
        strength = float(rng.normal(0.0, 1.0))
        matched = float(rng.integers(0, 3))
        eta = -1.2 + 0.5 * market + 0.3 * strength - 0.2 * matched
        upset = bool(rng.random() < 1.0 / (1.0 + np.exp(-eta)))
        rows.append(
            TrainingRow(
                game_id=f"g{index}",
                season=season,
                upset=upset,
                features={
                    MARKET_LOGIT_FEATURE: market,
                    FAVORITE_IS_HOME_FEATURE: home,
                    STRENGTH_FEATURE: strength,
                    MATCHED_COUNT_FEATURE: matched,
                },
            )
        )
    return rows


def _fit(rows: list[TrainingRow]) -> ScorerArtifact:
    return fit_artifact(
        rows,
        feature_names=NAMES,
        training_seasons=[2021, 2022],
        calibration_season=2023,
        model_version="test-scorer",
        created_at=datetime(2026, 12, 2, tzinfo=UTC),
    )


def test_sigmoid_and_logit_are_inverses() -> None:
    for probability in (0.01, 0.2, 0.5, 0.8, 0.99):
        assert sigmoid(logit(probability)) == pytest.approx(probability, abs=1e-9)


def test_fit_selects_a_calibration_map_and_records_window() -> None:
    artifact = _fit(_rows())

    assert artifact.training_seasons == [2021, 2022]
    assert artifact.calibration_season == 2023
    assert artifact.n_train == 400
    assert artifact.n_calibration == 200
    assert artifact.calibration.method in {"platt", "isotonic"}
    assert set(artifact.selection) == {"platt", "isotonic"}
    assert len(artifact.coefficients) == len(NAMES) + 1
    assert 0.0 <= artifact.probability(_rows()[0].features) <= 1.0


def test_fit_refuses_the_test_season_as_a_training_window() -> None:
    with pytest.raises(LeakageError):
        fit_artifact(
            _rows(),
            feature_names=NAMES,
            training_seasons=[2021, 2022, 2025],
            calibration_season=2024,
            model_version="bad",
        )


def test_fit_refuses_rows_that_contain_the_test_season() -> None:
    rows = _rows()
    rows.append(
        TrainingRow(
            game_id="leak",
            season=2025,
            upset=True,
            features={name: 0.0 for name in NAMES},
        )
    )

    with pytest.raises(LeakageError):
        _fit(rows)


def test_fit_requires_enough_rows_and_a_feature() -> None:
    with pytest.raises(ContractError):
        fit_artifact(
            _rows(10),
            feature_names=NAMES,
            training_seasons=[2021, 2022],
            calibration_season=2023,
            model_version="tiny",
        )
    with pytest.raises(ContractError):
        fit_artifact(
            _rows(),
            feature_names=[],
            training_seasons=[2021, 2022],
            calibration_season=2023,
            model_version="empty",
        )


def test_artifact_validates_shape_and_never_trains_on_test() -> None:
    with pytest.raises(ValueError):
        ScorerArtifact(
            model_version="bad",
            git_sha="sha",
            created_at=datetime(2026, 12, 2, tzinfo=UTC),
            training_seasons=[2025],
            feature_names=["x"],
            coefficients=[0.0, 1.0],
            n_train=10,
            n_calibration=0,
        )
    with pytest.raises(ValueError):
        ScorerArtifact(
            model_version="bad",
            git_sha="sha",
            created_at=datetime(2026, 12, 2, tzinfo=UTC),
            training_seasons=[2021],
            feature_names=["x"],
            coefficients=[0.0],
            n_train=10,
            n_calibration=0,
        )


def test_isotonic_knots_must_be_monotone() -> None:
    with pytest.raises(ValueError):
        CalibrationSpec(method="isotonic", knots_x=[0.1, 0.2], knots_y=[0.5, 0.4])
    with pytest.raises(ValueError):
        CalibrationSpec(method="isotonic", knots_x=[0.2, 0.1], knots_y=[0.1, 0.2])


def test_calibration_maps_are_monotone_and_bounded() -> None:
    raw = np.linspace(0.01, 0.99, 50)
    outcomes = (raw > 0.6).astype(float)
    spec, selection = select_calibration(raw, outcomes)
    mapped = [spec.apply(float(value)) for value in raw]

    assert all(0.0 <= value <= 1.0 for value in mapped)
    assert all(b >= a - 1e-12 for a, b in zip(mapped, mapped[1:], strict=False))
    assert set(selection) == {"platt", "isotonic"}


def test_artifact_probability_uses_imputation() -> None:
    artifact = ScorerArtifact(
        model_version="manual",
        git_sha="sha",
        created_at=datetime(2026, 12, 2, tzinfo=UTC),
        training_seasons=[2021],
        feature_names=["x"],
        coefficients=[0.0, 1.0],
        impute_values={"x": 0.5},
        n_train=10,
        n_calibration=0,
    )

    assert artifact.raw_probability({}) == pytest.approx(sigmoid(0.5))
    assert artifact.probability({"x": 2.0}) == pytest.approx(sigmoid(2.0))


def test_save_and_load_round_trip(tmp_path) -> None:
    artifact = _fit(_rows())
    path = tmp_path / "models" / "scorer.json"
    save_artifact(artifact, path)

    loaded = load_artifact(path)

    assert loaded == artifact


def test_request_features_use_home_probability_and_matched_specs() -> None:
    game = demo_games()[0]
    contexts = demo_contexts()
    # Explicit stored feature wins over the odds payload.
    context = dict(contexts[game.game_id])
    context["market_prob_home"] = 0.4
    context["strength_diff"] = 1.5
    request = ScoreRequest(
        request_id="r1",
        game=game,
        market_prob=0.4,
        context=context,
        created_at=datetime(2026, 12, 2, tzinfo=UTC),
    )

    features = request_features(request, base_rate=0.2)

    assert features[MARKET_LOGIT_FEATURE] == pytest.approx(logit(0.6))
    assert features[FAVORITE_IS_HOME_FEATURE] == 0.0
    assert features[STRENGTH_FEATURE] == 1.5
    assert features[MATCHED_COUNT_FEATURE] == 0.0


def test_request_for_converts_favourite_probability_to_home_probability() -> None:
    from cfb_upset.agents.base import AgentContext
    from cfb_upset.agents.scoring_backends import RuleCountBackend
    from cfb_upset.config import Settings
    from cfb_upset.contracts import (
        ConfirmedFlag,
        MonitorDecision,
        MonitorDecisionType,
        RuleEvidence,
        RuleOp,
        ScreenState,
    )
    from cfb_upset.ids import FrozenClock
    from cfb_upset.observability.trace import Trace
    from cfb_upset.store.db import Database
    from cfb_upset.store.repositories import Repositories

    database = Database(":memory:")
    database.initialize()
    clock = FrozenClock(datetime(2026, 12, 2, tzinfo=UTC))
    context = AgentContext.create(
        Repositories(database),
        trace=Trace(clock=clock),
        clock=clock,
        settings=Settings(llm_mode="off"),
    )
    scorer = UpsetScorer(context, RuleCountBackend(), specs=demo_specs())
    game = demo_games()[0]  # favourite (0.72) is the away team
    evidence = RuleEvidence(
        field="rest_days_away", op=RuleOp.LE, threshold=5, observed=4, state=ScreenState.TRUE
    )
    flag = ConfirmedFlag(
        game_id=game.game_id,
        matched_specs=[
            MatchedSpec(
                spec_id=scorer.specs[0].spec_id,
                version=1,
                title=scorer.specs[0].title,
                evidence=evidence,
            )
        ],
        rationale="fixture",
        evidence_ids=["ev-1"],
        decision=MonitorDecision(
            game_id=game.game_id,
            decision=MonitorDecisionType.CONFIRMED,
            rationale="fixture",
            evidence_ids=["ev-1"],
            created_at=clock.now(),
        ),
        confirmed_at=clock.now(),
    )

    request = scorer.request_for(flag, game, {})

    # Favourite is away at 0.72, so the home team is a 0.28 underdog.
    assert request.market_prob == pytest.approx(0.28)


def test_feature_names_stay_stable_and_sorted() -> None:
    specs = demo_specs()
    first = feature_names_for_specs(specs)
    second = feature_names_for_specs(list(reversed(specs)))

    assert first == second
    assert first[:4] == NAMES
    included = first[4:]
    assert included == sorted(spec_feature_name(spec.spec_id, spec.version) for spec in specs)
