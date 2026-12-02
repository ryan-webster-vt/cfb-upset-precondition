"""Operationalizability gate for researched preconditions (P4.4).

A ``ResearchReport`` can be valid JSON and still be useless: a prose-only rule,
a field the labeler does not know, a threshold without units, or a field that
exists in the registry but was never computed by the P3 builder. This module is
the single place that decides whether a report may become an active spec.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from cfb_upset.contracts import (
    PreconditionSpec,
    PreconditionStatus,
    ResearchReport,
    RuleOp,
    RuleSpec,
)
from cfb_upset.domain.rules import FIELD_REGISTRY, FieldSpec
from cfb_upset.ids import stable_hash
from cfb_upset.research.evidence import AMERICAN_FOOTBALL, EvidenceProvider

_NUMERIC_OPS = {RuleOp.GT, RuleOp.GE, RuleOp.LT, RuleOp.LE, RuleOp.BETWEEN}
_NUMERIC_KINDS = {"number", "integer"}

#: A rule that cannot fire often enough to be measured is not a usable
#: precondition, however well supported the mechanism is.
DEFAULT_MIN_FIRES = 100
#: ...and a rule whose field is absent for most games cannot be screened at all.
DEFAULT_MIN_KNOWN_SHARE = 0.25


@dataclass(frozen=True)
class GateDecision:
    """The outcome for one candidate report, accepted or rejected with a reason."""

    report: ResearchReport
    accepted: bool
    reason: str | None = None
    spec: PreconditionSpec | None = None
    rule_hash: str | None = None
    evidence_note: str | None = None

    @property
    def support_score(self) -> tuple[int, int]:
        return (len(self.report.citations), len(self.report.reported_effect_sizes))


def spec_id_for(candidate_key: str) -> str:
    """Stable, human-readable spec id shared by every version of a candidate."""

    return "spec-" + candidate_key.replace("_", "-")


def canonical_rule_hash(rule: RuleSpec) -> str:
    """Hash a rule after normalising numeric values (``5`` and ``5.0`` are equal)."""

    return stable_hash(_normalise(rule.model_dump(mode="json")))


def _normalise(value: Any) -> Any:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, list):
        return [_normalise(item) for item in value]
    if isinstance(value, dict):
        return {key: _normalise(item) for key, item in value.items()}
    return value


def _is_finite_number(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


class OperationalizabilityGate:
    """Validate a report against the registry and the actual P3 feature coverage."""

    def __init__(
        self,
        available_fields: Iterable[str],
        *,
        registry: Mapping[str, FieldSpec] | None = None,
        scope: str = "FBS-vs-FBS",
        min_support: int = 30,
        evidence: EvidenceProvider | None = None,
        min_fires: int = DEFAULT_MIN_FIRES,
        min_known_share: float = DEFAULT_MIN_KNOWN_SHARE,
    ) -> None:
        self.available_fields = set(available_fields)
        self.registry = registry or FIELD_REGISTRY
        self.scope = scope
        self.min_support = min_support
        self.evidence = evidence
        self.min_fires = min_fires
        self.min_known_share = min_known_share

    def evaluate(self, report: ResearchReport) -> GateDecision:
        reason = self._rejection_reason(report)
        if reason is not None:
            return GateDecision(report=report, accepted=False, reason=reason)

        evidence_note: str | None = None
        if self.evidence is not None:
            reason, evidence_note = self._evidence_verdict(report)
            if reason is not None:
                return GateDecision(report=report, accepted=False, reason=reason)

        rule = report.proposed_rule
        assert rule is not None  # _rejection_reason guarantees this
        try:
            spec = PreconditionSpec(
                spec_id=spec_id_for(report.candidate_key),
                version=1,  # assigned by the orchestrator before persistence
                candidate_key=report.candidate_key,
                title=report.title,
                rationale=report.summary,
                rule=rule,
                required_fields=list(report.required_fields),
                scope=self.scope,
                min_support=self.min_support,
                citations=list(report.citations),
                source=report.provider,
                status=PreconditionStatus.PROVISIONAL,
                created_at=report.created_at,
            )
        except Exception as exc:  # defensive: contract should already be valid
            return GateDecision(
                report=report,
                accepted=False,
                reason=f"spec contract validation failed: {exc}",
            )
        return GateDecision(
            report=report,
            accepted=True,
            spec=spec,
            rule_hash=canonical_rule_hash(rule),
            evidence_note=evidence_note,
        )

    def _evidence_verdict(self, report: ResearchReport) -> tuple[str | None, str | None]:
        """Check support and usability; return ``(rejection_reason, note)``."""

        assert self.evidence is not None
        rule = report.proposed_rule
        assert rule is not None  # structural checks already ran

        if not report.citations:
            return "no citations: an unsupported rule cannot become an active spec", None

        checks = self.evidence.audit(report.citations)
        leagues = {check.league for check in checks}
        if not leagues & AMERICAN_FOOTBALL:
            return (
                "no American-football source among "
                f"{len(checks)} citations (found: {', '.join(sorted(leagues)) or 'none'})",
                None,
            )
        gone = [check.url for check in checks if check.resolves is False]
        if gone:
            listed = ", ".join(gone[:3]) + (" …" if len(gone) > 3 else "")
            return f"{len(gone)} citation(s) returned 404/410: {listed}", None

        stats = self.evidence.rule_evidence(rule)
        if stats.total_games and stats.known_share < self.min_known_share:
            return (
                f"rule field {rule.field!r} is unknown for "
                f"{1 - stats.known_share:.0%} of dev-season games "
                f"(known {stats.known_games}/{stats.total_games}, "
                f"min share {self.min_known_share:.0%})",
                None,
            )
        if stats.fires < self.min_fires:
            return (
                f"rule fires on only {stats.fires} of {stats.known_games} evaluable "
                f"dev-season games (min {self.min_fires})",
                None,
            )
        if stats.risk_difference is None or stats.risk_difference <= 0:
            rate_true = stats.upset_rate_fires or 0.0
            rate_false = stats.upset_rate_not or 0.0
            signed = stats.risk_difference if stats.risk_difference is not None else float("nan")
            return (
                "premise fails on dev seasons: upset rate "
                f"{rate_true:.1%} when the rule holds vs {rate_false:.1%} when it does not "
                f"(RD {signed:+.3f})",
                None,
            )

        league = "cfb" if "cfb" in leagues else "nfl"
        note = (
            f"evidence={league} · RD={stats.risk_difference:+.3f} "
            f"on {stats.known_games} dev games ({stats.fires} fires)"
        )
        return None, note

    def _rejection_reason(self, report: ResearchReport) -> str | None:
        rule = report.proposed_rule
        if rule is None:
            return report.rejection_reason or (
                "not operationalizable: no whitelisted rule was proposed (prose only)"
            )

        field_reason = self._field_reason(rule.field)
        if field_reason is not None:
            return field_reason

        for required in report.required_fields:
            if required == rule.field:
                continue
            field_reason = self._field_reason(required)
            if field_reason is not None:
                return f"required field: {field_reason}"

        if rule.op in _NUMERIC_OPS or (
            rule.op in {RuleOp.EQ, RuleOp.NE} and self.registry[rule.field].kind in _NUMERIC_KINDS
        ):
            if not _is_finite_number(rule.value):
                return (
                    f"threshold for {rule.field!r} must be a finite number, " f"got {rule.value!r}"
                )
            if rule.op is RuleOp.BETWEEN and not _is_finite_number(rule.value2):
                return (
                    f"upper threshold for {rule.field!r} must be a finite number, "
                    f"got {rule.value2!r}"
                )
            units = rule.units or self.registry[rule.field].units
            if not units:
                return f"missing units for numeric rule on {rule.field!r}"

        if rule.op in {RuleOp.IN, RuleOp.NOT_IN} and not isinstance(rule.value, list):
            return f"'{rule.op.value}' requires a list value"
        if rule.op in {RuleOp.IS_TRUE, RuleOp.IS_FALSE}:
            kind = self.registry[rule.field].kind
            if kind not in {"boolean", "integer"}:
                return f"'{rule.op.value}' requires a boolean/flag field, got {kind}"

        return None

    def _field_reason(self, field_name: str) -> str | None:
        if field_name not in self.registry:
            return f"unknown rule field {field_name!r}"
        if field_name not in self.available_fields:
            return (
                f"field {field_name!r} is not available in the P3 feature coverage " "(features_v1)"
            )
        return None


__all__ = [
    "GateDecision",
    "OperationalizabilityGate",
    "canonical_rule_hash",
    "spec_id_for",
]
