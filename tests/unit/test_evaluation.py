"""P8 evaluation metrics checked against scikit-learn/scipy references."""

from __future__ import annotations

import numpy as np
import pytest
from scipy.stats import kendalltau, spearmanr
from sklearn.metrics import brier_score_loss, log_loss, roc_auc_score

from cfb_upset.domain.evaluation import (
    auc,
    brier,
    brier_skill_score,
    expected_calibration_error,
    jaccard,
    kendall_tau,
    paired_bootstrap_difference,
    precision_at_k,
    rank_agreement,
    reliability,
    spearman_rho,
)
from cfb_upset.domain.evaluation import (
    log_loss as our_log_loss,
)

P = np.array([0.05, 0.15, 0.25, 0.35, 0.45, 0.55, 0.65, 0.75, 0.85, 0.95])
Y = np.array([0, 0, 0, 0, 1, 0, 1, 1, 1, 1])


def test_brier_and_log_loss_match_sklearn() -> None:
    assert brier(P, Y) == pytest.approx(brier_score_loss(Y, P))
    assert our_log_loss(P, Y) == pytest.approx(log_loss(Y, P, labels=[0, 1]))


def test_auc_matches_sklearn_and_handles_ties() -> None:
    assert auc(P, Y) == pytest.approx(roc_auc_score(Y, P))
    tied = np.array([0.2, 0.2, 0.2, 0.8])
    outcomes = np.array([0, 1, 0, 1])
    assert auc(tied, outcomes) == pytest.approx(roc_auc_score(outcomes, tied))


def test_auc_and_precision_are_undefined_without_both_classes() -> None:
    assert auc([0.1, 0.2], [0, 0]) is None
    assert precision_at_k([], [], 5) is None
    assert brier([], []) is None
    assert our_log_loss([], []) is None


def test_precision_at_k_uses_descending_probability() -> None:
    probabilities = [0.1, 0.9, 0.8, 0.2]
    outcomes = [0, 1, 0, 0]
    assert precision_at_k(probabilities, outcomes, 1) == 1.0
    assert precision_at_k(probabilities, outcomes, 2) == 0.5
    assert precision_at_k(probabilities, outcomes, 10) == 0.25


def test_reliability_and_ece_bracket_the_sample() -> None:
    bins = reliability(P, Y, bins=5)
    ece = expected_calibration_error(P, Y, bins=5)

    assert len(bins) == 5
    assert sum(item.count for item in bins) == len(P)
    assert ece is not None and 0.0 <= ece <= 1.0


def test_brier_skill_score_direction() -> None:
    assert brier_skill_score(0.18, 0.20) == pytest.approx(0.10)
    assert brier_skill_score(0.22, 0.20) == pytest.approx(-0.10)
    assert brier_skill_score(None, 0.2) is None
    assert brier_skill_score(0.2, 0.0) is None


def test_bootstrap_ci_contains_a_zero_difference_for_identical_models() -> None:
    interval = paired_bootstrap_difference(P, P, Y, resamples=200, seed=3)

    assert interval is not None
    low, high, point = interval
    assert low == pytest.approx(0.0)
    assert high == pytest.approx(0.0)
    assert point == pytest.approx(0.0)


def test_bootstrap_flags_a_clear_difference() -> None:
    good = np.array([0.05, 0.1, 0.9, 0.95, 0.85, 0.15])
    bad = np.array([0.5, 0.5, 0.5, 0.5, 0.5, 0.5])
    outcomes = np.array([0, 0, 1, 1, 1, 0])

    low, high, point = paired_bootstrap_difference(good, bad, outcomes, resamples=500, seed=0)

    assert point < 0
    assert high < 0


def test_jaccard_handles_empty_sets() -> None:
    assert jaccard([], []) == 1.0
    assert jaccard(["a", "b"], ["b", "c"]) == pytest.approx(1 / 3)
    assert jaccard(["a"], ["a"]) == 1.0


def test_kendall_and_spearman_match_scipy() -> None:
    left = [1.0, 2.0, 3.0, 4.0, 5.0]
    right = [2.0, 1.0, 4.0, 3.0, 5.0]

    assert kendall_tau(left, right) == pytest.approx(kendalltau(left, right).statistic)
    assert spearman_rho(left, right) == pytest.approx(spearmanr(left, right).statistic)


def test_rank_agreement_is_perfect_for_identical_runs() -> None:
    run = [("a", 0.4), ("b", 0.3), ("c", 0.2)]

    agreement = rank_agreement([run, run, run])

    assert agreement.jaccard == 1.0
    assert agreement.kendall_tau == pytest.approx(1.0)
    assert agreement.spearman_rho == pytest.approx(1.0)
    assert agreement.max_spread == 0.0
    assert agreement.flips == 0


def test_rank_agreement_reports_disagreement() -> None:
    first = [("a", 0.4), ("b", 0.3), ("c", 0.2)]
    second = [("b", 0.5), ("a", 0.1)]

    agreement = rank_agreement([first, second])

    assert agreement.jaccard == pytest.approx(2 / 3)
    assert agreement.kendall_tau == pytest.approx(-1.0)
    assert agreement.max_spread == pytest.approx(0.3)
    assert agreement.flips == 2


def test_rank_agreement_with_no_runs_is_trivially_stable() -> None:
    assert rank_agreement([]).jaccard == 1.0
    assert rank_agreement([]).kendall_tau is None
