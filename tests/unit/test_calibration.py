"""P6.7: Wilson intervals and audit precision/recall."""

from __future__ import annotations

import pytest

from cfb_upset.contracts import Adjudication
from cfb_upset.domain.calibration import (
    AuditCase,
    audit_metrics,
    wilson_interval,
)


@pytest.mark.parametrize(
    ("successes", "n"),
    [(0, 10), (1, 10), (8, 10), (10, 10), (50, 200), (0, 1)],
)
def test_wilson_matches_statsmodels(successes: int, n: int) -> None:
    statsmodels = pytest.importorskip("statsmodels.stats.proportion")
    expected_low, expected_high = statsmodels.proportion_confint(
        successes, n, alpha=0.05, method="wilson"
    )

    interval = wilson_interval(successes, n)

    assert interval is not None
    assert interval.low == pytest.approx(expected_low, abs=1e-12)
    assert interval.high == pytest.approx(expected_high, abs=1e-12)


def test_wilson_hand_computed_point_and_bounds() -> None:
    interval = wilson_interval(8, 10)

    assert interval is not None
    assert interval.point == pytest.approx(0.8)
    assert interval.low == pytest.approx(0.4902, abs=1e-3)
    assert interval.high == pytest.approx(0.9433, abs=1e-3)


def test_wilson_is_undefined_without_observations() -> None:
    assert wilson_interval(0, 0) is None


def test_wilson_rejects_impossible_successes() -> None:
    with pytest.raises(ValueError):
        wilson_interval(11, 10)
    with pytest.raises(ValueError):
        wilson_interval(-1, 10)


def test_audit_metrics_hand_computed() -> None:
    cases = [
        AuditCase(label=True, adjudication=Adjudication.HOLD, planted_positive=True),
        AuditCase(label=True, adjudication=Adjudication.HOLD, planted_positive=True),
        AuditCase(label=False, adjudication=Adjudication.HOLD),
        AuditCase(label=True, adjudication=Adjudication.NOT_HOLD, planted_positive=True),
        AuditCase(label=False, adjudication=Adjudication.NOT_HOLD),
        AuditCase(label=True, adjudication=Adjudication.UNKNOWN),
    ]

    metrics = audit_metrics(cases)

    assert metrics.n == 6
    assert metrics.considered == 5
    assert metrics.unknown == 1
    assert (metrics.true_positive, metrics.false_positive) == (2, 1)
    assert (metrics.false_negative, metrics.true_negative) == (1, 1)
    assert metrics.precision == pytest.approx(2 / 3)
    assert metrics.recall == pytest.approx(2 / 3)
    assert metrics.precision_ci is not None and metrics.precision_ci.n == 3
    assert metrics.recall_ci is not None and metrics.recall_ci.n == 3
    assert metrics.planted_positive == 3
    assert metrics.planted_recalled == 2
    assert metrics.planted_recall == pytest.approx(2 / 3)


def test_audit_metrics_empty_is_safe() -> None:
    metrics = audit_metrics([])

    assert metrics.n == 0
    assert metrics.precision is None
    assert metrics.recall is None
    assert metrics.precision_ci is None
    assert metrics.precision_ok is False


def test_precision_gate_marks_low_precision_as_not_ok() -> None:
    cases = [
        AuditCase(label=True, adjudication=Adjudication.HOLD),
        AuditCase(label=False, adjudication=Adjudication.HOLD),
    ]

    metrics = audit_metrics(cases)

    assert metrics.precision == pytest.approx(0.5)
    assert metrics.precision_ok is False
