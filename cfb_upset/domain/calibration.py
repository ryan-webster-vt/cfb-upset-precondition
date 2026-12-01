"""P6.7 label-audit precision/recall with Wilson confidence intervals.

The audit compares the blinded adjudicator's ``HOLD``/``NOT_HOLD`` choice with
the deterministic label. ``UNKNOWN`` adjudications are counted but excluded from
the precision/recall denominators, as §8.2 requires the report to state the
UNKNOWN count rather than silently drop it. Precision below 0.80 blocks
promotion (enforced by ``domain.promotion``).
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from cfb_upset.contracts import Adjudication

Z_95 = 1.959963984540054
MIN_PRECISION = 0.80


@dataclass(frozen=True)
class WilsonInterval:
    """Wilson score interval for a binomial proportion."""

    low: float
    high: float
    successes: int
    n: int

    @property
    def point(self) -> float:
        return self.successes / self.n

    def as_dict(self) -> dict[str, Any]:
        return {
            "low": self.low,
            "high": self.high,
            "point": self.point,
            "successes": self.successes,
            "n": self.n,
        }


def wilson_interval(
    successes: int,
    n: int,
    *,
    z: float = Z_95,
) -> WilsonInterval | None:
    """Wilson score interval; ``None`` for an empty denominator."""

    if n <= 0:
        return None
    if successes < 0 or successes > n:
        raise ValueError("successes must be between 0 and n")
    proportion = successes / n
    denominator = 1.0 + z * z / n
    centre = (proportion + z * z / (2.0 * n)) / denominator
    margin = (
        z * math.sqrt(proportion * (1.0 - proportion) / n + z * z / (4.0 * n * n)) / denominator
    )
    return WilsonInterval(
        low=max(0.0, centre - margin),
        high=min(1.0, centre + margin),
        successes=successes,
        n=n,
    )


@dataclass(frozen=True)
class AuditCase:
    """One adjudicated label, optionally a planted positive for recall."""

    label: bool
    adjudication: Adjudication
    planted_positive: bool = False


@dataclass(frozen=True)
class AuditMetrics:
    n: int
    considered: int
    unknown: int
    true_positive: int
    false_positive: int
    false_negative: int
    true_negative: int
    precision: float | None
    precision_ci: WilsonInterval | None
    recall: float | None
    recall_ci: WilsonInterval | None
    planted_positive: int
    planted_recalled: int
    planted_recall: float | None

    @property
    def precision_ok(self) -> bool:
        return self.precision is not None and self.precision >= MIN_PRECISION

    def as_dict(self) -> dict[str, Any]:
        return {
            "n": self.n,
            "considered": self.considered,
            "unknown": self.unknown,
            "true_positive": self.true_positive,
            "false_positive": self.false_positive,
            "false_negative": self.false_negative,
            "true_negative": self.true_negative,
            "precision": self.precision,
            "precision_ci": self.precision_ci.as_dict() if self.precision_ci else None,
            "recall": self.recall,
            "recall_ci": self.recall_ci.as_dict() if self.recall_ci else None,
            "planted_positive": self.planted_positive,
            "planted_recalled": self.planted_recalled,
            "planted_recall": self.planted_recall,
            "precision_ok": self.precision_ok,
        }


def audit_metrics(cases: Sequence[AuditCase]) -> AuditMetrics:
    """Precision/recall for HOLD as the predicted positive class."""

    unknown = sum(1 for case in cases if case.adjudication is Adjudication.UNKNOWN)
    considered = [case for case in cases if case.adjudication is not Adjudication.UNKNOWN]

    true_positive = sum(
        1 for case in considered if case.adjudication is Adjudication.HOLD and case.label
    )
    false_positive = sum(
        1 for case in considered if case.adjudication is Adjudication.HOLD and not case.label
    )
    false_negative = sum(
        1 for case in considered if case.adjudication is Adjudication.NOT_HOLD and case.label
    )
    true_negative = sum(
        1 for case in considered if case.adjudication is Adjudication.NOT_HOLD and not case.label
    )

    predicted_positive = true_positive + false_positive
    actual_positive = true_positive + false_negative
    precision = true_positive / predicted_positive if predicted_positive else None
    recall = true_positive / actual_positive if actual_positive else None

    planted = [case for case in cases if case.planted_positive]
    planted_recalled = sum(1 for case in planted if case.adjudication is Adjudication.HOLD)
    planted_recall = planted_recalled / len(planted) if planted else None

    return AuditMetrics(
        n=len(cases),
        considered=len(considered),
        unknown=unknown,
        true_positive=true_positive,
        false_positive=false_positive,
        false_negative=false_negative,
        true_negative=true_negative,
        precision=precision,
        precision_ci=wilson_interval(true_positive, predicted_positive),
        recall=recall,
        recall_ci=wilson_interval(true_positive, actual_positive),
        planted_positive=len(planted),
        planted_recalled=planted_recalled,
        planted_recall=planted_recall,
    )


__all__ = [
    "MIN_PRECISION",
    "Z_95",
    "AuditCase",
    "AuditMetrics",
    "WilsonInterval",
    "audit_metrics",
    "wilson_interval",
]
