"""P8 backtest harness: split shape, leakage boundaries, report honesty."""

from __future__ import annotations

from datetime import UTC, datetime

import numpy as np

from cfb_upset.domain.scoring_model import (
    FAVORITE_IS_HOME_FEATURE,
    MARKET_LOGIT_FEATURE,
    MATCHED_COUNT_FEATURE,
    STRENGTH_FEATURE,
    TrainingRow,
    feature_names_for_specs,
    fit_artifact,
)
from cfb_upset.pipelines.backtest import (
    DEV_SEASONS,
    TEST_SEASON,
    VAL_SEASON,
    EvalConfig,
    load_eval_config,
    render_report,
    run_backtest,
)

NAMES = [MARKET_LOGIT_FEATURE, FAVORITE_IS_HOME_FEATURE, STRENGTH_FEATURE, MATCHED_COUNT_FEATURE]


def _rows(per_season: int = 150) -> list[TrainingRow]:
    rng = np.random.default_rng(11)
    rows: list[TrainingRow] = []
    for season in (*DEV_SEASONS, VAL_SEASON, TEST_SEASON):
        for index in range(per_season):
            market = float(rng.normal(0.8, 0.5))
            home = float(rng.integers(0, 2))
            strength = float(rng.normal(0.0, 1.0))
            matched = float(rng.integers(0, 3))
            eta = -1.0 + 0.4 * market - 0.2 * strength + 0.1 * matched
            upset = bool(rng.random() < 1.0 / (1.0 + np.exp(-eta)))
            rows.append(
                TrainingRow(
                    game_id=f"{season}-{index}",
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


def _artifact(rows: list[TrainingRow]):
    return fit_artifact(
        [row for row in rows if row.season != TEST_SEASON],
        feature_names=feature_names_for_specs([]),
        training_seasons=list(DEV_SEASONS),
        calibration_season=VAL_SEASON,
        model_version="backtest-test",
        created_at=datetime(2026, 12, 2, tzinfo=UTC),
    )


def _config() -> EvalConfig:
    return EvalConfig(resamples=40, seed=1, precision_k=(5, 10))


def test_run_backtest_reports_both_splits_with_aligned_vectors() -> None:
    rows = _rows()
    artifact = _artifact(rows)

    report = run_backtest(rows, artifact, [], config=_config(), base_rate=0.25)

    assert set(report["splits"]) == {"2024", "2025"}
    for season in ("2024", "2025"):
        split = report["splits"][season]
        assert split["n"] == 150
        assert set(split["baselines"]) == {
            "constant",
            "market",
            "market_strength",
            "matched_count",
            "full_system",
        }
        for metrics in split["baselines"].values():
            assert metrics["brier"] is not None
            assert metrics["log_loss"] is not None
            assert metrics["auc"] is not None
            assert set(metrics["precision_at_k"]) == {"5", "10"}
            assert len(metrics["reliability"]) == 10
        assert "full_system_vs_market_brier" in split["comparisons"]
        assert set(split["comparisons"]["full_system_vs_market_brier"]) == {
            "low",
            "high",
            "point",
        }


def test_2024_results_do_not_depend_on_2025_outcomes() -> None:
    rows = _rows()
    artifact = _artifact(rows)
    flipped = [
        TrainingRow(
            game_id=row.game_id,
            season=row.season,
            upset=(not row.upset) if row.season == TEST_SEASON else row.upset,
            features=row.features,
        )
        for row in rows
    ]

    first = run_backtest(rows, artifact, [], config=_config(), base_rate=0.25)
    second = run_backtest(flipped, artifact, [], config=_config(), base_rate=0.25)

    assert (
        first["splits"]["2024"]["baselines"]["full_system"]["brier"]
        == second["splits"]["2024"]["baselines"]["full_system"]["brier"]
    )
    assert (
        first["splits"]["2024"]["baselines"]["market"]["brier"]
        == second["splits"]["2024"]["baselines"]["market"]["brier"]
    )
    assert (
        first["splits"]["2025"]["baselines"]["full_system"]["brier"]
        != second["splits"]["2025"]["baselines"]["full_system"]["brier"]
    )


def test_non_candidates_use_the_base_rate() -> None:
    rows = _rows()
    for row in rows:
        if row.season in {VAL_SEASON, TEST_SEASON}:
            row.features[MATCHED_COUNT_FEATURE] = 0.0
    artifact = _artifact(rows)

    report = run_backtest(rows, artifact, [], config=_config(), base_rate=0.25)

    for season in ("2024", "2025"):
        assert report["splits"][season]["baselines"]["full_system"]["mean_probability"] == 0.25


def test_render_report_states_the_honesty_clause() -> None:
    rows = _rows()
    report = run_backtest(rows, _artifact(rows), [], config=_config(), base_rate=0.25)
    report["data"] = {"rows": len(rows), "skipped": 0}
    report["artifact"] = {
        "model_version": "backtest-test",
        "git_sha": "sha",
        "training_seasons": list(DEV_SEASONS),
        "calibration": "isotonic",
        "selection": {},
    }

    markdown = render_report(report)

    assert "# P8 backtest" in markdown
    assert "Honesty clause" in markdown
    assert "## 2024" in markdown
    assert "## 2025" in markdown
    assert "full_system" in markdown


def test_load_eval_config_reads_yaml(tmp_path) -> None:
    path = tmp_path / "eval.yaml"
    path.write_text(
        "bins: 7\nbootstrap_resamples: 123\nseed: 9\nprecision_k: [3]\nnon_candidates: model\n",
        encoding="utf-8",
    )

    config = load_eval_config(path)

    assert config.bins == 7
    assert config.resamples == 123
    assert config.seed == 9
    assert config.precision_k == (3,)
    assert config.non_candidates == "model"


def test_load_eval_config_defaults_without_a_file() -> None:
    config = load_eval_config(None)

    assert config.bins == 10
    assert config.non_candidates == "base_rate"
