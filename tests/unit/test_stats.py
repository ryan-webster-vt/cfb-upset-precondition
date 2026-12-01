"""P6.1/P6.3 statistics: RD, cluster bootstrap, OR, LR test, and stability."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pytest

from cfb_upset.contracts import (
    DatasetSplit,
    GameStatus,
    HistoricalGameRecord,
    PreconditionSpec,
    RuleOp,
    RuleSpec,
    TeamInfo,
)
from cfb_upset.domain.stats import (
    STABILITY_REQUIRED_SEASONS,
    Contingency,
    Observation,
    analyse_spec,
    benjamini_hochberg,
    cluster_bootstrap_risk_difference,
    dev_season_stability,
    fit_logistic,
)
from cfb_upset.pipelines.build_preconditions import main
from cfb_upset.store.db import Database
from cfb_upset.store.repositories import Repositories, StoredFeature, StoredField

BASE = datetime(2021, 9, 4, 16, 0, tzinfo=UTC)
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def obs(
    game_id: str,
    season: int,
    holds: bool,
    upset: bool,
    *,
    market_prob: float | None = 0.7,
    strength_diff: float | None = 0.0,
) -> Observation:
    return Observation(
        game_id=game_id,
        season=season,
        holds=holds,
        upset=upset,
        market_prob=market_prob,
        strength_diff=strength_diff,
    )


# --- 2x2 table -------------------------------------------------------------


def test_contingency_hand_computed_values() -> None:
    table = Contingency(a=20, b=30, c=10, d=90)

    assert table.n == 150
    assert table.positives == 50
    assert table.negatives == 100
    assert table.upsets == 30
    assert table.risk_diff == pytest.approx(0.30)
    assert table.odds_ratio == pytest.approx(6.0)
    assert table.odds_ratio_haldane == pytest.approx((20.5 * 90.5) / (30.5 * 10.5))


def test_contingency_from_observations_counts_exposure_not_outcome() -> None:
    rows = (
        [obs(f"a{i}", 2021, True, True) for i in range(5)]
        + [obs(f"b{i}", 2022, True, False) for i in range(7)]
        + [obs(f"c{i}", 2023, False, True) for i in range(3)]
        + [obs(f"d{i}", 2021, False, False) for i in range(11)]
    )

    table = Contingency.from_observations(rows)

    assert (table.a, table.b, table.c, table.d) == (5, 7, 3, 11)
    assert table.positives == 12
    assert table.upsets == 8


def test_risk_difference_is_undefined_without_both_groups() -> None:
    assert Contingency(a=5, b=5, c=0, d=0).risk_diff is None
    assert Contingency(a=0, b=0, c=5, d=5).risk_diff is None


def test_odds_ratio_is_undefined_on_a_zero_cell_but_haldane_is_not() -> None:
    table = Contingency(a=5, b=0, c=3, d=9)

    assert table.odds_ratio is None
    assert table.odds_ratio_haldane == pytest.approx((5.5 * 9.5) / (0.5 * 3.5))


# --- cluster bootstrap -----------------------------------------------------


def test_cluster_bootstrap_is_deterministic_and_brackets_the_point() -> None:
    rows = []
    for season in (2021, 2022, 2023):
        rows.extend(obs(f"h{season}-{i}", season, True, i < 12) for i in range(20))
        rows.extend(obs(f"n{season}-{i}", season, False, i < 8) for i in range(40))
    point = Contingency.from_observations(rows).risk_diff

    first = cluster_bootstrap_risk_difference(rows, resamples=200, seed=7)
    second = cluster_bootstrap_risk_difference(rows, resamples=200, seed=7)

    assert first == second
    assert first.clusters == (2021, 2022, 2023)
    assert first.unit == "season"
    assert first.valid_resamples == 200
    assert first.ci_low is not None and first.ci_high is not None
    assert first.ci_low <= point <= first.ci_high


def test_bootstrap_falls_back_to_games_for_a_single_season() -> None:
    rows = [obs(f"h{i}", 2024, True, i < 12) for i in range(20)] + [
        obs(f"n{i}", 2024, False, i < 8) for i in range(40)
    ]
    point = Contingency.from_observations(rows).risk_diff

    result = cluster_bootstrap_risk_difference(rows, resamples=200, seed=3)

    assert result.unit == "game"
    assert result.valid_resamples == 200
    assert result.ci_low is not None and result.ci_high is not None
    assert result.ci_low < point < result.ci_high


def test_cluster_bootstrap_reports_unusable_interval_when_exposure_is_constant() -> None:
    rows = [obs(f"g{i}", 2021, True, i % 2 == 0) for i in range(20)]

    result = cluster_bootstrap_risk_difference(rows, resamples=50, seed=1)

    assert result.ci_low is None
    assert result.ci_high is None
    assert result.valid_resamples == 0


def test_cluster_bootstrap_rejects_bad_arguments() -> None:
    with pytest.raises(ValueError):
        cluster_bootstrap_risk_difference([], resamples=0)
    with pytest.raises(ValueError):
        cluster_bootstrap_risk_difference([], confidence=1.5)


# --- dev-season stability --------------------------------------------------


def _season_rows(season: int, *, holds_upsets: int, not_upsets: int) -> list[Observation]:
    return [obs(f"{season}-h{i}", season, True, i < holds_upsets) for i in range(10)] + [
        obs(f"{season}-n{i}", season, False, i < not_upsets) for i in range(10)
    ]


def test_dev_season_stability_flags_two_of_three_positive_seasons() -> None:
    rows = (
        _season_rows(2021, holds_upsets=6, not_upsets=2)  # +0.4
        + _season_rows(2022, holds_upsets=3, not_upsets=1)  # +0.2
        + _season_rows(2023, holds_upsets=1, not_upsets=5)  # -0.4
    )

    result = dev_season_stability(rows)

    assert result.applicable is True
    assert result.required == STABILITY_REQUIRED_SEASONS
    assert [effect.season for effect in result.seasons] == [2021, 2022, 2023]
    assert result.positive_seasons == 2
    assert result.negative_seasons == 1
    assert result.stable is True
    assert result.summary == "2/3 +"


def test_dev_season_stability_is_not_applicable_for_a_single_season() -> None:
    rows = _season_rows(2024, holds_upsets=6, not_upsets=2)

    result = dev_season_stability(rows)

    assert result.applicable is False
    assert result.stable is None
    assert result.summary.startswith("n/a")


def test_dev_season_stability_needs_two_matching_signs() -> None:
    rows = (
        _season_rows(2021, holds_upsets=6, not_upsets=2)  # +0.4
        + _season_rows(2022, holds_upsets=2, not_upsets=6)  # -0.4
        + _season_rows(2023, holds_upsets=4, not_upsets=4)  # 0.0
    )

    result = dev_season_stability(rows)

    assert result.stable is False
    assert result.positive_seasons == 1
    assert result.negative_seasons == 1
    assert result.defined_seasons == 2
    assert result.summary.startswith("unstable")


def test_analyse_spec_embeds_stability_in_diagnostics() -> None:
    rows = (
        _season_rows(2021, holds_upsets=6, not_upsets=2)
        + _season_rows(2022, holds_upsets=3, not_upsets=1)
        + _season_rows(2023, holds_upsets=1, not_upsets=5)
    )

    effect = analyse_spec(
        rows,
        spec_id="spec-stable",
        spec_version=1,
        split=DatasetSplit.DEV,
        resamples=50,
    )

    assert effect.stability is not None
    assert effect.stability.stable is True
    assert effect.diagnostics["stability"]["summary"] == "2/3 +"
    assert effect.diagnostics["stability"]["seasons"][0]["season"] == 2021


# --- Benjamini–Hochberg ----------------------------------------------------


def test_benjamini_hochberg_hand_computed() -> None:
    q_values = benjamini_hochberg([0.01, 0.02, 0.03, 0.04, 0.05])

    assert q_values == pytest.approx([0.05, 0.05, 0.05, 0.05, 0.05])


def test_benjamini_hochberg_ignores_missing_p_values() -> None:
    q_values = benjamini_hochberg([0.01, None, 0.04])

    assert q_values[0] == pytest.approx(0.02)
    assert q_values[1] is None
    assert q_values[2] == pytest.approx(0.04)


def test_benjamini_hochberg_is_monotone_in_p() -> None:
    p_values = [0.001, 0.2, 0.9, 0.5]
    q_values = benjamini_hochberg(p_values)

    pairs = sorted((p, q) for p, q in zip(p_values, q_values, strict=True) if q is not None)
    qs = [q for _, q in pairs]
    assert qs == sorted(qs)
    assert all(0.0 <= value <= 1.0 for value in qs)


def test_benjamini_hochberg_matches_statsmodels_on_random_vectors() -> None:
    statsmodels = pytest.importorskip("statsmodels.stats.multitest")
    rng = np.random.default_rng(2026)
    worst = 0.0
    for _ in range(1000):
        size = int(rng.integers(1, 41))
        p_values = rng.random(size)
        ours = benjamini_hochberg(list(p_values))
        expected = statsmodels.multipletests(p_values, method="fdr_bh")[1]
        worst = max(
            worst,
            max(abs(float(a) - float(b)) for a, b in zip(ours, expected, strict=True)),
        )
    assert worst < 1e-12


def test_benjamini_hochberg_null_simulation_controls_false_discoveries() -> None:
    # 2,000 synthetic null corpora × 20 specs; the family-wise FDP should stay
    # near q, not blow past it. This is the §8.2 P6 gate control.
    rng = np.random.default_rng(7)
    corpora = 2000
    specs = 20
    q = 0.10
    flagged = 0
    for _ in range(corpora):
        q_values = benjamini_hochberg(list(rng.random(specs)))
        if any(value is not None and value < q for value in q_values):
            flagged += 1
    assert flagged / corpora <= 0.13


# --- logistic model --------------------------------------------------------


def _synthetic_logistic(n: int = 4000, seed: int = 7, holds_effect: float = 0.9):
    rng = np.random.default_rng(seed)
    market = rng.normal(size=n)
    strength = rng.normal(size=n)
    holds = (rng.random(n) < 0.4).astype(float)
    logit = -1.5 + 0.7 * market + holds_effect * holds
    outcome = (rng.random(n) < 1.0 / (1.0 + np.exp(-logit))).astype(float)
    return market, strength, holds, outcome


def test_fit_logistic_recovers_a_known_coefficient() -> None:
    market, strength, holds, outcome = _synthetic_logistic()
    design = np.column_stack([np.ones(len(market)), holds, market, strength])

    fit = fit_logistic(design, outcome)

    assert fit is not None
    assert fit.converged
    assert fit.coefficients[1] == pytest.approx(0.9, abs=0.15)
    assert fit.standard_errors[1] > 0.0


def test_fit_logistic_handles_separation_without_crashing() -> None:
    holds = np.array([0.0] * 20 + [1.0] * 20)
    design = np.column_stack([np.ones(40), holds])
    outcome = holds.copy()  # perfectly separated

    fit = fit_logistic(design, outcome, max_iter=50)

    assert fit is None or not fit.converged


# --- spec effect -----------------------------------------------------------


def test_analyse_spec_detects_a_planted_effect() -> None:
    market, strength, holds, outcome = _synthetic_logistic(seed=11)
    rows = [
        obs(
            str(index),
            2021 + index % 3,
            bool(holds[index]),
            bool(outcome[index]),
            market_prob=float(1.0 / (1.0 + np.exp(-market[index]))),
            strength_diff=float(strength[index]),
        )
        for index in range(len(market))
    ]

    effect = analyse_spec(
        rows,
        spec_id="spec-planted",
        spec_version=1,
        split=DatasetSplit.DEV,
        resamples=300,
        seed=11,
    )

    assert effect.n == len(rows)
    assert effect.risk_diff is not None and effect.risk_diff > 0.10
    assert effect.ci_low is not None and effect.ci_low > 0.0
    assert effect.odds_ratio_adjusted is not None and effect.odds_ratio_adjusted > 1.25
    assert effect.p_value_lr is not None and effect.p_value_lr < 0.01
    assert effect.p_value == effect.p_value_lr
    assert effect.method == "cluster_bootstrap_rd+logit_lr"


def test_analyse_spec_null_effect_is_not_significant() -> None:
    market, strength, holds, outcome = _synthetic_logistic(seed=7, holds_effect=0.0)
    rows = [
        obs(
            str(index),
            2021 + index % 3,
            bool(holds[index]),
            bool(outcome[index]),
            market_prob=float(1.0 / (1.0 + np.exp(-market[index]))),
            strength_diff=float(strength[index]),
        )
        for index in range(len(market))
    ]

    effect = analyse_spec(
        rows,
        spec_id="spec-null",
        spec_version=1,
        split=DatasetSplit.DEV,
        resamples=200,
        seed=7,
    )

    assert effect.odds_ratio_adjusted == pytest.approx(1.0, abs=0.25)
    assert effect.adjusted_ci_low is not None and effect.adjusted_ci_low < 1.0
    assert effect.adjusted_ci_high is not None and effect.adjusted_ci_high > 1.0
    assert effect.p_value_lr is not None and effect.p_value_lr > 0.05


def test_adjusted_model_is_skipped_when_market_prob_is_missing() -> None:
    rows = (
        [obs(f"a{i}", 2021, True, i % 2 == 0, market_prob=None) for i in range(40)]
        + [obs(f"b{i}", 2022, False, i % 5 == 0, market_prob=None) for i in range(60)]
        + [obs(f"c{i}", 2023, True, i % 3 == 0, market_prob=None) for i in range(40)]
    )

    effect = analyse_spec(
        rows,
        spec_id="spec-no-market",
        spec_version=1,
        split=DatasetSplit.DEV,
        resamples=100,
    )

    assert effect.odds_ratio_adjusted is None
    assert effect.adjusted_ci_low is None
    assert effect.p_value_lr is None
    assert effect.p_value is not None  # Fisher fallback
    assert effect.method == "cluster_bootstrap_rd+fisher"
    assert effect.diagnostics["adjusted_n"] == 0


def test_zero_positives_is_reported_without_crashing() -> None:
    rows = [obs(f"g{i}", 2021 + i % 3, False, i % 4 == 0) for i in range(60)]

    effect = analyse_spec(
        rows,
        spec_id="spec-empty",
        spec_version=1,
        split=DatasetSplit.DEV,
        resamples=50,
    )

    assert effect.n == 60
    assert effect.positives == 0
    assert effect.risk_diff is None
    assert effect.p_value is None
    stats = effect.to_stat_result(computed_at=NOW)
    assert stats.n == 60
    assert stats.positives == 0
    assert stats.risk_diff is None
    assert stats.p_value is None


def test_to_stat_result_keeps_raw_and_adjusted_odds_ratios() -> None:
    rows = (
        [obs(f"a{i}", 2021, True, True) for i in range(20)]
        + [obs(f"b{i}", 2022, True, False) for i in range(30)]
        + [obs(f"c{i}", 2023, False, True) for i in range(10)]
        + [obs(f"d{i}", 2021, False, False) for i in range(90)]
    )
    effect = analyse_spec(
        rows,
        spec_id="spec-hand",
        spec_version=2,
        split=DatasetSplit.VALIDATION,
        resamples=100,
    )

    result = effect.to_stat_result(computed_at=NOW, feature_version="features_v1")

    assert result.split is DatasetSplit.VALIDATION
    assert result.n == 150
    assert result.positives == 50
    assert result.risk_diff == pytest.approx(0.30)
    assert result.odds_ratio is not None
    assert result.diagnostics["odds_ratio_raw"] == pytest.approx(6.0)
    assert result.diagnostics["feature_version"] == "features_v1"
    assert result.stat_id.startswith("stat-")
    assert result.computed_at == NOW


# --- storage / pipeline ----------------------------------------------------


def _game(
    game_id: str,
    season: int,
    *,
    favourite_home: bool,
    upset: bool,
) -> HistoricalGameRecord:
    kickoff = datetime(season, 9, 1, 16, 0, tzinfo=UTC) + timedelta(days=int(game_id[-1]))
    home = TeamInfo(team_id=f"{game_id}-home", school="Home")
    away = TeamInfo(team_id=f"{game_id}-away", school="Away")
    favourite = home.team_id if favourite_home else away.team_id
    if upset:
        winner = away.team_id if favourite_home else home.team_id
    else:
        winner = favourite
    home_score = 31 if winner == home.team_id else 14
    away_score = 31 if winner == away.team_id else 14
    return HistoricalGameRecord(
        game_id=game_id,
        season=season,
        week=1,
        kickoff_utc=kickoff,
        home=home,
        away=away,
        status=GameStatus.FINAL,
        home_score=home_score,
        away_score=away_score,
        winner_team_id=winner,
        fetched_at=kickoff + timedelta(hours=4),
    )


def _seed_game(
    repositories: Repositories,
    game_id: str,
    season: int,
    *,
    favourite_home: bool,
    upset: bool,
    rest_days: float,
    market_prob: float,
    strength_diff: float,
) -> None:
    game = _game(game_id, season, favourite_home=favourite_home, upset=upset)
    repositories.games.upsert(game)
    known_at = game.kickoff_utc - timedelta(days=1)
    for name, value in (
        ("rest_days_away", rest_days),
        ("strength_diff", strength_diff),
    ):
        repositories.game_features.record(
            StoredFeature(
                game_id=game_id,
                feature_name=name,
                value=value,
                known_at_utc=known_at,
                feature_version="features_v1",
            )
        )
    favourite = game.home.team_id if favourite_home else game.away.team_id
    repositories.games.fields.record(
        StoredField(
            game_id=game_id,
            field_name="favorite_team_id",
            value=favourite,
            known_at_utc=known_at,
            source="test",
        )
    )
    repositories.games.fields.record(
        StoredField(
            game_id=game_id,
            field_name="market_prob",
            value=market_prob,
            known_at_utc=known_at,
            source="test",
        )
    )


def _make_spec() -> PreconditionSpec:
    return PreconditionSpec(
        spec_id="spec-rest",
        version=1,
        candidate_key="rest",
        title="Short rest",
        rationale="Deterministic test spec.",
        rule=RuleSpec(field="rest_days_away", op=RuleOp.LE, value=5),
        required_fields=["rest_days_away"],
    )


def test_analysis_rows_loads_outcome_and_covariates(tmp_path: Path) -> None:
    database = Database(tmp_path / "cfb.db")
    database.initialize()
    repositories = Repositories(database)
    _seed_game(
        repositories,
        "g1",
        2021,
        favourite_home=True,
        upset=True,
        rest_days=4,
        market_prob=0.72,
        strength_diff=85.0,
    )
    _seed_game(
        repositories,
        "g2",
        2021,
        favourite_home=False,
        upset=False,
        rest_days=8,
        market_prob=0.61,
        strength_diff=-40.0,
    )
    spec = _make_spec()
    repositories.specs.save(spec)
    repositories.specs.activate(spec.spec_id, spec.version)
    assert main(["--db", str(tmp_path / "cfb.db"), "--stage", "label"]) == 0

    rows = repositories.stats.analysis_rows("features_v1")

    assert [row.game_id for row in rows] == ["g1", "g2"]
    by_id = {row.game_id: row for row in rows}
    assert by_id["g1"].holds is True
    assert by_id["g1"].upset is True
    assert by_id["g1"].market_prob == pytest.approx(0.72)
    assert by_id["g1"].strength_diff == pytest.approx(85.0)
    assert by_id["g2"].holds is False
    assert by_id["g2"].upset is False


def test_validate_stage_writes_per_split_stats(tmp_path: Path, capsys) -> None:
    db_path = tmp_path / "cfb.db"
    database = Database(db_path)
    database.initialize()
    repositories = Repositories(database)
    spec = _make_spec()
    repositories.specs.save(spec)
    repositories.specs.activate(spec.spec_id, spec.version)

    index = 0
    for season in (2021, 2022, 2023, 2024, 2025):
        for favourite_home in (True, False):
            game_id = f"g{index}"
            _seed_game(
                repositories,
                game_id,
                season,
                favourite_home=favourite_home,
                upset=favourite_home,  # deterministic mix of outcomes
                rest_days=4 if index % 2 == 0 else 8,
                market_prob=0.70,
                strength_diff=50.0 if favourite_home else -50.0,
            )
            index += 1

    assert main(["--db", str(db_path), "--stage", "label"]) == 0
    report_dir = tmp_path / "reports"

    code = main(
        [
            "--db",
            str(db_path),
            "--stage",
            "validate",
            "--resamples",
            "50",
            "--seed",
            "7",
            "--report-dir",
            str(report_dir),
        ]
    )

    assert code == 0
    stored = Repositories(Database(db_path)).stats.list_stats()
    assert len(stored) == 3
    assert {row["split"] for row in stored} == {"dev", "validation", "test"}
    assert all(row["n"] > 0 for row in stored)
    assert all(row["method"].startswith("cluster_bootstrap_rd") for row in stored)
    assert all(row["q_value"] is not None for row in stored)
    diagnostics = {row["split"]: json.loads(row["diagnostics_json"]) for row in stored}
    assert diagnostics["dev"]["stability"]["applicable"] is True
    assert diagnostics["dev"]["stability"]["stable"] is True
    assert diagnostics["validation"]["stability"]["applicable"] is False
    assert diagnostics["test"]["stability"]["applicable"] is False
    output = capsys.readouterr().out
    assert "specs: 1 · splits: 3 · results: 3" in output
    assert "dev sign-stable specs: 1/1" in output
    assert len(list(report_dir.glob("stats_*.md"))) == 1
    assert len(list(report_dir.glob("stats_*.json"))) == 1


def test_validate_stage_fails_without_active_specs(tmp_path: Path, capsys) -> None:
    db_path = tmp_path / "cfb.db"
    Database(db_path).initialize()

    code = main(["--db", str(db_path), "--stage", "validate"])

    assert code == 1
    assert "no active precondition specs" in capsys.readouterr().err


def test_validate_stage_fails_without_labels(tmp_path: Path, capsys) -> None:
    db_path = tmp_path / "cfb.db"
    database = Database(db_path)
    database.initialize()
    repositories = Repositories(database)
    spec = _make_spec()
    repositories.specs.save(spec)
    repositories.specs.activate(spec.spec_id, spec.version)

    code = main(["--db", str(db_path), "--stage", "validate"])

    assert code == 1
    assert "no labeled games" in capsys.readouterr().err
