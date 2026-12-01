"""P6.4 promotion engine (§8.2 acceptance).

A spec is promoted from its **statistical** evidence plus the label-audit
precision from P6.7 and its research citations. The rules are deliberately
explicit and reported as a machine-readable ``acceptance`` block so a
``validated`` decision can be audited without re-running the maths:

* effect — RD ≥ +5 pp, CI lower bound > 0, adjusted OR ≥ 1.25, q < 0.10, and
  RD > 0 on the 2024 validation split;
* support — ≥300 evaluable dev games and ≥30 label positives;
* stability — the RD sign holds in ≥2 of the 3 dev seasons;
* labels — audit precision ≥ 0.80 (a missing audit blocks validation);
* provenance — at least one citation.

Specs meeting the effect but missing support/stability/audit/citation are
``provisional``; a spec whose effect fails, or whose audit precision is
measured below 0.80, is ``rejected`` with reasons. ``validated`` requires
everything.

The engine never writes history itself; the caller persists the current
``validated_preconditions`` row and appends to ``promotion_history``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from cfb_upset.contracts import (
    Citation,
    DatasetSplit,
    PreconditionSpec,
    PreconditionStatus,
    StatResult,
    ValidatedPrecondition,
)
from cfb_upset.domain.stats import MIN_EVALUABLE, MIN_POSITIVES

MIN_RISK_DIFF = 0.05
MIN_ADJUSTED_ODDS_RATIO = 1.25
MAX_Q_VALUE = 0.10
MIN_AUDIT_PRECISION = 0.80


@dataclass(frozen=True)
class PromotionDecision:
    """One spec's §8.2 verdict with the evidence that produced it."""

    spec_id: str
    spec_version: int
    status: PreconditionStatus
    reasons: tuple[str, ...]
    acceptance: dict[str, Any]
    effect: dict[str, Any]
    citations: tuple[Citation, ...]

    def to_validated_precondition(
        self,
        *,
        valid_from: datetime,
        updated_at: datetime | None = None,
    ) -> ValidatedPrecondition:
        return ValidatedPrecondition(
            spec_id=self.spec_id,
            spec_version=self.spec_version,
            status=self.status,
            acceptance=self.acceptance,
            effect=self.effect,
            citations=list(self.citations),
            valid_from=valid_from,
            reason="; ".join(self.reasons),
            updated_at=updated_at or valid_from,
        )


def _split_effect(stat: StatResult | None) -> dict[str, Any] | None:
    if stat is None:
        return None
    adjusted = stat.diagnostics.get("odds_ratio_adjusted")
    stability = stat.diagnostics.get("stability") or {}
    return {
        "split": stat.split.value,
        "n": stat.n,
        "positives": stat.positives,
        "risk_diff": stat.risk_diff,
        "ci_low": stat.ci_low,
        "ci_high": stat.ci_high,
        "odds_ratio": stat.odds_ratio,
        "adjusted_odds_ratio": adjusted,
        "p_value": stat.p_value,
        "q_value": stat.q_value,
        "method": stat.method,
        "stability": stability.get("stable"),
        "stability_summary": stability.get("summary"),
    }


def promote_spec(
    *,
    spec: PreconditionSpec,
    dev: StatResult | None,
    validation: StatResult | None,
    test: StatResult | None,
    precision: float | None = None,
    audit_all_unknown: bool = False,
) -> PromotionDecision:
    """Apply §8.2 to one spec and return a reasoned status."""

    if dev is None:
        return PromotionDecision(
            spec_id=spec.spec_id,
            spec_version=spec.version,
            status=PreconditionStatus.REJECTED,
            reasons=("no dev-split statistic was computed",),
            acceptance={"checks": {}, "observed": {}},
            effect={},
            citations=tuple(spec.citations),
        )

    adjusted_or = dev.diagnostics.get("odds_ratio_adjusted")
    stability_block = dev.diagnostics.get("stability") or {}
    stability = stability_block.get("stable") is True
    validation_rd = validation.risk_diff if validation is not None else None

    checks = {
        "support": dev.n >= MIN_EVALUABLE and dev.positives >= MIN_POSITIVES,
        "risk_diff": dev.risk_diff is not None and dev.risk_diff >= MIN_RISK_DIFF,
        "ci_lower_positive": dev.ci_low is not None and dev.ci_low > 0.0,
        "adjusted_odds_ratio": adjusted_or is not None and adjusted_or >= MIN_ADJUSTED_ODDS_RATIO,
        "q_value": dev.q_value is not None and dev.q_value < MAX_Q_VALUE,
        "stability": stability,
        "validation_risk_diff": validation_rd is not None and validation_rd > 0.0,
        "audit_precision": precision is not None and precision >= MIN_AUDIT_PRECISION,
        "citations": bool(spec.citations),
    }
    # The core effect excludes support/stability/audit/citation: §8.2 calls a
    # spec with the effect but a missing prerequisite ``provisional``.
    core_effect = (
        checks["risk_diff"]
        and checks["ci_lower_positive"]
        and checks["adjusted_odds_ratio"]
        and checks["q_value"]
        and checks["validation_risk_diff"]
    )

    reasons: list[str] = []
    if not core_effect:
        failed = [
            name
            for name in (
                "risk_diff",
                "ci_lower_positive",
                "adjusted_odds_ratio",
                "q_value",
                "validation_risk_diff",
            )
            if not checks[name]
        ]
        reasons = [f"effect not met: {', '.join(failed)}"]
        status = PreconditionStatus.REJECTED
    elif audit_all_unknown:
        reasons = ["label audit produced only UNKNOWN adjudications; precision is unmeasured"]
        status = PreconditionStatus.REJECTED
    elif precision is not None and precision < MIN_AUDIT_PRECISION:
        reasons = [f"label audit precision {precision:.3f} < {MIN_AUDIT_PRECISION:.2f}"]
        status = PreconditionStatus.REJECTED
    else:
        missing = [
            label
            for key, label in (
                ("support", "support minimums"),
                ("stability", "dev sign stability"),
                ("audit_precision", "label audit precision (pending)"),
                ("citations", "citation"),
            )
            if not checks[key]
        ]
        if missing:
            reasons = [f"effect met; missing {', '.join(missing)}"]
            status = PreconditionStatus.PROVISIONAL
        else:
            reasons = ["meets §8.2 acceptance"]
            status = PreconditionStatus.VALIDATED

    observed = {
        "n": dev.n,
        "positives": dev.positives,
        "risk_diff": dev.risk_diff,
        "ci_low": dev.ci_low,
        "ci_high": dev.ci_high,
        "adjusted_odds_ratio": adjusted_or,
        "odds_ratio": dev.odds_ratio,
        "q_value": dev.q_value,
        "validation_risk_diff": validation_rd,
        "stability": stability,
        "stability_summary": stability_block.get("summary"),
        "audit_precision": precision,
        "audit_all_unknown": audit_all_unknown,
        "citations": len(spec.citations),
    }
    acceptance = {
        "thresholds": {
            "min_risk_diff": MIN_RISK_DIFF,
            "min_adjusted_odds_ratio": MIN_ADJUSTED_ODDS_RATIO,
            "max_q_value": MAX_Q_VALUE,
            "min_audit_precision": MIN_AUDIT_PRECISION,
            "min_evaluable": MIN_EVALUABLE,
            "min_positives": MIN_POSITIVES,
            "required_dev_seasons": 2,
        },
        "checks": checks,
        "observed": observed,
    }
    effect = {
        "dev": _split_effect(dev),
        "validation": _split_effect(validation),
        "test": _split_effect(test),
    }

    return PromotionDecision(
        spec_id=spec.spec_id,
        spec_version=spec.version,
        status=status,
        reasons=tuple(reasons),
        acceptance=acceptance,
        effect=effect,
        citations=tuple(spec.citations),
    )


def split_key(spec_id: str, version: int, split: DatasetSplit) -> tuple[str, int, DatasetSplit]:
    """Convenience key for the ``(spec, version, split) -> StatResult`` map."""

    return spec_id, version, split


__all__ = [
    "MAX_Q_VALUE",
    "MIN_ADJUSTED_ODDS_RATIO",
    "MIN_AUDIT_PRECISION",
    "MIN_RISK_DIFF",
    "PromotionDecision",
    "promote_spec",
    "split_key",
]
