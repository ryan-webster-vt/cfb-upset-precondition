"""P4 operationalizability gate and canonical rule identity."""

from __future__ import annotations

from datetime import UTC, datetime

from cfb_upset.contracts import (
    Citation,
    ResearchReport,
    RuleOp,
    RuleSpec,
)
from cfb_upset.domain.rules import FieldSpec
from cfb_upset.research.gate import (
    OperationalizabilityGate,
    canonical_rule_hash,
    spec_id_for,
)

NOW = datetime(2026, 11, 23, 12, 0, tzinfo=UTC)


def _citation(title: str = "Short rest and upset risk") -> Citation:
    return Citation(title=title, url="https://example.com/rest")


def _report(
    *,
    rule: RuleSpec | None,
    required_fields: list[str] | None = None,
    citations: list[Citation] | None = None,
    rejection_reason: str | None = None,
) -> ResearchReport:
    return ResearchReport(
        report_id="report-1",
        candidate_key="away_short_rest",
        provider="test_provider",
        title="Away team on short rest",
        summary="A short week may hurt the road team.",
        proposed_rule=rule,
        required_fields=(
            required_fields if required_fields is not None else ([rule.field] if rule else [])
        ),
        citations=citations if citations is not None else ([_citation()] if rule else []),
        rejection_reason=rejection_reason,
        created_at=NOW,
    )


def test_gate_accepts_a_known_available_rule() -> None:
    rule = RuleSpec(field="rest_days_away", op=RuleOp.LE, value=5, units="days")
    gate = OperationalizabilityGate({"rest_days_away"})
    decision = gate.evaluate(_report(rule=rule))
    assert decision.accepted is True
    assert decision.spec is not None
    assert decision.spec.rule == rule
    assert decision.rule_hash == canonical_rule_hash(rule)


def test_gate_rejects_prose_with_the_provider_reason() -> None:
    report = _report(rule=None, rejection_reason="No prior-season opponent field exists.")
    decision = OperationalizabilityGate({"rest_days_away"}).evaluate(report)
    assert decision.accepted is False
    assert decision.reason == "No prior-season opponent field exists."


def test_gate_rejects_an_unknown_field() -> None:
    rule = RuleSpec(field="mystery_metric", op=RuleOp.GT, value=1.0, units="points")
    decision = OperationalizabilityGate({"rest_days_away"}).evaluate(_report(rule=rule))
    assert decision.accepted is False
    assert "unknown rule field" in decision.reason


def test_gate_rejects_a_known_field_absent_from_features_v1() -> None:
    rule = RuleSpec(field="rest_days_away", op=RuleOp.LE, value=5, units="days")
    decision = OperationalizabilityGate(set()).evaluate(_report(rule=rule))
    assert decision.accepted is False
    assert "not available in the P3 feature coverage" in decision.reason


def test_gate_rejects_a_numeric_threshold_without_units() -> None:
    registry = {
        "probe": FieldSpec(name="probe", kind="number", units=None, description="probe"),
    }
    rule = RuleSpec(field="probe", op=RuleOp.GT, value=1.0)
    decision = OperationalizabilityGate({"probe"}, registry=registry).evaluate(_report(rule=rule))
    assert decision.accepted is False
    assert "missing units" in decision.reason


def test_gate_rejects_a_non_numeric_threshold() -> None:
    rule = RuleSpec(field="rest_days_away", op=RuleOp.LE, value="soon", units="days")
    decision = OperationalizabilityGate({"rest_days_away"}).evaluate(_report(rule=rule))
    assert decision.accepted is False
    assert "finite number" in decision.reason


def test_gate_rejects_a_non_numeric_equality_threshold() -> None:
    rule = RuleSpec(field="rest_days_away", op=RuleOp.EQ, value="five", units="days")
    decision = OperationalizabilityGate({"rest_days_away"}).evaluate(_report(rule=rule))
    assert decision.accepted is False
    assert "finite number" in decision.reason


def test_gate_rejects_a_boolean_operator_on_a_numeric_field() -> None:
    rule = RuleSpec(field="travel_km_away", op=RuleOp.IS_TRUE)
    decision = OperationalizabilityGate({"travel_km_away"}).evaluate(_report(rule=rule))
    assert decision.accepted is False
    assert "boolean/flag field" in decision.reason


def test_gate_rejects_a_missing_required_field() -> None:
    rule = RuleSpec(field="rest_days_away", op=RuleOp.LE, value=5, units="days")
    report = _report(rule=rule, required_fields=["rest_days_away", "mystery_metric"])
    decision = OperationalizabilityGate({"rest_days_away"}).evaluate(report)
    assert decision.accepted is False
    assert "required field" in decision.reason


def test_canonical_hash_normalises_integer_and_float_thresholds() -> None:
    integer = RuleSpec(field="rest_days_away", op=RuleOp.LE, value=5, units="days")
    float_value = RuleSpec(field="rest_days_away", op=RuleOp.LE, value=5.0, units="days")
    assert canonical_rule_hash(integer) == canonical_rule_hash(float_value)


def test_spec_id_is_stable_and_readable() -> None:
    assert spec_id_for("away_short_rest") == "spec-away-short-rest"
